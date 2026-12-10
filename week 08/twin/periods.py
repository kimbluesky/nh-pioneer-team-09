"""Period definitions, scheduled Globex sessions and exchange-local time boundaries."""
from bisect import bisect_left, bisect_right
from datetime import date, datetime, timedelta
from functools import lru_cache
from hashlib import sha256
import json
import re

from .forecast import NY
from .shared import ROOT
from .term_market import months_after

PERIODS={"15min":"15분","30min":"30분","1h":"1시간","4h":"4시간","1d":"1일",
         "1w":"1주","1m":"1개월","3m":"3개월","6m":"6개월","1y":"1년","5y":"5년"}
UNITS={"min":"분","h":"시간","d":"일","w":"주","m":"개월","y":"년"}
MINUTE_TERM=re.compile(r"(?<![\d.시])([1-9]\d{0,3}|한|두|세|네)\s*(시간|분)(?!봉|기|당|위|석)")


def intraday_text(text):
    match=MINUTE_TERM.search(text)
    if not match:return None,text
    token,unit=match.groups()
    n=int(token) if token.isdigit() else {"한":1,"두":2,"세":3,"네":4}[token]
    return f"{n}{'h' if unit=='시간' else 'min'}",(text[:match.start()]+" "+text[match.end():]).strip()


def parse(value):
    match=re.fullmatch(r"([1-9][0-9]{0,4})(min|h|d|w|m|y)",value)
    if not match:raise ValueError("기간의 수와 단위를 확인하세요.")
    n,unit=int(match[1]),match[2]
    if n>{"min":1440,"h":24,"d":1827,"w":260,"m":60,"y":5}[unit]:
        raise ValueError("분·시간은 1거래일까지, 달력 기간은 5년까지 지정할 수 있습니다.")
    return n,unit


def minutes(value):
    n,unit=parse(value)
    return n*(60 if unit=="h" else 1) if unit in ("h","min") else None


def date_shift(day,period,sign):
    n,unit=parse(period)
    if unit in ("m","y"):return months_after(day,sign*n*(12 if unit=="y" else 1))
    if unit in ("d","w"):return day+timedelta(days=sign*n*(7 if unit=="w" else 1))
    raise ValueError("거래일 단위 기간을 선택하세요.")


@lru_cache(maxsize=1)
def sessions():
    data=json.loads((ROOT/"data/cme-equity-sessions.json").read_text("utf8"))
    rows=data["rows"]
    if sha256(json.dumps(rows,separators=(",",":")).encode()).hexdigest()!=data["sha256"]:
        raise ValueError("거래 달력 해시 불일치")
    return {d:(a,b) for d,a,b in rows}


@lru_cache(maxsize=1)
def session_days():
    return tuple(sessions())


def session_range(start,end):
    days=session_days()
    if start<days[0] or end>days[-1]:raise ValueError("선택 기간이 보관된 CME 거래 달력 범위를 벗어납니다.")
    return days[bisect_left(days,start):bisect_right(days,end)]


def completed_session(at):
    local=datetime.fromtimestamp(at,NY).date()
    rows=session_range((local-timedelta(days=10)).isoformat(),local.isoformat())
    return next(d for d in reversed(rows) if sessions()[d][1]<=at)


def trading_grid(at,period):
    """Forecast-free scenario timeline. Intraday counts open clock minutes; long terms sample session closes."""
    base=datetime.fromtimestamp(at,NY).date()
    length=minutes(period)
    if length:
        remaining=length
        points=[int(at)]
        for d in session_range((base-timedelta(days=1)).isoformat(),(base+timedelta(days=10)).isoformat()):
            start,end=sessions()[d]
            cursor=max(int(at),start)
            if cursor>=end:continue
            take=min(remaining,(end-cursor)//60)
            points.extend(range(cursor+60,cursor+take*60+1,60))
            remaining-=take
            if not remaining:return points
        raise ValueError("종료 시각까지의 거래 일정을 확인할 수 없습니다.")
    target=date_shift(base,period,1)
    days=session_days()
    j=bisect_left(days,target.isoformat())
    if j==len(days):raise ValueError("선택한 종료일의 거래 일정을 확인할 수 없습니다.")
    closes=[sessions()[d][1] for d in session_range(base.isoformat(),days[j]) if sessions()[d][1]>at]
    return [int(at),*closes]
