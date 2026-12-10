"""Execute a user-selected immutable basket, one separately approved official paper order at a time."""
import hashlib
import json
import math
import sqlite3
import time
from paper_run import fill_average,matching_orders,one_sided_position,reconcile
from nh_paper import PaperRejected
from .shared import PRODUCTS,SYMBOLS
from .engine import book,shock_envelope,friction,position_effect,offset_lots,order_limits
from .hedge_review import risk_reducing


class OrderCheck(ValueError):
    pass


def account_binding(g):
    key=g.port.client.session.config.market("overseas","paper").app_key
    return hashlib.sha256(key.encode()).hexdigest()


def fresh(g,spec,expected,start):
    from . import decision_log
    if spec.get("account"):
        owner=decision_log.owner(dict(source="NH paper REST",_binding=spec["account"]))
        try:
            current=decision_log.saved_policy(owner)
        except (OSError,sqlite3.Error) as exc:
            raise OrderCheck("저장된 위험 한도를 확인할 수 없습니다.") from exc
        if not decision_log.matches_policy(current,{**spec,**(spec.get("position_policy") or {})}):
            raise OrderCheck("승인 대기 중 위험 한도가 변경됐습니다. 새 한도로 다시 비교하세요.")
    account=g.account()
    codes={p["contract"] for p in PRODUCTS.values()}
    if account["pending"] or any(p["code"] not in codes for p in account["positions"]):
        raise OrderCheck("미체결 주문 또는 분석 대상 밖의 잔고가 있습니다.")
    qty={s:one_sided_position(account,PRODUCTS[s]["contract"]) for s in SYMBOLS}
    if qty!=expected:raise OrderCheck("검토 당시와 잔고가 달라졌습니다. 현재 계좌로 다시 분석하세요.")
    equity=account["equity"];funds=account["orderable_usd"]
    if not all(isinstance(v,(int,float)) and math.isfinite(v) for v in (equity,funds)) or equity<=0:
        raise OrderCheck("NH 계좌 평가액과 주문 가능 금액을 확인하세요.")
    remaining=dict(spec["legs"][start:])
    cost_factor=.5 if spec.get("cost_basis")=="one_way" else 1.
    if spec.get("cost_budget") is not None and cost_factor*friction(dict(spec["legs"]),spec["scenario"])>spec["cost_budget"]:
        raise OrderCheck("전체 주문의 추정 비용이 승인한 비용 한도를 넘습니다.")
    marks={};capacity={};quotes={}
    for s in SYMBOLS:
        code=PRODUCTS[s]["contract"]
        q=g.port.book(code);quotes[s]=q
        delta=remaining.get(s,0)
        marks[s]=(q["bid"]+q["ask"])/2
        if delta:
            side="buy" if delta>0 else "sell"
            opening,closing=g.order_capacity(code,side,q["ask" if delta>0 else "bid"])
            inventory=[p.get("closableQuantity") for p in account["positions"] if p["code"]==code]
            capacity[s]={side:opening,side+"_close":closing,"closable":sum(inventory) if all(type(v) is int and v>=0 for v in inventory) else None}
            closed,opened=order_limits(capacity[s],delta)
            offset=offset_lots(qty[s],delta)
            if (offset and closed is None) or (abs(delta)>offset and opened is None):
                raise OrderCheck("NH 방향별 신규 및 청산 가능 수량을 다시 조회하세요.")
    now=time.time()
    if any(not -1<=now-q["timestamp"]<=8 or not 0<q["bid"]<=q["ask"] for q in quotes.values()) or not -1<=now-account["asof"]<=15:
        raise OrderCheck("호가나 계좌의 유효 시간이 지났습니다. 현재 시세를 다시 확인하세요.")
    snap=dict(qty=qty,marks=marks,capacity=capacity,equity=equity,quotes=quotes,
              reported_margins=account.get("reported_margins") or account.get("margins"),margin_limit_pct=spec.get("margin_limit_pct"),
              position_policy=spec.get("position_policy"))
    if spec.get("cost_budget") is not None and cost_factor*friction(dict(spec["legs"]),spec["scenario"],snap)>spec["cost_budget"]:
        raise OrderCheck("현재 호가로 추정한 전체 비용이 승인한 한도를 넘습니다.")
    def evaluate(changes):return book(snap,changes,spec["scenario"],spec["budget"],spec["leverage"])
    baseline=evaluate({});changes={}
    for s,delta in spec["legs"][start:]:
        changes[s]=delta;stage=evaluate(changes)
        if stage["broker_limits"]:raise OrderCheck(" · ".join(stage["broker_limits"]))
        if stage["policy_breaches"]:raise OrderCheck("현재 호가 기준 초과 · "+" · ".join(stage["policy_breaches"]))
        if any(v.startswith("증거금 사용률") for v in stage["breaches"]):
            raise OrderCheck("현재 시세로 계산한 증거금 사용률이 설정 한도를 충족하지 않습니다.")
        if max(0,stage["unshocked_margin"]-baseline["unshocked_margin"])+cost_factor*stage["cost"]>funds:
            raise OrderCheck("NH 주문 가능 금액이 증거금 증가분과 비용보다 작습니다.")
        reducing=risk_reducing(spec["candidate"],qty,changes,stage,baseline)
        if not reducing and (stage["breaches"] or shock_envelope(stage)>spec["budget"]):
            raise OrderCheck("현재 호가에서 주문 중간 단계 또는 최종 계좌가 설정한 위험 한도를 넘습니다.")
    return {s:{"bid":q["bid"],"ask":q["ask"],"asof":q["timestamp"]} for s,q in quotes.items()}


def signal_key(pid,i):return "basket:"+pid+":"+str(i)


def execution_quality(ledger,signal,symbol,delta,basis,receipt,detail):
    history=ledger.db.execute("SELECT status,observed,executed FROM transitions WHERE signal=? ORDER BY id",(signal,)).fetchall()
    observed=lambda status:next((r["observed"] for r in history if r["status"]==status),None)
    approval=observed("sending")
    accepted=observed("accepted")
    filled=next((r["observed"] for r in history if r["executed"]),None)
    benchmark=(basis.get("fills") or {}).get(symbol)
    actual=receipt["average"] if receipt and receipt["filled"] else None
    ticks=(1 if delta>0 else -1)*(actual-benchmark)/PRODUCTS[symbol]["tick"] if actual is not None and benchmark is not None else None
    def elapsed(t):
        return round(1000*(t-approval)) if approval is not None and t is not None and t>=approval else None
    return dict(approved_at=approval,ack_at=accepted,first_fill_at=filled,ack_ms=elapsed(accepted),
                first_fill_ms=elapsed(filled),slippage_ticks=ticks,benchmark=benchmark,
                partial=any(r["executed"] is not None and 0<abs(r["executed"])<abs(delta) for r in history),
                reject_code=detail.get("reject_code"))


def describe(ledger,pid):
    row=ledger.db.execute("SELECT spec,created FROM basket WHERE id=?",(pid,)).fetchone()
    if row is None:raise OrderCheck("현재 모의계좌에서 해당 주문안을 찾을 수 없습니다.")
    spec=json.loads(row["spec"]);steps=[];next_index=None;state="done";held=dict(spec["initial"])
    for i,(s,q) in enumerate(spec["legs"]):
        r=ledger.db.execute("SELECT status,executed,ref,detail FROM intent WHERE signal=?",(signal_key(pid,i),)).fetchone()
        receipt=ledger.db.execute("SELECT status,filled,remaining,average,checked FROM broker_receipt WHERE signal=?",(signal_key(pid,i),)).fetchone()
        status=r["status"] if r else "unapproved"
        effect=position_effect(held[s],q);held[s]=effect["after"]
        steps.append(dict(symbol=s,contract=PRODUCTS[s]["contract"],delta=q,effect=effect,status=status,approved=q if r else None,
                          acknowledged=q if r and r["ref"] else None,executed=r["executed"] if r else None,
                           broker=dict(receipt) if receipt else None,
                           quality=execution_quality(ledger,signal_key(pid,i),s,q,spec.get("expected") or {},receipt,json.loads(r["detail"])) if r else None))
        if state=="done" and status!="done":
            if status=="unapproved":
                state="awaiting" if time.time()<=spec["expires"] else "expired"
                if state=="awaiting":next_index=i
            else:state=status
    return spec,dict(id=pid,state=state,next_index=next_index,steps=steps,candidate=spec["candidate"],
                     requested=spec["requested"],source=spec.get("origin"),expected=spec.get("expected"),created=row["created"],expires=spec["expires"],
                     limits={k:spec.get(k) for k in ("budget","leverage","cost_budget","margin_limit_pct","position_policy")})


def complete_prices(g,ledger,pid,stored):
    """Keep the first reconciled balance even when average prices arrive in a later reply."""
    audit=json.loads(stored)
    if audit["status"]!="fill_price_pending":return audit
    history=g.history()
    with ledger.db:
        for i,leg in enumerate(audit["legs"]):
            if not leg["filled"] or leg["expected_price"] is None or leg["actual_average"] is not None:continue
            key=signal_key(pid,i)
            intent=ledger.db.execute("SELECT * FROM intent WHERE signal=?",(key,)).fetchone()
            rows=matching_orders(history,intent) if intent and intent["ref"] else []
            if len(rows)!=1 or rows[0].get("filled")!=abs(leg["filled"]):continue
            average=fill_average(rows[0])
            if average is None:continue
            symbol=next(s for s in SYMBOLS if PRODUCTS[s]["contract"]==leg["contract"])
            leg.update(actual_average=average,shortfall_usd=round(leg["filled"]*(average-leg["expected_price"])*PRODUCTS[symbol]["multiplier"],2))
            ledger.db.execute("UPDATE broker_receipt SET average=?,checked=? WHERE signal=? AND filled=? AND average IS NULL",
                              (average,time.time(),key,abs(leg["filled"])))
        filled=[leg for leg in audit["legs"] if leg["filled"]]
        if all(l["expected_price"] is None or l["actual_average"] is not None for l in filled):
            total=round(sum(l["shortfall_usd"] for l in filled),2) if all(l["shortfall_usd"] is not None for l in filled) else None
            audit.update(status="verified",execution_shortfall_usd=total,price_checked=time.time())
        ledger.db.execute("UPDATE basket_audit SET value=? WHERE id=? AND value=?",(json.dumps(audit),pid,stored))
    return json.loads(ledger.db.execute("SELECT value FROM basket_audit WHERE id=?",(pid,)).fetchone()["value"])


def audit_execution(g,ledger,spec,result):
    pid=result["id"]
    saved=ledger.db.execute("SELECT value FROM basket_audit WHERE id=?",(pid,)).fetchone()
    if saved:return complete_prices(g,ledger,pid,saved["value"])
    basis=spec.get("expected") or {}
    target=dict(spec["initial"]);legs=[];cost=0.;known=True
    for step in result["steps"]:
        s=step["symbol"];row=step["broker"] or {};filled=row.get("filled")
        if filled is None:filled=abs(step["executed"]) if step["executed"] is not None else 0
        signed=filled*(1 if step["delta"]>0 else -1)
        target[s]+=signed
        expected=basis.get("fills",{}).get(s);actual=row.get("average")
        diff=round(signed*(actual-expected)*PRODUCTS[s]["multiplier"],2) if signed and expected and actual else None
        if signed:
            if diff is None:known=False
            else:cost+=diff
        legs.append(dict(contract=step["contract"],requested=step["delta"],filled=signed,
                         expected_price=expected,actual_average=actual,shortfall_usd=diff))
    audit=dict(legs=legs,expected_after_fills=target,planned_final=basis.get("target"),observed_qty=None,
               checked=None,positions_match=None,execution_shortfall_usd=round(cost,2) if known and any(l["filled"] for l in legs) else None,
               stress_pnl=basis.get("stress_pnl"),estimated_cost=basis.get("cost"),official_fees=None,
               source="broker REST history and positions",status="awaiting_broker")
    if result["state"]=="awaiting" and all(s["status"]=="unapproved" for s in result["steps"]):return audit
    account=g.account()
    qty={s:one_sided_position(account,PRODUCTS[s]["contract"]) for s in SYMBOLS}
    checked=account.get("asof")
    if not isinstance(checked,(int,float)) or not -1<=time.time()-checked<=15:
        audit["status"]="stale_balance";return audit
    terminal=result["state"] in ("done","rejected","cancelled","partial-cancelled","partial-rejected")
    audit.update(observed_qty=qty,checked=checked,positions_match=qty==target,
                 status="balance_mismatch" if qty!=target else "verified" if terminal else "in_progress")
    if terminal and qty==target:
        if any(l["filled"] and l["expected_price"] is not None and l["actual_average"] is None for l in legs):
            audit["status"]="fill_price_pending"
        with ledger.db:ledger.db.execute("INSERT OR IGNORE INTO basket_audit VALUES(?,?)",(pid,json.dumps(audit)))
        return json.loads(ledger.db.execute("SELECT value FROM basket_audit WHERE id=?",(pid,)).fetchone()["value"])
    return audit


def basket(g,ledger,command,body):
    ledger.db.execute("CREATE TABLE IF NOT EXISTS basket(id TEXT PRIMARY KEY,spec TEXT NOT NULL,created REAL NOT NULL)")
    ledger.db.execute("CREATE TABLE IF NOT EXISTS basket_audit(id TEXT PRIMARY KEY,value TEXT NOT NULL)")
    pid=body["id"]
    if command=="prepare":
        spec=body["spec"]
        if spec["account"]!=account_binding(g):raise OrderCheck("분석 당시와 다른 모의계좌입니다.")
        if not ledger.db.execute("SELECT 1 FROM basket WHERE id=?",(pid,)).fetchone():
            if time.time()>spec["expires"]:raise OrderCheck("주문안이 만료되었습니다. 현재 계좌를 다시 분석하세요.")
            fresh(g,spec,spec["initial"],0)
            with ledger.db:
                ledger.db.execute("INSERT OR IGNORE INTO basket VALUES(?,?,?)",(pid,json.dumps(spec),time.time()))
    spec,result=describe(ledger,pid)
    if spec["account"]!=account_binding(g):raise OrderCheck("모의계좌 연결을 확인하세요.")
    if command=="status":
        if result["state"] in ("accepted","partial","sending"):
            try:note=reconcile(g,ledger)
            except ValueError:note="접수 결과 대조 필요 · 자동 재전송 잠김"
            _,result=describe(ledger,pid)
            result["note"]=note
        result["audit"]=audit_execution(g,ledger,spec,result)
        if result["audit"]["status"]=="fill_price_pending" and result["state"]=="done":
            result.update(state="fill_price_pending",note="체결 수량과 잔고 일치 · NH 평균 체결가 재조회 중")
        if result["audit"].get("price_checked"):result["steps"]=describe(ledger,pid)[1]["steps"]
        if result["audit"]["status"] in ("balance_mismatch","stale_balance"):
            if result["state"]=="done" or any(s["broker"] for s in result["steps"]):result["state"]=result["audit"]["status"]
            result.update(next_index=None,note="체결 내역과 두 월물 잔고 재조회 필요")
        return result
    if command=="prepare":return result
    if command!="approve":raise OrderCheck("지원하지 않는 동작입니다.")
    i=body["index"]
    if not 0<=i<len(result["steps"]):raise OrderCheck("주문 순서를 확인하세요.")
    step=result["steps"][i]
    if not body.get("approved") or (body["contract"],body["delta"])!=(step["contract"],step["delta"]):
        raise OrderCheck("표시된 월물·방향·계약 수에 대한 개별 승인이 필요합니다.")
    if step["status"]!="unapproved":return basket(g,ledger,"status",{"id":pid})
    if result["next_index"]!=i:raise OrderCheck("직전 주문의 전량 체결과 잔고 일치 또는 주문안 유효 시간을 확인하세요.")
    expected=dict(spec["initial"])
    for symbol,q in spec["legs"][:i]:expected[symbol]+=q
    fresh(g,spec,expected,i)
    if time.time()>spec["expires"]:raise OrderCheck("주문안 유효 시간이 지났습니다.")
    key=signal_key(pid,i)
    info=dict(requested=step["delta"],approved=step["delta"],decision="사용자 개별 승인",basket=pid,
              strategy_request=spec["requested"],candidate=spec["candidate"],leg=i+1,origin=spec.get("origin"))
    try:reserved=ledger.reserve(key,pid,step["contract"],step["delta"],expected[step["symbol"]],info)
    except ValueError as exc:raise OrderCheck(str(exc)) from exc
    if reserved:
        try:ref=g.send(step["contract"],step["delta"])
        except PaperRejected as exc:ledger.set(key,"rejected",executed=0,reject_code=exc.code)
        except Exception:
            _,result=describe(ledger,pid)
            result["note"]="NH 접수 여부 확인 필요 · 중복 전송 잠김"
            return result
        else:ledger.set(key,"accepted",ref)
    return describe(ledger,pid)[1]
