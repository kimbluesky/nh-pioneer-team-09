"""Point-in-time market features and out-of-sample risk forecasts (percentage points)."""
from functools import lru_cache
from math import isfinite, log, sqrt
from statistics import correlation, fmean, pstdev
from datetime import datetime
from zoneinfo import ZoneInfo
import gzip
import json

from .shared import ROOT, SYMBOLS

NY=ZoneInfo("America/New_York")
CORRELATION_CHANGE=.35
FEATURE_LABELS=("1분 로그수익률 (%)","5분 누적 로그수익률 (%)","20분 누적 로그수익률 (%)","1분 고저폭 / 종가 (%)",
                "log(1+거래량)","최근 21봉 평균 대비 거래량 (배)","15분 실현변동성 (%)","5분 실현변동성 (%)",
                "뉴욕 자정 이후 분","상대 지수 1분 로그수익률 (%)","상대 지수 5분 누적 로그수익률 (%)",
                "상대 지수 15분 실현변동성 (%)","두 지수 20분 상관계수")
BINARY_TARGETS=("expansion","correlation_change")


def relationship(x,y):
    if len(x)<3 or not pstdev(x) or not pstdev(y):
        return None
    return max(-1.,min(1.,correlation(x,y)))


def features(series,i,symbol):
    other=next(s for s in SYMBOLS if s!=symbol)
    a,b=(series[s][i-20:i+1] for s in (symbol,other))
    if len(a)!=21 or len(b)!=21 or any(x.timestamp!=y.timestamp for x,y in zip(a,b)):
        raise ValueError("동일 시각의 21개 분봉이 필요합니다.")
    if any(v.timestamp-u.timestamp!=60000 for u,v in zip(a,a[1:])):
        raise ValueError("연속된 분봉이 필요합니다.")
    x,y=[[100*log(v.close/u.close) for u,v in zip(seq,seq[1:])] for seq in (a,b)]
    rho=relationship(x,y)
    vol=sqrt(sum(r*r for r in x[-15:]))
    minute=datetime.fromtimestamp(a[-1].timestamp/1000,NY)
    feat=[x[-1],sum(x[-5:]),sum(x),100*(a[-1].high-a[-1].low)/a[-1].close,
          log(1+a[-1].volume),a[-1].volume/max(1,fmean(z.volume for z in a)),
          vol,sqrt(sum(r*r for r in x[-5:])),minute.hour*60+minute.minute,
          y[-1],sum(y[-5:]),sqrt(sum(r*r for r in y[-15:])),rho or 0]
    return feat


def targets(bars,i,prior_vol,horizon=15):
    mark=bars[i].close
    future=bars[i+1:i+1+horizon]
    if len(future)!=horizon: raise ValueError(f"{horizon}분 결과가 부족합니다.")
    rv=sqrt(sum((100*log(b.close/a.close))**2 for a,b in zip([bars[i],*future[:-1]],future)))
    return [rv,max(0,100*(1-min(b.low for b in future)/mark)),
            max(0,100*(max(b.high for b in future)/mark-1)),int(rv>1.5*prior_vol)]


def correlation_pair(series,i):
    def rho(start,end):
        returns=[[log(b.close/a.close) for a,b in zip(series[s][start:end],series[s][start+1:end+1])] for s in SYMBOLS]
        return relationship(*returns)
    past,future=rho(i-20,i),rho(i,i+15)
    return past,future


def correlation_target(series,i):
    past,future=correlation_pair(series,i)
    if past is None or future is None:
        return float("nan")
    return int(abs(future-past)>=CORRELATION_CHANGE)


def closed_returns(series,i,limit,asof=None):
    """Contiguous synchronized log returns in fractions, timestamped at bar close."""
    if not series or any(i>=len(series[s]) for s in SYMBOLS):
        return []
    while i>0 and asof is not None and series["MNQ"][i].timestamp/1000+60>asof:
        i-=1
    rows=[]
    for j in range(i,max(0,i-limit),-1):
        stamp=series["MNQ"][j].timestamp
        if any(series[s][j].timestamp!=stamp or series[s][j-1].timestamp!=stamp-60000 for s in SYMBOLS):
            break
        if any(not isfinite(bar.close) or bar.close<=0 for s in SYMBOLS for bar in (series[s][j-1],series[s][j])):
            break
        rows.append((stamp/1000+60,*(log(series[s][j].close/series[s][j-1].close) for s in SYMBOLS)))
    return rows[::-1]


def statistics_map(series,i):
    rows=closed_returns(series,i,20)
    data={s:[100*row[j] for row in rows] for j,s in enumerate(SYMBOLS,1)}
    x,y=(data[s][-20:] for s in SYMBOLS)
    rho=relationship(x,y)
    recent=[sqrt(sum(r*r for r in data[s][-5:])/5) for s in SYMBOLS]
    older=[sqrt(sum(r*r for r in data[s][-20:-5])/max(1,len(data[s][-20:-5]))) for s in SYMBOLS]
    regimes={}
    for name,positive in (("MES 상승 분",True),("MES 하락 분",False)):
        pairs=[(a,b) for a,b in zip(x,y) if (b>0 if positive else b<0)]
        regimes[name]={"n":len(pairs),"rho":relationship(*zip(*pairs)) if len(pairs)>=3 else None}
    return dict(n=len(x),rho=rho,minute_sigma={s:pstdev(values)/100 if len(values)==20 else None
                                               for s,values in zip(SYMBOLS,(x,y))},
                beta_mnq_on_mes=rho*pstdev(x)/pstdev(y) if rho is not None else None,
                vol_ratio={s:recent[j]/older[j] if older[j] else None for j,s in enumerate(SYMBOLS)},regimes=regimes)


@lru_cache(maxsize=1)
def artifacts():
    with gzip.open(ROOT/"models/risk15.json.gz","rt",encoding="utf-8") as stream:
        return json.load(stream)


def tree_value(node,x):
    while "leaf_value" not in node:
        node=node["left_child"] if x[node["split_feature"]] <= node["threshold"] else node["right_child"]
    return node["leaf_value"]


def predict(series,i,day):
    from math import exp
    model=artifacts()
    valid=[fold for fold in model["folds"] if fold["known_through"]<day]
    if not valid or i<20: return None
    fold=valid[-1]
    result={}
    for symbol in SYMBOLS:
        x=features(series,i,symbol)
        row={}
        for target,spec in fold["models"][symbol].items():
            raw=sum(tree_value(tree,x) for tree in spec["trees"])
            learned=1/(1+exp(-max(-50,min(50,raw)))) if target in BINARY_TARGETS else max(0.,raw)
            base=spec["fixed"] if target in BINARY_TARGETS else spec["scale"]*max(.001,x[6])
            choices={"fixed":spec["fixed"],"volatility":base,"lightgbm":learned}
            row[target]=dict(value=choices[spec["use"]],method=spec["use"],lightgbm=learned,
                             uncertainty=spec["validation_error"])
        result[symbol]=row
    change=result["MNQ"].pop("correlation_change",None)
    return dict(asof=day,known_through=fold["known_through"],symbols=result,correlation_change=change)
