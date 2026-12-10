# [제보] NH FUTURES API: 누적 체결 수량이 주문 수량보다 커도 초과 체결이 그대로 장부에 기록됩니다
팀: team-09
환경: Python 3.13.5 / 원본 코드 오프라인 재현 (합성 데이터 사용, NH 서버 호출 없음), 2026-11-26 KST
대상: 공개 저장소 NH FUTURES API — backend/strategy/sim.py (SimBroker.on_order)

### 재현 절차
1. NH FUTURES 프로젝트의 Python 가상환경 또는 같은 라이브러리가 설치된 Python 환경에서 reproduce_R35.zip을 실행합니다. ZIP 압축 해제는 필요 없습니다.
   .\.venv\Scripts\python.exe -B reproduce_R35.zip --output R35_result.json
   (또는 py -3.12 -B reproduce_R35.zip --output R35_result.json)
2. 원본 관련 파일 1개의 SHA-256을 검사하고, 원본 함수를 이용한 대조군과 오류 재현군을 자동 실행합니다.
3. 입력 조건: 매수 지정가 2계약 주문의 누적 체결 2와 3인 합성 알림 비교
4. 정상 대조군과 오류군의 반환값·상태 차이를 비교합니다.

### 기대 결과
주문 수량을 초과하는 누적 체결 알림은 무결성 이상으로 처리하고 초과량을 체결 장부에 그대로 반영하지 않아야 합니다.
정상 대조군: 매수 2계약 주문, 누적 체결 2계약 알림 → 2계약 기록

### 실제 결과
매수 2계약 주문, 누적 체결 3계약 알림 → 체결 3계약·잔량 0·정상 종료 표시
- 정상 누적 체결 2: 주문 2까지 기록: 재현 확인
- 과대 누적 체결 3: 주문 2를 초과 기록: 재현 확인
- 과대 체결인데 잔량 0으로 종료되어 이상 감지 불가: 재현 확인
원본 함수 실행 결과:
PASS R35_SOURCE_INTEGRITY: 1/1
CHECKS: 3/3
[BUG REPRODUCED] R35 계좌 누적 체결량 주문수량 초과 기록

### 근거 (재현 코드·실행 결과)
- reproduce_R35.zip: 실행용 __main__.py, 무수정 원본 소스 스냅샷, SHA-256 확인 자료
- result.json: 대조군·재현군 비교와 세부 관찰값
- source_manifest.json: 검증 대상 원본 파일 크기와 해시값
- README_R35.md: 실행 설명과 재현 조건, 검증 한계
출처: nh-futures-open-api-main.zip

### 영향
중복 또는 비정상 계좌 알림이 발생하면 주문량을 초과하는 포지션 변화가 기록되어 전략 손익과 위험관리가 왜곡될 수 있습니다.

### 개선 제안
on_order()에서 누적 체결량을 order.quantity와 검증하고 초과 시 경고/대사를 요구하도록 수정해 주세요.