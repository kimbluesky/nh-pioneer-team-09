"""Conditional joint futures paths. Daily NH OHLC and dated Fed quarterly assumptions."""
import calendar
import hashlib
import json
import math
import random
import re
from datetime import date, timedelta
from functools import lru_cache
from statistics import covariance, fmean, median, variance

from . import exposure, event_study, conditional_outlook, shock_paths
from .shared import ROOT, SYMBOLS, PRODUCTS

DRAWS = 81
BLOCK = 5
MIN_DAYS = 25
NUMBER_WORDS = {"한":1,"하나":1,"두":2,"세":3,"석":3,"넉":4,"다섯":5,"여섯":6}
PERIOD = re.compile(r"(?<![\d.])(?P<n>[1-9]\d{0,3}|다섯|여섯|하나|한|두|세|석|넉)\s*(?P<u>거래일|영업일|개월|주일|달|일(?![본어어나정])|주(?![가식문요변])|년)")
SPECIAL = {"내일":"1d","다음 주":"1w","다음 달":"1m","내년":"1y","사흘":"3d","이틀":"2d","일주일":"1w","일 년":"1y"}
UNITS = {"거래일":"b","영업일":"b","일":"d","주일":"w","주":"w","달":"m","개월":"m","년":"y"}
LABELS = {"h":"시간","d":"일","b":"영업일","w":"주","m":"개월","y":"년"}
LIMITS = {"d":1095,"b":780,"w":156,"m":36,"y":3}


def requested(text):
    for m in PERIOD.finditer(text):
        token, unit = m["n"], UNITS[m["u"]]
        n = int(token) if token.isdigit() else NUMBER_WORDS[token]
        if unit=="y" and n>=1900:  # a calendar year, not a horizon
            continue
        if unit in ("m","y") and re.match(r"\s*(?:물|만기|국채|채권|미\s*국채|미국채|금리|수익률\s*(?:금리|곡선))",text[m.end():]):
            continue
        return str(n)+unit, (text[:m.start()]+" "+text[m.end():]).strip()
    for term, code in SPECIAL.items():
        if term in text:
            return code, text.replace(term," ").strip()
    return None, text


def split_period(code):
    if code=="4h":return 4,"h"
    m = re.fullmatch(r"([1-9]\d{0,3})([dbwmy])",code)
    if not m or int(m[1]) > LIMITS[m[2]]:
        raise ValueError("기간은 1일부터 3년까지 지정할 수 있습니다. 3년 이후의 거시 시나리오는 제공되지 않습니다.")
    return int(m[1]),m[2]


def months_after(d,n):
    index = d.year*12+d.month-1+n
    y,m = divmod(index,12)
    return date(y,m+1,min(d.day,calendar.monthrange(y,m+1)[1]))


def grid(origin,code):
    from bisect import bisect_left,bisect_right
    from .periods import session_days
    n,u = split_period(code)
    calendar_days=session_days()
    begin=bisect_right(calendar_days,origin.isoformat())
    if u=="b":
        stop=begin+n-1
    else:
        end=months_after(origin,n*(12 if u=="y" else 1)) if u in ("m","y") else origin+timedelta(days=n*(7 if u=="w" else 1))
        stop=bisect_left(calendar_days,end.isoformat())
    if stop>=len(calendar_days) or origin.isoformat()<calendar_days[0]:raise ValueError("CME 거래 달력 범위를 벗어났습니다.")
    return [date.fromisoformat(d) for d in calendar_days[begin:stop+1]]


@lru_cache(maxsize=1)
def archive():
    data=json.loads((ROOT/"data/scenario-daily.json").read_text(encoding="utf8"))
    digest=hashlib.sha256(json.dumps(data["rows"],separators=(",",":")).encode()).hexdigest()
    if digest!=data["sha256"]:raise ValueError("NH 일봉 원본 검증 오류")
    fed=json.loads((ROOT/"data/supervisory-paths.json").read_text(encoding="utf8"))
    return data,fed


def group_key(day,interval):
    if interval=="week":return day.isocalendar()[:2]
    if interval=="month":return day.year,day.month
    return day


def merge(bars):
    return [bars[0][0],max(b[1] for b in bars),min(b[2] for b in bars),bars[-1][3]]


def buckets(days,interval):
    groups=[]
    for i,day in enumerate(days):
        if not groups or group_key(days[groups[-1][0]],interval)!=group_key(day,interval):
            groups.append([])
        groups[-1].append(i)
    return groups


@lru_cache(maxsize=64)
def calibration(day):
    from .periods import session_days, completed_session
    from datetime import datetime
    raw,fed=archive()
    cutoff=completed_session(datetime.fromisoformat(raw["captured"]).timestamp())
    history=[(date.fromisoformat(d),(a,b)) for d,a,b in raw["rows"] if d<day and d<=cutoff]
    if not history or (date.fromisoformat(day)-history[-1][0]).days>10:
        raise ValueError("기준일 직전 10일 안에 함께 거래된 두 월물의 NH 일봉이 없습니다.")
    rows=[]; blocks=[]; run=[]
    days=session_days();following=dict(zip(days,days[1:]))
    for (prev,old),(now,new) in zip(history,history[1:]):
        if following.get(prev.isoformat())!=now.isoformat():
            run=[];continue
        # Each draw keeps both instruments and their gaps and wicks together.
        shapes=[]
        for before,(o,h,l,c) in zip(old,new):
            shapes.append((math.log(c/before[3]),o/before[3],h/max(o,c),l/min(o,c)))
        rows.append((now.isoformat(),shapes))
        run.append(len(rows)-1)
        if len(run)>=BLOCK:blocks.append(tuple(run[-BLOCK:]))
    if len(rows)<MIN_DAYS or len(blocks)<5:
        raise ValueError("두 월물에서 연속된 일간 수익률 25개와 5일 구간 5개 이상이 필요합니다.")
    if day<=fed["published"]:raise ValueError("기준일에 공개된 연준 시나리오가 없습니다.")
    rs=[[row[1][i][0] for row in rows] for i in (0,1)]
    cov=covariance(*rs)
    if min(map(variance,rs))<=0:raise ValueError("일별 가격 민감도를 추정할 수 없습니다.")
    betas=[cov/variance(rs[1]),cov/variance(rs[0])]
    # Eligible blocks do not weight each return equally around archive gaps.
    centers=[fmean(rs[i][j] for block in blocks for j in block) for i in range(2)]
    return history,rows,blocks,centers,betas


def macro_curve(origin,days,fed,regime):
    levels=[fed["base"]]+fed[regime]
    knots=[months_after(origin,3*i) for i in range(len(levels))]
    result=[]; k=1
    for d in days:
        while d>knots[k] and k<len(knots)-1:k+=1
        fraction=(d-knots[k-1]).days/(knots[k]-knots[k-1]).days
        value=math.log(levels[k-1]/levels[0])+fraction*math.log(levels[k]/levels[k-1])
        result.append(value)
    return result


def daily_pairs(rows):
    return [(d,{s:math.expm1(shape[i][0]) for i,s in enumerate(SYMBOLS)}) for d,shape in rows]


@lru_cache(maxsize=64)
def session_paths(day):
    """Completed, consecutive NH sessions. Prices are relative to the previous close."""
    _,rows,_,_,_=calibration(day)
    paths={}
    for d,shapes in rows:
        path={"ohlc":{}}
        for s,(ret,opening,upper,lower) in zip(SYMBOLS,shapes):
            close=math.exp(ret)
            path[s]=[0.,close-1.]
            path["ohlc"][s]=[opening,max(opening,close)*upper,min(opening,close)*lower,close]
        paths[d]=path
    return paths


def session_basis(item):
    """Freeze the very same daily OHLC and return distribution used to value the account."""
    paths=item["paths"];ref=item["reference"]
    ranges={}
    for s in SYMBOLS:
        values=sorted(1+p[s][-1] for p in paths.values())
        ranges[s]=[values[int(.1*(len(values)-1))],values[math.ceil(.9*(len(values)-1))]]
    return dict(reference=ref,ohlc=paths[ref]["ohlc"],ranges=ranges,count=len(paths),basis=item["basis"],
                channel=item["channel"],title=item["title"],source=item.get("source"),url=item.get("url"))


def prevailing_session(day,asof):
    from .periods import session_days
    from .market_outlook import direction
    from collections import Counter
    try:paths=session_paths(day)
    except ValueError:return None
    calendar=session_days()
    following=dict(zip(calendar,calendar[1:]))
    latest=next(reversed(paths))
    def distance(d):
        return sum((paths[d][s][-1]-paths[latest][s][-1])**2 for s in SYMBOLS)
    matches=sorted((d for d in paths if following.get(d) in paths),key=lambda d:(distance(d),d))[:20]
    if len(matches)<10:return None
    outcomes=[(following[d],direction([paths[following[d]][s][-1] for s in SYMBOLS])) for d in matches]
    counts=Counter(label for _,label in outcomes);winner=max(counts,key=counts.get)
    group={d:paths[d] for d,label in outcomes if label==winner}
    typical={s:median(p[s][-1] for p in group.values()) for s in SYMBOLS}
    ref=min(group,key=lambda d:sum((group[d][s][-1]-typical[s])**2 for s in SYMBOLS))
    basis=f"최근 완료 일봉과 두 지수 등락률이 가까웠던 {len(matches)}일 중 {len(group)}일에서 다음 거래일에 이 방향이 관측됐습니다."
    return dict(topic="analogue",kind="prevailing",period="1d",title=winner,source="NH 보관 일봉",url=None,
                published=int(asof),asof=asof,paths=group,reference=ref,samples=len(group),total=len(matches),
                tied=sum(v==counts[winner] for v in counts.values())>1,counts=dict(counts),basis=basis,
                channel="직전 완료 일봉 → 유사 거래일 → 다음 거래일 종가",rule="다음 거래일 최빈 방향",headline=basis)


def shock_day(event,severity,rows):
    matches=exposure.matching_pairs(event,daily_pairs(rows))
    if len(matches)<3:
        raise ValueError("이 사건의 가격 반응 조건을 충족하는 과거 NH 일봉이 3개 미만입니다.")
    rank=math.ceil((.5 if severity=="typical" else .9)*len(matches))-1
    _,day,moves=matches[rank]
    return day,[math.log1p(moves[s]) for s in SYMBOLS],len(matches)


def context(day,marks,moves,event=None,severity="severe",target=None,drivers=(),label=None,calibrate_event=True,subject=None,analogy=None,selected=None,secondary=None,asof=None,signal=None):
    return dict(day=day,marks=[marks[s] for s in SYMBOLS],moves=[moves[s] for s in SYMBOLS],
                event=event,severity=severity,target=target,drivers=list(drivers),label=label,calibrate_event=calibrate_event,subject=subject,analogy=analogy,selected=selected,secondary=secondary,asof=asof,signal=signal)


def compute(ctx,period,baseline=False):
    split_period(period)
    encoded=json.dumps(ctx,sort_keys=True)
    result=_compute(encoded,period,baseline)
    if baseline:return result
    base=_compute(encoded,period,True)
    comparison={s:dict(baseline=base["forward"][s][-1][4],scenario=result["forward"][s][-1][4]) for s in SYMBOLS}
    return dict(result,comparison=comparison)


@lru_cache(maxsize=64)
def _compute(encoded,period,baseline):
    ctx=json.loads(encoded); origin=date.fromisoformat(ctx["day"])
    four_hours=period=="4h"
    dates=grid(origin,"1d" if four_hours else period)
    hist,rows,blocks,means,betas=calibration(ctx["day"])
    raw,fed=archive()
    event=None if baseline else ctx.get("event")
    target=None if baseline else ctx.get("target")
    drivers=ctx["drivers"] if target else []
    daily_target="1d" if target=="4h" else target
    target_n=len(grid(origin,daily_target)) if target else 0
    full_dates=grid(origin,daily_target) if target_n>len(dates) else dates
    signal=conditional_outlook.Signal(**ctx["signal"]) if ctx.get("signal") and not baseline and not target else None
    regime="adverse" if event=="downturn" and not signal else "baseline"
    macro=macro_curve(origin,full_dates,fed,regime)
    marks=ctx["marks"]
    shift=[0.,0.] if baseline or target else [math.log1p(v) for v in ctx["moves"]]
    matched=None;count=None
    study=None; event_steps=[]
    initial_blocks=None
    mixed_adjustment={}
    observed_paths=[]; shock_evidence=None
    if event in shock_paths.EVENTS and not target and ctx["calibrate_event"] and not ctx.get("selected") and not ctx.get("session"):
        qty=ctx.get("holdings")
        observed_paths,shock_evidence=shock_paths.model(event,ctx["day"],len(dates),adverse=ctx.get("response_view")=="adverse",qty=qty,marks=marks)
        if qty and not four_hours and all(not qty[s] or dates[shock_evidence["sessions"]-1].isoformat()<PRODUCTS[s]["expiry"] for s in SYMBOLS):
            shock_evidence["hold"]=shock_paths.holding_stress(observed_paths,marks,qty)
        shift=[median(p[0][i] for p in observed_paths) for i in (0,1)]
    elif signal and not ctx.get("selected"):
        summaries=[]
        for block in blocks:
            period_rows=block if signal.persistent else block[:1]
            values={s:math.expm1(sum(rows[j][1][i][0] for j in period_rows)) for i,s in enumerate(SYMBOLS)}
            summaries.append((block[0],values))
        chosen=conditional_outlook.bucket(summaries,signal,ctx["severity"]=="severe")
        initial_blocks=[b for b in blocks if b[0] in chosen]
        shift=[median(rows[b[0]][1][i][0] for b in initial_blocks) for i in range(2)]
        if signal.impulse=="mixed":
            prior=[0.,0.]
            for j in range(BLOCK):
                centers=[[median(sum(rows[k][1][i][0] for k in b[:j+1]) for b in group) for i in range(2)] for group in (blocks,initial_blocks)]
                cumulative=[v-w for v,w in zip(*centers)]
                mixed_adjustment[j]=[v-w for v,w in zip(cumulative,prior)]
                prior=cumulative
            shift=[v+w for v,w in zip(shift,mixed_adjustment[0])]
    elif event in event_study.GROUPS and not target and ctx["calibrate_event"]:
        study=event_study.study(event, ctx["severity"], ctx["day"],ctx.get("selected"))
        if not study:raise ValueError("이 기준일 이전에 확인할 수 있는 사건 비교 자료가 없습니다.")
        event_steps=event_study.daily_curve(study["anchor"],len(dates))
        shift=event_steps[0]
    elif event and not target and ctx["calibrate_event"]:
        matched,shift,count=shock_day(event,ctx["severity"],rows)
    # In the severe recession branch the Fed's market shock already includes the broad decline.
    # Add only the observed relative Nasdaq shock, avoiding a double broad-market shock.
    observed_shock=[100*math.expm1(v) for v in shift]
    if regime=="adverse" and not target and ctx["calibrate_event"]:
        shift=[shift[0]-betas[0]*shift[1],0.]
    interval="day" if len(dates)<=70 else "week" if len(dates)<=330 else "month"
    groups=buckets(dates,interval)
    group_ends={g[-1] for g in groups}
    by_group=[[[],[]] for _ in groups]
    # Equal representation for each historical episode, including rallies and reversals.
    draws_count=(len(observed_paths)*math.ceil(DRAWS/len(observed_paths))) if observed_paths else DRAWS
    for path in range(draws_count):
        rng=random.Random(83129+path)
        indices=list(rng.choice(initial_blocks)) if initial_blocks else []
        while len(indices)<len(full_dates):indices.extend(rng.choice(blocks))
        sampled=[rows[i][1] for i in indices[:len(full_dates)]]
        pin=[0.,0.]
        if target:
            for i,s in enumerate(SYMBOLS):
                if s in drivers:
                    end=sum(r[i][0]-means[i] for r in sampled[:target_n])+macro[target_n-1]*(betas[0] if i==0 else 1.)
                    pin[i]=math.log1p(ctx["moves"][i])-end
            if len(drivers)==1:
                idx=SYMBOLS.index(drivers[0]);pin[1-idx]=pin[idx]*betas[1-idx]
        prices=list(marks); buffer=[[],[]]; g=0
        for j in range(len(dates)):
            delta=macro[j]-(macro[j-1] if j else 0.)
            for i,s in enumerate(SYMBOLS):
                ret,gap,up,down=sampled[j][i]
                drift=delta*(betas[0] if i==0 else 1.)
                if observed_paths and j<len(observed_paths[0]):
                    logret=observed_paths[path%len(observed_paths)][j][i]
                elif initial_blocks and j<BLOCK:
                    logret=ret+(mixed_adjustment[j][i] if mixed_adjustment else 0.)
                elif j<len(event_steps):
                    logret=event_steps[j][i] + (ret-means[i] if j else 0.)
                elif j==0 and not baseline and not target and (regime!="adverse" or not ctx["calibrate_event"]):
                    logret=shift[i]  # the first day realizes the scenario, once
                else:
                    logret=ret-means[i]+drift+(shift[i] if j==0 else 0.)
                if target and j<target_n:logret+=pin[i]/target_n
                o=prices[i]*gap
                c=prices[i]*math.exp(logret);prices[i]=c
                buffer[i].append((o,max(o,c)*up,min(o,c)*down,c))
            if j in group_ends:
                for i in range(2):by_group[g][i].append(merge(buffer[i]))
                buffer=[[],[]];g+=1
    observed={s:[] for s in SYMBOLS}; forward={s:[] for s in SYMBOLS}
    for g in buckets([r[0] for r in hist],interval)[-70:]:
        for i,s in enumerate(SYMBOLS):
            observed[s].append([hist[g[-1]][0].isoformat(),*[round(x,4) for x in merge([hist[j][1][i] for j in g])]])
    for g,draws in zip(groups,by_group):
        for i,s in enumerate(SYMBOLS):
            ohlc=[round(median(col),4) for col in zip(*draws[i])]
            closes=sorted(v[3] for v in draws[i])
            forward[s].append([dates[g[-1]].isoformat(),*ohlc,round(shock_paths.q(closes,.1),4),round(shock_paths.q(closes,.9),4)])
    n,u=split_period(period);event_info={**exposure.EVENTS.get(event,{}),**event_study.contextual_event(event,ctx.get("subject"))}
    brief=(conditional_outlook.brief(signal,ctx.get("subject"),event,len(initial_blocks),len(blocks),rows[-1][0]) if signal and initial_blocks else None)
    session=ctx.get("session") if not baseline else None
    if session and interval=="day":
        for s,mark in zip(SYMBOLS,marks):
            bar=forward[s][0]
            bar[1:5]=[round(mark*v,4) for v in session["ohlc"][s]]
            bar[5:]=[round(mark*v,4) for v in session["ranges"][s]]
    intraday=None
    if len(dates)==1 and ctx.get("asof") and not ctx.get("session"):
        from .intraday_path import conditional_path
        close_draws=[(m[3],e[3]) for m,e in zip(*by_group[0])]
        intraday=conditional_path(int(ctx["asof"]),dates[0].isoformat(),marks,close_draws,four_hours=four_hours,target_at_four=target=="4h")
    end=dates[-1].isoformat()
    if four_hours:
        if not intraday or not intraday["available"]:
            raise ValueError("이 시점에는 4시간 전망에 필요한 과거 장중 시세가 충분하지 않습니다.")
        from datetime import datetime
        from .forecast import NY
        end=datetime.fromtimestamp(intraday["forward"]["MNQ"][-1][0],NY).date().isoformat()
        for s in SYMBOLS:
            bars=intraday["forward"][s]
            forward[s]=[[end,bars[0][1],max(b[2] for b in bars),min(b[3] for b in bars),*bars[-1][4:]]]
    return dict(period=period,label=str(n)+LABELS[u],interval=interval,origin=ctx["day"],end=end,
                marks=dict(zip(SYMBOLS,marks)),observed=observed,forward=forward,days=len(dates),intraday=intraday,
                evidence=dict(brief=brief,session=session,regime=regime,source=fed["url"],published=fed["published"],macro_pct=100*math.expm1(macro[len(dates)-1]),
                              beta=betas[0],other_beta=betas[1],contracts=raw["contracts"],first=rows[0][0],last=rows[-1][0],
                              samples=len(rows),blocks=len(blocks),draws=draws_count,matched=matched,matches=count,shock_response=shock_evidence,
                              shock=dict(zip(SYMBOLS,observed_shock)),percentile=50 if ctx["severity"]=="typical" else 90,
                              alternative=exposure.ALTERNATIVES.get(event),target=target,drivers=drivers,
                              target_moves=dict(zip(SYMBOLS,ctx["moves"])),event=event,title=event_info.get("title",ctx.get("label") or "시장 시나리오"),
                              channel=event_info.get("channel"),fact=event_info.get("fact"),hypothesis=event_info.get("hypothesis"),
                               rule=event_info.get("rule"),sources=event_info.get("sources",[]) if not baseline else [],baseline=baseline,
                               study=study,anchored_sessions=len(event_steps),subject=ctx.get("subject") if not baseline else None,
                               analogy=ctx.get("analogy") if not baseline else None,
                               secondary=exposure.EVENTS.get(ctx.get("secondary"),{}).get("channel") if not baseline else None,
                               related=event_study.related_sources(ctx["subject"],int(ctx["asof"])) if not baseline and ctx.get("subject") and ctx.get("asof") else []))
