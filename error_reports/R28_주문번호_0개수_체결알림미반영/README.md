# [제보] NH FUTURES API: 주문번호 앞의 0 개수가 다르면 실제 체결 알림을 반영하지 못합니다
팀: team-09
환경: Python 3.13.5 / 원본 코드 오프라인 재현 (합성 데이터 사용, NH 서버 호출 없음), 2026-11-26 KST
대상: 공개 저장소 NH FUTURES API — backend/strategy/sim.py (SimBroker.on_order), backend/realtime/feeds.py (order_event)

### 재현 절차
1. NH FUTURES 프로젝트의 Python 가상환경 또는 같은 라이브러리가 설치된 Python 환경에서 reproduce_R28.zip을 실행합니다. ZIP 압축 해제는 필요 없습니다.
   .\.venv\Scripts\python.exe -B reproduce_R28.zip --output R28_result.json
   (또는 py -3.12 -B reproduce_R28.zip --output R28_result.json)
2. 원본 관련 파일 2개의 SHA-256을 검사하고, 원본 함수를 이용한 대조군과 오류 재현군을 자동 실행합니다.
3. 입력 조건: 매수 지정가 1계약의 원주문번호 81, 체결 알림 ord_no를 81/0000000081로 비교
4. 정상 대조군과 오류군의 반환값·상태 차이를 비교합니다.

### 기대 결과
선행 0만 다른 주문번호는 같은 주문으로 처리되어야 합니다.
정상 대조군: 원주문번호 81, 알림 ord_no=81: 1계약 체결 기록

### 실제 결과
원주문번호 81, 알림 ord_no=0000000081: 동일 주문인데 체결 0계약으로 남음
- 동일 문자열 주문번호: 체결 정상 기록: 재현 확인
- 0 채움 알림 번호: 체결 1계약 누락: 재현 확인
- 0 채움 알림 이후 원주문은 여전히 미체결 표시: 재현 확인
원본 함수 실행 결과:
PASS R28_SOURCE_INTEGRITY: 2/2
CHECKS: 3/3
[BUG REPRODUCED] R28 체결 알림 주문번호 0 채움 시 누락

### 근거 (재현 코드·실행 결과)
- reproduce_R28.zip: 실행용 __main__.py, 무수정 원본 소스 스냅샷, SHA-256 확인 자료
- result.json: 대조군·재현군 비교와 세부 관찰값
- test_log.txt: 패키지 생성 과정에서 실제 실행한 결과
- source_manifest.json: 검증 대상 원본 파일 크기와 해시값
- README_R28.md: 실행 설명과 재현 조건, 검증 한계
출처: nh-futures-open-api-main.zip

### 영향
실시간 체결이 전략 실행 장부에 반영되지 않아 보유 수량 및 손절/청산 판단이 실제 계좌와 어긋날 수 있습니다.

### 개선 제안
알림 주문번호와 보유 주문번호를 정규화하여 비교하고 체결 대조 테스트를 추가해 주세요.

### 검증 범위 
업로드된 공개 프로그램 소스를 수정하지 않고 실행한 결과입니다. HTTP·웹소켓 통신과 실계좌에서 동일한 문제가 발생했다는 증거는 아닙니다. 일부 사례는 비정상 외부 입력 또는 동시성 충돌을 통제한 검증으로, 실제 발생 빈도는 별도 확인이 필요합니다.
