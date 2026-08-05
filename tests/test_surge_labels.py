"""라벨 정의 검증.

라벨이 틀리면 그 뒤의 모든 숫자가 거짓말이 된다. 그래서 손으로 만든 패널로
경로 판정(목표 선도달 vs 손절 선도달)을 직접 확인한다.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from surge.config import load_config
from surge.labels import compute_labels
from surge.panel import MarketPanel

HORIZON = 21


def _panel(spec: dict[str, dict[str, list[float]]], n_days: int = 30) -> MarketPanel:
    dates = pd.bdate_range("2024-01-02", periods=n_days)
    tickers = sorted(spec)
    frames = {}
    for field in ("open", "high", "low", "close", "volume", "value"):
        data = {}
        for ticker in tickers:
            series = spec[ticker].get(field)
            if series is None:
                series = [100.0] * n_days if field != "volume" else [1000.0] * n_days
            data[ticker] = list(series) + [series[-1]] * (n_days - len(series))
        frames[field] = pd.DataFrame(data, index=dates, columns=tickers).astype("float32")
    cap = pd.DataFrame(1.0e11, index=dates, columns=tickers, dtype="float32")
    shares = pd.DataFrame(1.0e6, index=dates, columns=tickers, dtype="float32")
    return MarketPanel(frames=frames, market_cap=cap, shares=shares)


@pytest.fixture()
def config():
    return load_config({"horizon_days": HORIZON, "target_gain": 0.30, "stop_loss": 0.12})


def test_target_before_stop_counts_as_clean_win(config):
    """3일째 +40% 고가 -> 목표 선도달."""

    high = [100.0] * 30
    high[3] = 140.0
    panel = _panel({"000010": {"high": high}})
    labels = compute_labels(panel, config)

    assert labels["win_raw"].iloc[0]["000010"] == 1.0
    assert labels["win_clean"].iloc[0]["000010"] == 1.0
    # 기준일 0의 진입은 인덱스 1의 시가, 목표 도달은 인덱스 3 -> 2스텝 뒤
    assert labels["days_to_target"].iloc[0]["000010"] == 2.0


def test_stop_before_target_is_not_a_win(config):
    """손절선을 먼저 건드리면 나중에 +40%가 나와도 패배로 센다."""

    low = [100.0] * 30
    low[2] = 80.0  # -20%, 손절선(-12%) 이탈
    high = [100.0] * 30
    high[6] = 145.0
    panel = _panel({"000020": {"high": high, "low": low}})
    labels = compute_labels(panel, config)

    assert labels["win_raw"].iloc[0]["000020"] == 1.0
    assert labels["win_clean"].iloc[0]["000020"] == 0.0


def test_no_move_is_neither_win_nor_stop(config):
    panel = _panel({"000030": {}})
    labels = compute_labels(panel, config)

    assert labels["win_raw"].iloc[0]["000030"] == 0.0
    assert labels["win_clean"].iloc[0]["000030"] == 0.0
    assert np.isnan(labels["days_to_target"].iloc[0]["000030"])


def test_entry_uses_next_day_open_not_todays_close(config):
    """추천은 종가 기준, 체결은 다음날 시가. 갭 상승분은 수익에 포함되지 않아야 한다."""

    open_ = [100.0] * 30
    open_[1] = 120.0  # 다음날 20% 갭 상승
    high = [100.0] * 30
    high[1] = 125.0
    panel = _panel({"000040": {"open": open_, "high": high}})
    labels = compute_labels(panel, config)

    assert labels["entry_price"].iloc[0]["000040"] == pytest.approx(120.0, rel=1e-4)
    # 고가 125는 진입가 120 대비 +4.2% 이지 +25% 가 아니다.
    assert labels["fwd_max_gain"].iloc[0]["000040"] == pytest.approx(125 / 120 - 1, rel=1e-3)


def test_rows_without_full_horizon_are_masked(config):
    panel = _panel({"000050": {}}, n_days=30)
    labels = compute_labels(panel, config)

    # 마지막 HORIZON 개 행은 미래 구간이 없으므로 라벨이 없어야 한다.
    assert labels["win_clean"].iloc[-HORIZON:].isna().all().all()
    assert labels["win_clean"].iloc[0].notna().all()
