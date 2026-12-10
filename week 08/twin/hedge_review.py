"""Bind a chosen hedge and its price assumptions to the individual NH approval flow."""
from itertools import permutations
from .engine import book,execution_fill,shock_envelope
from .shared import SYMBOLS


def order_expectations(snapshot,changes,scenario,**context):
    return dict(mark_time=snapshot["asof"],marks=dict(snapshot["marks"]),initial_qty=dict(snapshot["qty"]),
                target={s:snapshot["qty"][s]+changes.get(s,0) for s in SYMBOLS},
                fills={s:execution_fill(snapshot,s,n,scenario)[0] for s,n in changes.items() if n},
                equity=snapshot["equity"],**context)


def risk_reducing(candidate,qty,changes,stage,baseline):
    return (candidate in ("reduce_existing","trim","cash","agent")
            and all(qty[s]*n<0 and abs(n)<=abs(qty[s]) for s,n in changes.items())
            and shock_envelope(stage)<shock_envelope(baseline) and stage["loss"]<=baseline["loss"])


def safest_sequence(twin,changes,case):
    snap=twin.snapshot
    initial=book(snap,{},case,twin.budget,twin.leverage)
    routes=[]
    for order in permutations(changes):
        steps={};worst=0.
        for s in order:
            steps[s]=changes[s]
            stage=book(snap,steps,case,twin.budget,twin.leverage)
            state=twin.state(steps,case)
            if stage["policy_breaches"] or any(v.startswith("증거금 사용률") for v in state["breaches"]) or stage["broker_limits"] or (not risk_reducing("agent",snap["qty"],steps,stage,initial)
                    and (state["breaches"] or shock_envelope(stage)>twin.budget)):break
            worst=max(worst,shock_envelope(stage))
        else:routes.append((worst,order))
    return min(routes)[1] if routes else ()


def agent_spec(search,view,choice,base,*,review_case=None,term=None):
    if choice not in view["rows"]:raise ValueError("이 분석에서 계산한 헤지 후보를 선택하세요.")
    row=view["rows"][choice];changes=row["changes"]
    if not changes:raise ValueError("이 대안은 주문 없이 보유를 유지합니다.")
    if row["execution"]["limits"]:raise ValueError("후보 한도 초과 · "+" · ".join(row["execution"]["limits"]))
    if not base:raise ValueError("NH 모의계좌를 조회한 뒤 같은 시나리오를 다시 확인하세요.")
    if row["execution"]["status"]!="조회 시점 수량 이내":raise ValueError("잔고·미체결 및 주문 가능 수량을 다시 조회하세요.")
    twin=search.twin;snap=twin.snapshot
    case=dict(search.available_cases()[view["scenario"]],duration_minutes=view["history"]["horizon"]) if review_case is None else review_case
    order=safest_sequence(twin,changes,case)
    if not order:raise ValueError("개별 주문의 중간 위험이 한도를 넘습니다. 다른 대안을 선택하세요.")
    view_basis=order_expectations(snap,changes,case,case_key=view["scenario"],case_label=view["scenario_label"],
                                 candidate_id=choice,stress_pnl=row["pnl"],cost=row["cost"],margin=row["margin"],
                                 horizon_minutes=view["history"]["horizon"],effects=row["legs"])
    if term is not None:
        view_basis.update(term=term,case_label=case["label"],stress_pnl=term["terminal"],cost=term["cost"],
                          margin=term["margin"],horizon_minutes=term["trading_minutes"])
    return dict(base,candidate="agent",legs=[[s,changes[s]] for s in order],scenario=case,expected=view_basis,cost_basis="one_way")
