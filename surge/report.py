"""추천 결과 출력 포맷.

세 가지 형태로 낸다.

- `surge_latest.json`  : 이 시스템 고유 포맷. 모든 근거와 지표를 그대로 담는다.
- 대시보드 호환 JSON   : 기존 PRISM/AI WIN 대시보드가 읽는 모양. 화면을 새로 만들 필요가 없다.
- 마크다운 / 텔레그램  : 사람이 아침에 읽는 형태.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from surge.config import SurgeConfig
from surge.discovery import DiscoveryArtifact
from surge.ranker import RecommendationSet

TRIGGER_LABEL = "1개월 +30% 급등 후보"


def to_native_payload(
    recommendation: RecommendationSet, artifact: DiscoveryArtifact, config: SurgeConfig
) -> dict[str, Any]:
    payload = recommendation.to_dict()
    payload["schema"] = "surge30/recommendation/1"
    payload["strategy"] = {
        "target_gain_pct": round(config.target_gain * 100, 1),
        "horizon_days": config.horizon_days,
        "stop_loss_pct": round(config.stop_loss * 100, 1),
        "base_rate": round(artifact.base_rate, 6),
        "model_trained_on": artifact.model.trained_on,
        "model_report": artifact.model.report,
        "weights": {
            "technical": config.weight_technical,
            "fundamental": config.weight_fundamental,
        },
        "top_rules": [rule.to_dict() for rule in artifact.rules[:5]],
    }
    return payload


def to_dashboard_payload(
    recommendation: RecommendationSet, artifact: DiscoveryArtifact, config: SurgeConfig
) -> dict[str, Any]:
    """기존 대시보드가 읽는 트리거-그룹 모양으로 변환."""

    rows = []
    for candidate in recommendation.candidates:
        reasons = list(candidate.technical_reasons) + list(candidate.fundamental_reasons)
        rows.append(
            {
                "rank": candidate.rank,
                "code": candidate.ticker,
                "name": candidate.name,
                "trigger_type": TRIGGER_LABEL,
                "market": candidate.market,
                "current_price": candidate.reference_price,
                "change_rate": round(candidate.probability_lift, 2),
                "profit_score": candidate.final_score,
                "adaptive_profit_score": candidate.final_score,
                "surge_probability_pct": round(candidate.surge_probability * 100, 2),
                "holding_value_score": candidate.holding_value_score,
                "technical_score": candidate.technical_score,
                "target_price": candidate.target_price,
                "stop_loss_price": candidate.stop_price,
                "stop_loss_pct": candidate.stop_loss_pct,
                "take_profit_trigger_pct": candidate.target_gain_pct,
                "holding_days": candidate.holding_days,
                "score_reasons": reasons,
                "risk_notes": candidate.risk_notes,
                "fundamental_summary": candidate.fundamental_summary,
                "source": "surge30",
            }
        )

    return {
        "metadata": {
            "trigger_mode": "morning",
            "trade_date": recommendation.base_date,
            "execution_date": recommendation.execution_date,
            "source": "surge30",
            "note": (
                f"기준일 종가 기준 선별, {recommendation.execution_date} 시가 매수 가정. "
                f"목표 +{round(config.target_gain * 100)}% / {config.horizon_days}거래일."
            ),
            **recommendation.metadata,
        },
        TRIGGER_LABEL: rows,
    }


def to_markdown(
    recommendation: RecommendationSet, artifact: DiscoveryArtifact, config: SurgeConfig
) -> str:
    meta = recommendation.metadata
    lines = [
        f"# SURGE30 추천 ({recommendation.base_date} 종가 기준)",
        "",
        f"- 매수 가정 시점: {recommendation.execution_date} 시가",
        f"- 목표: {config.horizon_days}거래일(약 1개월) 내 +{config.target_gain * 100:.0f}%",
        f"- 손절: -{config.stop_loss * 100:.0f}% (종목 변동성에 따라 조정)",
        f"- 학습 구간: {artifact.model.trained_on}",
        f"- 시장 기저 확률: {artifact.base_rate * 100:.2f}%",
        "",
    ]

    if meta.get("status") != "ok" or not recommendation.candidates:
        lines += [
            "## 오늘의 결론: 추천 없음",
            "",
            f"사유: {meta.get('reason', '조건 미충족')}",
            "",
            "조건을 억지로 낮춰 채우지 않는 것이 이 시스템의 기본 동작입니다.",
        ]
        return "\n".join(lines) + "\n"

    lines += [
        f"- 전체 유니버스: {meta.get('universe_size', 0):,}종목",
        f"- 리프트 문턱 통과: {meta.get('passed_lift_gate', 0):,}종목",
        f"- 보유가치 통과: {meta.get('fundamental_qualified', 0):,}종목",
        "",
        "## 추천 종목",
        "",
        "| 순위 | 종목 | 시장 | 기준가 | 목표가 | 손절가 | 급등확률 | 보유가치 | 종합 |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for candidate in recommendation.candidates:
        lines.append(
            f"| {candidate.rank} | {candidate.name}({candidate.ticker}) | {candidate.market} "
            f"| {candidate.reference_price:,.0f} | {candidate.target_price:,.0f} "
            f"| {candidate.stop_price:,.0f} | {candidate.surge_probability * 100:.1f}% "
            f"({candidate.probability_lift:.1f}배) | {candidate.holding_value_score:.0f} "
            f"| {candidate.final_score:.0f} |"
        )

    lines += ["", "## 종목별 근거", ""]
    for candidate in recommendation.candidates:
        lines += [
            f"### {candidate.rank}. {candidate.name} ({candidate.ticker})",
            "",
            f"- 기본적: {candidate.fundamental_summary}",
        ]
        if candidate.fundamental_flags:
            lines.append(f"- 재무 주의: {candidate.fundamental_flags}")
        for reason in candidate.technical_reasons:
            lines.append(f"- 기술적: {reason}")
        for reason in candidate.fundamental_reasons:
            lines.append(f"- 보유가치: {reason}")
        for note in candidate.risk_notes:
            lines.append(f"- 리스크: {note}")
        lines.append("")

    lines += [
        "## 운용 규칙",
        "",
        f"1. {recommendation.execution_date} 시가에 분할 매수합니다.",
        f"2. +{config.target_gain * 100:.0f}% 도달 시 익절합니다.",
        "3. 손절가 이탈 시 즉시 정리합니다. 목표 도달보다 손절이 먼저 오는 경우가 패배입니다.",
        f"4. {config.horizon_days}거래일이 지나면 목표 미달이어도 재평가합니다. 이때 계속 보유할지는 "
        "보유가치 점수가 판단 근거입니다.",
        "",
        "이 시스템은 과거 통계적 우위를 근거로 후보를 제시할 뿐이며 수익을 보장하지 않습니다.",
    ]
    return "\n".join(lines) + "\n"


def to_telegram_text(recommendation: RecommendationSet, config: SurgeConfig) -> str:
    if not recommendation.candidates:
        return (
            f"[SURGE30] {recommendation.base_date} 추천 없음\n"
            f"사유: {recommendation.metadata.get('reason', '조건 미충족')}"
        )
    header = (
        f"[SURGE30] {recommendation.execution_date} 시가 매수 후보 "
        f"({len(recommendation.candidates)}종목)\n"
        f"목표 +{config.target_gain * 100:.0f}% / {config.horizon_days}거래일"
    )
    lines = [header, ""]
    for candidate in recommendation.candidates:
        lines.append(
            f"{candidate.rank}. {candidate.name}({candidate.ticker}) "
            f"{candidate.reference_price:,.0f}원 → 목표 {candidate.target_price:,.0f} / "
            f"손절 {candidate.stop_price:,.0f}\n"
            f"   급등확률 {candidate.surge_probability * 100:.1f}% "
            f"(기저 {candidate.probability_lift:.1f}배) · 보유가치 {candidate.holding_value_score:.0f}점"
        )
    return "\n".join(lines)


def write_outputs(
    recommendation: RecommendationSet,
    artifact: DiscoveryArtifact,
    config: SurgeConfig,
    *,
    dashboard_dir: Path | None = None,
) -> dict[str, str]:
    """대시보드 디렉터리에 결과 파일들을 쓴다."""

    directory = Path(dashboard_dir) if dashboard_dir else config.dashboard_path
    directory.mkdir(parents=True, exist_ok=True)
    history = directory / "surge_history"
    history.mkdir(parents=True, exist_ok=True)

    native = to_native_payload(recommendation, artifact, config)
    dashboard = to_dashboard_payload(recommendation, artifact, config)
    markdown = to_markdown(recommendation, artifact, config)

    written: dict[str, str] = {}
    for path, content in (
        (directory / "surge_latest.json", _json(native)),
        (directory / "surge_dashboard.json", _json(dashboard)),
        (directory / "surge_latest.md", markdown),
        (history / f"{recommendation.base_date}.json", _json(native)),
    ):
        path.write_text(content, encoding="utf-8")
        written[path.name] = str(path)
    return written


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n"
