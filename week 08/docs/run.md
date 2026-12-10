# 실행과 검증

## 처음 실행

[설치 명령과 실행 자료](../README.md#run)

Python 3.12를 설치한 Windows에서 `week 08` 폴더를 열고 README의 명령을 실행합니다. `python --version`으로 3.12인지 확인합니다. Windows Python 런처를 쓰는 경우 가상환경 생성 명령은 `py -3.12 -m venv .venv`입니다. 가상환경과 실행 자료를 준비할 때는 README의 명령을 위에서부터 실행합니다. 분봉, 수치 모델, 내부 모듈을 묶은 파일은 처음 한 번만 풉니다. 초기 패키지 설치에는 인터넷이 필요합니다. 설치 후에는 보관 시세와 포함된 수치 모델로 계좌 분석을 재현할 수 있습니다. `server.py --open`은 로컬 주소 `127.0.0.1`에서 계좌 현황을 엽니다.

- **리스크 분석** — `http://127.0.0.1:8709/`
- **Pine 코드와 분봉 확인** — `http://127.0.0.1:8709/studio` 또는 계좌 현황 상단의 **전략 검토 → Pine 전략 가져오기**
- **포트 변경** — `python server.py --port 8720 --open`. 아래 명령의 `python`은 `.venv\Scripts\python.exe`를 가리킵니다.

### 12월 10일 실제 발표 검산

`.\.venv\Scripts\python.exe verify_submission.py`는 저장된 BLS 지수로 전체·근원 CPI의 전년비와 전월비를 계산합니다. 선물은 같은 월물의 발표 직전 종가와 전일 기준가를 각각 사용합니다. 이어서 11월 24일 가상 계좌의 시나리오를 실행해 두 종목의 분봉, 보유 손익, 청산 비용을 검산합니다. NH 인증 없이 실행할 수 있습니다. `--check-bls`는 날짜가 고정된 BLS 발표표와 대조하며, 발표 페이지에 접속할 수 없으면 BLS 공개 API에서 네 지수 계열을 조회합니다. [검산 코드](../verify_submission.py) · [공개 자료와 비교 시세](../results/cpi-november-2026.json)

### 11월 24일 가상 계좌의 1시간 CPI 사례 재현

1. 가상 계좌를 선택하고 평가액 $25,000, MNQ 0계약, MES 매수 1계약으로 맞춥니다. 보관 거래일은 2026-11-24, 기준 시각은 뉴욕 11:01입니다. 분석 대상은 현재 보유로 둡니다.
2. **시나리오 분석**에 아래 문장을 입력합니다.

   > 만약 미국의 근원 소비자물가지수가 시장 예상치보다 0.3%p 높게 발표되고, 연준의 추가 금리 인상 가능성이 커진다면 앞으로 1시간 동안 시장은 어떻게 움직일까? 현재 내 포트폴리오에는 어떤 위험이 발생할까?

3. 전망 기간 **1시간**에서 MNQ와 MES의 종가를 각각 확인합니다. **기간별 손익**에서도 분석 기간을 **1시간**으로 맞추고 보유 유지와 기존 MES 청산을 선택합니다. 각 화면에서 기간과 계좌가 위 조건과 같은지 확인합니다. [1시간 말 수치](../results/cpi-60m.csv)
4. **단기 위험 예측**에서는 같은 시점에 이용 가능한 수치 모델의 예측 구간을 조회합니다. 이 시연의 1시간 시장 경로와 15분 위험 예측을 검산할 때는 각 파일의 종료 시각과 모델명을 확인합니다. [분봉과 가격 범위](../results/cpi-price-path.csv) · [사용한 과거 표본과 모델 입력](../results/cpi-evidence.json)

## 선택형 로컬 LLM

Qwen2.5-1.5B-Instruct의 Q4_K_M 가중치 약 1.12GB는 별도 설치합니다. 팀에서 검증한 실행 환경은 Windows x64 CPU, llama.cpp **b13042**입니다. 기존 발표용 배포본이 있다면 `portable/PineGuard-AI` 폴더를 그대로 지정해도 됩니다. 새로 설치할 때는 아래 두 공식 배포처를 사용합니다. [Qwen 가중치](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/blob/main/qwen2.5-1.5b-instruct-q4_k_m.gguf) · [llama.cpp b13042의 Windows x64 CPU 배포본](https://github.com/ggml-org/llama.cpp/releases/tag/b13042)

`llama-completion.exe` 및 배포본의 DLL과 `qwen2.5-1.5b-instruct-q4_k_m.gguf`를 한 폴더에 둡니다. 그 폴더를 아래와 같이 지정한 같은 PowerShell에서 프로그램을 시작합니다.

```powershell
$env:PINEGUARD_AI_DIR = (Resolve-Path 'D:\PineGuard-AI').Path
.\.venv\Scripts\python.exe -c "import guard_scenarios as g; print(g.available(), g.MODEL_LABEL)"
.\.venv\Scripts\python.exe server.py --open
```

`D:\PineGuard-AI`는 자신의 설치 위치로 바꿉니다. `True`는 실행파일과 가중치가 발견됐다는 뜻입니다. 배포본에서 확인한 가중치 SHA-256은 `6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e`입니다. LLM이 없을 때도 인식 가능한 사건은 규칙으로 처리합니다. 추가 설명 및 새로운 표현의 해석에는 로컬 모델이 필요합니다.

**자연어 해석 검증.** 설치한 모델로 구형 4분류 함수에 “나스닥과 에스앤피가 동시에 크게 하락하면?”을 입력했을 때, 동반 하락 대신 두 지수의 방향이 엇갈린다고 분류한 사례가 있었습니다. 이 함수의 경로는 `/api/risk-desk/guard/interpret`입니다. 계좌 화면의 시나리오 분석은 `/api/risk-desk/twin/chat`을 사용합니다. 위 CPI 사례에서 확인할 항목은 실제 선택된 방향, 두 지수의 종가와 계좌 손익입니다. [4분류 구현](../guard_scenarios.py) · [계좌 시나리오 처리](../twin/assessment.py)

## 기존 NH 프로그램의 메뉴에 연결

NH 기본 화면과 연결할 때는 원본의 `backend`, `frontend`, `submission/week06/us/broker.py`와 NH 개발 환경을 사용합니다. GitHub에 올리는 폴더는 `week 08`이고, NH 호스트가 Python 모듈을 읽는 위치는 `submission/week08`입니다. 새 NH 체크아웃에서 아래 명령으로 제출 폴더를 모듈 위치에 복사한 뒤 설치합니다. 이미 설치한 호스트에서는 해당 위치의 버전을 확인하세요.

먼저 `week 08`에서 실행 자료를 풀고, NH 프로젝트 루트에서 아래 명령을 실행합니다. [첫 실행 명령](../README.md#run) 설치기는 NH 홈과 주문표에 메뉴를 연결하므로 작업 중인 원본은 먼저 저장하세요. `--in-place`는 이미 제자리에 있는 제출 소스를 등록합니다.

```powershell
$env:NH_PROJECT = (Resolve-Path .).Path
if (!(Test-Path -LiteralPath '.\submission\week08')) {
    $moduleDir = New-Item -ItemType Directory -Path '.\submission\week08' -Force
    Get-ChildItem -LiteralPath '.\week 08' -Force |
        Where-Object { $_.Name -notin @('.venv', '__pycache__', 'pineguard-runtime.zip') } |
        Copy-Item -Destination $moduleDir.FullName -Recurse
}
$nhPython = Join-Path $env:NH_PROJECT '.venv\Scripts\python.exe'
& $nhPython -m pip install -r .\submission\week08\requirements.txt
& $nhPython .\submission\week08\native_install.py . --in-place
Push-Location frontend
npm ci
npm run build
Pop-Location
& $nhPython .\submission\week08\native_demo.py --port 8719
```

이 명령으로 NH 기본 화면의 **계좌 위험 분석**과 홈의 Pine 입력을 보관 모드로 확인할 수 있습니다. 공식 모의계좌 조회에는 원본 NH 프로그램의 **해외 모의** 인증 설정이 필요합니다. 월물은 MNQZ26·MESZ26으로 고정돼 있어 만기 후에는 그 월물의 신규 주문 검증에 사용할 수 없습니다. 공식 주문은 모의계좌를 조회한 뒤 제시된 주문의 월물·방향·수량을 확인하고 승인하는 흐름입니다. 이 제출 검증은 보관 자료와 로컬 거래소 대역으로 수행했습니다.

## 검증 명령

제출 폴더 `week 08`에서 실행합니다.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test*.py"
.\.venv\Scripts\python.exe offline_demo.py --self-test
```

첫 명령은 계좌·주문 계산, Pine 전략, 예측, 이슈, 시나리오 및 헤지의 회귀 테스트입니다. 두 번째는 실제 HTTP 서버를 열어 51일치 자료, Pine 컴파일과 차트 자산 응답을 확인한 뒤 서버를 닫습니다. NH 원본 프로젝트가 있으면 `$env:NH_PROJECT`를 해당 루트로 지정하고 다음 추가 테스트를 실행할 수 있습니다.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "nh_host_test.py"
```

추가 테스트는 로컬 WebSocket을 강제로 끊고 재접속하거나, 첫 주문이 부분체결됐을 때 다음 주문이 진행되는지 검사합니다. 12개 테스트 메서드가 여러 포지션을 각각 확인하므로 검증 기록의 시나리오 수와 다릅니다. [검증 코드](../tests/nh_host_test.py) · [검증한 13개 상황](../results/integration-faults.json)

### 단기 예측 모델 재학습

```powershell
.\.venv\Scripts\python.exe -m twin.risk_training --minutes 15 --verify
.\.venv\Scripts\python.exe -m twin.risk_training --minutes 30 --verify
.\.venv\Scripts\python.exe -m twin.risk_training --minutes 60 --verify
```

세 명령을 제출 소스에서 실행해 15·30·60분 모델, 예측 시점별 결과, 평가 지표가 각각 저장된 원본과 일치함을 확인했습니다. 보관 시세는 상품·거래일별 SHA-256을 검사하고, 두 월물의 공통 분봉 시각과 누락 여부를 검증합니다. 2년 전략 성과는 팀의 외부 실험 집계로 별도 공개합니다. [입력 명세](../data/manifest.json) · [시계열 검증 코드](../twin/risk_training.py) · [외부 성과표](../results/strategy-comparison.csv)

### 파일 구성

| 경로 | 용도 |
|---|---|
| `server.py`, `desk_routes.py`, `static/` | 독립 실행 서버·사용자 화면·TradingView Lightweight Charts |
| `native/`, `native_install.py`, `nh_paper.py` | NH 원본 UI 확장, 해외 모의계좌 REST·WebSocket 어댑터 |
| `pine_engine.py`, `examples/` | 지원 문법 파서와 직접 실행할 수 있는 Pine 예제 |
| `twin/` | 계좌 복제, 시나리오, 계량 예측, 헤지, 주문 승인, 사후 대조 |
| `data/`, `models/` | 실행에 쓰는 보관 시세·이벤트·정책과 수치 모델 |
| `results/`, `tests/` | 화면과 README의 근거, 재현 테스트 |
| `docs/images/` | README에 실린 실제 실행 화면 36장(원본 해상도, 무손실 WebP) |

제출본에서 가장 큰 파일은 수치 모델 네 개로 합계 5.38MB입니다. `risk15`는 차트에 적용할 단기 변동 폭에, `market-risk15/30/60`은 기간별 위험 분포에 쓰입니다. 분봉 102개 파일은 51거래일 × 2상품의 짝을 유지해 검산할 수 있게 담았습니다. 실행 화면 36장은 원본 픽셀을 보존해 총 3.11MB입니다. 대형 Qwen 언어모델은 선택 설치하며 계좌 인증 설정과 개인 주문 원장은 각 사용자 환경에 보관합니다.

차트는 TradingView Lightweight Charts 5.0.9를 사용합니다. 배포된 차트·React 구성요소의 라이선스는 `static/vendor`에 보존했습니다. [차트 라이선스](../static/vendor/LICENSE.txt)
