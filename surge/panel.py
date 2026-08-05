"""일별 스냅샷을 (날짜 x 종목) 와이드 패널로 조립한다.

특징 계산과 라벨링은 전부 이 와이드 패널 위에서 벡터 연산으로 이루어진다. 종목별
루프를 돌지 않기 때문에 전 종목 x 수년치를 다뤄도 수십 초 수준으로 끝난다.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from surge.config import SurgeConfig
from surge.datasource import DataSource

LOGGER = logging.getLogger(__name__)

PRICE_FIELDS = ("open", "high", "low", "close", "volume", "value")


@dataclass
class MarketPanel:
    """와이드 가격 패널 + 시점별 메타데이터."""

    frames: dict[str, pd.DataFrame]
    market_cap: pd.DataFrame
    shares: pd.DataFrame
    fundamentals: dict[str, pd.DataFrame] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)
    markets: dict[str, str] = field(default_factory=dict)

    @property
    def dates(self) -> pd.DatetimeIndex:
        return self.frames["close"].index

    @property
    def tickers(self) -> pd.Index:
        return self.frames["close"].columns

    def field(self, name: str) -> pd.DataFrame:
        return self.frames[name]

    def slice_until(self, day: str) -> "MarketPanel":
        """day(포함) 이하만 남긴 패널. 미래 정보 유입을 구조적으로 차단한다."""

        cutoff = pd.Timestamp(_iso(day))
        return MarketPanel(
            frames={key: value.loc[value.index <= cutoff] for key, value in self.frames.items()},
            market_cap=self.market_cap.loc[self.market_cap.index <= cutoff],
            shares=self.shares.loc[self.shares.index <= cutoff],
            fundamentals={
                key: value.loc[value.index <= cutoff] for key, value in self.fundamentals.items()
            },
            names=self.names,
            markets=self.markets,
        )

    def save(self, directory: str | Path) -> None:
        path = Path(directory)
        path.mkdir(parents=True, exist_ok=True)
        for name, frame in self.frames.items():
            frame.to_pickle(path / f"price_{name}.pkl")
        self.market_cap.to_pickle(path / "market_cap.pkl")
        self.shares.to_pickle(path / "shares.pkl")
        for name, frame in self.fundamentals.items():
            frame.to_pickle(path / f"fundamental_{name}.pkl")
        pd.Series(self.names).to_pickle(path / "names.pkl")
        pd.Series(self.markets).to_pickle(path / "markets.pkl")

    @classmethod
    def load(cls, directory: str | Path) -> "MarketPanel":
        path = Path(directory)
        frames = {name: pd.read_pickle(path / f"price_{name}.pkl") for name in PRICE_FIELDS}
        fundamentals = {
            file.stem.replace("fundamental_", ""): pd.read_pickle(file)
            for file in path.glob("fundamental_*.pkl")
        }
        names = pd.read_pickle(path / "names.pkl").to_dict() if (path / "names.pkl").exists() else {}
        markets = (
            pd.read_pickle(path / "markets.pkl").to_dict() if (path / "markets.pkl").exists() else {}
        )
        return cls(
            frames=frames,
            market_cap=pd.read_pickle(path / "market_cap.pkl"),
            shares=pd.read_pickle(path / "shares.pkl"),
            fundamentals=fundamentals,
            names=names,
            markets=markets,
        )


def build_panel(
    source: DataSource,
    start: str,
    end: str,
    config: SurgeConfig,
    *,
    progress_every: int = 60,
) -> MarketPanel:
    """[start, end] 구간의 전 종목 패널을 만든다."""

    days = source.trading_days(start, end)
    if not days:
        raise RuntimeError(f"거래일을 찾지 못했습니다: {start}~{end}")

    price_rows: dict[str, dict[pd.Timestamp, pd.Series]] = {name: {} for name in PRICE_FIELDS}
    cap_rows: dict[pd.Timestamp, pd.Series] = {}
    share_rows: dict[pd.Timestamp, pd.Series] = {}
    fundamental_rows: dict[str, dict[pd.Timestamp, pd.Series]] = {}
    markets: dict[str, str] = {}

    fundamental_days = _sample_days(days, config.fundamental_refresh_days)

    for position, day in enumerate(days):
        stamp = pd.Timestamp(_iso(day))
        ohlcv = source.ohlcv_snapshot(day)
        if ohlcv is None or ohlcv.empty:
            LOGGER.warning("OHLCV 없음, 건너뜀: %s", day)
            continue
        for name in PRICE_FIELDS:
            if name in ohlcv.columns:
                price_rows[name][stamp] = pd.to_numeric(ohlcv[name], errors="coerce")
        if "market" in ohlcv.columns:
            markets.update(ohlcv["market"].astype(str).to_dict())

        cap = source.cap_snapshot(day)
        if cap is not None and not cap.empty:
            if "market_cap" in cap.columns:
                cap_rows[stamp] = pd.to_numeric(cap["market_cap"], errors="coerce")
            if "shares" in cap.columns:
                share_rows[stamp] = pd.to_numeric(cap["shares"], errors="coerce")

        if day in fundamental_days:
            fundamental = source.fundamental_snapshot(day)
            if fundamental is not None and not fundamental.empty:
                for column in fundamental.columns:
                    fundamental_rows.setdefault(column, {})[stamp] = pd.to_numeric(
                        fundamental[column], errors="coerce"
                    )

        if progress_every and position % progress_every == 0:
            LOGGER.info("패널 구축 %s (%d/%d)", day, position + 1, len(days))

    frames = {name: _to_frame(rows) for name, rows in price_rows.items()}
    if frames["close"].empty:
        raise RuntimeError("종가 패널이 비었습니다. 데이터 소스를 확인하세요.")

    tickers = _static_universe(frames["close"], source, days[-1], config)
    frames = {name: _align(frame, frames["close"].index, tickers) for name, frame in frames.items()}

    panel = MarketPanel(
        frames=frames,
        market_cap=_align(_to_frame(cap_rows), frames["close"].index, tickers),
        shares=_align(_to_frame(share_rows), frames["close"].index, tickers),
        fundamentals={
            name: _align(_to_frame(rows), frames["close"].index, tickers)
            for name, rows in fundamental_rows.items()
        },
        names=source.ticker_names(days[-1]),
        markets=markets or source.market_of(days[-1]),
    )
    LOGGER.info("패널 완료: %d 거래일 x %d 종목", len(panel.dates), len(panel.tickers))
    return panel


def _to_frame(rows: dict[pd.Timestamp, pd.Series]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame()
    frame = pd.DataFrame(rows).T.sort_index()
    frame.index = pd.DatetimeIndex(frame.index)
    frame.columns = frame.columns.astype(str).str.zfill(6)
    return frame.astype("float32")


def _align(frame: pd.DataFrame, index: pd.DatetimeIndex, tickers: pd.Index) -> pd.DataFrame:
    if frame.empty:
        return pd.DataFrame(np.nan, index=index, columns=tickers, dtype="float32")
    out = frame.reindex(index=index, columns=tickers)
    # 시총/재무는 샘플링 간격이 있으므로 앞으로 채운다. 가격은 결측이면 결측으로 둔다.
    return out.astype("float32")


def _static_universe(
    close: pd.DataFrame, source: DataSource, day: str, config: SurgeConfig
) -> pd.Index:
    """종목명/코드만으로 판정 가능한 정적 제외 규칙을 적용한다.

    시가총액, 거래대금 같은 시점 의존 필터는 선별 단계에서 다시 적용된다.
    """

    tickers = close.columns
    names = source.ticker_names(day) or {}
    keep = []
    patterns = tuple(pattern.upper() for pattern in config.exclude_name_patterns)
    for ticker in tickers:
        name = str(names.get(ticker, "")).strip()
        upper = name.upper()
        if name and any(pattern in upper for pattern in patterns):
            continue
        if config.exclude_preferred and ticker[-1] != "0":
            continue
        keep.append(ticker)
    if not keep:
        return tickers
    return pd.Index(keep, name="ticker")


def _sample_days(days: list[str], step: int) -> set[str]:
    if step <= 1:
        return set(days)
    sampled = set(days[::step])
    sampled.add(days[-1])
    return sampled


def _iso(value: str) -> str:
    value = str(value).replace("-", "")
    return f"{value[:4]}-{value[4:6]}-{value[6:8]}"
