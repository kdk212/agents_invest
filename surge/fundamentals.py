"""기본적 분석 기반 보유가치 점수.

목적이 분명하다. **한 달 안에 30%가 안 나와도 계속 들고 있을 만한 회사인가**를 점수로
바꾼다. 그래서 성장성 예측이 아니라 하방 방어에 무게를 둔다.

- 가치 (PBR/PER): 청산가치 대비 얼마나 싸게 사는가. 떨어져도 버틸 바닥이 있는가.
- 이익 (EPS, ROE 대용): 돈을 버는 회사인가. 적자기업은 시간이 적이다.
- 배당: 기다리는 동안 받는 것이 있는가.
- 규모/유동성: 못 파는 상황에 몰릴 위험이 낮은가.
- 안정성: 변동성이 과하지 않은가.

점수는 그날 후보군 안에서의 상대 백분위로 만든다. 절대 기준(PBR 1.0 이하 등)은 업종과
금리 국면에 따라 의미가 바뀌지만, 상대 순위는 매일 일관된 뜻을 갖는다.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from surge.config import SurgeConfig
from surge.panel import MarketPanel

COMPONENT_WEIGHTS: dict[str, float] = {
    "value_pbr": 0.24,
    "value_per": 0.14,
    "quality_roe": 0.20,
    "earnings_positive": 0.10,
    "dividend": 0.10,
    "size": 0.11,
    "stability": 0.11,
}

#: PBR 이 이 밑이면 저평가가 아니라 부실 신호일 가능성을 함께 본다.
DISTRESS_PBR = 0.30
OVERVALUED_PBR = 8.0
OVERVALUED_PER = 100.0


@dataclass
class FundamentalInputs:
    fundamentals: pd.DataFrame
    market_cap: pd.Series
    volatility: pd.Series
    liquidity: pd.Series


def holding_value_scores(inputs: FundamentalInputs, config: SurgeConfig) -> pd.DataFrame:
    """후보별 보유가치 점수(0~100)와 구성요소를 만든다."""

    frame = inputs.fundamentals.copy()
    for column in ("per", "pbr", "eps", "bps", "div", "dps"):
        if column not in frame.columns:
            frame[column] = np.nan
        frame[column] = pd.to_numeric(frame[column], errors="coerce")

    frame["market_cap"] = pd.to_numeric(inputs.market_cap.reindex(frame.index), errors="coerce")
    frame["volatility"] = pd.to_numeric(inputs.volatility.reindex(frame.index), errors="coerce")
    frame["liquidity"] = pd.to_numeric(inputs.liquidity.reindex(frame.index), errors="coerce")

    frame["roe"] = np.where(frame["bps"] > 0, frame["eps"] / frame["bps"], np.nan)
    frame["book_value_ratio"] = np.where(frame["pbr"] > 0, 1.0 / frame["pbr"], np.nan)

    components = pd.DataFrame(index=frame.index)

    # 가치: PBR 이 낮을수록 좋되, 부실 구간은 점수를 깎는다.
    pbr = frame["pbr"].where(frame["pbr"] > 0)
    components["value_pbr"] = _percentile(-pbr)
    distress = frame["pbr"].notna() & (frame["pbr"] < DISTRESS_PBR)
    components.loc[distress, "value_pbr"] = components.loc[distress, "value_pbr"] * 0.5

    # 가치: PER 은 흑자기업 안에서만 의미가 있다. 적자는 0점.
    per = frame["per"].where(frame["per"] > 0)
    components["value_per"] = _percentile(-per).fillna(0.0)
    components.loc[frame["eps"] <= 0, "value_per"] = 0.0

    components["quality_roe"] = _percentile(frame["roe"])
    components["earnings_positive"] = (frame["eps"] > 0).astype(float)
    components["dividend"] = _percentile(frame["div"].fillna(0.0))
    components["size"] = _percentile(np.log10(frame["market_cap"].clip(lower=1)))

    stability = _percentile(-frame["volatility"]) * 0.6 + _percentile(frame["liquidity"]) * 0.4
    components["stability"] = stability

    # 결측은 중립(0.4)으로. 자료가 없다고 우대하지도, 과도하게 처벌하지도 않는다.
    components = components.fillna(0.40)

    score = sum(components[name] * weight for name, weight in COMPONENT_WEIGHTS.items())
    frame["holding_value_score"] = (score * 100).clip(0, 100).astype(float)
    for name in COMPONENT_WEIGHTS:
        frame[f"hv_{name}"] = (components[name] * 100).round(1)

    frame["fundamental_flags"] = _flags(frame)
    frame["fundamental_summary"] = frame.apply(_summary, axis=1)
    return frame


def holding_value_from_panel(
    panel: MarketPanel, day: str, tickers: pd.Index, config: SurgeConfig
) -> pd.DataFrame:
    """패널에서 기준일 재무 스냅샷을 뽑아 보유가치 점수를 만든다."""

    stamp = pd.Timestamp(_iso(day))
    fundamentals = pd.DataFrame(index=tickers)
    for name, frame in panel.fundamentals.items():
        series = frame.loc[frame.index <= stamp]
        # 재무지표는 며칠 간격으로 샘플링하므로 마지막 관측치를 끌어온다.
        fundamentals[name] = (
            series.ffill().iloc[-1].reindex(tickers) if len(series) else np.nan
        )

    close = panel.field("close")
    value = panel.field("value")
    window = close.loc[close.index <= stamp]
    value_window = value.loc[value.index <= stamp]
    volatility = window.pct_change(fill_method=None).tail(60).std().reindex(tickers)
    liquidity = np.log10(value_window.tail(20).mean().clip(lower=1)).reindex(tickers)
    market_cap = panel.market_cap.loc[panel.market_cap.index <= stamp].ffill()
    market_cap = (
        market_cap.iloc[-1].reindex(tickers) if len(market_cap) else pd.Series(np.nan, index=tickers)
    )

    return holding_value_scores(
        FundamentalInputs(
            fundamentals=fundamentals,
            market_cap=market_cap,
            volatility=volatility,
            liquidity=liquidity,
        ),
        config,
    )


def _percentile(series: pd.Series | np.ndarray) -> pd.Series:
    values = pd.Series(series) if not isinstance(series, pd.Series) else series
    values = values.replace([np.inf, -np.inf], np.nan)
    if values.notna().sum() <= 1:
        return pd.Series(np.nan, index=values.index)
    return values.rank(pct=True, na_option="keep")


def _flags(frame: pd.DataFrame) -> pd.Series:
    flags: list[str] = []
    for _, row in frame.iterrows():
        current: list[str] = []
        eps = row.get("eps")
        pbr = row.get("pbr")
        per = row.get("per")
        div = row.get("div")
        if pd.notna(eps) and eps <= 0:
            current.append("적자")
        if pd.notna(pbr) and pbr < DISTRESS_PBR:
            current.append("PBR 극단저평가(부실 확인 필요)")
        if pd.notna(pbr) and pbr > OVERVALUED_PBR:
            current.append("PBR 과열")
        if pd.notna(per) and per > OVERVALUED_PER:
            current.append("PER 과열")
        if pd.isna(div) or float(div or 0) <= 0:
            current.append("무배당")
        if pd.isna(eps) and pd.isna(pbr):
            current.append("재무자료 없음")
        flags.append(", ".join(current))
    return pd.Series(flags, index=frame.index)


def _summary(row: pd.Series) -> str:
    parts: list[str] = []
    if pd.notna(row.get("pbr")):
        parts.append(f"PBR {row['pbr']:.2f}")
    if pd.notna(row.get("per")) and row.get("per", 0) > 0:
        parts.append(f"PER {row['per']:.1f}")
    if pd.notna(row.get("roe")):
        parts.append(f"ROE(추정) {row['roe'] * 100:.1f}%")
    if pd.notna(row.get("div")) and float(row.get("div") or 0) > 0:
        parts.append(f"배당 {row['div']:.2f}%")
    cap = row.get("market_cap")
    if pd.notna(cap) and cap > 0:
        parts.append(f"시총 {cap / 1e8:,.0f}억")
    return " / ".join(parts) if parts else "재무자료 미확보"


def component_table() -> list[dict[str, Any]]:
    """문서/대시보드용 가중치 설명."""

    korean = {
        "value_pbr": "PBR 저평가",
        "value_per": "PER 저평가(흑자 한정)",
        "quality_roe": "ROE(EPS/BPS 추정)",
        "earnings_positive": "흑자 여부",
        "dividend": "배당수익률",
        "size": "시가총액",
        "stability": "저변동성 + 유동성",
    }
    return [
        {"component": name, "korean": korean[name], "weight": weight}
        for name, weight in COMPONENT_WEIGHTS.items()
    ]


def _iso(value: str) -> str:
    value = str(value).replace("-", "")
    return f"{value[:4]}-{value[4:6]}-{value[6:8]}"
