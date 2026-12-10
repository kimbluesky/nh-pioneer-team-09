# [제보] NH FUTURES API: 원주문과 자기 주문번호의 0 채움이 다르면 신규 주문에 가짜 원주문이 붙습니다
팀: team-09
환경: Python 3.13.5 / 원본 코드 오프라인 재현 (합성 데이터 사용, NH 서버 호출 없음), 2026-11-26 KST
대상: 공개 저장소 NH FUTURES API — backend/orders.py (original_no), backend/realtime/feeds.py (order_event)

### 재현 절차
1. NH FUTURES 프로젝트의 Python 가상환경 또는 같은 라이브러리가 설치된 Python 환경에서 reproduce_R34.zip을 실행합니다. ZIP 압축 해제는 필요 없습니다.
   .\.venv\Scripts\python.exe -B reproduce_R34.zip --output R34_result.json
   (또는 py -3.12 -B reproduce_R34.zip --output R34_result.json)
2. 원본 관련 파일 2개의 SHA-256을 검사하고, 원본 함수를 이용한 대조군과 오류 재현군을 자동 실행합니다.
3. 입력 조건: 동일 주문번호의 0 채움 표기 조합 3가지로 실시간 알림 변환 결과 비교
4. 정상 대조군과 오류군의 반환값·상태 차이를 비교합니다.

### 기대 결과
숫자로 같은 원주문번호/자기 주문번호는 신규 주문의 자기 참조로 보고 원주문이 없다고 처리해야 합니다.
정상 대조군: ord_no=81, org_ord_no=81 또는 둘 다 0000000081 → 원주문 없음

### 실제 결과
ord_no=81, org_ord_no=0000000081 → 원주문 0000000081가 있다고 표시
- 번호 동일: 원주문 없는 신규 주문으로 인식: 재현 확인
- 둘 다 0 채움: 원주문 없는 신규 주문으로 인식: 재현 확인
- 한쪽만 0 채움: 가짜 원주문번호가 붙음: 재현 확인
원본 함수 실행 결과
PASS R34_SOURCE_INTEGRITY: 2/2
CHECKS: 3/3
[BUG REPRODUCED] R34 신규 주문의 자기 주문번호를 원주문으로 오인

### 근거 (재현 코드·실행 결과):
- reproduce_R34.zip: 실행용 __main__.py, 무수정 원본 소스 스냅샷, SHA-256 확인 자료
- result.json: 대조군·재현군 비교와 세부 관찰값
- source_manifest.json: 검증 대상 원본 파일 크기와 해시값
- README_R34.md: 실행 설명과 재현 조건, 검증 한계
출처: nh-futures-open-api-main.zip

### 영향
원주문 번호가 없는 신규 주문이 정정·취소의 연계 주문처럼 표시될 수 있습니다.

### 개선 제안
orders.original_no()에서 0 채움 차이를 제거한 정규화 비교를 사용하도록 수정해 주세요.
