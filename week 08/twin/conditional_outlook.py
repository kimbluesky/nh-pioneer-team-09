"""Translate economic assumptions into paired, point-in-time futures distributions."""
import json
import math
import re
from statistics import median

from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from . import event_study, exposure, shock_paths
from .intent import chat
from .shared import SYMBOLS, guard_scenarios
from .projection import archive_candle_shapes, attach_accounts, envelope, historical_paths, projected_candles


class Signal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    factor: Literal["risk", "rates", "earnings", "supply", "energy", "credit", "currency", "demand", "trade", "volatility"]
    impulse: Literal["pressure", "support", "mixed"]
    focus: Literal["market", "technology", "financials"]
    persistent: bool = False
    mechanism: str = Field(min_length=5, max_length=200)
    checkpoint: str|None = Field(default=None,max_length=160)


# The sign is an explicit economic assumption. No percentage or case date is supplied by the interpreter.
EVENT_INPUTS = {
    "us_intervention": ("risk", "pressure", "market"), "armed_conflict": ("risk", "pressure", "market"),
    "protracted_conflict": ("supply", "pressure", "market"), "ceasefire": ("risk", "support", "market"),
    "taiwan_fabs": ("supply", "pressure", "technology"), "ai_capex": ("earnings", "pressure", "technology"),
    "us_rates": ("rates", "pressure", "market"), "rate_cut": ("rates", "support", "market"),
    "yield_surge": ("rates", "pressure", "market"), "yield_drop": ("rates", "support", "market"),
    "cpi_hot": ("rates", "pressure", "market"), "cpi_cool": ("rates", "support", "market"),
    "tech_earnings": ("earnings", "pressure", "technology"), "tech_upside": ("earnings", "support", "technology"),
    "bank_stress": ("credit", "pressure", "financials"), "downturn": ("demand", "pressure", "market"),
    "manager_failure": ("credit", "pressure", "market"), "manager_contained": ("volatility", "mixed", "market"),
    "oil_supply": ("energy", "pressure", "market"), "oil_decline": ("energy", "mixed", "market"),
    "trade_policy": ("trade", "pressure", "market"), "it_outage": ("supply", "pressure", "technology"),
    "epidemic": ("demand", "pressure", "market"), "shipping": ("supply", "pressure", "market"),
    "production_cost": ("supply", "pressure", "market"), "dollar_surge": ("currency", "pressure", "technology"),
    "dollar_drop": ("currency", "support", "technology"), "vix_surge": ("volatility", "mixed", "market"),
    "volatile_tape": ("volatility", "mixed", "market"), "uncertain_news": ("volatility", "mixed", "market"),
}

# Observable conditions which would change the assumed transmission, not live observations.
CHECKS = {
    "risk": "원유 수송과 금융시장이 정상이고 확전 우려가 가라앉으면 초기 매도세가 되돌려질 수 있습니다.",
    "rates": "미 국채 2년물 금리가 발표 전 수준으로 되돌아가면 할인율을 통한 영향도 약해집니다.",
    "earnings": "다음 분기 이익 전망과 영업이익률이 같은 방향으로 움직이는지 확인해야 합니다.",
    "supply": "재고와 대체 공급으로 납기를 지킬 수 있다면 매출과 마진에 미치는 영향은 작아집니다.",
    "energy": "원유 선물과 운임이 함께 움직이는지, 기업이 원가 변화를 판매가에 반영하는지가 변수입니다.",
    "credit": "은행의 자금조달 금리와 회사채 가산금리가 안정되면 신용경색 경로가 약해집니다.",
    "currency": "환헤지와 해외 매출 비중에 따라 환율 변화가 달러 기준 이익에 미치는 효과가 달라집니다.",
    "demand": "신규 주문과 기업의 매출 전망이 함께 움직이는지 확인해야 합니다.",
    "trade": "적용 품목, 면제 범위와 기업의 가격 전가 여부에 따라 실제 이익 영향은 달라집니다.",
    "volatility": "변동성이 확대돼도 종가 방향은 엇갈릴 수 있습니다. 지수 옵션의 내재변동성과 현물 반응을 함께 봅니다.",
}
EXPRESSIONS = {
    "risk": ("예상 밖의 군사 개입이면 투자자는 불확실성을 떠안는 대가로 더 높은 수익률을 요구합니다. 첫 반응은 주가지수 선물 매도 압력으로 봅니다.",
             "충돌이 잦아들면 주식을 보유하는 대가로 요구하던 위험 프리미엄이 낮아져 지수 선물이 반등할 여지가 생깁니다."),
    "rates": ("금리가 예상보다 높게 유지되면 미래 이익에 적용하는 할인율이 올라 같은 이익에도 주식 가치가 낮아집니다.",
              "경기 악화 신호가 약하다는 조건에서는 금리 부담 완화가 미래 이익의 현재가치를 높입니다."),
    "earnings": ("매출이나 이익 전망이 낮아지면 같은 주가를 뒷받침하던 예상 이익이 줄어듭니다.",
                 "매출 증가가 이익 증가로 이어진다는 전제에서 기업의 예상 현금흐름과 지수 가치가 높아집니다."),
    "supply": ("공급이 끊기면 납품 지연과 대체 조달 비용이 겹쳐 기업의 예상 이익이 줄어듭니다.",
               "공급이 회복되면 납기 단축과 원가 절감이 기업의 이익률을 높일 수 있습니다."),
    "energy": ("에너지 비용이 오르면 운송·생산 기업의 마진이 줄고 물가 부담이 커집니다.",
               "수요가 유지된 상태에서 에너지 비용이 낮아지면 연료를 쓰는 기업의 마진이 개선됩니다."),
    "credit": ("은행의 자금조달 부담이 커지면 대출 조건이 빡빡해지고 기업 투자와 소비가 둔화될 수 있습니다.",
               "자금조달 여건이 풀리면 대출과 투자가 회복돼 기업 이익에 도움이 됩니다."),
    "currency": ("달러 강세는 미국 기업이 해외에서 벌어들인 이익의 달러 환산액을 줄일 수 있습니다.",
                 "달러 약세는 미국 기업의 해외 이익을 달러로 환산한 금액을 늘릴 수 있습니다."),
    "demand": ("소비와 발주가 줄면 기업의 예상 매출이 감소해 지수 선물에 매도 압력이 생깁니다.",
               "수요와 발주가 늘면 매출 전망이 개선돼 지수 선물에 매수세가 붙을 수 있습니다."),
    "trade": ("수입 장벽이 높아지면 조달 비용과 보복 조치 부담이 커져 기업의 이익 전망이 낮아집니다.",
              "무역 장벽이 낮아지면 수입 원가와 수출 불확실성이 줄어 기업 이익에 도움이 됩니다."),
}


def duration(question):
    return bool(re.search(r"장기화|장기간|계속(?:되|된)|고착|내내|지속(?:되|된)|prolonged|persistent", question, re.I))


# These are economic variables, not a list of admissible questions. A subject, a change
# in one of its variables and its direction can be composed independently.
VARIABLES = (
    (r"법인세(?:율)?|기업\s*세율|corporate tax", "earnings", True,
     "같은 세전이익에서도 법인세 부담이 {up} 세후이익이 {opposite}. 이익 전망이 주가에 반영되는 경로입니다.",
     "실효세율과 감면 적용 업종이 바뀌는지 봅니다. 결손 기업에는 당장 돌아오는 효과가 작습니다."),
    (r"전력\s*(?:요금|단가|비용)|전기\s*(?:요금|료)|원재료\s*(?:가격|단가|비용)|생산\s*원가|물류비|운임|연료비|인건비|조달\s*원가", "supply", True,
     "{metric} 부담이 {up} 같은 매출에서 남는 영업이익이 {opposite}. 투입 비용이 큰 기업부터 영향을 받습니다.",
     "비용 변화를 납품가에 전가했는지, 기존 장기계약이 단가를 고정하는지 확인해야 합니다."),
    (r"신규\s*수주|수주\s*잔고|수주량|(?:광고|장비|서버|서비스|제품|구독|수출)\s*매출|가입자\s*수|판매량|이용자\s*수|신규\s*주문|수출량", "earnings", False,
     "{metric} 수준이 {up} 기업이 기대하는 매출과 영업이익이 {same}. 매출 전망의 변화가 지수 구성 종목의 가격에 반영됩니다.",
     "판매 단가와 마진을 함께 확인해야 합니다. 물량 증가를 할인 판매가 이끌었다면 이익 개선은 작아집니다."),
    (r"대출\s*(?:연체율|부실률)|회사채\s*(?:가산금리|스프레드)|신용\s*스프레드|자금\s*조달\s*비용", "credit", True,
     "{metric} 수준이 {up} 신규 대출과 기업 투자 여력이 {opposite}. 대출 축소가 실물 수요로 이어지는지가 관건입니다.",
     "은행의 신규 대출과 회사채 발행 금리가 같은 방향으로 움직이는지 봅니다."),
    (r"영업\s*이익률|순이익률|영업\s*마진|순이익|잉여\s*현금\s*흐름", "earnings", False,
     "{metric} 수준이 {up} 주식을 보유해 얻을 수 있는 미래 이익의 가치가 {same}. 대형 구성 종목일수록 지수에 미치는 영향이 큽니다.",
     "일회성 손익인지, 다음 분기에도 반복될 변화인지에 따라 지수 반응의 지속기간이 달라집니다."),
)
MORE = re.compile(r"오르|오른|올리|올라|올랐|인상|늘|증가|급증|급등|상승|폭등|배로|두\s*배|높아|높이|치솟|상회|확대|raise|rise|increase|double",re.I)
LESS = re.compile(r"내리|내린|내릴|내려|인하|깎|줄|반토막|반으로|절반|떨어|낮추|낮아|삭감|감소|급감|하회|하락|없애|폐지|축소|cut|fall|drop|halve",re.I)
TECH = re.compile(r"반도체|클라우드|데이터센터|빅테크|기술주|서버|인공지능|애플|엔비디아|구글|마이크로소프트|TSMC|NVIDIA|GPU",re.I)


def business_signal(question):
    if re.search(r"예약|수주|주문|티켓|좌석",question) and re.search(r"매진|완판|동났|밀려들|대기\s*명단|적체",question):
        subject=re.search(r"([가-힣A-Za-z]+\s+)?(?:예약|수주|주문|티켓|좌석)",question)[0].strip()
        return Signal(factor="demand",impulse="support" if TECH.search(question) else "mixed",focus="technology" if TECH.search(question) else "market",
            persistent=duration(question),mechanism=subject+" 물량이 공급 여력을 채우면 공급사는 할인 폭을 줄이거나 단가를 높일 수 있습니다. 추가 매출은 실제 납품 가능한 물량에 달려 있습니다.",
            checkpoint="예약의 실제 매출 전환율과 관련 기업의 지수 비중을 봅니다. 일부 업체에 국한되면 두 지수 전체의 방향을 단정하기 어렵습니다.")
    launch=re.search(r"상용화|제품\s*출시|서비스\s*출시|신약\s*승인|양산\s*(?:시점|일정|개시)",question)
    if launch and re.search("앞당|조기|빨라|성공|허가|지연|미뤄|연기|무산|늦",question):
        sooner=not bool(re.search("지연|미뤄|연기|무산|늦",question))
        tech=bool(TECH.search(question) or re.search("컴퓨|소프트웨어|프로세서|스마트폰|로봇",question))
        cause=("유료 납품이 빨라지면 공급사의 매출 인식 시점이 앞당겨집니다. 핵심 부품의 신규 발주까지 늘어나는 상황을 기준으로 봅니다."
               if sooner else "납품 일정이 밀리면 공급사의 매출 인식도 늦어집니다. 개발비가 계속 나가는 동안 이익 전망에 부담이 생깁니다.")
        return Signal(factor="earnings",impulse="support" if sooner else "pressure",focus="technology" if tech else "market",
                      persistent=duration(question),mechanism=launch[0]+" 일정이 "+("당겨진다는 전제입니다. " if sooner else "미뤄진다는 전제입니다. ")+cause,
                      checkpoint="구매 계약과 납품 규모를 봅니다. 시험 운영에 그치거나 관련 기업의 지수 비중이 작으면 선물 가격 반응도 작을 수 있습니다.")
    if re.search("보험|재보험",question) and re.search(r"인수.{0,10}(?:중단|제한|거부)|재보험.{0,8}(?:못|불가|거절)|보험사.{0,8}철수",question):
        return Signal(factor="credit",impulse="pressure",focus="financials",persistent=duration(question),
            mechanism="보험사가 위험을 분산하기 어려워지면 신규 인수를 줄이거나 보험료를 높일 수 있습니다. 주택 담보와 거래에 필요한 보험까지 줄어들면 은행과 건설업에도 부담입니다.",
            checkpoint="다른 보험사의 인수 여력과 보험 갱신율을 봅니다. 대체 보장이 충분하면 대출과 주택 거래에 미치는 영향은 제한됩니다.")
    if re.search("비축|재고",question) and re.search("의무|확대|늘리|쌓|축적",question) and not re.search("해제|폐지|완화",question):
        commodity=re.search(r"희토류|리튬|원유|구리|천연가스|곡물|원자재|[가-힣A-Za-z]+(?=\s*비축)",question)
        name=commodity[0] if commodity else "원자재"
        tech=bool(TECH.search(question) or name in ("희토류","리튬"))
        return Signal(factor="supply",impulse="pressure",focus="technology" if tech else "market",persistent=duration(question),
            mechanism=f"{name} 비축을 늘리는 동안 구매가 앞당겨져 현물 수급이 빡빡해질 수 있습니다. 조달 단가를 판매가에 전가하기 어려운 제조사의 마진에 부담입니다.",
            checkpoint="비축 물량이 기존 재고로 충당되는지, 신규 발주와 현물 가격이 실제로 오르는지를 봅니다.")
    if re.search("임대료|사용료|이용료|구독료",question) and re.search("반값|반토막|인하|절반|급락|하락|낮추",question):
        name=re.search(r"[가-힣A-Za-z0-9]+\s*(?:임대료|사용료|이용료|구독료)",question)
        return Signal(factor="earnings",impulse="mixed",focus="technology" if TECH.search(question) else "market",persistent=duration(question),
            mechanism=(name[0] if name else "사용료")+" 인하는 서비스를 파는 기업의 단위 매출을 낮추고 구매자의 영업비용을 줄입니다. 지수 안에 양쪽 기업이 있어 방향이 엇갈릴 수 있습니다.",
            checkpoint="단가 인하분을 상쇄할 만큼 이용량이 늘었는지, 공급자와 이용 기업의 이익 전망이 어떻게 달라지는지 봅니다.")
    for pattern,factor,is_cost,template,check in VARIABLES:
        metric=re.search(pattern,question,re.I)
        if not metric:continue
        # Scope polarity to the changed variable, not a later question about whether the index rises.
        clause=re.split(r"[?？,]|(?:면|다면|경우)\s",question[metric.end():],maxsplit=1)[0][:35]
        more,less=MORE.search(clause),LESS.search(clause)
        if bool(more)==bool(less):continue
        rising=bool(more)
        focus="financials" if factor=="credit" else "technology" if TECH.search(question) else "market"
        mechanism=template.format(metric=metric[0],up="커지면" if rising else "줄어들면",
                                  same="커집니다" if rising else "줄어듭니다",opposite="줄어듭니다" if rising else "늘어납니다")
        return Signal(factor=factor,impulse="pressure" if rising==is_cost else "support",focus=focus,
                      mechanism=mechanism,checkpoint=check,persistent=duration(question))
    return None


def personal_question(question):
    return bool(re.search(r"집에서|우리\s*집|내가|내\s*친구|우리\s*고양이|우리\s*강아지",question) and
                not re.search(r"계좌|주식|선물|포지션|시장|투자|거래|기업|공장|은행|미국|산업|전국|매수|매도|헤지|전쟁",question))


def grounded_line(text,question):
    words=re.findall(r"[가-힣a-zA-Z]{2,}",question.casefold())
    named={re.sub(r"(?:들이|들의|에서|에게|으로|까지|[을를은는의이가])$","",w) for w in words
           if not re.match(r"만약|갑자기|어떻|그럼|어떤|경우|보여|된다|이라|한다|발생|미치|영향|나스닥|선물|시장|내년|모두|업체|기업",w)}
    named={w for w in named if len(w)>=2}
    for line in re.split(r"(?<=[.!?])\s|\n",text.strip()):
        if not (14<=len(line)<=190 and named):continue
        matches={w for w in named if w in line.casefold()}
        if not matches or len(named)>=3 and len(matches)<2:continue
        if not re.search(r"이익|마진|비용|소비|조달|매출|수익|공급|수요|생산|금리|신용|가격|발주|투자|거래|보험료|원가|납기",line):continue
        if not re.search(r"(?:니다|된다|한다|있다|것이다|전망이다|예상된다)[.!]?$",line):continue
        if re.search(r"\d|[%/<>{}]|퍼센트|반드시|무조건|pressure|support|mixed|영향 없음|첫 번째 경제적|사용자|질문",line):continue
        if any(word in line and word not in question for word in ("폭발","파산했다","침공했다","확정됐다")):continue
        return line
    return None


def known_signal(key, question, custom=None):
    factor, impulse, focus = EVENT_INPUTS[key]
    if key == "trade_policy" and re.search("철폐|면제|유예|인하|완화|폐지|합의|해제", question):
        impulse = "support"
    if key in ("shipping","production_cost","taiwan_fabs","it_outage") and re.search("해소|정상화|복구|재개", question):
        impulse = "support"
    if key == "oil_decline":
        if re.search("증산|공급.{0,5}증가|공급.{0,5}늘", question): impulse = "support"
        if re.search("수요.{0,5}(위축|감소)|침체", question): factor, impulse = "demand", "pressure"
    mechanism = custom or (EXPRESSIONS[factor][int(impulse == "support")] if impulse != "mixed" else
        "비용 절감과 수요 둔화가 가격을 반대 방향으로 움직일 수 있습니다. 원인을 더 특정할 때까지 방향보다 변동 범위를 넓게 봅니다." if factor == "energy" else
        "매수·매도 양쪽으로 주문이 몰릴 수 있어 방향보다 지수가 움직일 수 있는 폭에 초점을 둡니다.")
    if key in ("us_intervention","armed_conflict"):
        region = event_study.contextual_event(key,question)
        if region: mechanism = region["hypothesis"].split(" 차트에는")[0]
    if key == "ceasefire": mechanism = EXPRESSIONS["risk"][1]
    if key=="manager_failure":mechanism="운용사 파산으로 환매와 담보 처분이 늘고 신용스프레드까지 확대되는 상황을 가정합니다. 고객 수탁자산은 별도로 관리됩니다."
    if key=="manager_contained":mechanism="고객 자산이 별도 수탁된 상태에서 환매와 담보 매각이 일부 기관에 머무르는 경우를 살펴봅니다."
    if key=="taiwan_fabs":
        mechanism=("TSMC의 웨이퍼 공급이 줄면 NVIDIA 등 설계사가 납품할 수 있는 칩도 줄어듭니다. 반도체 매출 전망 하향이 나스닥100에 먼저 반영되는 상황을 가정합니다."
                   if impulse=="pressure" else "TSMC의 생산이 정상화되면 반도체 설계사의 출하 지연이 줄고 기술기업의 매출 회복이 빨라질 수 있습니다.")
    if key=="ai_capex":mechanism="클라우드 사업자가 데이터센터 투자를 미루면 GPU와 서버 발주가 줄어 장비 공급사의 예상 매출이 낮아집니다."
    if key in ("cpi_hot","cpi_cool"):
        mechanism=("예상을 웃도는 물가는 연준의 금리 인하 기대를 늦춥니다. 국채금리가 오르면 먼 미래의 이익을 할인하는 비율도 높아져 성장주 가격에 부담입니다."
                   if impulse=="pressure" else "예상보다 낮은 물가는 금리 인하 기대를 앞당길 수 있습니다. 수요 위축 신호가 약하면 낮아진 할인율이 성장주 가치에 유리합니다.")
    if key=="it_outage":
        mechanism="통신·결제망이 끊기면 그 시간 동안 처리할 수 있는 거래가 줄어듭니다. 복구 지연으로 매출을 회수하기 어려운 서비스 기업부터 영향을 받습니다."
    return Signal(factor=factor, impulse=impulse, focus=focus, mechanism=mechanism[:200],
                  persistent=duration(question) or key=="protracted_conflict")


def infer_signal(question):
    """Open vocabulary input; the model maps a novel event to an economic channel and a short, grounded thesis."""
    if personal_question(question) or not guard_scenarios.available(): return None
    schema = {"factor":(*CHECKS,"none"), "impulse":("pressure","support","mixed"), "focus":("market","technology","financials")}
    grammar = ('root ::= "{" ' + ' "," '.join(json.dumps('"'+k+'":')+' '+k for k in (*schema,"mechanism"))+' "}"\n'
               + '\n'.join(k+' ::= '+' | '.join(json.dumps(json.dumps(s)) for s in choices) for k,choices in schema.items())
               + '\nmechanism ::= "\\\"" [가-힣] [^"\\\\\\n\\r]{2,159} "\\\""')
    instructions = ("금융 리서치 담당자로서 질문 속 가정을 분석한다. mechanism은 한국어 한 문장. "
                    "factor는 risk 지정학, rates 금리, earnings 기업이익, supply 생산·물류, energy 에너지, credit 신용, "
                    "currency 환율, demand 수요, trade 무역, volatility 방향 불명, none 개인 일상. "
                    "impulse는 미국 주식에 부담이면 pressure, 도움이면 support, 양면적이면 mixed. "
                    "focus는 기술주 직접 영향이면 technology, 은행의 고유한 신용 문제만 financials, 경제 전반이면 market. "
                    "예: 법인세 인하 → earnings/support/market. 예: 철도 화물 파업 → supply/pressure/market. "
                    "사용자가 제시한 변화가 어느 기업의 수입·비용·자금조달에 어떻게 전달되는지 한 문장으로 설명한다. "
                    "사건 발생·확률·가격을 만들어내지 않는다. 영어로 번역하지 않는다.")
    try:
        raw=json.loads(guard_scenarios.complete(chat(instructions,question),["--grammar",grammar],210,3072))
        if raw.get("factor")=="none": return None
        sentence=grounded_line(raw.get("mechanism",""),question)
        if not sentence:
            wording=chat("한국어 금융 시나리오 분석. 주어진 상황을 전제로 어느 산업의 수입이나 비용이 왜 변하는지 한 문장으로 설명하세요. "
                         "조건문으로 답하고 원문에 없는 새로운 사건이나 수치는 넣지 마세요.",question)
            try:sentence=grounded_line(guard_scenarios.complete(wording,[],128,2048),question)
            except RuntimeError:pass
        if not sentence:
            impulse,factor=raw["impulse"],raw["factor"]
            sentence=(EXPRESSIONS[factor][int(impulse=="support")] if impulse!="mixed" and factor in EXPRESSIONS else
                      "영향을 받는 업종에서 비용과 수입이 서로 다르게 움직일 수 있습니다. 순효과의 방향은 열어 두고 변동 범위를 계산합니다.")
        return Signal(**dict(raw, mechanism=sentence),persistent=duration(question))
    except (RuntimeError,ValueError,TypeError,KeyError):
        return None


def bucket(samples, signal, strong=False):
    """Empirical conditions on broad returns and relative tech/broad performance, preserving paired observations."""
    if len(samples)<10: raise ValueError("두 지수의 조건부 전망에는 기준 시각 이전의 짝지은 수익률이 10개 이상 필요합니다.")
    scores=[]
    for day, pair in samples:
        a,b=pair["MNQ"],pair["MES"]
        broad=(a+b)/2
        if signal.focus=="technology" or signal.factor=="rates": score=min(a,a-b) if signal.impulse=="support" else max(a,a-b)
        elif signal.focus=="financials": score=min(b,b-a) if signal.impulse=="support" else max(b,b-a)
        else: score=broad
        if signal.impulse=="mixed": score=(abs(a)+abs(b))/2
        elif signal.impulse=="pressure": score=-score
        scores.append((day,score))
    positive=[v for _,v in scores if v>0]
    cut=median(positive) if positive and (strong or signal.impulse=="mixed") else 0
    dates=[d for d,v in scores if v>0 and v>=cut]
    if len(dates)<3: raise ValueError("질문의 시장 조건을 추정할 과거 가격 관측이 부족합니다.")
    return set(dates)


def magnitude_scales(samples,signal,strong,scales,event,cutoff):
    """Transfer relative daily shock intensity, never an event-day price path, to the intraday distribution."""
    scales=dict(scales or {s:1. for s in SYMBOLS})
    if not cutoff or signal.impulse=="mixed":return scales,None
    if event in shock_paths.EVENTS:
        records=[dict(day_ranks=c["day_ranks"],title=c["title"],url=c["source"],pair=rows[0][1:])
                 for c,rows in shock_paths.population(event,cutoff,1)]
    elif event in event_study.GROUPS:
        history=event_study.study(event,"typical",cutoff)
        records=[dict(r,pair=r["windows"][0]["pct"]) for r in history["cases"]] if history else []
    else:return scales,None
    if len(records)<2:return scales,None
    dates=bucket(samples,signal,strong)
    for i,s in enumerate(SYMBOLS):
        absolute=sorted(abs(math.log1p(p[s])) for d,p in samples if d in dates)
        # A percentile of .5 is ordinary size. One neutral observation tempers small event samples.
        rank=(sum(abs(2*r["day_ranks"][i]-1) for r in records)+.5)/(len(records)+1)
        index=(len(absolute)-1)*rank;lo=int(index)
        at_rank=absolute[lo]+(absolute[min(lo+1,len(absolute)-1)]-absolute[lo])*(index-lo)
        typical=median(absolute)
        if typical>0:scales[s]*=at_rank/typical
    up=sum(all(v>0 for v in r["pair"]) for r in records)
    down=sum(all(v<0 for v in r["pair"]) for r in records)
    return scales,dict(count=len(records),up=up,down=down,other=len(records)-up-down,
                       sources=list(dict.fromkeys((r["title"],r["url"]) for r in records)))


def center(samples, signal, strong=False, scales=None):
    chosen=bucket(samples,signal,strong)
    return {s:median(math.expm1(math.log1p(p[s])*(scales or {}).get(s,1.)) for d,p in samples
                     if signal.impulse=="mixed" or d in chosen) for s in SYMBOLS}


def minute_case(day,minute,snap,plans,budget,signal,strong=False,scales=None):
    archive=historical_paths(day,minute) if minute is not None else []
    raw={d:{s:[math.expm1(v) for v in p[s]] for s in SYMBOLS} for d,p in archive}
    dates=bucket([(d,{s:p[s][-1] for s in SYMBOLS}) for d,p in raw.items()],signal,strong)
    if scales:raw={d:{s:[math.expm1(v*scales[s]) for v in p[s]] for s in SYMBOLS} for d,p in archive}
    conditional=[p for d,p in raw.items() if d in dates]
    center_pool=list(raw.values()) if signal.impulse=="mixed" else conditional
    ref={s:[median(col) for col in zip(*(p[s] for p in center_pool))] for s in SYMBOLS}
    levels={s:[round(snap["marks"][s]*(1+v),2) for v in ref[s]] for s in SYMBOLS}
    # Preserve the full paired residual distribution around the conditional median, including adverse reversals.
    # For a two-sided volatility shock keep the high-movement paths themselves.
    pool=conditional if signal.impulse=="mixed" else list(raw.values())
    avg={s:[median(col) for col in zip(*(p[s] for p in pool))] for s in SYMBOLS}
    residuals=[{s:[v-c+m for v,c,m in zip(p[s],avg[s],ref[s])] for s in SYMBOLS} for p in pool]
    prices={s:envelope([[snap["marks"][s]*(1+v) for v in p[s]] for p in residuals]) for s in SYMBOLS}
    shapes=[(raw[d],archive_candle_shapes(d,minute)) for d in raw if signal.impulse=="mixed" or d in dates]
    case=dict(kind="conditional",minutes=list(range(len(ref["MNQ"]))),reference=levels,prices=prices,
              candles=projected_candles(snap["marks"],shapes,levels,scales or None),reference_day=None,
              matched_days=sorted(dates),samples=len(dates),available=len(raw),through=max(raw),
              range_samples=len(pool),_range_ends={d:{s:snap["marks"][s]*(1+p[s][-1]) for s in SYMBOLS}
                   for d,p in zip([key for key in raw if signal.impulse!="mixed" or key in dates],residuals)})
    return attach_accounts(case,plans,snap,budget,residuals,ref)


def index_channel(signal):
    if signal.focus=="technology":
        return "나스닥100은 대형 기술기업의 영향이 큽니다. S&P 500에는 금융·에너지 등 다른 업종의 움직임도 섞입니다."
    if signal.focus=="financials":
        return "S&P 500에는 은행주가 포함됩니다. 나스닥100에는 금융사가 없어 신용 여건과 고객 수요를 통해 간접 영향을 받습니다."
    if signal.factor=="rates":
        return "이익이 먼 미래에 집중된 성장주는 할인율 변화에 민감합니다. 나스닥100과 S&P 500의 실제 반응 차이는 두 선물의 수익률로 추정합니다."
    if signal.factor=="energy":
        return "S&P 500의 에너지 생산기업은 유가 상승의 수혜를 볼 수 있습니다. 에너지를 소비하는 업종에는 반대 효과가 작용합니다."
    return "시장 전체에 붙는 위험이어서 두 지수에 함께 반영됩니다. 반응 폭은 각 지수 선물이 보인 가격 변화로 따로 계산합니다."


def brief(signal, subject, event, samples, available, through):
    data=exposure.EVENTS.get(event,{})
    mechanism=signal.mechanism
    check=signal.checkpoint or CHECKS[signal.factor]
    if event=="ceasefire": check="협상이 깨지거나 운송 차질이 계속되면 초기 반등이 약해질 수 있습니다."
    amount=re.search(r"[+−-]?\d+(?:\.\d+)?\s*(?:%p?|퍼센트(?:포인트)?|bp)",subject or "",re.I)
    return dict(title=data.get("title") if event else subject,subject=subject,channel=index_channel(signal),
                input_amount=amount[0] if amount else None,
                mechanism=mechanism,check=check,sources=data.get("sources",[]),through=through,samples=samples,
                available=available,signal=signal.model_dump(),
                basis=(f"방향이 엇갈려 중심은 전체 {available}개 관측의 중앙값을 사용하고, 변동 범위에는 큰 움직임을 보인 {samples}개를 반영했습니다."
                       if signal.impulse=="mixed" else f"기준 시각 이전 {available}개 관측 중 가정에 맞는 {samples}개의 지수별 중앙 경로입니다."))
