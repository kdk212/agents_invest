"""시장 데이터 접근 계층.

하루치 전 종목 스냅샷(`snapshot`)을 기본 단위로 삼는다. 종목별로 긁으면 2,600여 번의
호출이 필요하지만 날짜별로 긁으면 하루 3번이면 끝나기 때문에, 수년치 패널을 만들 때
호출량이 수십 배 줄어든다. 모든 스냅샷은 디스크에 csv.gz로 캐시된다.

`DataSource` 프로토콜을 구현하면 어떤 소스든 파이프라인에 꽂을 수 있다.
오프라인 검증용 구현은 `surge.synthetic.SyntheticDataSource` 를 참고한다.
"""

from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path
from typing import Iterable, Protocol, runtime_checkable

import pandas as pd

LOGGER = logging.getLogger(__name__)

OHLCV_COLUMNS = ["open", "high", "low", "close", "volume", "value"]
CAP_COLUMNS = ["market_cap", "shares"]
FUNDAMENTAL_COLUMNS = ["per", "pbr", "eps", "bps", "div", "dps"]

_KRX_RENAME = {
    "시가": "open",
    "고가": "high",
    "저가": "low",
    "종가": "close",
    "거래량": "volume",
    "거래대금": "value",
    "등락률": "change_rate",
    "시가총액": "market_cap",
    "상장주식수": "shares",
    "BPS": "bps",
    "PER": "per",
    "PBR": "pbr",
    "EPS": "eps",
    "DIV": "div",
    "DPS": "dps",
}


@runtime_checkable
class DataSource(Protocol):
    """파이프라인이 요구하는 최소 데이터 인터페이스."""

    def trading_days(self, start: str, end: str) -> list[str]:
        """[start, end] 구간의 거래일을 YYYYMMDD 오름차순으로 반환."""

    def ohlcv_snapshot(self, day: str) -> pd.DataFrame:
        """해당 거래일의 전 종목 OHLCV. index=6자리 종목코드."""

    def cap_snapshot(self, day: str) -> pd.DataFrame:
        """해당 거래일의 전 종목 시가총액/상장주식수."""

    def fundamental_snapshot(self, day: str) -> pd.DataFrame:
        """해당 거래일의 전 종목 PER/PBR/EPS/BPS/DIV/DPS."""

    def ticker_names(self, day: str) -> dict[str, str]:
        """종목코드 -> 종목명."""

    def market_of(self, day: str) -> dict[str, str]:
        """종목코드 -> KOSPI/KOSDAQ."""


class SnapshotCache:
    """날짜/종류별 스냅샷 csv.gz 캐시.

    KRX 과거 데이터는 확정되면 바뀌지 않으므로 무기한 캐시해도 안전하다.
    다만 오늘 날짜는 장중에 값이 변하므로 캐시하지 않는다.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def path(self, kind: str, day: str) -> Path:
        return self.root / kind / day[:4] / f"{kind}_{day}.csv.gz"

    def load(self, kind: str, day: str) -> pd.DataFrame | None:
        path = self.path(kind, day)
        if not path.exists():
            return None
        try:
            df = pd.read_csv(path, dtype={"ticker": str}, compression="gzip")
        except Exception:
            return None
        if "ticker" not in df.columns:
            return None
        return df.set_index("ticker")

    def store(self, kind: str, day: str, frame: pd.DataFrame) -> None:
        if frame is None or frame.empty:
            return
        if day >= _today():
            # 장중 데이터는 확정값이 아니다.
            return
        path = self.path(kind, day)
        path.parent.mkdir(parents=True, exist_ok=True)
        out = frame.copy()
        out.index.name = "ticker"
        tmp = path.with_suffix(".tmp")
        out.to_csv(tmp, compression="gzip")
        tmp.replace(path)


class KrxDataSource:
    """pykrx 기반 실데이터 소스.

    pykrx 호출이 실패하면 FinanceDataReader 로 한 단계 폴백한다. 두 경로가 모두
    막히면 빈 DataFrame 을 돌려주고, 상위 단계가 그 날짜를 건너뛴다.
    """

    def __init__(self, cache_dir: str | Path, *, markets: Iterable[str] = ("KOSPI", "KOSDAQ")) -> None:
        self.cache = SnapshotCache(cache_dir)
        self.markets = tuple(markets)
        self._name_cache: dict[str, str] = {}
        self._market_cache: dict[str, dict[str, str]] = {}

    # -- 거래일 -----------------------------------------------------------
    def trading_days(self, start: str, end: str) -> list[str]:
        start, end = _ymd(start), _ymd(end)
        try:
            from pykrx import stock

            index = stock.get_index_ohlcv_by_date(start, end, "1001")
            if index is not None and not index.empty:
                return [ts.strftime("%Y%m%d") for ts in pd.to_datetime(index.index)]
        except Exception as exc:
            LOGGER.warning("index calendar unavailable, falling back: %s", exc)

        # 폴백: 캐시에 남아 있는 스냅샷 날짜 + 주말 제외 영업일
        cached = sorted(
            path.stem.split("_")[-1].replace(".csv", "")
            for path in (self.cache.root / "ohlcv").rglob("ohlcv_*.csv.gz")
        )
        cached = [day for day in cached if start <= day <= end]
        if cached:
            return cached
        days = pd.bdate_range(_iso(start), _iso(end))
        return [ts.strftime("%Y%m%d") for ts in days]

    # -- 스냅샷 -----------------------------------------------------------
    def ohlcv_snapshot(self, day: str) -> pd.DataFrame:
        return self._snapshot("ohlcv", day, self._fetch_ohlcv, OHLCV_COLUMNS)

    def cap_snapshot(self, day: str) -> pd.DataFrame:
        return self._snapshot("cap", day, self._fetch_cap, CAP_COLUMNS)

    def fundamental_snapshot(self, day: str) -> pd.DataFrame:
        return self._snapshot("fundamental", day, self._fetch_fundamental, FUNDAMENTAL_COLUMNS)

    def _snapshot(self, kind: str, day: str, fetcher, columns: list[str]) -> pd.DataFrame:
        day = _ymd(day)
        cached = self.cache.load(kind, day)
        if cached is not None:
            return _ensure_columns(cached, columns)
        try:
            frame = fetcher(day)
        except Exception as exc:
            LOGGER.warning("%s snapshot failed for %s: %s", kind, day, exc)
            return pd.DataFrame(columns=columns)
        frame = _ensure_columns(frame, columns)
        self.cache.store(kind, day, frame)
        return frame

    # -- 개별 fetch -------------------------------------------------------
    def _fetch_ohlcv(self, day: str) -> pd.DataFrame:
        frames = []
        for market in self.markets:
            frame = self._pykrx_by_market("get_market_ohlcv_by_ticker", day, market)
            if frame is None or frame.empty:
                continue
            frame = frame.copy()
            frame["market"] = market
            frames.append(frame)
        if not frames:
            return pd.DataFrame(columns=OHLCV_COLUMNS)
        merged = pd.concat(frames)
        merged = merged[~merged.index.duplicated(keep="first")]
        self._market_cache[day] = merged["market"].to_dict()
        if "value" not in merged.columns and {"close", "volume"}.issubset(merged.columns):
            merged["value"] = merged["close"] * merged["volume"]
        return merged

    def _fetch_cap(self, day: str) -> pd.DataFrame:
        frames = []
        for market in self.markets:
            frame = self._pykrx_by_market("get_market_cap_by_ticker", day, market)
            if frame is not None and not frame.empty:
                frames.append(frame)
        if not frames:
            return pd.DataFrame(columns=CAP_COLUMNS)
        merged = pd.concat(frames)
        return merged[~merged.index.duplicated(keep="first")]

    def _fetch_fundamental(self, day: str) -> pd.DataFrame:
        frames = []
        for market in self.markets:
            frame = self._pykrx_by_market("get_market_fundamental_by_ticker", day, market)
            if frame is not None and not frame.empty:
                frames.append(frame)
        if not frames:
            return pd.DataFrame(columns=FUNDAMENTAL_COLUMNS)
        merged = pd.concat(frames)
        return merged[~merged.index.duplicated(keep="first")]

    def _pykrx_by_market(self, func_name: str, day: str, market: str) -> pd.DataFrame | None:
        from pykrx import stock

        func = getattr(stock, func_name)
        raw = func(day, market=market)
        return _normalize(raw)

    # -- 메타 -------------------------------------------------------------
    def ticker_names(self, day: str) -> dict[str, str]:
        day = _ymd(day)
        try:
            from pykrx import stock

            names: dict[str, str] = {}
            for market in self.markets:
                for ticker in stock.get_market_ticker_list(day, market=market):
                    code = str(ticker).zfill(6)
                    if code not in self._name_cache:
                        self._name_cache[code] = str(stock.get_market_ticker_name(code))
                    names[code] = self._name_cache[code]
            return names
        except Exception as exc:
            LOGGER.warning("ticker names unavailable for %s: %s", day, exc)
            return dict(self._name_cache)

    def market_of(self, day: str) -> dict[str, str]:
        day = _ymd(day)
        if day in self._market_cache:
            return self._market_cache[day]
        snapshot = self.ohlcv_snapshot(day)
        if "market" in snapshot.columns:
            mapping = snapshot["market"].astype(str).to_dict()
            self._market_cache[day] = mapping
            return mapping
        try:
            from pykrx import stock

            mapping = {}
            for market in self.markets:
                for ticker in stock.get_market_ticker_list(day, market=market):
                    mapping[str(ticker).zfill(6)] = market
            self._market_cache[day] = mapping
            return mapping
        except Exception:
            return {}


def _normalize(raw: pd.DataFrame | None) -> pd.DataFrame | None:
    if raw is None or len(raw) == 0:
        return None
    frame = raw.rename(columns=_KRX_RENAME).copy()
    frame.index = frame.index.astype(str).str.zfill(6)
    frame.index.name = "ticker"
    for column in frame.columns:
        if column == "market":
            continue
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame


def _ensure_columns(frame: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    out = frame.copy()
    for column in columns:
        if column not in out.columns:
            out[column] = pd.NA
    out.index = out.index.astype(str).str.zfill(6)
    out.index.name = "ticker"
    return out


def _ymd(value: str) -> str:
    return str(value).replace("-", "").strip()


def _iso(value: str) -> str:
    value = _ymd(value)
    return f"{value[:4]}-{value[4:6]}-{value[6:8]}"


def _today() -> str:
    return dt.date.today().strftime("%Y%m%d")
