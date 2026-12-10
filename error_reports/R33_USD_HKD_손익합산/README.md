# [제보] NH FUTURES API: 전략 목록 수익 계산에서 USD와 HKD 손익이 그대로 합산됩니다
팀: team-09
환경: Python 3.13.5 / 원본 코드 오프라인 재현 (합성 데이터 사용, NH 서버 호출 없음), 2026-11-26 KST
대상: 공개 저장소 NH FUTURES API — backend/strategy/records.py (performances, _perf)

### 재현 절차
1. NH FUTURES 프로젝트의 Python 가상환경 또는 같은 라이브러리가 설치된 Python 환경에서 reproduce_R33.zip을 실행합니다. ZIP 압축 해제는 필요 없습니다.
   .\.venv\Scripts\python.exe -B reproduce_R33.zip --output R33_result.json
   (또는 py -3.12 -B reproduce_R33.zip --output R33_result.json)
2. 원본 관련 파일 1개의 SHA-256을 검사하고, 원본 함수를 이용한 대조군과 오류 재현군을 자동 실행합니다.
3. 입력 조건: 같은 버전·해외 paper 유형의 USD +100, HKD +1000 합성 거래 2건; USD 단독 분석 대조
4. 정상 대조군과 오류군의 반환값·상태 차이를 비교합니다.

### 기대 결과
서로 다른 통화를 같은 금액으로 직접 더하지 않아야 하며 통화별 집계 또는 명시적 변환이 필요합니다.
정상 대조군: USD 손익 +100만 존재: 목록 성과 +100

### 실제 결과
같은 버전 기록에 USD +100, HKD +1000: 성과 +1100으로 계산
- USD 단독 목록 성과는 100: 재현 확인
- 통화 혼합 목록 성과는 1100으로 합산: 재현 확인
- 기존 통화 필터 dataset은 USD만 추출: 재현 확인
- 혼합 목록 합계가 USD 개별 성과보다 1000 커짐: 재현 확인
원본 함수 실행 결과:
PASS R33_SOURCE_INTEGRITY: 1/1
CHECKS: 4/4
[BUG REPRODUCED] R33 전략 목록 수익 통화 혼합 합산

### 근거 (재현 코드·실행 결과)
- reproduce_R33.zip: 실행용 __main__.py, 무수정 원본 소스 스냅샷, SHA-256 확인 자료
- result.json: 대조군·재현군 비교와 세부 관찰값
- source_manifest.json: 검증 대상 원본 파일 크기와 해시값
- README_R33.md: 실행 설명과 재현 조건, 검증 한계
출처: nh-futures-open-api-main.zip

### 영향
해외 거래 기록의 통화가 섞이면 목록의 손익·승률·낙폭 등 성과 해석이 잘못될 수 있습니다.

### 개선 제안
performances()에서 currency_of_row() 기준으로 버전별 통화를 분리하거나 해당 버전의 통화만 집계하도록 수정해 주세요.
