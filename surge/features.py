"""기술적 특징 계산.

모든 특징은 기준일 D의 종가까지만 사용한다. 추천은 D+1 08:00에 나가고 체결은 D+1
시가로 가정하므로, D 이후 정보가 특징에 섞이면 그 순간 백테스트는 거짓말이 된다.
rolling 연산은 전부 과거 방향이며, shift 가 필요한 자리에는 명시적으로 shift 를 건다.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from surge.panel import MarketPanel

#: 특징 이름 -> (한글 설명, 방향 힌트). 방향 힌트는 리포트에서만 쓴다.
FEATURE_SPECS: dict[str, tuple[str, str]] = {
    "ret_5": ("5일 수익률", "단기 모멘텀"),
    "ret_10": ("10일 수익률", "단기 모멘텀"),
    "ret_20": ("20일 수익률", "중기 모멘텀"),
    "ret_60": ("60일 수익률", "중기 모멘텀"),
    "ret_120": ("120일 수익률", "장기 모멘텀"),
    "ma_dev_5": ("종가/5일선 이격", "추세"),
    "ma_dev_20": ("종가/20일선 이격", "추세"),
    "ma_dev_60": ("종가/60일선 이격", "추세"),
    "ma_dev_120": ("종가/120일선 이격", "추세"),
    "ma_align": ("이동평균 정배열 점수(0~3)", "추세"),
    "vol_20": ("20일 일간변동성", "변동성"),
    "vol_60": ("60일 일간변동성", "변동성"),
    "atr_ratio": ("ATR14/종가", "변동성"),
    "vol_ratio_5_20": ("거래량 5일/20일", "수급"),
    "vol_ratio_20_60": ("거래량 20일/60일", "수급"),
    "value_surge": ("거래대금 5일/60일 - 1", "수급"),
    "log_value_20": ("20일 평균거래대금 log10", "유동성"),
    "turnover_20": ("20일 평균 회전율", "수급"),
    "pos_60": ("60일 레인지 내 위치", "위치"),
    "pos_250": ("250일 레인지 내 위치", "위치"),
    "dd_250": ("250일 고점 대비 낙폭", "위치"),
    "dist_high_20": ("20일 고점 대비 거리", "위치"),
    "days_since_high_60": ("60일 신고가 이후 경과일", "위치"),
    "base_width_60": ("60일 박스 폭", "변동성 수축"),
    "tightness_10": ("10일 종가 변동계수", "변동성 수축"),
    "squeeze": ("20일 변동성/60일 변동성", "변동성 수축"),
    "breakout_20": ("20일 전고점 돌파 여부", "돌파"),
    "breakout_60": ("60일 전고점 돌파 여부", "돌파"),
    "gap_up": ("당일 시가 갭", "돌파"),
    "rsi_14": ("RSI(14)", "과열/침체"),
    "up_days_20": ("20일 중 상승일 비율", "추세 품질"),
    "streak_up": ("연속 상승일", "추세 품질"),
    "log_market_cap": ("시가총액 log10", "규모"),
    "log_price": ("주가 log10", "규모"),
    "market_ret_20": ("시장 20일 수익률", "시장국면"),
    "market_above_ma60": ("시장 60일선 상회 여부", "시장국면"),
}

FEATURE_NAMES: tuple[str, ...] = tuple(FEATURE_SPECS)


def compute_features(panel: MarketPanel) -> dict[str, pd.DataFrame]:
    """패널 전체에 대해 (날짜 x 종목) 특징 프레임을 만든다."""

    close = panel.field("close")
    high = panel.field("high")
    low = panel.field("low")
    volume = panel.field("volume")
    value = panel.field("value")

    prev_close = close.shift(1)
    out: dict[str, pd.DataFrame] = {}

    for window in (5, 10, 20, 60, 120):
        out[f"ret_{window}"] = close / close.shift(window) - 1

    ma5 = close.rolling(5, min_periods=3).mean()
    ma20 = close.rolling(20, min_periods=10).mean()
    ma60 = close.rolling(60, min_periods=30).mean()
    ma120 = close.rolling(120, min_periods=60).mean()
    out["ma_dev_5"] = close / ma5 - 1
    out["ma_dev_20"] = close / ma20 - 1
    out["ma_dev_60"] = close / ma60 - 1
    out["ma_dev_120"] = close / ma120 - 1
    out["ma_align"] = (
        (ma5 > ma20).astype("float32")
        + (ma20 > ma60).astype("float32")
        + (ma60 > ma120).astype("float32")
    )

    daily = close.pct_change(fill_method=None)
    vol_20 = daily.rolling(20, min_periods=10).std()
    vol_60 = daily.rolling(60, min_periods=30).std()
    out["vol_20"] = vol_20
    out["vol_60"] = vol_60
    out["squeeze"] = vol_20 / vol_60.replace(0, np.nan)

    true_range = pd.DataFrame(
        np.fmax(
            np.fmax((high - low).to_numpy(), (high - prev_close).abs().to_numpy()),
            (low - prev_close).abs().to_numpy(),
        ),
        index=close.index,
        columns=close.columns,
    )
    out["atr_ratio"] = true_range.rolling(14, min_periods=7).mean() / close.replace(0, np.nan)

    vol_ma5 = volume.rolling(5, min_periods=3).mean()
    vol_ma20 = volume.rolling(20, min_periods=10).mean()
    vol_ma60 = volume.rolling(60, min_periods=30).mean()
    out["vol_ratio_5_20"] = vol_ma5 / vol_ma20.replace(0, np.nan)
    out["vol_ratio_20_60"] = vol_ma20 / vol_ma60.replace(0, np.nan)

    value_ma5 = value.rolling(5, min_periods=3).mean()
    value_ma20 = value.rolling(20, min_periods=10).mean()
    value_ma60 = value.rolling(60, min_periods=30).mean()
    out["value_surge"] = value_ma5 / value_ma60.replace(0, np.nan) - 1
    out["log_value_20"] = np.log10(value_ma20.clip(lower=1))

    shares = panel.shares.ffill()
    out["turnover_20"] = vol_ma20 / shares.replace(0, np.nan)

    max_60 = high.rolling(60, min_periods=30).max()
    min_60 = low.rolling(60, min_periods=30).min()
    max_250 = high.rolling(250, min_periods=120).max()
    min_250 = low.rolling(250, min_periods=120).min()
    max_20 = high.rolling(20, min_periods=10).max()
    span_60 = (max_60 - min_60).replace(0, np.nan)
    span_250 = (max_250 - min_250).replace(0, np.nan)
    out["pos_60"] = (close - min_60) / span_60
    out["pos_250"] = (close - min_250) / span_250
    out["dd_250"] = close / max_250.replace(0, np.nan) - 1
    out["dist_high_20"] = close / max_20.replace(0, np.nan) - 1
    out["base_width_60"] = span_60 / min_60.replace(0, np.nan)
    out["days_since_high_60"] = _days_since_new_high(close, max_60)

    rolling_mean_10 = close.rolling(10, min_periods=6).mean()
    out["tightness_10"] = close.rolling(10, min_periods=6).std() / rolling_mean_10.replace(0, np.nan)

    out["breakout_20"] = (close > max_20.shift(1)).astype("float32")
    out["breakout_60"] = (close > max_60.shift(1)).astype("float32")
    out["gap_up"] = panel.field("open") / prev_close.replace(0, np.nan) - 1

    out["rsi_14"] = _rsi(close, 14)

    up = (close > prev_close).astype("float32")
    out["up_days_20"] = up.rolling(20, min_periods=10).mean()
    out["streak_up"] = _streak(up)

    out["log_market_cap"] = np.log10(panel.market_cap.ffill().clip(lower=1))
    out["log_price"] = np.log10(close.clip(lower=1))

    market_ret_20, market_above_ma60 = _market_regime(close)
    out["market_ret_20"] = _broadcast(market_ret_20, close)
    out["market_above_ma60"] = _broadcast(market_above_ma60, close)

    for name in out:
        out[name] = out[name].replace([np.inf, -np.inf], np.nan).astype("float32")
    return {name: out[name] for name in FEATURE_NAMES if name in out}


def features_asof(panel: MarketPanel, day: str) -> pd.DataFrame:
    """특정 기준일 하루치 특징을 (종목 x 특징) 프레임으로 반환."""

    stamp = pd.Timestamp(_iso(day))
    trimmed = panel.slice_until(day)
    if len(trimmed.dates) == 0:
        raise RuntimeError(f"{day} 이전 데이터가 없습니다.")
    if trimmed.dates[-1] != stamp:
        raise RuntimeError(f"{day}는 거래일이 아니거나 패널에 없습니다.")
    features = compute_features(trimmed)
    return pd.DataFrame({name: frame.iloc[-1] for name, frame in features.items()})


def _days_since_new_high(close: pd.DataFrame, rolling_max: pd.DataFrame) -> pd.DataFrame:
    """마지막으로 신고가를 낸 이후 경과 거래일 수 (전 종목 벡터 연산)."""

    is_high = (close >= rolling_max) & rolling_max.notna()
    positions = np.arange(len(close), dtype="float32")[:, None]
    marked = pd.DataFrame(
        np.where(is_high.to_numpy(), positions, np.nan),
        index=close.index,
        columns=close.columns,
    ).ffill()
    return pd.DataFrame(
        positions - marked.to_numpy(), index=close.index, columns=close.columns
    )


def _streak(up: pd.DataFrame) -> pd.DataFrame:
    """연속 상승일 수. up 이 0인 날 누적을 초기화한다."""

    cumulative = up.cumsum()
    reset = cumulative.where(up == 0).ffill().fillna(0)
    return cumulative - reset


def _rsi(close: pd.DataFrame, window: int) -> pd.DataFrame:
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = (-delta).clip(lower=0)
    avg_gain = gain.ewm(alpha=1 / window, min_periods=window, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / window, min_periods=window, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100 - 100 / (1 + rs)
    return rsi.where(avg_loss != 0, 100.0)


def _market_regime(close: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """전 종목 중위 수익률로 만든 시장 대용 지수의 국면 지표."""

    daily = close.pct_change(fill_method=None)
    breadth = daily.median(axis=1, skipna=True).fillna(0.0)
    index = (1 + breadth).cumprod()
    ret_20 = index / index.shift(20) - 1
    above = (index > index.rolling(60, min_periods=30).mean()).astype("float32")
    return ret_20, above


def _broadcast(series: pd.Series, template: pd.DataFrame) -> pd.DataFrame:
    values = series.reindex(template.index).to_numpy(dtype="float32")[:, None]
    return pd.DataFrame(
        np.repeat(values, len(template.columns), axis=1),
        index=template.index,
        columns=template.columns,
    )


def _iso(value: str) -> str:
    value = str(value).replace("-", "")
    return f"{value[:4]}-{value[4:6]}-{value[6:8]}"
