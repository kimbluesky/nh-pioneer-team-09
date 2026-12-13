# [제보] NH FUTURES API: 웹소켓 화면 대기열이 가득 차면 주문 알림을 버리고 시세 메시지를 보존합니다
팀: team-09
환경: Python 3.13.5 / 원본 코드 오프라인 재현 (합성 데이터 사용, NH 서버 호출 없음), 2026-11-26 KST
대상: 공개 저장소 NH FUTURES API — backend/realtime/hub.py (Client.send)

### 재현 절차
1. NH FUTURES 프로젝트의 Python 가상환경 또는 같은 라이브러리가 설치된 Python 환경에서 reproduce_R36.zip을 실행합니다. ZIP 압축 해제는 필요 없습니다.
   .\.venv\Scripts\python.exe -B reproduce_R36.zip --output R36_result.json
   (또는 py -3.12 -B reproduce_R36.zip --output R36_result.json)
2. 원본 관련 파일 2개의 SHA-256을 검사하고, 원본 함수를 이용한 대조군과 오류 재현군을 자동 실행합니다.
3. 입력 조건: CLIENT_BACKLOG=200, 주문 알림 200건과 추가 시세 알림 1건으로 대조
4. 정상 대조군과 오류군의 반환값·상태 차이를 비교합니다.

### 기대 결과
웹소켓 화면 대기열이 가득 차도 주문·체결 알림은 저우선순위 시세 메시지 때문에 삭제되지 않아야 합니다.
정상 대조군: 화면 대기열에 주문 알림 200건: 모두 보존

### 실제 결과
주문 알림 200건 후 시세 1건 전송: 가장 오래된 주문 알림 1건 삭제
- 대조군: backlog 200개 알림 모두 보존: 재현 확인
- 오류군: 새 시세 1건으로 기존 주문 알림 1건 유실: 재현 확인
- 오류군: 최신 시세는 남고 주문 알림은 지워짐: 재현 확인
원본 함수 실행 결과:
PASS R36_SOURCE_INTEGRITY: 2/2
CHECKS: 3/3
[BUG REPRODUCED] R36 웹소켓 화면 대기열 만원 시 주문 체결 알림 삭제

### 근거 (재현 코드·실행 결과)
- reproduce_R36.zip: 실행용 __main__.py, 무수정 원본 소스 스냅샷, SHA-256 확인 자료
- result.json: 대조군·재현군 비교와 세부 관찰값
- source_manifest.json: 검증 대상 원본 파일 크기와 해시값
- README_R36.md: 실행 설명과 재현 조건, 검증 한계
출처: nh-futures-open-api-main.zip

### 영향
느린 브라우저 연결에서 주문 알림을 놓쳐 체결 상태가 화면에서 오래된 상태로 남을 수 있습니다.

### 개선 제안
queue가 가득 차면 시세 등 대체 가능한 메시지를 우선 제거하고, 주문 알림은 별도 안정적 큐 또는 재조회 필요 상태로 관리해 주세요.
