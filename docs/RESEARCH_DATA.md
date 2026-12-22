# 연구용 데이터 사전과 복원 기록

기준 저장소 커밋은 `39cca83d9b07b585da82d286a178def633163016`이다. [복원판](../data/backfill/2026-12-21/)은 미국 거래일 2021-12-21부터 2026-12-21까지 대상으로 2026-12-22에 만들었다. [거래일별 관측표](../data/backfill/2026-12-21/coverage.csv)와 [파일별 행 수·SHA-256](../data/backfill/2026-12-21/manifest.json)을 먼저 확인한다.

## 어떤 시점의 정보를 쓸 수 있나

| 위치 | 관측 단위 | 사용 원칙 |
|---|---|---|
| `data/live/YYYY-MM-DD/` | 최초 동결한 세션 | 기존 92일 중 manifest의 `provenance=live` 64일만 당시 실행분이다. `late` 3일과 `reconstructed` 25일은 분리한다. 당시 기사별 수신 시각이 빠진 경우 실제 이용 가능성을 보증할 수 없다. |
| `data/observations/UTC날짜/실행시각/` | 수신 회차와 기사 ID | `feed_observation`. 앞서 발행된 기사를 수신할 수도 있다. 회차 간 중복은 의도적으로 남긴다. 동일 ID의 최초 관측은 가장 이른 `collected_at_utc`다. |
| `data/backfill/2026-12-21/` | 사후 재구축한 연구표 | 모든 Parquet 행은 `ex_post`다. 실시간 경로에 합치지 않는다. 나중에 확보한 데이터는 별도 버전으로 관리한다. |
| `data/*.parquet` | 매일 갱신하는 운영 표 | 과거 수치가 수정될 수 있다. 기존 채점표와 원본 스냅샷은 보존했다. 집계 및 동점 처리 변경 전후의 점수는 방법론 버전을 구분한다. |

발행은 `published_at`, 공시 접수는 `accepted_at_utc`, 수신은 `collected_at_utc`, 사후 조회는 `fetched_at_utc`다. 앞으로 동결하는 manifest의 `meta.signal_ready_at_utc`는 신호 계산을 마친 시각이다. 날짜는 뉴욕 거래일, 시각은 UTC 기준이다. 거래일 배정은 직전 거래일 실제 마감 이상, 당일 마감 미만이며 조기 폐장도 적용한다. 종가 시점 연구에서는 수신과 신호 완성까지 해당 시각을 지났는지 별도로 검사한다. 장 마감 후 생성한 신호의 성과는 당시 거래 가능한 다음 시점부터 측정한다.

## 복원판의 범위

| 파일 | 행 수 | 해석 |
|---|---:|---|
| `sec_filings` | 41,974 | [SEC Submissions](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)에서 발행사 508곳의 8-K, 10-K, 10-Q 및 정정본. 키는 CIK와 accessionNumber. 8-K 원본 Item 2.02가 10,401건이다. 최초 실적 발표와 공시 접수 사이에 시차가 있을 수 있다. |
| `returns` | 629,916 | Yahoo Finance 일별 조정종가 기반. 1,255거래일 중 1,254일에 관측. 12월 21일의 기준지수 조정종가 미확정. 직전 거래일 가격이 없는 18행의 ret은 결측이다. 시가 자료가 없으면 장중·야간 수익률도 비워 둔다. |
| `residuals` | 627,897 | 511종목의 종목·일별 위험조정 수익률. 직전 250거래일 중 유효 관측 120개 이상, 절편과 FF5 및 모멘텀을 사용한다. 당일 관측은 추정창에서 제외한다. 절대 일수익률 50% 초과는 원표에 표시하고 추정에서 제외했다. 1,220일은 [French](https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/data_library.html), 34일은 ETF 대용 요인이다. |
| `event_candidates` | 39,287 | 표준화 잔차 절댓값이 2를 넘거나 Item 2.02가 연결된 종목·일의 합집합. 복수 주식 종류와 같은 날 여러 공시 때문에 공시 건수와 다르다. |
| `macro_changes` | 10,139 | FRED 8개 시계열의 직전 관측 대비 변화. 최초 변화는 결측이다. 하이일드 스프레드는 2023-12-22부터다. 발표 당시 빈티지는 [ALFRED](https://fred.stlouisfed.org/docs/api/fred/realtime_period.html)를 별도 확인한다. |
| `legacy_gaps` | 4,732 | 원래 가격·팩터로 재추정한 9거래일의 잔차. ETF도 포함한다. 5년 잔차표와 중복되므로 붙여서 합산하지 않는다. |
| `gap_exhibits` | 101 | 누락일의 84개 실적 관련 공시 중 82개에서 찾은 99번 계열 첨부 링크. 실적 발표문, 발표 자료 및 기타 보충 공시가 섞여 있다. |
| `gap_disclosures` | 84 | 82건은 첫 첨부, 링크가 없는 2건은 8-K 본문을 사용했다. 원문 해시와 LM 긍정·부정·불확실 어휘 빈도, 어조를 담았다. 문서 길이와 상용 문구가 다르므로 별도 비교한다. |
| `signals_from_snapshots` | 38,105 | 동결된 기사로 거래일·티커 기준 재집계. 과거 신호 44,952행 대비 중복 6,847행을 줄였다. 원래 당시에 낸 점수는 원본에 남아 있다. |
| `signals` | 40,215 | 최근 구간의 저장 기사와 수신 자료로 재계산했다. 기존 신규성 점수와 공식 LM 사전, 보완된 기업 연결 규칙을 사용했다. 5년간의 언론 보도 표본으로 쓸 수 없다. |
| `diagnostic_scorecard` | 101 | 전 거래일 신호와 다음 날 잔차 비교. 양쪽 꼬리에 각각 4종목 이상이 필요하다. 동점은 중간 순위를 적용한다. 45일만 채점 가능하다. |
| `receipt_audit` | 35,758 | 기존 실시간 64일의 기사·거래일별 수신 판정. 장 마감 전 정상 순서 7,624행, 마감 이후 또는 정각 27,053행, 수신 기록 없음 996행, 수신이 발행보다 앞선 85행이다. 수신 시각만으로 신호가 계산됐다고 판단할 수 없다. |
| `discovery` | 1,344 | Google News RSS 과거 검색에서 얻은 81개 날짜의 링크·제목 해시 등 후보. 검색 결과의 날짜와 원발행 시각이 다를 수 있어 기사 신호와 사건 시계에서 제외했다. |

표본은 저장소의 과거 구성종목 파일에 나타난 512개 티커의 합집합이다. [CIK 대응표](../data/sec_ciks.csv)는 이번 조회 기준이다. 과거 편입·퇴출, 합병 및 티커 재사용을 완전히 반영하지 못한다. AES, KVUE, PSKY, TECH, WBD는 기존 저장 가격을 썼다. 과거 지수 전체로 일반화하려면 각 날짜에 실제 거래된 구성종목과 발행사 이력을 다시 대조한다. ETF 대용 요인 구간은 별도의 강건성 검증이 필요하다.

9개 누락 세션은 2026년 9월 29·30일, 10월 2·22·26·27일, 11월 13·19일, 12월 15일이다. 주요 공시 273건을 찾았다. 이 중 9월 30일은 SEC 공시 24건이 있으나 기존 기사로 만든 종목 신호가 없었다. 공시와 언론의 재보도는 개별 자료로 유지한다. 관측표의 공란은 미확인, SEC 열의 0은 해당 표본과 양식에서 매칭이 0건이라는 의미다.

## 수집과 중복 처리

- 무료 피드는 Yahoo Finance 종목 묶음, Nasdaq Stocks, CNBC, [PR Newswire](https://www.prnewswire.com/rss/), MarketWatch, 연준, [BLS](https://www.bls.gov/feed/)와 SEC EDGAR다. 피드의 최신 목록은 제한적이고 같은 기사가 여러 출처에 걸쳐 재배포될 수 있다. 요청별 상태와 수신 건수를 manifest에 남긴다.
- [Alpha Vantage](https://www.alphavantage.co/documentation/#news-sentiment)는 기본 비활성화했다. 접근 권한이 있는 키로 켜면 한 번에 한 주제씩 15개를 요청하고 최대 5회 이어받는다. 호출당 최대 1,000건, 관련도 기준은 0.25다. 같은 기사의 여러 검색 주제는 `av_queries`에 남긴다.
- 기업명 단어 경계와 명시적 티커를 확인하고 SEC는 CIK를 사용한다. 거시 발표에는 종목을 추정하지 않는다. 기사 ID와 동일 URL을 거래일 창 안에서 중복 제거하고, 갱신형 BLS 페이지는 발행 시각도 구분한다. 제목이나 URL이 바뀐 재전송은 추가 검토가 필요하다.
- 같은 ID로 재발행된 기사의 새 발행 시각에 기존 수신 시각을 붙이지 않는다. 첫 기록을 유지하고 후속 버전은 원시 수신 회차에서 확인한다. 기존의 시각 역전 85행은 MarketWatch 56행, BLS 29행이다.
- 하루치 기사를 먼저 거래일로 묶고 기사·종목 한 쌍을 한 번만 센다. 신호와 잔차를 동결하기 전 거래일·종목 유일성을 검사한다. 최초 무료 수신본은 회사명 예외 규칙을 추가하기 전 상태로 보존했다. 후속 일간 및 복원 집계는 태그를 다시 계산한다.

## 사건 표본 읽기

`large_move`는 34,706개 종목·일에 해당한다. 그중 7,945개에만 선택한 양식의 공시가 같은 세션에 연결됐다. `filing_count=0`만으로 언론 보도 유무를 판단할 수 없다. `car_5`는 사건 다음 거래일부터 5일간 잔차의 합, `reversal_5`는 여기에 사건일 잔차 부호의 음수를 곱한 값이다. 양수면 처음 움직임이 되돌아온 방향이다. 1일, 20일도 동일하다. 구간 중 하루라도 자료가 빠지면 결과는 결측이다. 이 열은 결과변수이며 시점 예측의 입력에 넣지 않는다.

```python
from pathlib import Path
import pandas as pd

root = Path("data/backfill/2026-12-21")
events = pd.read_parquet(root / "event_candidates.parquet")
moves = events.loc[events.large_move]
print(moves.groupby(moves.filing_count.gt(0)).reversal_5.agg(["count", "mean"]))
```

독립적인 사건 수는 종목·일 행 수보다 적다. 같은 기업 내 복수 주식과 겹친 사건, 시장 공통 충격을 고려한다. 가격 반전 차이를 인과효과로 해석하지 않는다.

## 재현

저장소 루트에서 아래 명령으로 배포판을 검증한다. 원천 자료는 제공 시점에 따라 바뀌므로 재수집은 별도 작업 복사본과 빈 캐시에서 진행한다. 현재 스크립트의 기본 기간과 기업 대응표는 이 판에 맞췄다. 원시 가격, 문서 텍스트, 외부 사전 및 검색 제목 캐시는 Git에서 제외했다.

```bash
python scripts/verify_release.py data/backfill/2026-12-21
python tests/test_research_repair.py

# 독립 복사본에서 재수집할 때만 실행
python scripts/fetch_lm_dictionary.py
python scripts/download_history.py sec --cache .cache_history
python scripts/download_history.py prices --cache .cache_history
python scripts/download_history.py macro --cache .cache_history
# 검색은 선택 사항이다. 제공자 제한을 준수한다.
python scripts/search_history.py --cache .cache_history --weekly
python scripts/build_history.py --cache .cache_history
python scripts/index_exhibits.py --release data/backfill/2026-12-21 --cache .cache_history
python scripts/score_disclosures.py --release data/backfill/2026-12-21 --cache .cache_history
python scripts/audit_receipts.py data/backfill/2026-12-21
```

같은 시점의 결과를 그대로 재현할 때는 저장된 배포판과 해시를 사용한다. 과거 검색은 제한된 일별 요청과 주별 요청을 조합한 탐색 표본이어서 다시 실행하면 결과가 달라진다.
