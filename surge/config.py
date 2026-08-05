"""SURGE30 설정값.

모든 기본값은 환경변수 ``SURGE_<대문자필드명>`` 으로 덮어쓸 수 있다.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CACHE_DIR = ROOT / "data" / "surge_cache"
DEFAULT_ARTIFACT_DIR = ROOT / "data" / "surge_artifacts"
DEFAULT_DASHBOARD_DIR = ROOT / "dashboard"
DEFAULT_MODEL_PATH = DEFAULT_ARTIFACT_DIR / "surge_model.json"

#: 21거래일 = 대략 1개월(달력 기준 30~31일).
TRADING_DAYS_PER_MONTH = 21


@dataclass
class SurgeConfig:
    """전체 파이프라인 공용 설정."""

    # --- 목표 정의 -------------------------------------------------------
    target_gain: float = 0.30
    """추천 시점 대비 목표 수익률. 사용자의 핵심 요구값(30%)."""

    horizon_days: int = TRADING_DAYS_PER_MONTH
    """목표 달성 판정 기간(거래일). 21거래일 ~= 1개월."""

    stop_loss: float = 0.12
    """경로 판정과 실전 운용에 함께 쓰는 손절폭. 목표보다 먼저 손절이 닿으면 패배."""

    # --- 유니버스 필터 ---------------------------------------------------
    markets: tuple[str, ...] = ("KOSPI", "KOSDAQ")
    min_market_cap: float = 5.0e10
    """최소 시가총액(원). 기본 500억. 극소형 부실주를 1차로 걸러낸다."""

    min_trading_value: float = 5.0e8
    """20일 평균 거래대금 최소값(원). 기본 5억. 진입/청산 슬리피지 방어."""

    min_price: int = 1000
    """최소 주가(원). 동전주 제외."""

    max_price: int = 2_000_000
    exclude_name_patterns: tuple[str, ...] = (
        "스팩",
        "SPAC",
        "ETN",
        "리츠",
        "KODEX",
        "TIGER",
        "KBSTAR",
        "ARIRANG",
        "HANARO",
        "SOL ",
        "ACE ",
        "PLUS ",
        "RISE ",
        "KOSEF",
        "TIMEFOLIO",
        "우선주",
    )
    """ETF/ETN/스팩/리츠 등 개별 기업이 아닌 종목을 이름으로 제외."""

    exclude_preferred: bool = True
    """우선주(종목코드 6자리 끝이 0이 아닌 것) 제외."""

    min_history_days: int = 150
    """특징 계산에 필요한 최소 과거 거래일 수."""

    # --- 기술적 선별 -----------------------------------------------------
    tech_pool_size: int = 60
    """기술적 확률 상위 몇 종목까지 기본적 분석 우선순위 경쟁에 올릴지."""

    min_probability_lift: float = 1.6
    """기저 확률 대비 최소 리프트. 이 값을 못 넘으면 그날은 추천을 비운다."""

    top_n: int = 7
    """최종 추천 종목 수."""

    # --- 우선순위 가중치 -------------------------------------------------
    weight_technical: float = 0.45
    weight_fundamental: float = 0.55
    """사용자 요구: 기술적 분석은 후보 발굴, 우선순위는 기본적 분석이 주도."""

    min_holding_value_score: float = 35.0
    """보유가치 점수 하한. 급등 확률이 높아도 이 밑이면 탈락."""

    max_per_market: int = 6
    """한 시장(KOSPI/KOSDAQ)에서 담을 수 있는 최대 종목 수. 쏠림 방어."""

    round_trip_cost: float = 0.006
    """왕복 비용(매도세 0.18% + 수수료 + 슬리피지) 가정. 백테스트에서 매 거래에 차감."""

    # --- 학습/검증 -------------------------------------------------------
    train_start: str = "20180102"
    l2_penalty: float = 3.0
    min_rule_support: int = 400
    """규칙 채택 최소 표본 수. 과적합 방지."""

    max_rule_terms: int = 3
    walkforward_train_years: int = 4
    walkforward_test_years: int = 1

    # --- 경로 -----------------------------------------------------------
    cache_dir: str = str(DEFAULT_CACHE_DIR)
    artifact_dir: str = str(DEFAULT_ARTIFACT_DIR)
    dashboard_dir: str = str(DEFAULT_DASHBOARD_DIR)
    model_path: str = str(DEFAULT_MODEL_PATH)

    # --- 운영 -----------------------------------------------------------
    timezone: str = "Asia/Seoul"
    fundamental_refresh_days: int = 5
    """과거 패널을 만들 때 재무지표를 며칠 간격으로 샘플링할지(호출량 절감)."""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["markets"] = list(self.markets)
        data["exclude_name_patterns"] = list(self.exclude_name_patterns)
        return data

    @property
    def cache_path(self) -> Path:
        return Path(self.cache_dir)

    @property
    def artifact_path(self) -> Path:
        return Path(self.artifact_dir)

    @property
    def dashboard_path(self) -> Path:
        return Path(self.dashboard_dir)


def load_config(overrides: dict[str, Any] | None = None) -> SurgeConfig:
    """기본값 -> 설정 파일 -> 환경변수 -> 인자 순으로 덮어쓴 설정을 만든다."""

    values: dict[str, Any] = {}

    config_file = os.getenv("SURGE_CONFIG_FILE", "").strip()
    if config_file and Path(config_file).exists():
        try:
            loaded = json.loads(Path(config_file).read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                values.update(loaded)
        except Exception:
            pass

    known = {field.name: field for field in fields(SurgeConfig)}
    for name, field in known.items():
        env_value = os.getenv(f"SURGE_{name.upper()}", "").strip()
        if env_value:
            values[name] = _coerce(env_value, field.type)

    if overrides:
        values.update({key: value for key, value in overrides.items() if value is not None})

    cleaned = {key: value for key, value in values.items() if key in known}
    for key in ("markets", "exclude_name_patterns"):
        if key in cleaned and isinstance(cleaned[key], list):
            cleaned[key] = tuple(cleaned[key])
    return SurgeConfig(**cleaned)


def _coerce(value: str, type_hint: Any) -> Any:
    text = str(type_hint)
    if "tuple" in text:
        return tuple(item.strip() for item in value.split(",") if item.strip())
    if "bool" in text:
        return value.lower() in {"1", "true", "yes", "on"}
    if "int" in text and "float" not in text:
        return int(float(value))
    if "float" in text:
        return float(value)
    return value
