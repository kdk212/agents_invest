"""SURGE30: KOSPI/KOSDAQ 1개월 +30% 급등 후보 탐지 시스템.

설계 요약
---------
1. 사후 기술적 분석 (`discovery`): 과거 전 종목 패널에서 "추천일 다음 거래일 시가 매수
   -> 21거래일 안에 고가 기준 +30% 도달" 사건을 라벨로 만들고, 그 사건 직전 기술적
   상태가 어땠는지를 역으로 캐낸다. 결과는 리프트 표, 규칙, 로지스틱 가중치로 저장된다.
2. 기본적 분석 (`fundamentals`): PER/PBR/EPS/BPS/배당/시가총액/유동성으로 "한 달 안에
   급등이 안 나와도 계속 들고 있을 만한가"를 점수화한다.
3. 최종 선별 (`ranker`): 기술적 확률이 문턱을 넘은 후보만 통과시키고, 그 안에서
   기본적 보유가치를 우선순위로 정렬한다.

수익은 보장되지 않는다. 이 패키지는 과거 데이터에서 통계적 우위를 측정하고, 그 우위가
사라지면 눈에 보이도록 만드는 것을 목표로 한다.
"""

from __future__ import annotations

__all__ = [
    "SurgeConfig",
    "load_config",
]

from surge.config import SurgeConfig, load_config
