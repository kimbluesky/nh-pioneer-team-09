"""Public release metadata. Retrieval never receives account data or order information."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo
import argparse
import json
import re
import ssl
import time
import xml.etree.ElementTree as ET

import httpx

from .shared import ROOT

NY = ZoneInfo("America/New_York")
FEEDS = {
    "fed": ("연준 통화정책", "https://www.federalreserve.gov/feeds/press_monetary.xml"),
    "production": ("연준 산업생산", "https://www.federalreserve.gov/feeds/g17.xml"),
    "cpi": ("미 노동통계국 CPI", "https://www.bls.gov/feed/cpi.rss"),
    "jolts": ("미 노동통계국 구인통계", "https://www.bls.gov/feed/jolts.rss"),
    "oil": ("미 에너지정보청", "https://www.eia.gov/rss/todayinenergy.xml"),
}
TOPICS = {
    "statement": ("FOMC 성명 발표", "통화정책 → 금리 기대 → 주가지수"),
    "minutes": ("FOMC 의사록 공개", "위원회 의견 → 금리 기대 → 주가지수"),
    "production": ("미국 산업생산 발표", "산업생산 → 성장·기업이익 기대 → 주가지수"),
    "cpi": ("미국 소비자물가 발표", "소비자물가 → 금리 기대 → 주가지수"),
    "jolts": ("미국 구인·이직 통계 발표", "노동 수요 → 경기·금리 기대 → 주가지수"),
    "oil": ("원유·정제 수급 보도", "원유·정제 수급 → 에너지 비용 → 주가지수"),
}
ARCHIVE = ROOT / "data/market-releases.json"
_cache = {}
_lock = Lock()


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        parsed = parsedate_to_datetime(value)
    if parsed.tzinfo is None:
        raise ValueError("missing publication timezone")
    return int(parsed.timestamp())


def category(source, title):
    if source == "fed":
        if re.search(r"(issues|releases) FOMC statement", title, re.I):
            return "statement"
        if re.search(r"minutes of the federal open market committee", title, re.I):
            return "minutes"
    elif source == "production":
        if re.search(r"G\.17 data for .* now available", title, re.I):
            return source
    elif source == "oil":
        if re.search(r"\b(crude|petroleum|oil|refiner\w*|gasoline|diesel)\b", title, re.I):
            return source
    else:
        return source
    return None


def syndication_items(raw):
    root = ET.fromstring(raw)
    if root.tag.rsplit("}", 1)[-1] not in ("rss", "RDF", "feed"):
        raise ValueError("unexpected feed")
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1] not in ("entry","item"):
            continue
        fields = {}
        for child in node:
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "link" and child.get("rel", "alternate") != "alternate":
                continue
            fields[tag] = (child.get("href") or child.text or "").strip()
        yield fields


def parse_feed(source, raw):
    host = urlsplit(FEEDS[source][1]).hostname
    rows = {}
    for fields in syndication_items(raw):
        title = " ".join(fields.get("title","").split())
        kind = category(source, title)
        link = urlsplit(fields.get("link",""))
        if not kind or not title or link.scheme not in ("http","https") or link.netloc.lower() != host:
            continue
        try:
            published = timestamp(fields.get("published") or fields.get("pubDate") or fields.get("date",""))
            if source in ("cpi","jolts"):
                # Atom generation can precede the agency's public release by several minutes.
                local = datetime.fromtimestamp(published, NY)
                hour, minute = (8,30) if source == "cpi" else (10,0)
                published = max(published, int(local.replace(hour=hour,minute=minute,second=0,microsecond=0).timestamp()))
            available = max(published,timestamp(fields["updated"])) if fields.get("updated") else published
        except (TypeError, ValueError, OverflowError):
            continue
        url = urlunsplit(("https",host,link.path,link.query,link.fragment))
        rows[url] = dict(topic=kind, source=source, title=title[:300], url=url,
                         published=published, available=available)
    return sorted(rows.values(), key=lambda r:r["published"], reverse=True)


def read_public(url):
    with httpx.Client(timeout=6,verify=ssl.create_default_context(),
                      headers={"User-Agent":"NH-PineGuard/1.0 public release reader"}) as client:
        with client.stream("GET",url) as response:
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_bytes():
                data.extend(chunk)
                if len(data)>2_000_000:
                    raise ValueError("oversize feed")
    return bytes(data)


def download(source):
    return parse_feed(source,read_public(FEEDS[source][1]))


@lru_cache(maxsize=1)
def archive():
    return json.loads(ARCHIVE.read_text(encoding="utf-8"))["releases"]


def _collect(source):
    try:
        return download(source), None
    except (httpx.HTTPError, OSError, ValueError, ET.ParseError) as exc:
        return None, type(exc).__name__


def live():
    """One shared refresh per source. Keep the last good items across a temporary failure."""
    with _lock:
        now = time.time()
        due = [s for s in FEEDS if now >= _cache.get(s,{}).get("next",0)]
        if due:
            with ThreadPoolExecutor(max_workers=len(due)) as pool:
                for source,(items,error) in zip(due,pool.map(_collect,due)):
                    old = _cache.get(source,{})
                    _cache[source] = dict(items=old.get("items",[]) if error else items,
                                          last_ok=old.get("last_ok") if error else now,
                                          error=error,next=now+(120 if error else 600))
        rows = [r for entry in _cache.values() for r in entry["items"]]
        statuses = {s:dict(name=FEEDS[s][0],last_ok=m["last_ok"],error=m["error"],
                           status=("cached" if m["last_ok"] else "unavailable") if m["error"] else "ok")
                    for s,m in _cache.items()}
        return rows,statuses


def recent(asof, live_mode):
    rows, status = live() if live_mode else (archive(),{})
    since = asof - timedelta(days=7).total_seconds()
    latest = {}
    for r in sorted(rows,key=lambda x:(-x["published"],x["url"])):
        if since <= r["published"] <= asof and r["available"] <= asof:
            latest.setdefault(r["topic"],r)
    return list(latest.values()),status


def save_archive(path):
    rows,status = live()
    now = datetime.now(timezone.utc)
    # Store only original release metadata for replay. A revised headline cannot
    # become historical information. News articles are followed in live mode only.
    known = {r["url"]:r for r in archive()} if ARCHIVE.exists() else {}
    for r in rows:
        if r["topic"]=="oil" or not now.timestamp()-430*86400 <= r["published"] <= now.timestamp():
            continue
        if r["source"] in ("cpi","jolts") and "/archives/" not in r["url"]:
            continue
        item=dict(r,title=TOPICS[r["topic"]][0],available=r["published"])
        known[item["url"]]=item
    if not known:
        raise ValueError("공식 발표 시각을 확인하지 못했습니다.")
    data=dict(collected_utc=now.isoformat(),sources={s:FEEDS[s][1] for s in FEEDS},
              releases=sorted(known.values(),key=lambda r:(r["published"],r["url"])))
    Path(path).write_text(json.dumps(data,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({"releases":len(known),"status":status},ensure_ascii=False))


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--save-archive",required=True)
    save_archive(parser.parse_args().save_archive)
