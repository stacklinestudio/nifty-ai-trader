"""Phase 2 Piece 18: deterministic overfitting / leakage checks, statistics
and the research robustness classification.

Every threshold below was FIXED IN CODE BEFORE ANY EVALUATION RAN and is
pinned by tests/test_research_robustness.py; none may be adjusted after
seeing results. Classifications describe research evidence only --
ROBUSTNESS_PASSED is never profitability, live approval, promotion, or
permission to change execution or risk.

Independent unit: the trading DAY. Each strategy takes at most one
simulated trade per day (research/strategy_research.py), so its trades are
on distinct days; trades from different days are still serially dependent
(same market), which the intervals below do not fully remove -- stated in
every report.
"""

from __future__ import annotations

import math
import random
from typing import Any

# --- sufficiency (Piece 16's 20-unit floor is the MINIMUM for any rate) ---
MIN_DAYS_FOR_ANY_RATE = 20  # Piece 16 floor, unchanged
MIN_OOS_TRADE_DAYS = 40  # higher bar for robustness classifications
MIN_WALK_FORWARD_WINDOWS = 4
MIN_REGIME_TRADE_DAYS = 20  # a regime slice needs this many trade-days for a rate

# --- fragility / concentration / regime dependence ---
FRAGILE_RELATIVE_DROP = 0.5  # an immediate neighbour losing >50% of the mean, or flipping sign
CONCENTRATION_MAX_SHARE = 0.5  # one trade contributing >50% of total positive net
REGIME_DOMINANCE_SHARE = 0.8  # one regime carrying >80% of total net while others are <= 0
EXCESSIVE_TRIALS = 200  # many-trials warning threshold

# --- uncertainty: seeded, deterministic moving-block bootstrap ---
BOOTSTRAP_SEED = 1729
BOOTSTRAP_RESAMPLES = 2000
BOOTSTRAP_BLOCK_DAYS = 5
CONFIDENCE_LEVEL = 0.95

INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
RESEARCH_ONLY = "RESEARCH_ONLY"
PROMISING_BUT_UNVALIDATED = "PROMISING_BUT_UNVALIDATED"
OUT_OF_SAMPLE_FAILED = "OUT_OF_SAMPLE_FAILED"
FRAGILE = "FRAGILE"
REGIME_DEPENDENT = "REGIME_DEPENDENT"
COST_SENSITIVE = "COST_SENSITIVE"
ROBUSTNESS_REVIEW_REQUIRED = "ROBUSTNESS_REVIEW_REQUIRED"
ROBUSTNESS_PASSED = "ROBUSTNESS_PASSED"
CLASSIFICATIONS = (INSUFFICIENT_DATA, RESEARCH_ONLY, PROMISING_BUT_UNVALIDATED, OUT_OF_SAMPLE_FAILED, FRAGILE,
                   REGIME_DEPENDENT, COST_SENSITIVE, ROBUSTNESS_REVIEW_REQUIRED, ROBUSTNESS_PASSED)
# Classes a fixture/unknown-provenance report may never reach.
ABOVE_RESEARCH_ONLY = frozenset({PROMISING_BUT_UNVALIDATED, ROBUSTNESS_REVIEW_REQUIRED, ROBUSTNESS_PASSED})

PASS, FAIL, INSUFFICIENT = "PASS", "FAIL", "INSUFFICIENT"


def block_bootstrap_mean_ci(values: list[float], seed: int = BOOTSTRAP_SEED) -> dict[str, Any] | None:
    """Deterministic moving-block bootstrap CI of the mean. None below the
    20-day floor (no interval is presented on thin data)."""
    n = len(values)
    if n < MIN_DAYS_FOR_ANY_RATE:
        return None
    rng = random.Random(seed)
    block = min(BOOTSTRAP_BLOCK_DAYS, n)
    starts = n - block + 1
    means = []
    for _ in range(BOOTSTRAP_RESAMPLES):
        sample: list[float] = []
        while len(sample) < n:
            start = rng.randrange(starts)
            sample.extend(values[start:start + block])
        means.append(sum(sample[:n]) / n)
    means.sort()
    alpha = (1 - CONFIDENCE_LEVEL) / 2
    lo = means[math.floor(alpha * BOOTSTRAP_RESAMPLES)]
    hi = means[math.ceil((1 - alpha) * BOOTSTRAP_RESAMPLES) - 1]
    return {"method": f"moving-block bootstrap, block={block} days, resamples={BOOTSTRAP_RESAMPLES}",
            "seed": seed, "level": CONFIDENCE_LEVEL, "mean_ci": [lo, hi],
            "caveat": "serial dependence between days is only partly captured by blocks"}


def _check(status: str, reason: str, **detail: Any) -> dict[str, Any]:
    return {"status": status, "reason": reason, **detail}


def check_window_separation(windows: list[dict[str, Any]]) -> dict[str, Any]:
    """Training/test contamination + overlapping test windows + chronology."""
    problems = []
    for w in windows:
        if set(w["train_days"]) & set(w["test_days"]):
            problems.append(f"window {w['index']}: train/test share days")
        if w["train_days"] and w["test_days"] and max(w["train_days"]) >= min(w["test_days"]):
            problems.append(f"window {w['index']}: test does not strictly follow train")
    seen: set[str] = set()
    for w in windows:
        overlap = seen & set(w["test_days"])
        if overlap:
            problems.append(f"window {w['index']}: test overlaps an earlier test window")
        seen |= set(w["test_days"])
    return _check(FAIL if problems else PASS, "; ".join(problems) or "chronological, non-overlapping",
                  problems=problems)


def check_holdout_separation(windows: list[dict[str, Any]], holdout_days: list[str]) -> dict[str, Any]:
    used = {d for w in windows for d in (*w["train_days"], *w["test_days"])}
    leaked = sorted(used & set(holdout_days))
    return _check(FAIL if leaked else PASS,
                  f"{len(leaked)} holdout day(s) used before the final evaluation" if leaked
                  else "holdout untouched by selection/validation", leaked_days=leaked[:10])


def check_no_future_access(trades: list[dict[str, Any]]) -> dict[str, Any]:
    bad = [t for t in trades if not (t["trigger_time"] < t["entry_time"] <= t["exit_time"])]
    return _check(FAIL if bad else PASS,
                  f"{len(bad)} trade(s) entered at/before their own trigger bar or exited before entry"
                  if bad else "every entry is strictly after its trigger bar", count=len(bad))


def check_duplicates(snapshot_duplicates: int, trades: list[dict[str, Any]]) -> dict[str, Any]:
    keys = [(t["strategy_id"], t["date"]) for t in trades]
    dup_trades = len(keys) - len(set(keys))
    problems = []
    if snapshot_duplicates:
        problems.append(f"{snapshot_duplicates} duplicate candle timestamp(s) in the snapshot")
    if dup_trades:
        problems.append(f"{dup_trades} duplicate (strategy, day) trade(s)")
    return _check(FAIL if problems else PASS, "; ".join(problems) or "no duplicates",
                  snapshot_duplicates=snapshot_duplicates, duplicate_trades=dup_trades)


def check_sample(oos_trade_days: int, windows: int) -> dict[str, Any]:
    if oos_trade_days < MIN_OOS_TRADE_DAYS or windows < MIN_WALK_FORWARD_WINDOWS:
        return _check(INSUFFICIENT, f"{oos_trade_days} out-of-sample trade-days (need {MIN_OOS_TRADE_DAYS}) "
                      f"over {windows} walk-forward window(s) (need {MIN_WALK_FORWARD_WINDOWS})",
                      oos_trade_days=oos_trade_days, windows=windows)
    return _check(PASS, "sufficient out-of-sample evidence", oos_trade_days=oos_trade_days, windows=windows)


def check_out_of_sample(train_mean: float | None, oos_mean: float | None, sufficient: bool) -> dict[str, Any]:
    if not sufficient or oos_mean is None:
        return _check(INSUFFICIENT, "out-of-sample evidence below the sufficiency bar")
    if oos_mean <= 0:
        return _check(FAIL, f"out-of-sample mean {oos_mean:.4f} <= 0 (train mean {train_mean})",
                      train_mean=train_mean, oos_mean=oos_mean)
    return _check(PASS, "out-of-sample mean positive", train_mean=train_mean, oos_mean=oos_mean)


def check_fragility(neighbour_means: dict[str, list[tuple[Any, float | None]]], canonical: dict[str, Any],
                    sufficient: bool) -> dict[str, Any]:
    """FRAGILE when, for any swept parameter, an IMMEDIATE neighbour of the
    canonical value flips the mean's sign or loses more than
    FRAGILE_RELATIVE_DROP of it."""
    if not sufficient:
        return _check(INSUFFICIENT, "fragility not assessable below the sufficiency bar")
    if not neighbour_means:
        return _check(INSUFFICIENT, "no sweepable parameter for this strategy (reported as a limitation)")
    findings = []
    for param, series in neighbour_means.items():
        values = [v for v, _ in series]
        if canonical.get(param) not in values:
            continue
        i = values.index(canonical[param])
        base = series[i][1]
        for j in (i - 1, i + 1):
            if 0 <= j < len(series) and base is not None and series[j][1] is not None:
                neighbour = series[j][1]
                if (base > 0 >= neighbour) or (base > 0 and neighbour < base * (1 - FRAGILE_RELATIVE_DROP)):
                    findings.append(f"{param}={series[j][0]}: mean {neighbour:.4f} vs canonical {base:.4f}")
    return _check(FAIL if findings else PASS, "; ".join(findings) or "stable across immediate neighbours",
                  findings=findings)


def check_cost_sensitivity(gross_mean: float | None, scenario_means: dict[str, float | None],
                           sufficient: bool) -> dict[str, Any]:
    if not sufficient:
        return _check(INSUFFICIENT, "cost sensitivity not assessable below the sufficiency bar")
    base, moderate = scenario_means.get("BASE_CASE"), scenario_means.get("MODERATE_SLIPPAGE")
    if gross_mean is not None and gross_mean > 0 and (base is None or base <= 0):
        return _check(FAIL, "positive before costs, not after BASE_CASE (ASSUMED) costs")
    if base is not None and base > 0 and (moderate is None or moderate <= 0):
        return _check(FAIL, "positive under BASE_CASE but not MODERATE_SLIPPAGE (ASSUMED)")
    return _check(PASS, "sign unchanged across BASE and MODERATE assumptions")


def check_concentration(trade_nets: list[float], sufficient: bool) -> dict[str, Any]:
    if not sufficient or not trade_nets:
        return _check(INSUFFICIENT, "concentration not assessable below the sufficiency bar")
    positive = sum(v for v in trade_nets if v > 0)
    best = max(trade_nets)
    total = sum(trade_nets)
    share = best / positive if positive > 0 else 0.0
    flips = total > 0 and (total - best) <= 0
    if share > CONCENTRATION_MAX_SHARE or flips:
        return _check(FAIL, f"best trade is {share:.0%} of positive net"
                      + ("; total turns non-positive without it" if flips else ""), best_share=share)
    return _check(PASS, f"best trade is {share:.0%} of positive net", best_share=share)


def check_regime_dependence(regime_totals: dict[str, float], sufficient: bool) -> dict[str, Any]:
    if not sufficient or not regime_totals:
        return _check(INSUFFICIENT, "regime dependence not assessable below the sufficiency bar")
    total = sum(regime_totals.values())
    if total <= 0:
        return _check(PASS, "no positive total to attribute")
    top_regime, top = max(regime_totals.items(), key=lambda kv: kv[1])
    others_positive = any(v > 0 for k, v in regime_totals.items() if k != top_regime)
    if top / total > REGIME_DOMINANCE_SHARE and not others_positive:
        return _check(FAIL, f"{top_regime} carries {top / total:.0%} of net; no other regime is positive",
                      regime=top_regime)
    return _check(PASS, "net not confined to one regime")


def check_holdout(holdout: dict[str, Any]) -> dict[str, Any]:
    if holdout.get("burned"):
        return _check(FAIL, f"holdout BURNED ({holdout['evaluations_count']} evaluations)")
    mean = holdout.get("moderate_mean")
    if holdout.get("trade_days", 0) < MIN_DAYS_FOR_ANY_RATE or mean is None:
        return _check(INSUFFICIENT, f"holdout has {holdout.get('trade_days', 0)} trade-days "
                      f"(need {MIN_DAYS_FOR_ANY_RATE})")
    if mean <= 0:
        return _check(FAIL, f"holdout MODERATE_SLIPPAGE mean {mean:.4f} <= 0")
    return _check(PASS, "holdout positive under MODERATE_SLIPPAGE (ASSUMED costs)")


def classify_robustness(checks: dict[str, dict[str, Any]], evidence_class: str) -> dict[str, Any]:
    """Pure, documented precedence (first match wins):
    INSUFFICIENT_DATA > OUT_OF_SAMPLE_FAILED > FRAGILE > COST_SENSITIVE >
    REGIME_DEPENDENT > ROBUSTNESS_REVIEW_REQUIRED (leakage, duplicates,
    concentration, burned holdout, window problems) >
    PROMISING_BUT_UNVALIDATED (anything short of every check PASSing) >
    ROBUSTNESS_PASSED. Then: only HISTORICAL_ARCHIVE_EVIDENCE may exceed
    RESEARCH_ONLY -- fixture/simulated/unknown classes are capped."""
    status = {name: c["status"] for name, c in checks.items()}

    def failed(*names: str) -> list[str]:
        return [n for n in names if status.get(n) == FAIL]

    if status.get("sample") == INSUFFICIENT:
        label, why = INSUFFICIENT_DATA, checks["sample"]["reason"]
    elif failed("out_of_sample") or (failed("holdout") and not checks["holdout"]["reason"].startswith("holdout BURNED")):
        label, why = OUT_OF_SAMPLE_FAILED, "; ".join(checks[n]["reason"] for n in ("out_of_sample", "holdout")
                                                     if status.get(n) == FAIL)
    elif failed("fragility"):
        label, why = FRAGILE, checks["fragility"]["reason"]
    elif failed("cost_sensitivity"):
        label, why = COST_SENSITIVE, checks["cost_sensitivity"]["reason"]
    elif failed("regime_dependence"):
        label, why = REGIME_DEPENDENT, checks["regime_dependence"]["reason"]
    elif failed("window_separation", "holdout_separation", "future_access", "duplicates", "concentration", "holdout"):
        names = failed("window_separation", "holdout_separation", "future_access", "duplicates", "concentration",
                       "holdout")
        label, why = ROBUSTNESS_REVIEW_REQUIRED, "; ".join(checks[n]["reason"] for n in names)
    elif any(s != PASS for s in status.values()):
        label = PROMISING_BUT_UNVALIDATED
        why = "not every check passed: " + ", ".join(f"{n}={s}" for n, s in sorted(status.items()) if s != PASS)
    else:
        label, why = ROBUSTNESS_PASSED, "every check passed (research evidence only; not promotion or live approval)"
    capped = False
    if evidence_class != "HISTORICAL_ARCHIVE_EVIDENCE" and label in ABOVE_RESEARCH_ONLY:
        label, capped = RESEARCH_ONLY, True
        why += f" [capped at RESEARCH_ONLY: evidence class {evidence_class}]"
    return {"classification": label, "reason": why, "capped_by_evidence_class": capped,
            "check_status": dict(sorted(status.items())),
            "note": "Research evidence only: never profitability, promotion, live approval, or a risk change."}
