#!/usr/bin/env python3
"""매일 08:00(KST) 추천 생성.

08시에는 아직 당일 시세가 없다. 그래서 이 스크립트는 **직전 거래일 종가**까지의 정보로
후보를 뽑고, **당일 시가 매수**를 가정한 계획을 만든다. 백테스트의 라벨 정의와 정확히
같은 시간축이다.

사용 예:

    python scripts/surge_daily_recommend.py --verbose --telegram

크론/타이머는 `deploy` 쪽 설정을 쓰고, 이 스크립트는 순수하게 한 번 실행되고 끝난다.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from surge.cli import add_common_arguments, config_from_args, emit, resolve_source, setup_logging
from surge.discovery import DiscoveryArtifact
from surge.panel import build_panel
from surge.ranker import select_candidates
from surge.report import to_telegram_text, write_outputs

#: 특징 계산에 250일 창이 필요하므로 넉넉히 확보한다.
LOOKBACK_DAYS = 460


def main() -> int:
    parser = argparse.ArgumentParser(description="SURGE30 일일 추천 (08:00 KST 기준)")
    add_common_arguments(parser)
    parser.add_argument("--model", default=None, help="모델 아티팩트 경로")
    parser.add_argument("--as-of", default=None, help="기준 거래일 YYYYMMDD (기본: 직전 거래일)")
    parser.add_argument("--dashboard-dir", default=None)
    parser.add_argument("--telegram", action="store_true", help="텔레그램으로 결과 전송")
    args = parser.parse_args()
    setup_logging(args.verbose)

    config = config_from_args(args)
    model_path = Path(args.model) if args.model else Path(config.model_path)
    if not model_path.exists():
        emit(
            {
                "ok": False,
                "reason": "model_not_found",
                "path": str(model_path),
                "next_action": "python scripts/surge_mine_rules.py --source krx --verbose 를 먼저 실행하세요",
            }
        )
        return 2
    artifact = DiscoveryArtifact.load(model_path)

    source = resolve_source(args, config)
    end = _resolve_end(args)
    if args.source == "synthetic" and not args.as_of and not args.end:
        # 합성 시장은 오늘 날짜까지 존재하지 않는다. 마지막 생성일을 기준으로 잡는다.
        end = source.trading_days("19000101", "29991231")[-1]
    start = (_parse(end) - dt.timedelta(days=LOOKBACK_DAYS)).strftime("%Y%m%d")

    days = source.trading_days(start, end)
    if not days:
        emit({"ok": False, "reason": "no_trading_days", "start": start, "end": end})
        return 2

    panel = build_panel(source, days[0], days[-1], config)
    base_day = args.as_of or _last_day_with_data(panel)
    recommendation = select_candidates(panel, artifact, config, base_day)

    dashboard_dir = Path(args.dashboard_dir) if args.dashboard_dir else None
    written = write_outputs(recommendation, artifact, config, dashboard_dir=dashboard_dir)

    telegram_result = None
    if args.telegram:
        telegram_result = _send_telegram(to_telegram_text(recommendation, config))

    emit(
        {
            "ok": True,
            "base_date": recommendation.base_date,
            "execution_date": recommendation.execution_date,
            "n_candidates": len(recommendation.candidates),
            "status": recommendation.metadata.get("status"),
            "reason": recommendation.metadata.get("reason"),
            "files": written,
            "telegram": telegram_result,
            "candidates": [
                {
                    "rank": candidate.rank,
                    "ticker": candidate.ticker,
                    "name": candidate.name,
                    "price": candidate.reference_price,
                    "target": candidate.target_price,
                    "stop": candidate.stop_price,
                    "surge_probability": candidate.surge_probability,
                    "holding_value_score": candidate.holding_value_score,
                    "final_score": candidate.final_score,
                }
                for candidate in recommendation.candidates
            ],
        }
    )
    return 0


def _resolve_end(args: argparse.Namespace) -> str:
    if args.as_of:
        return str(args.as_of).replace("-", "")
    if args.end:
        return str(args.end).replace("-", "")
    return dt.date.today().strftime("%Y%m%d")


def _last_day_with_data(panel) -> str:
    """08시 실행이면 당일 종가는 없다. 실제 데이터가 있는 마지막 거래일을 쓴다."""

    close = panel.field("close")
    populated = close.notna().sum(axis=1)
    valid = populated[populated > 0]
    if valid.empty:
        raise RuntimeError("가격 데이터가 있는 거래일이 없습니다.")
    return valid.index[-1].strftime("%Y%m%d")


def _send_telegram(text: str) -> dict[str, object]:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return {"sent": False, "reason": "TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID 미설정"}
    try:
        import requests

        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
            timeout=15,
        )
        response.raise_for_status()
        return {"sent": True}
    except Exception as exc:
        return {"sent": False, "reason": f"{exc.__class__.__name__}: {exc}"}


def _parse(value: str) -> dt.date:
    return dt.datetime.strptime(str(value).replace("-", ""), "%Y%m%d").date()


if __name__ == "__main__":
    raise SystemExit(main())
