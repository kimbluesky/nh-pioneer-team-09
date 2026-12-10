"""Reproduce the December CPI observations and the November PineGuard account scenario."""
import argparse
import asyncio
import csv
import json
import os
import re
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
RESULTS = ROOT / "results"
SYMBOLS = ("MNQ", "MES")
ONE_DECIMAL = Decimal("0.1")
TWO_DECIMALS = Decimal("0.01")


def read_json(name):
    return json.loads((RESULTS / name).read_text(encoding="utf-8-sig"))


def pct(new, old):
    return (Decimal(str(new)) / Decimal(str(old)) - 1) * 100


def check_equal(label, actual, expected):
    if actual != expected:
        raise ValueError(f"{label}: {actual} != {expected}")


def table_one(html):
    """Extract the two rows from Table 1 of the dated BLS release using the project's table reader."""
    from twin.intel_sources import Tables

    if "USDL-26-1764" not in html or "CONSUMER PRICE INDEX - NOVEMBER 2026" not in html:
        raise ValueError("2026년 11월 CPI 발표 원문을 확인하세요.")
    match = re.search(r'<table\b[^>]*\bid="cpipress1"[^>]*>.*?</table>', html, re.DOTALL | re.I)
    if not match:
        raise ValueError("BLS 표 1을 찾을 수 없습니다.")
    table = Tables()
    table.feed(match.group())
    result = {}
    for row in table.rows:
        cells = [" ".join(c["text"]).strip() for c in row]
        if not cells or cells[0] not in ("All items", "All items less food and energy"):
            continue
        if len(cells) != 10:
            raise ValueError("BLS 표 1의 열 구성이 변경됐습니다.")
        result[cells[0]] = {
            "prior_year_nsa": cells[2],
            "current_nsa": cells[4],
            "yoy_nsa_pct": cells[5],
            "mom_sa_pct": cells[9],
        }
    check_equal("BLS 표 1의 확인 항목 수", len(result), 2)
    return result


def fetch_bls(url):
    request = Request(url, headers={"User-Agent": "PineGuard/1.0 research (financial project verification)", "Accept": "*/*"})
    with urlopen(request, timeout=15) as response:
        return response.read().decode("utf-8-sig")


def check_bls_source(data):
    try:
        html = fetch_bls(data["bls_url"])
    except (URLError, TimeoutError):
        # Some networks cannot retrieve the dated HTML. The public series API publishes
        # the adjusted and unadjusted indices separately under stable identifiers.
        for name, adjusted in data["seasonally_adjusted_indices"].items():
            raw = data["bls_table_1"][name]
            unadjusted_id = adjusted["series"].replace("CUSR", "CUUR", 1)
            for series_id, url, expected in (
                (unadjusted_id, f"https://api.bls.gov/publicAPI/v2/timeseries/data/{unadjusted_id}?startyear=2025&endyear=2026",
                 {("2025", "M11"): raw["prior_year_nsa"], ("2026", "M11"): raw["current_nsa"]}),
                (adjusted["series"], adjusted["source_url"],
                 {("2026", "M10"): adjusted["october"], ("2026", "M11"): adjusted["november"]}),
            ):
                reply = json.loads(fetch_bls(url))
                check_equal("BLS API 응답", reply["status"], "REQUEST_SUCCEEDED")
                series = reply["Results"]["series"][0]
                check_equal("BLS 계열", series["seriesID"], series_id)
                values = {(v["year"], v["period"]): v["value"] for v in series["data"]}
                for period, value in expected.items():
                    check_equal(f"{series_id} {period} (발표 이후 개정 여부 확인)", values.get(period), value)
        print("BLS 공개 시계열 네 개와 대조했습니다.")
    else:
        check_equal("BLS 원문", table_one(html), data["bls_table_1"])
        print("BLS 발표 원문 표 1과 대조했습니다.")


def release_check(data, online):
    release = datetime.fromisoformat(data["release_utc"])
    before = datetime.fromisoformat(data["collector"]["schedule"]["collected_utc"])
    after = datetime.fromisoformat(data["collector"]["publication"]["collected_utc"])
    if not before < release <= after:
        raise ValueError("예정 이벤트와 발표 원문의 수집 시각을 확인하세요.")
    if online:
        check_bls_source(data)
    print("미국 2026년 11월 CPI · BLS 발표 · 2026-12-10 08:30 뉴욕")
    for name, row in data["bls_table_1"].items():
        yoy = pct(row["current_nsa"], row["prior_year_nsa"]).quantize(ONE_DECIMAL, rounding=ROUND_HALF_UP)
        mom = Decimal(row["mom_sa_pct"])
        check_equal(name + " 전년 대비", yoy, Decimal(row["yoy_nsa_pct"]))
        if name in data["seasonally_adjusted_indices"]:
            series = data["seasonally_adjusted_indices"][name]
            observed = pct(series["november"], series["october"]).quantize(ONE_DECIMAL, rounding=ROUND_HALF_UP)
            check_equal(name + " 전월 대비", observed, mom)
        label = "전체 CPI" if name == "All items" else "근원 CPI"
        print(f"  {label}  전년 대비 {yoy:+.1f}%  전월 대비 {mom:+.1f}%")
    print(f"  발표 원문 수집까지 {int((after - release).total_seconds())}초")


def market_check(data):
    snap = data["futures"]
    release = datetime.fromisoformat(data["release_utc"])
    before = datetime.fromisoformat(snap["pre_release_bar_end_utc"])
    end = datetime.fromisoformat(snap["last_bar_end_utc"])
    capture = datetime.fromisoformat(snap["retrieved_utc"])
    if before != release or not before < end <= capture:
        raise ValueError("선물 시세와 발표 시각의 순서를 확인하세요.")
    print(f"12월물 완료 분봉 · {snap['last_bar_end_kst']} 기준")
    for symbol in SYMBOLS:
        row = snap["contracts"][symbol]
        daily = pct(row["last"], row["previous_close"]).quantize(TWO_DECIMALS, rounding=ROUND_HALF_UP)
        event = pct(row["last"], row["pre_release"]).quantize(TWO_DECIMALS, rounding=ROUND_HALF_UP)
        check_equal(symbol + " 전일 대비", daily, Decimal(row["daily_pct"]))
        check_equal(symbol + " 발표 직전 대비", event, Decimal(row["release_pct"]))
        print(f"  {row['contract']}  {row['last']:,.2f}pt  전일 대비 {daily:+.2f}%  발표 직전 대비 {event:+.2f}%")


async def replay():
    import httpx
    from server import app

    evidence = read_json("cpi-evidence.json")
    form = dict(day="2026-11-24", minute=110, symbol="MNQ", direction=1, lots=3,
                equity=25000, mnq=0, mes=1, budget=500, leverage=6, confirmed=True, include_order=False,
                scenario=dict(code="joint_decline", mnq_pct=0, mes_pct=0, ticks=1, margin_factor=1))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        async def post(path, body):
            response = await client.post("/api/risk-desk/twin/" + path, json=body)
            response.raise_for_status()
            return response.json()
        answer = await post("chat", dict(context=form, question=evidence["question"], with_analysis=True,
                                         preferred_period="1h"))
        analysis = answer["analysis"]
        first = analysis["market_case"]
        rest = analysis["market_tails"]["stress"]
        check_equal("15분 표본", [first["samples"], first["available"]], [21, 40])
        check_equal("후속 구간", [rest["samples"], rest["horizon"]], [19, 60])
        with (RESULTS / "cpi-price-path.csv").open(encoding="utf-8-sig", newline="") as f:
            saved = list(csv.DictReader(f))
        for symbol in SYMBOLS:
            candles = {r["minute"]: r for r in first["candles"][symbol] + rest["candles"][symbol]}
            bands = dict(enumerate(first["prices"][symbol]))
            bands.update(enumerate(rest["prices"][symbol], start=16))
            reference = {int(r["minute_from_cutoff"]): r for r in saved
                         if r["symbol"] == symbol and int(r["minute_from_cutoff"]) > 0}
            check_equal(symbol + " 저장 봉", sorted(reference), list(range(1, 61)))
            check_equal(symbol + " 재현 봉", sorted(candles), sorted(reference))
            for minute, row in reference.items():
                values = [candles[minute][k] for k in ("open", "high", "low", "close")] + list(bands[minute])
                for key, value in zip(("open", "high", "low", "close", "q10_close", "q50_close", "q90_close"), values):
                    check_equal(f"{symbol} +{minute}분 {key}", round(float(value), 2), round(float(row[key]), 2))
        with (RESULTS / "cpi-60m.csv").open(encoding="utf-8-sig", newline="") as f:
            cases = list(csv.DictReader(f))
        check_equal("주문 대안 수", len(cases), 2)
        print("별도 가상 시나리오 · 2026-11-24 11:01 뉴욕 · 1시간 · 두 상품 120개 봉과 가격 범위 일치")
        for case in cases:
            candidate = case["alternative"].split(" / ")[0]
            position = await post("periods/stress", dict(key=analysis["counterfactual_key"], candidate=candidate,
                                                        scenario="analysis", period="1h", duration="1h", profile="reference"))
            for actual, column in [(position["cost"], "cost_usd"), (position["worst"], "worst_path_pnl_usd"),
                                   (position["terminal"]["pnl"], "terminal_pnl_usd"),
                                   (position["terminal"]["equity"], "end_equity_usd")]:
                check_equal(candidate + " " + column, Decimal(str(actual)), Decimal(case[column]))
            label = "보유 유지" if candidate == "hold" else "MES 1계약 청산"
            print(f"  {label}  손익 {position['terminal']['pnl']:+,.2f} USD  비용 {position['cost']:,.2f} USD")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-bls", action="store_true", help="BLS 원문을 다시 받아 발표표와 대조")
    args = parser.parse_args()
    record = read_json("cpi-november-2026.json")
    release_check(record, args.check_bls)
    market_check(record)
    print("발표 전 CPI 전망의 최초 출력 시각은 검산 대상에 포함되지 않습니다.")
    with TemporaryDirectory(prefix="pineguard-replay-") as directory:
        os.environ["PINEGUARD_FORECAST_DB"] = str(Path(directory) / "replay.sqlite3")
        os.environ["PINEGUARD_AI_DIR"] = str(Path(directory) / "offline")
        asyncio.run(replay())


if __name__ == "__main__":
    main()

