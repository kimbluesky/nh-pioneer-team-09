"""Thin adapter to the existing NH program, pinned by its Paper class to the official simulation server."""
import asyncio
import hashlib
import json
import math
import os
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone

from assets_prepare import nh_root
from market import PRODUCTS
from nh_indicators import Bar


def existing():
    folder = nh_root()
    sys.path.insert(0,str(folder / "submission/week06/us"))
    import broker
    return broker


class PaperRejected(ValueError):
    """The paper server returned an explicit rejection before assigning an order ID."""

    def __init__(self,message="NH 모의 주문 거부",code=None):
        super().__init__(message)
        self.code=str(code)[:24] if code is not None else None

class Gateway:
    def __init__(self):
        self.sdk = existing()
        key,secret=(os.getenv(n) for n in ("NH_PAPER_APP_KEY","NH_PAPER_APP_SECRET"))
        if bool(key)!=bool(secret):
            raise ValueError("NH 모의 해외 인증 환경변수 쌍을 확인하세요.")
        if key:
            import httpx
            import truststore
            from backend.config import Config,EnvironmentConfig,MarketConfig
            sdk=self.sdk
            env=EnvironmentConfig("paper",sdk.DEFAULT_BASE_URLS["paper"],MarketConfig("paper","domestic","",""),
                                  MarketConfig("paper","overseas",key,secret))
            config=Config("paper",{"paper":env})
            truststore.inject_into_ssl()
            http=httpx.Client(timeout=6)
            class ConfiguredPaper(sdk.Paper):
                def __init__(self):
                    self.authorization=None
                    self.client=sdk.TradeClient(sdk.Session(sdk.LIVE,config,http,sdk.TokenManager(config,client=http)))
            self.port=ConfiguredPaper()
        else:
            self.port = self.sdk.Paper()
        if self.port.client.session.base_url("paper") != self.sdk.DEFAULT_BASE_URLS["paper"]:
            raise ValueError("NH 모의 호스트를 확인하세요.")

    def close(self):
        self.port.close()

    def account(self):
        raw = self.port.call(self.sdk.api.deposit,cur_cd="USD",cvs_div="1")
        d = self.sdk.account.deposit(raw,cur_cd="USD",cvs_div="1")
        items = {i["key"]:i["value"] for i in d["items"]}
        if d["currency"]!="USD":
            raise ValueError("USD 계좌 평가 필요")
        positions = self.port.rows("positions")
        pending = self.port.rows("pending")
        assets=next((g["values"] for g in d.get("groups",[]) if g["key"]=="assets"),[None]*4)
        pending_ids=sorted((str(r.get("date") or ""),str(r.get("id") or "")) for r in pending)
        return dict(asof=time.time(),currency=d["currency"],business_day=d["date"],
                    equity=items["totalAccountValue"],orderable_usd=items["orderable"],
                    margin=items["maintenanceMargin"],daily_realized=items["realisedPl"],
                    unrealized=items["unrealisedPl"],fee=items["fee"],
                    positions=[{k:r.get(k) for k in ("code","side","quantity","closableQuantity","avgPrice","lastPrice","pl","currency","expiry")} for r in positions],
                    deposit_total=assets[0],cash=assets[1],
                    reported_margins={k:items.get(k) for k in ("initialMargin","maintenanceMargin","positionMargin","orderMargin")},
                    pending=len(pending),pending_revision=hashlib.sha256(json.dumps(pending_ids).encode()).hexdigest(),
                    pending_orders=[{k:r.get(k) for k in ("code","side","quantity","filled","remaining","status",
                        "orderType","orderKind","price","stopPrice","validity","date","time")} for r in pending])

    def bars(self,code,start,end):
        return [Bar(t*1000,*v) for t,v in sorted(self.port.bars(code,start,end).items()) if t+60<=end.timestamp()]

    def history(self):
        return self.port.rows("all")

    def order_rejected(self,ref,stamp,code,qty):
        from zoneinfo import ZoneInfo
        zone=ZoneInfo("Asia/Seoul")
        days={datetime.fromtimestamp(t,z).date() for t in (stamp,time.time()) for z in (zone,ZoneInfo("America/New_York"))}
        for day in sorted(days,reverse=True):
            raw=self.port.call(self.sdk.api.order_error,day.strftime("%Y%m%d"))
            errors=self.sdk.account.order_errors(raw)["errors"]
            if any(str(e.get("orderNo") or "").lstrip("0")==ref.lstrip("0")
                   and e.get("code")==code and e.get("quantity")==abs(qty)
                   and e.get("date")==datetime.fromtimestamp(stamp,zone).date().isoformat() for e in errors):
                return True
        return False

    def order_capacity(self,code,side,price):
        """NH publishes total, new and closing quantities separately for each side."""
        api=self.sdk.api
        raw=self.port.call(api.orderable_quantity,code,glb_ord_tp_cd=api.MARKET_PRICE,ord_pric=str(price))
        value=self.sdk.account.orderable_quantity(raw,code=code,side=side)
        return value.get("newQuantity"),value.get("closeQuantity")

    def send(self,code,delta):
        from backend.nh_api.errors import BusinessError
        api = self.sdk.api
        try:
            raw = self.port.call(api.order,code,qt_div_cd=api.NEW,trd_div_cd=self.sdk.account.SIDE_CODE["buy" if delta>0 else "sell"],
                                 glb_ord_tp_cd=api.MARKET_PRICE,ord_qty=str(abs(delta)),ord_pric="0",stop_pric="",org_ord_no=api.NO_ORIGINAL)
        except BusinessError as exc:
            if exc.api_id=="overseas_order":raise PaperRejected("NH 모의 주문 거부",exc.code) from exc
            raise
        if self.sdk.orders.failed(str(raw.get("err_cd") or "").strip()):
            raise PaperRejected("NH 모의 주문 거부",raw.get("err_cd"))
        ref = self.sdk.orders.order_no(raw.get("ord_no"))
        if not ref or not ref.strip("0"):
            raise ValueError("NH 모의 접수번호 확인 필요")
        return ref

    async def listen(self, symbol, consume,seconds=20):
        from backend.realtime.feeds import Feed, quote_patch, book_of, order_event
        from backend.realtime.link import Connection, stream_key
        session = self.port.client.session
        selected = [Feed("overseas",kind,PRODUCTS[symbol]["contract"]) for kind in ("quote","book")]
        selected.append(Feed("overseas","orders"))
        feeds = {stream_key(feed):feed for feed in selected}
        def received(key,raw):
            kind = feeds[key].kind
            parser = {"quote":quote_patch,"book":book_of,"orders":order_event}[kind]
            row = parser(raw,context="overseas")
            if kind=="quote":
                view = {k:row.get(k) for k in ("last","time","change")}
            elif kind=="book":
                view = {k:(row.get(k) or [])[:1] for k in ("bids","asks")}
            else:
                view = {k:row.get(k) for k in ("code","side","status","quantity","filled","remaining")}
            consume(dict(kind=kind,received=time.time(),data=view))
        conn = Connection(market="overseas",environment="paper",base_url=session.base_url("paper"),
                issue_key=lambda:session.tokens.websocket_key("overseas","paper"),
                access_token=lambda:session.tokens.token("overseas","paper").access_token,
                on_data=received,on_state=lambda m,s,d,sym="":consume(dict(kind="status",state=s,received=time.time())))
        try:
            for key,feed in feeds.items():
                await conn.add(key,feed)
            conn.start()
            await asyncio.sleep(seconds)
        finally:
            await conn.stop()


def probe():
    result = dict(time=datetime.now(timezone.utc).isoformat(),environment="NH paper",orders_sent=0,checks={})
    try:
        with closing(Gateway()) as g:
            now = datetime.now(timezone.utc)
            tasks = {"account":lambda:g.account(),"history":lambda:g.history(),
                     "MNQ_minute":lambda:g.bars("MNQZ26",now-timedelta(hours=2),now),
                     "MES_minute":lambda:g.bars("MESZ26",now-timedelta(hours=2),now),
                     "book":lambda:g.port.book("MNQZ26"),
                     "capacity":lambda:g.port.capacity("MNQZ26",1,g.port.book("MNQZ26")["ask"])}
            for name,task in tasks.items():
                try:
                    value=task()
                    ok = bool(value) if name.endswith("minute") else (value["equity"] is not None if name=="account" else True)
                    result["checks"][name] = dict(ok=ok)
                    if name.endswith("minute"):
                        result["checks"][name]["bars"]=len(value)
                except Exception as e:
                    result["checks"][name]=failure(e)
    except Exception as e:
        result["checks"]["connection"]=failure(e)
    return result


def failure(exc):
    chain = []
    while exc and type(exc).__name__ not in chain:
        chain.append(type(exc).__name__)
        exc = exc.__cause__ or exc.__context__
    return dict(ok=False,errors=chain)


if __name__=="__main__":
    print(json.dumps(probe(),indent=2))

