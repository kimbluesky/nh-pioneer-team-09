# [제보] NH FUTURES API: 국내·해외 인증 토큰을 동시에 저장하면 한쪽 토큰이 유실됩니다
팀: team-09
환경: Python 3.13.5 / 원본 코드 오프라인 재현 (합성 데이터 사용, NH 서버 호출 없음), 2026-11-26 KST
대상: 공개 저장소 NH FUTURES API — backend/auth/token_store.py (TokenStore.put)

### 재현 절차
1. NH FUTURES 프로젝트의 Python 가상환경 또는 같은 라이브러리가 설치된 Python 환경에서 reproduce_R32.zip을 실행합니다. ZIP 압축 해제는 필요 없습니다.
   .\.venv\Scripts\python.exe -B reproduce_R32.zip --output R32_result.json
   (또는 py -3.12 -B reproduce_R32.zip --output R32_result.json)
2. 원본 관련 파일 2개의 SHA-256을 검사하고, 원본 함수를 이용한 대조군과 오류 재현군을 자동 실행합니다.
3. 입력 조건: 실제 토큰 아닌 TEST-ONLY 텍스트 사용, 임시 파일과 스레드 장벽으로 읽기 충돌 재현
4. 정상 대조군과 오류군의 반환값·상태 차이를 비교합니다.

### 기대 결과
토큰 파일을 동시에 갱신하더라도 서로 다른 시장의 인증 토큰이 모두 보존되어야 합니다.
정상 대조군: 국내·해외 토큰을 순차 put: 2개 모두 보존

### 실제 결과
두 스레드가 같은 기존 상태를 읽고 각각 put: 나중 파일 쓰기로 1개만 보존
- 순차 저장: 국내·해외 토큰 2개 유지: 재현 확인
- 동시 저장: 두 put 작업 예외 없이 종료: 재현 확인
- 동시 저장: 2개 중 한 토큰이 유실: 재현 확인
원본 함수 실행 결과:
PASS R32_SOURCE_INTEGRITY: 2/2
CHECKS: 3/3
[BUG REPRODUCED] R32 국내·해외 토큰 동시 저장 시 유실

### 근거 (재현 코드·실행 결과)
- reproduce_R32.zip: 실행용 __main__.py, 무수정 원본 소스 스냅샷, SHA-256 확인 자료
- result.json: 대조군·재현군 비교와 세부 관찰값
- source_manifest.json: 검증 대상 원본 파일 크기와 해시값
- README_R32.md: 실행 설명과 재현 조건, 검증 한계
출처: 사용자 제공 nh-futures-open-api-main.zip

### 영향
국내·해외 시세 조회가 동시에 토큰을 발급받는 과정에서 한 토큰이 저장되지 않아 후속 호출 때 불필요한 재발급이나 인증 오류가 발생할 수 있습니다.

### 개선 제안
TokenStore.put/drop의 읽기-수정-쓰기 트랜잭션을 파일 단위 잠금으로 보호하거나 동시 갱신 병합을 구현해 주세요.