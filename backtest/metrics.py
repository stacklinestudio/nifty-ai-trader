from __future__ import annotations

import math
from dataclasses import asdict, dataclass

import pandas as pd


@dataclass(frozen=True)
class PerformanceMetrics:
    total_trades: int
    winning_trades: int
    losing_trades: int
    win_rate: float
    gross_pnl: float
    net_pnl: float
    average_win: float
    average_loss: float
    expectancy: float
    profit_factor: float
    max_drawdown: float
    sharpe: float | None
    sortino: float | None
    largest_win: float
    largest_loss: float
    consecutive_wins: int
    consecutive_losses: int

    def to_dict(self) -> dict:
        return asdict(self)


def _streak(values: list[float], positive: bool) -> int:
    best = run = 0
    for value in values:
        if (value > 0) == positive:
            run += 1
            best = max(best, run)
        else:
            run = 0
    return best


def calculate_metrics(trades: pd.DataFrame) -> PerformanceMetrics:
    if trades.empty:
        return PerformanceMetrics(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, None, None, 0, 0, 0, 0)
    pnl = trades["net_pnl"].astype(float)
    wins = pnl[pnl > 0]
    losses = pnl[pnl < 0]
    equity = pnl.cumsum()
    # Phase 2 Piece 18 fix: the running peak must include the STARTING
    # equity of 0 -- previously a leading loss (e.g. a single -5 trade, or
    # -5 then +3) reported max_drawdown 0.0. Unchanged whenever the old
    # definition was already correct (a first trade that wins).
    drawdown = equity - equity.cummax().clip(lower=0.0)
    std = pnl.std(ddof=1)
    downside = losses.std(ddof=1)
    return PerformanceMetrics(
        len(pnl),
        len(wins),
        len(losses),
        len(wins) / len(pnl) * 100,
        float(trades.get("gross_pnl", pnl).sum()),
        float(pnl.sum()),
        float(wins.mean()) if len(wins) else 0.0,
        float(losses.mean()) if len(losses) else 0.0,
        float(pnl.mean()),
        float(wins.sum() / -losses.sum())
        if len(losses) and losses.sum()
        else math.inf
        if len(wins)
        else 0.0,
        float(drawdown.min()),
        float(pnl.mean() / std * math.sqrt(len(pnl))) if std and not pd.isna(std) else None,
        float(pnl.mean() / downside * math.sqrt(len(pnl)))
        if downside and not pd.isna(downside)
        else None,
        float(pnl.max()),
        float(pnl.min()),
        _streak(pnl.tolist(), True),
        _streak(pnl.tolist(), False),
    )


# ---------------------------------------------------------------------
# Phase 2 Piece 18 (additive): metrics over a DAILY series -- the
# independent unit for intraday research. Sharpe/Sortino here are the
# mean/sd of daily values x sqrt(252) (annualised from 252 trading days);
# calculate_metrics above keeps its own per-trade definition unchanged.
# Callers must only present these when their sufficiency rules are met.
# ---------------------------------------------------------------------

TRADING_DAYS_PER_YEAR = 252


def daily_series_metrics(daily: list[float]) -> dict:
    n = len(daily)
    if n == 0:
        return {"days": 0}
    s = pd.Series(daily, dtype=float)
    equity = s.cumsum()
    drawdown = equity - equity.cummax().clip(lower=0.0)
    std = s.std(ddof=1) if n > 1 else float("nan")
    downside = s[s < 0]
    downside_dev = math.sqrt(float((downside**2).sum()) / n) if len(downside) else float("nan")
    max_dd = float(drawdown.min())
    total = float(s.sum())
    losing_streak = _streak([v for v in daily if v != 0], False)  # flat days do not break or extend a streak
    return {
        "days": n,
        "total": total,
        "mean": float(s.mean()),
        "median": float(s.median()),
        "std": None if pd.isna(std) else float(std),
        "max_drawdown": max_dd,
        "average_drawdown": float(drawdown[drawdown < 0].mean()) if (drawdown < 0).any() else 0.0,
        "recovery_factor": (total / -max_dd) if max_dd < 0 else None,
        "sharpe_annualised": (float(s.mean()) / std * math.sqrt(TRADING_DAYS_PER_YEAR))
        if n > 1 and std and not pd.isna(std) else None,
        "sortino_annualised": (float(s.mean()) / downside_dev * math.sqrt(TRADING_DAYS_PER_YEAR))
        if not math.isnan(downside_dev) and downside_dev > 0 else None,
        "max_consecutive_losing_days": losing_streak,
        "annualisation": "daily values x sqrt(252); serial dependence not modelled",
    }
