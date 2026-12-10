"""Walk-forward training and sealed-origin evaluation for the fifteen-minute desk."""
from collections import defaultdict
from hashlib import sha256
import gzip
import json
from pathlib import Path

import lightgbm as lgb
import numpy as np

from . import risk_forecast as rf
from .forecast import artifacts
from .shared import ROOT,PRODUCTS,SYMBOLS,paired,valid_days
from .train import walk_splits

# Both outright directions and both signs of the two-contract hedge are evaluated.
BOOKS={"MNQ_long":(1,0),"MNQ_short":(-1,0),"MES_long":(0,1),"MES_short":(0,-1),
       "both_long":(1,1),"both_short":(-1,-1),"spread":(1,-1),"reverse_spread":(-1,1)}


def _json(value):
    return json.dumps(value,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode("utf8")


def _write(path,data):
    import os,tempfile
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        temp=Path(f.name);f.write(data)
    try:os.replace(temp,path)
    finally:temp.unlink(missing_ok=True)


def records(days,horizon=15):
    data={}
    for day in days:
        seq=paired(day);rows=[]
        for i in range(20,len(seq["MNQ"])-horizon,3):
            o=rf.origin(seq,i,horizon)
            if not o:continue
            y=rf.outcomes(seq,i,o["rho"],horizon)
            if y is None:continue
            rows.append(dict(origin=o,y=y,marks=[seq[s][i].close for s in SYMBOLS]))
        data[day]=rows
    return data


def score(actual,bands):
    y=np.asarray(actual);p=np.asarray(bands)
    residual=y[:,None]-p
    pin=np.mean(np.maximum(np.array(rf.LEVELS)*residual,(np.array(rf.LEVELS)-1)*residual),axis=0)
    return dict(n=len(y),pinball=float(pin.mean()),by_quantile=pin.tolist(),
                coverage80=float(np.mean((p[:,0]<=y)&(y<=p[:,2]))),
                at_or_below_q90=float(np.mean(y<=p[:,2])),mean_width=float(np.mean(p[:,2]-p[:,0])))


def _score_rows(rows):
    return score([r[0] for r in rows],[r[1] for r in rows])


def _fit(key,train,old):
    sym,target=key.split(".");pair=sym=="pair"
    usable=[r for r in train if r["y"][key] is not None and (not pair or r["origin"]["ewma_delta"] is not None)]
    x=np.array([r["origin"]["x"]["MNQ" if pair else sym] for r in usable]);y=np.array([r["y"][key] for r in usable])
    if len(y)<100:raise ValueError("이 기간의 학습에 필요한 유효 결과 부족 · "+key)
    if pair:standard=[r["y"][key]-r["origin"]["ewma_delta"] for r in usable]
    else:standard=[r["y"][key]/r["origin"]["scale"][sym] for r in usable if r["origin"]["scale"][sym]>0]
    if len(standard)<100:raise ValueError("EWMA 비교 표본 부족 · "+key)
    spec=dict(fixed=np.quantile(y,rf.LEVELS).tolist(),filtered=np.quantile(standard,rf.LEVELS).tolist(),trees=[])
    for q in rf.LEVELS:
        if old and (target=="rv" and q==.5 or target in ("adverse_long","adverse_short") and q==.9) and target in old["models"].get(sym,{}):
            spec["trees"].append("legacy")
        else:
            params=dict(objective="quantile",alpha=q,num_leaves=7,min_data_in_leaf=38,learning_rate=.075,
                        num_threads=1,verbosity=-1,seed=19,deterministic=True,force_col_wise=True)
            reg=lgb.train(params,lgb.Dataset(x,label=y),num_boost_round=35)
            spec["trees"].append([r["tree_structure"] for r in reg.dump_model()["tree_info"]])
    return spec


def _predict(rows,fold,old,horizon=15):
    for r in rows:
        o=r["origin"]
        forecasts={}
        for key,spec in fold["targets"].items():
            if r["y"][key] is None:continue
            cur=rf.estimates(spec,key,o,old)
            if cur:forecasts[key]=cur
        refs=rf.references(*fold["train"],o["minute"],horizon)
        margins={s:forecasts[s+".terminal"]["lightgbm"] for s in SYMBOLS}
        paths={m:rf.joint_paths(refs,o["scale"],margins,m) for m in rf.METHODS}
        if min(map(len,paths.values()))<20:raise ValueError("같은 시각의 과거 두 월물 경로가 20일보다 적습니다.")
        books={}
        for name,qty in BOOKS.items():
            notional=[n*p*PRODUCTS[s]["multiplier"] for s,n,p in zip(SYMBOLS,qty,r["marks"])]
            gross=sum(map(abs,notional))
            # Express signed loss as % of gross notional so different books remain comparable.
            weights=[100*v/gross for v in notional]
            outcome=-sum(w*r["y"][s+".terminal"] for w,s in zip(weights,SYMBOLS))/100
            books[name]=dict(actual=outcome,predicted={m:rf.loss_distribution(v,weights)["quantiles"] for m,v in paths.items()})
        yield dict(day=o["day"],origin=o["at"],due=o["at"]+60*horizon,training_end=fold["train"][-1],
                   known_through=fold["known_through"],actual=r["y"],predicted=forecasts,books=books)


def _champions(cal,fold):
    for key,spec in fold["targets"].items():
        rows=[r for r in cal if key in r["predicted"]]
        losses={m:score([r["actual"][key] for r in rows],[r["predicted"][key][m] for r in rows])["pinball"] for m in rf.METHODS}
        spec["use"]=min(rf.METHODS,key=losses.get)
    books=[b for r in cal for b in r["books"].values()]
    errors={m:score([b["actual"] for b in books],[b["predicted"][m] for b in books])["pinball"] for m in rf.METHODS}
    fold["portfolio_method"]=min(rf.METHODS,key=errors.get)


def _summarize(buckets):
    metrics={}
    for key,methods in buckets.items():
        rows={m:_score_rows(v) for m,v in methods.items()}
        best=min(("historical","ewma"),key=lambda m:rows[m]["pinball"])
        base=rows[best]["pinball"]
        metrics[key]=dict(methods=rows,best_test_baseline=best,
                          selected_skill=1-rows["selected"]["pinball"]/base if base else None,
                          lightgbm_skill=1-rows["lightgbm"]["pinball"]/base if base else None)
    return metrics


def run(output=ROOT,horizon=15):
    artifact_name=rf.model_name(horizon)
    days=valid_days()
    if len(days)<35:raise ValueError(f"완전한 거래일 {len(days)}일 · 25일 학습 + 5일 검증 + 5일 테스트에 최소 35일 필요")
    data=records(days,horizon);old_model=artifacts() if horizon==15 else None
    folds=[];splits=[];receipts=[];metrics=defaultdict(lambda:defaultdict(list))
    for train,cal,test in walk_splits(days):
        old=next((v for v in old_model["folds"] if v["known_through"]==cal[-1]),None) if old_model else None
        if horizon==15 and old is None:raise ValueError("기존 단일 분위수 모형의 날짜가 다릅니다. 동일 NH 원자료에서 twin.train을 먼저 실행하세요.")
        fit=[r for d in train for r in data[d]]
        def independent(ds):
            return [r for d in ds for r in data[d] if (r["origin"]["minute"]-rf.FIRST_MINUTE)%horizon==0]
        if not all(data[d] for d in train+cal+test):raise ValueError("공통 완료 1분봉 부족")
        fold=dict(train=[train[0],train[-1]],validation=[cal[0],cal[-1]],known_through=cal[-1],
                  targets={key:_fit(key,fit,old) for key in rf.TARGETS})
        if horizon!=15:
            # Same-clock support comes solely from the training sessions. Training
            # samples are strided by three, inference also permits intervening minutes.
            end=sorted(rf._clock(paired(d)["MNQ"][-1-horizon])[1] for d in train)[-20]
            fold["minutes"]=list(range(rf.FIRST_MINUTE,min(end,rf.LAST_MINUTE)+1))
        valid=list(_predict(independent(cal),fold,old,horizon));_champions(valid,fold)
        folds.append(fold)
        splits.append(dict(train=fold["train"],validation=fold["validation"],test=test,train_rows=len(fit),
                           validation_rows=len(valid),test_rows=len(independent(test)),portfolio_method=fold["portfolio_method"],
                           selected={key:s["use"] for key,s in fold["targets"].items()}))
        for r in _predict(independent(test),fold,old,horizon):
            for name,choices in r["predicted"].items():
                choices["selected"]=choices[fold["targets"][name]["use"]]
                for m,v in choices.items():metrics[name][m].append((r["actual"][name],v))
            for name,b in r["books"].items():
                b["predicted"]["selected"]=b["predicted"][fold["portfolio_method"]]
                for m,v in b["predicted"].items():
                    metrics["book."+name][m].append((b["actual"],v))
                    metrics["books_pooled"][m].append((b["actual"],v))
            receipts.append(r)
    contracts={s:PRODUCTS[s]["contract"] for s in SYMBOLS}
    bundle=dict(schema=1,decay=rf.DECAY,levels=rf.LEVELS,contracts=contracts,folds=folds,
                manifest_sha256=sha256((ROOT/"data/manifest.json").read_bytes()).hexdigest(),
                legacy_sha256=sha256(_json(old_model)).hexdigest())
    if horizon!=15:
        bundle.pop("legacy_sha256")
        bundle["horizon"]=horizon
    bundle["version"]=f"NH{horizon}-"+sha256(_json(bundle)).hexdigest()[:16]
    days_test=len(set(r["day"] for r in receipts))
    result=dict(version=bundle["version"],contracts=contracts,days=len(days),first=days[0],last=days[-1],
                bars_per_contract=sum(len(paired(d)["MNQ"]) for d in days),test_days=days_test,test_origins=len(receipts),
                levels=rf.LEVELS,decay=rf.DECAY,train_stride=3,test_stride=horizon,horizon=horizon,
                loss_unit="percent of gross notional",folds=splits,metrics=_summarize(metrics))
    output=Path(output)
    _write(output/"models"/(artifact_name+".json.gz"),gzip.compress(_json(bundle),compresslevel=7,mtime=0))
    _write(output/"results"/(artifact_name+"-origins.jsonl.gz"),gzip.compress(b"".join(_json(dict(r,version=bundle["version"]))+b"\n" for r in receipts),mtime=0))
    _write(output/"results"/(artifact_name+".json"),json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False).encode("utf8"))
    return result


def reproduce(horizon=15):
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        dest=Path(tmp)
        result=run(dest,horizon)
        stem=rf.model_name(horizon)
        for name in ("models/"+stem+".json.gz","results/"+stem+"-origins.jsonl.gz","results/"+stem+".json"):
            def payload(path):
                raw=path.read_bytes()
                return gzip.decompress(raw) if path.suffix==".gz" else raw
            if payload(ROOT/name)!=payload(dest/name):raise ValueError("재학습 결과 불일치 · "+name)
    return result


if __name__=="__main__":
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument("--verify",action="store_true")
    parser.add_argument("--minutes",type=int,choices=rf.TRAINED_HORIZONS,default=15)
    args=parser.parse_args()
    r=reproduce(args.minutes) if args.verify else run(horizon=args.minutes)
    print(r["version"],r["days"],"days",r["test_days"],"test days",r["test_origins"],"non-overlapping origins")
