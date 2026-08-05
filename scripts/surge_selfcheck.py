#!/usr/bin/env python3
"""네트워크 없이 파이프라인 전체를 점검한다.

합성 시장에는 "매집(변동성 수축 + 거래량 증가) 뒤 급등"이라는 신호가 **의도적으로**
심어져 있다. 파이프라인이 정상이라면 그 신호를 되찾아야 한다. 되찾지 못하면 KRX 문제가
아니라 코드 문제다.

    python scripts/surge_selfcheck.py

KRX 접속이 막힌 CI/샌드박스에서 회귀 테스트로 쓴다.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from surge.backtest import walk_forward
from surge.cli import emit, setup_logging
from surge.config import load_config
from surge.dataset import add_cross_sectional_ranks, build_dataset, split_by_date
from surge.discovery import run_discovery
from surge.panel import build_panel
from surge.ranker import select_candidates
from surge.report import to_markdown
from surge.synthetic import SyntheticDataSource, SyntheticSpec

#: 합성 시장에 심어둔 신호와 연결된 지표들. 최소 하나는 상위 리프트에 나와야 한다.
EXPECTED_SIGNAL_FEATURES = {
    "vol_ratio_5_20",
    "vol_ratio_20_60",
    "value_surge",
    "tightness_10",
    "squeeze",
    "pos_60",
    "turnover_20",
}


def main() -> int:
    parser = argparse.ArgumentParser(description="SURGE30 오프라인 자체 점검")
    parser.add_argument("--tickers", type=int, default=180)
    parser.add_argument("--days", type=int, default=760)
    parser.add_argument("--min-auc", type=float, default=0.58)
    parser.add_argument("--min-lift", type=float, default=1.5)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    setup_logging(args.verbose)

    started = time.time()
    checks: list[dict[str, object]] = []

    source = SyntheticDataSource(SyntheticSpec(n_tickers=args.tickers, n_days=args.days))
    config = load_config(
        {
            "min_market_cap": 1.0e10,
            "min_trading_value": 1.0e8,
            "min_rule_support": 150,
            "walkforward_train_years": 1,
            "walkforward_test_years": 1,
        }
    )
    days = source.trading_days("19000101", "29991231")
    panel = build_panel(source, days[0], days[-1], config, progress_every=0)
    checks.append(_check("패널 구축", len(panel.dates) > 400 and len(panel.tickers) > 50,
                         f"{len(panel.dates)}일 x {len(panel.tickers)}종목"))

    dataset = add_cross_sectional_ranks(build_dataset(panel, config))
    base = float(dataset["win_clean"].mean())
    checks.append(_check("라벨 생성", 0.0 < base < 0.5, f"기저 달성률 {base * 100:.2f}%"))

    cutoff = dataset["date"].quantile(0.7).strftime("%Y%m%d")
    train, validation = split_by_date(dataset, cutoff)
    artifact = run_discovery(train, config, validation=validation)

    holdout_auc = float(artifact.validation.get("holdout", {}).get("auc", 0.0))
    checks.append(_check("검증 AUC", holdout_auc >= args.min_auc, f"{holdout_auc:.3f} (기준 {args.min_auc})"))

    found = {row["feature"] for row in artifact.feature_lift[:10]} & EXPECTED_SIGNAL_FEATURES
    checks.append(_check("심어둔 신호 복원", bool(found), f"상위 리프트에서 발견: {sorted(found) or '없음'}"))

    checks.append(_check("규칙 마이닝", len(artifact.rules) > 0, f"{len(artifact.rules)}개 규칙"))

    recommendation = select_candidates(panel, artifact, config)
    checks.append(
        _check(
            "일일 추천 생성",
            len(recommendation.candidates) > 0,
            f"{len(recommendation.candidates)}종목 / status={recommendation.metadata.get('status')}",
        )
    )
    markdown = to_markdown(recommendation, artifact, config)
    checks.append(_check("리포트 생성", "SURGE30" in markdown, f"{len(markdown)}자"))

    result = walk_forward(dataset, config)
    lift = float(result.summary.get("lift_vs_base", 0.0))
    checks.append(
        _check(
            "백테스트 리프트",
            lift >= args.min_lift,
            f"달성률 {result.summary.get('target_hit_rate', 0) * 100:.1f}% / "
            f"기저 {result.summary.get('market_base_rate', 0) * 100:.2f}% / 리프트 {lift:.2f}배 (기준 {args.min_lift})",
        )
    )

    ok = all(check["ok"] for check in checks)
    emit(
        {
            "ok": ok,
            "elapsed_sec": round(time.time() - started, 1),
            "checks": checks,
            "backtest_summary": result.summary,
        }
    )
    return 0 if ok else 1


def _check(name: str, ok: bool, detail: str) -> dict[str, object]:
    return {"check": name, "ok": bool(ok), "detail": detail}


if __name__ == "__main__":
    raise SystemExit(main())
