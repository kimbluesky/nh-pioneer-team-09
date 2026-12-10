"""Evidence attached to a frozen stress path. All price returns are fractions."""
from math import isclose

from .exposure import EVENTS
from .shared import SYMBOLS

CME=("CME 계약승수", "https://www.cmegroup.com/education/courses/micro-e-mini-futures/micro-e-mini-futures-products-overview")


def proof(kind, detail, references=(), asof=None):
    return dict(kind=kind, detail=detail, references=[dict(title=t,url=u) for t,u in references if u], asof=asof)


def economic_context(event):
    refs=event.get("sources") or []
    info=dict(title=event["title"], source=proof("시나리오 가정",event["hypothesis"]))
    if refs:
        info.update(factor=event["channel"], factor_proof=proof("경제적 가정 · 공식 참고자료",event["hypothesis"]+" "+event["fact"],refs))
    return info


def analysis_context(scenario,event,case,watched,forecast):
    """Only attach an economic interpretation to the scenario that produced these returns."""
    mode=scenario.price_source
    event=event if scenario.event_id or mode=="template" else None
    info=economic_context(event) if event else {}
    if watched:
        refs=[(watched["source"],watched["url"])] if watched.get("url") else []
        mixed=watched.get("analysis_mode") in ("mixed","incomplete","stale_sources")
        kind="발표 일정" if watched.get("kind")=="scheduled" else "원문 자료" if refs else "NH 일봉" if watched.get("period")=="1d" and watched["kind"]=="prevailing" else "NH 분봉"
        info=dict(title=watched["headline"],source=proof(kind,watched["title"],refs,watched.get("published")),
                  note="계좌·시세·이슈 자료의 기준 시각이 달라 과거 계좌에 대한 가정으로 표시합니다." if mixed else None,
                  news_asof=watched.get("news_cutoff"),collected_at=watched.get("collected"),
                  event_at=watched.get("observed_at") or watched.get("published"))
        language=watched.get("language") or {}
        if refs and not mixed and language.get("factor") and language["factor"]!="월물에 미치는 경로 미확인":
            method="AI 해석" if language["state"]=="model" else "원문 규칙 해석"
            text=" ".join(v for v in (language.get("main"),language["mechanism"],language["method"]) if v)
            info.update(factor=language["factor"],factor_proof=proof(method,text,refs))
        sample=watched["paths"][watched["reference"]]
        window=(watched.get("price_evidence") or {}).get("after") or {}
        direct=watched.get("price_kind")=="event" or watched.get("rule")=="공식 발표"
        info.update(basis="과거 발표 관측" if direct else "과거 가격 사례",
                    price=proof("NH 일봉" if watched.get("period")=="1d" else "NH 분봉",f'{watched["reference"]} · {watched["samples"]}개 비교 구간. '+watched["basis"],
                                asof=window.get("end") or (sample["path_start"]+900 if sample.get("path_start") else None)),
                    window=window or None)
        # A price analogue can price a scenario without establishing an event-to-price link.
        if direct and not mixed:
            info["bridge"]=proof("발표 시점 대조","같은 종류의 과거 발표와 관측 가격을 연결했습니다. 다른 동시 요인도 가격에 포함됩니다.")
        elif not mixed and not refs:
            info["bridge"]=proof("유사 구간 선정",watched["basis"])
        elif not info["note"]:
            info["note"]="일반 거래일 가격을 적용했습니다. 해당 사건 고유의 가격 효과는 미확인입니다."
        return info
    if mode=="archive" and event and case and event["basis"].get("kind")=="archive":
        b=event["basis"]
        sample=(f'{b["study"]["anchor"]["title"]} 직후 현물 등락의 순위에 가장 가까운 NH 분봉 · {b["day"]}' if b.get("study") else
                f'{b["day"]} · {b["count"]}개 거래일 중 {b["ranked_by"]} {b["percentile"]}분위 사례.')
        info.update(basis="조건에 맞는 과거 거래일",price=proof("NH 보관 분봉",sample),
                    bridge=proof("표본 선정 조건",event["rule"]+"인 과거 거래일을 선택했습니다."),
                    note="가격 조건으로 고른 거래일입니다. 그날 같은 경제 사건이 발생했는지는 확인되지 않았습니다.")
    elif mode=="conditional" and case and scenario.signal:
        info.update(title=scenario.subject,basis="조건부 시장 전망",source=proof("질문에서 설정한 전제",scenario.subject),
                    bridge=proof("시장 반응 가정",scenario.signal.mechanism),
                    price=proof("NH 분봉 계산",f'기준 시각 이전 {case["available"]}개 구간. 조건별 경로와 지수별 변동 폭을 사용했습니다.'))
    elif mode=="linked" and case:
        info.update(basis=scenario.driver+" 가격 조건과 동행 추정",price=proof("시장 민감도",
                    f'{scenario.target_minutes}분 · 이전 {case["samples"]}개 구간. 기준 지수의 조건을 고정해 상대 월물의 경로를 추정했습니다.'))
        if case.get("beta") is not None:info["price"]["detail"]+=f' 회귀 기울기 {case["beta"]:.3f}.'
    elif mode=="model" and forecast:
        moves={s:getattr(scenario,s.lower()+"_pct") for s in SYMBOLS}
        calibrated=[s for s,v in moves.items() if v and isclose(abs(v),forecast["symbols"][s]["adverse_long" if v<0 else "adverse_short"]["value"],abs_tol=1e-7)]
        if calibrated and all(s in calibrated or not v for s,v in moves.items()):
            info.update(basis="15분 조건부 변동폭",price=proof("모형 추정"," · ".join(calibrated)+
                        "의 과거 검증 불리 변동폭을 적용했습니다. 방향은 시나리오 조건입니다. 검증 종료 "+forecast["known_through"]))
    if not info.get("price"):
        info.update(basis="분석에 적용한 가격 조건",price=proof("가격 가정",f"시나리오에 지정된 {scenario.target_minutes}분 후 월물별 등락률을 적용합니다."))
        if event:info["bridge"]=proof("시나리오 가정",event["hypothesis"])
    return info


def build_graph(twin,case_key,state,context,current):
    case=twin.available_cases()[case_key]
    info=dict(context) if case_key=="analysis" else {}
    if not info and case_key in ("cpi","rates","recession"):
        info=economic_context(EVENTS[{"cpi":"cpi_hot","rates":"us_rates","recession":"downturn"}[case_key]])
        info["basis"]="고정 등락률"
        info["bridge"]=proof("스트레스 가정","선택한 시나리오의 고정 등락률을 적용합니다.")
    if not info.get("price"):
        if case.get("forecast_origin"):
            info.update(basis="15분 계좌 손실 90분위",price=proof("모형 추정",case["assumption"],asof=case["forecast_origin"]))
        elif case.get("minute_sigma") and current:
            info.update(basis=case["label"],price=proof("시장 민감도와 가정",case["assumption"],asof=current["end"]))
        else:
            info.update(basis=info.get("basis") or case["label"],price=proof("스트레스 가정","정해진 월물별 등락률과 비용 조건을 적용합니다."))
    nodes={};edges=[]
    def add(key,stage,label,**values):
        nodes[key]=dict(stage=stage,label=label,**values)
    def link(a,b,evidence,directed=True):
        edges.append(dict(start=a,end=b,evidence=evidence,directed=directed))
    snap=twin.snapshot
    asof=snap["asof"]
    add("basis","scenario",info["basis"],proof=info["price"])
    if info.get("title"):
        add("event","event",info["title"],proof=info["source"])
        parent="event"
        if info.get("factor"):
            add("factor","factor",info["factor"])
            link("event","factor",info["factor_proof"])
            parent="factor"
        if info.get("bridge"):link(parent,"basis",info["bridge"])
    add("account","account","계좌 순손익",net_pnl=state["net_pnl"],equity=state["equity"],rounding=state["rounding"])
    for s in SYMBOLS:
        p=state["positions"][s]
        add(s,"price",s,move=case["instruments"][s],base=snap["marks"][s],stressed=p["mark"])
        add("pos_"+s,"position",p["contract"],qty=p["qty"],delta=p["change"],net_pnl=p["net_pnl"],
            market_pnl=p["market_pnl"],cost=round(p["fee"]+p["price_impact"],2))
        link("basis",s,info["price"])
        if p["qty"]:
            link(s,"pos_"+s,proof("계약 손익 산식",
                 f'{p["qty"]:+d}계약 × {p["multiplier"]}달러/pt × ({p["mark"]:,.4f} − {snap["marks"][s]:,.4f}) = {p["market_pnl"]:+,.2f}달러.',[CME],asof))
        if p["change"]:
            add("trade_"+s,"order",s+" 가상 거래")
            link("trade_"+s,"pos_"+s,proof("체결 비용 가정",
                 f'수량 {p["change"]:+d}계약 · 가정 체결가 {p["fill"]:,.2f} pt · 편도 수수료 {p["fee"]:,.2f}달러 · 체결가격 차이 {p["price_impact"]:,.2f}달러.',asof=asof))
        if p["qty"] or p["change"]:
            link("pos_"+s,"account",proof("손익 합산",f'가격 손익 {p["market_pnl"]:+,.2f} − 수수료 {p["fee"]:,.2f} − 체결가격 차이 {p["price_impact"]:,.2f} = {p["net_pnl"]:+,.2f}달러.',asof=asof))
    if current and current["rho"] is not None and current["beta"] is not None:
        link("MNQ","MES",proof("통계적 동행",
             f'같은 시각의 1분 수익률 {current["n"]}개. 상관 {current["rho"]:.3f}, MES 대비 MNQ 베타 {current["beta"]:.3f}. '
             f'실현변동성 MNQ {100*current["rv"]["MNQ"]:.3f}% · MES {100*current["rv"]["MES"]:.3f}%.',asof=current["end"]),False)
    return dict(nodes=nodes,edges=edges,note=info.get("note"),account_asof=asof,price_asof=(current or {}).get("end"),
                news_asof=info.get("news_asof"),collected_at=info.get("collected_at"),event_at=info.get("event_at"),window=info.get("window"))
