"""워크포워드 백테스트.

과거 전체로 모델을 만들고 그 과거를 다시 맞히는 것은 아무 의미가 없다. 여기서는
학습 구간과 검증 구간을 시간으로 자르고, 검증 구간을 앞으로 굴리며 매일의 선별을
그대로 재현한다. 실전 추천 경로와 같은 함수(자격 필터, 리프트 문턱, 보유가치 우선순위)를
쓰기 때문에 백테스트에서 본 숫자와 운영에서 나오는 숫자가 같은 규칙으로 만들어진다.

거래 결과는 라벨의 경로 정보로 결정한다.

    목표 선도달  -> +30% 익절
    손절 선도달  -> -손절폭
    둘 다 미도달 -> 21거래일 뒤 종가 청산

여기에 왕복 비용을 뺀다.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from surge.config import SurgeConfig
from surge.dataset import rank_columns
from surge.fundamentals import FundamentalInputs, holding_value_scores
from surge.model import SurgeModel

LOGGER = logging.getLogger(__name__)


@dataclass
class BacktestResult:
    trades: pd.DataFrame
    summary: dict[str, Any]
    folds: list[dict[str, Any]] = field(default_factory=list)
    equity: pd.DataFrame = field(default_factory=pd.DataFrame)

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary,
            "folds": self.folds,
            "n_trades": int(len(self.trades)),
        }


def walk_forward(
    dataset: pd.DataFrame,
    config: SurgeConfig,
    *,
    label: str = "win_clean",
    min_train_positives: int = 200,
) -> BacktestResult:
    """연 단위로 학습/검증 구간을 굴리며 전체 선별 로직을 재현한다."""

    features = rank_columns(dataset)
    if not features:
        raise RuntimeError("rank 컬럼이 필요합니다. add_cross_sectional_ranks 를 먼저 호출하세요.")

    dataset = dataset.sort_values("date").reset_index(drop=True)
    dates = pd.to_datetime(dataset["date"])
    first, last = dates.min(), dates.max()

    folds: list[dict[str, Any]] = []
    all_trades: list[pd.DataFrame] = []

    cut = first + pd.DateOffset(years=config.walkforward_train_years)
    while cut < last:
        cut_end = min(cut + pd.DateOffset(years=config.walkforward_test_years), last)
        train = dataset[dates < cut]
        test = dataset[(dates >= cut) & (dates < cut_end)]
        if train[label].sum() < min_train_positives or test.empty:
            cut = cut_end
            continue

        model = SurgeModel.fit(train, features, label_column=label, l2=config.l2_penalty)
        base = float(train[label].mean())
        picks = _select_over_period(test, model, base, config)
        report = model.evaluate(test, label_column=label)

        fold = {
            "train": f"{train['date'].min().date()}~{train['date'].max().date()}",
            "test": f"{test['date'].min().date()}~{test['date'].max().date()}",
            "train_base_rate": round(base, 5),
            "test_base_rate": round(float(test[label].mean()), 5),
            "test_auc": round(report.auc, 4),
            "n_picks": int(len(picks)),
            "pick_hit_rate": round(float(picks[label].mean()), 5) if len(picks) else 0.0,
        }
        fold["pick_lift"] = (
            round(fold["pick_hit_rate"] / fold["test_base_rate"], 2)
            if fold["test_base_rate"] > 0
            else 0.0
        )
        folds.append(fold)
        if len(picks):
            all_trades.append(picks)
        LOGGER.info("fold %s -> 추천 %d건, 달성률 %.2f%%", fold["test"], fold["n_picks"], fold["pick_hit_rate"] * 100)
        cut = cut_end

    if not all_trades:
        return BacktestResult(trades=pd.DataFrame(), summary={"status": "no_trades"}, folds=folds)

    trades = pd.concat(all_trades).sort_values("date").reset_index(drop=True)
    trades = _apply_trade_outcome(trades, config)
    equity = simulate_portfolio(trades, config)
    summary = summarize(trades, equity, folds, config, label=label)
    return BacktestResult(trades=trades, summary=summary, folds=folds, equity=equity)


def _select_over_period(
    test: pd.DataFrame, model: SurgeModel, base: float, config: SurgeConfig
) -> pd.DataFrame:
    """검증 구간의 매 거래일에 대해 실전과 동일한 선별을 수행한다."""

    frame = test.copy()
    frame["surge_probability"] = model.predict_proba(frame)
    frame["probability_lift"] = frame["surge_probability"] / base if base > 0 else 0.0
    frame = frame[frame["probability_lift"] >= config.min_probability_lift]
    if frame.empty:
        return frame

    picks: list[pd.DataFrame] = []
    for _, group in frame.groupby("date", sort=True):
        pool = group.nlargest(min(config.tech_pool_size, len(group)), "surge_probability").copy()
        pool = _attach_holding_value(pool, config)
        pool = pool[pool["holding_value_score"] >= config.min_holding_value_score]
        if pool.empty:
            continue
        pool["technical_score"] = pool["surge_probability"].rank(pct=True) * 100
        pool["fundamental_rank_score"] = pool["holding_value_score"].rank(pct=True) * 100
        pool["final_score"] = (
            config.weight_technical * pool["technical_score"]
            + config.weight_fundamental * pool["fundamental_rank_score"]
        )
        picks.append(pool.nlargest(min(config.top_n, len(pool)), "final_score"))

    if not picks:
        return frame.iloc[0:0]
    return pd.concat(picks)


def _attach_holding_value(pool: pd.DataFrame, config: SurgeConfig) -> pd.DataFrame:
    fundamental_columns = [
        name for name in ("per", "pbr", "eps", "bps", "div", "dps") if name in pool.columns
    ]
    fundamentals = pool.set_index("ticker")[fundamental_columns] if fundamental_columns else pd.DataFrame(index=pool["ticker"])
    inputs = FundamentalInputs(
        fundamentals=fundamentals,
        market_cap=pool.set_index("ticker").get("market_cap", pd.Series(dtype=float)),
        volatility=pool.set_index("ticker").get("vol_60", pd.Series(dtype=float)),
        liquidity=pool.set_index("ticker").get("log_value_20", pd.Series(dtype=float)),
    )
    scored = holding_value_scores(inputs, config)
    out = pool.copy()
    out["holding_value_score"] = out["ticker"].map(scored["holding_value_score"]).fillna(0.0)
    return out


def _apply_trade_outcome(trades: pd.DataFrame, config: SurgeConfig) -> pd.DataFrame:
    out = trades.copy()
    target = float(config.target_gain)
    stop = float(config.stop_loss)

    won = out["win_clean"] > 0.5
    stopped = (~won) & (out["fwd_max_drawdown"] <= -stop)

    gross = np.where(won, target, np.where(stopped, -stop, out["fwd_return"].fillna(0.0)))
    out["gross_return"] = gross
    out["net_return"] = gross - config.round_trip_cost
    out["holding_days"] = np.where(
        won,
        out["days_to_target"].replace([np.inf, -np.inf], np.nan).clip(lower=1),
        config.horizon_days,
    )
    out["holding_days"] = out["holding_days"].fillna(config.horizon_days).clip(1, config.horizon_days)
    out["outcome"] = np.where(won, "target", np.where(stopped, "stop", "timeout"))
    return out


def simulate_portfolio(trades: pd.DataFrame, config: SurgeConfig) -> pd.DataFrame:
    """`top_n` 개의 슬롯을 돌려쓰는 자본 곡선.

    각 슬롯은 독립적인 소액 계좌처럼 굴러간다. 비어 있는 슬롯이 없으면 그날 추천은
    건너뛴다. 실제 운용에서 자금이 한정된 상황을 그대로 반영한다.
    """

    if trades.empty:
        return pd.DataFrame()

    slots = int(max(config.top_n, 1))
    slot_equity = np.full(slots, 1.0 / slots)
    slot_free_at = np.array([pd.Timestamp.min] * slots)
    rows: list[dict[str, Any]] = []

    for _, trade in trades.sort_values("date").iterrows():
        entry_date = pd.Timestamp(trade["date"])
        available = np.flatnonzero(slot_free_at <= entry_date)
        if available.size == 0:
            continue
        slot = int(available[0])
        exit_date = entry_date + pd.tseries.offsets.BDay(int(trade["holding_days"]))
        slot_equity[slot] *= 1 + float(trade["net_return"])
        slot_free_at[slot] = exit_date
        rows.append(
            {
                "date": exit_date,
                "equity": float(slot_equity.sum()),
                "ticker": trade["ticker"],
                "net_return": float(trade["net_return"]),
                "outcome": trade["outcome"],
            }
        )

    if not rows:
        return pd.DataFrame()
    curve = pd.DataFrame(rows).sort_values("date").reset_index(drop=True)
    curve["peak"] = curve["equity"].cummax()
    curve["drawdown"] = curve["equity"] / curve["peak"] - 1
    return curve


def summarize(
    trades: pd.DataFrame,
    equity: pd.DataFrame,
    folds: list[dict[str, Any]],
    config: SurgeConfig,
    *,
    label: str = "win_clean",
) -> dict[str, Any]:
    if trades.empty:
        return {"status": "no_trades"}

    wins = trades["net_return"] > 0
    gains = trades.loc[wins, "net_return"]
    losses = trades.loc[~wins, "net_return"]
    base_rates = [fold["test_base_rate"] for fold in folds if fold.get("test_base_rate")]
    base = float(np.mean(base_rates)) if base_rates else 0.0

    summary: dict[str, Any] = {
        "status": "ok",
        "period": f"{trades['date'].min().date()}~{trades['date'].max().date()}",
        "n_trades": int(len(trades)),
        "target_gain_pct": round(config.target_gain * 100, 1),
        "horizon_days": config.horizon_days,
        "target_hit_rate": round(float(trades[label].mean()), 5),
        "target_hit_rate_raw": round(float(trades["win_raw"].mean()), 5),
        "market_base_rate": round(base, 5),
        "lift_vs_base": round(float(trades[label].mean()) / base, 2) if base > 0 else 0.0,
        "avg_net_return": round(float(trades["net_return"].mean()), 5),
        "median_net_return": round(float(trades["net_return"].median()), 5),
        "win_ratio": round(float(wins.mean()), 4),
        "avg_win": round(float(gains.mean()), 5) if len(gains) else 0.0,
        "avg_loss": round(float(losses.mean()), 5) if len(losses) else 0.0,
        "profit_factor": (
            round(float(gains.sum() / abs(losses.sum())), 3) if len(losses) and losses.sum() else 0.0
        ),
        "avg_holding_days": round(float(trades["holding_days"].mean()), 1),
        "outcome_mix": {
            key: int(value) for key, value in trades["outcome"].value_counts().to_dict().items()
        },
        "avg_max_gain": round(float(trades["fwd_max_gain"].mean()), 5),
        "avg_max_drawdown": round(float(trades["fwd_max_drawdown"].mean()), 5),
    }

    if "fwd_return_long" in trades.columns:
        summary["avg_return_3month"] = round(float(trades["fwd_return_long"].mean(skipna=True)), 5)

    summary["holding_value_effect"] = _holding_value_effect(trades)

    if not equity.empty:
        total = float(equity["equity"].iloc[-1]) - 1
        years = max((equity["date"].iloc[-1] - equity["date"].iloc[0]).days / 365.25, 1e-6)
        summary["portfolio"] = {
            "total_return": round(total, 4),
            "cagr": round(float((1 + total) ** (1 / years) - 1), 4),
            "mdd": round(float(equity["drawdown"].min()), 4),
            "years": round(years, 2),
        }
    return summary


def _holding_value_effect(trades: pd.DataFrame) -> dict[str, Any]:
    """기본적 우선순위가 실제로 하방을 줄였는지 확인한다.

    보유가치 상위 절반과 하위 절반의 성과를 나눠서 본다. 상위 절반의 3개월 수익률과
    최대낙폭이 더 나쁘다면 우선순위 가중치를 재검토해야 한다는 신호다.
    """

    if "holding_value_score" not in trades.columns or len(trades) < 20:
        return {}
    median = float(trades["holding_value_score"].median())
    high = trades[trades["holding_value_score"] >= median]
    low = trades[trades["holding_value_score"] < median]
    if high.empty or low.empty:
        return {}

    def _block(frame: pd.DataFrame) -> dict[str, float]:
        block = {
            "n": int(len(frame)),
            "target_hit_rate": round(float(frame["win_clean"].mean()), 4),
            "avg_net_return": round(float(frame["net_return"].mean()), 5),
            "avg_max_drawdown": round(float(frame["fwd_max_drawdown"].mean()), 5),
        }
        if "fwd_return_long" in frame.columns:
            block["avg_return_3month"] = round(float(frame["fwd_return_long"].mean(skipna=True)), 5)
        return block

    return {"high_holding_value": _block(high), "low_holding_value": _block(low)}
