# [제보] NH FUTURES API: 전날 종료한 전략의 손실로 다음 거래일의 새 전략까지 중지됩니다

팀: team-09  
환경: Windows / Python 3.12.10, 앱 시뮬레이션(paper), 2026-12-06 23:49 KST  
대상: 공개 저장소 NH FUTURES API의 계좌 일일 손실 한도 판정 (backend/strategy/service.py, 버전 c43f73934dd5)

### 재현 절차

1. NH 프로젝트 폴더에 `reproduce_R27.zip`을 두고 아래 명령을 실행합니다. 압축을 풀 필요는 없습니다.

   ```powershell
   .\.venv\Scripts\python.exe -B reproduce_R27.zip --output R27_result.json
   ```

2. 원화 일일 손실 한도를 100,000원으로 설정합니다. 11월 17일 전략이 1계약을 101에 매수하고 89에 매도합니다. 승수 10,000, 수수료 0원으로 120,000원 손실을 확정한 뒤 보유 0계약 상태에서 전략을 종료합니다.
3. 앱을 재시작하지 않고 11월 18일에 새 전략 A·B를 시작합니다. 두 전략 모두 체결 0건, 당일 손익 0원인 상태에서 원본 앱의 정기 한도 검사를 실행합니다.
4. 손실 발생일(전날·당일)과 손실 금액(120,000원·50,000원)을 바꿔 네 경우의 중지 여부를 비교합니다.

※ 2~4번은 재현 코드가 자동으로 실행합니다. 11월 17·18일은 합성 시세의 거래일입니다.

프로젝트의 Python 의존성이 설치된 환경에서 실행합니다. 현재 폴더의 원본 버전이 다르면 ZIP이 지정된 커밋을 GitHub에서 내려받습니다. 원본 준비 후 재현 시나리오는 오프라인으로 실행됩니다.

### 기대 결과

11월 18일 전체 손익은 0원이므로 새 전략 A·B는 모두 신규 진입 대기(`armed`)를 유지해야 합니다. 120,000원 손실이 검사 당일에 발생한 경우에는 두 전략 모두 중지되는 것이 정상입니다.

### 실제 결과

- 전날 120,000원 손실 → 다음 날 두 전략 모두 `armed`에서 `paused`로 바뀌고, 각각 `reason=account-loss` 이벤트가 기록됩니다. 검사일 전체 손익은 0원입니다.
- 당일 120,000원 손실 → 두 전략 모두 중지됩니다.
- 전날 50,000원 손실 / 당일 50,000원 손실 → 두 경우 모두 두 전략이 대기를 유지합니다.

### 원본 실행 결과

```text
Source verified: c43f73934dd5dec7eaa3cb65ed1f85fd0ab68061 (99 backend files)
R27 BUG REPRODUCED
  prior_day_over_limit     day_net=      0 KRW  new-A=paused, new-B=paused
  same_day_over_limit      day_net=-120000 KRW  new-A=paused, new-B=paused
  prior_day_below_limit    day_net=      0 KRW  new-A=armed, new-B=armed
  same_day_below_limit     day_net= -50000 KRW  new-A=armed, new-B=armed
```

### 근거 (재현 코드·실행 결과)

- [reproduce_R27.zip](./reproduce_R27.zip) — 재현 코드 `scenario.py`, 실행 진입점 `__main__.py`, 원본 해시 목록 `manifest.json`
- [result.json](./result.json) — 12월 6일 23:49 KST 실행 기록. 네 사례의 체결 내역, 검사일 손익, 전략 A·B의 상태 변화와 중지 사유
- [원본 코드 `RunService.account_loss()`](https://github.com/PetterChanHyuk/nh-futures-open-api/blob/c43f73934dd5dec7eaa3cb65ed1f85fd0ab68061/backend/strategy/service.py#L1037-L1082) — 실행별 손익 합산과 중지 판정
- [제보문 원문](./report.txt)

![R27 실행 결과 캡처](./R27_재현결과.png)

### 영향

전날 손실을 낸 실행이 종료된 상태로 목록에 남으면, 다음 거래일에 시작한 전략도 신규 진입 기회를 놓칠 수 있습니다.

### 개선 제안

계좌 일일 손실을 합산할 때 각 실행의 손익이 어느 거래일에 발생했는지 확인해 주세요. 당일에 종료한 실행의 손익은 그날 합계에 포함하고, 전날 종료한 실행의 손익은 다음 거래일 합계에서 제외하도록 수정 부탁드립니다.
