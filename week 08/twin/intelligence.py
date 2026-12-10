"""Account-conditioned event scenarios; finite observed NH paths, no event probabilities."""
from datetime import datetime, timedelta
from functools import lru_cache
from math import ceil, log, sqrt
from statistics import correlation, fmean
import re

from . import event_evidence as evidence, intel_sources as sources, monitor, periods, releases, risk_forecast, term_market
from .counterfactual import AccountTwin
from .dependency import DependencyAnalysis
from .engine import preset
from .exposure import observed_pairs
from .hedging import HedgeSearch, order_label
from .shared import HORIZON, SYMBOLS, paired, valid_days


LABELS = {
    "cpi":("CPI 예상 상회 · 금리 부담","CPI 예상 부합 · 반응 제한","CPI 예상 하회 · 긴축 부담 완화"),
    "pce":("PCE 예상 상회 · 금리 부담","PCE 예상 부합 · 반응 제한","PCE 예상 하회 · 긴축 부담 완화"),
    "nfp":("고용 예상 상회 · 고금리 우려","고용 예상 부합 · 반응 제한","고용 예상 하회 · 완화 기대"),
    "gdp":("성장 예상 하회 · 경기 우려","성장 예상 부합 · 반응 제한","성장 예상 상회 · 이익 기대"),
    "policy":("긴축 기대 강화","정책 기대 유지","긴축 기대 완화"),
    "earnings":("실적·전망 실망","기대와 비슷한 실적","실적·전망 호조"),
    "industry":("기술주 상대 약세","두 지수 반응 제한","기술주 상대 강세"),
    "market":("두 지수 약세","반응 제한","두 지수 강세"),
}
LABELS["yields"]=("금리 상승 부담","금리 반응 제한","금리 부담 완화")
TAPE_NAMES={"vol":"15분 실현변동성 급등","volume":"15분 거래량 급증","correlation":"두 지수 상관 변화"}
TECH={"earnings","ai","chips","relative"}
MIN_BASE=10
INDUSTRY_TERMS=(r"\bagents?\b",r"data cent(?:er|re)|infrastructure",r"wafer|foundry|fabrication",r"GPU|accelerator|Blackwell|Rubin",
                r"export|tariff|sanction",r"\boil\b|crude",r"shipping|tanker",r"banking|payment",r"natural gas|\bLNG\b")


def _ny(stamp):
    return datetime.fromtimestamp(stamp,releases.NY)


def _metrics(series,i):
    if i<30:return None
    bars={s:v[i-30:i+1] for s,v in series.items()}
    if any(len(v)!=31 or any(b.timestamp-a.timestamp!=60000 for a,b in zip(v,v[1:])) for v in bars.values()):return None
    if [b.timestamp for b in bars["MNQ"]]!=[b.timestamp for b in bars["MES"]]:return None
    ret={s:[log(b.close/a.close) for a,b in zip(v,v[1:])] for s,v in bars.items()}
    measure={s+"_vol":100*sqrt(sum(x*x for x in r[-15:])) for s,r in ret.items()}
    measure.update({s+"_volume":sum(b.volume for b in v[-15:]) for s,v in bars.items()})
    try:measure["correlation"]=abs(correlation(ret["MNQ"][-15:],ret["MES"][-15:])-correlation(ret["MNQ"][:15],ret["MES"][:15]))
    except (ValueError,ArithmeticError):measure["correlation"]=None
    return measure


@lru_cache(maxsize=256)
def _peers(day,minute):
    peers=[]
    for d in [d for d in valid_days() if d<day][-40:]:
        bars=paired(d);first=_ny(bars["MNQ"][0].timestamp/1000)
        i=minute-first.hour*60-first.minute
        if 30<=i<len(bars["MNQ"])-HORIZON:
            m=_metrics(bars,i)
            if m:peers.append((d,m,monitor._window(bars,i+1)))
    return peers


def tape_events(series,i,asof):
    if not series or any(not series.get(s) for s in SYMBOLS):return [],"공통 완료 분봉 미수신"
    i=min(i,*(len(series[s])-1 for s in SYMBOLS))
    while i>=0 and series["MNQ"][i].timestamp/1000+60>asof:i-=1
    if i<0:return [],"완료 분봉 없음"
    if series["MNQ"][i].timestamp!=series["MES"][i].timestamp:return [],"두 월물의 완료 시각 불일치"
    stamp=series["MNQ"][i].timestamp/1000+60;at=_ny(stamp-60)
    detected,old_basis=monitor._tape(series,i)
    metric=_metrics(series,i)
    peers=_peers(at.date().isoformat(),at.hour*60+at.minute) if metric else []
    alerts=[]
    def add(topic,title,summary,history,rule,minimum):
        alerts.append(dict(id=f"nh-{topic}-{int(stamp)}",source="nh",topic=topic,kind="market",title=title,
                           summary=summary,issuer="",url=None,at=int(stamp),published=None,updated=None,scheduled=None,
                           collected=None,citations=[],facts={"metrics":metric or {}},paths=history,rule=rule,minimum=minimum))
    for item in detected:
        add(item["topic"],item["title"],item["headline"],item["paths"],item["basis"],item["minimum"])
    if metric:
        for key,value in metric.items():
            group=key.split("_")[-1]
            comparison=[(d,m[key],path) for d,m,path in peers if m[key] is not None]
            if value is None or len(comparison)<MIN_BASE:continue
            ordered=sorted(v for _,v,_ in comparison)
            high=ordered[ceil(.9*len(ordered))-1]
            if value<=high:continue
            similar=sorted(comparison,key=lambda r:(abs(r[1]-value),r[0]))[:10]
            unit={"vol":"%","volume":"계약","correlation":""}[group]
            title=("" if group=="correlation" else key[:3]+" ")+TAPE_NAMES[group]
            add(key,title,f"관측 {value:,.3f}{unit} · 같은 시각의 이전 {len(ordered)}일 90백분위 {high:,.3f}{unit}",
                {d:path for d,_,path in similar},"이전 거래일 같은 시각의 관측치가 가까웠던 날의 다음 15분",3)
            alerts[-1]["facts"].update(statistic=key,observed=value,threshold=high,comparison_days=len(ordered),unit=unit)
    status=f"완료봉 {at:%m/%d %H:%M} 뉴욕 · 거래량·변동성·상관 비교 표본 {len(peers)}일"
    return alerts,status if peers else old_basis+" · 거래량·변동성·상관 기준 표본 부족"


@lru_cache(maxsize=256)
def _open_history(before_day):
    paths={}
    for day in [d for d in valid_days() if d<before_day][-40:]:
        series=paired(day)
        i=next((i for i,b in enumerate(series["MNQ"]) if _ny(b.timestamp/1000).strftime("%H:%M")=="09:30"),None)
        if i is not None and i+HORIZON<=len(series["MNQ"]):paths[day]=monitor._window(series,i)
    return paths


def _next_open(date):
    limit=(date+timedelta(days=4)).isoformat()
    day=next((d for d in valid_days() if date.isoformat()<=d<=limit),None)
    if not day:return None
    return monitor._release_window("session",int(datetime.fromisoformat(day).replace(hour=9,minute=30,tzinfo=releases.NY).timestamp()))


def _previous_paths(event,observations,price_cutoff,knowledge):
    topic=event["topic"]
    if event.get("paths") is not None:return dict(event["paths"])
    paths={}
    if topic=="yields":
        delta=event["facts"].get("ten_year_change_bp")
        if delta is None:return {}
        rates={}
        for r in observations:
            change=r.get("facts",{}).get("ten_year_change_bp")
            if (r["topic"]!=topic or change is None or r["at"]>=price_cutoff or r["collected"]>knowledge
                or (r.get("updated") or 0)>knowledge or change*delta<0):continue
            sample=_next_open(_ny(r["at"]).date()+timedelta(days=1))
            if sample and sample[1]<=price_cutoff:
                rates[sample[0]]=(abs(change-delta),dict(sample[2],release=evidence.source_ref(r)))
        return {d:p for d,(_,p) in sorted(rates.items(),key=lambda v:(v[1][0],v[0]))[:12]}
    for r in observations:
        if (r["kind"]!="published" or r["topic"]!=topic or r["at"]>=min(price_cutoff,event["at"])
            or (r.get("updated") or 0)>knowledge):continue
        if r["collected"]>knowledge and not r.get("reconstructed"):continue
        if topic in ("earnings","chips","ai") and r["issuer"]!=event["issuer"]:continue
        if topic in ("chips","ai","geopolitics","oil") and not any(
            re.search(term,event["title"],re.I) and re.search(term,r["title"],re.I) for term in INDUSTRY_TERMS):continue
        if not r.get("published"):continue
        instant=ceil(r["published"]/60)*60
        date_key=_ny(instant).date().isoformat()
        seq=evidence.archive_day(date_key)
        pos=next((i for i,b in enumerate(seq["MNQ"]) if b.timestamp==instant*1000),None) if seq else None
        if pos is not None and pos+HORIZON<=len(seq["MNQ"]):
            sample=(date_key,instant+HORIZON*60,monitor._window(seq,pos))
        elif topic in ("cpi","production","jolts","statement","minutes"):
            sample=monitor._release_window(topic,r["at"])
        elif topic in ("nfp","gdp","pce","earnings","speech"):
            t=_ny(r["at"]);date=t.date()
            if t.hour*60+t.minute>570:date+=timedelta(days=1)
            sample=_next_open(date)
        else:continue
        if sample and sample[1]<=price_cutoff:
            old=paths.get(sample[0],{}).get("release")
            if not old or (r["at"],not r.get("reconstructed"))>(old["at"],not old.get("reconstructed")):
                paths[sample[0]]=dict(sample[2],release=evidence.source_ref(r))
    return paths


def _bucket(paths,tech,quiet=None):
    groups=[{}, {}, {}]
    order=sorted(paths,key=lambda d:(max(abs(paths[d][s][-1]) for s in SYMBOLS),d))
    quiet_days=order[:ceil(len(order)/5)] if quiet is None else [d for d in order if max(abs(paths[d][s][-1]) for s in SYMBOLS)<=quiet]
    for d in quiet_days:groups[1][d]=paths[d]
    for d,p in paths.items():
        n,e=(p[s][-1] for s in SYMBOLS)
        if (n<0 and n<e) if tech else max(n,e)<0:groups[0][d]=p
        if (n>0 and n>e) if tech else min(n,e)>0:groups[2][d]=p
    return groups


def branches(event,observations,cutoff,knowledge,own=None,period="15min"):
    t=event["topic"]
    name=t if t in LABELS else "industry" if t in TECH else "policy" if t in ("statement","minutes","speech") else "market"
    labels=LABELS[name]
    if event["kind"]=="published" and t in ("cpi","pce","nfp","gdp"):
        labels=("발표 후 두 지수 약세","발표 후 제한적 반응","발표 후 두 지수 강세")
    # Correlation/price signals have their own follow-on observations; do not impute missing directions.
    if event["kind"]!="advisory":cutoff=min(cutoff,event["at"])
    if own is None:own=_previous_paths(event,observations,cutoff,knowledge)
    is_tape=event["kind"]=="market"
    date_key=_ny(cutoff).date().isoformat()
    if period=="1d":
        try:daily=term_market.session_paths(date_key)
        except ValueError:daily={}
        sessions=periods.session_days()
        following=dict(zip(sessions,sessions[1:]))
        own={following[d]:daily[following[d]] for d in own if following.get(d) in daily}
        proxy={} if is_tape else daily
    else:proxy={} if is_tape else _open_history(date_key)
    proxies=_bucket(proxy,t in TECH)
    quiet=max((max(abs(p[s][-1]) for s in SYMBOLS) for p in proxies[1].values()),default=None)
    direct_groups=_bucket(own,t in TECH,quiet)
    for index,label in enumerate(labels):
        samples=direct_groups[index]
        allowed=t!="oil" or bool(re.search(r"global|world|OPEC|crude oil prices",event["title"],re.I))
        if t=="geopolitics":
            allowed=bool(re.search(r"\boil\b|\bgas\b|shipping|banking|semiconductor|critical minerals|trade|energy",event["title"],re.I))
        if is_tape:
            basis="과거 유사 신호 관측일 다음 거래일의 NH 일봉" if period=="1d" else event["rule"]
            if len(own)<event["minimum"]:samples={}
        elif samples:
            basis=("과거 유사 이슈 관측일 다음 거래일의 NH 종가 변화" if period=="1d" else
                   "비슷한 10년물 금리 변화 뒤 다음 보관 정규장 첫 15분" if t=="yields" else "같은 종류의 과거 발표 후 보관된 15분")
            if len(samples)<3:basis+=f" · {len(samples)}회 개별 관측"
        elif allowed and len(proxies[index])>=3:
            samples=proxies[index]
            basis=("일반 시장 대용 · 같은 방향으로 움직인 NH 일봉의 전일 종가 대비 변화" if period=="1d" else
                   "일반 시장 대용 · 과거 뉴욕 09:30~09:45 동일 방향 가격 반응")
        else:samples={};basis="월물에 연결할 관측 표본 부족"
        yield label,basis,samples,len(direct_groups[index])


def _scenario(moves,label):
    sc=dict(preset("decoupling" if moves["MNQ"]*moves["MES"]<0 else "joint_decline"),fixed_direction=True,
            instruments=moves,label=label,slippage_ticks=1,margin_factor=1.)
    return sc


def evaluate(form,snap,market,events,observations,keep,period="15min"):
    from .daily_risk import contract_window_note
    series,i,at,day,stats,forecast,issues=market
    req={form.symbol:form.direction*form.lots} if form.include_order else {}
    plans={k:dict(changes=v,order=list(v)) for k,v in (("hold",{}),("full",req))}
    flat=not any(snap["qty"][s]+req.get(s,0) for s in SYMBOLS)
    neutral=_scenario(dict.fromkeys(SYMBOLS,0.),"가격 유지")
    twin=AccountTwin(snap,plans,"hold",neutral,stats,form.budget,form.leverage,form.include_order,False)
    dep=DependencyAnalysis(twin,series,i,forecast)
    base=twin.state(req,neutral);bs=dep.score(base,neutral)
    base_score=dict(value=bs["score"],status=bs["status"],known=bs["known"])
    states={}
    def price(path,minute=-1):
        endpoints=tuple(path[s][minute] for s in SYMBOLS)
        if endpoints not in states:
            sc=_scenario(dict(zip(SYMBOLS,endpoints)),"가정 가격")
            states[endpoints]=twin.state(req,sc)
        return states[endpoints]
    public=[];observed={}
    account_bars=series if snap["source"]=="NH paper REST" else None
    daily=period=="1d"
    for event in events:
        row={k:v for k,v in event.items() if k not in ("paths","minimum","rule")}
        price_cutoff=min(keep,snap["asof"])
        row.update(branches=[],potential=None,worst=None,rank=None,period=period,horizon_minutes=1440 if daily else HORIZON,
                   research=evidence.release_evidence(event,observations,keep),
                   reaction=evidence.event_reaction(event,price_cutoff,account_bars))
        row["contract_note"]=contract_window_note(event,{s:snap["qty"][s]+req.get(s,0) for s in SYMBOLS},period,snap["asof"])
        if row["contract_note"]:
            row.update(precedents=[],loss=None)
            public.append(row)
            continue
        if event["kind"]=="market":
            row["reaction"]["before"]=evidence.measured_window(event["at"]-60*HORIZON,price_cutoff,account_bars)
        own=_previous_paths(event,observations,min(price_cutoff,event["at"]),keep)
        recent=[path for _,path in sorted(own.items(),reverse=True) if path.get("release")][:3]
        row["precedents"]=[evidence.sample_evidence(path,price_cutoff,"event",account_bars) for path in recent]
        for j,(label,basis,samples,direct_n) in enumerate(branches(event,observations,price_cutoff,keep,own,period)):
            b=dict(id=str(j),label=label,basis=basis,n=len(samples),event_n=direct_n,reference=None,probability=None,
                   market_range=None,moves=None,loss=None,mean_loss=None,score=None,hedges=[],key=None,
                   sample_max_loss=None,evidence=None,uncertainty=evidence.interpretation(None,0))
            row["branches"].append(b)
            if not samples:continue
            priced=sorted((price(path)["net_pnl"],d) for d,path in samples.items())
            _,ref=priced[ceil(.1*len(priced))-1]
            path=samples[ref];moves={s:path[s][-1] for s in SYMBOLS}
            state=price(path);sc=_scenario(moves,label);score=dep.score(state,sc)
            kind="tape" if event["kind"]=="market" else "event" if direct_n else "proxy"
            proof=evidence.sample_evidence(path,price_cutoff,kind,account_bars)
            change=(round(score["score"]-bs["score"],1)
                    if score["score"] is not None and bs["score"] is not None and score["missing"]==bs["missing"] else None)
            b.update(reference=ref,market_range={s:[min(p[s][-1] for p in samples.values()),max(p[s][-1] for p in samples.values())] for s in SYMBOLS},
                     moves=moves,range_available=len(samples)>=3,loss=state["loss"],market_loss=max(0.,-state["market_pnl"]),net_pnl=state["net_pnl"],
                     target_equity=state["equity"],equity_path=[price(path,t)["equity"] for t in range(len(path["MNQ"]))],
                     mean_loss=round(fmean(max(0.,-pnl) for pnl,_ in priced),2),
                     sample_max_loss=round(max(0.,-priced[0][0]),2),max_loss_day=priced[0][1],
                     attribution=state["positions"],cost=state["execution_cost"],
                     representative_rank=ceil(.1*len(priced)),evidence=proof,
                     uncertainty=evidence.interpretation(kind,len(priced),proof.get("delay_minutes") if proof else None),
                     score=dict(value=score["score"],status=score["status"],known=score["known"],change=change))
            observed[(row["id"],str(j))]=dict(topic=event["topic"],source=sources.ALL_SOURCES.get(event["source"],("NH 완료 분봉",))[0],
                         title=label,period=period,headline=event["title"],url=event["url"],published=event.get("published"),
                         kind=event["kind"],scheduled=event.get("scheduled"),observed_at=event["at"],
                          price_evidence=proof,price_kind=kind,collected=event.get("collected"),
                         channel=label+" → 두 월물 가격 → 계좌",paths=samples,reference=ref,samples=len(samples),
                         asof=snap["asof"],basis=basis,rule="관측 가격 조건부 경로",loss=state["loss"],pnl=state["net_pnl"])
        priced=[b for b in row["branches"] if b["loss"] is not None]
        if priced:
            adverse=max(priced,key=lambda b:(b["market_loss"],b["loss"],b["n"]))
            row.update(potential=adverse["market_loss"],worst=adverse["id"],loss=adverse["loss"])
        public.append(row)
    # Shared assumptions can produce exact ties. Never invent a probability to break one.
    ranked=sorted((r for r in public if r["potential"] and not flat),key=lambda r:(-r["potential"],
                  "대용" in r["branches"][int(r["worst"])]["basis"],abs(r["at"]-keep),r["id"]))
    distinct=[];proxies={};daily_signals={}
    for r in ranked:
        b=r["branches"][int(r["worst"])]
        if daily and r["kind"]=="market" and r["topic"] in ("MNQ_vol","MES_vol","MNQ_volume","MES_volume"):
            # Matching signals share one rank only if every branch uses the
            # same sessions from the same joint MNQ/MES daily price series.
            cases=tuple((c["label"],c["reference"],tuple(sorted(observed.get((r["id"],c["id"]),{}).get("paths",{}))))
                        for c in r["branches"])
            identity=(r["source"],r["at"],r["topic"].split("_")[1],cases)
            if identity in daily_signals:
                primary=daily_signals[identity]
                primary.setdefault("matching_signals",[]).append(r["id"])
                r["ranked_with"]=primary["id"]
                continue
            daily_signals[identity]=r
        # A common proxy date/price pair is a single account exposure, even when different events point to it.
        if "대용" in b["basis"]:
            identity=(b["reference"],*(b["moves"][s] for s in SYMBOLS))
            if identity in proxies:
                proxies[identity].setdefault("related",[]).append(r["id"])
                continue
            proxies[identity]=r
        distinct.append(r)
    for j,r in enumerate(distinct[:3]):
        r["rank"]=1+sum(a["potential"]>r["potential"] for a in distinct[:j])
        r["tied_count"]=sum(a["potential"]==r["potential"] for a in distinct)
    picks=[r["id"] for r in distinct[:3]]
    prior=() if at is None else observed_pairs(day,at.hour*60+at.minute-550)
    hedges={}
    for r in public:
        for b in r["branches"]:
            if not b["moves"]:continue
            key=tuple(b["moves"][s] for s in SYMBOLS)
            if key not in hedges:
                event_twin=AccountTwin(snap,plans,"hold",_scenario(b["moves"],b["label"]),stats,form.budget,form.leverage,
                                       form.include_order,False)
                h=HedgeSearch(event_twin,prior,form.cost_budget,issues,stats.get("beta_mnq_on_mes"),
                              analysis_horizon=r["horizon_minutes"],fixed_horizon=daily).view()
                chosen=[]
                options=list(h["picks"])
                if h["recommended"] and not any(p["id"]==h["recommended"] for p in options):
                    options.append(dict(id=h["recommended"],criteria=[h["recommendation_basis"]]))
                for p in options:
                    row=h["rows"][p["id"]]
                    legs=[(s,leg["label"]) for s,leg in row["legs"].items() if leg["delta"]]
                    effect=legs[0][1] if len(legs)==1 else " · ".join(f"{s} {label}" for s,label in legs)
                    chosen.append(dict(criteria=p["criteria"],recommended=p["id"]==h["recommended"],order=order_label(row),position_effect=effect,qty=row["qty"],changes=row["changes"],
                                       loss=row["stress"],cost=row["cost"],saved=row["saved"],worst=row["worst"],status=row["execution"]["status"]))
                hedges[key]=chosen,h["decision"]["reason"]
            b["hedges"],b["hedge_reason"]=hedges[key]
    return public,picks,observed,base_score,flat,base

def scan(form,snap,market,mode,*,dataset=None,clock=None,period="15min"):
    import time
    if mode not in ("latest","replay","capture"):raise ValueError("시장 이슈 시점을 확인하세요.")
    archived,status_archive=sources.historical()
    rows,status=(dataset if dataset is not None else sources.all_live() if mode=="latest" else (archived,status_archive))
    ceiling=sources.packaged().get("collected",0)
    cutoff=(time.time() if clock is None else clock) if mode=="latest" else ceiling if mode=="capture" else snap["asof"]
    if mode!="latest" and snap["source"]=="NH paper REST" and snap["asof"]>cutoff:
        raise ValueError("과거 시점 재현에는 같은 시점 또는 이전의 계좌가 필요합니다.")
    events=sources.visible(rows,cutoff)
    tape,observation=tape_events(market[0],market[1],snap["asof"])
    bars=market[0];idx=market[1]
    bar_times={s:next((b.timestamp//1000+60 for b in reversed((bars or {}).get(s,[])[:idx+1])
                       if b.timestamp//1000+60<=snap["asof"]),None) for s in SYMBOLS}
    last_bar=bar_times["MNQ"] if bar_times["MNQ"]==bar_times["MES"] else None
    aligned=last_bar is not None and 0<=cutoff-last_bar<=180 and 0<=cutoff-snap["asof"]<=180
    if aligned:events.extend(tape)
    else:observation="계좌 시세가 이슈 시각과 달라 현재 장중 이상 순위에서 제외 · "+observation
    results,top,details,base,flat,base_state=evaluate(form,snap,market,events,[*rows,*archived],cutoff,period)
    official=snap["source"]=="NH paper REST"
    context=("mixed" if not aligned else "replay" if mode!="latest" else "hypothetical" if not official
             else "incomplete" if market[6] else "current")
    def fresh(r):
        if r["kind"]=="market":return aligned
        state=status.get(r["source"],{})
        return (state.get("status")=="ok" and not r.get("reconstructed") and r.get("collected") is not None
                and 0<=cutoff-r["collected"]<=600)
    for r in results:
        potential=r["potential"]
        r["analysis_mode"]="stale_sources" if context=="current" and not fresh(r) else context
        largest=max((b["sample_max_loss"] for b in r["branches"] if b["sample_max_loss"] is not None),default=None)
        r["grade"]=evidence.budget_grade(r.get("loss"),form.budget,largest)
        r["symbols"]=list(SYMBOLS)
        r["account_symbols"]=[s for s in SYMBOLS if snap["qty"][s]+(form.lots*form.direction if form.include_order and s==form.symbol else 0)]
        r["importance"]=("현재 선물 포지션 없음" if flat else "가격 근거 부족" if potential is None else
                         "설정 손실 한도 초과" if r["loss"]>form.budget else "시나리오 손실 발생" if potential else "가정 내 시장 손실 없음")
    by_id={r["id"]:r for r in results}
    if context=="current" and (any(not fresh(by_id[k]) for k in top) or not top and not any(fresh(r) for r in results)):
        context="stale_sources"
    for (event_id,_),item in details.items():
        item["analysis_mode"]=by_id[event_id]["analysis_mode"]
        item["news_cutoff"]=cutoff
    prioritized=[by_id[k] for k in top]+[r for r in results if r["id"] not in top]
    forecast=None
    if last_bar is not None and market[2] and last_bar==bars["MNQ"][idx].timestamp//1000+60:
        forecast=(risk_forecast.infer(bars,idx,market[3]) if official else risk_forecast.archive_inference(market[3],idx))
        forecast=forecast[0] if forecast and forecast[0]["origin"]==last_bar else None
    earnings={}
    for r in sorted(rows,key=lambda e:-e["at"]):
        if r["topic"]=="earnings" and r["at"]<=cutoff and r["collected"]<=cutoff and (r.get("updated") or 0)<=cutoff:
            earnings.setdefault(r["issuer"],{k:r[k] for k in ("issuer","title","at","published","updated","collected","url")})
    if mode!="latest":
        status={k:dict(v,status="later_capture") if v.get("last_ok") and v["last_ok"]>cutoff else v for k,v in status.items()}
    from . import daily_risk
    qty={s:snap["qty"][s]+(form.lots*form.direction if form.include_order and s==form.symbol else 0) for s in SYMBOLS}
    return dict(mode=mode,period=period,asof=cutoff,account_asof=snap["asof"],account_source="NH paper REST" if snap["source"]=="NH paper REST" else "synthetic",
                account_label=snap["source"],
                holdings={s:snap["qty"][s]+(form.lots*form.direction if form.include_order and s==form.symbol else 0) for s in SYMBOLS},
                bar_asof=last_bar,bar_times=bar_times,analysis_mode=context,original_holdings=dict(snap["qty"]),equity=snap["equity"],flat=flat,loss_limit=form.budget,baseline_score=base,
                top=top,events=prioritized,sources=status,market_status=observation,tape_aligned=aligned,
                earnings=list(earnings.values()),issues=market[6],market_forecast=forecast,
                calendar=daily_risk.calendar(results,cutoff,qty),watch=daily_risk.watch(results,context,cutoff,form,base_state,base)),details
