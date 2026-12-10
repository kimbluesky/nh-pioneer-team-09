"""Observed tape, prevailing historical analogue and conditional market continuations."""
from collections import Counter
from datetime import datetime
from functools import lru_cache
from math import expm1, log, log1p
from statistics import median
from zoneinfo import ZoneInfo

from . import monitor, conditional_outlook
from .projection import attach_accounts, candle_shapes, conditional_slice, envelope, projected_candles
from .shared import FEATURE_SCALES, HORIZON, SYMBOLS, paired, valid_days, window_features

NY = ZoneInfo("America/New_York")
DIRECTIONS = ("동반 상승", "동반 하락", "나스닥 상승 · S&P 하락", "나스닥 하락 · S&P 상승", "한 지수 이상 보합")


def clock_minute(stamp):
    at = datetime.fromtimestamp(stamp, NY)
    return at.hour * 60 + at.minute


def direction(moves):
    a, b = moves
    if a == 0 or b == 0:
        return DIRECTIONS[4]
    return DIRECTIONS[0 if a > 0 and b > 0 else 1 if a < 0 and b < 0 else 2 if a > 0 else 3]


@lru_cache(maxsize=256)
def tape(day):
    series = paired(day)
    return series, clock_minute(series["MNQ"][0].timestamp / 1000)


def prevailing(series, index, day, asof):
    """Rank earlier dates using only the information available at the selected close."""
    if not series or index < 15:
        return None
    bars = series["MNQ"]
    if not 0 <= asof - (bars[index].timestamp / 1000 + 60) < 60:
        return None
    clock = clock_minute(bars[index].timestamp / 1000)
    current = window_features(series, index)
    matches = []
    for date in valid_days():
        if date >= day:
            break
        prior, start = tape(date)
        j = clock - start
        if not 15 <= j < len(prior["MNQ"]) - HORIZON:
            continue
        features = window_features(prior, j)
        distance = sum(((x-y)/scale)**2 for x,y,scale in zip(current,features,FEATURE_SCALES))
        # Include any opening gap from the immediately preceding close.
        path = monitor._window(prior,j+1)
        for symbol in SYMBOLS:
            anchor = prior[symbol][j].close
            path[symbol] = [0.] + [b.close/anchor-1 for b in prior[symbol][j+1:j+1+HORIZON]]
            shapes = list(path["bar_shapes"][symbol])
            _, upper, lower = shapes[0]
            shapes[0] = (prior[symbol][j+1].open/anchor, upper, lower)
            path["bar_shapes"][symbol] = shapes
        label = direction([path[s][-1] for s in SYMBOLS])
        matches.append((distance,date,label,path))
    ranked = sorted(matches, key=lambda r:(r[0],r[1]))[:20]
    if len(ranked) < 10:
        return None
    counts = Counter(r[2] for r in ranked)
    # Break equal counts by the closest *pre-event* market state.
    winner = max((r[2] for r in ranked), key=counts.get)
    paths = {date:path for _,date,label,path in ranked if label == winner}
    center = {s:median(p[s][-1] for p in paths.values()) for s in SYMBOLS}
    ref = min(paths, key=lambda d:sum((paths[d][s][-1]-center[s])**2 for s in SYMBOLS))
    tied = sum(n == counts[winner] for n in counts.values()) > 1
    basis = (f"직전 15분 나스닥 {current[1]/100:+.2f}%, S&P {current[3]/100:+.2f}%. "
             f"같은 시각에 수익률·변동성이 비슷했던 {len(ranked)}일 중 {len(paths)}일에서 다음 15분에 이 움직임이 관측됐습니다.")
    return dict(topic="analogue",kind="prevailing",title=winner,source="NH 보관 1분봉",url=None,
                published=int(asof),asof=asof,paths=paths,reference=ref,samples=len(paths),
                total=len(ranked),tied=tied,counts=dict(counts),basis=basis,
                channel="현재 두 지수의 움직임 → 같은 시각의 유사 거래일 → 이후 두 지수의 방향",
                rule="과거 유사일 최빈 방향",headline=basis)


def prior_window(date, wanted, horizon):
    seq, first = tape(date)
    j = min(wanted-first,len(seq["MNQ"])-horizon)
    shift = wanted-first-j
    if j < 1 or not 0 <= shift <= 60 or (first+j < 570 <= wanted):
        return None
    return j,shift


@lru_cache(maxsize=48)
def terminal_windows(day, clock, horizon):
    rows = []
    if clock is None:
        return rows
    for date in [d for d in valid_days() if d<day][-40:]:
        pos = prior_window(date,clock,horizon)
        if pos is None:
            continue
        j,shift = pos
        seq = tape(date)[0]
        path, shapes = {}, {}
        for s in SYMBOLS:
            anchor = seq[s][j-1].close
            bars = seq[s][j:j+horizon]
            path[s] = [0.] + [log(b.close/anchor) for b in bars]
            shapes[s] = candle_shapes(bars,anchor)
        rows.append((date,path,shapes,shift))
    return rows


def terminal_samples(rows):
    return [(d,{s:expm1(path[s][-1]) for s in SYMBOLS}) for d,path,_,_ in rows]


def terminal_case(rows, horizon, scenario, snap, plans, budget):
    """Condition each paired archived trajectory on the price requested at its actual deadline."""
    if len(rows)<10:
        raise ValueError(f"{horizon}분간 이어지는 과거 비교 거래일이 10개 이상 필요합니다.")
    driver = scenario.driver if scenario.price_source=="linked" else None
    target = {s:log1p(getattr(scenario,s.lower()+"_pct")/100) for s in SYMBOLS}
    marks = snap["marks"]
    paths = [{s:[] for s in SYMBOLS} for _ in rows]
    ends = [p[driver][-1] for _,p,_,_ in rows] if driver else []
    for s in SYMBOLS:
        for t in range(horizon+1):
            if driver and s!=driver:
                values,_ = conditional_slice(ends,[p[s][t] for _,p,_,_ in rows],target[driver])
            else:
                values = [expm1(p[s][t]+(target[s]-p[s][-1])*t/horizon) for _,p,_,_ in rows]
            for path,value in zip(paths,values):
                path[s].append(value)
    ref = {s:[median(column) for column in zip(*(p[s] for p in paths))] for s in SYMBOLS}
    levels = {s:[round(marks[s]*(1+r),2) for r in ref[s]] for s in SYMBOLS}
    prices = {s:envelope([[marks[s]*(1+r) for r in p[s]] for p in paths]) for s in SYMBOLS}
    maximum = max(shift for _,_,_,shift in rows)
    result = dict(kind="terminal",minutes=list(range(horizon+1)),reference=levels,prices=prices,
                  candles=projected_candles(marks,[(p,r[2]) for p,r in zip(paths,rows)],levels),
                  through=rows[-1][0],matched_days=[r[0] for r in rows],samples=len(rows),max_shift_minutes=maximum)
    return attach_accounts(result,plans,snap,budget,paths,ref)


def continuation(day, origin_clock, marks, base, case=None, starts=None):
    """Extend an existing fifteen-minute scenario with real paired, pre-cutoff OHLC.

    A dated example keeps its own day. If the exact time is beyond the archive,
    match the nearest complete, earlier window in the same US cash session and
    disclose the time shift. Never span a session boundary or use the focal day.
    """
    if not base or base.get("minutes") != list(range(16)) or any(len(base["candles"].get(s,())) != 15 for s in SYMBOLS):
        return None
    refs = base.get("reference") or {s:[q[1] for q in base["prices"][s]] for s in SYMBOLS}
    target = {s:log(refs[s][-1]/marks[s]) for s in SYMBOLS}
    dated = (case or {}).get("reference_day")
    pool = (case or {}).get("matched_days")
    dates = [d for d in valid_days() if d < day and (pool is None or d in pool)]
    for horizon in (60,30):
        found = []
        for date in dates:
            wanted = clock_minute(starts[date]) if starts and date in starts else origin_clock
            pos = prior_window(date,wanted,horizon) if wanted is not None else None
            if pos is None:
                continue
            j,shift = pos
            seq = tape(date)[0]
            prior_moves = {s:log(seq[s][j+14].close/seq[s][j-1].close) for s in SYMBOLS}
            mismatch = sum((prior_moves[s]-target[s])**2 for s in SYMBOLS)
            found.append((shift,mismatch,date,j))
        if not found or (dated and dated not in {r[2] for r in found}):
            continue
        rows = sorted(found) if dated else sorted(found)[:12]
        if not dated and len(rows) < 3:
            continue
        # For an undated shock use the paired day closest to its first 15 minutes.
        ref = dated or rows[0][2]
        refrow = next(r for r in rows if r[2] == ref)
        dates_used = [r[2] for r in rows]
        future = {s:[] for s in SYMBOLS}
        prices = {}
        for s in SYMBOLS:
            tracks = []
            for _,_,date,j in rows:
                series = tape(date)[0][s]
                factor = refs[s][-1] / series[j+14].close
                bars = series[j+15:j+horizon]
                tracks.append([b.close*factor for b in bars])
                if date == ref:
                    future[s] = [dict(minute=m,**{k:round(getattr(b,k)*factor,2) for k in ("open","high","low","close")})
                                 for m,b in enumerate(bars,16)]
            prices[s] = envelope(tracks)
        first = tape(ref)[1]+refrow[3]
        return dict(horizon=horizon,reference_day=ref,samples=len(rows),days=dates_used,
                    source_clock=f"{first//60:02}:{first%60:02}",shift_minutes=refrow[0],
                    max_shift_minutes=max(r[0] for r in rows),dated=bool(dated),candles=future,prices=prices)
    return None


def conditional_tail(day,clock,base,signal,strong):
    """Continue the paired distribution from the same 15-minute conditional median."""
    from math import exp
    ends=base.pop("_range_ends")
    for horizon in (60,30):
        rows=terminal_windows(day,clock,horizon)
        if len(rows)<10:continue
        early=[(d,{s:expm1(p[s][15]) for s in SYMBOLS}) for d,p,_,_ in rows]
        try:dates=conditional_outlook.bucket(early,signal,strong)
        except ValueError:continue
        prices={};candles={}
        for s in SYMBOLS:
            anchor=base["reference"][s][-1]
            increments={d:[p[s][t]-p[s][15] for t in range(16,horizon+1)] for d,p,_,_ in rows}
            centre_dates=increments if signal.impulse=="mixed" else dates
            centre=[median(col) for col in zip(*(increments[d] for d in centre_dates))]
            paired_dates=[d for d in increments if d in ends]
            if not paired_dates:return None
            residual_center=[median(col) for col in zip(*(increments[d] for d in paired_dates))]
            tracks=[[ends[d][s]*exp(v-c+m) for v,c,m in zip(increments[d],residual_center,centre)] for d in paired_dates]
            band=envelope(tracks);prices[s]=[];candles[s]=[]
            prev=anchor
            for i,v in enumerate(centre):
                t=16+i;closing=round(anchor*exp(v),2)
                shapes=[shape[s][t-1] for d,_,shape,_ in rows if d in dates]
                gap,up,down=(median(col) for col in zip(*shapes))
                opening=round(prev*gap,2)
                candles[s].append(dict(minute=t,open=opening,close=closing,high=round(max(opening,closing)*up,2),low=round(min(opening,closing)*down,2)))
                prices[s].append([min(band[i][0],closing),closing,max(band[i][2],closing)])
                prev=closing
        return dict(horizon=horizon,kind="conditional",reference_day=None,samples=len(dates),available=len(rows),
                    max_shift_minutes=max(r[3] for r in rows),days=sorted(dates),candles=candles,prices=prices)
    return None


def tails(day, at, snap, projection, case, watched,signal=None,strong=False):
    clock = clock_minute(at.timestamp()+60) if at else None
    answer = {}
    for mode in ("market","stress"):
        base = projection[mode]
        selected = case if mode == "stress" else None
        if selected:
            base = selected
        elif base:
            base = dict(base,minutes=projection["minutes"])
        starts = ({d:p["path_start"] for d,p in watched["paths"].items() if "path_start" in p}
                  if selected and watched else None)
        if mode=="stress" and signal and selected and selected["kind"]=="conditional":
            tail=conditional_tail(day,clock,selected,signal,strong)
        else:
            tail = continuation(day,clock,snap["marks"],base,selected,starts)
        if tail is not None:
            answer[mode] = tail
    return answer
