import argparse
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import webbrowser

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal
from starlette.middleware.trustedhost import TrustedHostMiddleware

from market import ROOT, PRODUCTS, valid_days, paired, historical, corr
from nh_paper import Gateway, failure
from pine_engine import compile_pine
from risk import Limits, preview
from simulation import Settings, compare
from tradingview import pine_probe, compare_csv

app=FastAPI(title="BE RICH | NH Futures Lab",docs_url=None,redoc_url=None)
from desk_routes import router as desk_router, panel
app.include_router(desk_router)
app.add_middleware(TrustedHostMiddleware,allowed_hosts=["localhost","127.0.0.1","testserver"])
EXAMPLES={p.stem:p.read_text(encoding="utf-8-sig") for p in sorted((ROOT/"examples").glob("*.pine"))}
PAPER=False


class Model(BaseModel):
    model_config=ConfigDict(extra="forbid",allow_inf_nan=False)


class Options(Model):
    stress:float=Field(3500,ge=0,le=1e8)
    gross:float=Field(160000,gt=0,le=1e9)
    contracts:int=Field(3,ge=0,le=100)
    daily:float=Field(500,gt=0,le=1e7)
    trade:float=Field(180,gt=0,le=1e7)
    capacity:int=Field(6,ge=0,le=100)
    reserve:float=Field(1000,ge=0,le=1e8)
    move_ticks:int=Field(80,ge=1,le=100000)


class Study(Model):
    source:str=Field(min_length=1,max_length=20000)
    day:str=Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    symbol:Literal["MNQ","MES"]="MNQ"
    equity:float=Field(25000,gt=0,le=1e9)
    fee:float=Field(1.25,ge=0,le=100)
    slip:int=Field(1,ge=0,le=50)
    mnq:int=Field(0,ge=-100,le=100)
    mes:int=Field(1,ge=-100,le=100)
    shock_mnq:float=Field(-5,ge=-99,le=100)
    shock_mes:float=Field(-4,ge=-99,le=100)
    scenario:str=Field("custom",max_length=32)
    delta:int=Field(3,ge=-100,le=100)
    limits:Options=Field(default_factory=Options)


def evidence(name):
    p=ROOT/"evidence"/(name+".json")
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None


@app.middleware("http")
async def local_write(request:Request,call_next):
    origin=request.headers.get("origin")
    if request.method=="POST" and origin and origin!=f"{request.url.scheme}://{request.headers.get('host')}":
        return JSONResponse({"detail":"로컬 대시보드에서 실행하세요."},status_code=403)
    return await call_next(request)


@app.exception_handler(ValueError)
async def invalid(request,err):
    return JSONResponse({"detail":str(err)},status_code=422)


@app.get("/api/info")
def info():
    return dict(examples=EXAMPLES,days=valid_days(),products=PRODUCTS,paper=PAPER,readonly=evidence("nh-readonly"),
                fomc=evidence("fomc") is not None,experiment=evidence("experiment"))


def config(req):
    shocks={"MNQ":req.shock_mnq/100,"MES":req.shock_mes/100}
    if req.scenario=="fomc" and req.day<="2026-10-28":
        raise ValueError("FOMC 관측 이후 거래일을 선택하세요.")
    if req.scenario=="fomc":
        event=evidence("fomc")
        if not event:
            raise ValueError("FOMC 관측 자료가 없습니다.")
        shocks={s:v["shock"] for s,v in event["contracts"].items()}
    elif req.scenario!="custom":
        if req.scenario>=req.day:
            raise ValueError("백테스트 거래일 이전의 스트레스 표본을 선택하세요.")
        shocks=historical(req.scenario)
    return Settings(req.equity,req.fee,req.slip,{"MNQ":req.mnq,"MES":req.mes},shocks,Limits(**req.limits.model_dump()))


@app.post("/api/run")
def run(req:Study):
    cfg=config(req)
    data=paired(req.day)
    report=compare(req.source,req.day,req.symbol,cfg)
    marks={s:seq[-1].close for s,seq in data.items()}
    return dict(**report,marks=marks,correlation=corr(data),shocks=cfg.shocks,
                risk=preview(cfg.holdings,marks,cfg.equity,cfg.shocks,req.symbol,req.delta,cfg.limits),
                probe=pine_probe(req.source,data[req.symbol],PRODUCTS[req.symbol]["multiplier"]))


class Import(Study):
    csv:str=Field(max_length=4_000_000)


@app.post("/api/parity")
def parity(req:Import):
    bars=paired(req.day)[req.symbol]
    return compare_csv(req.csv,compile_pine(req.source,bars,PRODUCTS[req.symbol]["multiplier"]),bars)


@app.post("/api/paper/account")
def paper_account():
    if not PAPER:
        raise HTTPException(409,"NH 조회 모드로 실행하세요.")
    try:
        with closing(Gateway()) as gateway:
            return gateway.account()
    except Exception as exc:
        raise HTTPException(503,"NH 모의계좌 조회 실패 · "+" / ".join(failure(exc)["errors"])) from None


@app.post("/api/paper/preview")
def official_preview(req:Study):
    if not PAPER:
        raise HTTPException(409,"NH 조회 모드로 실행하세요.")
    import math
    import time
    from dataclasses import replace
    from paper_run import position
    cfg=config(req)
    try:
        with closing(Gateway()) as g:
            account=g.account()
            known={p["contract"] for p in PRODUCTS.values()}
            if any(r.get("code") not in known for r in account["positions"]):
                raise ValueError("계좌에 지원 범위 밖의 월물이 있습니다.")
            if account["pending"]:
                raise ValueError("기존 미체결 주문 정리 후 다시 조회하세요.")
            required=("equity","daily_realized","unrealized","orderable_usd","fee")
            if not all(isinstance(account[k],(float,int)) and math.isfinite(account[k]) for k in required):
                raise ValueError("계좌의 USD 평가 또는 손익 필드가 부족합니다.")
            prices={}
            ages={}
            qty={s:position(account,p["contract"]) for s,p in PRODUCTS.items()}
            for s,p in PRODUCTS.items():
                book=g.port.book(p["contract"])
                age=time.time()-book["timestamp"]
                if not -1<=age<=120:
                    raise ValueError("최근 2분 안의 모의 호가가 필요합니다.")
                ages[s]=round(age,1)
                prices[s]=(book["bid"]+book["ask"])/2
            side=1 if req.delta>=0 else -1
            cap=g.port.capacity(PRODUCTS[req.symbol]["contract"],side,prices[req.symbol])
            room=max(0,int((account["orderable_usd"]-cfg.limits.reserve)//PRODUCTS[req.symbol]["margin"]))
            current=qty[req.symbol]
            if current*req.delta<0:
                held=next(r for r in account["positions"] if r["code"]==PRODUCTS[req.symbol]["contract"])
                if (held.get("closableQuantity") or 0)<min(abs(current),abs(req.delta)):
                    raise ValueError("NH 청산 가능 수량을 확인하세요.")
            limits=replace(cfg.limits,capacity=min(cfg.limits.capacity,cap,room))
            result=preview(qty,prices,account["equity"],cfg.shocks,req.symbol,req.delta,limits,
                    account["daily_realized"]+account["unrealized"]-abs(account["fee"]))
            return dict(asof=account["asof"],capacity=cap,orderable=account["orderable_usd"],risk=result,
                        quote_ages=ages,quotes_fresh=all(a<=8 for a in ages.values()))
    except ValueError:
        raise
    except Exception as exc:
        raise HTTPException(503,"NH 계좌·호가 조회 실패 · "+" / ".join(failure(exc)["errors"])) from None


@app.post("/api/paper/journal")
def read_journal():
    if not PAPER:
        raise HTTPException(409,"NH 조회 모드로 실행하세요.")
    from paper_run import journal
    try:
        with closing(Gateway()) as gateway:
            return journal(gateway)
    except Exception as exc:
        raise HTTPException(503,"NH 실행 장부 조회 실패 · "+" / ".join(failure(exc)["errors"])) from None


@app.websocket("/api/paper/ws/{symbol}")
async def paper_stream(ws:WebSocket,symbol:str):
    if not PAPER or symbol not in PRODUCTS or ws.headers.get("origin")!="http://"+ws.headers.get("host",""):
        await ws.close(code=1008)
        return
    await ws.accept()
    queue=asyncio.Queue(maxsize=180)
    def push(row):
        if queue.full():
            queue.get_nowait()
        queue.put_nowait(row)
    try:
        with closing(Gateway()) as gateway:
            feed=asyncio.create_task(gateway.listen(symbol,push,seconds=90))
            try:
                while not feed.done() or not queue.empty():
                    try:
                        row=await asyncio.wait_for(queue.get(),1)
                        await ws.send_json(row)
                    except asyncio.TimeoutError:
                        continue
                await feed
            finally:
                feed.cancel()
                await asyncio.gather(feed,return_exceptions=True)
    except Exception:
        try:
            await ws.send_json(dict(kind="status",state="연결 종료 · NH 접속을 확인하세요."))
        except Exception:
            pass
    finally:
        try:
            await ws.close()
        except RuntimeError:
            pass


@app.get("/")
def desk_home():
    return panel()


@app.get("/studio")
def home():
    return FileResponse(ROOT/"static/index.html")


app.mount("/static",StaticFiles(directory=ROOT/"static"),name="static")


if __name__=="__main__":
    import uvicorn
    import threading
    args=argparse.ArgumentParser()
    args.add_argument("--paper-read",action="store_true")
    args.add_argument("--port",type=int,default=8709)
    args.add_argument("--open",action="store_true")
    opt=args.parse_args()
    PAPER=opt.paper_read
    if opt.open:
        threading.Timer(1.6,lambda:webbrowser.open(f"http://127.0.0.1:{opt.port}/")).start()
    uvicorn.run(app,host="127.0.0.1",port=opt.port,log_level="warning")
