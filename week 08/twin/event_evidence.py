"""Source and observed market evidence for conditional event scenarios. Returns are fractions."""
from datetime import datetime
from functools import lru_cache
from math import ceil, log, sqrt

from .releases import NY
from .shared import HORIZON, SYMBOLS, paired, valid_days
from .intel_sources import official_figures


SERIES = {
    "cpi":("소비자물가지수 · BLS","https://www.bls.gov/cpi/"),
    "nfp":("비농업 고용 · BLS","https://www.bls.gov/ces/"),
    "pce":("개인소비지출 물가지수 · BEA","https://www.bea.gov/data/personal-consumption-expenditures-price-index"),
    "gdp":("실질 GDP · BEA","https://www.bea.gov/data/gdp/gross-domestic-product"),
    "yields":("미 국채 일별 수익률 곡선","https://home.treasury.gov/resource-center/data-chart-center/interest-rates"),
    "statement":("FOMC 성명·회의 일정","https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"),
    "minutes":("FOMC 의사록·공개 일정","https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"),
    "speech":("연준 연설 원문 목록","https://www.federalreserve.gov/newsevents/speeches.htm"),
    "geopolitics":("제재 조치·효력 범위 · OFAC","https://ofac.treasury.gov/recent-actions"),
    "shipping":("항로 경보·유효기간 · MARAD","https://www.maritime.dot.gov/msci-advisories"),
}


def source_ref(row):
    return {key:row.get(key) for key in ("title","url","source","kind","at","published","collected","reconstructed","archive_title","title_collected")}


def release_evidence(event, observations, cutoff):
    topic=event["topic"]
    link=SERIES.get(topic)
    earlier=[r for r in observations if r["topic"]==topic and r["kind"] in ("published","observation")
             and r["at"]<=min(cutoff,event["at"]) and r["collected"]<=cutoff
             and (r.get("updated") or 0)<=cutoff and not r.get("reconstructed")
             and r.get("issuer")==event.get("issuer")]
    last=max(earlier,key=lambda r:(r["at"],r["collected"]),default=None)
    indicator=None
    if last:
        facts=dict(last.get("facts",{}))
        if not facts.get("figures"):facts["figures"]=official_figures(topic,last["title"])
        indicator=dict(source_ref(last),facts=facts,summary=last.get("summary",""),
                       relation="previous" if last["at"]<event["at"] else "event")
    return dict(series=dict(title=link[0],url=link[1]) if link else None,latest_release=indicator)


def window(series,start,cutoff):
    """Use two complete synchronized strips or withhold the measurement."""
    end=start+HORIZON*60
    if not series or end>cutoff:return None
    times=list(range(start*1000,end*1000,60000))
    result={}
    increments={}
    for symbol in SYMBOLS:
        bars=[b for b in series.get(symbol,()) if times[0]<=b.timestamp<=times[-1]]
        if [b.timestamp for b in bars]!=times:return None
        previous=bars[0].open
        squared=0.;moves=[]
        for bar in bars:
            squared+=log(bar.close/previous)**2
            moves.append(bar.close-previous)
            previous=bar.close
        increments[symbol]=moves
        result[symbol]=dict(open=bars[0].open,close=previous,change=previous/bars[0].open-1,
                            volume=sum(b.volume for b in bars),rv=sqrt(squared))
    nq,mes=(increments[s] for s in SYMBOLS)
    point_sums=dict(MNQ=sum(v*v for v in nq),MES=sum(v*v for v in mes),cross=sum(a*b for a,b in zip(nq,mes)))
    return dict(start=start,end=end,bars=HORIZON,symbols=result,point_sums=point_sums)


@lru_cache(maxsize=256)
def archive_day(day):
    return paired(day) if day in valid_days() else None


def measured_window(start,cutoff,live=None):
    result=window(live,start,cutoff)
    if result:return dict(result,source="계좌 시점 NH 분봉")
    day=datetime.fromtimestamp(start,NY).date().isoformat()
    result=window(archive_day(day),start,cutoff)
    return dict(result,source="NH 보관 분봉") if result else None


def event_reaction(event,cutoff,live=None):
    if event["kind"]=="scheduled":return dict(status="scheduled")
    if event["kind"] in ("observation","market") or event.get("facts",{}).get("time_precision")=="date":
        return dict(status="observation" if event["kind"]=="market" else "date_only")
    at=event.get("published")
    if not at or at>cutoff:return dict(status="unobserved")
    # An intraminute announcement must not share a candle with either window.
    pre_end=int(at//60)*60
    post_start=ceil(at/60)*60
    before=measured_window(pre_end-60*HORIZON,cutoff,live)
    after=measured_window(post_start,cutoff,live)
    return dict(status="paired" if before and after else "incomplete",before=before,after=after,at=at)


def sample_evidence(path,cutoff,kind,live=None):
    start=path.get("path_start")
    if start is None:return None
    release=path.get("release")
    delay=(start-release["at"])/60 if release and release["kind"]=="published" else None
    return dict(kind=kind,release=release,delay_minutes=delay,
                before=measured_window(start-HORIZON*60,cutoff,live),after=measured_window(start,cutoff,live))


def interpretation(kind,n,delay=None):
    if not n:return "조건에 맞는 두 월물의 동시 관측이 없습니다."
    if kind=="proxy":return "같은 발표 사례가 부족해 일반 거래일의 같은 방향 가격 변화를 사용했습니다. 사건 고유의 충격 규모는 미확인입니다."
    if n==1:return "개별 사례 1건입니다. 가격 변화의 분포나 재발 가능성을 추정할 표본이 부족합니다."
    if delay is not None and delay>0:return "발표와 관측 시작 사이에 다른 정보가 반영될 수 있습니다."
    return "관측 범위는 선택한 과거 사례에 한정됩니다. 사건의 독립적인 가격 효과와 발생 확률은 미확인입니다."


def budget_grade(loss,budget,largest=None):
    if loss is None or budget<=0:return dict(label="산출 보류",ratio=None,max_ratio=None)
    ratio=loss/budget
    max_ratio=largest/budget if largest is not None else None
    label=("한도 초과" if ratio>1 else "한도 도달" if ratio==1 else "표본 최대 한도 초과"
           if max_ratio is not None and max_ratio>1 else "한도 이내")
    return dict(label=label,ratio=ratio,max_ratio=max_ratio)


def cited_windows(events):
    permitted={}
    for event in events:
        records=[event["reaction"],*event["precedents"],*(b["evidence"] for b in event["branches"] if b["evidence"])]
        for record in records:
            for side in ("before","after"):
                w=record.get(side)
                if w:permitted[event["id"],w["start"]]=w["source"]
    return permitted
