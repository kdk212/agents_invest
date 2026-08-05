"""CLI 공통 부품.

모든 surge_* 스크립트가 같은 방식으로 설정을 읽고, 같은 방식으로 데이터 소스를 고르고,
같은 방식으로 패널을 만들도록 한 곳에 모아둔다. 스크립트마다 필터가 조금씩 달라지는
상황을 막기 위한 장치다.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
from pathlib import Path
from typing import Any

from surge.config import SurgeConfig, load_config
from surge.datasource import DataSource, KrxDataSource
from surge.panel import MarketPanel, build_panel

LOGGER = logging.getLogger(__name__)


def add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--source",
        choices=("krx", "synthetic"),
        default="krx",
        help="krx=실데이터(pykrx), synthetic=오프라인 검증용 합성 시장",
    )
    parser.add_argument("--start", default=None, help="시작일 YYYYMMDD")
    parser.add_argument("--end", default=None, help="종료일 YYYYMMDD (기본: 오늘)")
    parser.add_argument("--config-file", default=None, help="설정 JSON 경로")
    parser.add_argument("--panel-cache", default=None, help="조립된 패널을 저장/재사용할 디렉터리")
    parser.add_argument("--rebuild-panel", action="store_true", help="패널 캐시를 무시하고 다시 만든다")
    parser.add_argument("--top-n", type=int, default=None)
    parser.add_argument("--target-gain", type=float, default=None, help="예: 0.30")
    parser.add_argument("--horizon-days", type=int, default=None)
    parser.add_argument("--verbose", action="store_true")


def setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.INFO if verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )


def config_from_args(args: argparse.Namespace) -> SurgeConfig:
    if getattr(args, "config_file", None):
        import os

        os.environ["SURGE_CONFIG_FILE"] = args.config_file
    overrides: dict[str, Any] = {}
    for name in ("top_n", "target_gain", "horizon_days"):
        value = getattr(args, name, None)
        if value is not None:
            overrides[name] = value
    return load_config(overrides)


def resolve_source(args: argparse.Namespace, config: SurgeConfig) -> DataSource:
    if args.source == "synthetic":
        from surge.synthetic import SyntheticDataSource, SyntheticSpec

        return SyntheticDataSource(SyntheticSpec())
    return KrxDataSource(config.cache_path, markets=config.markets)


def resolve_range(args: argparse.Namespace, config: SurgeConfig, source: DataSource) -> tuple[str, str]:
    end = _ymd(args.end) if getattr(args, "end", None) else dt.date.today().strftime("%Y%m%d")
    start = _ymd(args.start) if getattr(args, "start", None) else config.train_start
    if args.source == "synthetic":
        days = source.trading_days("19000101", "29991231")
        return days[0], days[-1]
    return start, end


def get_panel(args: argparse.Namespace, config: SurgeConfig, source: DataSource) -> MarketPanel:
    """패널 캐시가 있으면 재사용하고, 없으면 만들어서 저장한다."""

    cache_dir = Path(args.panel_cache) if getattr(args, "panel_cache", None) else None
    if cache_dir and not args.rebuild_panel and (cache_dir / "price_close.pkl").exists():
        LOGGER.info("패널 캐시 사용: %s", cache_dir)
        return MarketPanel.load(cache_dir)

    start, end = resolve_range(args, config, source)
    LOGGER.info("패널 구축 시작 %s ~ %s", start, end)
    panel = build_panel(source, start, end, config)
    if cache_dir:
        panel.save(cache_dir)
        LOGGER.info("패널 캐시 저장: %s", cache_dir)
    return panel


def emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _ymd(value: str) -> str:
    return str(value).replace("-", "").strip()
