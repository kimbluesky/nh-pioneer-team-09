"""Read-only valuation of alternative futures orders against one frozen account."""
from copy import deepcopy
from math import expm1, sqrt

from .engine import SCENARIOS, book, entry_prices, execution_fill, margin_usage, position_after, preset
from .shared import HORIZON, PRODUCTS, SYMBOLS


def stress_cases(current, statistics):
    cases={"analysis":dict(deepcopy(current),fixed_direction=True)}
    for code in SCENARIOS:
        cases[code]=dict(preset(code),fixed_direction=True)
    down=cases["volatility"]
    down["label"]="변동성 급등 · 하락 경로"
    cases["volatility_up"]=dict(down,label="변동성 급등 · 상승 경로",
                                instruments={s:-v for s,v in down["instruments"].items()})
    # A correlation coefficient alone does not specify a price change. Use an
    # explicit common-factor draw, zero residual, and the observed minute scales.
    sigma=statistics.get("minute_sigma",{})
    rho=statistics.get("rho")
    observed=rho is not None and statistics.get("n",0)>=20 and all(sigma.get(s) for s in SYMBOLS)
    for key,target,label in (("correlation_shift",-.5,"상관 변화 · 역동조"),("correlation_convergence",.9,"상관 변화 · 동조 강화")):
        shift=dict(preset("decoupling"),label=label,fixed_direction=True,observed_rho=rho,target_rho=target,
                   assumption=f"공통요인 MES −2σ · MNQ 독립요인 0 · 가정 상관 {target:+.2f}")
        if observed:
            shock=-2*sqrt(HORIZON)
            shift.update(instruments={"MES":expm1(shock*sigma["MES"]),"MNQ":expm1(shock*target*sigma["MNQ"])},
                         minute_sigma=dict(sigma))
        else:
            shift["unavailable"]="두 지수의 변동이 관측된 연속 완료봉 수익률 20개가 필요합니다."
        cases[key]=shift
    for key,direction in (("volatility",-1),("volatility_up",1)):
        if observed:
            cases[key].update(instruments={s:expm1(direction*2*sqrt(HORIZON)*sigma[s]) for s in SYMBOLS},
                              minute_sigma=dict(sigma),observed_rho=rho,target_rho=rho,volatility_factor=2.,
                              assumption="최근 20개 공통 1분 수익률의 표준편차를 2배로 가정한 15분 경로")
        else:
            cases[key]["assumption"]="변동성 표본 부족 · 고정 가격 변동·증거금 배수 가정"
    return cases


def correlation_risk(case,notional):
    if "minute_sigma" not in case:
        return None
    n,e=(notional[s]*case["minute_sigma"][s] for s in SYMBOLS)
    def risk(rho):
        return sqrt(HORIZON*max(0,n*n+e*e+2*rho*n*e))
    return dict(observed=case["observed_rho"],assumed=case["target_rho"],
                volatility_factor=case.get("volatility_factor",1.),
                before_sigma_usd=round(risk(case["observed_rho"]),2),after_sigma_usd=round(risk(case["target_rho"])*case.get("volatility_factor",1.),2))


class AccountTwin:
    """The broker snapshot is immutable to callers. Every candidate starts at this origin."""

    def __init__(self,snapshot,plans,selected,current,statistics,budget,leverage,include_order,hedge_available,origin=None,*,reference_path=None):
        fields=("asof","source","marks","qty","equity","positions","pending","capacity","quotes",
                "cash","deposit_total","unrealized","orderable_usd","reported_margin","reported_margins","margin_limit_pct","position_policy")
        self.snapshot=deepcopy({k:snapshot[k] for k in fields if k in snapshot})
        self.entries=entry_prices(self.snapshot)
        self.budget=budget
        self.leverage=leverage
        self.include_order=include_order
        self.order_source=("none" if not include_order else "tradingview_csv" if origin and origin.get("csv_sha256")
                           else "pine" if origin and origin.get("origin") in ("pine","pine_nh") else "user_input")
        self.selected="hold" if selected=="full" and not include_order else selected
        self.plans={k:(dict(v["changes"]),tuple(v["order"])) for k,v in plans.items()
                    if k!="hedge" or hedge_available}
        self.cases=stress_cases(current,statistics)
        self.reference_path=reference_path
        self.forecast_case=None
        self.base_margin=sum(abs(snapshot["qty"][s])*PRODUCTS[s]["margin"] for s in SYMBOLS)
        reserved=(snapshot.get("reported_margins") or {}).get("orderMargin")
        self.pending_margin=reserved if reserved is not None else None if snapshot.get("pending") else 0.

    def state(self,changes,case):
        snap=self.snapshot
        priced=book(snap,changes,case,self.budget,self.leverage)
        positions={}
        gross=fees=impact=notional=exit_cost=0.
        realized=unrealized=0.
        for s in SYMBOLS:
            product=PRODUCTS[s]
            delta=changes.get(s,0)
            mark=snap["marks"][s]
            qty=priced["qty"][s]
            fill,fee,slip=execution_fill(snap,s,delta,case)
            entry,closed=position_after(s,snap["qty"][s],self.entries[s],delta,fill)
            end=mark*(1+case["instruments"][s])
            move=priced["notional"][s]*case["instruments"][s]
            u=0. if not qty else None if entry is None else qty*product["multiplier"]*(end-entry)
            realized=None if realized is None or closed is None else realized+closed
            unrealized=None if unrealized is None or u is None else unrealized+u
            gross+=move
            fees+=fee
            impact+=slip
            notional+=abs(qty)*end*product["multiplier"]
            if qty:
                quote=snap.get("quotes",{}).get(s,{})
                shifted={k:quote[k]+end-mark for k in ("bid","ask") if isinstance(quote.get(k),(float,int))}
                exit_book=dict(marks={s:end},quotes={s:shifted})
                _,exit_fee,exit_impact=execution_fill(exit_book,s,-qty,case)
                exit_cost+=exit_fee+exit_impact
            positions[s]=dict(contract=product["contract"],qty=qty,
                side="long" if qty>0 else "short" if qty<0 else "flat",
                multiplier=product["multiplier"],tick=product["tick"],
                average_entry=None if entry is None else round(entry,8),mark=round(end,8),
                change=delta,fill=fill,fee=round(fee,2),price_impact=round(slip,2),
                market_pnl=round(move,2),net_pnl=round(move-fee-slip,2),
                unrealized=None if u is None else round(u,2))
        pnl=gross-fees-impact
        equity=snap["equity"]+round(pnl,2)
        margin=priced["margin"]
        available=None if self.pending_margin is None else equity-margin-self.pending_margin
        violations=list(priced["policy_breaches"])
        if -pnl>self.budget:violations.append("손실 한도")
        if equity<margin or (available is not None and available<0):violations.append("추정 증거금")
        usage,margin_reason=margin_usage(snap,margin,equity)
        if margin_reason:violations.append(margin_reason)
        if notional>max(0,equity)*self.leverage:violations.append("레버리지 한도")
        opening_cash=snap.get("cash")
        cash=None if opening_cash is None or realized is None else opening_cash+realized-fees
        reconciliation=None if cash is None or unrealized is None else round(equity-cash-unrealized,2)
        return dict(positions=positions,equity=round(equity,2),
            cash=None if cash is None else round(cash,2),mark_basis_reconciliation=reconciliation,
            unrealized=None if unrealized is None else round(unrealized,2),
            realized_from_entry=None if realized is None else round(realized,2),
            market_pnl=round(gross,2),net_pnl=round(pnl,2),loss=round(max(0.,-pnl),2),
            rounding=round(round(pnl,2)-sum(p["net_pnl"] for p in positions.values()),2),
            fee=round(fees,2),price_impact=round(impact,2),execution_cost=round(fees+impact,2),
            comparison_roundtrip_cost=priced["cost"],estimated_margin=margin,
            margin_change=round(margin-self.base_margin,2),margin_usage_pct=usage,pending_order_margin=self.pending_margin,
            available_funds=None if available is None else round(available,2),
            estimated_exit_cost=round(exit_cost,2),liquidation_equity=round(equity-exit_cost,2),
            breaches=violations,position_checks=priced["position_checks"],broker_limits=priced["broker_limits"],
            correlation_risk=correlation_risk(case,priced["notional"]))

    def set_risk_forecast(self,forecast):
        market,book=forecast["market"],forecast["portfolio"]
        if market and book and book["shock"]:
            self.forecast_case=dict(preset("joint_decline"),label="15분 예측 · 계좌 손실 90분위",fixed_direction=True,
                instruments=dict(book["shock"]),slippage_ticks=1,margin_factor=1.,
                assumption=f'{market["version"]} · {book["samples"]}개 동시 경로 · 원본 거래일 {book["reference"]}',
                forecast_origin=market["origin"],forecast_method=book["method"])

    def available_cases(self):
        return dict(self.cases,forecast_loss90=self.forecast_case) if self.forecast_case else self.cases

    def compare(self,plan_key=None,case_key="analysis",*,selected_trades=None):
        plan_key=self.selected if plan_key is None else plan_key
        if selected_trades is None and (plan_key not in self.plans or (plan_key=="full" and not self.include_order)):
            raise ValueError("이 분석에서 사용할 수 없는 대응입니다.")
        cases=self.available_cases()
        if case_key not in cases:
            raise ValueError("지원하지 않는 시장 충격입니다.")
        case=cases[case_key]
        if case.get("unavailable"):
            raise ValueError(case["unavailable"])
        unchanged=dict(preset("joint_decline"),instruments=dict.fromkeys(SYMBOLS,0.),fixed_direction=True)
        original=self.state({},unchanged)
        snap=self.snapshot
        official=snap.get("source")=="NH paper REST"
        original["mark_basis_unrealized"]=original["unrealized"]
        original["unrealized"]=snap.get("unrealized")
        changes,order=self.plans[plan_key] if selected_trades is None else selected_trades
        requested=self.plans["full"][0]
        states=dict(original=original,requested=self.state(requested,unchanged) if self.include_order else None,
                    alternative=self.state(changes,unchanged),stressed=self.state(changes,case))
        comparison={"hold":self.state({},case)["net_pnl"],
                    "requested":self.state(requested,case)["net_pnl"] if self.include_order else None,
                    "alternative":states["stressed"]["net_pnl"]}
        fill_outcomes=[]
        if case["scenario_type"]=="illiquidity" and changes:
            filled={}
            def record():
                state=self.state(filled,case)
                fill_outcomes.append(dict(filled=dict(filled),net_pnl=state["net_pnl"],equity=state["equity"]))
            record()
            for s in order:
                delta=changes[s]
                if abs(delta)>1:
                    filled[s]=(1 if delta>0 else -1)*(abs(delta)//2)
                    record()
                filled[s]=delta
                record()
        return dict(source="NH 공식 모의계좌" if official else "합성 입력 계좌 · NH 보관 시세",
            account_source="nh_paper" if official else "synthetic",asof=snap["asof"],currency="USD",
            original_account=deepcopy({k:snap.get(k) for k in ("cash","deposit_total","equity","unrealized",
                "reported_margin","reported_margins","orderable_usd","positions","pending","capacity")}),
            candidate=plan_key,order_source=self.order_source,requested_changes=dict(requested) if self.include_order else None,
            candidates=[k for k in self.plans if self.include_order or k!="full"],
            scenario=case_key,scenarios=[dict(key=k,label=v["label"],unavailable=v.get("unavailable")) for k,v in cases.items()],
            market=dict(moves=dict(case["instruments"]),margin_factor=case["margin_factor"],ticks=case["slippage_ticks"],
                        assumption=case["assumption"] if "target_rho" in case or case_key in ("volatility","volatility_up","forecast_loss90")
                        else "가상 가격 충격 · 체결 수량에만 편도 비용 적용"),
            states=states,shock_comparison=comparison,fill_outcomes=fill_outcomes)
