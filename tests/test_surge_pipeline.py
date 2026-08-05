"""파이프라인 통합 검증.

합성 시장에는 "변동성 수축 + 거래량 증가 뒤 급등"이라는 신호를 의도적으로 심어두었다.
파이프라인이 정상이라면 그 신호를 되찾고, 기저 확률보다 높은 달성률을 내야 한다.
KRX 접속 없이 도는 테스트이므로 CI 에서 회귀 검출용으로 쓴다.
"""

from __future__ import annotations

import json

import pytest

from surge.backtest import walk_forward
from surge.config import load_config
from surge.dataset import add_cross_sectional_ranks, build_dataset, eligibility_mask, split_by_date
from surge.discovery import DiscoveryArtifact, run_discovery
from surge.panel import build_panel
from surge.ranker import select_candidates
from surge.report import to_dashboard_payload, to_markdown, to_native_payload
from surge.synthetic import SyntheticDataSource, SyntheticSpec

SIGNAL_FEATURES = {
    "vol_ratio_5_20",
    "vol_ratio_20_60",
    "value_surge",
    "tightness_10",
    "squeeze",
    "turnover_20",
    "pos_60",
}


@pytest.fixture(scope="module")
def config():
    return load_config(
        {
            "min_market_cap": 1.0e10,
            "min_trading_value": 1.0e8,
            "min_rule_support": 150,
            "walkforward_train_years": 1,
            "walkforward_test_years": 1,
        }
    )


@pytest.fixture(scope="module")
def panel(config):
    source = SyntheticDataSource(SyntheticSpec(n_tickers=120, n_days=700))
    days = source.trading_days("19000101", "29991231")
    return build_panel(source, days[0], days[-1], config, progress_every=0)


@pytest.fixture(scope="module")
def dataset(panel, config):
    return add_cross_sectional_ranks(build_dataset(panel, config))


@pytest.fixture(scope="module")
def artifact(dataset, config):
    cutoff = dataset["date"].quantile(0.7).strftime("%Y%m%d")
    train, validation = split_by_date(dataset, cutoff)
    return run_discovery(train, config, validation=validation)


def test_eligibility_filters_are_applied(panel, config):
    mask = eligibility_mask(panel, config)
    close = panel.field("close")
    eligible_prices = close.where(mask).stack()
    assert (eligible_prices >= config.min_price).all()
    assert (eligible_prices <= config.max_price).all()


def test_dataset_has_features_labels_and_ranks(dataset):
    assert len(dataset) > 5000
    for column in ("date", "ticker", "ret_20", "win_clean", "fwd_max_gain", "ret_20_r"):
        assert column in dataset.columns
    ranks = dataset["ret_20_r"].dropna()
    assert ranks.min() >= 0.0 and ranks.max() <= 1.0


def test_discovery_recovers_the_injected_signal(artifact):
    top_features = {row["feature"] for row in artifact.feature_lift[:10]}
    assert top_features & SIGNAL_FEATURES, f"심어둔 신호를 못 찾았습니다: {top_features}"


def test_model_beats_coin_flip_on_holdout(artifact):
    holdout = artifact.validation.get("holdout", {})
    assert holdout.get("auc", 0) > 0.58
    assert holdout.get("top_decile_lift", 0) > 1.5


def test_rules_are_deduplicated_and_supported(artifact, config):
    assert artifact.rules
    signatures = [
        frozenset((term.feature, term.operator, term.threshold) for term in rule.terms)
        for rule in artifact.rules
    ]
    assert len(signatures) == len(set(signatures))
    for rule in artifact.rules:
        assert rule.support >= config.min_rule_support
        assert len(rule.terms) <= config.max_rule_terms


def test_artifact_round_trips_through_json(artifact, tmp_path):
    path = tmp_path / "artifact.json"
    artifact.save(path)
    reloaded = DiscoveryArtifact.load(path)

    assert reloaded.model.features == artifact.model.features
    assert reloaded.model.weights == pytest.approx(artifact.model.weights, abs=1e-6)
    assert len(reloaded.rules) == len(artifact.rules)
    assert json.loads(path.read_text(encoding="utf-8"))["schema"] == "surge30/discovery/1"


def test_daily_selection_produces_actionable_plan(panel, artifact, config):
    recommendation = select_candidates(panel, artifact, config)

    assert recommendation.metadata["status"] == "ok"
    assert 0 < len(recommendation.candidates) <= config.top_n
    assert recommendation.execution_date > recommendation.base_date

    for candidate in recommendation.candidates:
        assert candidate.target_price > candidate.reference_price > candidate.stop_price
        assert candidate.probability_lift >= config.min_probability_lift
        assert candidate.holding_value_score >= config.min_holding_value_score
        assert candidate.technical_reasons
        assert candidate.risk_notes
        # 목표가는 정확히 +30% 여야 한다.
        assert candidate.target_price == pytest.approx(
            candidate.reference_price * (1 + config.target_gain), rel=1e-3
        )


def test_market_concentration_limit_is_respected(panel, artifact, config):
    recommendation = select_candidates(panel, artifact, config)
    counts: dict[str, int] = {}
    for candidate in recommendation.candidates:
        counts[candidate.market] = counts.get(candidate.market, 0) + 1
    assert all(count <= config.max_per_market for count in counts.values())


def test_high_lift_threshold_yields_no_recommendation(panel, artifact, config):
    """조건을 못 채우면 억지로 채우지 않고 비워야 한다."""

    strict = load_config({"min_probability_lift": 99.0})
    recommendation = select_candidates(panel, artifact, strict)

    assert recommendation.candidates == []
    assert recommendation.metadata["status"] == "no_candidate"
    assert recommendation.metadata["reason"]


def test_reports_render_for_both_populated_and_empty_days(panel, artifact, config):
    populated = select_candidates(panel, artifact, config)
    empty = select_candidates(panel, artifact, load_config({"min_probability_lift": 99.0}))

    for recommendation in (populated, empty):
        markdown = to_markdown(recommendation, artifact, config)
        assert "SURGE30" in markdown
        native = to_native_payload(recommendation, artifact, config)
        assert native["schema"] == "surge30/recommendation/1"
        dashboard = to_dashboard_payload(recommendation, artifact, config)
        assert "metadata" in dashboard
        assert dashboard["metadata"]["trade_date"] == recommendation.base_date

    assert "추천 없음" in to_markdown(empty, artifact, config)


def test_walk_forward_beats_the_market_base_rate(dataset, config):
    result = walk_forward(dataset, config)

    assert result.summary["status"] == "ok"
    assert result.summary["n_trades"] > 50
    assert result.summary["target_hit_rate"] > result.summary["market_base_rate"]
    assert result.summary["lift_vs_base"] > 1.5
    assert result.folds
    for fold in result.folds:
        assert fold["train"].split("~")[1] <= fold["test"].split("~")[0], "학습 구간이 검증 구간을 넘봅니다"


def test_backtest_outcomes_match_the_exit_rules(dataset, config):
    result = walk_forward(dataset, config)
    trades = result.trades

    target_trades = trades[trades["outcome"] == "target"]
    assert target_trades["gross_return"].to_numpy() == pytest.approx(config.target_gain, rel=1e-5)

    stop_trades = trades[trades["outcome"] == "stop"]
    assert stop_trades["gross_return"].to_numpy() == pytest.approx(-config.stop_loss, rel=1e-5)

    assert (trades["net_return"] < trades["gross_return"]).all(), "거래비용이 반영되지 않았습니다"
    assert (trades["holding_days"] <= config.horizon_days).all()
