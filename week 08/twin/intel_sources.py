"""Official release metadata, public calendars and issuer-syndicated headlines."""
from calendar import month_name
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from hashlib import sha256
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from threading import Event, Lock, Thread
from urllib.parse import urljoin, urlsplit, urlunsplit
import json
import re
import time
import xml.etree.ElementTree as ET

import httpx

from . import releases
from .shared import ROOT

NY = releases.NY
DAY = 86400
SNAPSHOT = ROOT / "data/intelligence-sources.json"
LATEST_SNAPSHOT = ROOT / "data/intelligence-public-latest.json"
SOURCES = {
    "nfp":("미 노동통계국 고용보고서","https://www.bls.gov/feed/empsit.rss"),
    "bls_calendar":("미 노동통계국 일정","https://www.bls.gov/schedule/news_release/bls.ics"),
    "bea":("미 경제분석국 발표","https://www.bea.gov/news/current-releases"),
    "bea_calendar":("미 경제분석국 일정","https://www.bea.gov/news/schedule"),
    "fed_calendar":("연준 회의 일정","https://www.federalreserve.gov/newsevents/"),
    "fed_speech":("연준 연설","https://www.federalreserve.gov/feeds/speeches.xml"),
    "treasury":("미 재무부 국채금리","https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml"),
    "nvidia":("NVIDIA 뉴스룸","https://nvidianews.nvidia.com/cats/press_release.xml"),
    "nv_ai":("NVIDIA AI 산업 피드","https://nvidianews.nvidia.com/cats/ai_platforms_deployment.xml"),
    "amd":("AMD 투자자 공시","https://ir.amd.com/news-events/press-releases/rss"),
    "apple":("Apple 뉴스룸","https://www.apple.com/newsroom/rss-feed.rss"),
    "ofac":("미 재무부 해외자산통제국 제재 발표","https://ofac.treasury.gov/press-releases"),
    "marad":("미 해사청 항로 경보","https://www.maritime.dot.gov/msci-advisories"),
}
ALL_SOURCES = {**releases.FEEDS, **SOURCES}
NAMES = dict(nfp="미국 비농업 고용",pce="미국 PCE 물가",gdp="미국 GDP",speech="연준 인사 연설",
             yields="미국 국채금리",earnings="기술기업 실적",chips="반도체 산업",ai="AI 산업",geopolitics="지정학·경제 제재",shipping="국제 항로 경보",
             **{k:v[0] for k,v in releases.TOPICS.items()})
_cache = {}
_lock = Lock()
_watch_lock = Lock()
_watching = False
_stop = Event()


def clean(s):
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", s or "")).split())


def safe_link(source, link):
    if not isinstance(link,str) or not link.strip():return None
    base=ALL_SOURCES[source][1]
    u=urlsplit(urljoin(base,link))
    hosts={urlsplit(base).hostname}
    if source=="ofac":hosts.update(("home.treasury.gov","www.state.gov"))
    if u.scheme not in ("http","https") or u.netloc.lower() not in hosts:
        return None
    return urlunsplit(("https",u.netloc.lower(),u.path,u.query,u.fragment))


def record(source, topic, title, url, at, *, kind="published", published=None, updated=None,
           summary="", issuer="", facts=None):
    url=safe_link(source,url)
    if not url or not topic or not at or not clean(title):
        return None
    return dict(source=source,topic=topic,kind=kind,title=clean(title)[:270],url=url,
                at=int(at),published=published,scheduled=int(at) if kind=="scheduled" else None,
                updated=updated,summary=clean(summary)[:240],issuer=issuer,facts=facts or {})


def bea_topic(title):
    if re.match(r"Personal Income and Outlays\b",title,re.I):return "pce"
    if re.match(r"(GDP\s*\(|Gross Domestic Product\b)",title,re.I) and not re.search("by State|by County",title,re.I):return "gdp"
    return None


def feed_rows(source,raw):
    rows=[]
    for fields in releases.syndication_items(raw):
        title=clean(fields.get("title"));excerpt=clean(fields.get("summary") or fields.get("description") or fields.get("content"))
        pub=fields.get("published") or fields.get("pubDate") or fields.get("date")
        updated=fields.get("updated")
        try:
            pub=releases.timestamp(pub) if pub else None
            updated=releases.timestamp(updated) if updated else None
        except (ValueError,TypeError,OverflowError):continue
        issuer={"nvidia":"NVIDIA","nv_ai":"NVIDIA","amd":"AMD","apple":"Apple"}.get(source,"")
        if source=="nfp":
            topic="nfp"
            if pub:
                t=datetime.fromtimestamp(pub,NY)
                pub=max(pub,int(t.replace(hour=8,minute=30,second=0,microsecond=0).timestamp()))
        elif source=="fed_speech":topic="speech"
        elif re.search(r"(reports?|announces?)\b.{0,60}(results|earnings)|financial results for",title,re.I):
            if re.search(r"to (?:report|announce)|will (?:report|announce)|schedule|conference call to",title,re.I):continue
            topic="earnings"
        elif re.search(r"semiconduct|\bchips?\b|foundry|Blackwell|Rubin|GPU|Instinct|wafer",title,re.I):topic="chips"
        elif source=="nv_ai" or re.search(r"\bAI\b|artificial intelligence|\bagents?\b|data cent(?:er|re)",title,re.I):topic="ai"
        else:continue
        row=record(source,topic,title,fields.get("link",""),pub or updated,published=pub,updated=updated,issuer=issuer,
                   summary="" if issuer else excerpt)
        if row:rows.append(row)
    return rows


def bls_calendar(raw):
    text=re.sub(r"\r?\n[ \t]", "",raw.decode("utf-8-sig"))
    if "BEGIN:VCALENDAR" not in text:raise ValueError("BLS calendar format")
    rows=[]
    for section in text.split("BEGIN:VEVENT")[1:]:
        values={}
        for line in section.split("END:VEVENT")[0].splitlines():
            key,sep,value=line.partition(":")
            if sep:values[key]=value.strip()
        title=values.get("SUMMARY","")
        topic={"Consumer Price Index":"cpi","Employment Situation":"nfp","Job Openings and Labor Turnover Survey":"jolts"}.get(title)
        if not topic or values.get("STATUS")=="CANCELLED":continue
        start=next(((k,v) for k,v in values.items() if k.split(";")[0]=="DTSTART"),None)
        if not start:continue
        key,val=start
        if val.endswith("Z"):
            date=datetime.strptime(val,"%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        elif "TZID=US-Eastern" in key or "TZID=America/New_York" in key:
            date=datetime.strptime(val,"%Y%m%dT%H%M%S").replace(tzinfo=NY)
        else:continue
        url=f"https://www.bls.gov/schedule/{date.year}/{date:%m}_sched_list.htm"
        rows.append(record("bls_calendar",topic,title,url,date.timestamp(),kind="scheduled"))
    return rows


class Tables(HTMLParser):
    """Collect plain cells plus first link and machine-readable time, including headers."""
    def __init__(self):
        super().__init__();self.rows=[];self.row=None;self.cell=None
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=="tr":self.row=[]
        if self.row is None:return
        if tag in ("td","th"):
            self.cell=dict(text=[],href=None,time=None);self.row.append(self.cell)
        elif self.cell is not None:
            if tag=="a" and not self.cell["href"]:self.cell["href"]=a.get("href")
            if tag=="time":self.cell["time"]=a.get("datetime")
    def handle_data(self,data):
        if self.cell is not None:self.cell["text"].append(data.strip())
    def handle_endtag(self,tag):
        if tag in ("td","th"):self.cell=None
        if tag=="tr" and self.row is not None:
            self.rows.append(self.row);self.row=None;self.cell=None


def sanctions_rows(raw):
    grid=Tables();grid.feed(raw.decode("utf-8-sig"))
    rows=[]
    for cells in grid.rows:
        if len(cells)<3 or not cells[0]["href"]:continue
        date=clean(" ".join(cells[-1]["text"]))
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}",date):continue
        title=clean(" ".join(cells[0]["text"]))
        # The official index publishes a date, without a release clock.
        day=datetime.fromisoformat(date).replace(tzinfo=NY)
        row=record("ofac","geopolitics",title,cells[0]["href"],day.timestamp(),
                   facts={"date":date,"time_precision":"date","action":clean(" ".join(cells[1]["text"]))})
        if row:rows.append(row)
    if not rows:raise ValueError("OFAC release table unavailable")
    return rows


def shipping_rows(raw):
    grid=Tables();grid.feed(raw.decode("utf-8-sig"))
    if not grid.rows:raise ValueError("MARAD advisory table unavailable")
    rows=[]
    for cells in grid.rows:
        if len(cells)!=4 or clean(" ".join(cells[1]["text"])).lower()!="active":continue
        title=clean(" ".join(cells[0]["text"]))
        if not re.search(r"strait|sea|gulf|canal|commercial vessels|shipping",title,re.I):continue
        begin,end=[datetime.strptime(clean(" ".join(c["text"])),"%m/%d/%Y").replace(tzinfo=NY) for c in cells[2:]]
        row=record("marad","shipping",title,cells[0]["href"],begin.timestamp(),kind="advisory",
                   facts=dict(date=begin.date().isoformat(),expires=end.date().isoformat(),time_precision="date"))
        if row:rows.append(row)
    return rows


def bea_rows(source,raw,url):
    grid=Tables();grid.feed(raw.decode("utf-8-sig"));year=None;rows=[]
    for cells in grid.rows:
        texts=[clean(" ".join(c["text"])) for c in cells]
        if not texts:continue
        m=re.search(r"Year (\d{4})",texts[0])
        if m:year=int(m[1]);continue
        if source=="bea":
            topic=bea_topic(texts[0])
            if topic and len(cells)>1 and cells[1]["time"] and cells[0]["href"]:
                t=releases.timestamp(cells[1]["time"])
                rows.append(record(source,topic,texts[0],cells[0]["href"],t,published=t))
        elif year and len(cells)>=3 and bea_topic(texts[-1]):
            t=datetime.strptime(f"{year} {texts[0]}","%Y %B %d %I:%M %p").replace(tzinfo=NY)
            rows.append(record(source,bea_topic(texts[-1]),texts[-1],url,t.timestamp(),kind="scheduled"))
    if not grid.rows or (source=="bea" and not rows) or (source=="bea_calendar" and not year):
        raise ValueError("BEA date table unavailable")
    return rows


def official_figures(topic,text):
    """Extract only named measures and units. Ambiguous or changed wording stays missing."""
    patterns={
        "gdp":[("실질 GDP · 전 분기 대비 연율",
                r"real gross domestic product\s*\(\s*GDP\s*\)\s+(increased|decreased) at an annual rate of (\d+(?:\.\d+)?) percent","%")],
        "pce":[("전체 PCE 물가 · 전월 대비",
                r"from the preceding month,? the PCE price index(?: for [a-z]+)? (increased|decreased) ([\d.]+) percent","%"),
               ("전체 PCE 물가 · 전년 동월 대비",
                r"from the same month one year ago,? the PCE price index(?: for [a-z]+)? (increased|decreased) ([\d.]+) percent","%")],
        "cpi":[("전체 CPI · 전월 대비",r"CPI for all items (increases|decreases|rises|falls) ([\d.]+)%","%")],
        "nfp":[("비농업 고용 증감",r"payroll employment\s*\(([+-])([\d,]+)\)","명"),
               ("비농업 고용 증감",r"payroll employment (rises|falls|increases|decreases) by ([\d,]+)","명")],
    }
    figures={}
    for label,pattern,unit in patterns.get(topic,[]):
        match=re.search(pattern,text,re.I)
        if match:
            sign=-1 if match[1].lower() in ("decreased","decreases","falls","-") else 1
            figures[label]=dict(label=label,value=sign*float(match[2].replace(",","")),unit=unit)
    return list(figures.values())


def bea_figures(rows):
    for row in rows:
        if not row or not row["url"].startswith("https://www.bea.gov/news/"):continue
        try:
            article=clean(releases.read_public(row["url"]).decode("utf-8-sig"))
            row["facts"]["figures"]=official_figures(row["topic"],article)
        except (httpx.HTTPError,OSError,ValueError):
            row["facts"]["figures"]=[]
    return rows


def fed_calendar(raw,month,url):
    html=raw.decode("utf-8-sig")
    if "cal-nojs" not in html:raise ValueError("Fed monthly calendar unavailable")
    matches=re.finditer(r'<div class="col-xs-2">\s*<p>([^<>]+)</p>\s*</div>\s*<div class="col-xs-7">\s*<p>FOMC Meeting</p>.*?</div>\s*<div class="col-xs-3">\s*<p>(\d+)</p>',html,re.S|re.I)
    rows=[]
    for m in matches:
        clock=clean(m[1]).replace(".","").upper()
        dt=datetime.strptime(f"{month:%Y-%m}-{int(m[2]):02} {clock}","%Y-%m-%d %I:%M %p").replace(tzinfo=NY)
        rows.append(record("fed_calendar","statement","FOMC Meeting",url,dt.timestamp(),kind="scheduled"))
    return rows


def treasury(raw):
    observations=[]
    for entry in ET.fromstring(raw).findall("{*}entry"):
        data={x.tag.split("}")[-1]:x.text for x in entry.iter()}
        if not all(data.get(k) for k in ("NEW_DATE","BC_2YEAR","BC_10YEAR")):continue
        date=data["NEW_DATE"][:10]
        obs=datetime.fromisoformat(date).replace(tzinfo=NY)
        changed=releases.timestamp(data["updated"]) if data.get("updated") else None
        facts={"date":date,"two_year":float(data["BC_2YEAR"]),"ten_year":float(data["BC_10YEAR"])}
        if not all(0<=facts[k]<100 for k in ("two_year","ten_year")):continue
        url="https://home.treasury.gov/resource-center/data-chart-center/interest-rates/TextView?type=daily_treasury_yield_curve&field_tdr_date_value_month="+obs.strftime("%Y%m")
        observations.append(record("treasury","yields","Daily Treasury Par Yield Curve Rates",url,
                            obs.timestamp(),kind="observation",updated=changed,facts=facts))
    if not observations:raise ValueError("Treasury observations unavailable")
    return rate_changes(observations)


def rate_changes(observations):
    rows=sorted({r["at"]:r for r in observations}.values(),key=lambda r:r["at"])
    for prev,cur in zip(rows,rows[1:]):
        cur["facts"]["ten_year_change_bp"]=round(100*(cur["facts"]["ten_year"]-prev["facts"]["ten_year"]),2)
    return rows


def fetch(source,now):
    url=SOURCES[source][1];month=datetime.fromtimestamp(now,NY)
    if source=="fed_calendar":
        last=month+timedelta(days=21)
        months=sorted({(month.year,month.month),(last.year,last.month)})
        rows=[]
        for y,m in months:
            anchor=month.replace(year=y,month=m,day=1)
            link=f"{url}{y}-{month_name[m].lower()}.htm"
            rows.extend(fed_calendar(releases.read_public(link),anchor,link))
        return rows
    if source=="treasury":
        root=url+"?data=daily_treasury_yield_curve&"
        current=treasury(releases.read_public(root+"field_tdr_date_value_month="+month.strftime("%Y%m")))
        year=treasury(releases.read_public(root+"field_tdr_date_value="+str(month.year)))
        return rate_changes([*year,*current])
    raw=releases.read_public(url)
    if source=="ofac":return sanctions_rows(raw)
    if source=="marad":return shipping_rows(raw)
    if source=="bls_calendar":return bls_calendar(raw)
    if source in ("bea","bea_calendar"):
        rows=bea_rows(source,raw,url)
        return bea_figures(rows) if source=="bea" else rows
    return feed_rows(source,raw)


@lru_cache(maxsize=1)
def latest_public():
    return json.loads(LATEST_SNAPSHOT.read_text(encoding="utf-8")) if LATEST_SNAPSHOT.is_file() else {"sources":{},"rows":[]}


@lru_cache(maxsize=1)
def packaged():
    return json.loads(SNAPSHOT.read_text(encoding="utf-8")) if SNAPSHOT.is_file() else {"sources":{},"rows":[]}


def last_capture(source,cutoff):
    available=[b for b in (packaged(),latest_public()) if 0<(b["sources"].get(source,{}).get("last_ok") or 0)<=cutoff]
    if not available:return [],None
    bundle=max(available,key=lambda b:b["sources"][source]["last_ok"])
    return [r for r in bundle["rows"] if r["source"]==source],bundle["sources"][source]["last_ok"]


def _group(source,now):
    previous=_cache.get(source)
    if previous and previous["next"]>now:return previous
    try:
        fresh=fetch(source,now)
        seen=int(time.time())
        rows=[dict(r,collected=seen) for r in fresh if r and now-430*DAY<=r["at"]<=now+120*DAY]
        value=dict(rows=rows,status="ok",error=None,last_ok=seen,next=now+600)
    except (httpx.HTTPError,OSError,ValueError,TypeError,ET.ParseError) as exc:
        cached=previous or {}
        rows,stamp=(cached["rows"],cached["last_ok"]) if cached.get("last_ok") else last_capture(source,now)
        value=dict(rows=rows,status="cached" if stamp else "unavailable",error=type(exc).__name__,last_ok=stamp,next=now+120)
    return value


def start_watcher():
    """Refresh public sources for the lifetime of the server after the first live view."""
    global _watching
    with _watch_lock:
        if _watching:return
        def refresh():
            while not _stop.wait(120):
                try:all_live()
                except (OSError,ValueError,RuntimeError):continue
        _watching=True
        Thread(target=refresh,daemon=True,name="PineGuard public releases").start()


def all_live():
    with _lock:
        now=time.time()
        # Pass source names only. No account identifier, position or price goes to providers.
        with ThreadPoolExecutor(max_workers=5) as pool:
            values=list(pool.map(lambda s:_group(s,now),SOURCES))
        _cache.update(zip(SOURCES,values))
        rows=[row for group in values for row in group["rows"]]
        status={s:dict(name=SOURCES[s][0],url=SOURCES[s][1],**{k:v[k] for k in ("status","last_ok","error")}) for s,v in _cache.items()}
        old,feeds=releases.live()
        for source,state in feeds.items():
            rows.extend(dict(record(source,r["topic"],r["title"],r["url"],r["published"],published=r["published"],updated=r["available"]),
                             collected=int(state["last_ok"])) for r in old if r["source"]==source and state["last_ok"])
            status[source]=dict(state,url=releases.FEEDS[source][1])
            if not state["last_ok"]:
                backup,seen=last_capture(source,now)
                if seen:
                    rows.extend(backup);status[source].update(status="cached",last_ok=seen)
    return rows,status


def historical():
    bundle=packaged()
    archive_info=json.loads(releases.ARCHIVE.read_text(encoding="utf-8"))
    collected=releases.timestamp(archive_info["collected_utc"])
    rows=[*bundle["rows"],*latest_public()["rows"]]
    originals={r["url"]:r for r in rows if r["kind"]=="published"}
    # Historical replay may reconstruct only the existence of a dated official release.
    for r in bundle["rows"]:
        if (r["kind"]=="published" and r["published"] and r["topic"] in ("nfp","pce","gdp","earnings")
            and (r.get("updated") or 0)<=r["published"]):
            rows.append(dict(r,summary="",title=(r["issuer"]+" "+NAMES[r["topic"]]).strip(),facts={},reconstructed=True,
                             archive_title=r["title"],title_collected=r["collected"]))
    for r in releases.archive():
        original=record(r["source"],r["topic"],NAMES[r["topic"]],r["url"],r["published"],
                        published=r["published"],updated=r["available"])
        match=originals.get(r["url"])
        rows.append(dict(original,collected=collected,reconstructed=True,archive_title=match["title"] if match else None,
                         title_collected=match["collected"] if match else None))
    status={k:dict(v,status="archive" if v.get("last_ok") else "unavailable") for k,v in bundle["sources"].items()}
    for k,(name,url) in ALL_SOURCES.items():
        recent=latest_public()["sources"].get(k)
        status.setdefault(k,dict(recent,status="archive") if recent and recent.get("last_ok") else dict(name=name,url=url,status="unavailable",last_ok=None,error=None))
    return rows,status


def event_key(row):
    day=datetime.fromtimestamp(row["at"],NY).date().isoformat()
    if row["topic"] in ("cpi","pce","nfp","gdp","statement","minutes","production","jolts","yields"):
        identity=(row["topic"],row["kind"],day)
    else:
        identity=(row["issuer"],row["kind"],day,re.sub(r"[\W_]+"," ",row["title"].casefold()).strip())
    if row["topic"]=="earnings":
        identity=(row["issuer"],row["topic"],row["kind"],day)
    return sha256("|".join(identity).encode()).hexdigest()[:24]


def visible(rows,cutoff):
    merged={}
    for r in sorted(rows,key=lambda r:(not r.get("reconstructed"),r["collected"]),reverse=True):
        scheduled=r["kind"]=="scheduled"
        if r["kind"]=="advisory":
            if not r["facts"]["date"]<=datetime.fromtimestamp(cutoff,NY).date().isoformat()<=r["facts"]["expires"]:continue
        elif not (cutoff<r["at"]<=cutoff+21*DAY if scheduled else cutoff-7*DAY<=r["at"]<=cutoff):continue
        if (r.get("updated") or 0)>cutoff:continue
        if r["collected"]>cutoff and not r.get("reconstructed"):continue
        key=event_key(r)
        item=merged.get(key)
        citation=dict(source=r["source"],name=ALL_SOURCES[r["source"]][0],url=r["url"],title=r["title"],
                      published=r.get("published"),updated=r.get("updated"),collected=r["collected"],
                      precision=r.get("facts",{}).get("time_precision"),reconstructed=bool(r.get("reconstructed")),
                      archive_title=r.get("archive_title"),title_collected=r.get("title_collected"))
        if item is None:
            merged[key]=dict(r,id=key,citations=[citation])
        elif not any(c["source"]==citation["source"] and c["url"]==citation["url"] for c in item["citations"]):
            item["citations"].append(citation)
    # Yield-curve rows are one time series. Rank its most recent observation once.
    rates=[e for e in merged.values() if e["topic"]=="yields"]
    if rates:
        newest=max(rates,key=lambda r:r["at"])
        for old in rates:
            if old is not newest:merged.pop(old["id"])
    return sorted(merged.values(),key=lambda r:(r["at"],r["id"]))


if __name__=="__main__":
    rows,status=all_live()
    if not any(s["status"]=="ok" for s in status.values()):raise SystemExit("No provider currently reachable")
    output=dict(collected=int(time.time()),sources=status,rows=rows)
    temp=SNAPSHOT.with_suffix(".tmp");temp.write_text(json.dumps(output,ensure_ascii=False,indent=1),encoding="utf-8");temp.replace(SNAPSHOT)
    print({s:(v["status"],sum(r["source"]==s for r in rows)) for s,v in status.items()})
