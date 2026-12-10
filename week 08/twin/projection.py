"""Project paired, point-in-time price paths into each hypothetical account (USD)."""
from functools import lru_cache
from math import exp, expm1, log, log1p, sqrt
from statistics import fmean, median
from .shared import HORIZON, SYMBOLS, paired, valid_days


@lru_cache(maxsize=128)
def historical_paths(day, minute):
    paths = []
    for prior in [d for d in valid_days() if d < day][-40:]:
        series = paired(prior)
        if minute < 20 or minute + HORIZON >= len(series["MNQ"]):
            continue
        sample = {}
        for symbol in SYMBOLS:
            bars = series[symbol][minute:minute+HORIZON+1]
            sample[symbol] = [log(b.close / bars[0].close) for b in bars]
        paths.append((prior, sample))
    return paths


def candle_shapes(bars, previous_close):
    """Opening gap, upper wick and lower wick as ratios of each historical candle's body."""
    shapes = []
    for bar in bars:
        if not (previous_close > 0 and 0 < bar.low <= min(bar.open, bar.close)
                <= max(bar.open, bar.close) <= bar.high):
            return ()
        shapes.append((bar.open / previous_close, bar.high / max(bar.open, bar.close),
                       bar.low / min(bar.open, bar.close)))
        previous_close = bar.close
    return tuple(shapes)


@lru_cache(maxsize=2048)
def archive_candle_shapes(day, minute):
    series = paired(day)
    return {s: candle_shapes(bars[minute+1:minute+HORIZON+1], bars[minute].close)
            for s, bars in series.items()}


def projected_candles(marks, samples, reference, scales=None):
    """Attach archived gaps/wicks to each scenario's own close path before taking medians.

    For a dated reference this reproduces all four historical prices rebased to the
    snapshot. Model paths use the same log-volatility scale as their closes. The
    cross-day 10th and 90th percentile closes never enter a candle's high or low.
    """
    result = {s: [] for s in SYMBOLS}
    for s in SYMBOLS:
        count = len(reference[s]) - 1
        if not samples or any(len(shape.get(s, ())) != count for _, shape in samples):
            continue
        scale = scales[s] if scales is not None else 1.
        columns = [[] for _ in range(count)]
        for path, shape in samples:
            prev = marks[s] * (1 + path[s][0])
            for i, (gap, wick_up, wick_down) in enumerate(shape[s]):
                opening = prev * gap**scale
                closing = marks[s] * (1 + path[s][i+1])
                high = max(opening, closing) * wick_up**scale
                low = min(opening, closing) * wick_down**scale
                columns[i].append((opening, high, low))
                prev = closing
        for minute, rows in enumerate(columns, 1):
            opening, high, low = (round(median(v), 2) for v in zip(*rows))
            close = reference[s][minute]
            result[s].append(dict(minute=minute, open=opening, high=max(high, opening, close),
                                  low=min(low, opening, close), close=close))
    return result


def envelope(tracks):
    def summary(values):
        ordered = sorted(values)
        def percentile(p):
            position = (len(ordered)-1)*p
            lo = int(position)
            hi = min(lo+1,len(ordered)-1)
            return round(ordered[lo]+(ordered[hi]-ordered[lo])*(position-lo), 2)
        return [percentile(.10), percentile(.50), percentile(.90)]
    return [summary(column) for column in zip(*tracks)]


def conditional_slice(driver_ends,values,target):
    """Cross-sectional regression at a single minute. Keep each past day's residual."""
    mean_x,mean_y=fmean(driver_ends),fmean(values)
    spread=sum((x-mean_x)**2 for x in driver_ends)
    if spread<=1e-16:raise ValueError("이 시각의 과거 등락에 차이가 없어 다른 지수의 반응을 추정할 수 없습니다.")
    slope=sum((x-mean_x)*(y-mean_y) for x,y in zip(driver_ends,values))/spread
    return [expm1(y+slope*(target-x)) for x,y in zip(driver_ends,values)],slope


def linked_move(samples,driver,change_pct):
    if len(samples)<10:raise ValueError("다른 지수의 반응을 추정하려면 같은 시각에 이전 거래일 10개 이상이 필요합니다.")
    other=next(s for s in SYMBOLS if s!=driver)
    x=[log1p(pair[driver]) for _,pair in samples]
    y=[log1p(pair[other]) for _,pair in samples]
    adjusted,beta=conditional_slice(x,y,log1p(change_pct/100))
    low,high=(100*expm1(v) for v in (min(x),max(x)))
    return dict(other=other,change_pct=100*median(adjusted),beta=beta,observed_range=[low,high],
                extrapolated=not low<=change_pct<=high)


def attach_accounts(case,plans,snapshot,budget,paths,reference):
    def account_values(row,path):
        return [snapshot["equity"]-row["cost"]+sum(row["notional"][s]*path[s][i] for s in SYMBOLS)
                for i in range(len(case["minutes"]))]
    lines={};hits={};floor=snapshot["equity"]-budget
    for key,row in plans.items():
        line=[round(v,2) for v in account_values(row,reference)]
        lines[key]=line
        balances=[account_values(row,path) for path in paths]
        hits[key]=dict(paths=len(paths),anytime=sum(round(min(track),2)<=floor for track in balances),
                       at_end=sum(round(track[-1],2)<=floor for track in balances))
    case.update(accounts=lines,limit_touches=hits)
    return case


def paired_case(kind,snapshot,paths,reference,plans,budget,available,bar_shapes=None):
    """Use the same dated path for the two markets and every candidate portfolio."""
    prices,lines={},{}
    for symbol in SYMBOLS:
        mark=snapshot["marks"][symbol]
        tracks={day:[mark*(1+v) for v in p[symbol]] for day,p in paths.items()}
        prices[symbol]=envelope(tracks.values())
        lines[symbol]=[round(v,2) for v in tracks[reference]]
    candles=projected_candles(snapshot["marks"],[(paths[reference],bar_shapes or {})],lines)
    case=dict(kind=kind,minutes=list(range(len(lines["MNQ"]))),prices=prices,reference=lines,candles=candles,
              reference_day=reference,matched_days=sorted(paths),samples=len(paths),available=available,through=max(paths))
    return attach_accounts(case,plans,snapshot,budget,paths.values(),paths[reference])


def linked_paths(snapshot,day,minute,driver,change_pct,samples,plans,budget):
    effect=linked_move(samples,driver,change_pct)
    days=historical_paths(day,minute);x=[p[driver][-1] for _,p in days]
    prices={};lines={};paths=[{} for _ in days];reference={}
    for s in SYMBOLS:
        mark=snapshot["marks"][s];tracks=[[] for _ in days];reference[s]=[]
        for t in range(HORIZON+1):
            returns,_=conditional_slice(x,[p[s][t] for _,p in days],log1p(change_pct/100))
            reference[s].append(median(returns))
            for i,v in enumerate(returns):tracks[i].append(v)
        for i,track in enumerate(tracks):paths[i][s]=track
        tracks=[[mark*(1+v) for v in track] for track in tracks]
        prices[s]=envelope(tracks);lines[s]=[v[1] for v in prices[s]]
    candle_samples=[(path,archive_candle_shapes(d,minute)) for path,(d,_) in zip(paths,days)]
    candles=projected_candles(snapshot["marks"],candle_samples,lines)
    case=dict(kind="linked",driver=driver,**effect,minutes=list(range(HORIZON+1)),prices=prices,reference=lines,candles=candles,
                reference_day=None,samples=len(days),available=len(days),through=days[-1][0])
    return attach_accounts(case,plans,snapshot,budget,paths,reference)


def forecast_scales(samples, forecast):
    """Ratio of predicted to historically observed 15-minute realized volatility, per contract."""
    scales = {}
    if forecast and len(samples) >= 10:
        for symbol in SYMBOLS:
            rvs = [sqrt(sum((b-a)**2 for a,b in zip(p[symbol],p[symbol][1:]))) for _,p in samples]
            historic = median(rvs)
            if historic <= 0:return {}
            scales[symbol] = forecast["symbols"][symbol]["rv"]["value"] / (100*historic)
    return scales


def project(snapshot, plans, scenario, forecast, day, minute, budget=None):
    marks = snapshot["marks"]
    samples = historical_paths(day,minute) if forecast and minute is not None else []
    scales = forecast_scales(samples,forecast)
    fitted = len(scales)==len(SYMBOLS)
    shapes=[archive_candle_shapes(d,minute) for d,_ in samples] if fitted else []
    def values(paths,measure_limits=False):
        prices = {s:envelope([[marks[s]*(1+v) for v in sample[s]] for sample in paths]) for s in SYMBOLS}
        accounts, touches = {}, {}
        for key, row in plans.items():
            tracks = []
            for sample in paths:
                tracks.append([snapshot["equity"] - row["cost"] + sum(row["notional"][s]*r for s,r in zip(SYMBOLS,pair))
                              for pair in zip(*(sample[s] for s in SYMBOLS))])
            accounts[key] = envelope(tracks)
            if measure_limits and budget is not None:
                floor=snapshot["equity"]-budget
                first=[next((t for t,v in enumerate(track) if round(v,2)<=floor),None) for track in tracks]
                reached=[t for t in first if t is not None]
                touches[key]=dict(paths=len(tracks),anytime=len(reached),at_end=sum(round(track[-1],2)<=floor for track in tracks),
                                  median_first_minute=median(reached) if reached else None)
        reference={s:[q[1] for q in prices[s]] for s in SYMBOLS}
        candles=projected_candles(marks,list(zip(paths,shapes)),reference,scales)
        return dict(prices=prices,accounts=accounts,limit_touches=touches,candles=candles)
    # Without a fitted model there are exactly two scenario points. No synthetic
    # intraminute levels or forecast band are presented as observations.
    target = scenario["instruments"]
    if not fitted:
        endpoints = {s:[0.,target[s]] for s in SYMBOLS}
        return dict(minutes=[0,HORIZON],market=None,stress=values([endpoints]),samples=0,
                    reason="이 시각에 검증된 예측 모델과 이전 거래일 경로가 충분하지 않습니다.",through=None)
    ambient, conditioned = [], []
    for _, sample in samples:
        market, shock = {}, {}
        for s in SYMBOLS:
            path = [value*scales[s] for value in sample[s]]
            market[s] = [exp(v)-1 for v in path]
            # Anchor each joint path to the exact user-supplied terminal return.
            # Variation between endpoints comes from the same paired historical day.
            shift = log(1+target[s]) - path[-1]
            shock[s] = [exp(v+shift*k/HORIZON)-1 for k,v in enumerate(path)]
        ambient.append(market)
        conditioned.append(shock)
    return dict(minutes=list(range(HORIZON+1)),market=values(ambient,True),stress=values(conditioned,True),
                samples=len(samples),through=samples[-1][0],reason=None)
