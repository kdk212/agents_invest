"""특징 + 라벨을 학습용 롱 포맷 데이터셋으로 조립한다.

핵심 원칙은 "학습 때 쓴 필터와 실전 추천 때 쓰는 필터가 같아야 한다"는 것이다.
그래서 유니버스 자격 판정(`eligibility_mask`)은 이 모듈 한 곳에만 존재하고,
백테스트와 매일 아침 추천이 같은 함수를 호출한다.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd

from surge.config import SurgeConfig
from surge.features import FEATURE_NAMES, compute_features
from surge.labels import LABEL_COLUMNS, compute_labels
from surge.panel import MarketPanel

LOGGER = logging.getLogger(__name__)

RANK_SUFFIX = "_r"


def eligibility_mask(panel: MarketPanel, config: SurgeConfig) -> pd.DataFrame:
    """(날짜 x 종목) 거래 가능 여부.

    - 주가 밴드: 동전주/이상 고가 제외
    - 20일 평균 거래대금: 슬리피지 방어
    - 시가총액: 극소형 부실주 제외
    - 최소 상장 이력: 특징 계산에 필요한 과거 길이 확보
    """

    close = panel.field("close")
    value = panel.field("value")

    price_ok = (close >= config.min_price) & (close <= config.max_price)
    liquidity_ok = value.rolling(20, min_periods=10).mean() >= config.min_trading_value
    cap_ok = panel.market_cap.ffill() >= config.min_market_cap
    history_ok = close.notna().cumsum() >= config.min_history_days

    mask = price_ok & liquidity_ok & cap_ok & history_ok & close.notna()
    return mask.fillna(False)


def build_dataset(
    panel: MarketPanel,
    config: SurgeConfig,
    *,
    with_labels: bool = True,
    date_step: int = 1,
    features: dict[str, pd.DataFrame] | None = None,
) -> pd.DataFrame:
    """롱 포맷 데이터셋을 만든다. 한 행 = (기준일, 종목)."""

    features = features if features is not None else compute_features(panel)
    mask = eligibility_mask(panel, config)

    if date_step > 1:
        keep_dates = panel.dates[::date_step]
        mask = mask.where(mask.index.isin(keep_dates), False)

    matrix = mask.to_numpy()
    rows, cols = np.nonzero(matrix)
    if rows.size == 0:
        raise RuntimeError("자격을 통과한 (날짜, 종목) 조합이 없습니다. 필터를 완화하세요.")

    data: dict[str, np.ndarray] = {}
    for name in FEATURE_NAMES:
        frame = features.get(name)
        if frame is None:
            continue
        data[name] = frame.to_numpy(dtype="float32")[rows, cols]

    # 기본적 분석 원자료. 백테스트가 실전과 같은 우선순위 로직을 태우려면 필요하다.
    for name, frame in panel.fundamentals.items():
        data[name] = frame.ffill().to_numpy(dtype="float32")[rows, cols]
    data["market_cap"] = panel.market_cap.ffill().to_numpy(dtype="float32")[rows, cols]

    if with_labels:
        labels = compute_labels(panel, config)
        for name in LABEL_COLUMNS:
            data[name] = labels[name].to_numpy(dtype="float32")[rows, cols]

    dataset = pd.DataFrame(data)
    dataset.insert(0, "ticker", mask.columns.to_numpy()[cols])
    dataset.insert(0, "date", mask.index.to_numpy()[rows])

    feature_columns = [name for name in FEATURE_NAMES if name in dataset.columns]
    dataset = dataset.dropna(subset=feature_columns, thresh=len(feature_columns) - 4)
    if with_labels:
        dataset = dataset.dropna(subset=["win_clean", "fwd_max_gain"])

    LOGGER.info(
        "데이터셋 %d행 (%s ~ %s, 종목 %d개)",
        len(dataset),
        pd.Timestamp(dataset["date"].min()).date() if len(dataset) else "-",
        pd.Timestamp(dataset["date"].max()).date() if len(dataset) else "-",
        dataset["ticker"].nunique() if len(dataset) else 0,
    )
    return dataset.reset_index(drop=True)


def add_cross_sectional_ranks(
    dataset: pd.DataFrame, columns: list[str] | None = None
) -> pd.DataFrame:
    """같은 날짜 안에서의 백분위 순위 컬럼을 추가한다.

    절대값 대신 당일 시장 안에서의 상대 위치를 쓰는 이유는 두 가지다. 첫째, 강세장과
    약세장에서 "20일 수익률 15%"의 의미가 완전히 다르다. 둘째, 매일 아침 상위 N개를
    고르는 방식 자체가 상대 순위 문제이므로 학습 표현도 순위여야 일치한다.
    """

    columns = columns or [name for name in FEATURE_NAMES if name in dataset.columns]
    out = dataset.copy()
    ranked = out.groupby("date", sort=False)[columns].rank(pct=True, na_option="keep")
    ranked.columns = [f"{name}{RANK_SUFFIX}" for name in columns]
    return pd.concat([out, ranked.astype("float32")], axis=1)


def rank_columns(dataset: pd.DataFrame) -> list[str]:
    return [column for column in dataset.columns if column.endswith(RANK_SUFFIX)]


def split_by_date(
    dataset: pd.DataFrame, cutoff: str
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """cutoff 이전 = 학습, 이후 = 검증. 시간 누수를 막는 유일한 분할 방식."""

    stamp = pd.Timestamp(_iso(cutoff))
    return dataset[dataset["date"] < stamp].copy(), dataset[dataset["date"] >= stamp].copy()


def _iso(value: str) -> str:
    value = str(value).replace("-", "")
    if len(value) == 8:
        return f"{value[:4]}-{value[4:6]}-{value[6:8]}"
    return str(value)
