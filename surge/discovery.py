"""사후 기술적 분석 (ex-post discovery).

"한 달 안에 30% 오른 종목들은 그 직전에 어떤 모습이었나"를 과거 데이터에서 역으로
캐낸다. 세 가지 산출물을 만든다.

1. 특징별 리프트 표: 각 지표를 당일 시장 안에서 10분위로 나눴을 때, 분위별 목표 달성률이
   기저 확률의 몇 배인지. 어떤 지표가 실제로 정보가 있는지 눈으로 확인하는 용도.
2. 규칙: 리프트가 높은 조건을 최대 3개까지 탐욕적으로 결합한 해석 가능한 규칙.
   추천 사유 문구로 그대로 나간다.
3. 로지스틱 가중치: 모든 지표를 함께 쓴 확률 모델. 실제 순위 매김은 이쪽이 담당한다.

규칙과 모델은 반드시 학습 구간에서만 만들고, 검증 구간에서 다시 측정한다.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from surge.config import SurgeConfig
from surge.dataset import RANK_SUFFIX, rank_columns
from surge.features import FEATURE_SPECS
from surge.model import SurgeModel

LOGGER = logging.getLogger(__name__)

#: 규칙 후보로 쓸 분위 조건. (라벨, 연산, 임계값)
ATOM_TEMPLATES: tuple[tuple[str, str, float], ...] = (
    ("상위 10%", ">=", 0.90),
    ("상위 20%", ">=", 0.80),
    ("상위 30%", ">=", 0.70),
    ("하위 10%", "<=", 0.10),
    ("하위 20%", "<=", 0.20),
    ("하위 30%", "<=", 0.30),
)


@dataclass(frozen=True)
class RuleTerm:
    feature: str
    operator: str
    threshold: float
    label: str

    def mask(self, frame: pd.DataFrame) -> np.ndarray:
        column = f"{self.feature}{RANK_SUFFIX}"
        values = frame[column].to_numpy(dtype="float64")
        if self.operator == ">=":
            return values >= self.threshold
        return values <= self.threshold

    def describe(self) -> str:
        korean = FEATURE_SPECS.get(self.feature, (self.feature, ""))[0]
        return f"{korean} {self.label}"


@dataclass
class Rule:
    terms: list[RuleTerm]
    support: int
    hits: int
    precision: float
    lift: float
    avg_max_gain: float
    avg_forward_return: float

    def mask(self, frame: pd.DataFrame) -> np.ndarray:
        result = np.ones(len(frame), dtype=bool)
        for term in self.terms:
            result &= term.mask(frame)
        return result

    def describe(self) -> str:
        return " + ".join(term.describe() for term in self.terms)

    def to_dict(self) -> dict[str, Any]:
        return {
            "terms": [asdict(term) for term in self.terms],
            "description": self.describe(),
            "support": self.support,
            "hits": self.hits,
            "precision": round(self.precision, 5),
            "lift": round(self.lift, 3),
            "avg_max_gain": round(self.avg_max_gain, 5),
            "avg_forward_return": round(self.avg_forward_return, 5),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "Rule":
        return cls(
            terms=[RuleTerm(**term) for term in payload["terms"]],
            support=int(payload["support"]),
            hits=int(payload["hits"]),
            precision=float(payload["precision"]),
            lift=float(payload["lift"]),
            avg_max_gain=float(payload.get("avg_max_gain", 0.0)),
            avg_forward_return=float(payload.get("avg_forward_return", 0.0)),
        )


@dataclass
class DiscoveryArtifact:
    """운영 서버가 읽는 단일 산출물."""

    model: SurgeModel
    rules: list[Rule]
    feature_lift: list[dict[str, Any]]
    base_rate: float
    label: str
    config: dict[str, Any] = field(default_factory=dict)
    validation: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "surge30/discovery/1",
            "label": self.label,
            "base_rate": round(self.base_rate, 6),
            "model": self.model.to_dict(),
            "rules": [rule.to_dict() for rule in self.rules],
            "feature_lift": self.feature_lift,
            "config": self.config,
            "validation": self.validation,
        }

    def save(self, path: str | Path) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    @classmethod
    def load(cls, path: str | Path) -> "DiscoveryArtifact":
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(
            model=SurgeModel.from_dict(payload["model"]),
            rules=[Rule.from_dict(item) for item in payload.get("rules", [])],
            feature_lift=list(payload.get("feature_lift", [])),
            base_rate=float(payload.get("base_rate", 0.0)),
            label=str(payload.get("label", "win_clean")),
            config=dict(payload.get("config", {})),
            validation=dict(payload.get("validation", {})),
        )

    def matching_rules(self, row: pd.Series, limit: int = 3) -> list[Rule]:
        frame = row.to_frame().T
        matched = [rule for rule in self.rules if bool(rule.mask(frame)[0])]
        matched.sort(key=lambda rule: rule.lift, reverse=True)
        return matched[:limit]


def feature_lift_table(
    dataset: pd.DataFrame, feature: str, label: str = "win_clean", bins: int = 10
) -> pd.DataFrame:
    """한 특징의 분위별 목표 달성률과 리프트."""

    column = f"{feature}{RANK_SUFFIX}"
    if column not in dataset.columns:
        raise KeyError(f"rank 컬럼이 없습니다: {column}")
    frame = dataset[[column, label, "fwd_max_gain"]].dropna(subset=[column, label])
    if frame.empty:
        return pd.DataFrame()
    base = float(frame[label].mean())
    bucket = np.clip((frame[column].to_numpy() * bins).astype(int), 0, bins - 1)
    grouped = frame.assign(bucket=bucket).groupby("bucket")
    table = grouped.agg(
        support=(label, "size"),
        hit_rate=(label, "mean"),
        avg_max_gain=("fwd_max_gain", "mean"),
    )
    table["lift"] = table["hit_rate"] / base if base > 0 else 0.0
    table["feature"] = feature
    return table.reset_index()


def feature_lift_summary(
    dataset: pd.DataFrame, label: str = "win_clean", bins: int = 10
) -> list[dict[str, Any]]:
    """모든 특징에 대해 최고/최저 분위 리프트를 모아 정렬한다."""

    summary: list[dict[str, Any]] = []
    base = float(dataset[label].mean())
    for column in rank_columns(dataset):
        feature = column[: -len(RANK_SUFFIX)]
        table = feature_lift_table(dataset, feature, label=label, bins=bins)
        if table.empty:
            continue
        best = table.loc[table["lift"].idxmax()]
        worst = table.loc[table["lift"].idxmin()]
        summary.append(
            {
                "feature": feature,
                "korean": FEATURE_SPECS.get(feature, (feature, ""))[0],
                "group": FEATURE_SPECS.get(feature, ("", ""))[1],
                "best_bucket": int(best["bucket"]),
                "best_lift": round(float(best["lift"]), 3),
                "best_hit_rate": round(float(best["hit_rate"]), 5),
                "best_avg_max_gain": round(float(best["avg_max_gain"]), 5),
                "worst_bucket": int(worst["bucket"]),
                "worst_lift": round(float(worst["lift"]), 3),
                "spread": round(float(best["lift"] - worst["lift"]), 3),
                "base_rate": round(base, 6),
            }
        )
    summary.sort(key=lambda item: item["spread"], reverse=True)
    return summary


def mine_rules(
    dataset: pd.DataFrame,
    config: SurgeConfig,
    label: str = "win_clean",
    *,
    max_rules: int = 12,
) -> list[Rule]:
    """리프트가 높은 조건을 탐욕적으로 결합해 해석 가능한 규칙을 만든다."""

    target = dataset[label].to_numpy(dtype="float64")
    valid = ~np.isnan(target)
    frame = dataset.loc[valid].reset_index(drop=True)
    target = target[valid]
    base = float(target.mean())
    if base <= 0:
        return []

    max_gain = frame["fwd_max_gain"].to_numpy(dtype="float64")
    forward = frame["fwd_return"].to_numpy(dtype="float64")

    atoms = _build_atoms(frame)
    scored_atoms = []
    for term, mask in atoms:
        stats = _score(mask, target, max_gain, forward, base)
        if stats and stats["support"] >= config.min_rule_support:
            scored_atoms.append((term, mask, stats))
    scored_atoms.sort(key=lambda item: item[2]["lift"], reverse=True)
    if not scored_atoms:
        return []

    rules: list[Rule] = []
    used_seeds: set[str] = set()
    seen_terms: set[frozenset[tuple[str, str, float]]] = set()
    for seed_term, seed_mask, seed_stats in scored_atoms:
        if len(rules) >= max_rules:
            break
        if seed_term.feature in used_seeds:
            continue
        used_seeds.add(seed_term.feature)

        terms = [seed_term]
        mask = seed_mask
        stats = seed_stats
        for _ in range(config.max_rule_terms - 1):
            best = None
            for term, candidate_mask, _ in scored_atoms:
                if term.feature in {existing.feature for existing in terms}:
                    continue
                combined = mask & candidate_mask
                candidate_stats = _score(combined, target, max_gain, forward, base)
                if not candidate_stats or candidate_stats["support"] < config.min_rule_support:
                    continue
                if candidate_stats["lift"] > stats["lift"] * 1.05:
                    if best is None or candidate_stats["lift"] > best[2]["lift"]:
                        best = (term, combined, candidate_stats)
            if best is None:
                break
            terms.append(best[0])
            mask, stats = best[1], best[2]

        signature = frozenset((term.feature, term.operator, term.threshold) for term in terms)
        if signature in seen_terms:
            continue
        seen_terms.add(signature)

        rules.append(
            Rule(
                terms=terms,
                support=int(stats["support"]),
                hits=int(stats["hits"]),
                precision=float(stats["precision"]),
                lift=float(stats["lift"]),
                avg_max_gain=float(stats["avg_max_gain"]),
                avg_forward_return=float(stats["avg_forward_return"]),
            )
        )

    rules.sort(key=lambda rule: rule.lift, reverse=True)
    return rules


def run_discovery(
    train: pd.DataFrame,
    config: SurgeConfig,
    *,
    label: str = "win_clean",
    validation: pd.DataFrame | None = None,
) -> DiscoveryArtifact:
    """학습 구간에서 리프트/규칙/모델을 만들고, 검증 구간에서 다시 측정한다."""

    features = rank_columns(train)
    if not features:
        raise RuntimeError("rank 컬럼이 없습니다. add_cross_sectional_ranks 를 먼저 호출하세요.")

    LOGGER.info("특징 리프트 계산 중 (%d개 특징, %d행)", len(features), len(train))
    lift = feature_lift_summary(train, label=label)

    LOGGER.info("규칙 마이닝 중")
    rules = mine_rules(train, config, label=label)

    LOGGER.info("확률 모델 적합 중")
    model = SurgeModel.fit(train, features, label_column=label, l2=config.l2_penalty)

    artifact = DiscoveryArtifact(
        model=model,
        rules=rules,
        feature_lift=lift,
        base_rate=float(train[label].mean()),
        label=label,
        config=config.to_dict(),
    )

    if validation is not None and not validation.empty:
        report = model.evaluate(validation, label_column=label)
        artifact.validation = {
            "holdout": report.to_dict(),
            "period": _range_text(validation),
            "rules": [
                {
                    "description": rule.describe(),
                    **_holdout_rule_stats(rule, validation, label),
                }
                for rule in rules[:8]
            ],
        }
    return artifact


def _build_atoms(frame: pd.DataFrame) -> list[tuple[RuleTerm, np.ndarray]]:
    atoms: list[tuple[RuleTerm, np.ndarray]] = []
    for column in rank_columns(frame):
        feature = column[: -len(RANK_SUFFIX)]
        for label, operator, threshold in ATOM_TEMPLATES:
            term = RuleTerm(feature=feature, operator=operator, threshold=threshold, label=label)
            atoms.append((term, term.mask(frame)))
    return atoms


def _score(
    mask: np.ndarray,
    target: np.ndarray,
    max_gain: np.ndarray,
    forward: np.ndarray,
    base: float,
) -> dict[str, float] | None:
    support = int(mask.sum())
    if support == 0:
        return None
    selected = target[mask]
    precision = float(selected.mean())
    return {
        "support": support,
        "hits": float(selected.sum()),
        "precision": precision,
        "lift": precision / base if base > 0 else 0.0,
        "avg_max_gain": float(np.nanmean(max_gain[mask])) if support else 0.0,
        "avg_forward_return": float(np.nanmean(forward[mask])) if support else 0.0,
    }


def _holdout_rule_stats(rule: Rule, validation: pd.DataFrame, label: str) -> dict[str, Any]:
    mask = rule.mask(validation)
    target = validation[label].to_numpy(dtype="float64")
    ok = mask & ~np.isnan(target)
    base = float(np.nanmean(target)) if target.size else 0.0
    support = int(ok.sum())
    if support == 0:
        return {"support": 0, "precision": 0.0, "lift": 0.0}
    precision = float(target[ok].mean())
    return {
        "support": support,
        "precision": round(precision, 5),
        "lift": round(precision / base, 3) if base > 0 else 0.0,
    }


def _range_text(frame: pd.DataFrame) -> str:
    if frame.empty or "date" not in frame.columns:
        return ""
    start = pd.Timestamp(frame["date"].min()).date().isoformat()
    end = pd.Timestamp(frame["date"].max()).date().isoformat()
    return f"{start}~{end}"
