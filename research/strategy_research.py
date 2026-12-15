"""Phase 2 Piece 18: deterministic strategy research and validation --
RESEARCH ONLY, UNDERLYING PROXY.

What this measures, honestly: the six registered setups' RAW trigger rules
(execution/live_context.py detectors, ungated by regime selection and by
the live 75.0 confidence gate) replayed over archived NIFTY 50 index
candles, each first daily trigger turned into ONE simulated trade on the
INDEX under fixed rules. Every result is an UNDERLYING-PROXY in index
points: not option P&L, not return on capital; costs are assumptions.

Simulated trade rules (fixed before any evaluation; pinned by tests):
- decision at the CLOSE of the trigger bar t; entry at the OPEN of bar t+1
  (never the trigger bar itself); at most one trade per strategy per day;
- stop = entry -/+ 1.0 x ATR(t), target = entry +/- target_atr_multiple x
  ATR(t) (canonical 1.5, the lower edge of live _atr_zones' 1.5-2.0 target);
- exit: first bar (entry bar included) touching stop or target, the stop
  winning when both fall inside one bar (backtest/simulator.py's
  conservative ordering); otherwise the session's last close;
- fills/costs via backtest/simulator.py::Simulator (quantity 1, index points).

Data handling: candles are read-only; features are computed ONCE causally
(intelligence/technicals.feature_frame: EWM adjust=False, trailing rolling
windows, session VWAP), so the value at bar t only depends on bars <= t
(proved against the live per-window computation in tests). Regimes come
from the existing classify() per bar; bars before MIN_BARS_FOR_REGIME are
UNCLASSIFIED and never reassigned.

Overfitting control: a FINAL HOLDOUT (the last FINAL_HOLDOUT_DAYS trading
days) is fixed before evaluation and only ever evaluated once with
parameters selected on pre-holdout data; prior looks (recorded
strategy_research_holdout_access records) mark it BURNED. Parameter grids,
cost-scenario multipliers, windows and caps are code constants. Every run
reports trials_evaluated.

Never: places orders, touches risk/execution state, changes a live
parameter or threshold, writes promotion inputs (promotion_evaluation /
has_historical / has_walk_forward / has_out_of_sample), creates
experiments or changes a proposal. Outputs are advisory records only.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import types
from collections import Counter
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from backtest.metrics import calculate_metrics, daily_series_metrics
from backtest.simulator import Simulator
from config import IST, Settings, validate_research_sealed_from
from execution.live_context import (
    OPENING_RANGE_MINUTES,
    TECHNICAL_FEATURE_WINDOW_DAYS,
    _gap_pct,
    _momentum_continuation_setup,
    _setup_eligible_now,
    _vwap_breakout_setup,
    _vwap_rejection_setup,
    assemble_context,
)
from execution.regime_detection import MIN_BARS_FOR_REGIME
from intelligence.market_regime import classify
from intelligence.technicals import feature_frame
from learning.evidence_provenance import (
    HISTORICAL_ARCHIVE_EVIDENCE,
    INSUFFICIENT_EVIDENCE,
    STAMPABLE_EVIDENCE_CLASSES,
)
from research import robustness as rb
from strategy.orb import breakout_direction

RESEARCH_VERSION = "strategy_research_v1"
REPORT_MEMORY_TYPE = "strategy_research_report"
HOLDOUT_ACCESS_MEMORY_TYPE = "strategy_research_holdout_access"
UNDERLYING_PROXY_NOTE = "UNDERLYING PROXY: simulated index-point trades -- not option P&L; costs are assumptions."

# --- methodology constants (fixed before any evaluation) ---
WARMUP_DAYS = TECHNICAL_FEATURE_WINDOW_DAYS  # 10: never traded, history only
FINAL_HOLDOUT_DAYS = 20
# Phase 2 Piece 21: holdout periods already looked at. The Piece 18 real-archive
# final holdout (its recorded first/last days) was evaluated once in a read-only
# run that was never recorded, so the code cannot detect that look by itself.
# These days may never again be used for training/selection; a final holdout
# that overlaps them is reported BURNED.
BURNED_HOLDOUT_PERIODS: tuple[tuple[str, str, str], ...] = (
    ("2026-08-10", "2026-09-04",
     "Piece 18 real-archive final holdout, evaluated once read-only on 2026-12-14 (unrecorded)"),
)


class SealedPeriodError(ValueError):
    """A research run would use sealed or burned holdout days for selection."""


def check_research_periods(pre_holdout: list[str], holdout: list[str], sealed_from: str | None) -> list[dict[str, Any]]:
    """Refuses (SealedPeriodError) any run that would TRAIN/SELECT on a burned
    holdout, or touch the sealed forward holdout at all; returns the burned
    periods a final holdout overlaps (reported, never silently reused)."""
    try:  # Piece 22: defence in depth -- a malformed value never disables the guard.
        sealed_from = validate_research_sealed_from(sealed_from)
    except ValueError as exc:
        raise SealedPeriodError(str(exc)) from None
    if sealed_from:
        sealed = [d for d in (*pre_holdout, *holdout) if d >= sealed_from]
        if sealed:
            raise SealedPeriodError(
                f"{len(sealed)} day(s) on/after the sealed forward holdout start {sealed_from}; "
                "sealed data may not be used for research or tuning (restrict --end)")
    overlaps = []
    for first, last, why in BURNED_HOLDOUT_PERIODS:
        used = [d for d in pre_holdout if first <= d <= last]
        if used:
            raise SealedPeriodError(
                f"{len(used)} training/selection day(s) fall in the burned holdout {first}..{last} ({why}); "
                "it must never be reused for tuning (restrict --start/--end)")
        seen = [d for d in holdout if first <= d <= last]
        if seen:
            overlaps.append({"first": first, "last": last, "reason": why, "holdout_days_overlapping": len(seen)})
    return overlaps
TRAIN_DAYS = 60
TEST_DAYS = 20
STEP_DAYS = 20
STOP_ATR_MULTIPLE = 1.0
CANONICAL_TARGET_ATR = 1.5
SESSION_OPEN_IST = time(9, 15)

# --- run caps ---
MAX_DAYS_PER_RUN = 300
MAX_STRATEGIES_PER_RUN = 6
MAX_GRID_VALUES = 9
MAX_WALK_FORWARD_WINDOWS = 20

STRATEGY_IDS = ("OPENING_RANGE_BREAKOUT", "TREND_CONTINUATION", "MOMENTUM_CONTINUATION", "VWAP_BREAKOUT",
                "VWAP_REJECTION", "SUPPORT_RESISTANCE_REACTION")
# Only parameters that are REAL arguments of the live detectors are swept.
DETECTOR_GRIDS: dict[str, dict[str, tuple]] = {
    "OPENING_RANGE_BREAKOUT": {"opening_range_minutes": (3, 4, 5, 6, 7)},
    "TREND_CONTINUATION": {"lookback": (6, 7, 8, 9, 10, 11, 12, 13, 14)},
}
CANONICAL_DETECTOR_PARAMS = {"OPENING_RANGE_BREAKOUT": {"opening_range_minutes": OPENING_RANGE_MINUTES},
                             "TREND_CONTINUATION": {"lookback": 10}}
EXIT_GRID = {"target_atr_multiple": (1.0, 1.25, 1.5, 1.75, 2.0)}  # research exit rule, not a live parameter
NOT_SWEEPABLE = {
    "MOMENTUM_CONTINUATION": "thresholds hardcoded in execution/live_context.py (not refactored)",
    "VWAP_BREAKOUT": "thresholds hardcoded in execution/live_context.py (not refactored)",
    "VWAP_REJECTION": "thresholds hardcoded in execution/live_context.py (not refactored)",
    "SUPPORT_RESISTANCE_REACTION": "reference level hardcoded (prior-day high/low) in execution/live_context.py",
}
# (slippage-tick multiplier, cost_rate multiplier) over the existing config defaults. ASSUMED.
COST_SCENARIOS = {
    "BASE_CASE": (1, 1.0),
    "MODERATE_SLIPPAGE": (3, 1.0),
    "HIGH_SLIPPAGE": (6, 1.0),
    "STRESS_CASE": (10, 2.0),
}
PRODUCED_REGIMES = ("TREND_UP", "TREND_DOWN", "GAP_UP", "GAP_DOWN", "HIGH_VOLATILITY", "UNCERTAIN")
UNCLASSIFIED = "UNCLASSIFIED"
UNSUPPORTED_REGIME_VIEWS = {
    "RANGE": "Regime enum member never produced by intelligence/market_regime.classify()",
    "LOW_VOLATILITY": "Regime enum member never produced by intelligence/market_regime.classify()",
    "REGIME_TRANSITIONS": "no transition definition exists in the regime detector",
    "LOW_REGIME_CONFIDENCE": "classify() has no per-bar confidence",
}
_TREND_REGIMES = {"TREND_UP": "CALL", "GAP_UP": "CALL", "TREND_DOWN": "PUT", "GAP_DOWN": "PUT"}
_RANGE_SETUPS = ("VWAP_REJECTION", "SUPPORT_RESISTANCE_REACTION")


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- data snapshot


@dataclasses.dataclass(frozen=True)
class DataSnapshot:
    candles: pd.DataFrame
    snapshot_id: str
    evidence_class: str
    source: str
    rows: int
    duplicate_timestamps: int

    @property
    def days(self) -> list[date]:
        return sorted({ts.date() for ts in self.candles.index})

    def describe(self) -> dict[str, Any]:
        days = self.days
        return {"snapshot_id": self.snapshot_id, "evidence_class": self.evidence_class, "source": self.source,
                "rows": self.rows, "trading_days": len(days), "first_day": str(days[0]) if days else None,
                "last_day": str(days[-1]) if days else None, "duplicate_timestamps": self.duplicate_timestamps,
                "content": "NIFTY 50 index minute candles (underlying only; no option prices)"}


def _finalise(frame: pd.DataFrame, evidence_class: str, source: str, snapshot_id: str) -> DataSnapshot:
    if evidence_class not in STAMPABLE_EVIDENCE_CLASSES:
        evidence_class = INSUFFICIENT_EVIDENCE
    frame = frame.sort_index(kind="mergesort")
    duplicates = int(frame.index.duplicated().sum())
    frame = frame[~frame.index.duplicated(keep="first")]
    if len({ts.date() for ts in frame.index}) > MAX_DAYS_PER_RUN:
        raise ValueError(f"snapshot has more than MAX_DAYS_PER_RUN={MAX_DAYS_PER_RUN} trading days; "
                         "narrow it with --start/--end")
    return DataSnapshot(frame[["open", "high", "low", "close", "volume"]].astype(float), snapshot_id,
                        evidence_class, source, len(frame), duplicates)


def load_csv_snapshot(path: Path, start: date | None = None, end: date | None = None) -> DataSnapshot:
    """Read-only. snapshot_id = SHA-256 streamed over the exact CSV lines used
    (header + rows within [start, end]); the file is never written."""
    digest = hashlib.sha256()
    with Path(path).open("r", encoding="utf-8") as handle:
        header = handle.readline()
        digest.update(header.encode("utf-8"))
        for line in handle:
            day = date.fromisoformat(line[:10])
            if (start is None or day >= start) and (end is None or day <= end):
                digest.update(line.encode("utf-8"))
    frame = pd.read_csv(path, parse_dates=["date"]).set_index("date")
    if frame.index.tz is None:
        frame.index = frame.index.tz_localize(IST)
    if start is not None:
        frame = frame[frame.index.date >= start]
    if end is not None:
        frame = frame[frame.index.date <= end]
    return _finalise(frame, HISTORICAL_ARCHIVE_EVIDENCE, f"csv:{Path(path).name}", "snap-" + digest.hexdigest()[:32])


def snapshot_from_frame(frame: pd.DataFrame, evidence_class: str, source: str) -> DataSnapshot:
    """For fixtures/tests: the caller states the evidence class explicitly."""
    snapshot_id = "snap-" + hashlib.sha256(frame.sort_index().to_csv().encode("utf-8")).hexdigest()[:32]
    return _finalise(frame, evidence_class, source, snapshot_id)


# ---------------------------------------------------------------- per-bar context


class _Context:
    """Causal per-bar features/regimes for one snapshot, computed once."""

    def __init__(self, snapshot: DataSnapshot) -> None:
        candles = snapshot.candles
        self.candles = candles
        self.feats = feature_frame(candles)
        self.index = candles.index
        self.dates = np.array([ts.date() for ts in candles.index])
        self.day_positions: dict[date, tuple[int, int]] = {}
        for pos, d in enumerate(self.dates):
            start, _ = self.day_positions.get(d, (pos, pos))
            self.day_positions[d] = (start, pos + 1)
        self.days = sorted(self.day_positions)
        self.gap = {d: _gap_pct(candles.iloc[: self.day_positions[d][0] + 1], d) for d in self.days}
        self.prior_level: dict[date, tuple[float, float] | None] = {}
        for i, d in enumerate(self.days):
            if i == 0:
                self.prior_level[d] = None
            else:
                s, e = self.day_positions[self.days[i - 1]]
                self.prior_level[d] = (float(candles.high.iloc[s:e].max()), float(candles.low.iloc[s:e].min()))
        f = self.feats
        self._arrays = {k: f[k].to_numpy(dtype=float) for k in ("ema_fast", "ema_slow", "close", "vwap", "atr",
                                                                 "momentum")}
        self._ohlc = {k: candles[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close")}
        self.up = (f.ema_fast > f.ema_slow).to_numpy()
        self.down = (f.ema_slow > f.ema_fast).to_numpy()
        self._regime_cache: dict[int, str] = {}

    def features(self, pos: int) -> dict[str, float]:
        """Same shape and NaN->0.0 rule as live _technical_features."""
        out = {}
        for k, arr in self._arrays.items():
            value = arr[pos]
            out[k] = 0.0 if np.isnan(value) else float(value)
        return out

    def bar(self, pos: int) -> types.SimpleNamespace:
        return types.SimpleNamespace(**{k: float(a[pos]) for k, a in self._ohlc.items()})

    def regime(self, pos: int) -> str:
        """classify() on the causal features at bar `pos` (it only calls
        .get, so the dict is passed as-is); UNCLASSIFIED before
        MIN_BARS_FOR_REGIME bars of history -- never reassigned."""
        if pos not in self._regime_cache:
            self._regime_cache[pos] = (UNCLASSIFIED if pos + 1 < MIN_BARS_FOR_REGIME
                                       else classify(self.features(pos), self.gap[self.dates[pos]]).value)
        return self._regime_cache[pos]


def _trend_rule(ctx: _Context, pos: int, lookback: int) -> str | None:
    """Same rule as live _trend_continuation_setup (ema ordering held over
    the last `lookback` bars, ATR > 0), over the precomputed causal frame;
    equality with the live function is proved in tests."""
    if pos + 1 < lookback:
        return None
    atr = ctx.feats.atr.iloc[pos]
    if pd.isna(atr) or atr <= 0:
        return None
    if ctx.up[pos - lookback + 1: pos + 1].all():
        return "CALL"
    if ctx.down[pos - lookback + 1: pos + 1].all():
        return "PUT"
    return None


def _sr_rule(ctx: _Context, pos: int, atr: float) -> str | None:
    """Same rule as live _support_resistance_reaction_setup (prior day's
    high/low; wick through, close back); equality proved in tests."""
    level = ctx.prior_level[ctx.dates[pos]]
    if level is None or atr <= 0:
        return None
    resistance, support = level
    bar = ctx.bar(pos)
    if bar.high >= resistance and bar.close < resistance:
        return "PUT"
    if bar.low <= support and bar.close > support:
        return "CALL"
    return None


def _detect(ctx: _Context, strategy_id: str, pos: int, day_start: int, params: dict[str, Any]) -> str | None:
    features = ctx.features(pos)
    if strategy_id == "OPENING_RANGE_BREAKOUT":
        minutes = params["opening_range_minutes"]
        todays = ctx.candles.iloc[day_start: pos + 1]
        if len(todays) <= minutes:
            return None
        direction = breakout_direction(todays, minutes)
        return None if direction == "NO_TRADE" else direction
    if strategy_id == "TREND_CONTINUATION":
        return _trend_rule(ctx, pos, params["lookback"])
    if strategy_id == "MOMENTUM_CONTINUATION":
        return _momentum_continuation_setup(features)[0]
    if strategy_id == "VWAP_BREAKOUT":
        return _vwap_breakout_setup(features)[0]
    if strategy_id == "VWAP_REJECTION":
        return _vwap_rejection_setup(ctx.bar(pos), features)[0]
    if strategy_id == "SUPPORT_RESISTANCE_REACTION":
        return _sr_rule(ctx, pos, features["atr"])
    raise ValueError(f"unknown strategy {strategy_id}")


def _live_regime_gate(strategy_id: str, regime: str, direction: str) -> bool:
    """Would execution/live_context.py::_select_setup's REGIME gating let this
    trigger through (ignoring its first-match short-circuit and the 75 gate)?"""
    trend = _TREND_REGIMES.get(regime)
    if strategy_id in _RANGE_SETUPS:
        return regime in ("RANGE", "UNCERTAIN")
    if trend is None:
        return False
    return strategy_id == "OPENING_RANGE_BREAKOUT" or direction == trend


def find_triggers(ctx: _Context, strategy_id: str, detector_params: dict[str, Any]) -> list[dict[str, Any]]:
    """First raw trigger per day (decision at bar close; needs a next bar)."""
    triggers = []
    for d in ctx.days:
        start, end = ctx.day_positions[d]
        session_open = datetime.combine(d, SESSION_OPEN_IST, tzinfo=IST)
        for pos in range(start, end - 1):
            now = ctx.index[pos].to_pydatetime()
            if not _setup_eligible_now(strategy_id, now, session_open):
                break  # open-window setups: no later bar is eligible either
            direction = _detect(ctx, strategy_id, pos, start, detector_params)
            if direction:
                atr = float(ctx.feats.atr.iloc[pos]) if pd.notna(ctx.feats.atr.iloc[pos]) else 0.0
                if atr <= 0:
                    continue
                regime = ctx.regime(pos)
                triggers.append({"date": str(d), "pos": pos, "direction": direction, "atr": atr, "regime": regime,
                                 "trigger_time": ctx.index[pos].isoformat(),
                                 "live_regime_gate": _live_regime_gate(strategy_id, regime, direction)})
                break
    return triggers


def _exit(ctx: _Context, entry_pos: int, day_end: int, direction: str, stop: float, target: float) -> tuple:
    """Vectorised equivalent of Simulator.exit_price (stop first within a
    bar), mirrored for PUT; equality with Simulator proved in tests."""
    highs = ctx.candles.high.to_numpy()[entry_pos:day_end]
    lows = ctx.candles.low.to_numpy()[entry_pos:day_end]
    if direction == "CALL":
        stop_hit, target_hit = lows <= stop, highs >= target
    else:
        stop_hit, target_hit = highs >= stop, lows <= target
    either = np.flatnonzero(stop_hit | target_hit)
    if either.size:
        k = int(either[0])
        reason = "STOP_LOSS" if stop_hit[k] else "TAKE_PROFIT"
        return (stop if stop_hit[k] else target), reason, ctx.index[entry_pos + k]
    return float(ctx.candles.close.iloc[day_end - 1]), "SESSION_END", ctx.index[day_end - 1]


def simulate_trades(ctx: _Context, strategy_id: str, triggers: list[dict[str, Any]],
                    target_atr_multiple: float) -> list[dict[str, Any]]:
    trades = []
    for t in triggers:
        d = date.fromisoformat(t["date"])
        _, day_end = ctx.day_positions[d]
        entry_pos = t["pos"] + 1
        entry = float(ctx.candles.open.iloc[entry_pos])
        sign = 1 if t["direction"] == "CALL" else -1
        stop = entry - sign * STOP_ATR_MULTIPLE * t["atr"]
        target = entry + sign * target_atr_multiple * t["atr"]
        raw_exit, reason, exit_time = _exit(ctx, entry_pos, day_end, t["direction"], stop, target)
        trades.append({**t, "strategy_id": strategy_id, "entry_time": ctx.index[entry_pos].isoformat(),
                       "raw_entry": entry, "raw_exit": float(raw_exit), "exit_reason": reason,
                       "exit_time": pd.Timestamp(exit_time).isoformat(),
                       "gross_points": sign * (float(raw_exit) - entry)})
    return trades


def scenario_simulator(name: str) -> Simulator:
    base = Simulator()
    settings = Settings()
    ticks = max(settings.entry_slippage_ticks, settings.exit_slippage_ticks, base.slippage_ticks)
    slip_mult, cost_mult = COST_SCENARIOS[name]
    return Simulator(tick_size=base.tick_size, slippage_ticks=ticks * slip_mult, cost_rate=base.cost_rate * cost_mult)


def net_points(trade: dict[str, Any], simulator: Simulator) -> dict[str, float]:
    if trade["direction"] == "CALL":
        entry, exit_ = simulator.buy_fill(trade["raw_entry"], 1), simulator.sell_fill(trade["raw_exit"], 1)
        filled = exit_.price - entry.price
    else:
        entry, exit_ = simulator.sell_fill(trade["raw_entry"], 1), simulator.buy_fill(trade["raw_exit"], 1)
        filled = entry.price - exit_.price
    costs = entry.costs + exit_.costs
    return {"net": filled - costs, "costs": costs, "slippage": entry.slippage + exit_.slippage}


def describe_costs() -> dict[str, Any]:
    out = {}
    for name in COST_SCENARIOS:
        sim = scenario_simulator(name)
        out[name] = {"label": "ASSUMED", "slippage_points_per_side": sim.tick_size * sim.slippage_ticks,
                     "cost_rate_per_side": sim.cost_rate,
                     "approx_round_trip_points_at_24000": round(2 * (sim.tick_size * sim.slippage_ticks
                                                                     + 24000 * sim.cost_rate), 2)}
    out["basis"] = ("backtest/simulator.py defaults (tick 0.05, cost_rate 0.0005) and config "
                    "entry/exit_slippage_ticks, multiplied per scenario; an option-premium cost model applied "
                    "to the index proxy -- an assumption, not brokerage records")
    return out


# ---------------------------------------------------------------- evaluation helpers


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _summary(trades: list[dict[str, Any]]) -> dict[str, Any]:
    """Per-scenario summary of one trade set; rates only at >= 20 trade-days."""
    days = len({t["date"] for t in trades})
    sufficient = days >= rb.MIN_DAYS_FOR_ANY_RATE
    out: dict[str, Any] = {"trades": len(trades), "trade_days": days, "evidence_unit": "trading day",
                           "sufficient_for_rates": sufficient,
                           "gross_mean_points": _mean([t["gross_points"] for t in trades]) if sufficient else None}
    for name in COST_SCENARIOS:
        sim = scenario_simulator(name)
        rows = [net_points(t, sim) for t in trades]
        nets = [r["net"] for r in rows]
        entry = {"total_costs_points": sum(r["costs"] for r in rows),
                 "total_slippage_points": sum(r["slippage"] for r in rows)}
        if sufficient:
            frame = pd.DataFrame({"net_pnl": nets, "gross_pnl": [t["gross_points"] for t in trades]})
            metrics = calculate_metrics(frame).to_dict()
            entry.update({"mean_points": _mean(nets), "daily": daily_series_metrics(nets),
                          "trade_metrics": {k: metrics[k] for k in (
                              "win_rate", "average_win", "average_loss", "expectancy", "profit_factor",
                              "max_drawdown", "largest_win", "largest_loss", "consecutive_losses")},
                          "bootstrap": rb.block_bootstrap_mean_ci(nets)})
        else:
            entry["status"] = rb.INSUFFICIENT_DATA
        out[name] = entry
    return out


def _mean_net(trades: list[dict[str, Any]], scenario: str = "BASE_CASE") -> float | None:
    sim = scenario_simulator(scenario)
    return _mean([net_points(t, sim)["net"] for t in trades])


def _select(per_value: dict[Any, list[dict[str, Any]]], days: set[str], canonical: Any) -> Any:
    """Train-only selection: best BASE_CASE mean over `days`; ties -> canonical, then smallest."""
    scored = []
    for value, trades in per_value.items():
        mean = _mean_net([t for t in trades if t["date"] in days])
        scored.append(((mean if mean is not None else float("-inf")), value == canonical, -value, value))
    return max(scored)[3]


def walk_forward_windows(days: list[str], anchored: bool = False, train: int = TRAIN_DAYS, test: int = TEST_DAYS,
                         step: int = STEP_DAYS) -> list[dict[str, Any]]:
    windows = []
    i = 0
    while len(windows) < MAX_WALK_FORWARD_WINDOWS:
        train_start = 0 if anchored else i * step
        train_end = train + i * step
        test_days = days[train_end: train_end + test]
        if len(test_days) < test:
            break
        windows.append({"index": i, "train_days": days[train_start:train_end], "test_days": test_days})
        i += 1
    return windows


# ---------------------------------------------------------------- research run


def run_strategy_research(
    snapshot: DataSnapshot,
    strategy_ids: tuple[str, ...] = STRATEGY_IDS,
    *,
    detector_overrides: dict[str, dict[str, Any]] | None = None,
    anchored: bool = False,
    sensitivity: bool = True,
    live_gate: bool = True,
    window_config: dict[str, int] | None = None,
    holdout_days: int = FINAL_HOLDOUT_DAYS,
    prior_holdout_access: dict[str, int] | None = None,
    settings: Settings | None = None,
    sealed_from: str | None = None,
) -> dict[str, Any]:
    """Deterministic: identical inputs -> identical reports (no wall clock,
    no randomness beyond the fixed bootstrap seed)."""
    if len(strategy_ids) > MAX_STRATEGIES_PER_RUN:
        raise ValueError(f"at most MAX_STRATEGIES_PER_RUN={MAX_STRATEGIES_PER_RUN} strategies per run")
    for sid in strategy_ids:
        if sid not in STRATEGY_IDS:
            raise ValueError(f"unknown strategy {sid}; registered: {STRATEGY_IDS}")
    overrides = detector_overrides or {}
    for sid, params in overrides.items():
        unknown = set(params) - set(DETECTOR_GRIDS.get(sid, {}))
        if unknown:
            raise ValueError(f"{sid}: {sorted(unknown)} not a sweepable detector parameter")
    cfg = {"train": TRAIN_DAYS, "test": TEST_DAYS, "step": STEP_DAYS, **(window_config or {})}
    ctx = _Context(snapshot)
    all_days = [str(d) for d in ctx.days]
    eval_days = all_days[WARMUP_DAYS:]
    holdout = eval_days[-holdout_days:] if len(eval_days) > holdout_days else []
    pre_holdout = eval_days[: len(eval_days) - len(holdout)]
    settings = settings or Settings()
    sealed_from = sealed_from if sealed_from is not None else (settings.research_sealed_from or None)
    burned_overlaps = check_research_periods(pre_holdout, holdout, sealed_from)
    windows = walk_forward_windows(pre_holdout, anchored, cfg["train"], cfg["test"], cfg["step"])
    prior_holdout_access = prior_holdout_access or {}

    reports = []
    for sid in strategy_ids:
        grid = DETECTOR_GRIDS.get(sid, {})
        param_name = next(iter(grid), None)
        canonical = {**CANONICAL_DETECTOR_PARAMS.get(sid, {}), **overrides.get(sid, {})}
        values = list(grid[param_name]) if param_name else [None]
        if param_name and canonical[param_name] not in values:
            values = sorted({*values, canonical[param_name]})
        values = values[:MAX_GRID_VALUES + 1]
        triggers_by_value = {v: find_triggers(ctx, sid, {param_name: v} if param_name else {}) for v in values}
        trades_by_value = {v: simulate_trades(ctx, sid, trig, CANONICAL_TARGET_ATR)
                           for v, trig in triggers_by_value.items()}
        canon_value = canonical[param_name] if param_name else None
        canon_trades = trades_by_value[canon_value]
        param_sets = len(values) + len(EXIT_GRID["target_atr_multiple"])

        window_rows, oos_trades, train_means = [], [], []
        for w in windows:
            chosen = _select(trades_by_value, set(w["train_days"]), canon_value) if param_name else None
            train_set = [t for t in trades_by_value[chosen] if t["date"] in set(w["train_days"])]
            test_set = [t for t in trades_by_value[chosen] if t["date"] in set(w["test_days"])]
            oos_trades += test_set
            train_mean = _mean_net(train_set)
            if train_mean is not None:
                train_means.append(train_mean)
            window_rows.append({
                "index": w["index"], "train_start": w["train_days"][0], "train_end": w["train_days"][-1],
                "test_start": w["test_days"][0], "test_end": w["test_days"][-1],
                "selected_params": {param_name: chosen} if param_name else {},
                "train": {"trades": len(train_set), "base_mean_points": train_mean},
                "test": {"trades": len(test_set), "base_mean_points": _mean_net(test_set)},
            })

        # FINAL HOLDOUT: one look, parameters chosen on pre-holdout days only.
        holdout_key = _hash([sid, RESEARCH_VERSION, snapshot.snapshot_id, holdout[:1], holdout[-1:]])[:24]
        evaluations = prior_holdout_access.get(holdout_key, 0) + (1 if holdout else 0)
        holdout_value = _select(trades_by_value, set(pre_holdout), canon_value) if param_name else None
        holdout_trades = [t for t in trades_by_value[holdout_value] if t["date"] in set(holdout)]
        holdout_info = {
            "days": len(holdout), "first": holdout[0] if holdout else None, "last": holdout[-1] if holdout else None,
            "access_key": holdout_key, "evaluations_count": evaluations,
            "burned": evaluations > 1 or bool(burned_overlaps),
            "burned_by_prior_look": [o["reason"] for o in burned_overlaps],
            "selected_params": {param_name: holdout_value} if param_name else {},
            "trade_days": len({t["date"] for t in holdout_trades}),
            "moderate_mean": (_mean_net(holdout_trades, "MODERATE_SLIPPAGE")
                              if len({t["date"] for t in holdout_trades}) >= rb.MIN_DAYS_FOR_ANY_RATE else None),
            "summary": _summary(holdout_trades),
        }

        # Research-only sensitivity on PRE-HOLDOUT days (never the holdout).
        pre = set(pre_holdout)
        neighbour: dict[str, list[tuple[Any, float | None]]] = {}
        sensitivity_out: dict[str, Any] = {"not_sweepable": NOT_SWEEPABLE.get(sid)}
        if sensitivity:
            if param_name:
                neighbour[param_name] = [(v, _mean_net([t for t in trades_by_value[v] if t["date"] in pre]))
                                         for v in values]
            exit_series = []
            canon_triggers = [t for t in triggers_by_value[canon_value] if t["date"] in pre]
            for multiple in EXIT_GRID["target_atr_multiple"]:
                exit_series.append((multiple, _mean_net(simulate_trades(ctx, sid, canon_triggers, multiple))))
            neighbour["target_atr_multiple"] = exit_series
            sensitivity_out["distribution_base_mean_points"] = {
                k: [{"value": v, "mean": m} for v, m in s] for k, s in neighbour.items()}
            sensitivity_out["note"] = ("research-only sweep on copies; the live strategy is unchanged; the best "
                                       "of these is NOT reported as the strategy's performance")
        pre_trades = [t for t in canon_trades if t["date"] in pre]

        # Regime-specific (pre-holdout, canonical params, descriptive).
        regime_rows = {}
        for regime in (*PRODUCED_REGIMES, UNCLASSIFIED):
            rows = [t for t in pre_trades if t["regime"] == regime]
            regime_rows[regime] = _summary(rows) if rows else {"trades": 0, "trade_days": 0,
                                                               "status": "NO_OBSERVATIONS"}
        regime_totals = {r: sum(net_points(t, scenario_simulator("MODERATE_SLIPPAGE"))["net"]
                                for t in pre_trades if t["regime"] == r) for r in PRODUCED_REGIMES}

        oos = _summary(oos_trades)
        oos_days = oos["trade_days"]
        sufficient = oos_days >= rb.MIN_OOS_TRADE_DAYS and len(windows) >= rb.MIN_WALK_FORWARD_WINDOWS
        moderate_nets = [net_points(t, scenario_simulator("MODERATE_SLIPPAGE"))["net"] for t in oos_trades]
        checks = {
            "sample": rb.check_sample(oos_days, len(windows)),
            "window_separation": rb.check_window_separation(windows),
            "holdout_separation": rb.check_holdout_separation(windows, holdout),
            "future_access": rb.check_no_future_access(canon_trades),
            "duplicates": rb.check_duplicates(snapshot.duplicate_timestamps, canon_trades),
            "out_of_sample": rb.check_out_of_sample(_mean(train_means), _mean_net(oos_trades, "MODERATE_SLIPPAGE"),
                                                    sufficient),
            "fragility": rb.check_fragility(neighbour, {**canonical, "target_atr_multiple": CANONICAL_TARGET_ATR},
                                            sufficient),
            "cost_sensitivity": rb.check_cost_sensitivity(
                _mean([t["gross_points"] for t in oos_trades]),
                {n: _mean_net(oos_trades, n) for n in COST_SCENARIOS}, sufficient),
            "concentration": rb.check_concentration(moderate_nets, sufficient),
            "regime_dependence": rb.check_regime_dependence(regime_totals, sufficient),
            "holdout": rb.check_holdout(holdout_info),
        }
        classification = rb.classify_robustness(checks, snapshot.evidence_class)

        gate = {"evaluated": False}
        if live_gate:
            gate = _live_gate(ctx, canon_trades, settings)

        regimes_seen = sum(1 for r in regime_rows.values() if r.get("trades"))
        reports.append({
            "strategy_id": sid,
            "strategy_version": RESEARCH_VERSION,
            "canonical_params": {**canonical, "target_atr_multiple": CANONICAL_TARGET_ATR,
                                 "stop_atr_multiple": STOP_ATR_MULTIPLE},
            "triggers_total": len(triggers_by_value[canon_value]),
            "live_regime_gate_would_allow": sum(1 for t in triggers_by_value[canon_value] if t["live_regime_gate"]),
            "live_confidence_gate": gate,
            "walk_forward": {"mode": "anchored" if anchored else "rolling", "windows": window_rows,
                             "train_mean_points_avg": _mean(train_means),
                             "train_note": "train windows overlap when rolling; their average is not independent"},
            "out_of_sample": oos,
            "holdout": holdout_info,
            "regimes": {"by_regime": regime_rows, "basis": "pre-holdout days, canonical params (descriptive)",
                        "unsupported": UNSUPPORTED_REGIME_VIEWS},
            "parameter_sensitivity": sensitivity_out,
            "checks": checks,
            "classification": classification,
            "recommended_next_experiment": _next_experiment(classification["classification"], sid),
            "trials_evaluated": param_sets * len(COST_SCENARIOS) * (regimes_seen + 1),
        })

    trials = sum(r["trials_evaluated"] for r in reports)
    report = {
        "research_version": RESEARCH_VERSION,
        "underlying_proxy": True,
        "underlying_proxy_note": UNDERLYING_PROXY_NOTE,
        "evidence_class": snapshot.evidence_class,
        "data": snapshot.describe(),
        "methodology": {
            "warmup_days": WARMUP_DAYS, "final_holdout_days": holdout_days, "walk_forward": cfg,
            "walk_forward_mode": "anchored" if anchored else "rolling", "windows": len(windows),
            "evaluation_days": len(eval_days), "pre_holdout_days": len(pre_holdout),
            "sealed_forward_holdout_from": sealed_from, "burned_holdout_overlap": burned_overlaps,
            "trade_rules": {"entry": "open of the bar after the trigger bar", "stop_atr_multiple": STOP_ATR_MULTIPLE,
                            "target_atr_multiple": CANONICAL_TARGET_ATR, "exit_order": "stop first within a bar",
                            "max_trades_per_strategy_per_day": 1},
            "evidence_unit": "trading day (one trade per strategy per day; days remain serially dependent)",
            "sufficiency": {"min_days_for_any_rate": rb.MIN_DAYS_FOR_ANY_RATE,
                            "min_oos_trade_days": rb.MIN_OOS_TRADE_DAYS,
                            "min_walk_forward_windows": rb.MIN_WALK_FORWARD_WINDOWS},
            "cost_scenarios": describe_costs(),
        },
        "trials_evaluated": trials,
        "trials_note": ("selecting among many trials inflates apparent performance; per-strategy results show "
                        "distributions across neighbours, never the best-of-N configuration"
                        + (" -- EXCESSIVE TRIALS" if trials > rb.EXCESSIVE_TRIALS else "")),
        "strategies": reports,
        "label": "RESEARCH ONLY -- advisory; never promotion evidence, never live approval",
    }
    report["report_id"] = "srr-" + _hash(report)[:32]
    return report


def _live_gate(ctx: _Context, trades: list[dict[str, Any]], settings: Settings) -> dict[str, Any]:
    """At each canonical trigger bar, what did the LIVE pipeline
    (execution/live_context.assemble_context, unchanged) produce from the
    same candles? Historical inputs lack option chains, global data and
    news, exactly as they are unavailable in the archive."""
    formed = same_setup = passed = cleared = 0
    confidences = []
    for t in trades:
        pos = t["pos"]
        now = ctx.index[pos]
        window = ctx.candles.iloc[: pos + 1]
        window = window[window.index >= now - timedelta(days=TECHNICAL_FEATURE_WINDOW_DAYS)]
        context = assemble_context(window, [], float(window.close.iloc[-1]), now.to_pydatetime(), True, settings)
        # score_attribution is recorded for every evaluated live candidate,
        # including those BELOW the threshold (candidate_confidence is only
        # set when the threshold is cleared) -- the same record the live
        # `signals` table stores.
        attribution = context.get("score_attribution")
        if not attribution:
            continue
        confidence = float(attribution["confidence"])
        formed += 1
        confidences.append(confidence)
        if attribution.get("setup_type") == t["strategy_id"]:
            same_setup += 1
        if confidence >= settings.signal_threshold:
            passed += 1
        if attribution.get("cleared_threshold"):
            cleared += 1
    return {"evaluated": True, "triggers": len(trades), "live_candidate_formed": formed,
            "live_candidate_same_setup": same_setup, "passed_threshold": passed,
            "cleared_live_signal_engine": cleared,
            "threshold": settings.signal_threshold,
            "max_live_confidence": max(confidences) if confidences else None,
            "inputs_note": "no option chain, global context or news in the archive (as unavailable historically)",
            "threshold_changed": False}


def _next_experiment(label: str, sid: str) -> str:
    return {
        rb.INSUFFICIENT_DATA: f"Collect more independent trading days for {sid} before any conclusion.",
        rb.OUT_OF_SAMPLE_FAILED: f"Treat {sid} as failed out of sample; any revision is a new hypothesis.",
        rb.FRAGILE: f"Investigate why {sid} collapses under neighbouring parameters before using it.",
        rb.COST_SENSITIVE: f"Obtain real cost data; {sid} does not survive the assumed costs.",
        rb.REGIME_DEPENDENT: f"Test {sid} only within its dominant regime, as a separate hypothesis.",
        rb.ROBUSTNESS_REVIEW_REQUIRED: f"Resolve the flagged data/leakage/concentration issues for {sid}.",
        rb.PROMISING_BUT_UNVALIDATED: f"Validate {sid} on fresh, untouched days (new holdout).",
        rb.RESEARCH_ONLY: f"Re-run {sid} on real archive data; fixture/unknown evidence cannot validate.",
        rb.ROBUSTNESS_PASSED: f"Human review of {sid}'s research evidence; promotion remains a separate process.",
    }[label]


def holdout_access_counts(reader: Any) -> dict[str, int]:
    counts: Counter = Counter()
    if reader is None:
        return {}
    for row in reader.recent(memory_type=HOLDOUT_ACCESS_MEMORY_TYPE, limit=100_000):
        key = (row.get("payload") or {}).get("access_key")
        if key:
            counts[key] += 1
    return dict(counts)


def record_report(writer: Any, report: dict[str, Any], now: datetime,
                  ai_interpretation: dict[str, Any] | None = None) -> dict[str, Any]:
    """Append-only: one holdout-access record per strategy holdout looked at,
    and the report itself unless an identical report_id is already stored."""
    for s in report["strategies"]:
        if s["holdout"]["days"]:
            writer.append(HOLDOUT_ACCESS_MEMORY_TYPE, {"access_key": s["holdout"]["access_key"],
                                                       "strategy_id": s["strategy_id"],
                                                       "report_id": report["report_id"]}, now)
    existing = {(r.get("payload") or {}).get("report_id")
                for r in writer.recent(memory_type=REPORT_MEMORY_TYPE, limit=100_000)}
    written = report["report_id"] not in existing
    if written:
        payload = {**report, "ai_interpretation": ai_interpretation} if ai_interpretation else report
        writer.append(REPORT_MEMORY_TYPE, payload, now)
    return {"report_written": written}




# ---------------------------------------------------------------- optional AI


MAX_INTERPRETATION_CHARS = 2000
MAX_SUGGESTED_EXPERIMENTS = 5
_DIGIT = re.compile(r"\d")


def _compact_for_ai(report: dict[str, Any]) -> dict[str, Any]:
    return {
        "label": "DETERMINISTIC_ANALYSIS",
        "report_id": report["report_id"],
        "underlying_proxy_note": report["underlying_proxy_note"],
        "evidence_class": report["evidence_class"],
        "trials_evaluated": report["trials_evaluated"],
        "strategies": [{
            "strategy_id": s["strategy_id"],
            "classification": s["classification"],
            "out_of_sample_trade_days": s["out_of_sample"]["trade_days"],
            "check_status": s["classification"]["check_status"],
            "live_confidence_gate": s["live_confidence_gate"],
            "not_sweepable": s["parameter_sensitivity"].get("not_sweepable"),
        } for s in report["strategies"]],
    }


def interpret_report(router: Any, report: dict[str, Any], now: datetime) -> dict[str, Any]:
    """Exactly ONE router call. The result is AI_INTERPRETATION, stored
    beside (never inside) the deterministic report; it cannot change any
    classification, number or sufficiency label."""
    from ai.prompts import STRATEGY_RESEARCH_INTERPRETATION
    from evidence.ai_evidence import build_ai_evidence

    analysis, evidence = build_ai_evidence(router, STRATEGY_RESEARCH_INTERPRETATION,
                                           {"deterministic_report": _compact_for_ai(report)}, now)
    structured = (analysis.source_facts or {}).get("structured") if analysis is not None else None
    structured = structured if isinstance(structured, dict) else {}
    text = structured.get("interpretation")
    text = text.strip()[:MAX_INTERPRETATION_CHARS] if isinstance(text, str) else None
    experiments = structured.get("suggested_experiments")
    experiments = [e.strip()[:300] for e in experiments[:MAX_SUGGESTED_EXPERIMENTS]
                   if isinstance(e, str) and e.strip()] if isinstance(experiments, list) else []
    flagged = (["interpretation"] if text and _DIGIT.search(text) else []) + [
        f"suggested_experiments[{i}]" for i, e in enumerate(experiments) if _DIGIT.search(e)]
    return {
        "label": "AI_INTERPRETATION",
        "report_id": report["report_id"],
        "provider": evidence.provider, "model": evidence.model, "available": evidence.available,
        "error": evidence.error, "ai_evidence_id": evidence.ai_evidence_id, "input_hash": evidence.input_hash,
        "interpretation": text, "suggested_experiments": experiments,
        "unsupported_numeric_claims": flagged,
        "dropped_keys": sorted(k for k in structured if k not in ("interpretation", "suggested_experiments")),
        "note": "cannot change any deterministic number, classification or sufficiency label",
    }
