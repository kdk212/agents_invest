#!/usr/bin/env python3
"""과거 데이터에서 "1개월 +30%" 사건의 사전 신호를 캐낸다.

이 스크립트가 이 시스템의 출발점이다. 결과물(`surge_model.json`)이 있어야
매일 아침 추천이 돌아간다.

사용 예:

    python scripts/surge_mine_rules.py --source krx --start 20180102 --end 20260731 \\
        --panel-cache data/surge_panel --verbose

오프라인에서 배관만 확인할 때:

    python scripts/surge_mine_rules.py --source synthetic --verbose
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from surge.cli import add_common_arguments, config_from_args, emit, get_panel, resolve_source, setup_logging
from surge.dataset import add_cross_sectional_ranks, build_dataset, split_by_date
from surge.discovery import run_discovery
from surge.features import FEATURE_SPECS


def main() -> int:
    parser = argparse.ArgumentParser(description="SURGE30 사후 기술적 분석 / 규칙 마이닝")
    add_common_arguments(parser)
    parser.add_argument("--holdout-start", default=None, help="검증 시작일 YYYYMMDD (기본: 마지막 1년)")
    parser.add_argument("--date-step", type=int, default=1, help="학습 표본 날짜 간격(속도 조절)")
    parser.add_argument("--output", default=None, help="모델 아티팩트 저장 경로")
    parser.add_argument("--report", default=None, help="리프트 리포트 마크다운 저장 경로")
    args = parser.parse_args()
    setup_logging(args.verbose)

    config = config_from_args(args)
    source = resolve_source(args, config)
    panel = get_panel(args, config, source)

    dataset = build_dataset(panel, config, date_step=args.date_step)
    dataset = add_cross_sectional_ranks(dataset)

    holdout = args.holdout_start
    if not holdout:
        last = dataset["date"].max()
        holdout = (last - pd.DateOffset(years=1)).strftime("%Y%m%d")
    train, validation = split_by_date(dataset, holdout)
    if train.empty:
        emit({"ok": False, "reason": "학습 구간이 비었습니다", "holdout_start": holdout})
        return 2

    artifact = run_discovery(train, config, validation=validation)

    output = Path(args.output) if args.output else Path(config.model_path)
    artifact.save(output)

    report_path = Path(args.report) if args.report else output.with_name("surge_discovery_report.md")
    report_path.write_text(_markdown(artifact, holdout), encoding="utf-8")

    emit(
        {
            "ok": True,
            "artifact": str(output),
            "report": str(report_path),
            "train_rows": int(len(train)),
            "validation_rows": int(len(validation)),
            "base_rate": round(artifact.base_rate, 5),
            "holdout_start": holdout,
            "model_report": artifact.model.report,
            "holdout_report": artifact.validation.get("holdout", {}),
            "n_rules": len(artifact.rules),
            "top_rules": [rule.describe() for rule in artifact.rules[:5]],
        }
    )
    return 0


def _markdown(artifact, holdout: str) -> str:
    lines = [
        "# SURGE30 사후 기술적 분석 리포트",
        "",
        f"- 라벨: 다음 거래일 시가 매수 후 {artifact.config.get('horizon_days')}거래일 내 "
        f"+{float(artifact.config.get('target_gain', 0.3)) * 100:.0f}% 선도달",
        f"- 학습 구간: {artifact.model.trained_on}",
        f"- 검증 시작: {holdout}",
        f"- 시장 기저 확률: {artifact.base_rate * 100:.2f}%",
        "",
        "## 모델 성능",
        "",
        f"- 학습: {artifact.model.report}",
        f"- 검증: {artifact.validation.get('holdout', {})}",
        "",
        "AUC 0.5는 동전던지기입니다. 검증 AUC가 0.55 아래로 내려가면 그 모델로 실전을 돌리면 안 됩니다.",
        "",
        "## 특징별 리프트 (상위 15개)",
        "",
        "리프트 = 해당 분위의 목표 달성률 / 시장 기저 확률. 10분위(0~9) 중 9가 가장 높은 값 구간입니다.",
        "",
        "| 지표 | 분류 | 최고분위 | 최고리프트 | 달성률 | 최저리프트 | 스프레드 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in artifact.feature_lift[:15]:
        lines.append(
            f"| {row['korean']} | {row['group']} | {row['best_bucket']} | {row['best_lift']:.2f} "
            f"| {row['best_hit_rate'] * 100:.2f}% | {row['worst_lift']:.2f} | {row['spread']:.2f} |"
        )

    lines += [
        "",
        "## 마이닝된 규칙",
        "",
        "| 규칙 | 표본 | 달성률 | 리프트 | 평균 최고수익 |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for rule in artifact.rules:
        lines.append(
            f"| {rule.describe()} | {rule.support:,} | {rule.precision * 100:.1f}% "
            f"| {rule.lift:.2f} | {rule.avg_max_gain * 100:.1f}% |"
        )

    holdout_rules = artifact.validation.get("rules", [])
    if holdout_rules:
        lines += [
            "",
            "## 규칙 검증 구간 재측정",
            "",
            "학습 구간 리프트가 검증 구간에서 절반 이하로 떨어지면 과적합을 의심해야 합니다.",
            "",
            "| 규칙 | 검증 표본 | 검증 달성률 | 검증 리프트 |",
            "| --- | ---: | ---: | ---: |",
        ]
        for row in holdout_rules:
            lines.append(
                f"| {row['description']} | {row.get('support', 0):,} "
                f"| {row.get('precision', 0) * 100:.1f}% | {row.get('lift', 0):.2f} |"
            )

    lines += [
        "",
        "## 모델 상위 가중치",
        "",
        "| 지표 | 가중치 |",
        "| --- | ---: |",
    ]
    for item in artifact.model.top_drivers(15):
        feature = item["feature"].removesuffix("_r")
        korean = FEATURE_SPECS.get(feature, (feature, ""))[0]
        lines.append(f"| {korean} | {item['weight']:+.3f} |")

    lines += ["", "수익은 보장되지 않습니다. 이 표는 과거 통계이며 시장 구조가 바뀌면 무효가 됩니다.", ""]
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
