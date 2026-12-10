"""Fifteen-minute risk distributions. Inference uses closed bars and frozen past folds."""
from bisect import bisect_left
from datetime import datetime
from functools import lru_cache
from hashlib import sha256
from math import ceil, isfinite, log, sqrt
from statistics import fmean
import gzip
import json

from .forecast import FEATURE_LABELS, NY, artifacts as old_artifacts, features, relationship, targets, tree_value
from .shared import HORIZON, PRODUCTS, ROOT, SYMBOLS, paired, valid_days

LEVELS=(.1,.5,.9)
METHODS=("historical","ewma","lightgbm")
ASSET_TARGETS=("rv","adverse_long","adverse_short","terminal")
TARGETS=tuple(s+"."+t for s in SYMBOLS for t in ASSET_TARGETS)+("pair.rho_delta",)
DECAY=.94
FIRST_MINUTE=570
LAST_MINUTE=665
MODEL_FILE="market-risk15.json.gz"
TRAINED_HORIZONS=(15,30,60)


def model_name(minutes):
    if minutes not in TRAINED_HORIZONS:
        raise ValueError("이 기간에 별도로 검증된 예측 모델이 없습니다.")
    return f"market-risk{minutes}"


def quantile(values,q):
    ordered=sorted(values)
    pos=(len(ordered)-1)*q
    lo=int(pos)
    return ordered[lo]+(ordered[min(lo+1,len(ordered)-1)]-ordered[lo])*(pos-lo)


def _clock(bar):
    at=datetime.fromtimestamp(bar.timestamp/1000,NY)
    return at.date().isoformat(),at.hour*60+at.minute


def _ewma(x,y,horizon=HORIZON):
    weights=[DECAY**k for k in reversed(range(len(x)))]
    total=sum(weights)
    mx=sum(w*r for w,r in zip(weights,x))/total
    my=sum(w*r for w,r in zip(weights,y))/total
    var_x=sum(w*(a-mx)**2 for w,a in zip(weights,x))
    var_y=sum(w*(b-my)**2 for w,b in zip(weights,y))
    cov=sum(w*(a-mx)*(b-my) for w,a,b in zip(weights,x,y))
    rho=max(-1.,min(1.,cov/sqrt(var_x*var_y))) if var_x*var_y>0 else None
    scales=[sqrt(horizon*sum(w*r*r for w,r in zip(weights,arr))/total) for arr in (x,y)]
    return scales,rho


def origin(series,i,horizon=HORIZON):
    if not series or i<20 or any(i>=len(series.get(s,())) for s in SYMBOLS):return None
    if series["MNQ"][i].timestamp%60000:return None
    day,minute=_clock(series["MNQ"][i])
    if not FIRST_MINUTE<=minute<=LAST_MINUTE:return None
    end=series["MNQ"][i].timestamp
    returns=[]
    for s in SYMBOLS:
        bars=series[s][i-20:i+1]
        if any(b.timestamp!=end-(20-j)*60000 or not valid_bar(b) for j,b in enumerate(bars)):return None
        returns.append([100*log(b.close/a.close) for a,b in zip(bars,bars[1:])])
    scales,weighted=_ewma(*returns,horizon=horizon)
    rho=relationship(*returns)
    return dict(day=day,minute=minute,at=end//1000+60,
                x={s:features(series,i,s) for s in SYMBOLS},scale=dict(zip(SYMBOLS,scales)),rho=rho,
                ewma_delta=weighted-rho if weighted is not None and rho is not None else None)


def valid_bar(b):
    return (all(isfinite(v) for v in (b.open,b.high,b.low,b.close,b.volume)) and
            0<b.low<=min(b.open,b.close)<=max(b.open,b.close)<=b.high and b.volume>=0)


def outcomes(series,i,past_rho,horizon=HORIZON):
    """Called only after the target closes. A missing minute invalidates the target."""
    if not series or i<0 or any(i+horizon>=len(series.get(s,())) for s in SYMBOLS):return None
    start=series["MNQ"][i].timestamp
    result={};ret=[]
    for s in SYMBOLS:
        bars=series[s][i:i+horizon+1]
        if any(b.timestamp!=start+j*60000 or not valid_bar(b) for j,b in enumerate(bars)):return None
        rv,down,up,_=targets(bars,0,0.,horizon)
        terminal=100*(bars[-1].close/bars[0].close-1)
        result.update({s+"."+t:v for t,v in zip(ASSET_TARGETS,(rv,down,up,terminal))})
        ret.append([log(b.close/a.close) for a,b in zip(bars,bars[1:])])
    future_rho=relationship(*ret)
    result["pair.rho_delta"]=future_rho-past_rho if future_rho is not None and past_rho is not None else None
    return result


@lru_cache(maxsize=256)
def references(train_start,train_end,minute,horizon=HORIZON):
    """Same-clock paired end returns and EWMA scales, using training dates only."""
    rows=[]
    for d in valid_days():
        if not train_start<=d<=train_end:continue
        series=paired(d);bars=series["MNQ"];i=minute-_clock(bars[0])[1]
        if not 20<=i<len(bars)-horizon:continue
        o=origin(series,i,horizon)
        if not o or o["minute"]!=minute:continue
        y=outcomes(series,i,o["rho"],horizon)
        if y and all(o["scale"][s]>0 for s in SYMBOLS):
            rows.append((d,[y[s+".terminal"] for s in SYMBOLS],[o["scale"][s] for s in SYMBOLS]))
    return rows


@lru_cache(maxsize=3)
def model(horizon=HORIZON):
    with gzip.open(ROOT/"models"/(model_name(horizon)+".json.gz"),"rt",encoding="utf-8") as f:bundle=json.load(f)
    legacy=json.dumps(old_artifacts(),ensure_ascii=False,separators=(",",":"),allow_nan=False).encode() if horizon==15 else None
    if (bundle.get("schema")!=1 or bundle["contracts"]!={s:PRODUCTS[s]["contract"] for s in SYMBOLS}
        or bundle.get("horizon",15)!=horizon
        or (horizon==15 and sha256(legacy).hexdigest()!=bundle["legacy_sha256"])
        or sha256((ROOT/"data/manifest.json").read_bytes()).hexdigest()!=bundle["manifest_sha256"]):
        raise ValueError("모형과 NH 원자료 버전 불일치")
    return bundle


@lru_cache(maxsize=3)
def validation(horizon=HORIZON):
    return json.loads((ROOT/"results"/(model_name(horizon)+".json")).read_text(encoding="utf-8"))


def select_fold(folds,day):
    i=bisect_left([f["known_through"] for f in folds],day)-1
    return folds[i] if i>=0 else None


def normalize(key,values,rho):
    # Rearrangement enforces ordered quantiles after independent fits.
    if key=="pair.rho_delta":
        if rho is None:return None
        values=[max(-1-rho,min(1-rho,v)) for v in values]
    elif not key.endswith(".terminal"):values=[max(0.,v) for v in values]
    return sorted(float(v) for v in values)


def estimates(spec,key,o,old):
    symbol,target=key.split(".")
    is_pair=symbol=="pair"
    if is_pair and o["ewma_delta"] is None:return {}
    x=o["x"]["MNQ" if is_pair else symbol]
    curves=[]
    for entry in spec["trees"]:
        trees=old["models"][symbol][target]["trees"] if entry=="legacy" else entry
        curves.append(sum(tree_value(tr,x) for tr in trees))
    shift=o["ewma_delta"] if is_pair else 0.
    scale=1. if is_pair else o["scale"][symbol]
    return {m:normalize(key,v,o["rho"]) for m,v in zip(METHODS,(spec["fixed"],
            [shift+scale*q for q in spec["filtered"]],curves))}


def joint_paths(rows,scales,marginals,method):
    if not rows:return []
    knots=[[quantile([r[1][j] for r in rows],q) for q in LEVELS] for j in range(2)]
    if method=="lightgbm" and any(hi<=mid or mid<=lo for lo,mid,hi in knots):return []
    samples=[]
    for day,observed,prior_scale in rows:
        moves=[]
        for j,s in enumerate(SYMBOLS):
            value=observed[j]
            if method=="ewma":value*=scales[s]/prior_scale[j]
            elif method=="lightgbm":
                lo,mid,hi=knots[j];a,b,c=marginals[s]
                ratio=(b-a)/(mid-lo) if value<mid else (c-b)/(hi-mid)
                value=b+(value-mid)*ratio
            moves.append(max(-100.,value))
        samples.append((day,*moves))
    return samples


def loss_distribution(paths,notionals,cost=0.):
    if not paths:return None
    ranked=sorted((cost-(notionals[0]*n+notionals[1]*e)/100,d,n,e) for d,n,e in paths)
    chosen=[ranked[ceil(q*len(ranked))-1] for q in LEVELS]
    loss,d,n,e=chosen[-1]
    return dict(quantiles=[v[0] for v in chosen],reference=d,shock={"MNQ":n/100,"MES":e/100},
                samples=len(ranked),mean_loss=fmean(max(0,v[0]) for v in ranked))


def infer(series,i,day,horizon=HORIZON):
    if any(day>PRODUCTS[s]["expiry"] for s in SYMBOLS):return None
    bundle=model(horizon);fold=select_fold(bundle["folds"],day)
    if not fold:return None
    o=origin(series,i,horizon)
    if not o or o["day"]!=day:return None
    old=select_fold(old_artifacts()["folds"],day) if horizon==15 else None
    if horizon==15 and (not old or old["known_through"]!=fold["known_through"]):return None
    if "minutes" in fold and o["minute"] not in fold["minutes"]:return None
    selected={};marginals={}
    for key,spec in fold["targets"].items():
        options=estimates(spec,key,o,old)
        if not options:continue
        selected[key]=dict(values=options[spec["use"]],method=spec["use"])
        if key.endswith(".terminal"):marginals[key[:3]]=options["lightgbm"]
    rows=references(fold["train"][0],fold["train"][1],o["minute"],horizon)
    paths=joint_paths(rows,o["scale"],marginals,fold["portfolio_method"]) if len(rows)>=20 else []
    return dict(version=bundle["version"],contracts=bundle["contracts"],origin=o["at"],due=o["at"]+60*horizon,
                day=day,closes={s:series[s][i].close for s in SYMBOLS},training=fold["train"],calibration=fold["validation"],known_through=fold["known_through"],
                input_features={s:dict(zip(FEATURE_LABELS,o["x"][s],strict=True)) for s in SYMBOLS},
                ewma_decay=DECAY,news_inputs=False,rho=o["rho"],targets=selected,portfolio_method=fold["portfolio_method"]),paths


@lru_cache(maxsize=128)
def archive_inference(day,i):
    return infer(paired(day),i,day)


def account_view(result,paths,snapshot,changes):
    from .engine import execution_fill,preset
    neutral=dict(preset("joint_decline"),slippage_ticks=1,margin_factor=1.)
    qty={s:snapshot["qty"][s]+changes.get(s,0) for s in SYMBOLS}
    closes=result["closes"]
    notional=[qty[s]*PRODUCTS[s]["multiplier"]*closes[s] for s in SYMBOLS]
    mark_offset=sum(qty[s]*PRODUCTS[s]["multiplier"]*(snapshot["marks"][s]-closes[s]) for s in SYMBOLS)
    cost=sum(sum(execution_fill(snapshot,s,changes.get(s,0),neutral)[1:]) for s in SYMBOLS)
    tail=loss_distribution(paths,notional,cost+mark_offset)
    if tail:
        if any(qty.values()):
            tail["shock"]={s:closes[s]*(1+tail["shock"][s])/snapshot["marks"][s]-1 for s in SYMBOLS}
        else:tail.update(reference=None,shock=None)
        tail.update(quantiles=[round(v,2) for v in tail["quantiles"]],mean_loss=round(tail["mean_loss"],2),
                    qty=qty,notionals=notional,mark_offset=mark_offset,cost=round(cost,2),method=result["portfolio_method"])
    return tail
