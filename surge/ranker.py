"""최종 선별기.

순서가 곧 사용자의 요구사항이다.

1. 기술적 확률로 **후보를 발굴**한다. 기저 확률 대비 리프트 문턱을 못 넘으면 그날은
   추천을 내지 않는다. 억지로 채우는 것이 가장 흔한 손실 원인이다.
2. 통과한 후보 안에서 **기본적 보유가치가 우선순위를 결정**한다. 한 달 안에 30%가
   안 나와도 계속 들고 있을 이유가 있는 종목이 위로 온다.
3. 종목별 진입/손절/목표/보유기간 계획과 근거를 붙인다.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from surge.config import SurgeConfig
from surge.dataset import RANK_SUFFIX, eligibility_mask
from surge.discovery import DiscoveryArtifact
from surge.features import FEATURE_SPECS, compute_features
from surge.fundamentals import holding_value_from_panel
from surge.panel import MarketPanel

LOGGER = logging.getLogger(__name__)


@dataclass
class Candidate:
    rank: int
    ticker: str
    name: str
    market: str
    reference_price: float
    surge_probability: float
    probability_lift: float
    technical_score: float
    holding_value_score: float
    final_score: float
    target_price: float
    stop_price: float
    target_gain_pct: float
    stop_loss_pct: float
    holding_days: int
    expected_hit_rate: float
    fundamental_summary: str
    fundamental_flags: str
    technical_reasons: list[str] = field(default_factory=list)
    fundamental_reasons: list[str] = field(default_factory=list)
    risk_notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RecommendationSet:
    base_date: str
    execution_date: str
    candidates: list[Candidate]
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_date": self.base_date,
            "execution_date": self.execution_date,
            "candidates": [candidate.to_dict() for candidate in self.candidates],
            "metadata": self.metadata,
        }


def select_candidates(
    panel: MarketPanel,
    artifact: DiscoveryArtifact,
    config: SurgeConfig,
    day: str | None = None,
    *,
    features: dict[str, pd.DataFrame] | None = None,
) -> RecommendationSet:
    """기준일 종가 기준으로 다음 거래일에 매수할 후보를 고른다."""

    features = features if features is not None else compute_features(panel)
    stamp = panel.dates[-1] if day is None else pd.Timestamp(_iso(day))
    if stamp not in panel.dates:
        raise RuntimeError(f"패널에 없는 기준일입니다: {stamp.date()}")

    mask = eligibility_mask(panel, config)
    eligible = mask.loc[stamp]
    tickers = eligible[eligible].index
    if len(tickers) == 0:
        return _empty(stamp, "자격 조건을 통과한 종목이 없습니다", config, artifact)

    daily = pd.DataFrame(
        {name: frame.loc[stamp].reindex(tickers) for name, frame in features.items()}
    )
    ranked = daily.rank(pct=True, na_option="keep")
    ranked.columns = [f"{name}{RANK_SUFFIX}" for name in daily.columns]
    scored = pd.concat([daily, ranked], axis=1)

    missing = [name for name in artifact.model.features if name not in scored.columns]
    for name in missing:
        scored[name] = 0.5

    scored["surge_probability"] = artifact.model.predict_proba(scored)
    base = artifact.base_rate or artifact.model.base_rate or 1e-6
    scored["probability_lift"] = scored["surge_probability"] / base

    passing = scored[scored["probability_lift"] >= config.min_probability_lift]
    if passing.empty:
        return _empty(
            stamp,
            f"기술적 확률이 기저({base:.2%}) 대비 {config.min_probability_lift}배 문턱을 넘은 종목이 없습니다",
            config,
            artifact,
        )

    pool = passing.nlargest(min(config.tech_pool_size, len(passing)), "surge_probability").copy()

    holding = holding_value_from_panel(panel, _ymd(stamp), pool.index, config)
    pool = pool.join(holding[["holding_value_score", "fundamental_summary", "fundamental_flags"]])
    pool["holding_value_score"] = pool["holding_value_score"].fillna(0.0)

    qualified = pool[pool["holding_value_score"] >= config.min_holding_value_score].copy()
    if qualified.empty:
        return _empty(
            stamp,
            f"보유가치 점수 {config.min_holding_value_score}점 이상 후보가 없습니다",
            config,
            artifact,
            extra={"technical_pool": len(pool)},
        )

    qualified["technical_score"] = qualified["surge_probability"].rank(pct=True) * 100
    qualified["fundamental_rank_score"] = qualified["holding_value_score"].rank(pct=True) * 100
    qualified["final_score"] = (
        config.weight_technical * qualified["technical_score"]
        + config.weight_fundamental * qualified["fundamental_rank_score"]
    )
    qualified = qualified.sort_values(
        ["final_score", "holding_value_score"], ascending=False
    )

    selected = _apply_diversification(qualified, panel.markets, config)
    candidates = _build_candidates(selected, panel, artifact, config, stamp, holding)

    execution = _next_business_day(stamp)
    return RecommendationSet(
        base_date=_ymd(stamp),
        execution_date=execution,
        candidates=candidates,
        metadata={
            "universe_size": int(len(tickers)),
            "passed_lift_gate": int(len(passing)),
            "technical_pool": int(len(pool)),
            "fundamental_qualified": int(len(qualified)),
            "base_rate": round(base, 6),
            "min_probability_lift": config.min_probability_lift,
            "target_gain_pct": round(config.target_gain * 100, 2),
            "horizon_days": config.horizon_days,
            "weights": {
                "technical": config.weight_technical,
                "fundamental": config.weight_fundamental,
            },
            "model_trained_on": artifact.model.trained_on,
            "model_report": artifact.model.report,
            "status": "ok",
        },
    )


def _build_candidates(
    selected: pd.DataFrame,
    panel: MarketPanel,
    artifact: DiscoveryArtifact,
    config: SurgeConfig,
    stamp: pd.Timestamp,
    holding: pd.DataFrame,
) -> list[Candidate]:
    close = panel.field("close").loc[stamp]
    candidates: list[Candidate] = []

    for position, (ticker, row) in enumerate(selected.iterrows(), start=1):
        price = float(close.get(ticker, np.nan))
        if not np.isfinite(price) or price <= 0:
            continue
        stop_pct = _stop_pct(row, config)
        matched = artifact.matching_rules(row)
        technical_reasons = [
            f"{rule.describe()} (과거 달성률 {rule.precision:.1%}, 기저 대비 {rule.lift:.1f}배)"
            for rule in matched
        ]
        if not technical_reasons:
            technical_reasons = _contribution_reasons(artifact, row)

        fundamental_row = holding.loc[ticker] if ticker in holding.index else pd.Series(dtype=float)
        candidates.append(
            Candidate(
                rank=position,
                ticker=str(ticker),
                name=str(panel.names.get(ticker, ticker)),
                market=str(panel.markets.get(ticker, "")),
                reference_price=round(price, 1),
                surge_probability=round(float(row["surge_probability"]), 5),
                probability_lift=round(float(row["probability_lift"]), 2),
                technical_score=round(float(row["technical_score"]), 1),
                holding_value_score=round(float(row["holding_value_score"]), 1),
                final_score=round(float(row["final_score"]), 1),
                target_price=round(price * (1 + config.target_gain), 1),
                stop_price=round(price * (1 - stop_pct), 1),
                target_gain_pct=round(config.target_gain * 100, 1),
                stop_loss_pct=round(stop_pct * 100, 1),
                holding_days=int(config.horizon_days),
                expected_hit_rate=round(float(row["surge_probability"]), 5),
                fundamental_summary=str(row.get("fundamental_summary") or ""),
                fundamental_flags=str(row.get("fundamental_flags") or ""),
                technical_reasons=technical_reasons,
                fundamental_reasons=_fundamental_reasons(fundamental_row),
                risk_notes=_risk_notes(row, config),
            )
        )
    return candidates


def _apply_diversification(
    frame: pd.DataFrame, markets: dict[str, str], config: SurgeConfig
) -> pd.DataFrame:
    counts: dict[str, int] = {}
    keep: list[str] = []
    for ticker in frame.index:
        market = str(markets.get(ticker, "UNKNOWN"))
        if counts.get(market, 0) >= config.max_per_market:
            continue
        counts[market] = counts.get(market, 0) + 1
        keep.append(ticker)
        if len(keep) >= config.top_n:
            break
    return frame.loc[keep]


def _stop_pct(row: pd.Series, config: SurgeConfig) -> float:
    """변동성에 맞춘 손절폭. 기본 손절폭과 ATR 기반 폭 중 넓은 쪽을 쓰되 상한을 둔다.

    변동성이 큰 종목에 좁은 손절을 걸면 방향이 맞아도 흔들려 나가고, 좁은 종목에 넓은
    손절을 걸면 손실만 키운다.
    """

    atr = float(row.get("atr_ratio", np.nan))
    if not np.isfinite(atr) or atr <= 0:
        return config.stop_loss
    return float(np.clip(max(config.stop_loss, atr * 2.5), 0.06, 0.22))


def _contribution_reasons(artifact: DiscoveryArtifact, row: pd.Series) -> list[str]:
    contributions = artifact.model.contributions(row)
    ordered = sorted(contributions.items(), key=lambda item: item[1], reverse=True)[:3]
    reasons = []
    for name, value in ordered:
        if value <= 0:
            continue
        feature = name[: -len(RANK_SUFFIX)] if name.endswith(RANK_SUFFIX) else name
        korean = FEATURE_SPECS.get(feature, (feature, ""))[0]
        percentile = float(row.get(name, 0.5)) * 100
        reasons.append(f"{korean} 상위 {_top_pct(percentile)}% 구간")
    return reasons or ["모델 종합 점수 상위"]


def _fundamental_reasons(row: pd.Series) -> list[str]:
    if row.empty:
        return []
    labels = {
        "hv_value_pbr": "PBR 저평가",
        "hv_value_per": "PER 저평가",
        "hv_quality_roe": "수익성(ROE 추정)",
        "hv_dividend": "배당",
        "hv_size": "시가총액 규모",
        "hv_stability": "변동성/유동성 안정",
    }
    scored = [
        (labels[key], float(row[key]))
        for key in labels
        if key in row.index and pd.notna(row[key])
    ]
    scored.sort(key=lambda item: item[1], reverse=True)
    return [f"{name} 상위 {_top_pct(score)}%" for name, score in scored[:3] if score >= 50]


def _top_pct(percentile: float) -> int:
    """백분위(높을수록 좋음)를 '상위 N%' 표기로 바꾼다. 0% 는 쓰지 않는다."""

    return max(1, int(round(100 - percentile)))


def _risk_notes(row: pd.Series, config: SurgeConfig) -> list[str]:
    notes: list[str] = []
    flags = str(row.get("fundamental_flags") or "")
    if "적자" in flags:
        notes.append("적자 기업이므로 목표 미달 시 장기 보유 근거가 약합니다")
    if "PBR 과열" in flags or "PER 과열" in flags:
        notes.append("밸류에이션이 높아 하방 완충이 얕습니다")
    if float(row.get("holding_value_score", 0)) < config.min_holding_value_score + 10:
        notes.append("보유가치 점수가 문턱에 근접해 있어 목표 미달 시 조기 정리 대상입니다")
    rsi = float(row.get("rsi_14", np.nan))
    if np.isfinite(rsi) and rsi >= 80:
        notes.append(f"RSI {rsi:.0f}로 단기 과열 구간입니다")
    if not notes:
        notes.append("특이 리스크 신호 없음")
    return notes


def _empty(
    stamp: pd.Timestamp,
    reason: str,
    config: SurgeConfig,
    artifact: DiscoveryArtifact,
    extra: dict[str, Any] | None = None,
) -> RecommendationSet:
    LOGGER.info("추천 없음 (%s): %s", stamp.date(), reason)
    metadata = {
        "status": "no_candidate",
        "reason": reason,
        "base_rate": round(artifact.base_rate, 6),
        "target_gain_pct": round(config.target_gain * 100, 2),
        "horizon_days": config.horizon_days,
    }
    metadata.update(extra or {})
    return RecommendationSet(
        base_date=_ymd(stamp),
        execution_date=_next_business_day(stamp),
        candidates=[],
        metadata=metadata,
    )


def _next_business_day(stamp: pd.Timestamp) -> str:
    """다음 영업일. 한국 공휴일 달력은 반영하지 않으므로 표시용으로만 쓴다.

    실제 체결은 "다음 거래일 시가"이며, 휴장일이 끼면 그만큼 밀린다. 백테스트의 라벨은
    거래일 인덱스로 계산하므로 이 표시값과 무관하게 정확하다.
    """

    return (stamp + pd.tseries.offsets.BDay(1)).strftime("%Y%m%d")


def _ymd(stamp: pd.Timestamp) -> str:
    return pd.Timestamp(stamp).strftime("%Y%m%d")


def _iso(value: str) -> str:
    value = str(value).replace("-", "")
    if len(value) == 8:
        return f"{value[:4]}-{value[4:6]}-{value[6:8]}"
    return str(value)
