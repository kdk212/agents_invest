"""보유가치 점수 검증.

"한 달 안에 30%가 안 나와도 들고 있을 만한가"를 점수가 실제로 반영하는지 본다.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from surge.config import load_config
from surge.fundamentals import COMPONENT_WEIGHTS, FundamentalInputs, holding_value_scores


@pytest.fixture()
def config():
    return load_config({})


def _inputs(rows: dict[str, dict[str, float]]) -> FundamentalInputs:
    frame = pd.DataFrame(rows).T
    frame.index.name = "ticker"
    return FundamentalInputs(
        fundamentals=frame[["per", "pbr", "eps", "bps", "div", "dps"]],
        market_cap=frame["market_cap"],
        volatility=frame["volatility"],
        liquidity=frame["liquidity"],
    )


def test_profitable_cheap_company_outranks_loss_making_expensive_one(config):
    inputs = _inputs(
        {
            "000010": {  # 흑자 + 저PBR + 배당 + 대형
                "per": 6.0, "pbr": 0.6, "eps": 3000, "bps": 30000, "div": 3.5, "dps": 700,
                "market_cap": 5.0e12, "volatility": 0.018, "liquidity": 10.5,
            },
            "000020": {  # 적자 + 고PBR + 무배당 + 소형
                "per": 0.0, "pbr": 11.0, "eps": -500, "bps": 2000, "div": 0.0, "dps": 0,
                "market_cap": 8.0e10, "volatility": 0.062, "liquidity": 8.6,
            },
            "000030": {  # 중간
                "per": 18.0, "pbr": 2.0, "eps": 900, "bps": 9000, "div": 0.8, "dps": 90,
                "market_cap": 6.0e11, "volatility": 0.031, "liquidity": 9.6,
            },
        }
    )
    scored = holding_value_scores(inputs, config)

    assert scored.loc["000010", "holding_value_score"] > scored.loc["000030", "holding_value_score"]
    assert scored.loc["000030", "holding_value_score"] > scored.loc["000020", "holding_value_score"]


def test_loss_making_company_is_flagged(config):
    inputs = _inputs(
        {
            "000010": {
                "per": 0.0, "pbr": 3.0, "eps": -200, "bps": 1000, "div": 0.0, "dps": 0,
                "market_cap": 1.0e11, "volatility": 0.04, "liquidity": 9.0,
            },
            "000020": {
                "per": 10.0, "pbr": 1.0, "eps": 500, "bps": 5000, "div": 2.0, "dps": 100,
                "market_cap": 2.0e11, "volatility": 0.02, "liquidity": 9.5,
            },
        }
    )
    scored = holding_value_scores(inputs, config)

    assert "적자" in scored.loc["000010", "fundamental_flags"]
    assert "무배당" in scored.loc["000010", "fundamental_flags"]
    assert scored.loc["000010", "hv_value_per"] == 0.0
    assert "적자" not in scored.loc["000020", "fundamental_flags"]


def test_distress_level_pbr_is_penalised_not_rewarded(config):
    """PBR 0.1 은 저평가라기보다 부실 신호일 수 있으므로 만점을 주면 안 된다."""

    inputs = _inputs(
        {
            "000010": {  # 극단적 저PBR
                "per": 3.0, "pbr": 0.10, "eps": 100, "bps": 10000, "div": 0.0, "dps": 0,
                "market_cap": 5.0e10, "volatility": 0.05, "liquidity": 8.5,
            },
            "000020": {  # 건전한 저평가
                "per": 6.0, "pbr": 0.7, "eps": 2000, "bps": 20000, "div": 3.0, "dps": 500,
                "market_cap": 1.0e12, "volatility": 0.02, "liquidity": 10.0,
            },
            "000030": {
                "per": 25.0, "pbr": 3.5, "eps": 400, "bps": 4000, "div": 0.5, "dps": 20,
                "market_cap": 3.0e11, "volatility": 0.035, "liquidity": 9.2,
            },
        }
    )
    scored = holding_value_scores(inputs, config)

    assert "PBR 극단저평가" in scored.loc["000010", "fundamental_flags"]
    # 최고 PBR 점수(100)를 그대로 받지 못하고 절반으로 깎인다.
    assert scored.loc["000010", "hv_value_pbr"] <= 55.0


def test_missing_fundamentals_stay_neutral(config):
    inputs = _inputs(
        {
            "000010": {
                "per": np.nan, "pbr": np.nan, "eps": np.nan, "bps": np.nan,
                "div": np.nan, "dps": np.nan,
                "market_cap": 3.0e11, "volatility": 0.03, "liquidity": 9.0,
            },
            "000020": {
                "per": 8.0, "pbr": 0.9, "eps": 1500, "bps": 15000, "div": 2.5, "dps": 300,
                "market_cap": 9.0e11, "volatility": 0.02, "liquidity": 10.0,
            },
        }
    )
    scored = holding_value_scores(inputs, config)

    assert "재무자료 없음" in scored.loc["000010", "fundamental_flags"]
    score = scored.loc["000010", "holding_value_score"]
    assert 0 < score < 100
    assert score < scored.loc["000020", "holding_value_score"]


def test_component_weights_sum_to_one():
    assert sum(COMPONENT_WEIGHTS.values()) == pytest.approx(1.0, abs=1e-9)
