"""오프라인 검증용 합성 시장.

KRX 접근이 막힌 환경(CI, 샌드박스)에서도 파이프라인 전체를 끝까지 돌려보기 위한
데이터 소스다. 중요한 것은 "아무 신호나 넣는 것"이 아니라 **알고 있는 신호를 심는 것**이다.

여기 심는 인과 구조는 다음과 같다.

    평상시 -> (확률적으로) 매집 구간 진입 -> 일부는 급등, 일부는 무산

매집 구간에서는 변동성이 줄고(박스권), 거래량이 늘고, 가격이 60일 고점 근처로 붙는다.
그 다음 급등이 온다. 따라서 파이프라인이 정상 작동한다면 `tightness_10`, `vol_ratio_5_20`,
`pos_60` 계열에서 리프트를 찾아내야 한다. 못 찾으면 파이프라인 쪽 버그다.

실제 시장이 이렇게 생겼다는 주장이 아니다. 이건 배관 검사용 도구다.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd


@dataclass
class SyntheticSpec:
    n_tickers: int = 260
    n_days: int = 900
    start: str = "20200102"
    setup_probability: float = 0.006
    setup_length: int = 16
    surge_probability_after_setup: float = 0.55
    surge_length: tuple[int, int] = (6, 15)
    surge_total_gain: tuple[float, float] = (0.32, 0.85)
    seed: int = 20260805


class SyntheticDataSource:
    """`surge.datasource.DataSource` 프로토콜 호환 합성 소스."""

    def __init__(self, spec: SyntheticSpec | None = None) -> None:
        self.spec = spec or SyntheticSpec()
        self._generate()

    # -- DataSource 프로토콜 ---------------------------------------------
    def trading_days(self, start: str, end: str) -> list[str]:
        start, end = _ymd(start), _ymd(end)
        return [day for day in self._days if start <= day <= end]

    def ohlcv_snapshot(self, day: str) -> pd.DataFrame:
        day = _ymd(day)
        if day not in self._index:
            return pd.DataFrame()
        position = self._index[day]
        frame = pd.DataFrame(
            {
                "open": self._open[position],
                "high": self._high[position],
                "low": self._low[position],
                "close": self._close[position],
                "volume": self._volume[position],
                "value": self._close[position] * self._volume[position],
            },
            index=self._tickers,
        )
        frame["market"] = [self._markets[ticker] for ticker in self._tickers]
        frame.index.name = "ticker"
        return frame

    def cap_snapshot(self, day: str) -> pd.DataFrame:
        day = _ymd(day)
        if day not in self._index:
            return pd.DataFrame()
        position = self._index[day]
        frame = pd.DataFrame(
            {
                "market_cap": self._close[position] * self._shares,
                "shares": self._shares,
            },
            index=self._tickers,
        )
        frame.index.name = "ticker"
        return frame

    def fundamental_snapshot(self, day: str) -> pd.DataFrame:
        day = _ymd(day)
        if day not in self._index:
            return pd.DataFrame()
        position = self._index[day]
        close = self._close[position]
        eps = self._eps
        bps = self._bps
        with np.errstate(divide="ignore", invalid="ignore"):
            per = np.where(eps > 0, close / eps, 0.0)
            pbr = np.where(bps > 0, close / bps, 0.0)
        frame = pd.DataFrame(
            {
                "per": per,
                "pbr": pbr,
                "eps": eps,
                "bps": bps,
                "div": self._div,
                "dps": self._div * close / 100.0,
            },
            index=self._tickers,
        )
        frame.index.name = "ticker"
        return frame

    def ticker_names(self, day: str) -> dict[str, str]:
        return dict(self._names)

    def market_of(self, day: str) -> dict[str, str]:
        return dict(self._markets)

    # -- 생성 -------------------------------------------------------------
    def _generate(self) -> None:
        spec = self.spec
        rng = np.random.default_rng(spec.seed)
        n_days, n_tickers = spec.n_days, spec.n_tickers

        self._days = [
            stamp.strftime("%Y%m%d")
            for stamp in pd.bdate_range(_iso(spec.start), periods=n_days)
        ]
        self._index = {day: position for position, day in enumerate(self._days)}
        self._tickers = [f"{(index + 1) * 10:06d}" for index in range(n_tickers)]
        self._names = {ticker: f"합성{position:03d}" for position, ticker in enumerate(self._tickers)}
        self._markets = {
            ticker: ("KOSPI" if position % 3 == 0 else "KOSDAQ")
            for position, ticker in enumerate(self._tickers)
        }

        base_vol = rng.uniform(0.015, 0.045, size=n_tickers)
        drift = rng.normal(0.0002, 0.0004, size=n_tickers)
        log_price = np.log(rng.uniform(2000, 90000, size=n_tickers))

        returns = np.zeros((n_days, n_tickers))
        volume_multiplier = np.ones((n_days, n_tickers))

        state = np.zeros(n_tickers, dtype=int)  # 0 평상시 1 매집 2 급등
        remaining = np.zeros(n_tickers, dtype=int)
        surge_daily = np.zeros(n_tickers)
        setup_age = np.zeros(n_tickers, dtype=int)

        market_shock = rng.normal(0.0002, 0.009, size=n_days)

        for day in range(n_days):
            for ticker in range(n_tickers):
                if state[ticker] == 0:
                    if rng.random() < spec.setup_probability:
                        state[ticker] = 1
                        remaining[ticker] = spec.setup_length
                        setup_age[ticker] = 0
                    returns[day, ticker] = drift[ticker] + rng.normal(0, base_vol[ticker])
                    volume_multiplier[day, ticker] = np.exp(rng.normal(0, 0.25))
                elif state[ticker] == 1:
                    setup_age[ticker] += 1
                    progress = setup_age[ticker] / max(spec.setup_length, 1)
                    # 매집 구간: 변동성 수축 + 완만한 상승 + 거래량 증가
                    returns[day, ticker] = 0.0015 + rng.normal(0, base_vol[ticker] * 0.45)
                    volume_multiplier[day, ticker] = (1.0 + 1.8 * progress) * np.exp(
                        rng.normal(0, 0.2)
                    )
                    remaining[ticker] -= 1
                    if remaining[ticker] <= 0:
                        if rng.random() < spec.surge_probability_after_setup:
                            length = int(rng.integers(*spec.surge_length))
                            total = rng.uniform(*spec.surge_total_gain)
                            state[ticker] = 2
                            remaining[ticker] = length
                            surge_daily[ticker] = np.log1p(total) / length
                        else:
                            state[ticker] = 0
                else:
                    returns[day, ticker] = surge_daily[ticker] + rng.normal(
                        0, base_vol[ticker] * 1.3
                    )
                    volume_multiplier[day, ticker] = 3.0 * np.exp(rng.normal(0, 0.35))
                    remaining[ticker] -= 1
                    if remaining[ticker] <= 0:
                        state[ticker] = 0
            returns[day] += market_shock[day]

        log_paths = log_price[None, :] + np.cumsum(returns, axis=0)
        close = np.exp(log_paths)
        intraday = np.abs(rng.normal(0, base_vol[None, :] * 0.6, size=close.shape))
        high = close * (1 + intraday)
        low = close * (1 - intraday)
        previous = np.vstack([close[:1], close[:-1]])
        open_ = previous * (1 + rng.normal(0, 0.004, size=close.shape))
        high = np.maximum.reduce([high, open_, close])
        low = np.minimum.reduce([low, open_, close])

        self._shares = rng.integers(3_000_000, 90_000_000, size=n_tickers).astype(float)
        base_volume = self._shares * rng.uniform(0.002, 0.02, size=n_tickers)
        self._volume = np.maximum(base_volume[None, :] * volume_multiplier, 100.0)

        self._close = close
        self._open = open_
        self._high = high
        self._low = low

        # 재무: 절반은 흑자/저평가, 나머지는 적자거나 고평가가 되도록 흩뿌린다.
        self._bps = close[0] * rng.uniform(0.3, 2.5, size=n_tickers)
        profitable = rng.random(n_tickers) < 0.62
        self._eps = np.where(
            profitable,
            self._bps * rng.uniform(0.02, 0.22, size=n_tickers),
            -self._bps * rng.uniform(0.01, 0.15, size=n_tickers),
        )
        self._div = np.where(
            profitable & (rng.random(n_tickers) < 0.6),
            rng.uniform(0.3, 4.5, size=n_tickers),
            0.0,
        )


def _ymd(value: str) -> str:
    return str(value).replace("-", "").strip()


def _iso(value: str) -> str:
    value = _ymd(value)
    return f"{value[:4]}-{value[4:6]}-{value[6:8]}"
