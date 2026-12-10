from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
import json
import hashlib
import os
import secrets
import sqlite3
import re
import subprocess
import sys
import time

from fastapi import APIRouter,HTTPException,Request
from fastapi.responses import FileResponse,Response
from pydantic import BaseModel,ConfigDict,Field,field_validator
from .shared import ROOT,SYMBOLS,PRODUCTS,paired,valid_days,nearest,window_features,guard_scenarios,compile_pine
from .engine import SCENARIOS,preset,alternatives,fragility,book,loss_boundary,portfolio_alternatives,shock_envelope,fill_stages
from . import dialogue,assessment,exposure,monitor,market_outlook,term_market,conditional_outlook
from .projection import project,linked_paths,historical_paths,forecast_scales
from .forecast import predict,statistics_map
from .research import archive_snapshot,walk
from .intent import parse,chat
from .trades import compare as compare_trades
from .counterfactual import AccountTwin
from .hedge_review import agent_spec,order_expectations
from .dependency import DependencyAnalysis
from .dependency_graph import analysis_context
from . import intelligence, intel_language, forecast_log, risk_forecast, decision_log
from . import market_history, period_analysis, periods
from .hedging import HedgeSearch, comparison_text, explanation as hedge_explanation
if "." in __package__:
    from ..nh_indicators import Bar
    from ..assets_prepare import nh_root
else:
    from nh_indicators import Bar
    from assets_prepare import nh_root

router=APIRouter(prefix="/twin")
cache=OrderedDict()
reports=OrderedDict()
explanations=OrderedDict()
trade_sources=OrderedDict()
pine_transfers=OrderedDict()
conversations=OrderedDict()
reviews=OrderedDict()
observations=OrderedDict()
intel_scans=OrderedDict()
account_twins=OrderedDict()
market_paths=OrderedDict()
cache_lock=Lock()
reader_lock=Lock()
names=("hold","full","half","adjust","hedge")

class Input(BaseModel):
    model_config=ConfigDict(extra="forbid",allow_inf_nan=False)

class Question(Input):
    question:str=Field(min_length=1,max_length=240)

class Explanation(Input):
    reason:Literal["stale","wait","hedge","exposure","reduce"]|None=None
    analysis_id:str|None=Field(default=None,max_length=64)

@lru_cache(maxsize=4)
def wording(reason):
    sentences={
        "reduce":("새 주문을 보류해도 기존 보유에서 손실이 발생할 수 있습니다.","기존 보유를 줄이는 데 드는 비용과 남아 있는 위험을 비교하세요."),
        "stale":("계좌나 시세를 다시 확인해야 실행 가능성을 판단할 수 있습니다.","최신 계좌와 호가를 확인한 뒤 다시 계산하세요."),
        "wait":("추가 주문이 위험 한도를 충족하지 않아 기존 보유를 유지하는 경우입니다.","보류하면 신규 비용은 없지만 기존 보유의 손실 가능성은 남습니다."),
        "hedge":("다른 지수선물을 반대 방향으로 보유하면 두 지수가 함께 하락하거나 상승할 때 손익 변동을 줄일 수 있습니다.","두 지수가 따로 움직이면 반대 월물 헤지에도 손실이 남을 수 있습니다."),
        "exposure":("설정한 제약 안에서 원래 전략의 방향을 가장 많이 유지한 후보입니다.","같은 한도 안에서 동일 방향 포지션 유지율, 거래비용과 잔여 위험을 비교했습니다.")}[reason]
    if guard_scenarios.available():
        try:
            text=guard_scenarios.classify("두 설명 중 선물 사용자가 이해하기 쉬운 문장 하나를 그대로 선택하세요. "+" ".join(sentences),sentences)
            return dict(text=text,method="로컬 Qwen 문장 선택 · 금액은 엔진 계산")
        except RuntimeError:pass
    return dict(text=sentences[0],method="고정 설명 문장 · 금액은 엔진 계산")

@router.post("/explain")
def explain(q:Explanation):
    if q.analysis_id:
        with cache_lock:facts=explanations.get(q.analysis_id)
        if facts is None:raise HTTPException(410,"조건을 다시 계산하세요.")
        labels=tuple(facts["details"])
        label=labels[0]
        method="규칙 설명"
        if guard_scenarios.available():
            prompt=chat("선물 계좌 대안을 설명한다. 선택한 안의 손실과 비용을 고려해, 사용자가 먼저 확인할 항목의 이름 하나만 답한다.",
                facts["lead"]+" "+" ".join(key+" "+value for key,value in facts["details"].items()))
            try:
                label=guard_scenarios.classify(prompt,labels)
                method=guard_scenarios.MODEL_LABEL
            except RuntimeError:pass
        return dict(text=facts["lead"]+" "+facts["details"][label],method=method,factor=label)
    if q.reason:return wording(q.reason)
    raise HTTPException(422,"분석 결과를 선택하세요.")

def explanation_facts(plans,issues,include_order=True):
    chosen=plans["selection"];row=plans["plans"][chosen];full=plans["plans"]["full"]
    names=dict(full="요청 전량",half="절반 주문",hold="기존 보유",adjust="대체 주문",
               hedge="반대 월물 헤지",trim="보유 축소",reduce_existing="기존 보유 축소",cash="선물 미보유")
    reference="전량 주문" if include_order else "현재 보유"
    lead=f'{names[chosen]}의 충격 손익은 {row["pnl"]:,.2f} USD, {reference} 손익은 {full["pnl"]:,.2f} USD입니다.'
    details={"거래비용":f'왕복 비용은 {row["cost"]:,.2f} USD입니다.',
             "증거금":f'추정 증거금은 {row["margin"]:,.2f} USD입니다.',
             "포지션 유지율":f'원래 주문과 같은 방향의 명목계약금액을 {row["retained"]:.1%} 유지합니다.'}
    if issues:lead="실행 판단 보류 ("+" · ".join(issues)+"). "+lead
    return dict(lead=lead,details=details)

class Trades(Input):
    text:str=Field(min_length=1,max_length=2000000)
    zone:Literal["America/New_York","Asia/Seoul","UTC"]
    day:str
    symbol:Literal["MNQ","MES"]
    source:str=Field(min_length=1,max_length=20000)
    equity:float=Field(gt=0,le=1e8)


class PineSignal(Input):
    day:str
    symbol:Literal["MNQ","MES"]
    timestamp_ms:int
    direction:Literal[-1,1]
    lots:int=Field(ge=1,le=20)
    source:str=Field(min_length=1,max_length=20000)


class SignalKey(Input):
    key:str=Field(min_length=16,max_length=64)


@router.post("/signals/select")
def select_signal(q:PineSignal,request:Request):
    local(request)
    if q.day not in valid_days():raise HTTPException(422,"보관된 공통 거래일을 선택하세요.")
    bars=paired(q.day)[q.symbol]
    minute=next((i for i,b in enumerate(bars) if b.timestamp==q.timestamp_ms),None)
    if minute is None or not 20<=minute<=110:raise HTTPException(422,"분석 가능한 뉴욕 09:30~11:00의 신호를 선택하세요.")
    try:plan=compile_pine(q.source,bars[:minute+1],PRODUCTS[q.symbol]["multiplier"])
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc
    if not any(rule.side==q.direction and rule.mask[minute] and rule.lots_at(minute)==q.lots for rule in plan.rules):
        raise HTTPException(409,"입력한 전략에서 같은 시각·방향·수량의 신호를 재현하지 못했습니다.")
    trace=dict(origin="pine",day=q.day,minute=minute,symbol=q.symbol,direction=q.direction,lots=q.lots,
               signal=q.timestamp_ms//1000,pine_sha256=hashlib.sha256(q.source.encode()).hexdigest())
    ticket=dict(trace,trace_id=remember(trade_sources,trace),source=q.source,title=plan.title)
    return dict(key=remember(pine_transfers,(time.monotonic()+1800,ticket)),ticket=ticket)


class LivePine(Input):
    snapshot_id:str=Field(min_length=16,max_length=64)
    source:str=Field(min_length=1,max_length=20000)
    symbol:Literal["MNQ","MES"]


@router.post("/signals/current")
def current_signal(q:LivePine,request:Request):
    local(request)
    with cache_lock:snap=cache.get(q.snapshot_id)
    if not snap or not -1<=time.time()-snap["asof"]<=30:raise HTTPException(410,"NH 계좌와 시세를 다시 조회하세요.")
    seq=live_series(snap)
    if not seq:raise HTTPException(422,"두 월물의 연속 완료 분봉 21개가 필요합니다.")
    bars=seq[q.symbol];end=bars[-1].timestamp//1000+60
    if not -1<=time.time()-end<60:raise HTTPException(409,"최신 완료 분봉을 다시 조회하세요.")
    try:plan=compile_pine(q.source,bars,PRODUCTS[q.symbol]["multiplier"])
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc
    entries=[r for r in plan.rules if r.side and r.mask[-1]]
    result=dict(bars=len(bars),first=bars[0].timestamp//1000,asof=end,title=plan.title,ticket=None)
    if not entries:return result
    if len(entries)!=1:raise HTTPException(422,"이 봉에서 진입 신호가 여러 개여서 단일 주문을 확정할 수 없습니다.")
    rule=entries[0];lots=rule.lots_at(len(bars)-1)
    if not 1<=lots<=20:raise HTTPException(422,"신호 수량이 지원 범위를 벗어났습니다.")
    at=datetime.fromtimestamp(bars[-1].timestamp/1000,ZoneInfo("America/New_York"))
    trace=dict(origin="pine_nh",day=at.date().isoformat(),minute=at.hour*60+at.minute,symbol=q.symbol,
               signal=end-60,bar_close=end,first_bar=result["first"],bars=len(bars),direction=rule.side,lots=lots,
               pine_sha256=hashlib.sha256(q.source.encode()).hexdigest(),snapshot_id=q.snapshot_id)
    result["ticket"]=dict(trace,trace_id=remember(trade_sources,trace))
    return result


@router.post("/signals/read")
def read_signal(q:SignalKey,request:Request):
    local(request)
    with cache_lock:item=pine_transfers.get(q.key)
    if not item or time.monotonic()>item[0]:raise HTTPException(410,"전략 화면에서 신호를 다시 선택하세요.")
    return item[1]

@router.post("/trades")
def trades(q:Trades):
    if q.day not in valid_days():raise HTTPException(422,"보관 거래일을 선택하세요.")
    try:
        comparison=compare_trades(**q.model_dump())
        for row in comparison["rows"]:
            if not row["tv"] or not row["nh"] or row["tv"]["qty"]!=row["nh"]["qty"]:continue
            signal=row["nh"]["signal"]
            index=next((i for i,b in enumerate(paired(q.day)[q.symbol]) if b.timestamp//1000==signal),None)
            qty=row["tv"]["qty"]
            if index is None or not 20<=index<=110 or not 1<=abs(qty)<=20:continue
            trace=dict(day=q.day,minute=index,symbol=q.symbol,lots=abs(qty),direction=1 if qty>0 else -1,
                       signal=signal,entry=row["time"],comparison=row["status"],
                       csv_sha256=comparison["csv_sha256"],pine_sha256=comparison["pine_sha256"])
            trace_id=remember(trade_sources,trace)
            row["ticket"]={**trace,"trace_id":trace_id}
        return comparison
    except (ValueError,KeyError,TypeError) as e:raise HTTPException(422,str(e)) from e

class Scenario(Input):
    code:str=Field(max_length=32)
    mnq_pct:float=Field(ge=-50,le=50)
    mes_pct:float=Field(ge=-50,le=50)
    ticks:int=Field(ge=0,le=50)
    margin_factor:float=Field(ge=1,le=5)
    event_id:str|None=Field(default=None,max_length=32)
    subject:str|None=Field(default=None,max_length=500)
    analogy:str|None=Field(default=None,max_length=160)
    historical_case:str|None=Field(default=None,max_length=32)
    secondary_event:str|None=Field(default=None,max_length=32)
    severity:Literal["typical","severe"]="severe"
    target_minutes:Literal[15,30,60,1440]=15
    price_source:Literal["input","archive","template","model","linked","monitor","conditional"]="input"
    signal:conditional_outlook.Signal|None=None
    observation_id:str|None=Field(default=None,min_length=16,max_length=64)

    @field_validator("event_id","secondary_event")
    @classmethod
    def known_event(cls,value):
        if value and value not in exposure.EVENTS:raise ValueError("지원하는 사건을 확인하세요.")
        return value
    driver:Literal["MNQ","MES"]|None=None

class AccountLimits(Input):
    budget:float=Field(gt=0,le=1e7)
    leverage:float=Field(default=6,gt=0,le=100)
    cost_budget:float|None=Field(default=None,ge=0,le=1e7)
    margin_limit_pct:float|None=Field(default=None,gt=0,le=100)
    gross_contracts:int|None=Field(default=None,ge=0,le=100000)
    mnq_notional:float|None=Field(default=None,ge=0,le=1e12)
    mes_notional:float|None=Field(default=None,ge=0,le=1e12)
    stress_cap:float|None=Field(default=None,ge=0,le=1e9)


class Analysis(AccountLimits):
    day:str
    minute:int=Field(ge=0,le=1439)
    symbol:Literal["MNQ","MES"]
    direction:Literal[-1,1]
    lots:int=Field(ge=1,le=20)
    equity:float=Field(gt=0,le=1e8)
    mnq:int=Field(ge=-20,le=20)
    mes:int=Field(ge=-20,le=20)
    snapshot_id:str|None=Field(default=None,max_length=64)
    confirmed:Literal[True]
    scenario:Scenario
    trace_id:str|None=Field(default=None,max_length=64)
    include_order:bool=True


class ChatRequest(Input):
    question:str=Field(min_length=1,max_length=1600)
    context:Analysis|None=None
    thread:str|None=Field(default=None,max_length=64)
    intel_key:str|None=Field(default=None,max_length=64)
    with_analysis:bool=False
    preferred_period:str|None=Field(default=None,max_length=6)

    @field_validator("preferred_period")
    @classmethod
    def supported_period(cls,value):
        if value is not None and value not in ("15min","30min","1h"):
            term_market.split_period(value)
        return value


class EventRequest(Input):
    context:Analysis
    event_id:str=Field(max_length=32)
    severity:Literal["typical","severe"]="severe"


def observation(key):
    with cache_lock:item=observations.get(key)
    if not item or item[0]<=time.monotonic():
        raise HTTPException(410,"시장 이슈의 분석 시점이 만료되었습니다. 목록을 갱신하세요.")
    return item[1],item[2]


@router.post("/monitor")
def market_monitor(x:Analysis,request:Request):
    local(request)
    snap=read_snapshot(x,request)
    scan=monitor.run(x,snap,market_context(x,snap),bool(x.snapshot_id))
    public=[]
    for item in scan["alerts"]:
        key=remember(observations,(time.monotonic()+1800,x,item)) if item["reference"] else None
        summary={k:v for k,v in item.items() if k!="paths"}|dict(key=key)
        if not public and key and item["loss"]>0 and not scan["flat"] and not scan["issues"]:
            analysis=open_observation(SignalKey(key=key),request)["analysis"]
            summary["response"]={k:analysis["portfolio"][k] for k in ("key","title","instructions","pnl","cost","loss_reduction")}
            plan=analysis["plans"]["plans"][summary["response"]["key"]]
            summary["response"].update(qty=plan["qty"],changes=plan["changes"])
        public.append(summary)
    return dict(scan,alerts=public)


@router.post("/monitor/open")
def open_observation(q:SignalKey,request:Request):
    local(request)
    context,item=observation(q.key)
    scenario=Scenario(**monitor.scenario(item),observation_id=q.key)
    x=context.model_copy(update={"scenario":scenario})
    snap=read_snapshot(x,request)
    return dict(scenario=scenario,analysis=analyze_report(x,snap,market_context(x,snap)))


class IntelRequest(Input):
    context:Analysis
    mode:Literal["latest","replay","capture"]="latest"
    period:Literal["15min","1d"]="15min"


class IntelBranch(SignalKey):
    event:str=Field(min_length=1,max_length=80)
    branch:Literal["0","1","2"]


class IntelWindow(SignalKey):
    event:str=Field(min_length=1,max_length=80)
    start:int=Field(gt=0)


def saved_scan(key):
    with cache_lock:entry=intel_scans.get(key)
    if not entry or entry[0]<=time.monotonic():raise HTTPException(410,"시장 이슈 분석이 만료되었습니다. 목록을 갱신하세요.")
    return entry


@router.post("/intelligence/scan")
def intelligence_scan(q:IntelRequest,request:Request):
    local(request)
    x=q.context;snap=read_snapshot(x,request)
    if q.mode=="latest":intelligence.sources.start_watcher()
    if q.mode=="capture" and snap["asof"]>intelligence.sources.packaged().get("collected",0):
        raise HTTPException(422,"수집본보다 앞선 시점의 보관 계좌를 선택하세요.")
    market=market_context(x,snap)
    result,details=intelligence.scan(x,snap,market,q.mode,period=q.period)
    language=intel_language.enrich(result["events"])
    # Keep only the public language evidence and chart paths, not duplicate hedge reports.
    fields=("id","source","kind","topic","title","summary","issuer","facts","research")
    evidence=[{k:r[k] for k in fields} for r in result["events"]]
    allowed=intelligence.evidence.cited_windows(result["events"])
    key=remember(intel_scans,(time.monotonic()+900,x,details,evidence,[(r["id"],r["worst"]) for r in result["events"] if r["rank"] is not None],
                              allowed,market[0],min(result["asof"],snap["asof"])))
    return dict(result,key=key,language=language)


@router.post("/intelligence/language")
def intelligence_language(q:SignalKey,request:Request):
    local(request)
    return intel_language.enrich(saved_scan(q.key)[3],enqueue=False)


@router.post("/intelligence/bars")
def intelligence_bars(q:IntelWindow,request:Request):
    local(request)
    allowed,observed,cutoff=saved_scan(q.key)[5:]
    source=allowed.get((q.event,q.start))
    if not source:raise HTTPException(422,"이 사건의 분석에 인용된 관측 구간을 선택하세요.")
    day=datetime.fromtimestamp(q.start,ZoneInfo("America/New_York")).date().isoformat()
    seq=observed if source=="계좌 시점 NH 분봉" else intelligence.evidence.archive_day(day)
    verified=intelligence.evidence.window(seq,q.start,cutoff)
    if not verified:raise HTTPException(409,"해당 기준 시점의 분봉을 검증할 수 없습니다.")
    lines=["open_time_utc,contract,open,high,low,close,volume"]
    for s in SYMBOLS:
        for b in seq[s]:
            if q.start*1000<=b.timestamp<verified["end"]*1000:
                stamp=datetime.fromtimestamp(b.timestamp/1000,ZoneInfo("UTC")).isoformat()
                lines.append(f'{stamp},{PRODUCTS[s]["contract"]},{b.open},{b.high},{b.low},{b.close},{b.volume}')
    return Response("\r\n".join(lines)+"\r\n",media_type="text/csv")


def intel_observation(key,event,branch):
    x,details,records=saved_scan(key)[1:4]
    item=details.get((event,branch))
    if not item:raise HTTPException(422,"열 수 있는 관측 가격 경로가 없습니다.")
    record=next((r for r in records if r["id"]==event),None)
    language=intel_language.enrich([record],enqueue=False).get(event) if record else None
    return remember(observations,(time.monotonic()+1800,x,dict(item,language=language)))


@router.post("/intelligence/open")
def open_intelligence(q:IntelBranch,request:Request):
    local(request)
    return open_observation(SignalKey(key=intel_observation(q.key,q.event,q.branch)),request)


class MarketPeriod(Input):
    key:str=Field(min_length=16,max_length=64)
    period:str=Field(min_length=2,max_length=6)
    baseline:bool=False
    response_view:Literal["central","adverse"]="central"


def register_market_path(ctx,endpoint=None):
    # Price-only context, independent of the five-minute account/order approval lifetime.
    return remember(market_paths,(time.monotonic()+3600,ctx,endpoint))


@router.post("/market-path")
def market_path(q:MarketPeriod,request:Request):
    local(request)
    with cache_lock:item=market_paths.get(q.key)
    if not item or time.monotonic()>item[0]:
        raise HTTPException(410,"시장 분석이 만료되었습니다. 시나리오를 다시 입력하세요.")
    try:
        ctx=dict(item[1],response_view=q.response_view)
        data=term_market.compute(ctx,q.period,q.baseline)
        if item[2] and "source" in item[2]:
            endpoint=calendar_endpoint(data,item[2])
            return dict(data,term_key=register_market_path(ctx,endpoint))
        return data
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc


def calendar_endpoint(data,snap):
    marks=snap["marks"]
    tape=data["intraday"] if data.get("intraday") and data["intraday"]["available"] else data
    def stamp(value):
        return value if isinstance(value,int) else periods.sessions()[value][1]
    candles={s:[dict(open=r[1],high=r[2],low=r[3],close=r[4]) for r in tape["forward"][s]] for s in SYMBOLS}
    observed={s:[[stamp(r[0]),*r[1:5]] for r in tape["observed"][s]] for s in SYMBOLS}
    trajectory=dict(period=data["period"],interval=tape["interval"],times=[stamp(r[0]) for r in tape["forward"]["MNQ"]],candles=candles,observed=observed)
    return dict(asof=snap["asof"],source=snap["source"],marks=dict(marks),label=data["label"]+" 말 조건부 종가",
                instruments={s:data["forward"][s][-1][4]/marks[s]-1 for s in SYMBOLS},trajectory=trajectory)


def calendar_reply(question,clean,period,x,snap,history,binding,previous,prior_ctx,decision=None,account_view=False):
    day=datetime.fromtimestamp(snap["asof"],market_outlook.NY).date().isoformat()
    marks=snap["marks"]
    sc=previous; ctx=None; market=None
    moves,problem=dialogue.price_moves(clean,marks,None)
    assets={m.lastgroup for m in re.finditer(dialogue.ASSET,clean,re.I)}
    if moves is not None and assets:
        sc=None
        drivers=SYMBOLS if "both" in assets or re.search(r"단독|만\s*.{0,15}(급락|하락|상승)|보합|그대로",clean) else [s for s in SYMBOLS if s in assets]
        ctx=term_market.context(day,marks,{s:moves[s]/100 for s in SYMBOLS},target=period,drivers=drivers,label="사용자 지정 종가 조건",asof=snap["asof"])
        method="지수별 종가 조건 해석"
    elif problem and assets:
        raise ValueError(problem)
    elif (prior_ctx or previous) and re.fullmatch(r"[\s?.!]*(?:(?:그럼|그러면|같은|그|이|상황|조건|시나리오|기간|가격|차트|전망|손익|계좌|으로|로|은|는|에서|에|후|뒤|동안|까지|에는|이라면|라면|이면|면|일 때|늘려|바꿔|보여|봐줘|봐|줘|도|왜|근거|다시|어때|알려|요)[\s?.!]*)*",clean):
        ctx=prior_ctx
        method="같은 시장 시나리오"
    else:
        market=market_context(x,snap)
        returns=term_market.daily_pairs(term_market.calibration(day)[1])
        if decision is None:decision=assessment.interpret(clean or "시장 전망",history,previous,snap,x,market[5],returns)
        method=decision["interpreter"];sc=decision.get("scenario")
        if not sc:
            raise ValueError(decision.get("basis") or "살펴볼 시장 상황이나 지수 가격 조건을 입력하세요.")
        if decision["task"]=="forecast":
            ctx=term_market.context(day,marks,dict.fromkeys(SYMBOLS,0.),label="기본 시장 경로",asof=snap["asof"])
    if ctx is None and sc:
        ctx=term_market.context(day,marks,{s:sc[s.lower()+"_pct"]/100 for s in SYMBOLS},sc.get("event_id"),
                                sc.get("severity","severe"),label=sc.get("code"),subject=sc.get("subject"),analogy=sc.get("analogy"),selected=sc.get("historical_case"),secondary=sc.get("secondary_event"),asof=snap["asof"],signal=sc.get("signal") if sc.get("price_source")=="conditional" else None)
    if ctx is None:raise ValueError("기간과 함께 살펴볼 시장 상황을 입력하세요.")
    baseline=ctx.get("label")=="기본 시장 경로"
    ctx=dict(ctx,holdings=dict(snap["qty"]))
    data=term_market.compute(ctx,period,baseline)
    amounts=[(s,data["forward"][s][-1][4]/marks[s]-1) for s in SYMBOLS]
    ev=data["evidence"]
    answer=f'{data["label"]} 조건부 종가는 '+", ".join(f'{s} {data["forward"][s][-1][4]:,.2f}pt ({v:+.2%})' for s,v in amounts)+"입니다."
    facts=[("기준 시세",day),("NH 일간 수익률",f'{ev["first"]} ~ {ev["last"]} · {ev["samples"]}쌍')]
    if ev.get("shock_response"):
        shock=ev["shock_response"]
        facts.append(("시장 반응 표본",f'{shock["label"]} · {shock["count"]}개 관측 구간 · 구간당 {shock["sessions"]}거래일'))
    elif ev.get("study"):
        anchor=ev["study"]["anchor"]
        facts.append(("사건 기준 경로",anchor["title"]+" · "+anchor["session"]))
    elif ev.get("brief"):facts.append(("첫 거래일 산출 근거",ev["brief"]["basis"]))
    else:facts.append(("시장 공통 경로","미 연준 2026년 감독 스트레스 테스트 표 3.A·4.A"))
    short=None
    if sc and not ctx.get("target"):
        market=market or market_context(x,snap)
        if sc.get("price_source")=="conditional":
            try:
                signal=conditional_outlook.Signal(**sc["signal"]);samples=prior_samples(market)
                scales,_=conditional_outlook.magnitude_scales(samples,signal,sc["severity"]=="severe",market_scales(market),sc.get("event_id"),market[3])
                returns=conditional_outlook.center(samples,signal,sc["severity"]=="severe",scales)
            except ValueError:sc=None
            else:sc=dict(sc,mnq_pct=100*returns["MNQ"],mes_pct=100*returns["MES"])
        if sc and sc.get("event_id") and sc.get("price_source")=="archive":
            # Intraday and daily paths have different calibration populations.
            try:sc=dict(sc,**exposure.event_scenario(sc["event_id"],sc.get("severity","severe"),prior_samples(market),sc.get("historical_case")))
            except ValueError:sc=None
        if sc:
            short=analyze_report(x.model_copy(update={"scenario":Scenario(**sc)}),snap,market,question=question)
    has_intraday=short is not None
    if account_view and short is None:
        # A calendar-only scenario still needs an account for revaluation at the same closing prices.
        market=market or market_context(x,snap)
        short=analyze_report(x.model_copy(update={"scenario":Scenario(code="joint_decline",mnq_pct=0,mes_pct=0,ticks=1,margin_factor=1)}),snap,market,question=question)
    thread=remember(conversations,dict(history=(history+[(question,answer)])[-3:],moves=None,binding=binding,scenario=sc,
                    term_context=ctx,term_period=period,analysis_facts=facts,expires=time.monotonic()+1800))
    return dict(answer=answer,method="analysis",model=method,thread=thread,facts=facts,analysis=short,interpretation=None,
                calendar=dict(term_key=register_market_path(ctx,calendar_endpoint(data,snap)),period=period,result=data,baseline=baseline,intraday=has_intraday,
                              focus=next(iter(assets)) if len(assets)==1 and "both" not in assets else None))


@router.post("/chat")
def open_chat(q:ChatRequest,request:Request):
    local(request)
    question=q.question.strip()
    original_question=question
    custom_shock=None
    if not question or any(ord(c)<32 and c not in "\n\r\t" for c in question):
        raise HTTPException(422,"질문을 입력하세요.")
    x=q.context
    if x and x.scenario.code not in SCENARIOS:raise HTTPException(422,"화면의 계산 조건을 확인하세요.")
    snap=read_snapshot(x,request) if x else None
    if x and x.snapshot_id and time.time()-snap["asof"]>300:raise HTTPException(410,"계좌 조회 시점이 만료되었습니다.")
    history=[];previous=None;last_scenario=None;last_facts=[]
    binding=x.model_dump() if x else None
    if q.thread:
        with cache_lock:turn=conversations.get(q.thread)
        if not turn or turn["expires"]<time.monotonic() or turn["binding"]!=binding:
            raise HTTPException(410,"대화 시점이 달라졌습니다. 새 대화를 시작하세요.")
        history=turn["history"];previous=turn["moves"];last_scenario=turn.get("scenario")
        last_facts=turn.get("analysis_facts",[])
    period,clean=term_market.requested(question)
    intraday,intraday_clean=periods.intraday_text(question)
    if not period and intraday=="4h" and q.preferred_period is not None:
        period,clean=intraday,intraday_clean
    named_period=period or intraday
    selected_minutes={"15min":15,"30min":30,"1h":60}.get(q.preferred_period)
    selected_calendar=q.preferred_period if selected_minutes is None else None
    if x and q.with_analysis and named_period:
        historical_period=bool(re.search(r"지난|최근|과거",question) and re.search(r"수익률|낙폭|변동성|성과|상관|가격|차트",question)
                               and not re.search(r"가정|하면|다면|충격을",question))
        forecast_period=bool(re.search(r"예측|전망|예측\s*구간",question)
                             and not re.search(r"가정|충격|시나리오|하면|다면|경우|급락|급등|%|퍼센트|틱|기준금리|공급|CPI|FOMC",question,re.I)
                             and not exposure.theme_in(question) and not assessment.event_study.explicit_driver(question))
        if (historical_period or forecast_period) and not named_period.endswith("b"):
            mode="history" if historical_period else "forecast"
            result=analyze_period(PeriodRequest(context=x,period=named_period,mode=mode),request)
            if not result["available"]:answer=result["reason"]
            elif mode=="history":
                answer="관측 구간 수익률은 "+", ".join(f'{s} {result["metrics"]["symbols"][s]["total"]:+.2%}' for s in SYMBOLS)+"입니다."
            else:
                lo,mid,hi=result["pnl"]
                answer=f'계좌 손익의 하방·중앙·상방은 {lo:+,.2f}, {mid:+,.2f}, {hi:+,.2f} USD입니다.'
            return dict(answer=answer,method="analysis",model="기간별 NH 시장 분석",thread=q.thread,facts=[],
                        analysis=None,interpretation=None,period_view=dict(mode=mode,period=named_period))
        # Retain the calibrated 15/30/60-minute event analysis. Other durations
        # can value an explicit user shock; no longer-horizon model is inferred.
        if not period and intraday and not historical_period:
            try:span=periods.minutes(intraday)
            except ValueError as exc:return dict(answer=str(exc),method="clarify",model=None,thread=q.thread,facts=[],analysis=None,interpretation=None)
            if span not in risk_forecast.TRAINED_HORIZONS and re.search(r"하락|상승|급락|급등|충격|중단|차질|폭락|오르면|내리면|떨어지",question):
                custom_shock=intraday
                question=re.sub(r"^\s*(?:동안|후에?|뒤에?)\s*","",intraday_clean)
    prior_term=turn.get("term_context") if q.thread else None
    if not named_period and prior_term and not selected_minutes and re.search(r"왜|근거|다시 보여|차트 다시",question):
        period=selected_calendar or turn.get("term_period")
    if period and x and q.with_analysis and not re.search(r"지난|과거|작년|재작년",question):
        try:
            term_market.split_period(period)
            return calendar_reply(question,clean,period,x,snap,history,binding,last_scenario,prior_term,account_view=q.preferred_period is not None)
        except ValueError as exc:
            return dict(answer=str(exc),method="clarify",model=None,thread=q.thread,facts=[],analysis=None,interpretation=None)
    historical=bool(re.search(dialogue.PAST,question) or
                    history and re.search(dialogue.PAST,history[-1][0]) and re.search("그중|그 중|그러면|그럼|가장|제일",question))
    report=None;decision=None
    if historical and re.search(r"하면|한다면|온다면|급락하면|재발",question) and (exposure.theme_in(question) or re.search(dialogue.AMOUNT+"|급락|급등|침체",question,re.I)):
        historical=False
    if x and q.with_analysis and not historical:
        market=market_context(x,snap)
        if (re.search(r"(?:지금|현재|최근|오늘|내 계좌).{0,24}(?:이슈|뉴스)|(?:뉴스|이슈).{0,20}(?:계좌|중요|위험)|가장\s*(?:중요한|큰)\s*(?:시장\s*)?(?:위험|이슈)",question)
                and not re.search("하면|한다면|된다면|해진다면|일어난다면",question)):
            if q.intel_key:
                entry=saved_scan(q.intel_key);bound,top=entry[1],entry[4]
                if x.model_dump(exclude={"scenario"})!=bound.model_dump(exclude={"scenario"}):
                    raise HTTPException(409,"계좌 조건이 변경됐습니다. 시장 이슈를 갱신하세요.")
                key=intel_observation(q.intel_key,*top[0]) if top else None
                lead={"key":key} if key else None
                scan=dict(flat=not any(snap["qty"][s]+(x.direction*x.lots if x.include_order and x.symbol==s else 0) for s in SYMBOLS),issues=[])
            elif selected_calendar:
                mode="latest" if x.snapshot_id else "replay"
                scan=intelligence_scan(IntelRequest(context=x,mode=mode,period="1d"),request)
                first=next((e for e in scan["events"] if scan["top"] and e["id"]==scan["top"][0]),None)
                key=intel_observation(scan["key"],first["id"],first["worst"]) if first else None
                lead={"key":key} if key else None
            else:
                scan=market_monitor(x,request)
                lead=next((a for a in scan["alerts"] if a["key"] and a["loss"]>0),None)
            decision=dict(task="clarify",scenario=None,label="내 계좌 주요 이슈",interpreter="공식 발표·시세 분석",
                          basis="보유와 가상 주문을 합친 선물 포지션이 없습니다." if scan["flat"] else
                          " · ".join(scan["issues"]) or "이 시점까지 보유에 불리한 경로를 확인할 수 있는 이슈가 없습니다.")
            if lead and not scan["flat"] and not scan["issues"]:
                _,item=observation(lead["key"])
                decision.update(task="stress",label=item["title"],basis=item["basis"],
                                scenario=dict(monitor.scenario(item),observation_id=lead["key"]))
        else:
            horizon=assessment.requested_horizon(question) or (selected_minutes if not named_period else None)
            terminal_rows=[]
            if horizon in (30,60) and market[2]:
                terminal_rows=market_outlook.terminal_windows(market[3],market_outlook.clock_minute(market[2].timestamp()+60),horizon)
            prefer_day=selected_calendar and not (named_period or horizon or custom_shock)
            inputs=prior_samples(market)
            if prefer_day:
                try:inputs=term_market.daily_pairs(term_market.calibration(market[3])[1])
                except ValueError:inputs=[]
            decision=assessment.interpret(question,history,last_scenario,snap,x,market[5],inputs,
                                          market_outlook.terminal_samples(terminal_rows) if horizon in (30,60) else None,scales=None if prefer_day else market_scales(market),asof_day=market[3],preferred_minutes=selected_minutes)
            chosen=decision.get("scenario")
            if prefer_day and (decision["task"]=="forecast" or chosen and decision["task"]=="stress" and chosen.get("price_source")!="monitor"):
                try:return calendar_reply(question,question,selected_calendar,x,snap,history,binding,last_scenario,prior_term,decision,account_view=True)
                except ValueError as exc:return dict(answer=str(exc),method="clarify",model=None,thread=q.thread,facts=[],analysis=None,interpretation=None)
            if prefer_day and chosen and chosen.get("price_source")=="conditional":
                sig=conditional_outlook.Signal(**chosen["signal"]);short_samples=prior_samples(market)
                try:
                    scale,_=conditional_outlook.magnitude_scales(short_samples,sig,chosen["severity"]=="severe",market_scales(market),chosen.get("event_id"),market[3])
                    ends=conditional_outlook.center(short_samples,sig,chosen["severity"]=="severe",scale)
                except ValueError as exc:return dict(answer=str(exc),method="clarify",model=None,thread=q.thread,facts=[],analysis=None,interpretation=None)
                chosen.update(mnq_pct=100*ends["MNQ"],mes_pct=100*ends["MES"])
            if decision.get("scenario") and decision["scenario"].get("target_minutes",15)>15 and horizon and len(terminal_rows)<10:
                decision.update(task="clarify",scenario=None,basis=f"{horizon}분간 이어지는 이전 거래일 시세가 10개 이상 필요합니다.")
        if decision["scenario"]:
            x=x.model_copy(update={"scenario":Scenario(**decision["scenario"])})
            report=analyze_report(x,snap,market,question=question)
            # Bind follow-ups to the exact same market case.
            actual=report["scenario"]["instruments"]
            last_scenario=(decision["scenario"] if x.scenario.price_source=="monitor" else
                           dict(decision["scenario"],mnq_pct=100*actual["MNQ"],mes_pct=100*actual["MES"]))
            decision["scenario"]=last_scenario
    if x and last_scenario:
        x=x.model_copy(update={"scenario":Scenario(**last_scenario)})
    facts,moves=dialogue.context_for(question,snap,x,previous,historical,resolved=bool(last_scenario)) if x else ([("자료","계좌 조건 없음. 용어와 원리는 설명할 수 있으며 계좌 수치는 계산할 수 없습니다.")],None)
    if report:
        last_facts=assessment.report_facts(report)
        facts.extend(last_facts)
        reference="요청 주문을 반영한 계좌" if x.include_order else "현재 보유 계좌"
        row=report["plans"]["plans"]["full"]
        case=report["market_case"]
        levels=case["reference"] if case else {s:[p[1] for p in prices] for s,prices in report["projection"]["stress"]["prices"].items()}
        deadline=x.scenario.target_minutes
        requested_horizon=assessment.requested_horizon(question) or (selected_minutes if not named_period else None)
        if requested_horizon:
            report["display_horizon"]=requested_horizon
        period_label="다음 거래일 종가" if deadline==1440 else f"{deadline}분 기준 경로"
        if deadline==1440:levels={s:[snap["marks"][s]*(1+report["scenario"]["instruments"][s])] for s in SYMBOLS}
        answer=period_label+"는 "+", ".join(f'{s} {levels[s][-1]:,.2f}pt ({100*report["scenario"]["instruments"][s]:+.2f}%)' for s in SYMBOLS)+"입니다."
        hedge_reference=report["hedging"]["rows"][report["hedging"]["reference"]]
        account_line=f'{reference}의 편도 비용 반영 손익은 {hedge_reference["pnl"]:+,.2f} USD입니다.'
        if row["cost"] and decision["task"]!="protect" and row["pnl"]!=hedge_reference["pnl"]:
            account_line+=f' 차트에서 미래 청산의 왕복 비용까지 반영한 손익은 {row["pnl"]:+,.2f} USD입니다.'
        origin=report["exposure"]["event"]
        if origin:
            factor=report["exposure"]["plans"]["full"]["factors"]
            why=f'시장 공통 움직임 {factor["common_pnl"]:+,.2f} USD, 나스닥 상대 움직임 {factor["relative_pnl"]:+,.2f} USD, 왕복 비용 {row["cost"]:,.2f} USD입니다.'
            answer=origin["title"]+" 가정에서 "+answer
            last_facts.extend([("사건 경로",origin["channel"]),("손익 구성",why),("지수 반응 가정",origin["hypothesis"])])
            facts.extend(last_facts[-3:])
        if decision["task"]=="forecast" and report["projection"]["market"]:
            lo,_,hi=report["projection"]["market"]["accounts"]["full"][-1]
            bands=report["projection"]["market"]["prices"]
            answer="15분 뒤 시장 범위는 "+", ".join(f'{s} {bands[s][-1][0]:,.2f}~{bands[s][-1][2]:,.2f}pt' for s in SYMBOLS)+"입니다."
            if "계좌" in question:answer+=f' {reference}의 평가액 범위는 {lo:,.2f}~{hi:,.2f} USD입니다.'
            if "변동성" in question and report["forecast"]:
                matches={m.lastgroup for m in re.finditer(dialogue.ASSET,question,re.I)}
                symbols=[s for s in SYMBOLS if not matches or "both" in matches or s in matches]
                vals=report["forecast"]["symbols"]
                answer+=" 15분 예상 변동성은 "+", ".join(f'{s} {vals[s]["rv"]["value"]:.3f}%' for s in symbols)+"입니다."
                if re.search("확률|가능성",question):
                    answer+=" 직전 15분의 1.5배를 넘을 추정 확률은 "+", ".join(f'{s} {100*vals[s]["expansion"]["value"]:.1f}%' for s in symbols)+"입니다."
            if re.search("상관|동조화|동행",question) and report["forecast"].get("correlation_change"):
                change=report["forecast"]["correlation_change"]
                answer+=f' 두 선물의 다음 15분 상관계수가 직전 20분보다 0.35 이상 달라질 추정 확률은 {100*change["value"]:.1f}%입니다.'
        if decision["task"]=="forecast" and requested_horizon in (30,60):
            tail=report["market_tails"].get("market")
            if tail and tail["horizon"]>=requested_horizon:
                m=requested_horizon-16
                prices=", ".join(f'{s} {tail["candles"][s][m]["close"]:,.2f}pt' for s in SYMBOLS)
                note=f'+{requested_horizon}분 비교 경로는 {prices}입니다. 첫 15분 변동성 추정에 이전 거래일의 후속 가격 변화를 연결했습니다.'
                answer=note+" "+answer
                facts.append((f"{requested_horizon}분 비교 거래일",tail["reference_day"]))
            else:answer+=f' +{requested_horizon}분까지 이어지는 시세 자료가 부족합니다.'
        if decision["task"]!="forecast":
            why_market=report["market_reason"]["scenario"]
            if x.scenario.price_source=="monitor":
                answer=why_market["title"]+". "+why_market["basis"]+" "+answer
            answer+=" "+account_line
            if requested_horizon in (30,60) and deadline==15:
                tail=report["market_tails"].get("stress")
                if tail and tail["horizon"]>=requested_horizon:
                    levels_at=[s+" "+format(tail["candles"][s][requested_horizon-16]["close"],",.2f")+"pt" for s in SYMBOLS]
                    answer+=f' {requested_horizon}분 후 조건부 중심 가격은 '+", ".join(levels_at)+"입니다."
                else:answer+=f' +{requested_horizon}분까지 비교할 후속 시세가 부족합니다.'
            response_text=comparison_text(report["hedging"])
            if decision["task"]=="protect" or x.scenario.price_source!="conditional":
                answer+=" "+response_text
            if x.scenario.price_source=="conditional" and decision["task"]=="stress":
                answer+=" "+why_market["mechanism"]+" "+why_market["check"]
                if re.search(r"근거|왜|이유|어째서",question):
                    answer+=" "+why_market["basis"]+" 시세 표본 종료일은 "+case["through"]+"입니다."
            if x.scenario.price_source!="conditional" and re.search(r"왜|이유|근거|어째서|어떤\s*경로",question):
                answer+=" "+why_market["mechanism"]+" "+why_market["basis"]
            last_facts.extend([("시장 전달 경로",why_market["mechanism"]),("가격경로 산출",why_market["basis"]),("목표 보유와 조정",response_text)])
            facts.extend(last_facts[-3:])
        if decision["task"]=="protect":
            view=report["hedging"]
            family=None
            if re.search(r"현금|전부.{0,5}청산|전량.{0,4}청산|다\s*팔",question):
                family="cash"
            elif re.search(r"(?:MNQ|나스닥).{0,12}(?:일부|청산|축소)",question,re.I):
                family="trim_mnq"
            elif re.search(r"(?:MES|에스앤피|S&P).{0,12}(?:일부|청산|축소)",question,re.I):
                family="trim_mes"
            elif re.search(r"헤지|헷지|hedg",question,re.I):
                family="hedge_mes"
            candidates=view["frontier"]
            group=next((g for g in view["groups"] if g["key"]==family),None)
            criterion="충격 손실"
            if group:
                candidates=group["ids"] if family=="cash" else [k for k in group["ids"] if not view["rows"][k]["execution"]["limits"]]
                if not candidates:
                    answer+=" "+group["label"]+"에서 비교할 수 있는 후보가 없습니다. "+(group["note"] or "설정 한도를 확인하세요.")
                if family=="hedge_mes" and "es95" in view["fields"]:
                    criterion="과거 ES"
            if candidates:
                field="es95" if criterion=="과거 ES" else "stress"
                key=min(candidates,key=lambda k:(view["rows"][k][field],view["rows"][k]["worst"],view["rows"][k]["cost"],k))
                # A second model call must not delay returning a time-sensitive account snapshot.
                detail=hedge_explanation(view,key,use_model=not bool(x.snapshot_id))
                scope=(group["label"] if group else "파레토 대안")+" 중 "+criterion+" 기준"
                note=scope+". "+detail["text"]
                last_facts.append(("헤지 비교 근거",note));facts.append(last_facts[-1])
                answer+=" "+note
                decision.update(hedge_explainer=detail["method"],hedge_candidate=key,
                                hedge_explanation_pending=bool(x.snapshot_id))
        if re.search(assessment.LIMIT_QUESTION,question):
            series=report["projection"]["market"] if decision["task"]=="forecast" else (case or report["projection"]["stress"])
            hits=series["limit_touches"].get("full") if series else None
            if hits:
                span=15 if decision["task"]=="forecast" else deadline
                note=(f'경로 {hits["paths"]}개 중 {hits["anytime"]}개가 {span}분 안에 한도에 닿았고, '
                      f'{span}분 종료 시에도 한도에 닿은 경로는 {hits["at_end"]}개입니다.')
                answer+=" "+note
                last_facts.append(("손실 한도 도달 경로",note))
                facts.append(last_facts[-1])
        method="analysis"
    elif decision and decision["task"]=="clarify":
        answer=decision["basis"];method="clarify";facts=[];moves=previous
    else:
        facts.extend(last_facts)
        try:answer,method=dialogue.reply(question,facts,history)
        except RuntimeError as e:raise HTTPException(503,str(e)) from e
    period_view=None
    if custom_shock and report:
        response=period_stress(ShockPeriod(key=report["counterfactual_key"],candidate="full" if x.include_order else "hold",
                               scenario="analysis",period=custom_shock,duration=custom_shock,profile="ramp"),request)
        pnl=response["terminal"]["pnl"]
        answer=(f'{periods.minutes(custom_shock)}거래분에 걸쳐 입력 충격에 도달하는 조건입니다. 종료 손익은 {pnl:+,.2f} USD입니다.'
                if pnl is not None else "보유 월물이 만기되어 종료 손익을 계산할 수 없습니다.")
        period_view=dict(mode="stress",period=custom_shock,candidate="full" if x.include_order else "hold")
    thread=remember(conversations,dict(history=(history+[(original_question,answer)])[-3:],moves=moves,
                    binding=binding,scenario=last_scenario,analysis_facts=last_facts,expires=time.monotonic()+1800))
    model=(decision["interpreter"] if decision and method in ("analysis","clarify") else
           None if method=="lookup" else guard_scenarios.MODEL_LABEL)
    return dict(answer=answer,method=method,thread=thread,model=model,facts=facts,analysis=report,interpretation=decision,period_view=period_view)

def remember(store,value):
    key=secrets.token_urlsafe(24)
    with cache_lock:
        store[key]=value
        while len(store)>256:store.popitem(last=False)
    return key


class TwinComparison(Input):
    key:str=Field(min_length=16,max_length=64)
    candidate:str=Field(min_length=1,max_length=32)
    scenario:str=Field(min_length=1,max_length=40)


def frozen_comparison(q,request):
    local(request)
    with cache_lock:
        frozen=account_twins.get(q.key)
    if frozen is None or time.monotonic()>=frozen[0]:
        raise HTTPException(410,"계좌 분석이 만료되었습니다. 같은 조건으로 다시 분석하세요.")
    return frozen


@router.post("/counterfactual/compare")
def compare_twin(q:TwinComparison,request:Request):
    frozen=frozen_comparison(q,request)
    try:
        return frozen[1].compare(q.candidate,q.scenario)
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from exc


class DependencyRequest(TwinComparison):
    hedge_id:str|None=Field(default=None,min_length=1,max_length=40)


@router.post("/dependency")
def dependency_view(q:DependencyRequest,request:Request):
    frozen=frozen_comparison(q,request)
    try:
        hedges=frozen[4] if q.scenario=="analysis" else frozen[3].view(q.scenario)
        return frozen[2].view(q.candidate,q.scenario,hedges,q.hedge_id)
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from exc

class HedgeCase(Input):
    key:str=Field(min_length=16,max_length=64)
    scenario:str=Field(default="analysis",min_length=1,max_length=40)
    horizon:Literal[15,30,60,1440]|None=None


class HedgeChoice(TwinComparison):
    horizon:Literal[15,30,60,1440]|None=None


def hedge_view(q,request):
    frozen=frozen_comparison(q,request)
    try:
        if q.scenario=="analysis" and q.horizon in (None,frozen[4]["history"]["horizon"]):
            return frozen[4]
        return frozen[3].view(q.scenario,q.horizon)
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from exc


@router.post("/hedging/compare")
def compare_hedges(q:HedgeCase,request:Request):
    return hedge_view(q,request)


@router.post("/hedging/account")
def hedge_account(q:HedgeChoice,request:Request):
    frozen=frozen_comparison(q,request)
    view=hedge_view(q,request)
    row=view["rows"].get(q.candidate)
    if row is None:raise HTTPException(422,"선택한 충격에서 검토한 주문을 선택하세요.")
    trades=row["changes"]
    sequence=row["execution"].get("sequence") or list(trades)
    return frozen[1].compare(q.candidate,q.scenario,selected_trades=(trades,sequence))


class JournalAccount(Input):
    snapshot_id:str|None=Field(default=None,min_length=16,max_length=64)


class JournalEntry(JournalAccount):
    id:str=Field(pattern=r"^[a-f0-9]{64}$")


class PolicyUpdate(JournalAccount):
    limits:AccountLimits
    prior:str|None=Field(default=None,pattern=r"^[a-f0-9]{64}$")


@router.post("/limits/read")
def read_limits(q:JournalAccount,request:Request):
    with journal_access():limits=decision_log.saved_policy(journal_owner(q,request))
    return dict(limits=limits,version=decision_log.key_for(limits) if limits else None)


@router.post("/limits/save")
def save_limits(q:PolicyUpdate,request:Request):
    try:
        with journal_access():return {"version":decision_log.save_policy(journal_owner(q,request),q.limits.model_dump(),q.prior)}
    except ValueError as exc:raise HTTPException(409,str(exc)) from exc


class CalibrationRequest(Input):
    source:Literal["walk_forward","nh_archive","nh_live"]="walk_forward"
    horizon:Literal[15,30,60,1440]=15
    symbol:Literal["MNQ","MES"]="MNQ"
    method:Literal["selected","ewma","historical","lightgbm"]="selected"
    hour:int|None=Field(default=None,ge=0,le=23)
    version:str|None=Field(default=None,max_length=96)


@router.post("/forecast/calibration")
def forecast_calibration(q:CalibrationRequest,request:Request):
    from . import forecast_review
    local(request)
    if q.source!="walk_forward" and (q.horizon!=15 or q.method!="selected"):
        raise HTTPException(422,"관측 원장에는 발행된 15분 적용 모델만 저장합니다.")
    with journal_access():
        return forecast_review.evaluate(q.source,q.horizon,q.symbol,q.method,q.hour,q.version)


def journal_owner(q,request):
    local(request)
    if not q.snapshot_id:return "synthetic"
    with cache_lock:snapshot=cache.get(q.snapshot_id)
    if not snapshot or not snapshot.get("_binding"):raise HTTPException(410,"기록을 보려면 같은 NH 모의계좌를 다시 조회하세요.")
    return decision_log.owner(snapshot)


def journal_basis(q,request,with_evidence=False):
    frozen=frozen_comparison(q,request)
    view=hedge_view(q,request)
    principal,basis=frozen[6]
    if principal is None:raise HTTPException(409,"공식 계좌를 확인할 수 없습니다. 계좌를 다시 조회하세요.")
    case=frozen[3].available_cases()[view["scenario"]]
    ctx=decision_log.context(basis,view,case)
    if with_evidence:
        from .dependency_graph import build_graph
        dep=frozen[2];twin=frozen[1]
        state=twin.state({},case)
        ctx["risk_evidence"]=dict(score=dep.score(state,case),
            graph=build_graph(twin,view["scenario"],state,dep.context,dep.current))
    return principal,ctx,view


@contextmanager
def journal_access():
    try:yield
    except (OSError,sqlite3.Error) as exc:
        raise HTTPException(503,"이 PC의 분석 기록 저장소에 접근할 수 없습니다.") from exc


@router.post("/records/change")
def risk_change(q:HedgeCase,request:Request):
    with journal_access():return {"change":decision_log.check(*journal_basis(q,request))}


@router.post("/records/save")
def save_decision(q:HedgeChoice,request:Request):
    try:
        with journal_access():return decision_log.save(*journal_basis(q,request,with_evidence=True),q.candidate)
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc


@router.post("/records/list")
def list_decisions(q:JournalAccount,request:Request):
    with journal_access():return {"entries":decision_log.index(journal_owner(q,request))}


@router.post("/records/read")
def read_decision(q:JournalEntry,request:Request):
    with journal_access():value=decision_log.read(journal_owner(q,request),q.id)
    if value is None:raise HTTPException(404,"이 계좌에서 저장한 분석 기록이 없습니다.")
    return value


@router.post("/records/scenarios")
def compare_saved_scenarios(q:JournalEntry,request:Request):
    with journal_access():items=decision_log.comparable(journal_owner(q,request),q.id)
    if items is None:raise HTTPException(404,"해당 계좌의 저장 기록을 찾을 수 없습니다.")
    return {"scenarios":items}


@router.post("/records/report")
def download_decision(q:JournalEntry,request:Request):
    from .risk_report import html_report
    doc=read_decision(q,request)
    return Response(html_report(doc),media_type="text/html",headers={
        "Content-Disposition":'attachment; filename="PineGuard-risk-'+q.id[:12]+'.html"',
        "Cache-Control":"no-store","X-Content-Type-Options":"nosniff"})


class ScenarioReplay(JournalEntry):
    scenario_id:str=Field(pattern=r"^[a-f0-9]{64}$")


@router.post("/records/reapply")
def apply_saved_scenario(q:ScenarioReplay,request:Request):
    try:
        with journal_access():result=decision_log.reapply(journal_owner(q,request),q.id,q.scenario_id)
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc
    if result is None:raise HTTPException(404,"이 계좌의 기준 기록과 시나리오를 선택하세요.")
    return result


class HedgeExplain(HedgeChoice):
    background:bool=False


@router.post("/hedging/explain")
def explain_hedge(q:HedgeExplain,request:Request):
    view=hedge_view(q,request)
    try:
        return hedge_explanation(view,q.candidate,use_model=True,background=q.background)
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from exc


@lru_cache(maxsize=1)
def studies():
    policies=json.loads((ROOT/"results/paired-policies.json").read_text(encoding="utf-8"))
    policies.pop("records")
    forecast=json.loads((ROOT/"results/forecast.json").read_text(encoding="utf-8"))
    paths=json.loads((ROOT/"results/projection-validation.json").read_text(encoding="utf-8"))
    monitoring=json.loads((ROOT/"results/market-monitor-study.json").read_text(encoding="utf-8"))["summary"]
    return dict(policies=policies,forecast=forecast,paths=paths,monitor=monitoring)

@router.get("/catalogue")
def catalogue():
    return dict(scenarios=[preset(c) for c in SCENARIOS],events={k:v["title"] for k,v in exposure.EVENTS.items()},study=studies(),contracts=PRODUCTS)

@router.post("/interpret")
def interpret(q:Question):
    themes=exposure.theme_in(q.question)
    if themes:
        return dict(intent="scenario" if len(themes)==1 else "clarify",method="사건 사전",model_label=None,
                    scenario=None,event_ids=themes,requires_context=True)
    try:return parse(q.question)
    except ValueError as e:raise HTTPException(422,str(e)) from e

def local(request):
    host=request.url.hostname
    origin=request.headers.get("origin")
    if host not in ("localhost","127.0.0.1","::1") or (origin and urlsplit(origin).netloc!=request.url.netloc):
        raise HTTPException(403,"PC의 로컬 NH 프로그램에서 열어 주세요.")
    if request.headers.get("content-type","").split(";")[0]!="application/json":
        raise HTTPException(415,"JSON 요청이 필요합니다.")

def paper_command(command,payload=None):
    root=nh_root()
    worker=ROOT/"twin/paper_worker.py"
    if getattr(sys,"frozen",False):
        worker=Path(sys.executable).parent/"src/twin/paper_worker.py"
        if not worker.is_file():worker=root/"submission/week08/twin/paper_worker.py"
    python=root/".venv/Scripts/python.exe"
    if not python.is_file():raise ValueError("NH Python 실행 환경이 필요합니다.")
    env=dict(os.environ,NH_PROJECT=str(root))
    env.pop("NH_REPLAY",None)
    run=subprocess.run([str(python),"-B",str(worker),command],cwd=root,env=env,capture_output=True,
                       input=json.dumps(payload).encode() if payload is not None else None,
                       timeout=100,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    if run.returncode:raise ValueError("NH 모의계좌를 읽지 못했습니다. 모의 인증 설정과 NH 응답을 확인하세요.")
    result=json.loads(run.stdout.decode("utf-8"))
    if "refused" in result:raise HTTPException(409,result["refused"])
    return result

def account_read():return paper_command("read")

class Prepare(Input):
    report_id:str=Field(min_length=1,max_length=64)
    candidate:Literal["full","half","adjust","hedge","trim","reduce_existing","cash"]

class PlanId(Input):
    id:str=Field(pattern="^[a-f0-9]{64}$")

class Approval(PlanId):
    index:int=Field(ge=0,le=1)
    contract:Literal["MNQZ26","MESZ26"]
    delta:int=Field(strict=True)
    approved:Literal[True]

def prepare_spec(spec):
    pid=hashlib.sha256(json.dumps(spec,sort_keys=True).encode()).hexdigest()
    return execute_command("prepare",dict(id=pid,spec=spec))


class AgentReview(HedgeChoice):
    confirmed:Literal[True]


@router.post("/hedging/prepare")
def prepare_hedge(q:AgentReview,request:Request):
    frozen=frozen_comparison(q,request)
    search=frozen[3]
    view=hedge_view(q,request)
    try:spec=agent_spec(search,view,q.candidate,frozen[5])
    except ValueError as e:raise HTTPException(422,str(e)) from e
    if spec["expires"]<=time.time():raise HTTPException(410,"공식 계좌 시점이 만료되었습니다. 다시 조회하세요.")
    return prepare_spec(spec)


def execute_command(command,body):
    try:return paper_command(command,body)
    except (OSError,ValueError,subprocess.TimeoutExpired) as e:
        raise HTTPException(503,"NH 응답을 확인할 수 없습니다. 실행 기록에서 접수 상태를 조회하세요.") from e

@router.post("/orders/prepare")
def prepare(x:Prepare,request:Request):
    local(request)
    with cache_lock:report=reports.get(x.report_id)
    if not report or report["expires"]<=time.time():raise HTTPException(410,"공식 모의계좌에서 주문을 다시 분석하세요.")
    if x.candidate not in report["choices"]:raise HTTPException(422,"실행할 주문이 있는 후보를 선택하세요.")
    spec={k:v for k,v in report.items() if k not in ("choices","expectations")}
    spec.update(candidate=x.candidate,legs=report["choices"][x.candidate],expected=report["expectations"][x.candidate])
    return prepare_spec(spec)

@router.post("/orders/approve")
def approve(x:Approval,request:Request):
    local(request)
    return execute_command("approve",x.model_dump())

@router.post("/orders/status")
def order_status(x:PlanId,request:Request):
    local(request)
    return execute_command("status",x.model_dump())

@router.post("/account")
def account(request:Request):
    local(request)
    if not reader_lock.acquire(blocking=False):raise HTTPException(409,"계좌를 조회하고 있습니다.")
    try:
        data=account_read()
        key=secrets.token_urlsafe(24)
        with cache_lock:
            cache[key]=data
            while len(cache)>8:cache.popitem(last=False)
        scope=decision_log.owner(data) if data.get("_binding") else None
        return dict(id=key,preference_scope=scope,snapshot={k:v for k,v in data.items() if k not in ("bars","_binding")})
    except (OSError,ValueError,subprocess.TimeoutExpired) as e:
        raise HTTPException(503,"NH 모의계좌 조회 실패 · 인증과 네트워크를 확인하고 다시 조회하세요.") from e
    finally:reader_lock.release()

def observed_series(snap):
    by_time={s:{b["timestamp"]:Bar(**b) for b in snap["bars"].get(s,[])} for s in SYMBOLS}
    times=sorted(t for t in by_time["MNQ"].keys() & by_time["MES"].keys() if t/1000+60<=snap["asof"])
    return {s:[by_time[s][t] for t in times] for s in SYMBOLS}


def live_series(snap,series=None):
    series=observed_series(snap) if series is None else series
    bars=series["MNQ"]
    if not bars or snap["asof"]-bars[-1].timestamp/1000>180:return None
    start=len(bars)-1
    while start and bars[start].timestamp-bars[start-1].timestamp==60000:start-=1
    if len(bars)-start<21:return None
    return {s:series[s][start:] for s in SYMBOLS}

def policy_for(x):
    return dict(margin_limit_pct=x.margin_limit_pct,position_policy=x.model_dump(
        include={"gross_contracts","mnq_notional","mes_notional","stress_cap"},exclude_none=True))


def read_snapshot(x,request):
    if x.snapshot_id:
        local(request)
        with cache_lock:snap=cache.get(x.snapshot_id)
        if snap is None:raise HTTPException(410,"계좌를 다시 조회하세요.")
        if not isinstance(snap["equity"],(int,float)) or snap["equity"]<=0:raise HTTPException(422,"양수인 공식 평가액이 필요합니다.")
        if snap["unsupported"]:raise HTTPException(422,"분석 범위 밖의 보유 월물이 있어 전체 계좌 손실을 계산할 수 없습니다.")
        if snap.get("mixed_positions"):raise HTTPException(422,"동일 월물의 매수·매도 잔고가 함께 있어 순포지션 증거금으로 평가할 수 없습니다.")
        if snap.get("_binding"):
            with journal_access():policy=decision_log.saved_policy(decision_log.owner(snap))
            if not decision_log.matches_policy(policy,x.model_dump()):
                raise HTTPException(409,"저장된 계좌 한도가 달라졌습니다. 계좌 설정을 다시 여세요.")
        return dict(snap,**policy_for(x))
    if x.day not in valid_days() or not 20<=x.minute<=110 or x.minute>=len(paired(x.day)[x.symbol]):
        raise HTTPException(422,"보관 거래일과 시각을 선택하세요.")
    return dict(archive_snapshot(x.day,x.minute,{"MNQ":x.mnq,"MES":x.mes},x.equity),**policy_for(x))


def market_context(x,snap):
    issues=[]
    if x.snapshot_id:
        if snap["pending"]:issues.append("미체결 주문 수량 대조 필요")
        if any(not -1<=time.time()-q["timestamp"]<=8 for q in snap["quotes"].values()):issues.append("호가 유효시간 경과")
        if time.time()-snap["asof"]>30:issues.append("계좌 재조회 필요")
        seq=live_series(snap);i=len(seq["MNQ"])-1 if seq else 0
        if seq is None:issues.append("최근 공통 분봉 부족")
    else:
        seq=paired(x.day);i=x.minute
    at=datetime.fromtimestamp(seq["MNQ"][i].timestamp/1000,ZoneInfo("America/New_York")) if seq else None
    day=at.date().isoformat() if at else datetime.fromtimestamp(snap["asof"],ZoneInfo("America/New_York")).date().isoformat()
    stats=statistics_map(seq,i) if seq else {"rho":None,"n":0,"beta_mnq_on_mes":None,"regimes":{},"vol_ratio":{}}
    fc=predict(seq,i,day) if at and stats["n"]==20 and 570<=at.hour*60+at.minute<=665 else None
    return seq,i,at,day,stats,fc,issues


def chart_history(series,index,asof):
    """Use the close time of each completed NH bar. The projection starts at the snapshot."""
    history=dict(minutes=[],times=[],prices={s:[] for s in SYMBOLS},candles={s:[] for s in SYMBOLS})
    if not series:return history
    origin=int(asof)
    for j in range(max(0,index-239),index+1):
        closed=series["MNQ"][j].timestamp//1000+60
        if closed>origin:continue
        for symbol in SYMBOLS:
            bar=series[symbol][j]
            history["candles"][symbol].append(dict(time=closed,open=bar.open,high=bar.high,low=bar.low,close=bar.close))
            if closed<origin:history["prices"][symbol].append(bar.close)
        if closed<origin:
            history["minutes"].append((closed-origin)/60)
            history["times"].append(closed)
    return history


def analyze_report(x,snap,market,allow_execution=False,question="",expected=None):
    seq,i,at,day,stats,fc,issues=market
    account_asof=snap["asof"]
    snap=dict(snap,**policy_for(x))
    origin=None
    if x.trace_id and x.include_order:
        with cache_lock:origin=trade_sources.get(x.trace_id)
        if not origin or (origin.get("snapshot_id") and origin["snapshot_id"]!=x.snapshot_id) or any(origin[k]!=getattr(x,k) for k in ("day","minute","lots","direction","symbol")):
            raise HTTPException(409,"거래 대조 원본과 주문 입력이 달라졌습니다. 신호를 다시 선택하세요.")
    scenario=x.scenario
    samples=prior_samples(market)
    if scenario.price_source=="conditional":
        if not scenario.signal:raise HTTPException(422,"질문의 시장 영향 조건을 다시 분석하세요.")
        try:
            scales,amplitude=conditional_outlook.magnitude_scales(samples,scenario.signal,scenario.severity=="severe",market_scales(market),scenario.event_id,day)
            expected_moves=conditional_outlook.center(samples,scenario.signal,scenario.severity=="severe",scales)
        except ValueError as exc:raise HTTPException(422,str(exc)) from exc
        if any(abs(expected_moves[s]*100-getattr(scenario,s.lower()+"_pct"))>1e-7 for s in SYMBOLS):
            raise HTTPException(409,"시세 또는 전망 조건이 달라졌습니다. 현재 기준으로 다시 분석하세요.")
    watched=None
    if scenario.price_source=="monitor":
        context,watched=observation(scenario.observation_id)
        if (x.model_dump(exclude={"scenario"})!=context.model_dump(exclude={"scenario"})
                or scenario!=Scenario(**monitor.scenario(watched),observation_id=scenario.observation_id)):
            raise HTTPException(409,"계좌 또는 이슈 경로가 달라졌습니다. 현재 이슈를 다시 여세요.")
        snap=dict(snap,asof=watched["asof"])
    if scenario.code not in SCENARIOS or (scenario.event_id and scenario.event_id not in exposure.EVENTS):raise HTTPException(422,"시나리오 조건을 확인하세요.")
    sc=preset(scenario.code)
    sc.update(instruments={"MNQ":scenario.mnq_pct/100,"MES":scenario.mes_pct/100},
              slippage_ticks=scenario.ticks,margin_factor=scenario.margin_factor,requires_confirmation=not allow_execution)
    if scenario.event_id:
        sc["label"]=exposure.EVENTS[scenario.event_id]["title"]
    elif scenario.price_source=="conditional":sc["label"]=scenario.subject or "조건부 시장 전망"
    elif scenario.price_source=="linked":
        sc["label"]=f'{scenario.driver} 변동에 따른 두 지수 경로'
    elif scenario.price_source in ("input","model"):
        sc["label"]=" · ".join(s+(" 상승" if v>0 else " 하락" if v<0 else " 보합") for s,v in sc["instruments"].items())
    if watched:sc["label"]=watched["title"]
    requested={x.symbol:x.direction*x.lots} if x.include_order else {}
    sc["fixed_direction"]=True
    similar=[]
    result=(alternatives(snap,x.symbol,x.direction,x.lots,sc,x.budget,x.leverage,opposing_positions=True,cost_budget=x.cost_budget) if x.include_order
            else portfolio_alternatives(snap,sc,x.budget,x.leverage,cost_budget=x.cost_budget))
    if issues:
        result.update(selection="hold",reason=" · ".join(issues)+" · 실행 판단 보류")
    plans=result["plans"];full=plans["full"]
    exits={s:-n for s,n in snap["qty"].items() if n}
    flat=book(snap,exits,sc,x.budget,x.leverage)
    flat.update(order=list(exits),retained=0.,worst=shock_envelope(flat),risk_reduction=round(full["loss"]-flat["loss"],2))
    plans["cash"]=flat
    scores={k:fragility(v,snap,x.budget,stats,fc) for k,v in plans.items()}
    archive_minute=(at.hour*60+at.minute-550) if at else None
    if archive_minute is not None and 20<=archive_minute<=110:
        for distance,prior in nearest(at.date().isoformat(),archive_minute,window_features(seq,i)):
            similar.append(dict(day=prior,distance=round(distance,3),
                outcomes={k:walk(snap,prior,archive_minute,plans[k]) for k in (names if x.include_order else plans) if x.include_order or k!="full"}))
    biggest=max(SYMBOLS,key=lambda s:-full["contribution"][s])
    reference=f"전략 주문 {x.lots}계약 반영" if x.include_order else "현재 보유 유지"
    explanation=(f"{reference} 시 이 가정에서 계좌 손익은 {full['pnl']:,.2f} USD입니다. "
        f"{biggest}의 기여 손익은 {full['contribution'][biggest]:,.2f} USD이고 왕복 거래비용은 {full['cost']:,.2f} USD입니다.")
    heatmap=[]
    for code in SCENARIOS:
        row=book(snap,full["changes"],preset(code),x.budget,x.leverage)
        heatmap.append(dict(label=SCENARIOS[code][0],contribution=row["contribution"],pnl=row["pnl"]))
    projection=project(snap,plans,sc,fc,day,archive_minute if archive_minute is not None and 20<=archive_minute<=115 else None,x.budget)
    advice=assessment.select_response(result,projection,issues,question,x.cost_budget,x.budget)
    selected=plans[advice["key"]]
    selection=(advice["key"],selected["qty"],selected["changes"],selected["order"],selected["cost"],selected["pnl"],snap["asof"])
    if expected is not None and (issues or expected!=selection):
        raise HTTPException(409,"계좌·시세 또는 대응안이 달라졌습니다. 최신 계좌에서 다시 분석하세요.")
    try:attribution=exposure.attribution(sc,result,stats,samples,scenario.event_id,scenario.severity,scenario.price_source,scenario.historical_case)
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc
    if attribution["event"]:
        attribution["event"].update(assessment.event_study.contextual_event(scenario.event_id,scenario.subject))
    if scenario.price_source=="conditional":
        case=conditional_outlook.minute_case(day,archive_minute,snap,plans,x.budget,scenario.signal,scenario.severity=="severe",scales)
        if attribution["event"]:
            attribution["event"].update(hypothesis=scenario.signal.mechanism,basis=dict(kind="conditional",count=case["samples"]),rule="경제적 전제에 따른 조건부 중앙 경로")
    else:
        case=exposure.event_paths(attribution["event"],snap,day,archive_minute,samples,plans,x.budget)
    daily_watch=bool(watched and watched.get("period")=="1d")
    if scenario.target_minutes==1440 and not daily_watch:
        raise HTTPException(422,"하루 충격에는 확인된 일봉 또는 기간별 시나리오가 필요합니다.")
    if watched and not daily_watch:
        case=monitor.market_case(watched,snap,plans,x.budget)
    if scenario.price_source=="archive" and not case:
        raise HTTPException(422,"저장된 사건 경로와 현재 가격 조건이 다릅니다. 시나리오를 다시 분석하세요.")
    timed=scenario.target_minutes in (30,60)
    if timed:
        if scenario.price_source not in ("input","linked") or (scenario.price_source=="linked" and not scenario.driver):
            raise HTTPException(422,"끝값을 지정한 시나리오의 월물과 기간을 확인하세요.")
        rows=market_outlook.terminal_windows(day,market_outlook.clock_minute(at.timestamp()+60) if at else None,scenario.target_minutes)
        try:
            case=market_outlook.terminal_case(rows,scenario.target_minutes,scenario,snap,plans,x.budget)
        except ValueError as exc:raise HTTPException(422,str(exc)) from exc
        if scenario.price_source=="linked":
            other=next(s for s in SYMBOLS if s!=scenario.driver)
            if abs(case["reference"][other][-1]-snap["marks"][other]*(1+sc["instruments"][other]))>.011:
                raise HTTPException(422,"지정 기간의 두 지수 연동 조건을 다시 분석하세요.")
    elif scenario.price_source=="linked":
        if not scenario.driver:raise HTTPException(422,"기준 지수 정보가 필요합니다.")
        try:case=linked_paths(snap,day,archive_minute,scenario.driver,100*sc["instruments"][scenario.driver],samples,plans,x.budget)
        except ValueError as exc:raise HTTPException(422,str(exc)) from exc
        if abs(100*sc["instruments"][case["other"]]-case["change_pct"])>1e-7:
            raise HTTPException(422,"시장 자료가 달라졌습니다. 시나리오를 다시 분석하세요.")
    portfolio=assessment.portfolio_response(snap,result,advice,attribution,issues,x.include_order,x.cost_budget,x.budget)
    rationale=assessment.market_reason(sc,attribution["event"],None if watched or timed or scenario.price_source=="conditional" else case,projection,fc,"input" if timed else scenario.price_source)
    if scenario.price_source=="conditional":
        rationale["scenario"]=conditional_outlook.brief(scenario.signal,scenario.subject,scenario.event_id,case["samples"],case["available"],case["through"])
        if amplitude:rationale["scenario"]["amplitude"]=amplitude
        if fc and market_scales(market):
            rationale["scenario"]["volatility"]={s:dict(rv=fc["symbols"][s]["rv"]["value"],method=fc["symbols"][s]["rv"]["method"]) for s in SYMBOLS}
            rationale["scenario"]["trained_through"]=fc["known_through"]
    if scenario.subject:
        rationale["scenario"].update(subject=scenario.subject,analogy=scenario.analogy)
        rationale["scenario"]["related"]=assessment.event_study.related_sources(scenario.subject,int(snap["asof"]))
    if scenario.secondary_event:
        secondary=exposure.EVENTS[scenario.secondary_event]
        alt=exposure.event_basis(scenario.secondary_event,scenario.severity,samples)
        rationale["scenario"]["secondary"]=dict(title=secondary["title"],channel=secondary["channel"],moves=alt["returns"])
    if timed:
        h=scenario.target_minutes
        event=attribution.get("event")
        rationale["scenario"].update(title=f"{h}분 후 가격 조건",channel=event["channel"] if event else "질문에 담긴 가격 조건 → 두 지수의 분봉 → 계좌 손익",
                     mechanism=(event["hypothesis"]+" " if event else "")+
                     f"입력한 등락률은 +{h}분 종가에 적용합니다. 과거 경로의 분 단위 등락을 보존하면서 마감 가격에 맞춰 조정합니다."+
                     (f" {scenario.driver}와 다른 지수의 동행 관계는 같은 {h}분 구간에서 추정했습니다." if scenario.driver else ""),
                     basis=f'현재 시점 이전 {case["samples"]}개 거래일을 사용했습니다. 시간대를 최대 {case["max_shift_minutes"]}분 앞당긴 과거 구간도 포함합니다.',
                     caveat="해당 가격을 가정했을 때의 경로이며 그 가격의 발생 확률은 계산하지 않습니다.")
    if watched:
        rationale["scenario"]=monitor.explanation(watched)
        attribution["observation"]=rationale["scenario"]
        attribution["issue_comparison"]=monitor.compare_responses(watched,result,x.budget,x.cost_budget)
    elif scenario.event_id in ("us_rates","rate_cut","cpi_hot","cpi_cool"):
        rationale["scenario"]["release_comparison"]=monitor.prior_releases(
            "cpi" if scenario.event_id.startswith("cpi_") else "statement",snap,full,selected)
    attribution["hedge_effect"]=None
    if result["hedge_available"]:
        hedged=plans["hedge"]
        leg=next(s for s in SYMBOLS if s!=x.symbol) if x.include_order else next(iter(hedged["changes"]))
        attribution["hedge_effect"]=exposure.hedge_effect(snap,sc,hedged,leg,x.budget,x.leverage,attribution["tests"],samples)
    explanation_id=remember(explanations,explanation_facts(dict(result,selection=advice["key"]),issues,x.include_order))
    report_id=None
    review_id=None
    if not allow_execution and not issues:
        review_id=remember(reviews,(time.monotonic()+300,x,question,selection))
    official=None
    if origin and origin.get("origin")=="pine_nh" and time.time()-origin["bar_close"]>=60:
        issues=[*issues,"Pine 신호 완료 후 다음 분봉이 마감됨 · 현재 신호 재조회"]
    if x.snapshot_id and snap.get("_binding") and not issues:
        official=dict(account=snap["_binding"],initial=dict(snap["qty"]),snapshot_id=x.snapshot_id,
                      scenario=sc,budget=x.budget,cost_budget=x.cost_budget,**policy_for(x),leverage=x.leverage,expires=account_asof+300,requested=requested,origin=origin)
    if official and origin and origin.get("origin")=="pine_nh":official["expires"]=min(official["expires"],origin["bar_close"]+60)
    if allow_execution and official:
        choices={k:[[s,v["changes"][s]] for s in v["order"]] for k,v in plans.items()
                 if v["changes"] and not v["broker_limits"] and (not v["breaches"] or k in ("trim","reduce_existing","cash"))
                  and not v.get("policy_breaches") and not any(msg.startswith("증거금 사용률") for msg in v["breaches"])
                 and (k!="hedge" or result["hedge_available"])
                 and (v["worst"]<=x.budget or k in ("trim","reduce_existing","cash"))
                 and (x.cost_budget is None or v["cost"]<=x.cost_budget)}
        expectations={k:order_expectations(snap,plans[k]["changes"],sc,case_label=sc["label"]) for k in choices}
        report_id=remember(reports,dict(official,choices=choices,expectations=expectations))
    prior_bars=chart_history(seq,i,snap["asof"])
    aligned_bar=bool(seq and 0<=snap["asof"]-(seq["MNQ"][i].timestamp/1000+60)<60)
    tails=market_outlook.tails(day,at,snap,projection,case,watched,scenario.signal if scenario.price_source=="conditional" else None,scenario.severity=="severe")
    reference=period_analysis.matching_reference(case,snap,sc["instruments"],tails.get("stress"))
    twin=AccountTwin(snap,plans,advice["key"],sc,stats if aligned_bar else {},x.budget,x.leverage,x.include_order,result["hedge_available"],origin,
                     reference_path=reference)
    market_risk=forecast_log.assess(x,snap,seq,i,day)
    twin.set_risk_forecast(market_risk)
    counterfactual=twin.compare()
    dependency=DependencyAnalysis(twin,seq,i,fc,analysis_context(scenario,attribution["event"],case,watched,fc if aligned_bar else None))
    search=HedgeSearch(twin,samples,x.cost_budget,issues,(dependency.current or {}).get("beta"),
                       analysis_horizon=scenario.target_minutes,fixed_horizon=timed or scenario.price_source!="input")
    hedging=search.view()
    bar_at=seq["MNQ"][i].timestamp/1000+60 if seq else None
    basis=decision_log.origin(snap,x,account_asof,bar_at,watched,market_risk,origin,fc)
    principal=decision_log.owner(snap) if snap["source"]!="NH paper REST" or snap.get("_binding") else None
    twin_key=remember(account_twins,(time.monotonic()+300,twin,dependency,search,hedging,official,(principal,basis)))
    term_ctx=term_market.context(day,snap["marks"],sc["instruments"],scenario.event_id,scenario.severity,label=sc["label"],
                                 calibrate_event=scenario.price_source not in ("input","linked","monitor"),subject=scenario.subject,analogy=scenario.analogy,
                                 selected=scenario.historical_case,secondary=scenario.secondary_event,asof=snap["asof"],signal=scenario.signal.model_dump() if scenario.price_source=="conditional" else None)
    if daily_watch:term_ctx["session"]=term_market.session_basis(watched)
    term_ctx["holdings"]=dict(snap["qty"])
    account_binding={k:snap[k] for k in ("asof","source","marks")}
    return dict(source=snap["source"],asof=snap["asof"],scenario=sc,requested=requested,heatmap=heatmap,term_key=register_market_path(term_ctx,account_binding),
        session_case=daily_watch,
        display_horizon=scenario.target_minutes if timed else None,
        can_review_hedge=bool(official),market_risk=market_risk,counterfactual=counterfactual,counterfactual_key=twin_key,hedging=hedging,
        risk_dependency=dependency.view("full" if x.include_order else "hold","analysis",hedging),scores_version="legacy_weighted_v1",
        market_tails=tails,
        projection=projection,market_history=prior_bars,market_case=case,
        period_reference=(dict(day=reference["day"],minutes=reference["minutes"],horizons=[reference["minutes"],*reference["extensions"]],kind="conditional")
                          if reference and reference.get("kind")=="conditional" else {k:reference[k] for k in ("day","minutes")} if reference else None),
        market_reason=rationale,price_source=scenario.price_source,portfolio=portfolio,
        advice=advice,exposure=attribution,include_order=x.include_order,budget=x.budget,
        fill_stages={k:fill_stages(snap,v,sc,x.budget,x.leverage) for k,v in plans.items()},
        explanation_id=explanation_id,
        review_id=review_id,execution_report=report_id,execution_candidates=list(choices) if report_id else [],origin=origin,
        snapshot={k:v for k,v in snap.items() if k not in ("bars","journal","account_orders","_binding")},issues=issues,
        plans=result,boundaries={k:loss_boundary(v,x.budget) for k,v in plans.items()},
        scores=scores,statistics=stats,forecast=fc,similar=similar,explanation=explanation,
        evidence="NH 보관 시세 · 합성 입력 계좌" if not x.snapshot_id else "NH 공식 모의계좌 조회 시점",
        forecast_asof=bar_at)


@router.post("/analyze")
def analyze(x:Analysis,request:Request):
    snap=read_snapshot(x,request)
    return analyze_report(x,snap,market_context(x,snap),allow_execution=True)


@router.post("/reconfirm")
def reconfirm(q:SignalKey,request:Request):
    local(request)
    with cache_lock: review=reviews.get(q.key)
    if not review or time.monotonic()>=review[0]:
        raise HTTPException(410,"검토한 대응안이 만료되었습니다. 다시 분석하세요.")
    _,x,question,selection=review
    snap=read_snapshot(x,request)
    return analyze_report(x,snap,market_context(x,snap),allow_execution=True,question=question,expected=selection)


def market_scales(market):
    at,day,fc=market[2],market[3],market[5]
    return forecast_scales(historical_paths(day,at.hour*60+at.minute-550),fc) if at and fc else {}


def prior_samples(market):
    at,day=market[2],market[3]
    return exposure.observed_pairs(day,at.hour*60+at.minute-550 if at else None)


@router.post("/event-preview")
def event_preview(q:EventRequest,request:Request):
    local(request)
    if q.event_id not in exposure.EVENTS:raise HTTPException(422,"분석할 사건을 확인하세요.")
    snap=read_snapshot(q.context,request)
    market=market_context(q.context,snap)
    try:scenario=exposure.event_scenario(q.event_id,q.severity,prior_samples(market))
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc
    x=q.context.model_copy(update={"scenario":Scenario(**scenario)})
    return dict(scenario=scenario,analysis=analyze_report(x,snap,market))


VALIDATION_FILES={"integrated-study.json","integration-faults.json","integration-nh.json",
                  "integration-inputs.zip","integration-decisions.jsonl.gz","market-risk15-forward.json","paper-roundtrip.json"}

@router.get("/validation/integrated")
def integrated_validation():
    def receipt(name):
        path=ROOT/"results"/name
        return json.loads(path.read_text("utf-8")) if path.is_file() else None
    study=receipt("integrated-study.json")
    if study is None:raise HTTPException(503,"통합 비교 실험 결과를 먼저 생성하세요.")
    files={n for n in VALIDATION_FILES if (ROOT/"results"/n).is_file()}
    if "integration-inputs.zip" in study.get("artifacts", {}):
        files.add("integration-inputs.zip")
    return dict(study=study,faults=receipt("integration-faults.json"),official=receipt("integration-nh.json"),order_check=receipt("paper-roundtrip.json"),
                files=sorted(files))

@router.get("/validation/file/{name}")
def validation_file(name:str):
    if name not in VALIDATION_FILES:raise HTTPException(404)
    path=ROOT/"results"/name
    if path.is_file():return FileResponse(path,filename=name)
    if name != "integration-inputs.zip":raise HTTPException(404)
    # The public checkout stores each input once. Recreate the original ZIP on download.
    from .integrated_study import inputs
    try:
        digest=json.loads((path.parent/"integrated-study.json").read_text("utf-8"))["artifacts"][name]
        payload=inputs()
    except (OSError,KeyError,ValueError) as exc:
        raise HTTPException(503,"통합 검증 입력 파일을 확인하세요.") from exc
    if hashlib.sha256(payload).hexdigest()!=digest:
        raise HTTPException(409,"검증에 사용한 원본과 현재 파일의 해시가 다릅니다.")
    return Response(payload,media_type="application/zip",headers={"Content-Disposition":f'attachment; filename="{name}"'})

@router.get("/forecast/validation")
def forecast_validation():
    try:return risk_forecast.validation()
    except (OSError,ValueError):raise HTTPException(503,"15분 예측 검증 자료를 읽을 수 없습니다.")

@router.get("/validation/intraday")
def intraday_validation():
    folder=ROOT/"results/preflight"
    try:
        study=json.loads((folder/"four-arm.json").read_text("utf-8"))
        seal=json.loads((folder/"freeze.json").read_text("utf-8"))
        return dict(source="NH 공식 과거 분봉 · 로컬 모의체결",official_orders=0,
                    run_digest=seal["digest"],dates=sorted(study["regimes"]),
                    groups={k:study["results"][k] for k in study["main"]})
    except (OSError,KeyError,ValueError) as exc:
        raise HTTPException(503,"단타 전략 비교 실험의 검증 파일을 확인하세요.") from exc


class PeriodRequest(Input):
    context:Analysis
    mode:Literal["history","forecast"]
    period:str=Field(min_length=2,max_length=12)
    start:str|None=Field(default=None,pattern=r"^\d{4}-\d{2}-\d{2}$")
    end:str|None=Field(default=None,pattern=r"^\d{4}-\d{2}-\d{2}$")
    reveal:bool=False
    basis:Literal["account","archive"]="account"


@router.post("/periods/analyze")
def analyze_period(q:PeriodRequest,request:Request):
    local(request)
    x=q.context
    if q.basis=="archive" and q.mode!="history":raise HTTPException(422,"시장 자료 기준은 과거 분석에만 사용할 수 있습니다.")
    snap=read_snapshot(x,request) if q.basis=="account" else {"source":"NH 보관 시세 · 시장 단독","asof":None}
    try:
        length=periods.minutes(q.period)
        if q.basis=="archive":
            if length:
                seq=paired(valid_days()[-1]);i=len(seq["MNQ"])-1
                snap["asof"]=seq["MNQ"][i].timestamp/1000+60
            else:
                snap["asof"]=datetime.fromisoformat(term_market.archive()[0]["captured"]).timestamp()
        if (q.start or q.end) and (length or q.mode!="history"):
            raise ValueError("시작일과 종료일은 일봉 과거 분석에서 지정하세요.")
        if q.reveal and (x.snapshot_id or q.mode!="forecast"):
            raise ValueError("실제 결과 대조는 보관 계좌의 과거 예측에서만 사용할 수 있습니다.")
        if q.mode=="history" and not length:
            result=market_history.daily_history(snap["asof"],q.period,q.start,q.end)
        else:
            if q.basis=="account":
                seq=live_series(snap) if x.snapshot_id else paired(x.day)
                i=len(seq["MNQ"])-1 if x.snapshot_id and seq else x.minute
            while seq and i>=0 and seq["MNQ"][i].timestamp/1000+60>snap["asof"]:i-=1
            day=datetime.fromtimestamp(snap["asof"],ZoneInfo("America/New_York")).date().isoformat()
            if q.mode=="history":result=market_history.minute_history(seq,i,q.period)
            else:
                changes={x.symbol:x.direction*x.lots} if x.include_order else {}
                result=period_analysis.forecast(q.period,snap,seq,i,day,changes,q.reveal)
        return {"available":True,**result,"mode":q.mode,"period":q.period,"asof":snap["asof"],"source":snap["source"],"basis_clock":q.basis}
    except ValueError as e:return dict(available=False,mode=q.mode,period=q.period,reason=str(e),asof=snap["asof"],source=snap["source"])


class ShockPeriod(TwinComparison):
    period:str=Field(min_length=2,max_length=12)
    duration:str=Field(min_length=2,max_length=12)
    profile:Literal["step","ramp","recover","reference","outlook"]
    term_key:str|None=Field(default=None,min_length=16,max_length=64)


def scenario_endpoint(q,twin):
    override=None
    if q.term_key:
        with cache_lock:entry=market_paths.get(q.term_key)
        if not entry or entry[0]<=time.monotonic():raise HTTPException(410,"시장 시나리오가 만료되었습니다. 다시 분석하세요.")
        override=entry[2]
        if (q.scenario!="analysis" or not override or "instruments" not in override or
            any(twin.snapshot[k]!=override[k] for k in ("asof","source","marks"))):
            raise HTTPException(409,"종가 조건과 계좌 시점의 시세가 일치하지 않습니다.")
    return override


@router.post("/periods/stress")
def period_stress(q:ShockPeriod,request:Request):
    twin=frozen_comparison(q,request)[1]
    override=scenario_endpoint(q,twin)
    try:return period_analysis.stress(twin,q.candidate,q.scenario,q.period,q.duration,q.profile,override)
    except ValueError as e:raise HTTPException(422,str(e)) from e


class PeriodReview(ShockPeriod):
    confirmed:Literal[True]


@router.post("/periods/prepare")
def prepare_period(q:PeriodReview,request:Request):
    frozen=frozen_comparison(q,request)
    twin,search,official=frozen[1],frozen[3],frozen[5]
    if not official:raise HTTPException(422,"NH 모의계좌 조회가 필요합니다.")
    if official["expires"]<=time.time():raise HTTPException(410,"계좌를 다시 조회하세요.")
    endpoint=scenario_endpoint(q,twin)
    try:
        projected=period_analysis.stress(twin,q.candidate,q.scenario,q.period,q.duration,q.profile,endpoint)
        row=next(r for r in projected["alternatives"] if q.candidate in r["keys"])
        if row["worst"] is None:raise ValueError("만기 이후 보유 조건을 검증할 수 없습니다.")
        if -row["worst"]>twin.budget:raise ValueError("기간 중 예상 손실이 계좌 한도를 초과합니다.")
        view=search.view(q.scenario)
        normalized=lambda changes:{s:n for s,n in changes.items() if n}
        choice=next((key for key,r in view["rows"].items() if normalized(r["changes"])==normalized(row["changes"])),None)
        case=dict(twin.available_cases()[q.scenario],label=projected["label"],instruments=projected["shocks"],duration_minutes=projected["trading_minutes"])
        term=dict(period=q.period,duration=q.duration,profile=q.profile,start=projected["start"],end=projected["end"],
                  trading_minutes=projected["trading_minutes"],terminal=row["terminal"],worst=row["worst"],cost=row["cost"],margin=row["margin"])
        spec=agent_spec(search,view,choice,official,review_case=case,term=term)
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc
    return prepare_spec(spec)


@router.post("/forecast/record")
def forecast_receipt(x:Analysis,request:Request):
    local(request);snap=read_snapshot(x,request)
    seq,i,_,day,_,_,issues=market_context(x,snap)
    result=forecast_log.attach(x,snap,seq,i,day)
    return dict(result,issues=issues,asof=snap["asof"],observer=forecast_log.observer_status() if x.snapshot_id else None)


@router.post("/forecast/start")
def start_market_observer(q:SignalKey,request:Request):
    local(request)
    with cache_lock:snap=cache.get(q.key)
    if not snap or snap.get("source")!="NH paper REST":raise HTTPException(410,"먼저 NH 모의계좌를 조회하세요.")
    forecast_log.follow(lambda:paper_command("risk-bars"))
    return forecast_log.observer_status()


@router.post("/forecast/stop")
def stop_market_observer(request:Request):
    local(request)
    forecast_log.stop()
    return {"running":False}


@router.post("/forecast/replay-result")
def forecast_replay_result(x:Analysis,request:Request):
    local(request)
    if x.snapshot_id:raise HTTPException(422,"미래 구간 열기는 보관 시세 재현에서만 지원합니다.")
    snap=read_snapshot(x,request);seq,i,_,day,_,_,_=market_context(x,snap)
    frozen=forecast_log.attach(x,snap,seq,i,day)
    market,book=frozen["market"],frozen["portfolio"]
    if not market or not book or i+15>=len(seq["MNQ"]):raise HTTPException(422,"대조할 15분 예측·완료봉이 부족합니다.")
    if frozen["ledger"].get("error"):raise HTTPException(503,frozen["ledger"]["error"])
    changes={x.symbol:x.direction*x.lots} if x.include_order else {}
    try:
        history=forecast_log.record("nh_archive",market["due"],seq,None,None,forecast_log.profile_for(book["qty"],changes),
                                    exact_origin=market["origin"],exact_basis=forecast_log.book_basis(book))
    except (OSError,forecast_log.sqlite3.Error):raise HTTPException(503,"예측 기록을 읽을 수 없습니다.")
    row=next((v for v in history["rows"] if v["origin"]==market["origin"] and v["version"]==market["version"]),None)
    if not row or row["status"]!="matched":raise HTTPException(422,"연속된 15분 실제 관측이 부족합니다.")
    return row


@router.post("/outlook/opening")
def opening(x:Analysis,request:Request):
    local(request)
    snap=read_snapshot(x,request)
    series=observed_series(snap) if x.snapshot_id else paired(x.day)
    index=len(series["MNQ"])-1 if x.snapshot_id else x.minute
    asof=series["MNQ"][index].timestamp//1000+60 if index>=0 else snap["asof"]
    marks={s:series[s][index].close for s in SYMBOLS} if index>=0 else snap["marks"]
    day=datetime.fromtimestamp(asof,market_outlook.NY).date().isoformat()
    sample=live_series(snap,series) if x.snapshot_id else series
    last=len(sample["MNQ"])-1 if sample and x.snapshot_id else index
    item=market_outlook.prevailing(sample,last,day,snap["asof"])
    suggested=None
    if item:
        key=remember(observations,(time.monotonic()+1800,x,item))
        suggested={k:item[k] for k in ("title","total","samples","tied","counts","basis","reference")}|{"key":key}
    daily=term_market.prevailing_session(day,snap["asof"])
    if daily:
        key=remember(observations,(time.monotonic()+1800,x,daily))
        daily={k:daily[k] for k in ("title","total","samples","tied","counts","basis","reference","period")}|{"key":key}
    return dict(asof=asof,source=snap["source"],snapshot={"marks":marks},
                market_history=chart_history(series,index,asof),suggestion=suggested,daily_suggestion=daily)


@router.post("/outlook")
def outlook(x:Analysis,request:Request):
    local(request)
    snap=read_snapshot(x,request)
    market=market_context(x,snap)
    moves=assessment.adverse_moves(market[5],dict.fromkeys(SYMBOLS,1))
    if moves:
        x=x.model_copy(update={"scenario":Scenario(code="joint_decline",mnq_pct=moves["MNQ"],mes_pct=moves["MES"],
                                        ticks=x.scenario.ticks,margin_factor=x.scenario.margin_factor,price_source="model")})
    return analyze_report(x,snap,market)
