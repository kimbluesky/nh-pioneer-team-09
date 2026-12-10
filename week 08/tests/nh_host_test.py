"""Stage 8 acceptance tests. Real pricing code, isolated forecast and order ledgers, local order transport."""
import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from assets_prepare import nh_root
from nh_paper import PaperRejected
from paper_run import Ledger
from server import app
import test_execution as double
from twin import api
from twin.engine import preset
from twin.execution import OrderCheck, account_binding, basket
from twin.integrated_study import PROFILES, SOURCE, selected_signals
from twin.research import archive_snapshot
from twin.shared import ROOT, PRODUCTS, paired

BASE="/api/risk-desk/twin/"
NAMES={"mnq":"MNQ 단독 보유","mes":"MES 단독 보유","both":"두 지수 동시 보유","opposite":"반대 방향 보유",
       "jump":"가격 급변","capacity":"주문 가능 수량 부족","pending":"기존 미체결 주문","partial":"부분체결",
       "delay":"두 번째 주문 지연","websocket":"WebSocket 단절·복구","rejected":"NH 주문 거부 응답",
       "stale":"시세 데이터 지연","mismatch":"체결 후 계좌 잔고 불일치"}
observations={}
RUN_LANGUAGE=False


class Integration(unittest.TestCase):
    def setUp(self):
        temp=TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.db=Path(temp.name)/"paper.sqlite";self.g=double.Exchange();self.pid="8"*64
        env=patch.dict(os.environ,{"PINEGUARD_FORECAST_DB":str(Path(temp.name)/"forecast.sqlite")});env.start();self.addCleanup(env.stop)
        self.http=TestClient(app,base_url="http://127.0.0.1");self.addCleanup(self.http.close)
        self.spec=dict(account=account_binding(self.g),initial=dict(MNQ=0,MES=0),expires=time.time()+300,
                       legs=[["MNQ",3],["MES",-1]],candidate="hedge",requested={"MNQ":3},
                       expected=dict(target={"MNQ":3,"MES":-1},fills={"MNQ":100.5,"MES":99.75}),
                       budget=4100,leverage=6,scenario=preset("joint_decline"))

    def post(self,route,form):
        response=self.http.post(BASE+route,json=form)
        self.assertEqual(response.status_code,200,response.text[:550]);return response.json()

    def order(self,verb,**params):
        ledger=Ledger(self.db)
        try:return basket(self.g,ledger,verb,dict(id=self.pid,**params))
        finally:ledger.db.close()

    def prepare(self):return self.order("prepare",spec=self.spec)
    def approve(self,i):
        s,n=self.spec["legs"][i]
        return self.order("approve",index=i,contract=PRODUCTS[s]["contract"],delta=n,approved=True)

    def note(self,key,**evidence):observations[key]=evidence

    def test_position_profiles_and_rapid_shock(self):
        for key,held in PROFILES.items():
            with self.subTest(profile=key):
                form=dict(day="2026-11-24",minute=50,symbol="MNQ",direction=1,lots=3,equity=100000,
                          mnq=held["MNQ"],mes=held["MES"],budget=2000,confirmed=True,include_order=False,
                          scenario=dict(code="joint_decline",mnq_pct=-10,mes_pct=-7,ticks=2,margin_factor=1.5))
                report=self.post("analyze",form)
                frozen=dict(key=report["counterfactual_key"],candidate="hold",scenario="analysis")
                state=self.post("counterfactual/compare",frozen)["states"]["stressed"]
                graph=self.post("dependency",frozen);marks=report["snapshot"]["marks"]
                expected=round(-.1*marks["MNQ"]*2*held["MNQ"]-.07*marks["MES"]*5*held["MES"],2)
                self.assertAlmostEqual(state["net_pnl"],expected,places=2)
                self.assertEqual(graph["flow"]["pnl"],expected)
                self.assertFalse(report["can_review_hedge"])
                self.assertTrue(0<=graph["score"]["score"]<=100)
                self.note(key,held=held,marks=marks,pnl=expected,score=graph["score"]["score"],account="synthetic")
                if key=="both":
                    self.assertIn("손실 한도",state["breaches"])
                    self.note("jump",percent={"MNQ":-10,"MES":-7},held=held,margin_factor=1.5,
                              stress_pnl=expected,estimated_margin=state["estimated_margin"],limits=state["breaches"])

    def test_capacity(self):
        self.prepare();self.g.port.capacity=lambda *args:2
        with self.assertRaises(OrderCheck) as e:self.approve(0)
        self.assertFalse(self.g.orders);self.note("capacity",requested=3,available=2,sent=0,reason=str(e.exception))

    def test_pending(self):
        self.prepare();original=self.g.account
        self.g.account=lambda:dict(original(),pending=1)
        with self.assertRaises(OrderCheck) as e:self.approve(0)
        self.assertFalse(self.g.orders);self.note("pending",pending=1,sent=0,reason=str(e.exception))

    def test_partial(self):
        self.prepare();self.approve(0);self.g.orders[0].update(filled=1,remaining=2,status="partial",avgFillPrice=101)
        self.g.qty["MNQZ26"]=1
        result=self.order("status");a=result["audit"]
        self.assertEqual((result["state"],result["next_index"],a["execution_shortfall_usd"]),("partial",None,1.0))
        self.assertTrue(a["positions_match"])
        with self.assertRaises(OrderCheck):self.approve(1)
        self.g.orders[0].update(filled=0,remaining=3,avgFillPrice=0);result=self.order("status")
        self.assertEqual(result["steps"][0]["broker"]["filled"],1)
        self.note("partial",requested=3,filled=1,remaining=2,next_approved=False,comparison=a)

    def test_late_average_preserves_first_reconciled_balance(self):
        self.spec["legs"]=[["MNQ",3]];self.spec["expected"]["target"]["MES"]=0
        self.prepare();self.approve(0)
        self.g.orders[0].update(filled=3,remaining=0,status="filled",fillPrice=104)
        self.g.qty["MNQZ26"]=3
        waiting=self.order("status")
        self.assertEqual(waiting["state"],"fill_price_pending")
        self.assertIsNone(waiting["audit"]["execution_shortfall_usd"])
        self.g.qty["MNQZ26"]=4
        self.g.orders[0]["avgFillPrice"]=101
        complete=self.order("status")
        self.assertEqual((complete["state"],complete["steps"][0]["broker"]["average"]),("done",101))
        self.assertEqual(complete["audit"]["observed_qty"]["MNQ"],3)
        self.assertEqual(complete["audit"]["checked"],waiting["audit"]["checked"])
        self.assertEqual(complete["audit"]["execution_shortfall_usd"],3)
        self.assertEqual(len(self.g.orders),1)

    def test_delayed_second_order(self):
        self.spec["expires"]=time.time()+10
        self.prepare();self.approve(0);self.g.qty["MNQZ26"]=3
        self.g.orders[0].update(filled=3,remaining=0,status="filled",avgFillPrice=101)
        before=self.order("status");self.assertEqual(before["next_index"],1)
        with patch("time.time",return_value=self.spec["expires"]+1):
            result=self.order("status")
            self.assertEqual((result["state"],result["next_index"]),("expired",None))
            with self.assertRaises(OrderCheck):self.approve(1)
        self.assertEqual(len(self.g.orders),1);self.note("delay",state=result["state"],positions=result["audit"]["observed_qty"],sent=1)

    def test_rejected(self):
        self.prepare();self.g.fail=PaperRejected()
        with patch.object(self.g,"send",wraps=self.g.send) as calls:
            self.assertEqual(self.approve(0)["state"],"rejected");self.approve(0)
            with self.assertRaises(OrderCheck):self.approve(1)
            self.assertEqual(calls.call_count,1)
        self.note("rejected",injected="NH paper adapter PaperRejected",attempts=1,acknowledged=0,filled=0)

    def test_stale(self):
        self.prepare();self.g.age=20
        with self.assertRaises(OrderCheck) as e:self.approve(0)
        self.assertFalse(self.g.orders);self.note("stale",quote_age_seconds=20,max_age=8,sent=0,reason=str(e.exception))

    def test_mismatch(self):
        self.prepare();self.approve(0);self.g.orders[0].update(filled=3,remaining=0,status="filled",avgFillPrice=101)
        self.g.qty.update(MNQZ26=3,MESZ26=1)
        result=self.order("status");a=result["audit"]
        self.assertEqual((result["state"],result["next_index"],a["positions_match"]),("balance_mismatch",None,False))
        with self.assertRaises(OrderCheck):self.approve(1)
        self.g.qty["MESZ26"]=0;self.assertEqual(self.order("status")["next_index"],1)
        self.note("mismatch",expected=a["expected_after_fills"],observed=a["observed_qty"],sent=1,restored_next=1)

    def test_socket_disconnect_rest_recovery(self):
        from websockets.asyncio.server import serve
        from websockets.asyncio.client import connect
        with patch.object(sys,"path",[str(nh_root()),*sys.path]):
            from backend.realtime.link import Connection,LIVE,RECONNECTING,subscribe_message
            from backend.realtime.feeds import Feed
            from backend.realtime.ledger import stream_key
        expected_feed=Feed("overseas","quote","MESZ26")
        expected=subscribe_message(expected_feed,action="A")
        async def exercise():
            states=[];registered=[];resumed=asyncio.Event();release=asyncio.Event()
            async def peer(sock):
                await sock.recv();await sock.send(json.dumps({"code":"INIT","msg":"INIT_SUCCESS"}))
                async for raw in sock:
                    if json.loads(raw)==expected:
                        registered.append(True)
                        if len(registered)==1:await sock.close(code=1001);return
                        resumed.set();await release.wait();return
            async with serve(peer,"127.0.0.1",0) as server:
                port=server.sockets[0].getsockname()[1]
                def local_connect(_url,**kw):return connect("ws://127.0.0.1:"+str(port),**kw)
                link=Connection(market="overseas",environment="paper",base_url="https://local.invalid",
                     issue_key=lambda:"local-key",access_token=lambda:"local-token",on_data=lambda *args:None,
                     on_state=lambda market,state,detail:states.append(state),connect=local_connect,backoff=(.01,))
                await link.add(stream_key(expected_feed),expected_feed);link.start()
                try:await asyncio.wait_for(resumed.wait(),8)
                finally:release.set();await link.stop()
            self.assertGreaterEqual(states.count(LIVE),2);self.assertIn(RECONNECTING,states)
            self.assertEqual(len(registered),2);return states
        self.prepare();self.approve(0);states=asyncio.run(exercise())
        self.g.qty["MNQZ26"]=3;self.g.orders[0].update(filled=3,remaining=0,status="filled",avgFillPrice=100.5)
        after=self.order("status");self.assertEqual(after["next_index"],1)
        self.assertEqual(len(self.g.orders),1);self.note("websocket",transport="loopback WebSocket, NH Connection",
                 states=states,subscriptions=2,rest_filled=after["steps"][0]["executed"],sent=1)

    def test_pine_to_execution_reconciliation(self):
        day="2026-11-19";source=(ROOT/SOURCE).read_text("utf-8-sig");series=paired(day)
        signal=selected_signals(series,source)[0][0];i,s,side,lots,_=signal
        held=dict(MNQ=2,MES=-1);self.g.qty.update(MNQZ26=2,MESZ26=-1)
        snap=archive_snapshot(day,i,held,100000);epoch=snap["asof"]+1
        snap.update(source="NH paper REST",account_source="injected_local_exchange",_binding=account_binding(self.g),
                    asof=epoch,orderable_usd=90000,reported_margins={"orderMargin":0},
                    bars={k:[vars(b) for b in bars[:i+1]] for k,bars in series.items()},
                    quotes={k:dict(bid=m-.25,ask=m+.25,timestamp=epoch) for k,m in snap["marks"].items()},
                    capacity={k:dict(buy=30,sell=30,closable=abs(q)) for k,q in held.items()})
        self.g.port.book=lambda code:snap["quotes"][code[:3]]
        send=self.g.send
        def submit(code,q):
            ref=send(code,q);self.g.orders[-1]["date"]=day;return ref
        self.g.send=submit
        def transport(command,payload=None):
            if command=="read":return snap
            ledger=Ledger(self.db)
            try:return basket(self.g,ledger,command,payload)
            finally:ledger.db.close()
        with patch("time.time",return_value=epoch),patch.object(api,"paper_command",side_effect=transport):
            stored=self.post("signals/select",dict(day=day,symbol=s,timestamp_ms=series[s][i].timestamp,
                                                   direction=side,lots=lots,source=source))["ticket"]
            account=self.post("account",{});sid=account["id"]
            live=self.post("signals/current",dict(snapshot_id=sid,symbol=s,source=source))["ticket"]
            self.assertEqual((stored["lots"],stored["pine_sha256"]),(live["lots"],live["pine_sha256"]))
            form=dict(day=live["day"],minute=live["minute"],symbol=s,direction=side,lots=lots,snapshot_id=sid,
                      mnq=2,mes=-1,equity=100000,budget=20000,confirmed=True,trace_id=live["trace_id"],
                      scenario=dict(code="joint_decline",mnq_pct=-3,mes_pct=-2,ticks=1,margin_factor=1))
            self.assertEqual(self.http.post(BASE+"analyze",json=dict(form,lots=lots+1)).status_code,409)
            interpreter=None
            if RUN_LANGUAGE:
                language=self.post("chat",dict(question="대만의 반도체 공장이 멈추면 이 주문을 적용한 계좌는 어떻게 돼?",context=form,with_analysis=True))
                report=language["analysis"];interpreter=language["model"]
                self.assertEqual(interpreter,api.guard_scenarios.MODEL_LABEL)
                self.assertEqual(language["interpretation"]["scenario"]["event_id"],"taiwan_fabs")
            else:report=self.post("analyze",form)
            key=report["counterfactual_key"];self.assertTrue(report["can_review_hedge"])
            self.assertEqual(report["origin"]["pine_sha256"],hashlib.sha256(source.encode()).hexdigest())
            self.assertEqual(report["counterfactual"]["requested_changes"],{s:side*lots})
            case="forecast_loss90"
            compare=self.post("counterfactual/compare",dict(key=key,candidate="full",scenario=case))
            graph=self.post("dependency",dict(key=key,candidate="full",scenario=case))
            self.assertEqual(graph["flow"]["pnl"],compare["states"]["stressed"]["net_pnl"])
            view=self.post("hedging/compare",dict(key=key,scenario=case))
            pick=next(k for k,r in view["rows"].items() if not any(r["qty"].values()))
            chosen=view["rows"][pick];args=dict(key=key,scenario=case,candidate=pick)
            self.assertEqual(self.http.post(BASE+"hedging/prepare",json=args).status_code,422)
            plan=self.post("hedging/prepare",dict(args,confirmed=True));self.assertFalse(self.g.orders)
            self.assertEqual(plan["expected"]["cost"],chosen["cost"])
            self.assertEqual(plan["expected"]["stress_pnl"],chosen["pnl"])
            self.assertEqual(plan["requested"],{s:side*lots})
            self.assertEqual(plan["source"]["origin"],"pine_nh")
            self.assertEqual({x["symbol"]:x["delta"] for x in plan["steps"]},chosen["changes"])
            for index,step in enumerate(plan["steps"]):
                self.assertEqual(len(self.g.orders),index)
                approve=dict(id=plan["id"],index=index,delta=step["delta"],contract=step["contract"],approved=True)
                self.assertEqual(self.http.post(BASE+"orders/approve",json=dict(approve,approved=False)).status_code,422)
                self.assertEqual(self.post("orders/approve",approve)["state"],"accepted")
                self.post("orders/approve",approve);self.assertEqual(len(self.g.orders),index+1)
                n=step["delta"];symbol=step["symbol"];price=plan["expected"]["fills"][symbol]+(.25 if n>0 else -.25)
                self.g.orders[index].update(filled=abs(n),remaining=0,status="filled",avgFillPrice=price)
                self.g.qty[step["contract"]]+=n
                result=self.post("orders/status",dict(id=plan["id"]))
                self.assertTrue(result["audit"]["positions_match"])
            self.assertEqual(result["state"],"done");audit=result["audit"]
            self.assertEqual((audit["observed_qty"],audit["execution_shortfall_usd"]),({"MNQ":0,"MES":0},2.25))
            self.assertEqual(self.post("orders/status",dict(id=plan["id"]))["audit"],audit)
            self.note("workflow",environment="local exchange with replayed NH closes",signal=dict(day=day,symbol=s,lots=lots,
                      timestamp=live["signal"],pine_sha256=live["pine_sha256"]),held=held,market_model=report["market_risk"]["market"]["version"],
                      market_interpreter=interpreter,market_event=report["exposure"]["event"],case=case,score=graph["score"]["score"],candidate_count=len(view["rows"]),pareto_count=len(view["frontier"]),
                      frontier=[{k:view["rows"][f][k] for k in ("id","changes","qty","stress","worst","es95","cost","margin")} for f in view["frontier"]],
                      chosen=pick,approvals=len(self.g.orders),audit=audit)

    def test_evidence_downloads(self):
        data=self.http.get(BASE+"validation/integrated").json()
        self.assertEqual(set(data["study"]["summary"]),set("ABCDE"))
        self.assertEqual(self.http.get(BASE+"validation/file/ledger.sqlite").status_code,404)
        for name,digest in data["study"]["artifacts"].items():
            r=self.http.get(BASE+"validation/file/"+name)
            self.assertEqual(hashlib.sha256(r.content).hexdigest(),digest)


def language_branches():
    from test_intelligence import FORM
    with TestClient(app,base_url="http://127.0.0.1") as http:
        def post(key,body):
            r=http.post(BASE+key,json=body);r.raise_for_status();return r.json()
        guard=AssertionError("No broker or live news transport in the replay receipt")
        with patch.object(api,"paper_command",side_effect=guard),patch.object(api.intelligence.sources,"all_live",side_effect=guard):
            question="대만의 반도체 공장이 멈추면 현재 계좌에는 어떤 위험이 있어?"
            response=post("chat",dict(question=question,context=FORM,with_analysis=True))
            report=response["analysis"]
            assert report and report["hedging"]["rows"] and report["projection"]["stress"]["prices"]
            intent=response["interpretation"];assert response["model"]==api.guard_scenarios.MODEL_LABEL
            assert intent["scenario"]["event_id"]=="taiwan_fabs"
            recognized=post("interpret",dict(question=question));assert recognized["event_ids"]==["taiwan_fabs"]
            scan=post("intelligence/scan",dict(mode="capture",context=FORM))
            event=next(e for e in scan["events"] if e["id"] in scan["top"])
            branch=event["branches"][0]
            opened=post("intelligence/open",dict(key=scan["key"],event=event["id"],branch=branch["id"]))["analysis"]
            assert opened["hedging"]["rows"] and opened["scenario"]["instruments"]==branch["moves"]
            return dict(question=question,answer=response["answer"],chat_interpreter=response["model"],
                        event_id=intent["scenario"]["event_id"],numerical_source=report["price_source"],
                        scenario=report["scenario"]["instruments"],scenario_source="manual question",
                        auto=dict(source_mode="official source capture, synthetic account",title=event["title"],
                                  links=event["citations"],branch=branch["label"],moves=branch["moves"],score=branch["score"]))


def receipt():
    global RUN_LANGUAGE
    RUN_LANGUAGE=True
    run=unittest.TextTestRunner(verbosity=1).run(unittest.defaultTestLoader.loadTestsFromTestCase(Integration))
    if not run.wasSuccessful():return 1
    if set(NAMES)-observations.keys():raise RuntimeError("검증 기록 누락")
    with TemporaryDirectory() as folder,patch.dict(os.environ,{"PINEGUARD_FORECAST_DB":str(Path(folder)/"forecast.sqlite")}):
        language=language_branches()
    evidence=dict(source="local fixtures, real NH historical bars, loopback WebSocket, isolated approval ledger",official_orders=0,
             utc=datetime.now(timezone.utc).isoformat(),cases=[dict(key=k,name=v,passed=True,evidence=observations[k]) for k,v in NAMES.items()],
             workflow=observations["workflow"],language_and_automatic_scenario=language)
    dst=ROOT/"results/integration-faults.json";tmp=dst.with_suffix(".part")
    tmp.write_text(json.dumps(evidence,indent=2,ensure_ascii=False,allow_nan=False),encoding="utf8");tmp.replace(dst)
    print("13 scenarios; Pine to reconciled two-leg local execution; manual and automatic analyses")
    return 0

if __name__=="__main__":
    parser=argparse.ArgumentParser();parser.add_argument("--receipt",action="store_true")
    if parser.parse_args().receipt:sys.exit(receipt())
    unittest.main(argv=[sys.argv[0]])
