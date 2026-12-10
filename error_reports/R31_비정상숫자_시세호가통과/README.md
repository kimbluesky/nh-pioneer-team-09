# [제보] NH FUTURES API: 비정상 숫자 NaN·Infinity가 시세·호가 값으로 통과합니다
팀: team-09
환경: Python 3.13.5 / 원본 코드 오프라인 재현 (합성 데이터 사용, NH 서버 호출 없음), 2026-11-26 KST
대상: 공개 저장소 NH FUTURES API — backend/market_values.py (number, ladder)

### 재현 절차
1. NH FUTURES 프로젝트의 Python 가상환경 또는 같은 라이브러리가 설치된 Python 환경에서 reproduce_R31.zip을 실행합니다. ZIP 압축 해제는 필요 없습니다.
   .\.venv\Scripts\python.exe -B reproduce_R31.zip --output R31_result.json
   (또는 py -3.12 -B reproduce_R31.zip --output R31_result.json)
2. 원본 관련 파일 1개의 SHA-256을 검사하고, 원본 함수를 이용한 대조군과 오류 재현군을 자동 실행합니다.
3. 입력 조건: 숫자 문자열 123.45, 임의 문자열 abc, NaN, Infinity 및 호가 배열 검증
4. 정상 대조군과 오류군의 반환값·상태 차이를 비교합니다.

### 기대 결과
유한하지 않은 숫자는 유효 가격이 아니므로 None 또는 해당 호가 단계 제외로 처리해야 합니다.
정상 대조군: 123.45 → 123.45, abc → None

### 실제 결과
NaN·Infinity → float 비유한수로 반환, NaN 호가가 ladder에 남아 표준 JSON 직렬화 오류
- 정상 숫자 123.45: 재현 확인
- 일반 문자 입력 거절: 재현 확인
- NaN 문자열이 숫자 필터를 통과: 재현 확인
- Infinity 문자열이 숫자 필터를 통과: 재현 확인
- NaN 매도호가가 ladder에 잔류: 재현 확인
- 정상 JSON 직렬화가 비정상 숫자로 실패: 재현 확인
원본 함수 실행 결과:
PASS R31_SOURCE_INTEGRITY: 1/1
CHECKS: 6/6
[BUG REPRODUCED] R31 NaN/Infinity 호가값 통과

### 근거 (재현 코드·실행 결과)
- reproduce_R31.zip: 실행용 __main__.py, 무수정 원본 소스 스냅샷, SHA-256 확인 자료
- result.json: 대조군·재현군 비교와 세부 관찰값
- source_manifest.json: 검증 대상 원본 파일 크기와 해시값
- README_R31.md: 실행 설명과 재현 조건, 검증 한계
출처: nh-futures-open-api-main.zip

### 영향
비유한 호가 값이 화면 데이터로 전달되어 직렬화에 실패하거나 지표·호가 비교 로직을 오염시킬 수 있습니다.

### 개선 제안
number()에서 float() 후 math.isfinite(value)를 검사하고 비유한수는 None 처리해 주세요.