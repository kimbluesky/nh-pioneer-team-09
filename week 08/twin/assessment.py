"""Translate an open question into a reviewable scenario, never into an order."""
import json
import re
from . import dialogue
from .engine import preset, SCENARIOS
from .intent import chat, NQ, ES, UP, DOWN
from .shared import PRODUCTS,SYMBOLS,guard_scenarios
from . import exposure, event_study, conditional_outlook as outlook
from .projection import linked_move

FIELDS = {
    "task":("stress","forecast","protect","explain"),
    "event":("prices","taiwan_fabs","ai_capex","oil_supply","oil_decline","tech_earnings","tech_upside","production_cost","trade_policy",
             "rate_hike","inflation","recession","liquidity","spread","volatility","divergence",*event_study.GROUPS,"unspecified"),
    "mnq":("down","up","flat","unknown"), "mes":("down","up","flat","unknown")}


def select_response(plans, projection, issues, question="",cost_budget=None,budget=None):
    rows=plans["plans"];original=rows["full"];key=plans["selection"];reason=plans["reason"]
    prefer=None
    cash_request=bool(re.search(r"현금|(?:전량|모두|전부|전부 다)\s*(?:청산|매도|팔|정리)|다\s*팔",question))
    if cash_request:prefer=["cash"]
    elif re.search("헤지|헷지",question):prefer=["hedge"]
    elif re.search("청산|보유.{0,4}(줄|축소)",question):prefer=["trim","reduce_existing"]
    elif re.search(r"수량|몇\s*계약",question) and re.search(PROTECT,question):prefer=["adjust","half","trim"]
    elif re.search(r"(?:위험|손실|노출).{0,12}(?:줄|축소|낮|최소)|어떻게\s*대응",question):
        prefer=["hedge","trim","adjust","half","reduce_existing","cash"]
    market=projection["market"]
    def downside(k):
        return max(0.,original["before_equity"]-market["accounts"][k][-1][0]) if market else None
    def tradable(k):
        r=rows[k]
        return not r["broker_limits"] and not r.get("policy_breaches") and (cost_budget is None or r["cost"]<=cost_budget) and (k!="hedge" or plans["hedge_available"])
    def outside(k):
        return bool(rows[k]["breaches"]) or budget is not None and rows[k]["worst"]>budget
    if issues:
        return dict(key="hold",reason="계좌·시세 확인이 필요해 실행 판단을 보류합니다.",lower_loss=None,lower_improvement=None)
    requested_choice=False
    if prefer:
        choices=[k for k in prefer if k in rows and (rows[k]["changes"] or k=="cash") and tradable(k)
                 and (cash_request or rows[k]["loss"]<original["loss"])]
        if choices:
            requested_choice=True
            key=min(choices,key=lambda k:(outside(k),not rows[k]["gross"],rows[k]["loss"],rows[k]["worst"],rows[k]["cost"]))
            reason=("보유 선물을 청산하고 비용을 반영한 현금 보유 결과입니다." if cash_request
                    else "한도 충족 여부를 먼저 보고, 포지션을 남기는 방안 중 이 상황의 비용 포함 손실이 가장 작은 후보를 골랐습니다."
                    if len(prefer)>1 and rows[key]["gross"] else "요청한 대응이 같은 시장 경로에서 비용을 반영한 손실을 줄입니다.")
        else:
            reason=("현재 청산 가능 수량 또는 거래비용 한도 때문에 전량 청산할 수 없습니다." if cash_request
                    else "요청한 방식으로 비용을 포함한 손실을 줄일 수 없어 기본 검토안을 표시합니다.")
    if not tradable(key):
        permitted=[k for k,r in rows.items() if tradable(k) and r["loss"]<=original["loss"]]
        key=min(permitted,key=lambda k:(outside(k),rows[k]["worst"],rows[k]["cost"]),default="hold")
        reason="주문 가능 수량과 비용 한도 안에서 남는 손실을 비교했습니다."
    if outside(key) and not requested_choice:
        feasible=[k for k,r in rows.items() if tradable(k) and not outside(k) and r["loss"]<=original["loss"]]
        if feasible:
            key=min(feasible,key=lambda k:(not rows[k]["gross"],rows[k]["cost"],rows[k]["worst"]))
            reason="다른 후보가 한도를 넘어서, 설정한 한도를 충족하는 보유 구성을 골랐습니다."
    if outside(key):
        reason+=" 이 대응에도 계좌 한도 초과가 남습니다."
    if rows[key]["gross"]==0 and "cash" in rows and rows["cash"]["changes"]==rows[key]["changes"] and (rows[key]["changes"] or cash_request):
        key="cash"
    return dict(key=key,reason=reason,lower_loss=round(downside(key),2) if market else None,
                lower_improvement=round(downside("full")-downside(key),2) if market else None)


def portfolio_response(snap,plans,advice,exposure_data,issues,include_order,cost_budget,budget):
    key=advice["key"];rows=plans["plans"];base=rows["full"];chosen=rows[key]
    targets=[];instructions=[]
    for s in SYMBOLS:
        before,after=snap["qty"][s],chosen["qty"][s]
        change=after-before
        legs=[]
        if change:
            side="매수" if change>0 else "매도"
            close=min(abs(before),abs(change)) if before*change<0 else 0
            if close:legs.append(f"{side} {close}계약 청산")
            if abs(change)>close:legs.append(f"{side} {abs(change)-close}계약 신규")
        targets.append(dict(symbol=s,contract=PRODUCTS[s]["contract"],held=before,requested=base["qty"][s],target=after,change=change,legs=legs))
    by_symbol={h["symbol"]:h for h in targets}
    for s in chosen["order"]:
        legs=by_symbol[s]["legs"]
        if legs:instructions.append(by_symbol[s]["contract"]+" "+" 후 ".join(legs))
    if issues:
        headline="계좌 확인 후 대응 검토"
    elif not chosen["gross"]:
        headline="두 선물 청산 후 현금 보유" if any(snap["qty"].values()) else "현금 유지"
    elif not instructions:
        headline="신규 진입 보류 · 기존 보유 유지" if include_order else "현재 보유 유지"
    else:
        headline={"full":"전략 주문대로 보유","hedge":"다른 지수로 헤지","trim":"기존 보유 일부 청산","reduce_existing":"기존 보유 축소","adjust":"주문 구성 조정","half":"신규 진입 축소"}.get(key,"보유 구성 조정")
    h=exposure_data["plans"][key]["history"]
    limits=chosen["breaches"]+chosen["broker_limits"]
    if chosen["worst"]>budget:
        limits.append(f'스트레스 최대손실 {chosen["worst"]:,.2f} USD (한도 {budget:,.2f} USD)')
    return dict(key=key,status="review" if issues else "conditional",title=headline,holdings=targets,
                instructions=[] if issues else instructions,issues=issues,base_pnl=base["pnl"],pnl=chosen["pnl"],
                loss_reduction=round(base["loss"]-chosen["loss"],2),cost=chosen["cost"],cost_budget=cost_budget,
                equity=chosen["stressed_equity"],estimated_margin=chosen["margin"],residual_loss=chosen["loss"],
                worst=chosen["worst"],limits=limits,tail_loss=h["tail_loss"],
                counterexample=h["counterexample"],reason=advice["reason"],flat=not chosen["gross"])


def report_facts(report):
    from .hedging import comparison_text
    facts=[("대응 검토",comparison_text(report["hedging"])),
           ("검토 근거","동일한 가정에서 충격 손실, 최악 손실, 편도 비용과 산출 가능한 과거 ES를 비교합니다.")]
    if report["forecast"]:
        for s,values in report["forecast"]["symbols"].items():
            facts.append((s+" 향후 15분",f'실현변동성 중앙값 {values["rv"]["value"]:.3f}% · 하방 불리 폭 {values["adverse_long"]["value"]:.3f}% · 상방 불리 폭 {values["adverse_short"]["value"]:.3f}%'))
    if report["projection"]["market"]:
        lo,_,hi=report["projection"]["market"]["accounts"]["full"][-1]
        facts.append(("15분 뒤 계좌 범위",f'{lo:,.2f} ~ {hi:,.2f} USD · 모형 변동성으로 조정한 과거 경로의 10~90백분위'))
    return facts


def market_reason(sc,event,case,projection,forecast,price_source):
    base={"title":"사건을 지정하지 않은 15분 전망","channel":"직전 변동성 → 과거 경로의 폭 조정",
          "mechanism":"각 지수의 최근 분봉으로 다음 15분 변동성을 추정하고 이전 거래일의 같은 시각 가격 움직임을 그 폭에 맞춥니다.",
          "basis":f'예측 기준일 이전 {projection["samples"]}개 거래일의 시점별 중앙값과 가운데 80% 범위입니다.',
          "caveat":"두 지수가 오르거나 내릴 확률을 따로 추정한 값은 아닙니다.","sources":[]}
    if not projection["market"]:
        base.update(basis="이 시각에 검증된 기본 전망이 없습니다.",mechanism="기준 시점까지 관측한 시세만 사용할 수 있습니다.")
    elif forecast:
        base["basis"]+=f' 15분 변동성 추정치는 MNQ {forecast["symbols"]["MNQ"]["rv"]["value"]:.3f}%, MES {forecast["symbols"]["MES"]["rv"]["value"]:.3f}%입니다.'
    if case and case["kind"]=="linked":
        low,high=case["observed_range"];driver=case["driver"];other=case["other"]
        story=dict(title="한 지수의 변화가 다른 지수에 미치는 영향",channel=driver+" 가격 조건 → 두 지수의 과거 동행 관계 → "+other+" 조건부 범위",
            mechanism=f'이전 {case["samples"]}일의 같은 시각에 {driver}의 15분 수익률과 {other}의 움직임을 대조했습니다. 종점 로그수익률의 회귀 기울기는 {case["beta"]:.2f}입니다.',
            basis=f'{driver}의 15분 끝값에 맞추되 각 거래일에서 두 지수가 따로 움직였던 차이를 남겼습니다. {other}의 선은 그 경로들의 시점별 중앙값입니다.',
            caveat=f'과거 {driver}의 관측 범위는 {low:+.2f}%~{high:+.2f}%입니다. '+("이번 가정은 관측 범위 밖이라 추정 오차가 클 수 있습니다." if case["extrapolated"] else "동행 관계는 시기에 따라 달라질 수 있습니다."),sources=[])
    elif case:
        b=event["basis"]
        story=dict(title=event["title"],channel=event["channel"],mechanism=event["fact"]+" "+event["hypothesis"],
                   basis=f'같은 뉴욕 시각의 이전 {case["available"]}일 중 ‘{event["rule"]}’ 조건에 맞은 날은 {case["samples"]}일입니다. {b["ranked_by"]} 순서로 {b["percentile"]}번째 백분위인 {b["day"]}의 분별 움직임을 기준가에서 재현했습니다.',
                   caveat="가격 반응이 닮은 날을 골랐습니다. 그날 같은 뉴스가 발생했다는 뜻은 아닙니다.",sources=event["sources"])
        if event["id"] in ("us_rates","cpi_hot","downturn","oil_supply"):
            story["basis"]+=" 금리 인상·물가 상회·경기침체·원유 공급 차질 가정은 동반 하락 표본을 공유합니다."
        if b.get("study"):
            anchor=b["study"]["anchor"]
            nq,es=(round(100*v) for v in anchor["day_ranks"])
            story.update(study=b["study"],basis=f'{anchor["session"]} 현물 수익률은 직전 60거래일 기준 나스닥100 {nq}백분위, S&P 500 {es}백분위였습니다. 같은 뉴욕 시각의 NH {case["available"]}일 중 두 순위가 가장 비슷한 {b["day"]}의 분봉을 사용했습니다.',
                         caveat=f'음영은 가까운 NH {case["samples"]}일의 종가 분포입니다. 분봉은 서로 다른 날의 유사 반응을 비교한 조건부 경로입니다.')
    else:
        explanations={"wide_spread":("매수·매도 호가 격차 확대","호가 간격이 넓어지면 같은 수량을 사고팔 때 비용이 커질 수 있습니다. 가격 방향은 정해지지 않습니다."),
            "illiquidity":("얕은 호가와 체결 비용","호가에 쌓인 수량이 줄면 같은 주문도 더 불리한 가격에 나눠 체결될 수 있습니다."),
            "decoupling":("두 지수의 상대 움직임","한쪽 지수가 강하고 다른 지수가 약해지면 두 선물이 서로의 위험을 상쇄하던 정도가 달라집니다.")}
        channel,why=explanations.get(sc["scenario_type"],("가격 조건 → 두 지수선물","질문에서 정한 지수 방향을 해당 선물에 반영합니다. 동반 움직임을 별도로 지정하지 않은 단독 가격 충격에서는 다른 지수의 끝값을 기준가로 둡니다."))
        if price_source=="model":
            why="질문에 나온 지수 방향에 검증된 15분 불리 변동폭을 적용합니다. 변동폭 모델은 방향을 예측하지 않습니다."
        story=dict(title=event["title"] if event else "질문의 시장 상황",channel=event["channel"] if event else channel,
                   mechanism=(event["fact"]+" "+event["hypothesis"]) if event else why,
                   basis=("질문에서 정한 끝값" if price_source=="input" else "월물별 변동폭 모형의 조건부 끝값" if price_source=="model" else "스트레스 예시의 끝값")+
                         (f'에 이전 {projection["samples"]}일의 분별 경로를 연결했습니다.' if projection["samples"] else "만 표시합니다. 중간 경로를 추정할 표본이 부족합니다."),
                   caveat="끝값을 정한 시나리오에서는 모든 경로가 그 가격에 모입니다.",sources=event["sources"] if event else [])
    return dict(baseline=base,scenario=story)
EVENT = {"rate_hike":"rates","inflation":"cpi","recession":"recession","liquidity":"illiquidity",
         "spread":"wide_spread","volatility":"volatility","divergence":"decoupling"}
EVENT_WORDS = {"rate_hike":"금리.{0,18}(인상|올|높|뛰|상승)|긴축","inflation":"CPI|물가|인플레",
               "recession":"침체|경기.{0,5}불황","liquidity":"유동성|호가 부족","spread":"스프레드",
               "volatility":"변동성.{0,8}(확대|급등|폭등|커지|두 배)","divergence":"탈동조|상관.{0,10}붕괴|반대 방향"}
FORECAST = r"예측|앞으로|다음.{0,4}분|향후|예상\s*(범위|변동|차트)|전망"
PROTECT = r"헤지|헷지|청산|방어|대응|현금|다\s*팔|포트폴리오|수량.{0,6}(조정|줄)|위험.{0,6}줄|손실.{0,6}줄"
LIMIT_QUESTION = r"(손실|위험)\s*(한도|예산).{0,30}(넘|닿|도달|초과|확률|빈도|가능성)"
CONCEPT = r"무슨\s*(뜻|의미)|무엇이|뭐야|뭔데|비유|(?:쉽게|다시|말로)\s*설명|용어|계산식|포함|들어\s*(있|가|갔)|이미\s*반영"


def read_intent(question, history):
    grammar = ('root ::= "{" ' + ' "," '.join(json.dumps('"'+key+'":')+' '+key for key in FIELDS) + ' "}"\n'
               + "\n".join(key+" ::= "+" | ".join(json.dumps(json.dumps(v)) for v in values)
                            for key,values in FIELDS.items()))
    template = ("한국어 질문에서 원하는 도구와 명시한 지수 방향을 JSON으로 추출한다. "
                "stress=가상 시장 충격, forecast=앞으로의 전망, protect=헤지·청산 대응, explain=일반 설명/지난 답변. "
                "prices=지수 움직임. 물가가 오르는 사건은 inflation, 금리가 오르는 사건은 rate_hike. "
                "대만 반도체 공급 중단은 taiwan_fabs, AI 투자 둔화는 ai_capex. 유가 상승·하락은 oil_supply·oil_decline, 기술주 실적 실망은 tech_earnings, 관세 변화는 trade_policy. "
                "미국의 참전은 us_intervention, 다른 무력 충돌은 armed_conflict, 교전 장기화는 protracted_conflict, 종전은 ceasefire. "
                "물류 중단은 shipping, 은행 부실은 bank_stress, 전산 장애는 it_outage, 감염 확산은 epidemic. 경제 연결이 없으면 unspecified. "
                "선물 가격 움직임을 말하지 않으면 unknown, 보합이면 flat. "
                "질문에 없는 경제 사건이나 매매를 만들지 않는다.")
    prompt = chat(template,("앞선 질문: "+history[-1][0][:220]+"\n" if history else "")+"현재 질문: "+question)
    if guard_scenarios.available():
        try:
            value=json.loads(guard_scenarios.complete(prompt,["--grammar",grammar],96,4096))
            if all(value.get(k) in values for k,values in FIELDS.items()):
                return value, guard_scenarios.MODEL_LABEL
        except (RuntimeError,ValueError):
            pass
    return dict(task="explain",event="unspecified",mnq="unknown",mes="unknown"), "명시 표현 해석"


def economic_analogy(question):
    """A new event can borrow a supported economic mechanism, never a model-generated price."""
    if not guard_scenarios.available():
        return None
    prompt=chat("가상의 사건이 미국 주식시장에 영향을 줄 수 있는 전달 과정을 한국어 조건문 한 문장으로 쓴다. "
                "질문에 나온 대상과 기업 매출·생산비·공급·자금 조달 중 실제로 관련된 요인을 언급한다. "
                "사건이 일어났다고 쓰거나 숫자·확률을 예측하지 않는다. 일상적인 개인 이야기면 무관이라고만 답한다.",question)
    try:
        link=guard_scenarios.complete(prompt,[],128,2048).split("\n")[0].strip()
    except RuntimeError:
        return None
    if not 8<=len(link)<=160 or re.search(r"https?|[\d%<>]|확실|무조건|반드시|무관|발생했습니다",link):
        return None
    words=re.findall(r"[가-힣a-zA-Z]{2,}",question.casefold())
    tied=any(w[:2] in link.casefold() for w in words if not re.search(r"갑자기|상황|어떻게|경우|만약|시장이|하면|되면|무슨|있으면|어떤|만들|된다면",w))
    factor=event_study.explicit_driver(link) or event_study.lexical_driver(link)
    if not tied or not factor:
        return None
    return factor,link


def adverse_moves(forecast, quantities):
    if not forecast:return None
    return {s:(forecast["symbols"][s]["adverse_short"]["value"] if quantities[s]<0
               else -forecast["symbols"][s]["adverse_long"]["value"]) for s in SYMBOLS}


def requested_horizon(question):
    if re.search(r"(?<!\d)(?:60\s*분|1\s*시간|한\s*시간)",question):return 60
    if re.search(r"(?<!\d)(?:30\s*분|반\s*시간)",question):return 30
    if re.search(r"(?<!\d)15\s*분",question):return 15
    return None


def interpret(question, history, previous, snap, form, forecast, samples=(), terminal_samples=None,scales=None,asof_day=None,preferred_minutes=None):
    model, method = read_intent(question, history)
    def result(task, scenario=None, basis="", label=""):
        return dict(task=task,scenario=scenario,basis=basis,label=label,interpreter=method)
    context = form.scenario.model_dump()
    previous_event = (previous or context).get("event_id")
    if previous_event in event_study.GROUPS and re.search(r"비교\s*사례|사례로|사례\s*적용", question):
        prior = previous or context
        for key in event_study.GROUPS[previous_event]:
            case = event_study.archive().get(key)
            if not case:continue
            if case["session"] in question or case["event"] in question or case["title"] in question:
                try:sc=exposure.event_scenario(previous_event,prior.get("severity","severe"),samples,key)
                except ValueError as exc:return result("clarify",basis=str(exc))
                return result("stress",dict(prior,**sc),"선택한 사건의 종가와 NH 분봉",case["title"])
    if previous and re.search(r"그럼|그대로|그\s*조건|이\s*상황|더|추가로|방금",question):
        context = previous
    previous_moves = {s:previous[s.lower()+"_pct"] for s in SYMBOLS} if previous else None
    protects=bool(re.search(PROTECT,question))
    if re.search("상관|동조화|동행",question) and re.search("확률|예측|가능성|전망",question) and not re.search("한다면|하면|된다면",question):
        if not forecast or not forecast.get("correlation_change"):
            return result("clarify",basis="이 시각의 두 지수 상관 변화 확률은 검증된 추정값이 없습니다.")
        return result("forecast",context,"두 지수의 향후 15분 상관 변화","상관관계 변화 확률")
    explicit = event_study.explicit_driver(question)
    if explicit and model["event"]!=explicit:method="입력 문장과 경제 요인 대조"
    themes = list(dict.fromkeys(([explicit] if explicit else [])+exposure.theme_in(question)))
    analogy = None
    theme=themes[0] if themes else None
    event=next((k for k,v in EVENT_WORDS.items() if re.search(v,question,re.I)),None)
    inferred=model["event"]
    if not theme and inferred in exposure.THEMES and model["task"] in ("stress","protect"):
        subject,disruption=exposure.THEMES[inferred]
        if re.search(subject,question,re.I) and re.search(disruption+"|불안|병목|마비|제동|연기|차단",question,re.I):
            theme=inferred
    horizon=requested_horizon(question) or preferred_minutes
    if horizon and previous and not (theme or event or re.search(dialogue.AMOUNT,question,re.I)) and re.search(r"그럼|그러면|같은|이 상황|이어서|늘려|봐줘|보여|까지는|뒤에는",question):
        return result("stress",previous,"직전 시나리오의 기간별 가격 경로","같은 시나리오의 후속 가격")
    remaining=re.sub(r"(?<!\d)(?:15\s*분|30\s*분|60\s*분|1\s*시간|한\s*시간|반\s*시간)", "", question)
    if re.search(r"\d+\s*(시간|일\s*(후|뒤|동안)|주일)|내일|다음\s*(주|달)|\d+\s*분\s*(후|뒤|동안|간)",remaining) and not re.search(r"과거|유사|그날",question):
        return result("clarify",basis="분봉은 15분·30분·60분을 지원합니다. 그보다 긴 기간은 일·주·개월·년으로 입력하세요.")
    asset=re.search(dialogue.ASSET,question,re.I)
    business=outlook.business_signal(question)
    economic_amount=bool(business or event or theme or re.search(r"세율|법인세|관세|보험료|임대료|매출|판매량|가동률|이익|요금|임금|원가|비용|발주|수요|수급|생산량|실업률|수출|보조금",question))
    price_text=question[asset.start():] if economic_amount and asset and re.search(dialogue.AMOUNT,question[:asset.start()],re.I) else question
    # A percentage attached to a company's business variable is not an index return.
    price_text=re.sub(r"((?:매출|판매량|가동률|이익률?|세율|법인세|관세|보험료|임대료|요금|임금|원가|비용|발주|수요|생산량|실업률|수출|보조금|공급)(?:[이가은는을를]|이익)?\s*)([+−-]?\d+(?:\.\d+)?\s*(?:%|퍼센트|프로))",r"\1",price_text)
    moves, problem=dialogue.price_moves(price_text,snap["marks"],previous_moves if context is previous else None)
    if not asset and economic_amount:problem=""
    if (context.get("price_source")=="monitor" and moves is None and not problem and not (event or theme)
            and (protects or re.search("근거|왜|이유|어떤 경로",question))):
        return result("protect" if protects else "stress",context,"선택한 시장 이슈의 동일 경로","감지한 이슈 분석")
    assets=list(re.finditer(dialogue.ASSET,price_text,re.I))
    single=assets[0].lastgroup if len(assets)==1 and assets[0].lastgroup in SYMBOLS else None
    if moves is None and len(assets)==2 and assets[0].lastgroup in SYMBOLS and assets[1].lastgroup in SYMBOLS and assets[0].lastgroup!=assets[1].lastgroup:
        tail=price_text[assets[1].end():]
        if not re.search(dialogue.AMOUNT+"|"+UP+"|"+DOWN+"|보합|그대로|갈 때|반대",tail,re.I):
            moves,problem=dialogue.price_moves(price_text[:assets[1].start()],snap["marks"],None)
            single=assets[0].lastgroup
    infer_other=single and not re.search(r"(?:나스닥(?:100)?|MNQ|S\s*&\s*P\s*(?:500)?|MES|에스앤피|기술주)\s*(?:만|단독)|(?:그대로|보합|제자리)|(?:혼자|만큼 더)",price_text,re.I)
    explicit_target=bool(moves is not None and horizon in (30,60))
    def pair_scenario(values,code):
        effect=linked_move(terminal_samples if terminal_samples is not None and explicit_target else samples,single,values[single])
        if not -50<=effect["change_pct"]<=50:raise ValueError("이 가정은 다른 선물의 검증 가능한 가격 범위를 벗어납니다.")
        values={**values,effect["other"]:effect["change_pct"]}
        return dict(code=code,mnq_pct=values["MNQ"],mes_pct=values["MES"],driver=single,price_source="linked",ticks=1,margin_factor=1,target_minutes=horizon if explicit_target else 15)
    if not theme:
        if re.search(r"금리.{0,12}(인하|내리|내려|낮|내린|하락)",question,re.I):theme="rate_cut"
        elif re.search(r"(?:물가|CPI).{0,14}(낮|하락|둔화|하회|내려)|(?:낮은|둔화된|하회한)\s*(?:미국\s*)?(?:물가|CPI)",question,re.I):theme="cpi_cool"
        else:theme={"rate_hike":"us_rates","inflation":"cpi_hot","recession":"downturn"}.get(event)
    if event=="volatility" and re.search("하면|한다면|되면|장세|상황|급변하면",question):theme="volatile_tape"
    condition_text=re.sub(r"^\s*(?:그러면|그렇다면|그럼)[,\s]*","",question)
    hypothetical=re.search(r"(?:다면|라면|[가-힣]면)(?:요|서)?(?:\s|[?？!.,]|$)|[가-힣]을\s*때|할\s*경우|가정|what if|suppose|\bif\b",condition_text,re.I)
    if re.search(r"무슨\s*(뜻|의미)|비유|용어",question) or (
            re.search(CONCEPT,question) and not moves and not hypothetical and not re.search(r"어떻게\s*(줄|대응)",question)):
        return result("explain")
    if moves is not None:
        code="decoupling" if moves["MNQ"]*moves["MES"]<0 else "joint_decline"
        if infer_other and (not previous or context is not previous or previous.get("driver")==single):
            try:linked=pair_scenario(moves,code)
            except ValueError as exc:return result("clarify",basis=str(exc))
            return result("protect" if protects else "stress",linked,"이전 두 지수의 동행 관계","한 지수의 조건부 시장 전망")
        sc=dict(context,target_minutes=horizon or 15,code=code,mnq_pct=moves["MNQ"],mes_pct=moves["MES"],price_source="input",event_id=theme or ("us_rates" if event=="rate_hike" else
                context.get("event_id") if previous and context is previous else None))
        sc.pop("driver",None)
        return result("protect" if protects else "stress",sc,"질문에 명시한 가격 변화","질문의 가격 조건")
    continuation = (previous or context.get("event_id")) and re.search(r"방금|아까|[그이]\s*(상황|사건|충격|조건)|(?:그럼|그러면|그렇다면).{0,6}(헤지|청산)",question)
    signal=business if not continuation else None
    if outlook.personal_question(question) and hypothetical:
        return result("clarify",basis="이 개인적 행동에서 두 미국 주가지수로 이어지는 시장 영향을 식별할 수 없습니다.")
    market_query=hypothetical or re.search(r"전망|증시에|선물에|시장에|주가에|나스닥에|영향|여파|발표|사태|파업|타결|급증|악화|호조|부진|철폐|폐쇄|[가-힣]을\s*경우|[가-힣]을\s*때",question)
    new_subject=(not re.search(r"내\s*계좌|손익|근거|헤지|청산|설명|이유|포지션|손실|변동성|보여\s*줘|가격\s*범위|기본\s*전망|시장\s*전망",question)
                 and not previous and len(re.findall(r"[가-힣A-Za-z]{2,}",condition_text))>=2)
    market_query=market_query or model["task"]=="stress" and not asset or new_subject and not asset
    if not (signal or theme or event or continuation or problem) and (not protects or hypothetical) and market_query and (not asset or not re.search(UP+"|"+DOWN,price_text)) and not re.search(r"(?:헤지|청산|매수|매도)(?:하면|한다면)|예측\s*(?:확률|구간)|변동성.{0,8}예측|손실.{0,3}한도|^(?:시장|가격|나스닥|S&P|MNQ|MES)?\s*(?:전망|예측)[? ]*$",question,re.I):
        factor = event_study.lexical_driver(question)
        if factor:
            theme=factor
        elif len(samples)>=10:
            signal=outlook.infer_signal(question)
            if not signal:
                matched=economic_analogy(question)
                if matched:theme,analogy=matched
            if signal or analogy:method=guard_scenarios.MODEL_LABEL+" · 경제 영향 해석"
        if not (signal or theme) and hypothetical:
            return result("clarify",basis="이 질문에서 미국 상장기업의 매출·비용·금리로 이어지는 변화를 식별하지 못했습니다.")
    if problem and (not (event or theme or signal) or asset and re.search(dialogue.AMOUNT,price_text[price_text.find(asset[0])+len(asset[0]):],re.I)):
        return result("clarify",basis=problem)
    if theme or signal:
        signal=signal or outlook.known_signal(theme,question,analogy)
        additional=(theme if business and theme and outlook.EVENT_INPUTS.get(theme,(None,))[0]!=business.factor else themes[1] if len(themes)>1 else None)
        if additional:
            other=outlook.known_signal(additional,question)
            if other.impulse!=signal.impulse:
                wording=signal.mechanism.split(". ")[0].rstrip(".")+". "+other.mechanism.split(". ")[0].rstrip(".")+"."
                signal=signal.model_copy(update={"impulse":"mixed","mechanism":wording[:200]})
        level="severe" if re.search(r"극심|극단|최악|전면전|폭등|폭락|두\s*배|반토막|severe|collapse",question,re.I) else "typical"
        try:
            scales,_=outlook.magnitude_scales(samples,signal,level=="severe",scales,theme,asof_day)
            moves=outlook.center(samples,signal,level=="severe",scales)
        except ValueError as exc:return result("clarify",basis=str(exc))
        p=preset(exposure.EVENTS[theme]["code"] if theme else "joint_decline")
        sc=dict(code=p["scenario_type"],mnq_pct=100*moves["MNQ"],mes_pct=100*moves["MES"],
                ticks=p["slippage_ticks"],margin_factor=p["margin_factor"],event_id=theme,subject=question[:500],
                severity=level,price_source="conditional",signal=signal.model_dump())
        if analogy:sc["analogy"]=analogy
        if len(themes)>1:sc["secondary_event"]=themes[1]
        return result("protect" if protects else "stress",sc,"경제적 전제와 NH 선물의 조건부 가격 분포",exposure.EVENTS[theme]["title"] if theme else question[:100])
    active_event=previous or (context if context.get("event_id") else None)
    if active_event and active_event.get("event_id") and not event and not re.search(UP+"|"+DOWN,question) and (protects or re.search("전파|영향 경로|간접 위험|어떤 경로|어디서 손실",question)):
        return result("protect" if protects else "stress",active_event,"직전 사건의 가격·비용 가정",exposure.EVENTS[active_event["event_id"]]["title"])
    if previous and not event and not moves and re.search("왜|이유|근거|어떤 경로|어째서",question):
        return result("stress",previous,"직전 시장 시나리오의 산출 근거","시장 경로 근거")
    asks_volatility=bool(re.search(r"변동성.{0,22}(확률|가능성|예측|예상|전망|얼마|어느\s*정도)|(?:예상|예측).{0,5}변동성",question))
    if event=="volatility" and asks_volatility and not re.search(r"하면|한다면|되면|할\s*때",question):
        event=None
    if protects and previous and not event and not re.search(UP+"|"+DOWN,question):
        return result("protect",previous,"직전 분석과 같은 가격·비용 가정","직전 시나리오의 대응")
    limit_question=bool(re.search(LIMIT_QUESTION,question))
    if limit_question and previous and context is previous and not event:
        return result("stress",previous,"직전 분석과 같은 가격·비용 가정","직전 시나리오의 손실 한도")
    if not event and not (asks_volatility or limit_question) and model["event"] in EVENT and model["task"]=="stress":
        event=model["event"]
    if event:
        item=preset(EVENT[event])
        sc=dict(code=item["scenario_type"],mnq_pct=100*item["instruments"]["MNQ"],mes_pct=100*item["instruments"]["MES"],
                ticks=item["slippage_ticks"],margin_factor=item["margin_factor"],price_source="template")
        if event=="rate_hike":sc.update(event_id="us_rates",price_source="template")
        return result("protect" if protects else "stress",sc,"사건별 스트레스 가정 · 사건 발생 확률과 지수 반응은 미추정",item["label"])
    forecast_request = asks_volatility or bool(re.search(FORECAST+"|"+LIMIT_QUESTION,question)) or bool(horizon and re.search("어떻게|어때|범위|보여",question))
    directional = not asks_volatility and bool(re.search(UP+"|"+DOWN+"|빠지|무너지|주저앉|곤두박질|치솟",question))
    if not (protects or forecast_request or directional or model["task"] in ("stress","protect","forecast")
            or re.search(r"계좌.{0,12}(위험|취약)|가장\s*위험",question)):
        return result("explain")
    # Market directions belong to the question, never to the side of a user's position.
    moves=adverse_moves(forecast,dict.fromkeys(SYMBOLS,1))
    if moves is None:
        return result("clarify",basis="이 시각에는 검증된 15분 전망이 없습니다. 예측 이력이 있는 보관 거래일을 선택하세요.")
    if directional or model["task"]=="stress":
        matches=list(re.finditer(dialogue.ASSET,question,re.I))
        for i,m in enumerate(matches):
            clause=question[m.end():matches[i+1].start() if i+1<len(matches) else None]
            strength=model["mnq" if m.lastgroup=="both" else m.lastgroup.lower()]
            if re.search(r"보합|그대로|제자리",clause):strength="flat"
            elif re.search(DOWN+"|빠지|무너지|주저앉|곤두박질",clause):strength="down"
            elif re.search(UP+"|치솟",clause):strength="up"
            for s in SYMBOLS if m.lastgroup=="both" else (m.lastgroup,):
                if strength=="flat":moves[s]=0.
                elif strength in ("up","down"):
                    key="adverse_short" if strength=="up" else "adverse_long"
                    moves[s]=forecast["symbols"][s][key]["value"]*(1 if strength=="up" else -1)
            if len(matches)==1 and m.lastgroup!="both":
                moves[next(s for s in SYMBOLS if s!=m.lastgroup)]=0.
        if single and re.search(r"(?:나스닥(?:100)?|MNQ|S\s*&\s*P\s*(?:500)?|MES|에스앤피|기술주)\s*(?:만|단독)",price_text,re.I):
            moves[next(s for s in SYMBOLS if s!=single)]=0.
        if not matches and directional:
            return result("clarify",basis="어떤 월물이 움직이는 상황인가요? 나스닥, S&P 또는 두 지수를 지정해 주세요.")
    sc=dict(code="joint_decline",mnq_pct=moves["MNQ"],mes_pct=moves["MES"],ticks=1,margin_factor=1,price_source="model")
    if directional and infer_other:
        try:sc=pair_scenario(moves,"joint_decline")
        except ValueError as exc:return result("clarify",basis=str(exc))
    task="protect" if protects or model["task"]=="protect" and not (asks_volatility or limit_question) else "stress" if directional else "forecast"
    return result(task,sc,
                  "15분 모형의 월물별 불리 변동 90% 분위수 · 동시 발생 확률 미산정","모델 기반 변동폭")
