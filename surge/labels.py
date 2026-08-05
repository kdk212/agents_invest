"""미래 라벨 생성.

라벨의 정의가 시스템 전체의 정직성을 결정한다. 여기서 쓰는 정의는 다음과 같다.

- 기준일 D 종가까지의 정보로 후보를 뽑는다.
- 다음 거래일 D+1 **시가**에 매수한 것으로 본다. (08:00 추천 -> 09:00 시가 체결)
- D+1 부터 `horizon_days` 거래일 동안의 고가/저가 경로를 본다.
- `win_raw`  : 기간 내 고가 기준 +30% 도달
- `win_clean`: 손절선보다 **먼저** +30%에 도달 (같은 날 둘 다 닿으면 손절 우선으로 간주)
- `days_to_target`: 진입일(D+1)로부터 목표 도달까지의 거래일 수. 진입 당일 도달이면 0.
  미도달이면 결측.

`win_clean` 이 실제로 손에 쥘 수 있는 성과에 가깝다. 모델 학습과 성과 보고는 모두
`win_clean` 을 기본으로 쓴다.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from surge.config import SurgeConfig
from surge.panel import MarketPanel

LABEL_COLUMNS = (
    "entry_price",
    "fwd_max_gain",
    "fwd_max_drawdown",
    "fwd_return",
    "fwd_return_long",
    "days_to_target",
    "win_raw",
    "win_clean",
)


def compute_labels(panel: MarketPanel, config: SurgeConfig) -> dict[str, pd.DataFrame]:
    """전 종목/전 날짜에 대한 미래 라벨 프레임을 만든다."""

    horizon = int(config.horizon_days)
    open_ = panel.field("open")
    high = panel.field("high")
    low = panel.field("low")
    close = panel.field("close")

    entry = open_.shift(-1)
    entry = entry.where(entry > 0)

    fwd_max_high = _forward_rolling(high, horizon, "max")
    fwd_min_low = _forward_rolling(low, horizon, "min")
    fwd_close = close.shift(-horizon)
    fwd_close_long = close.shift(-horizon * 3)

    labels: dict[str, pd.DataFrame] = {
        "entry_price": entry,
        "fwd_max_gain": fwd_max_high / entry - 1,
        "fwd_max_drawdown": fwd_min_low / entry - 1,
        "fwd_return": fwd_close / entry - 1,
        "fwd_return_long": fwd_close_long / entry - 1,
    }

    steps_to_target, steps_to_stop = _first_touch(
        high, low, entry, target=config.target_gain, stop=config.stop_loss, horizon=horizon
    )
    # 내부 비교는 기준일로부터의 스텝으로, 외부 노출은 **진입일로부터의 보유일**로 맞춘다.
    # 진입은 기준일 다음 거래일이므로 스텝 1이 곧 진입 당일이다.
    labels["days_to_target"] = steps_to_target - 1
    labels["win_raw"] = (labels["fwd_max_gain"] >= config.target_gain).astype("float32")
    labels["win_clean"] = (steps_to_target < steps_to_stop).astype("float32")

    # 미래 구간이 잘린 날짜는 라벨을 만들 수 없다.
    valid = _horizon_available(close, horizon)
    for name in ("fwd_max_gain", "fwd_max_drawdown", "fwd_return", "win_raw", "win_clean"):
        labels[name] = labels[name].where(valid)
    labels["days_to_target"] = labels["days_to_target"].where(valid)

    for name, frame in labels.items():
        labels[name] = frame.replace([np.inf, -np.inf], np.nan).astype("float32")
    return labels


def base_rate(labels: dict[str, pd.DataFrame], column: str = "win_clean") -> float:
    """전체 표본에서 목표 달성 사건이 얼마나 흔한지(기저 확률)."""

    values = labels[column].to_numpy(dtype="float32").ravel()
    values = values[~np.isnan(values)]
    if values.size == 0:
        return 0.0
    return float(values.mean())


def _forward_rolling(frame: pd.DataFrame, horizon: int, how: str) -> pd.DataFrame:
    """행 i 에서 i+1 ~ i+horizon 구간의 max/min."""

    reversed_frame = frame.iloc[::-1]
    rolled = getattr(reversed_frame.rolling(horizon, min_periods=1), how)()
    forward_inclusive = rolled.iloc[::-1]
    return forward_inclusive.shift(-1)


def _first_touch(
    high: pd.DataFrame,
    low: pd.DataFrame,
    entry: pd.DataFrame,
    *,
    target: float,
    stop: float,
    horizon: int,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """목표가와 손절가에 각각 며칠째에 처음 닿는지 (미도달은 inf)."""

    target_price = entry * (1 + target)
    stop_price = entry * (1 - stop)
    infinite = np.float32(np.inf)
    hit_target = pd.DataFrame(infinite, index=high.index, columns=high.columns, dtype="float32")
    hit_stop = hit_target.copy()

    for step in range(1, horizon + 1):
        future_high = high.shift(-step)
        future_low = low.shift(-step)
        target_now = (future_high >= target_price).fillna(False)
        stop_now = (future_low <= stop_price).fillna(False)
        hit_target = hit_target.mask(target_now & np.isinf(hit_target), np.float32(step))
        hit_stop = hit_stop.mask(stop_now & np.isinf(hit_stop), np.float32(step))

    return hit_target, hit_stop


def _horizon_available(close: pd.DataFrame, horizon: int) -> pd.DataFrame:
    """해당 행 이후 horizon 거래일이 패널 안에 실제로 존재하는지."""

    row_ok = np.zeros(len(close), dtype=bool)
    if len(close) > horizon:
        row_ok[: len(close) - horizon] = True
    mask = pd.DataFrame(
        np.repeat(row_ok[:, None], len(close.columns), axis=1),
        index=close.index,
        columns=close.columns,
    )
    return mask & close.notna()
