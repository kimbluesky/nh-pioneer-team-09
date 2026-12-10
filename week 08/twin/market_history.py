"""Real, paired NH OHLC observations. Daily returns never bridge two different contracts."""
from bisect import bisect_left, bisect_right
from datetime import date, datetime
from functools import lru_cache
from hashlib import sha256
import json
from math import floor, isfinite, log
from statistics import stdev

from . import intel_sources, periods, term_market
from .forecast import relationship
from .shared import ROOT, SYMBOLS


def validate_bars(values):
    if len(values)!=4 or not all(isinstance(x,(int,float)) and isfinite(x) for x in values):
        raise ValueError("일봉 OHLC 형식 오류")
    o,h,l,c=values
    if not 0<l<=min(o,c)<=max(o,c)<=h:raise ValueError("일봉 가격 범위 오류")
    return values


@lru_cache(maxsize=1)
def daily_series():
    raw=term_market.archive()[0]
    legs={};active={};assigned=set()
    # Optional, archived distinct delivery months with a predeclared switch date.
    # Each segment must include the new contract's close on the session before its switch.
    extra=ROOT/"data/quarterly-history.json"
    segments=[]
    if extra.exists():
        package=json.loads(extra.read_text("utf8"))
        segments=package["segments"]
        if sha256(json.dumps(segments,separators=(",",":")).encode()).hexdigest()!=package["sha256"]:
            raise ValueError("월물 연결 원자료 해시 불일치")
    segments=[*segments,dict(contracts=raw["contracts"],rows=raw["rows"],multipliers={"MNQ":2,"MES":5},
                              active_from=None,expiry="2026-12-18",captured=raw["captured"])]
    for segment in segments:
        codes=tuple(segment["contracts"][s] for s in SYMBOLS)
        if any(not code.startswith(s) for s,code in zip(SYMBOLS,codes)):raise ValueError("상품·월물 불일치")
        spec=dict(contracts=dict(zip(SYMBOLS,codes)),multipliers=segment["multipliers"])
        if any(not isfinite(spec["multipliers"][s]) or spec["multipliers"][s]<=0 for s in SYMBOLS):
            raise ValueError("계약승수 자료 오류")
        quotes=legs.setdefault(codes,{})
        last_complete=periods.completed_session(datetime.fromisoformat(segment["captured"]).timestamp())
        if segment["active_from"]:
            declared=set(periods.session_range(segment["active_from"],segment["active_to"]))
            if not declared or declared&assigned or segment["active_to"]>segment["expiry"]:raise ValueError("월물 교체 기간이 중복되거나 만기를 넘습니다.")
            assigned.update(declared)
        for day,a,b in segment["rows"]:
            date.fromisoformat(day)
            if day>last_complete:continue
            if day>segment["expiry"]:raise ValueError("만기 이후 실제 월물 시세")
            bar=tuple(validate_bars(v) for v in (a,b))
            if day in quotes and quotes[day]!=bar:raise ValueError("월물별 일봉 충돌")
            quotes[day]=bar
            if segment["active_from"] and segment["active_from"]<=day<=segment["active_to"]:
                if day in active:raise ValueError("해당 거래일의 대표 월물이 중복됩니다.")
                active[day]=(codes,spec)
            elif not segment["active_from"] and day not in assigned:
                active[day]=(codes,spec)
    return active,legs


def prior_contract_bars(origin, contracts, limit=90):
    """Completed, unadjusted sessions of the two contracts actually being stressed."""
    key = tuple(contracts[s] for s in SYMBOLS)
    quotes = daily_series()[1].get(key, {})
    calendar = periods.sessions()
    days = sorted(d for d in quotes if d in calendar and calendar[d][1] <= origin)[-limit:]
    return {s: [[calendar[d][1], *quotes[d][i]] for d in days] for i, s in enumerate(SYMBOLS)}


def metrics(bars,initial):
    last=initial;peak=initial;drawdown=0.;returns=[];logs=[]
    for bar in bars:
        close=bar[-1];returns.append(close/last-1);logs.append(log(close/last))
        peak=max(peak,close);drawdown=min(drawdown,close/peak-1);last=close
    worst=min(range(len(returns)),key=returns.__getitem__)
    # Exact empirical 5% mass, including the fractional observation at its boundary.
    mass=len(returns)*.05
    ordered=sorted(returns);whole=floor(mass)
    es=-(sum(ordered[:whole])+(mass-whole)*ordered[min(whole,len(ordered)-1)])/mass if mass>=1 else None
    k=min(20,len(logs)//2)
    return dict(total=last/initial-1,mdd=drawdown,es95=es,worst=returns[worst],worst_at=bars[worst][0],
                volatility=stdev(logs) if len(logs)>=2 else None,window=k if k>=5 else None,
                early_vol=stdev(logs[:k]) if k>=5 else None,late_vol=stdev(logs[-k:]) if k>=5 else None),logs


def summarize(bars,baseline):
    calculated={};logs=[]
    for s in SYMBOLS:
        calculated[s],values=metrics(bars[s],baseline[s]);logs.append(values)
    k=calculated["MNQ"]["window"]
    return dict(symbols=calculated,correlation=relationship(*logs),
                early_corr=relationship(*(v[:k] for v in logs)) if k else None,
                late_corr=relationship(*(v[-k:] for v in logs)) if k else None,window=k)


def release_windows(stamps,baseline,bars,interval):
    results=[];seen=set()
    # A historical event study may consult later-collected archives. Only the
    # original official publication time and topic are used for alignment.
    for row in intel_sources.historical()[0]:
        at=row.get("published");topic=row["topic"]
        if (row["kind"]!="published" or not at or topic not in {"cpi","pce","nfp","gdp","statement","minutes"}
            or row.get("facts",{}).get("time_precision")=="date" or (at,topic) in seen):continue
        if not stamps[0]<=at<stamps[-1]:continue
        before=bisect_right(stamps,at)-1
        # Last two completed closes before/at release; the following close includes the release.
        if before<1 or before+1>=len(stamps):continue
        seen.add((at,topic))
        changes={}
        for s in SYMBOLS:
            closes=[baseline[s],*(b[-1] for b in bars[s])]
            changes[s]=[closes[before]/closes[before-1]-1,closes[before+1]/closes[before]-1]
        results.append(dict(title=intel_sources.NAMES.get(topic,topic),url=row["url"],published=at,
                            from_at=stamps[before-1],split_at=stamps[before],to_at=stamps[before+1],changes=changes))
    return sorted(results,key=lambda r:r["published"],reverse=True)


def daily_history(origin,period,start=None,end=None):
    active,legs=daily_series();days=periods.session_days();last=periods.completed_session(origin)
    available=sorted(d for d in active if d<=last)
    if not available:raise ValueError("기준 시점 이전의 NH 공통 일봉이 없습니다.")
    j=bisect_left(days,available[-1])
    while j>0 and days[j-1] in active:j-=1
    coverage=f"공통 일봉 {available[0]} ~ {available[-1]} 중 {len(available)}일 · 최근 연속 구간 {days[j]} ~ {available[-1]}"
    if start or end:
        if not start or not end or start>end or end>last:raise ValueError("시작일과 종료일은 기준 시각까지 완료된 거래일 범위에서 지정하세요. "+coverage)
        if date.fromisoformat(end)>term_market.months_after(date.fromisoformat(start),60):raise ValueError("사용자 지정 기간은 최대 5년입니다.")
        selected=periods.session_range(start,end)
    else:
        anchor=periods.date_shift(date.fromisoformat(last),period,-1).isoformat()
        selected=periods.session_range(anchor,last)
        if selected and selected[0]==anchor:selected=selected[1:]
    if not selected:raise ValueError("선택한 기간에 거래 세션이 없습니다.")
    first_index=bisect_left(days,selected[0])
    if not first_index:raise ValueError("시작 전 거래일의 기준 종가가 없습니다.")
    prev=days[first_index-1]
    missing=[d for d in selected if d not in active]
    if missing:raise ValueError(f"요청한 {len(selected)}거래일 중 {len(missing)}일의 공통 일봉이 없습니다. 첫 누락 {missing[0]}. "+coverage)
    keys={active[d][0] for d in selected}
    switched=len(keys)>1
    bars={s:[] for s in SYMBOLS};baseline={};rolls=[];previous_key=None
    stamps=[periods.sessions()[prev][1]]
    for day in selected:
        key,spec=active[day];quotes=legs[key]
        if prev not in quotes:raise ValueError(f"{day} 월물의 전 거래일 {prev} 기준 종가가 없습니다. "+coverage)
        if previous_key and previous_key!=key:
            rolls.append(dict(date=day,previous=previous_key,current=key,multipliers=spec["multipliers"]))
        for j,s in enumerate(SYMBOLS):
            anchor=quotes[prev][j][-1]
            if s not in baseline:baseline[s]=100. if switched else anchor
            factor=(bars[s][-1][-1] if bars[s] else baseline[s])/anchor if switched else 1.
            bars[s].append([day,*(v*factor for v in quotes[day][j])])
        previous_key=key;prev=day;stamps.append(periods.sessions()[day][1])
    return dict(bars=bars,metrics=summarize(bars,baseline),events=release_windows(stamps,baseline,bars,"day"),
                count=len(selected),start=selected[0],end=selected[-1],basis="return_index" if switched else "contract",
                contracts=[list(k) for k in sorted(keys)],rolls=rolls,interval="day",coverage=coverage,
                multipliers=active[selected[-1]][1]["multipliers"])


def minute_history(series,index,period):
    length=periods.minutes(period)
    if not series or index<length:raise ValueError(f"요청한 {length}분의 이전 종가와 연속 공통 분봉이 필요합니다. 현재 기준 시각에서 {max(0,index)}분까지 비교할 수 있습니다.")
    bars={};base={};codes=term_market.archive()[0]["contracts"]
    for s in SYMBOLS:
        window=series[s][index-length:index+1]
        if len(window)!=length+1 or any(b.timestamp-a.timestamp!=60000 for a,b in zip(window,window[1:])):
            raise ValueError("분봉 사이에 빈 거래 구간이 있습니다.")
        base[s]=window[0].close
        bars[s]=[[b.timestamp//1000,b.open,b.high,b.low,b.close] for b in window[1:]]
    stamps=[b.timestamp//1000+60 for b in window]
    if [b[0] for b in bars["MNQ"]]!=[b[0] for b in bars["MES"]]:raise ValueError("월물별 분봉 시각이 다릅니다.")
    return dict(bars=bars,metrics=summarize(bars,base),events=release_windows(stamps,base,bars,"minute"),
                count=length,start=stamps[0],end=stamps[-1],basis="contract",contracts=[list(codes.values())],
                rolls=[],interval="minute",coverage="동일 시각의 완료 1분봉",multipliers={"MNQ":2,"MES":5})
