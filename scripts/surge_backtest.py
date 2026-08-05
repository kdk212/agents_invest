#!/usr/bin/env python3
"""SURGE30 워크포워드 백테스트.

매일 아침 추천과 **같은 선별 로직**을 과거에 그대로 굴려서, 실제로 몇 %가 한 달 안에
30%에 닿았는지 측정한다. 학습 구간과 검증 구간은 시간으로 분리된다.

사용 예:

    python scripts/surge_backtest.py --source krx --start 20180102 --end 20260731 \\
        --panel-cache data/surge_panel --verbose
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from surge.backtest import walk_forward
from surge.cli import add_common_arguments, config_from_args, emit, get_panel, resolve_source, setup_logging
from surge.dataset import add_cross_sectional_ranks, build_dataset


def main() -> int:
    parser = argparse.ArgumentParser(description="SURGE30 워크포워드 백테스트")
    add_common_arguments(parser)
    parser.add_argument("--date-step", type=int, default=1)
    parser.add_argument("--train-years", type=int, default=None)
    parser.add_argument("--test-years", type=int, default=None)
    parser.add_argument("--output", default=None, help="결과 JSON 저장 경로")
    parser.add_argument("--trades-csv", default=None, help="개별 거래 내역 CSV 저장 경로")
    args = parser.parse_args()
    setup_logging(args.verbose)

    config = config_from_args(args)
    if args.train_years:
        config.walkforward_train_years = args.train_years
    if args.test_years:
        config.walkforward_test_years = args.test_years

    source = resolve_source(args, config)
    panel = get_panel(args, config, source)

    dataset = build_dataset(panel, config, date_step=args.date_step)
    dataset = add_cross_sectional_ranks(dataset)

    result = walk_forward(dataset, config)

    output = Path(args.output) if args.output else config.artifact_path / "surge_backtest.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    import json

    output.write_text(
        json.dumps(result.to_dict(), ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    if args.trades_csv and not result.trades.empty:
        Path(args.trades_csv).parent.mkdir(parents=True, exist_ok=True)
        result.trades.to_csv(args.trades_csv, index=False, encoding="utf-8-sig")

    report_path = output.with_suffix(".md")
    report_path.write_text(_markdown(result, config), encoding="utf-8")

    emit(
        {
            "ok": result.summary.get("status") == "ok",
            "output": str(output),
            "report": str(report_path),
            "summary": result.summary,
            "folds": result.folds,
        }
    )
    return 0 if result.summary.get("status") == "ok" else 2


def _markdown(result, config) -> str:
    summary = result.summary
    if summary.get("status") != "ok":
        return "# SURGE30 백테스트\n\n거래가 발생하지 않았습니다. 필터가 과도하게 엄격한지 확인하세요.\n"

    portfolio = summary.get("portfolio", {})
    effect = summary.get("holding_value_effect", {})
    lines = [
        "# SURGE30 워크포워드 백테스트",
        "",
        f"- 검증 구간: {summary['period']}",
        f"- 목표: {config.horizon_days}거래일 내 +{summary['target_gain_pct']:.0f}%",
        f"- 왕복 비용 가정: {config.round_trip_cost * 100:.2f}%",
        "",
        "## 핵심 지표",
        "",
        "| 항목 | 값 |",
        "| --- | ---: |",
        f"| 추천 건수 | {summary['n_trades']:,} |",
        f"| **목표(+30%) 달성률** | **{summary['target_hit_rate'] * 100:.1f}%** |",
        f"| 시장 기저 달성률 | {summary['market_base_rate'] * 100:.2f}% |",
        f"| 기저 대비 리프트 | {summary['lift_vs_base']:.2f}배 |",
        f"| 거래당 평균 손익 | {summary['avg_net_return'] * 100:+.2f}% |",
        f"| 승률 | {summary['win_ratio'] * 100:.1f}% |",
        f"| 평균 이익 / 평균 손실 | {summary['avg_win'] * 100:+.1f}% / {summary['avg_loss'] * 100:+.1f}% |",
        f"| Profit Factor | {summary['profit_factor']:.2f} |",
        f"| 평균 보유일 | {summary['avg_holding_days']:.1f}일 |",
        f"| 기간 내 평균 최고수익 | {summary['avg_max_gain'] * 100:+.1f}% |",
        f"| 기간 내 평균 최대낙폭 | {summary['avg_max_drawdown'] * 100:+.1f}% |",
    ]
    if "avg_return_3month" in summary:
        lines.append(f"| 3개월 보유 시 평균 수익 | {summary['avg_return_3month'] * 100:+.1f}% |")
    if portfolio:
        lines += [
            f"| 포트폴리오 누적수익 | {portfolio['total_return'] * 100:+.1f}% |",
            f"| 포트폴리오 CAGR | {portfolio['cagr'] * 100:+.1f}% |",
            f"| 포트폴리오 MDD | {portfolio['mdd'] * 100:.1f}% |",
        ]

    mix = summary.get("outcome_mix", {})
    lines += [
        "",
        "## 청산 사유 분포",
        "",
        f"- 목표 도달 익절: {mix.get('target', 0):,}건",
        f"- 손절: {mix.get('stop', 0):,}건",
        f"- 기간 만료 청산: {mix.get('timeout', 0):,}건",
    ]

    if effect:
        high = effect.get("high_holding_value", {})
        low = effect.get("low_holding_value", {})
        lines += [
            "",
            "## 기본적 우선순위가 실제로 도움이 됐는가",
            "",
            "보유가치 점수 상위 절반과 하위 절반의 성과 비교입니다. 상위 절반의 3개월 수익률이 더 낮고",
            "최대낙폭도 더 크다면, 기본적 가중치가 수익을 깎고 있다는 뜻이므로 `weight_fundamental` 을",
            "낮추는 것을 검토해야 합니다.",
            "",
            "| 구분 | 건수 | 목표 달성률 | 거래당 손익 | 평균 최대낙폭 | 3개월 수익 |",
            "| --- | ---: | ---: | ---: | ---: | ---: |",
            f"| 보유가치 상위 | {high.get('n', 0):,} | {high.get('target_hit_rate', 0) * 100:.1f}% "
            f"| {high.get('avg_net_return', 0) * 100:+.2f}% | {high.get('avg_max_drawdown', 0) * 100:+.1f}% "
            f"| {high.get('avg_return_3month', 0) * 100:+.1f}% |",
            f"| 보유가치 하위 | {low.get('n', 0):,} | {low.get('target_hit_rate', 0) * 100:.1f}% "
            f"| {low.get('avg_net_return', 0) * 100:+.2f}% | {low.get('avg_max_drawdown', 0) * 100:+.1f}% "
            f"| {low.get('avg_return_3month', 0) * 100:+.1f}% |",
        ]

    lines += [
        "",
        "## 구간별 성과",
        "",
        "| 학습 | 검증 | 검증 AUC | 추천수 | 달성률 | 리프트 |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for fold in result.folds:
        lines.append(
            f"| {fold['train']} | {fold['test']} | {fold['test_auc']:.3f} | {fold['n_picks']:,} "
            f"| {fold['pick_hit_rate'] * 100:.1f}% | {fold['pick_lift']:.2f} |"
        )

    lines += [
        "",
        "과거 성과는 미래를 보장하지 않습니다. 특히 목표 달성률은 시장 국면(강세/약세)에 크게 흔들립니다.",
        "구간별 성과 표에서 특정 해에만 성과가 몰려 있다면 그 전략은 아직 검증된 것이 아닙니다.",
        "",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
