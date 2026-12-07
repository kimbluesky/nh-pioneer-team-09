# [제보] NH FUTURES API: 취소 접수번호가 비어도 취소 성공으로 표시하고 재시도를 막습니다
팀: team-09
환경: Python 3.13.5 / 원본 코드 오프라인 재현 (합성 데이터 사용, NH 서버 호출 없음), 2026-11-26 KST
대상: 공개 저장소 NH FUTURES API — backend/strategy/sim.py (SimBroker.cancel)

### 재현 절차
1. NH FUTURES 프로젝트의 Python 가상환경 또는 같은 라이브러리가 설치된 Python 환경에서 reproduce_R29.zip을 실행합니다. ZIP 압축 해제는 필요 없습니다.
   .\.venv\Scripts\python.exe -B reproduce_R29.zip --output R29_result.json
   (또는 py -3.12 -B reproduce_R29.zip --output R29_result.json)
2. 원본 관련 파일 1개의 SHA-256을 검사하고, 원본 함수를 이용한 대조군과 오류 재현군을 자동 실행합니다.
3. 입력 조건: 모의 계좌 주문번호 81, 매수 지정가 1계약; sender 취소 응답 id=100 또는 공백
4. 정상 대조군과 오류군의 반환값·상태 차이를 비교합니다.

### 기대 결과
취소 응답에 접수번호가 없으면 성공으로 단정하지 않고 결과 확인/주의 상태로 유지해야 합니다.
정상 대조군: 취소 응답 id=100: 취소 요청 성공/대기 상태 표시

### 실제 결과
취소 응답 id="": 성공(True)·cancel_sent=True·pending=1이고 재취소는 실패(False)
- 정상 접수번호: 취소요청을 대기 상태로 표시: 재현 확인
- 접수번호 공백도 취소 전송 성공으로 표시: 재현 확인
- 접수번호 공백 이후 재취소 시도가 차단됨: 재현 확인
원본 함수 실행 결과:
PASS R29_SOURCE_INTEGRITY: 1/1
CHECKS: 3/3
[BUG REPRODUCED] R29 취소 응답번호 공백 시 취소 성공 오인

### 근거 (재현 코드·실행 결과)
- reproduce_R29.zip: 실행용 __main__.py, 무수정 원본 소스 스냅샷, SHA-256 확인 자료
- result.json: 대조군·재현군 비교와 세부 관찰값
- test_log.txt: 패키지 생성 과정에서 실제 실행한 결과
- source_manifest.json: 검증 대상 원본 파일 크기와 해시값
- README_R29.md: 실행 설명과 재현 조건, 검증 한계
출처: nh-futures-open-api-main.zip

### 영향
실제 취소 여부를 알 수 없는 주문이 취소 요청 처리 중으로 고정되며 추가 취소 시도가 막힙니다.

### 개선 제안
취소 응답에서 접수번호를 검증하고 불확실한 결과를 별도 상태로 보존해 주문내역으로 대사하도록 개선해 주세요.

### 검증 범위
업로드된 공개 프로그램 소스를 수정하지 않고 실행한 결과입니다. HTTP·웹소켓 통신과 실계좌에서 동일한 문제가 발생했다는 증거는 아닙니다. 일부 사례는 비정상 외부 입력 또는 동시성 충돌을 통제한 검증으로, 실제 발생 빈도는 별도 확인이 필요합니다.
