"""Compare counterfactual futures orders on the same frozen book. No execution dependency."""
import json
from math import ceil
from statistics import fmean

from .engine import SCENARIOS, offset_lots, order_limits, position_effect, preset
from .hedge_evidence import PERIODS, drawdown, matched_history
from .hedge_review import safest_sequence
from .shared import HORIZON, PRODUCTS, SYMBOLS, guard_scenarios


FAMILIES = {
    "hold": "기존 포지션 유지", "full": "신규 주문 전량 실행",
    "trim_mnq": "MNQ 일부 청산", "trim_mes": "MES 일부 청산",
    "resize_mnq": "MNQ 추가·축소", "hedge_mes": "MES 교차 헤지",
    "defer": "신규 주문 보류", "block": "신규 주문 차단", "cash": "선물 전량 청산",
    "smaller": "요청 수량 축소", "cross": "다른 지수로 헤지", "basket": "두 상품 조합",
}
MAX_ADJUSTMENT = 20  # Same additional-lot domain as the strategy input.
MIN_ES_DAYS = 20


def historical_losses(losses):
    """Unconditional positive downside and empirical integral of the top 5% signed loss."""
    n = len(losses)
    expected = round(fmean(max(0., loss) for loss in losses), 2) if n else None
    if n < MIN_ES_DAYS:
        return expected, None
    ordered = sorted(losses, reverse=True)
    whole, remainder = divmod(n, 20)
    tail = sum(ordered[:whole]) + (remainder / 20 * ordered[whole] if remainder else 0.)
    return expected, round(tail / (n / 20), 2)


def dominates(a, b, fields):
    return all(a[k] <= b[k] for k in fields) and any(a[k] < b[k] for k in fields)


def _portfolios(twin, cases, beta):
    held = twin.snapshot["qty"]
    requested = twin.plans["full"][0] if twin.include_order else {}
    base = {s: held[s] + requested.get(s, 0) for s in SYMBOLS}
    groups = {k: [] for k in FAMILIES}
    positions = {}

    def add(group, target):
        key = f'p{target["MNQ"]}_{target["MES"]}'
        if key not in groups[group]:
            groups[group].append(key)
        positions[key] = dict(target)

    add("hold", held)
    if twin.include_order:
        add("full", base)
        add("defer", held)
        add("block", held)
        for symbol, delta in requested.items():
            for n in range(1,abs(delta)):
                target = dict(base)
                target[symbol] = held[symbol] + (n if delta > 0 else -n)
                add("smaller", target)
    for symbol in SYMBOLS:
        count = held[symbol]
        sign = 1 if count > 0 else -1
        # Large external positions: include endpoints and quartiles without an unbounded scan.
        trims = set(range(1, min(abs(count), MAX_ADJUSTMENT + 1)))
        if abs(count) > MAX_ADJUSTMENT:
            trims.update((abs(count) - 1, *(abs(count) * k // 4 for k in (1, 2, 3))))
        for lots in sorted(trims):
            add("trim_" + symbol.lower(), dict(held, **{symbol: count - sign * lots}))
    if any(held.values()):
        add("cash", dict.fromkeys(SYMBOLS, 0))

    if any(base.values()):
        for step in range(-MAX_ADJUSTMENT, MAX_ADJUSTMENT + 1):
            if step:
                add("resize_mnq", dict(base, MNQ=base["MNQ"] + step))

    # Compare full, deferred and partial MNQ requests with an independently sized MES leg.
    # The same MNQ count without that leg is retained to isolate the hedge's contribution.
    nq_step = 1 if base["MNQ"] >= held["MNQ"] else -1
    anchors = range(held["MNQ"], base["MNQ"] + nq_step, nq_step)
    unit = {s: twin.snapshot["marks"][s] * PRODUCTS[s]["multiplier"] for s in SYMBOLS}
    ratios = {1.}
    if beta is not None:
        ratios.add(beta)
    for case in cases.values():
        moves = case["instruments"]
        if moves["MES"]:
            ratios.add(moves["MNQ"] / moves["MES"])
    for nq in anchors:
        if not nq:
            continue
        anchor = dict(base, MNQ=nq)
        if nq != base["MNQ"]:
            add("resize_mnq", anchor)
        ratio = nq * unit["MNQ"] / unit["MES"]
        for slope in sorted(ratios):
            distance = -ratio * slope - base["MES"]
            if not distance:
                continue
            sign = 1 if distance > 0 else -1
            for lots in range(1, min(MAX_ADJUSTMENT, ceil(abs(distance))) + 1):
                target_mes = base["MES"] + sign * lots
                if target_mes != held["MES"]:
                    add("hedge_mes", dict(anchor, MES=target_mes))
    # A partial unwind of both holdings and a resized request plus an offset are
    # distinct executable baskets even when the original signal contains just one leg.
    targets = {}
    for s in SYMBOLS:
        count = abs(held[s])
        targets[s] = {held[s], base[s], 0}
        if count > 1:
            targets[s].add((1 if held[s]>0 else -1) * (count//2))
    for n in targets["MNQ"]:
        for m in targets["MES"]:
            if n != held["MNQ"] and m != held["MES"]:
                add("basket", dict(MNQ=n,MES=m))
    # With MES risk, also search MNQ as the offsetting leg. Include the nearest
    # integer on each side of notional neutrality, even for a large existing book.
    if base["MES"]:
        for slope in (1., beta):
            if slope is None or slope <= 0:
                continue
            neutral = -base["MES"] * unit["MES"] / (unit["MNQ"] * slope)
            for n in {int(neutral), int(neutral) + (1 if neutral > 0 else -1)}:
                if n * base["MES"] < 0 and n != held["MNQ"]:
                    add("cross",dict(base,MNQ=n))
    for key,target in list(positions.items()):
        if all(target[s] != held[s] for s in SYMBOLS):
            add("basket",target)
        if target["MNQ"] * target["MES"] < 0 and key != groups["hold"][0]:
            if any(abs(target[s]-held[s]) > offset_lots(held[s],target[s]-held[s]) for s in SYMBOLS):
                add("cross",target)
    return groups, positions


def _spread(snap, changes):
    crossed = 0.
    for s, delta in changes.items():
        quote = snap.get("quotes", {}).get(s, {})
        bid, ask, mark = quote.get("bid"), quote.get("ask"), snap["marks"][s]
        if not (isinstance(bid, (float, int)) and isinstance(ask, (float, int)) and 0 < bid <= mark <= ask):
            return None
        side = ask if delta > 0 else bid
        crossed += abs(delta) * abs(side - mark) * PRODUCTS[s]["multiplier"]
    return round(crossed, 2)


def _missing_capacity(snap, changes):
    for s, delta in changes.items():
        qty = snap["qty"][s]
        closing = offset_lots(qty,delta)
        cap = snap.get("capacity", {}).get(s, {})
        closable, opening = order_limits(cap,delta)
        if closing and closable is None:
            return True
        if abs(delta) > closing and opening is None:
            return True
    return False


def _execution(twin, changes, state, issues, cost_budget):
    snap = twin.snapshot
    constraints = list(dict.fromkeys(state["breaches"] + state["broker_limits"]))
    if cost_budget is not None and state["execution_cost"] > cost_budget:
        constraints.append("편도 비용 한도")
    notes = []
    if not changes:
        status = "주문 불필요"
    elif snap["source"] != "NH paper REST":
        status = "모의 분석 · NH 가능량 미조회"
    else:
        notes.extend(issues)
        if snap.get("pending") and not any("미체결" in v for v in notes):
            notes.append("미체결 주문 수량 대조 필요")
        if _missing_capacity(snap, changes):
            notes.append("NH 주문 가능 수량 미확인")
        if state["available_funds"] is None:
            notes.append("미체결 주문증거금 미확인")
        orderable=snap.get("orderable_usd")
        if orderable is None:
            notes.append("NH 주문 가능 금액 미확인")
        else:
            margin=sum(abs(state["positions"][s]["qty"])*PRODUCTS[s]["margin"] for s in SYMBOLS)
            if max(0,margin-twin.base_margin)+state["execution_cost"]>orderable:
                constraints.append("NH 주문 가능 금액 초과")
        status = "NH 재조회 필요" if notes else "조회 시점 수량 이내"
    if state["broker_limits"]:
        status = "NH 가능 수량 초과"
    elif "NH 주문 가능 금액 초과" in constraints:
        status = "NH 주문 가능 금액 초과"
    if len(changes) > 1:
        notes.append("두 월물의 개별 체결 순서·가격 재확인")
    return dict(status=status, limits=constraints, notes=notes)


class HedgeSearch:
    def __init__(self, twin, samples, cost_budget, issues, beta=None, *, analysis_horizon=HORIZON, fixed_horizon=False):
        self.twin = twin
        self.beta = beta
        self.samples = tuple(samples)
        self.cost_budget = cost_budget
        self.analysis_horizon = analysis_horizon
        self.fixed_horizon = fixed_horizon
        self.issues = tuple(issues)
        self.cases = dict(twin.cases)
        # Include upside stresses even when the account is short or observed volatility is low.
        for key, label, moves in (("joint_rally", "두 지수 동반 반등", (.03, .03)),
                                  ("nasdaq_rally", "나스닥 단독 급등", (.05, 0.)),
                                  ("sp_rally", "S&P 500 단독 급등", (0., .05))):
            self.cases[key] = dict(preset("joint_decline"), label=label, instruments=dict(zip(SYMBOLS, moves)),
                                   fixed_direction=True)
        self.known_cases = {k: v for k, v in self.cases.items() if not v.get("unavailable")}

    def _row(self, key, target, selected, cases, samples, paths):
        twin = self.twin
        snap = twin.snapshot
        changes = {s: target[s] - snap["qty"][s] for s in SYMBOLS if target[s] != snap["qty"][s]}
        case = cases[selected]
        active = twin.state(changes, case)
        cost = active["execution_cost"]
        units = {s: target[s] * snap["marks"][s] * PRODUCTS[s]["multiplier"] for s in SYMBOLS}
        losses = [cost - sum(units[s] * returns[s] for s in SYMBOLS) for _, returns in samples]
        expected, es = historical_losses(losses)
        outcomes = {k: (active if k == selected else twin.state(changes, other))["net_pnl"]
                    for k, other in cases.items()}
        case_losses = {k:max(0.,-v) for k,v in outcomes.items()}
        worst = max(case_losses, key=case_losses.get)
        spread = _spread(snap, changes)
        slip = round(active["price_impact"] - spread, 2) if spread is not None else (
            active["price_impact"] if snap["source"] != "NH paper REST" else None)
        execution = _execution(twin, changes, active, self.issues, self.cost_budget)
        if changes and snap["source"]=="NH paper REST" and not execution["limits"] and execution["status"]=="조회 시점 수량 이내":
            execution["sequence"] = safest_sequence(twin,changes,case)
            if not execution["sequence"]:
                execution["limits"].append("개별 체결 단계의 위험 한도")
        single_legs = {}
        if len(changes) > 1:
            for s, delta in changes.items():
                partial = twin.state({s: delta}, case)
                single_legs[s] = dict(loss=partial["loss"], margin=partial["estimated_margin"],
                                      limits=partial["broker_limits"] + partial["breaches"])
        legs = {s:dict(position_effect(snap["qty"][s],changes.get(s,0)),contract=PRODUCTS[s]["contract"]) for s in SYMBOLS}
        for s, leg in legs.items():
            if leg["delta"] and snap["source"]=="NH paper REST":
                leg["close_limit"],leg["open_limit"] = order_limits(snap.get("capacity",{}).get(s,{}),leg["delta"])
            other = "MES" if s == "MNQ" else "MNQ"
            if leg["opened"] and target[s] * target[other] < 0:
                unhedged = dict(changes)
                unhedged[s] -= leg["opened"] * (1 if leg["delta"] > 0 else -1)
                without = twin.state(unhedged,case)
                leg["offset_saving"] = round(without["loss"] - active["loss"],2)
                if leg["offset_saving"] > 0:
                    leg["purpose"] = f"{other} 보유에 대한 교차 헤지"
        return dict(id=key, qty=target, changes=changes, legs=legs, stress=active["loss"], pnl=active["net_pnl"],
                    expected=expected, es95=es, worst=case_losses[worst], worst_case=worst,
                    mdd=drawdown(paths,units,snap["equity"],cost), rally_pnl=outcomes["joint_rally"],
                    margin_change=active["margin_change"],margin_usage_pct=active["margin_usage_pct"],
                    margin=active["estimated_margin"], funds=active["available_funds"],
                    equity=active["equity"], cost=cost, fee=active["fee"], impact=active["price_impact"],
                    spread=spread, slippage=slip,
                    execution=execution, position_checks=active["position_checks"], contributions={s: active["positions"][s]["net_pnl"] for s in SYMBOLS},
                    case_losses=case_losses, single_leg_fills=single_legs)

    def available_cases(self):
        if self.twin.forecast_case:
            return dict(self.cases,forecast_loss90=self.twin.forecast_case)
        return self.cases

    def horizons(self, selected):
        if selected == "analysis" and self.fixed_horizon:
            return (self.analysis_horizon,)
        if selected == "forecast_loss90" or "minute_sigma" in self.cases.get(selected,{}):
            return (HORIZON,)
        return (*PERIODS,1440) if self.analysis_horizon==1440 else PERIODS

    def view(self, selected="analysis", horizon=None):
        choices=self.available_cases()
        supported=self.horizons(selected)
        horizon=(self.analysis_horizon if selected=="analysis" else supported[0]) if horizon is None else horizon
        if horizon not in supported:
            raise ValueError("이 충격의 산출 기간과 일치하는 비교 기간을 선택하세요.")
        cases={k:v for k,v in self.known_cases.items() if horizon in self.horizons(k)}
        if selected=="forecast_loss90" and selected in choices:
            cases[selected]=choices[selected]
        if selected not in cases:
            raise ValueError("계산할 수 있는 시장 충격을 선택하세요.")
        twin = self.twin
        samples, paths = matched_history(twin.snapshot["asof"],horizon,self.samples)
        groups, positions = _portfolios(twin, cases, self.beta)
        rows = {k: self._row(k, qty, selected, cases, samples, paths) for k, qty in positions.items()}
        hold = groups["hold"][0]
        reference = groups["full"][0] if twin.include_order else hold
        baseline = rows[reference]
        for key in groups["hedge_mes"]:
            r = rows[key]
            anchor = rows[f'p{r["qty"]["MNQ"]}_{baseline["qty"]["MES"]}']
            r["mes_effect"] = dict(without=anchor["id"], pnl_difference=round(r["pnl"]-anchor["pnl"],2),
                                   stress_saved=round(anchor["stress"]-r["stress"],2),
                                   extra_cost=round(r["cost"]-anchor["cost"],2))
        fields = ("cost", "stress", "worst", "es95") if baseline["es95"] is not None else ("cost", "stress", "worst")
        eligible = [r for r in rows.values() if not r["execution"]["limits"] and r["execution"]["status"]!="NH 재조회 필요"]
        eligible_keys = {r["id"] for r in eligible}
        frontier = []
        for row in rows.values():
            row["saved"] = round(baseline["stress"] - row["stress"], 2)
            row["saved_pct"] = round(100 * row["saved"] / baseline["stress"], 2) if baseline["stress"] else None
            row["extra_cost"] = round(row["cost"] - baseline["cost"], 2)
            row["rally_difference"] = round(row["rally_pnl"] - baseline["rally_pnl"],2)
            row["opportunity_cost"] = max(0.,-row["rally_difference"])
            row["pareto"] = row["id"] in eligible_keys and not any(dominates(v, row, fields) for v in eligible)
            if row["pareto"]:
                frontier.append(row["id"])
        frontier.sort(key=lambda key: tuple(rows[key][k] for k in fields) + (key,))
        families = []
        for name, label in FAMILIES.items():
            ids = groups[name]
            reason = None
            if not ids:
                if name in ("full", "defer", "block"):
                    reason = "비교할 신규 주문 없음"
                elif name.startswith("trim_"):
                    reason = "기존 보유 2계약 이상에서 일부 청산 가능"
                elif name == "hedge_mes":
                    reason = "요청 반영 후 교차 헤지할 MNQ 포지션 없음" if not positions[reference]["MNQ"] else "추가 MES 조정 불필요"
                elif name == "smaller":
                    reason = "2계약 이상인 신규 요청에서 수량을 나눌 수 있습니다."
                elif name == "basket":
                    reason = "두 월물을 함께 조정할 후보가 없습니다."
                else:
                    reason = "조정할 선물 보유 없음"
            elif name == "block":
                reason = "원안 제한 · " + ", ".join(baseline["execution"]["limits"]) if baseline["execution"]["limits"] else "원안의 확인된 한도 초과 없음"
            elif name == "defer":
                reason = "신규 주문을 재검토할 때까지 기존 보유 유지"
            families.append(dict(key=name, label=label, ids=ids, note=reason))
        picks = []
        for label, order in (("최소 비용", fields), ("충격 손실 최소", ("stress", "worst", "cost")),
                             ("최악 손실 최소", ("worst", "cost", "stress")),
                             ("꼬리손실 최소", ("es95", "cost", "stress"))):
            if frontier and (order[0] != "es95" or baseline["es95"] is not None):
                key = min(frontier, key=lambda k: tuple(rows[k][f] for f in order) + (k,))
                previous = next((p for p in picks if p["id"] == key), None)
                if previous:
                    previous["criteria"].append(label)
                else:
                    picks.append(dict(id=key, criteria=[label]))
        stale = twin.snapshot["source"]=="NH paper REST" and (self.issues or twin.snapshot.get("pending"))
        decision = select_hedge(rows,eligible_keys,reference,hold,twin.budget,stale)
        action="원안 주문 차단" if baseline["execution"]["limits"] else "신규 주문 보류"
        if decision["id"]==hold and twin.include_order:
            decision["action"]=action
        return dict(recommended=decision["id"],recommendation_basis=decision["criterion"],decision=decision,
                    scenario=selected, scenario_label=choices[selected]["label"], asof=twin.snapshot["asof"],
                    scenarios=[dict(key=k,label=c["label"],unavailable=c.get("unavailable"),horizons=self.horizons(k),
                                    preset=k in SCENARIOS or k=="volatility_up",moves=None if c.get("unavailable") else dict(c["instruments"])) for k,c in choices.items()],
                    moves=dict(choices[selected]["instruments"]), hold=hold, reference=reference,
                    reference_label={"none":"현재 보유","tradingview_csv":"TradingView 요청 전량","pine":"Pine 전략 요청 전량","user_input":"입력 주문 전량"}[twin.order_source],
                    order_source=twin.order_source, groups=families,
                    account_source="NH 공식 모의계좌 조회" if twin.snapshot["source"] == "NH paper REST" else "합성 계좌 · NH 보관 시세",
                    rows=rows, frontier=frontier, picks=picks, fields=list(fields), issues=list(self.issues),
                    costs_limit=self.cost_budget, loss_limit=twin.budget,margin_limit_pct=twin.snapshot.get("margin_limit_pct"),
                    position_policy=twin.snapshot.get("position_policy") or {}, history=dict(count=len(samples),path_count=len(paths),
                    first=samples[0][0] if samples else None, last=samples[-1][0] if samples else None,
                    horizon=horizon, min_es_days=MIN_ES_DAYS, tail_mass=len(samples)/20))


def select_hedge(rows, eligible, reference, hold, budget, stale_account):
    """Prefer meeting the loss limit with the least rebound sacrifice. Never force a trade."""
    base, retained = rows[reference], rows[hold]
    def abstain(reason):
        return dict(id=None, criterion="추천 보류", reason=reason, peer=None, qualifying=0)
    if stale_account:
        return abstain("계좌 잔고·미체결·시세를 같은 시점에 다시 확인해야 합니다.")
    if base["stress"] == 0:
        return abstain("기준안의 선택 충격 손실이 0달러여서 줄일 손실이 없습니다.")
    if base["es95"] is None or base["mdd"]["amount"] is None:
        return abstain("같은 시각·기간의 과거 분봉이 충분하지 않아 꼬리손실과 최대낙폭을 함께 검증할 수 없습니다.")
    qualified = []
    for key in eligible:
        r = rows[key]
        if r["saved"] <= 0 or (r["changes"] and r["execution"]["status"] == "NH 재조회 필요"):
            continue
        # Costs have already been debited in all P&L. Check both available alternatives:
        # a risky requested order alone cannot justify opening a second risky trade.
        if any(r[k] > b[k] for b in (base,retained) for k in ("stress","expected","es95","worst")):
            continue
        if any(r["mdd"]["amount"] > b["mdd"]["amount"] for b in (base,retained)):
            continue
        if r["single_leg_fills"] and all(step["limits"] for step in r["single_leg_fills"].values()):
            continue
        qualified.append(key)
    if not qualified:
        return abstain("비용·수량 한도 안에서 선택 충격 손실을 줄이면서 기존 보유와 원안의 꼬리손실·최악 손실·최대낙폭을 지키는 대안이 없습니다.")
    # A plan dominated on downside alone can retain more upside or have a smaller
    # intrawindow drawdown. Apply the expanded frontier before choosing a trade.
    axes=("cost","stress","expected","es95","worst","opportunity_cost","drawdown")
    points={k:dict(rows[k],drawdown=rows[k]["mdd"]["amount"]) for k in qualified}
    efficient=[k for k in qualified if not any(dominates(p,points[k],axes) for p in points.values())]
    within = [k for k in efficient if rows[k]["worst"] <= budget]
    if within:
        criterion = "손실한도 내 반등 기회비용 최소"
        pool = sorted(within,key=lambda k:(rows[k]["opportunity_cost"],rows[k]["cost"],rows[k]["worst"],rows[k]["es95"],k))
    else:
        criterion = "최악 손실 최소"
        pool = sorted(efficient,key=lambda k:(rows[k]["worst"],rows[k]["es95"],rows[k]["opportunity_cost"],rows[k]["cost"],k))
    key = pool[0]
    chosen=rows[key]
    if len(pool)>1:
        peer=pool[1]
    else:
        others=[k for k in eligible if k!=key and rows[k]["saved"]>0]
        peer=min(others,key=lambda k:(rows[k]["stress"],rows[k]["cost"],rows[k]["worst"],k)) if others else reference
    rival=rows[peer]
    name=order_label(rival)
    if not within:
        reason=f'적격 후보 모두에서 일부 충격이 손실 한도 {budget:,.2f} USD를 넘습니다. 이 안의 최대 손실 {chosen["worst"]:,.2f} USD가 가장 작습니다.'
    elif len(within)>1:
        forgone=rival["opportunity_cost"]-chosen["opportunity_cost"]
        if forgone>0:
            reason=f'손실 한도 {budget:,.2f} USD를 지키면서 두 지수가 반등하면 {name}보다 순손익을 {forgone:,.2f} USD 더 확보합니다.'
        elif rival["cost"]>chosen["cost"]:
            reason=f'{name}와 반등 기회비용이 같고 편도 비용은 {rival["cost"]-chosen["cost"]:,.2f} USD 적습니다.'
        else:
            reason=f'{name}와 반등 기회비용·편도 비용이 같습니다. 최대 손실은 선택안 {chosen["worst"]:,.2f}, 비교안 {rival["worst"]:,.2f} USD입니다.'
    elif rival["es95"]>retained["es95"]:
        reason=f'{name}의 과거 하위 5% 평균손실은 {rival["es95"]:,.2f} USD로 현재 보유({retained["es95"]:,.2f} USD)보다 큽니다. 선택안은 {chosen["es95"]:,.2f} USD입니다.'
    elif rival["worst"]>budget:
        reason=f'{name}의 최대 손실 {rival["worst"]:,.2f} USD는 손실 한도 {budget:,.2f} USD를 넘습니다. 선택안의 최대 손실은 {chosen["worst"]:,.2f} USD입니다.'
    else:
        reason=f'비용을 포함하면 {name}의 선택 충격 손실은 {rival["stress"]:,.2f} USD, 선택안은 {chosen["stress"]:,.2f} USD입니다. 과거 손실과 낙폭 조건까지 충족한 후보 중 이 안만 전체 충격 한도를 지킵니다.'
    return dict(id=key,criterion=criterion,reason=reason,peer=peer,qualifying=len(qualified),efficient=len(efficient))


def order_label(row):
    return " · ".join(f"{s} {'매수' if n > 0 else '매도'} {abs(n)}계약" for s,n in row["changes"].items()) or "기존 보유 유지"


def explanation(view, key, use_model, *, background=False):
    if key not in view["rows"]:
        raise ValueError("이 분석에서 생성한 후보를 선택하세요.")
    row = view["rows"][key]
    scenarios = {v["key"]: v["label"] for v in view["scenarios"]}
    effect = (f'{view["reference_label"]}와 충격 손실이 같습니다.' if not row["saved"] else
              f'{view["reference_label"]} 대비 충격 손실이 {abs(row["saved"]):,.2f} USD '
              + ("감소합니다." if row["saved"] > 0 else "증가합니다."))
    lead = f'{order_label(row)}의 충격 손실은 {row["stress"]:,.2f} USD입니다. ' + effect
    reasons = {
        "비용": f'편도 비용 {row["cost"]:,.2f} USD에는 수수료 {row["fee"]:,.2f} USD와 체결가 차이 {row["impact"]:,.2f} USD가 포함됩니다.',
        "잔여위험": f'{scenarios[row["worst_case"]]}에서 남는 손실은 {row["worst"]:,.2f} USD로, 비교한 충격 중 가장 큽니다.',
    }
    if row.get("mes_effect"):
        effect = row["mes_effect"]
        reasons["헤지효과"] = (f'MNQ {row["qty"]["MNQ"]:+d}계약을 같게 두면 MES 조정에 따른 '
                          f'순손익 차이는 {effect["pnl_difference"]:+,.2f} USD입니다.')
    if all(row["qty"].values()):
        legs = row["contributions"]
        reasons["월물별손익"] = f'이 충격에서 비용 포함 기여는 MNQ {legs["MNQ"]:+,.2f}, MES {legs["MES"]:+,.2f} USD입니다.'
    if row["es95"] is not None:
        span="종가 기준" if view["history"]["horizon"]==1440 else "같은 시각"
        reasons["과거손실"] = f'과거 {span} {view["history"]["count"]}일의 가장 불리한 5% 평균 손실은 {row["es95"]:,.2f} USD입니다.'
    reasons["보유변화"] = " ".join(s+" "+v["label"]+"." for s,v in row["legs"].items() if v["delta"]) or "기존 순포지션을 유지합니다."
    reasons["반등"] = (f'두 지수가 각각 3% 반등하는 가정의 순손익은 {row["rally_pnl"]:+,.2f} USD이며, '
                       f'기준안 대비 기회비용은 {row["opportunity_cost"]:,.2f} USD입니다.')
    decision = view["decision"]
    if decision["id"] == key:
        peer = view["rows"][decision["peer"]]
        reasons["대안선택"] = (decision["reason"] + f' 비교안({order_label(peer)})의 최악 손실은 {peer["worst"]:,.2f} USD, '
                           f'반등 시 기회비용은 {peer["opportunity_cost"]:,.2f} USD입니다.')
    if row["execution"]["limits"]:
        reasons["한도"] = "계산 한도를 초과합니다. " + ", ".join(row["execution"]["limits"]) + "."
    factor = "한도" if "한도" in reasons else "잔여위험"
    method = "엔진 근거 설명"
    reference = view["rows"][view["reference"]]
    if row["es95"] is not None:
        reasons["위험비교"] = (f'하위 5% 평균손실은 기준안 {reference["es95"]:,.2f} → 선택안 {row["es95"]:,.2f} USD, '
                           f'가정한 충격 중 최대 손실은 {reference["worst"]:,.2f} → {row["worst"]:,.2f} USD입니다.')
    if not row["changes"]:
        mechanism = "현재 보유가 그대로 남아 주문을 미루는 동안에도 그 보유의 시장 손익은 계속 발생합니다." if any(row["qty"].values()) else "두 선물의 보유와 가상 체결 수량이 모두 영입니다."
    elif not any(row["qty"].values()):
        mechanism = "전량 청산하면 이후 두 지수의 가격 변화가 이 선물계좌에 미치는 영향은 사라집니다."
    elif row.get("mes_effect"):
        delta = row["mes_effect"]["pnl_difference"]
        movement = "개선합니다" if delta>0 else "악화합니다" if delta<0 else "바꾸지 않습니다"
        mechanism = f"MNQ 수량을 같게 둔 비교에서도 MES 조정이 이 충격의 순손익을 {movement}."
    else:
        mechanism = "조정 후 남는 계약 수와 매수·매도 방향에 따라 두 지수의 가격 변화가 계좌에 반영됩니다."
    impacts = [mechanism]
    if row["saved"] > 0:
        impacts.append("선택한 시장 충격에서는 가상 주문 후의 손실이 기준안보다 작습니다.")
    elif row["saved"] < 0:
        impacts.append("선택한 시장 충격에서는 기준안을 유지하는 편이 손실이 작습니다.")
    cautions = {"잔여위험": "다른 충격에서 남는 손실은 가장 불리한 시나리오로 확인할 수 있습니다."}
    if row["worst"] > reference["worst"]:
        cautions["잔여위험"] = "충격 전체로 넓혀 보면 이 대안의 최악 손실은 기준안보다 큽니다."
    if row["cost"] > reference["cost"]:
        cautions["비용"] = "이 대안에는 기준안보다 높은 편도 거래비용이 듭니다."
    elif not row["cost"]:
        cautions["비용"] = "이 선택에는 새 주문의 수수료와 슬리피지가 들지 않습니다."
    elif not any(row["qty"].values()):
        cautions["비용"] = "선물 포지션을 모두 청산할 때도 청산 수수료와 체결가 차이만큼 비용이 남습니다."
    if row["es95"] is not None:
        cautions["과거손실"] = "과거 꼬리손실은 같은 시각의 짝지은 두 지수 수익률로 비교할 수 있습니다."
    if row["execution"]["limits"]:
        cautions["한도"] = "이 안은 현재 설정한 한도를 초과하므로 비교용으로만 볼 수 있습니다."
    narrative = impacts[0] + " " + cautions[factor]
    if use_model and guard_scenarios.available():
        # Constrain both clauses to statements warranted by this exact pair of positions.
        # Numeric evidence remains immutable and is attached after generation.
        def options(values):
            return " | ".join(json.dumps(v, ensure_ascii=False) for v in values)
        grammar = ('root ::= effect " " tradeoff\n' + "effect ::= " + options(impacts) +
                   "\ntradeoff ::= " + options(cautions.values()))
        prompt = ("<|im_start|>system\n계좌 위험관리 담당자로서 이 대안이 작동하는 이유와 비용 또는 남은 위험을 "
                  "사용자에게 한국어 두 문장으로 설명한다. 주어진 근거 안에서 가장 중요한 두 가지를 연결한다.<|im_end|>\n"
                  "<|im_start|>user\n" + lead + " " + " ".join(reasons.values()) +
                  "<|im_end|>\n<|im_start|>assistant\n")
        try:
            generated = guard_scenarios.complete(prompt, ["--grammar", grammar], 180, 3072,
                                                  background=background,wait_seconds=0 if background else 15)
            for clause in impacts:
                for name, caveat in cautions.items():
                    if generated == clause + " " + caveat:
                        factor, narrative, method = name, generated, guard_scenarios.MODEL_LABEL
        except RuntimeError:
            pass
    ordered = [factor] + [k for k in reasons if k != factor]
    return dict(text=" ".join([lead, narrative] + [reasons[k] for k in ordered]),lead=lead,
                evidence=[dict(label=k,text=reasons[k]) for k in ordered],
                method=method, factor=factor, narrative=narrative, id=key)


def comparison_text(view):
    if not view["recommended"]:
        return "추천할 대안이 없습니다. " + view["decision"]["reason"]
    if not view["picks"]:
        return "비교한 대안 가운데 현재 설정한 계산 한도를 모두 충족한 안이 없습니다."
    return " / ".join("·".join(p["criteria"]) + " 대안은 " + order_label(view["rows"][p["id"]]) +
                      f' (충격 손실 {view["rows"][p["id"]]["stress"]:,.2f}, 편도 비용 {view["rows"][p["id"]]["cost"]:,.2f} USD)'
                      for p in view["picks"]) + "."
