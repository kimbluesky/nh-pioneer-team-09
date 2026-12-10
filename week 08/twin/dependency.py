"""Point-in-time market relationships and attribution of a frozen account's stress."""
from copy import deepcopy
from datetime import datetime
import json
from math import expm1, floor, isfinite, sqrt
from statistics import fmean, pstdev

from .forecast import NY, closed_returns, relationship
from .dependency_graph import build_graph
from .hedging import order_label
from .shared import HORIZON, PRODUCTS, ROOT, SYMBOLS

WINDOW = 20
FACTORS = {
    "stress": "평가액 대비 스트레스 손실",
    "budget": "손실 한도 소진",
    "margin": "증거금 사용률",
    "concentration": "단일 상품 위험 집중",
    "correlation": "상관 변화로 늘어난 위험",
    "liquidity": "유동성·슬리피지",
    "common": "두 지수의 공통 시장 위험",
}
POLICY=json.loads((ROOT/"data/dependency-policy.json").read_text(encoding="utf-8"))
if (set(POLICY["weights"])!=set(FACTORS) or
        any(not isfinite(w) or w<=0 for w in POLICY["weights"].values()) or
        [b["min_ratio"] for b in POLICY["levels"]]!=sorted({b["min_ratio"] for b in POLICY["levels"]}) or
        POLICY["levels"][0]["min_ratio"]!=0 or POLICY["quote_max_age_seconds"]<=0):
    raise ValueError("위험점수 정책의 항목·가중치·등급·호가 유효시간을 확인하세요.")


def window_stats(rows):
    x=[v[1] for v in rows]
    y=[v[2] for v in rows]
    mx,my=fmean(x),fmean(y)
    denominator=sum((v-my)**2 for v in y)
    down=sum(b<0 for b in y)
    both=sum(a<0 and b<0 for a,b in zip(x,y))
    return dict(end=rows[-1][0],n=len(rows),rho=relationship(x,y),
                beta=sum((a-mx)*(b-my) for a,b in zip(x,y))/denominator if denominator else None,
                rv={s:sqrt(sum(r*r for r in values)) for s,values in zip(SYMBOLS,(x,y))},
                sigma={s:pstdev(values) for s,values in zip(SYMBOLS,(x,y))},
                joint_down=both,mes_down=down,joint_frequency=both/len(rows),
                given_mes_down=both/down if down else None)


def regime_stats(rows,notional):
    if len(rows)!=WINDOW:
        return None
    result={}
    for side,test in (("down",lambda y:y<0),("up",lambda y:y>0),("flat",lambda y:y==0)):
        subset=[v for v in rows if test(v[2])]
        row=dict(n=len(subset),rho=None,beta=None,mean_pnl=None,mean_downside=None)
        if len(subset)>=3:
            stats=window_stats(subset)
            pnl=[notional["MNQ"]*expm1(x)+notional["MES"]*expm1(y) for _,x,y in subset]
            row.update(rho=stats["rho"],beta=stats["beta"],mean_pnl=fmean(pnl),mean_downside=fmean(max(0.,-v) for v in pnl))
        result[side]=row
    return result


def factor(amount,limit,basis,reason=None,weight=1):
    # The limiting value when no positive equity remains is recorded without JSON Infinity.
    weighted=None if amount is None else weight*amount
    level=None if weighted is None or limit is None else 0 if weighted<=0 else 100 if limit<=0 else 100*weighted/(weighted+limit)
    return dict(amount=amount,limit=limit,weight=weight,level=level,basis=basis,missing=reason if level is None else None)


def allocate(factors):
    """Shapley allocation of the maximum. Share each newly reached tier among its occupants."""
    known={k:v["level"] for k,v in factors.items() if v["level"] is not None}
    shares=dict.fromkeys(known,0.)
    previous=0.
    for level in sorted(set(known.values())):
        participants=[k for k,v in known.items() if v>=level]
        increment=(level-previous)/len(participants)
        for k in participants:
            shares[k]+=increment
        previous=level
    # Largest remainders ensure that the displayed tenths add to the displayed score.
    tenths={k:floor(10*v) for k,v in shares.items()}
    maximum=max(known.values(),default=0.)
    target=round(10*maximum)
    for k in sorted(known,key=lambda k:10*shares[k]-tenths[k],reverse=True)[:target-sum(tenths.values())]:
        tenths[k]+=1
    components={k:dict(v,label=FACTORS[k],points=tenths[k]/10 if k in tenths else None) for k,v in factors.items()}
    complete=bool(known) and len(known)==len(factors)
    thresholds=POLICY["levels"]
    grade=next(b["label"] for b in reversed(thresholds) if maximum>=100*b["min_ratio"]/(1+b["min_ratio"]))
    return dict(score=target/10 if known else None,status="complete" if complete else "lower_bound" if known else "unavailable",
                known=len(known),total=len(factors),components=components,
                missing=[k for k in factors if k not in known],grade=grade if complete else None,
                policy=POLICY["version"],dominant=[k for k,v in known.items() if v==maximum and v>0])


def sigma_usd(notional,sigma,rho):
    a,b=(notional[s]*sigma[s] for s in SYMBOLS)
    return sqrt(HORIZON*max(0.,a*a+b*b+2*rho*a*b))


def volatility_contributions(units,market):
    if not market:return None
    x,y=(units[s]*market["sigma"][s] for s in SYMBOLS)
    rho=market["rho"]
    if x*y and rho is None:return None
    cross=x*y*(rho or 0.)
    variance=max(0.,x*x+y*y+2*cross)
    vol=sqrt(variance)
    # Cov(position P&L, book P&L) / portfolio standard deviation.
    parts={s:dict(notional=units[s],usd=(n*n+cross)/vol if vol else 0.,
                  share=(n*n+cross)/variance if variance else None) for s,n in zip(SYMBOLS,(x,y))}
    return dict(sigma_usd=vol,legs=parts,common_variance_share=2*cross/variance if variance else None,
                end=market["end"],sample=market["n"])


class DependencyAnalysis:
    def __init__(self,twin,series,index,forecast,context=None):
        self.twin=twin
        self.context=deepcopy(context or {})
        self.rows=closed_returns(series,index,4*WINDOW,twin.snapshot["asof"])
        if self.rows and twin.snapshot["asof"]-self.rows[-1][0]>=60:
            self.rows=[]
        self.rolling=[window_stats(self.rows[end-WINDOW:end]) for end in range(WINDOW,len(self.rows)+1)]
        self.current=self.rolling[-1] if self.rolling else None
        self.previous=self.rolling[-WINDOW-1] if len(self.rolling)>WINDOW else None
        self.forecast=None
        if self.current and forecast:
            day=datetime.fromtimestamp(self.current["end"]-60,NY).date().isoformat()
            if (forecast.get("asof")==day and forecast.get("known_through","") and forecast["known_through"]<day
                    and series["MNQ"][index].timestamp/1000+60==self.current["end"]):
                self.forecast=deepcopy(forecast)

    def quoted(self,symbol):
        snap=self.twin.snapshot
        q=snap.get("quotes",{}).get(symbol,{})
        bid,ask,stamp=(q.get(k) for k in ("bid","ask","timestamp"))
        return (snap.get("source")=="NH paper REST" and all(isinstance(v,(float,int)) and isfinite(v) for v in (bid,ask,stamp))
                and 0<bid<=snap["marks"][symbol]<=ask and 0<=snap["asof"]-stamp<=POLICY["quote_max_age_seconds"])

    def score(self,state,case):
        snap=self.twin.snapshot
        budget=self.twin.budget
        positions=state["positions"]
        units={s:p["qty"]*p["multiplier"]*snap["marks"][s] for s,p in positions.items()}
        held=[s for s in SYMBOLS if units[s]]
        traded=[s for s in SYMBOLS if units[s] or positions[s]["change"]]
        reserve=state["pending_order_margin"]
        margin=None if reserve is None else state["estimated_margin"]+reserve
        scale=case.get("volatility_factor",1.)
        individual={s:abs(units[s])*self.current["sigma"][s]*sqrt(HORIZON)*scale for s in SYMBOLS} if self.current else {}
        largest=max(individual.values()) if individual else None
        correlation_shock=case.get("scenario_type")=="decoupling" and "target_rho" in case
        old=(self.current or {}).get("rho") if correlation_shock else (self.previous or {}).get("rho")
        new=case["target_rho"] if correlation_shock else (self.current or {}).get("rho")
        change=0. if len(held)<2 else None
        if len(held)==2 and old is not None and new is not None and self.current:
            a=sigma_usd(units,self.current["sigma"],old)
            b=sigma_usd(units,self.current["sigma"],new)
            change=(b-a)*scale
        common=0. if not held else None
        beta=(self.current or {}).get("beta")
        if correlation_shock and self.current and self.current["sigma"]["MES"]:
            beta=new*self.current["sigma"]["MNQ"]/self.current["sigma"]["MES"]
        if self.current and (not units["MNQ"] or beta is not None):
            sensitivity=(beta or 0.)*units["MNQ"]+units["MES"]
            common=abs(sensitivity)*self.current["sigma"]["MES"]*sqrt(HORIZON)*scale
        costs=state["execution_cost"]+state["estimated_exit_cost"] if all(self.quoted(s) for s in traded) else None
        errors=[]
        for s in held:
            target="adverse_long" if units[s]>0 else "adverse_short"
            error=((self.forecast or {}).get("symbols",{}).get(s,{}).get(target,{}) or {}).get("uncertainty")
            if error is not None:
                errors.append(abs(units[s])*error/100)
        uncertainty=sum(errors) if len(errors)==len(held) else None
        loss=state["loss"]
        inputs=dict(stress=(loss,snap["equity"],"충격 순손실 / 시작 평가액"),
            budget=(loss,budget,"충격 순손실 / 설정 손실 한도"),
            margin=(margin,max(0.,state["equity"]),"추정 포지션 증거금과 미체결 주문증거금 / 충격 후 평가액","NH 주문증거금 미수신"),
            concentration=(largest if held else 0.,budget,"가장 큰 월물의 15분 손익 표준편차 / 손실 한도","연속 공통 수익률 20개 필요"),
            correlation=(None if change is None else max(0.,change),budget,"상관 변화로 증가한 15분 손익 표준편차 / 손실 한도","비교 가능한 두 상관계수 필요"),
            liquidity=(costs,budget,"호가 기준 진입 비용과 잔여 포지션 청산 비용 / 손실 한도","해당 월물의 시점 일치 NH 양방향 호가 없음"),
            common=(common,budget,"MES 시장요인에 대한 순민감도의 15분 손익 표준편차 / 손실 한도","연속 공통 수익률 또는 MES 수익률 분산 부족"))
        factors={k:factor(*v,weight=POLICY["weights"][k]) for k,v in inputs.items()}
        result=allocate(factors)
        total_risk=sum(individual.values())
        shares={s:v/total_risk for s,v in individual.items()} if total_risk>0 else None
        result.update(individual_risk_usd=individual,individual_risk_share=shares,correlation_from=old,correlation_to=new,
                      correlation_delta_usd=change,common_beta=beta,forecast_error_usd=uncertainty,
                      forecast_known_through=(self.forecast or {}).get("known_through"))
        return result

    def hedge_comparison(self,case,hedges,hedge_id):
        rows=hedges["rows"]
        selected=hedge_id or hedges["recommended"] or hedges["hold"]
        if selected not in rows:
            raise ValueError("같은 계좌의 헤지 비교 목록에서 대안을 선택하세요.")
        before=rows[hedges["hold"]]
        after=rows[selected]
        def measured(row):
            state=self.twin.state(row["changes"],case)
            score=self.score(state,case)
            return dict(order=order_label(row),qty=row["qty"],score=score["score"],known=score["known"],total=score["total"],
                        status=score["status"],grade=score["grade"],missing=[FACTORS[k] for k in score["missing"]],
                        pnl=state["net_pnl"],loss=state["loss"],cost=state["execution_cost"],margin=state["estimated_margin"],
                        es95=row["es95"],worst=row["worst"],funds=state["available_funds"],execution=row["execution"]),score
        left,ls=measured(before)
        right,rs=measured(after)
        # Apportion both maxima on exactly the same measured factors. Missing data never produce an improvement.
        common=[k for k in FACTORS if k not in ls["missing"] and k not in rs["missing"]]
        lc,rc=(allocate({k:score["components"][k] for k in common}) for score in (ls,rs))
        effects=[dict(key=k,label=FACTORS[k],before=lc["components"][k]["points"],after=rc["components"][k]["points"],
                      delta=round(rc["components"][k]["points"]-lc["components"][k]["points"],1),
                      level_before=ls["components"][k]["level"],level_after=rs["components"][k]["level"]) for k in common]
        effects.sort(key=lambda r:-abs(r["delta"]))
        options=[dict(id=r["id"],order=order_label(r),qty=r["qty"]) for r in rows.values()]
        return dict(before=left,after=right,id=selected,options=options,suggested=hedges["recommended"],
                    criteria=hedges["recommendation_basis"],effects=effects,common=len(common),
                    comparable_before=lc["score"],comparable_after=rc["score"],
                    delta=round(rc["score"]-lc["score"],1) if common else None,
                    extra_cost=round(right["cost"]-left["cost"],2),history=hedges["history"])

    def view(self,candidate,scenario,hedges=None,hedge_id=None):
        compared=self.twin.compare(candidate,scenario)
        baseline_state=compared["states"]["alternative"]
        baseline=self.score(baseline_state,{})
        changes=self.twin.plans[candidate][0]
        selected=compared["states"]["stressed"]
        cases=self.twin.available_cases()
        score=self.score(selected,cases[scenario])
        heatmap=[]
        for key,case in cases.items():
            row=dict(key=key,label=case["label"],missing=case.get("unavailable"))
            if not row["missing"]:
                state=selected if key==scenario else self.twin.state(changes,case)
                measured=score if key==scenario else self.score(state,case)
                comparable=tuple(k for k,v in measured["components"].items() if v["level"] is not None)==tuple(
                    k for k,v in baseline["components"].items() if v["level"] is not None)
                row.update(pnl=state["net_pnl"],legs={s:p["net_pnl"] for s,p in state["positions"].items()},
                           rounding=state["rounding"],score=measured["score"],status=measured["status"],
                           delta=round(measured["score"]-baseline["score"],1) if comparable else None)
            heatmap.append(row)
        pnl={s:p["net_pnl"] for s,p in selected["positions"].items()}
        units={s:p["qty"]*PRODUCTS[s]["multiplier"]*self.twin.snapshot["marks"][s] for s,p in selected["positions"].items()}
        market=dict(n=len(self.rows),window=WINDOW,current=deepcopy(self.current),previous=deepcopy(self.previous),rolling=deepcopy(self.rolling),
                    regimes=regime_stats(self.rows[-WINDOW:],units),previous_regimes=regime_stats(self.rows[-2*WINDOW:-WINDOW],units),
                    contributions=volatility_contributions(units,self.current))
        if hedges is not None:
            original=hedges["rows"][hedges["hold"]]
            if (hedges["asof"]!=compared["asof"] or hedges["scenario"]!=scenario or hedges["moves"]!=cases[scenario]["instruments"]
                    or original["qty"]!=self.twin.snapshot["qty"] or hedges["loss_limit"]!=self.twin.budget
                    or abs(original["equity"]-original["pnl"]-self.twin.snapshot["equity"])>.011):
                raise ValueError("헤지안과 위험 분석의 계좌, 손실 한도 또는 시장 충격이 다릅니다.")
        return dict(candidate=candidate,scenario=scenario,candidates=compared["candidates"],asof=compared["asof"],
                    source=compared["source"],price_source="NH 공식 조회 분봉" if compared["account_source"]=="nh_paper" else "NH 보관 분봉",
                    market=market,score=score,baseline=baseline["score"],baseline_status=baseline["status"],heatmap=heatmap,
                    graph=build_graph(self.twin,scenario,selected,self.context,self.current),policy=deepcopy(POLICY),
                    position_checks=selected["position_checks"],
                    hedge=self.hedge_comparison(cases[scenario],hedges,hedge_id) if hedges is not None else None,
                    flow=dict(label=cases[scenario]["label"],moves=compared["market"]["moves"],assumption=compared["market"]["assumption"],positions=selected["positions"],
                              pnl=selected["net_pnl"],equity=selected["equity"],rounding=selected["rounding"],
                              largest_loss=[s for s,v in pnl.items() if v==min(pnl.values()) and v<0]))
