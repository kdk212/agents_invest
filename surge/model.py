"""급등 확률 모델.

scikit-learn 없이 numpy 만으로 L2 정규화 로지스틱 회귀를 IRLS(Newton)로 적합한다.
의존성을 늘리지 않으려는 이유도 있지만, 계수를 그대로 JSON에 적어두고 운영 서버에서
"오늘 이 종목이 왜 뽑혔는지"를 항목별 기여도로 분해해 보여주기 위해서다.

양성 사건(1개월 +30%)은 드물기 때문에, 학습 시 음성 표본만 다운샘플링하고 절편을
사전확률로 되돌린다. 이렇게 하면 학습 속도는 수십 배 빨라지면서 확률 보정은 유지된다.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd


@dataclass
class TrainingReport:
    n_samples: int
    n_positive: int
    base_rate: float
    auc: float
    top_decile_lift: float
    precision_at_k: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_samples": self.n_samples,
            "n_positive": self.n_positive,
            "base_rate": round(self.base_rate, 6),
            "auc": round(self.auc, 4),
            "top_decile_lift": round(self.top_decile_lift, 3),
            "precision_at_k": {key: round(value, 4) for key, value in self.precision_at_k.items()},
        }


@dataclass
class SurgeModel:
    """rank 특징 -> 1개월 +30% 확률."""

    features: list[str]
    weights: list[float]
    intercept: float
    base_rate: float = 0.0
    trained_on: str = ""
    report: dict[str, Any] = field(default_factory=dict)

    # -- 학습 -------------------------------------------------------------
    @classmethod
    def fit(
        cls,
        frame: pd.DataFrame,
        feature_columns: list[str],
        label_column: str = "win_clean",
        *,
        l2: float = 3.0,
        max_negative_ratio: float = 12.0,
        max_iter: int = 40,
        seed: int = 20260805,
    ) -> "SurgeModel":
        matrix, target = _design_matrix(frame, feature_columns, label_column)
        base = float(target.mean()) if target.size else 0.0

        sampled_x, sampled_y, keep_fraction = _downsample_negatives(
            matrix, target, max_negative_ratio, seed
        )
        weights = _fit_irls(sampled_x, sampled_y, l2=l2, max_iter=max_iter)
        intercept = float(weights[0] + math.log(keep_fraction)) if keep_fraction > 0 else float(weights[0])

        model = cls(
            features=list(feature_columns),
            weights=[float(value) for value in weights[1:]],
            intercept=intercept,
            base_rate=base,
            trained_on=_range_text(frame),
        )
        model.report = model.evaluate(frame, label_column).to_dict()
        return model

    # -- 추론 -------------------------------------------------------------
    def predict_proba(self, frame: pd.DataFrame) -> pd.Series:
        matrix = _feature_matrix(frame, self.features)
        logit = matrix @ np.asarray(self.weights, dtype="float64") + self.intercept
        return pd.Series(_sigmoid(logit), index=frame.index, name="surge_probability")

    def contributions(self, row: pd.Series) -> dict[str, float]:
        """한 종목의 로짓 기여도 분해. 추천 사유 설명에 쓴다."""

        result = {}
        for name, weight in zip(self.features, self.weights):
            value = row.get(name)
            if value is None or (isinstance(value, float) and math.isnan(value)):
                value = 0.5
            result[name] = float(weight) * (float(value) - 0.5)
        return result

    # -- 평가 -------------------------------------------------------------
    def evaluate(self, frame: pd.DataFrame, label_column: str = "win_clean") -> TrainingReport:
        probability = self.predict_proba(frame).to_numpy()
        target = frame[label_column].to_numpy(dtype="float64")
        valid = ~np.isnan(target)
        probability, target = probability[valid], target[valid]
        base = float(target.mean()) if target.size else 0.0

        precision = {}
        order = np.argsort(-probability)
        for k in (100, 500, 2000):
            if target.size >= k:
                precision[f"top{k}"] = float(target[order[:k]].mean())

        decile = max(int(len(target) * 0.1), 1)
        top_rate = float(target[order[:decile]].mean()) if target.size else 0.0
        return TrainingReport(
            n_samples=int(target.size),
            n_positive=int(target.sum()),
            base_rate=base,
            auc=_auc(target, probability),
            top_decile_lift=(top_rate / base) if base > 0 else 0.0,
            precision_at_k=precision,
        )

    # -- 직렬화 -----------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "features": self.features,
            "weights": [round(value, 6) for value in self.weights],
            "intercept": round(self.intercept, 6),
            "base_rate": round(self.base_rate, 6),
            "trained_on": self.trained_on,
            "report": self.report,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "SurgeModel":
        return cls(
            features=list(payload["features"]),
            weights=[float(value) for value in payload["weights"]],
            intercept=float(payload["intercept"]),
            base_rate=float(payload.get("base_rate", 0.0)),
            trained_on=str(payload.get("trained_on", "")),
            report=dict(payload.get("report", {})),
        )

    def save(self, path: str | Path) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    @classmethod
    def load(cls, path: str | Path) -> "SurgeModel":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    def top_drivers(self, limit: int = 12) -> list[dict[str, Any]]:
        pairs = sorted(
            zip(self.features, self.weights), key=lambda item: abs(item[1]), reverse=True
        )
        return [{"feature": name, "weight": round(weight, 4)} for name, weight in pairs[:limit]]


def _design_matrix(
    frame: pd.DataFrame, feature_columns: list[str], label_column: str
) -> tuple[np.ndarray, np.ndarray]:
    target = frame[label_column].to_numpy(dtype="float64")
    valid = ~np.isnan(target)
    matrix = _feature_matrix(frame.loc[valid], feature_columns)
    return matrix, target[valid]


def _feature_matrix(frame: pd.DataFrame, feature_columns: list[str]) -> np.ndarray:
    missing = [name for name in feature_columns if name not in frame.columns]
    if missing:
        raise KeyError(f"모델이 요구하는 특징이 없습니다: {missing[:5]}")
    matrix = frame[feature_columns].to_numpy(dtype="float64")
    # rank 특징은 [0,1] 이므로 결측은 중앙값 0.5 로 채운다.
    return np.where(np.isnan(matrix), 0.5, matrix)


def _downsample_negatives(
    matrix: np.ndarray, target: np.ndarray, max_ratio: float, seed: int
) -> tuple[np.ndarray, np.ndarray, float]:
    positive_index = np.flatnonzero(target > 0.5)
    negative_index = np.flatnonzero(target <= 0.5)
    if positive_index.size == 0 or negative_index.size == 0:
        return _with_bias(matrix), target, 1.0

    budget = int(min(negative_index.size, max(positive_index.size * max_ratio, 5000)))
    if budget >= negative_index.size:
        return _with_bias(matrix), target, 1.0

    rng = np.random.default_rng(seed)
    chosen = rng.choice(negative_index, size=budget, replace=False)
    index = np.concatenate([positive_index, chosen])
    rng.shuffle(index)
    fraction = budget / negative_index.size
    return _with_bias(matrix[index]), target[index], fraction


def _with_bias(matrix: np.ndarray) -> np.ndarray:
    return np.hstack([np.ones((matrix.shape[0], 1)), matrix])


def _fit_irls(matrix: np.ndarray, target: np.ndarray, *, l2: float, max_iter: int) -> np.ndarray:
    n_features = matrix.shape[1]
    weights = np.zeros(n_features, dtype="float64")
    penalty = np.eye(n_features) * l2
    penalty[0, 0] = 0.0  # 절편은 정규화하지 않는다.

    for _ in range(max_iter):
        probability = _sigmoid(matrix @ weights)
        variance = np.clip(probability * (1 - probability), 1e-6, None)
        gradient = matrix.T @ (target - probability) - 2 * penalty @ weights
        hessian = (matrix.T * variance) @ matrix + 2 * penalty
        try:
            step = np.linalg.solve(hessian, gradient)
        except np.linalg.LinAlgError:
            step = np.linalg.lstsq(hessian, gradient, rcond=None)[0]
        weights = weights + step
        if np.max(np.abs(step)) < 1e-7:
            break
    return weights


def _sigmoid(values: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(values, -35, 35)))


def _auc(target: np.ndarray, score: np.ndarray) -> float:
    positive = target > 0.5
    n_pos = int(positive.sum())
    n_neg = int(target.size - n_pos)
    if n_pos == 0 or n_neg == 0:
        return 0.5
    ranks = pd.Series(score).rank().to_numpy()
    return float((ranks[positive].sum() - n_pos * (n_pos + 1) / 2) / (n_pos * n_neg))


def _range_text(frame: pd.DataFrame) -> str:
    if "date" not in frame.columns or frame.empty:
        return ""
    start = pd.Timestamp(frame["date"].min()).date().isoformat()
    end = pd.Timestamp(frame["date"].max()).date().isoformat()
    return f"{start}~{end}"
