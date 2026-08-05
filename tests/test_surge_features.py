"""기술적 특징 검증.

가장 중요한 성질은 **미래를 보지 않는다**는 것이다. 그래서 패널을 잘라도 마지막 행의
특징값이 변하지 않는지를 직접 확인한다. 이 테스트가 깨지면 백테스트 성과는 전부 무효다.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from surge.config import load_config
from surge.features import compute_features, features_asof
from surge.panel import build_panel
from surge.synthetic import SyntheticDataSource, SyntheticSpec


@pytest.fixture(scope="module")
def panel():
    source = SyntheticDataSource(SyntheticSpec(n_tickers=40, n_days=420, seed=7))
    config = load_config({"min_market_cap": 1.0e10, "min_trading_value": 1.0e7})
    days = source.trading_days("19000101", "29991231")
    return build_panel(source, days[0], days[-1], config, progress_every=0)


def test_features_do_not_use_future_data(panel):
    """전체 패널로 계산한 값과, 그 시점까지만 잘라 계산한 값이 같아야 한다."""

    full = compute_features(panel)
    cutoff_position = len(panel.dates) - 40
    cutoff = panel.dates[cutoff_position]
    truncated = compute_features(panel.slice_until(cutoff.strftime("%Y%m%d")))

    mismatched = []
    for name, frame in full.items():
        expected = frame.loc[cutoff]
        actual = truncated[name].loc[cutoff]
        if not np.allclose(expected.to_numpy(), actual.to_numpy(), rtol=1e-4, atol=1e-6, equal_nan=True):
            mismatched.append(name)
    assert not mismatched, f"미래 정보가 새는 특징: {mismatched}"


def test_features_asof_matches_full_computation(panel):
    cutoff = panel.dates[-1].strftime("%Y%m%d")
    daily = features_asof(panel, cutoff)
    full = compute_features(panel)

    for name in ("ret_20", "rsi_14", "vol_ratio_5_20"):
        expected = full[name].loc[panel.dates[-1]]
        assert np.allclose(
            daily[name].to_numpy(), expected.to_numpy(), rtol=1e-4, atol=1e-6, equal_nan=True
        )


def test_days_since_new_high_counts_correctly():
    dates = pd.bdate_range("2024-01-02", periods=80)
    prices = np.linspace(100, 160, 80)
    prices[60:] = prices[59] * 0.9  # 60번째 이후로는 신고가가 나오지 않는다
    frames = {
        field: pd.DataFrame({"000010": prices}, index=dates).astype("float32")
        for field in ("open", "high", "low", "close")
    }
    frames["volume"] = pd.DataFrame({"000010": [1000.0] * 80}, index=dates).astype("float32")
    frames["value"] = frames["volume"] * frames["close"]
    from surge.panel import MarketPanel

    panel = MarketPanel(
        frames=frames,
        market_cap=pd.DataFrame({"000010": [1e11] * 80}, index=dates).astype("float32"),
        shares=pd.DataFrame({"000010": [1e6] * 80}, index=dates).astype("float32"),
    )
    features = compute_features(panel)
    days_since = features["days_since_high_60"].iloc[-1]["000010"]
    assert days_since == pytest.approx(20, abs=1)


def test_streak_resets_on_down_day():
    dates = pd.bdate_range("2024-01-02", periods=10)
    closes = [100, 101, 102, 103, 99, 100, 101, 102, 103, 104]
    frames = {
        field: pd.DataFrame({"000010": [float(value) for value in closes]}, index=dates).astype("float32")
        for field in ("open", "high", "low", "close")
    }
    frames["volume"] = pd.DataFrame({"000010": [1000.0] * 10}, index=dates).astype("float32")
    frames["value"] = frames["volume"] * frames["close"]
    from surge.panel import MarketPanel

    panel = MarketPanel(
        frames=frames,
        market_cap=pd.DataFrame({"000010": [1e11] * 10}, index=dates).astype("float32"),
        shares=pd.DataFrame({"000010": [1e6] * 10}, index=dates).astype("float32"),
    )
    streak = compute_features(panel)["streak_up"]["000010"]
    assert streak.iloc[3] == 3  # 101,102,103 연속 상승
    assert streak.iloc[4] == 0  # 하락일에 초기화
    assert streak.iloc[-1] == 5
