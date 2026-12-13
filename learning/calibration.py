"""Phase 2 Piece 16: deterministic score-vs-hit-rate calibration.

This is NOT probability calibration. The system's "confidence" is a 0-100
weighted score (live threshold 75), not a probability; this measures how
often predictions in each fixed score band were CORRECT under a stated,
deterministic success definition, and how far that observed hit rate sits
from the band's mean score / 100.

Definitions (fixed in advance, documented, tested):
- Buckets: [0,50) [50,60) [60,70) [70,75) [75,100]. Empty buckets are
  reported as EMPTY, never interpolated.
- Resolved observations = CORRECT + INCORRECT. UNRESOLVED (and anything
  else) is counted separately and never treated as correct or incorrect.
  A missing/non-numeric confidence is counted under `missing_confidence`.
- Independent units: within-session observations are strongly
  autocorrelated, so sufficiency is judged on independent units --
  distinct trading days for archive evidence, distinct trades for trade
  outcomes -- never on the raw observation count.
- SUFFICIENT only when independent units >= the unit's minimum (20, the
  same bar as learning/pattern_memory.py's MIN_SAMPLES_FOR_CONFIDENCE).
  Otherwise INSUFFICIENT_DATA: counts are shown, but no hit rate, interval
  or calibration error is presented.
- Observed hit rate k/n with a 95% Wilson score interval (z = 1.96).
- Calibration error = observed hit rate - mean score / 100 (signed), and
  its absolute value. Positive means hits exceeded the score.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

CALIBRATION_VERSION = "score_hit_rate_calibration_v1"

BUCKETS: tuple[tuple[float, float], ...] = ((0.0, 50.0), (50.0, 60.0), (60.0, 70.0), (70.0, 75.0), (75.0, 100.0))
MIN_INDEPENDENT_DAYS = 20
MIN_INDEPENDENT_TRADES = 20
WILSON_Z = 1.96

UNIT_DAY = "trading_day"
UNIT_TRADE = "trade"
MIN_UNITS = {UNIT_DAY: MIN_INDEPENDENT_DAYS, UNIT_TRADE: MIN_INDEPENDENT_TRADES}

STATUS_SUFFICIENT = "SUFFICIENT"
STATUS_INSUFFICIENT = "INSUFFICIENT_DATA"
STATUS_EMPTY = "EMPTY"

CORRECT = "CORRECT"
INCORRECT = "INCORRECT"

CALIBRATION_NOTE = (
    "Score-vs-hit-rate calibration of a 0-100 weighted confidence score, not probability calibration."
)


def bucket_label(score: float) -> str | None:
    """[lo, hi) for every bucket except the last, which is [75, 100]."""
    for lo, hi in BUCKETS:
        if lo <= score < hi or (hi == BUCKETS[-1][1] and lo <= score <= hi):
            return f"{lo:g}-{hi:g}"
    return None


def wilson_interval(successes: int, n: int, z: float = WILSON_Z) -> tuple[float, float] | None:
    if n <= 0:
        return None
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


@dataclass(frozen=True)
class CalibrationCell:
    label: str
    resolved: int
    correct: int
    incorrect: int
    unresolved: int
    independent_units: int
    distinct_days: int
    mean_score: float | None
    status: str
    observed_hit_rate: float | None
    wilson_95: tuple[float, float] | None
    calibration_error: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label, "resolved": self.resolved, "correct": self.correct,
            "incorrect": self.incorrect, "unresolved": self.unresolved,
            "independent_units": self.independent_units, "distinct_days": self.distinct_days,
            "mean_score": self.mean_score, "status": self.status,
            "observed_hit_rate": self.observed_hit_rate,
            "wilson_95": list(self.wilson_95) if self.wilson_95 else None,
            "calibration_error": self.calibration_error,
            "abs_calibration_error": abs(self.calibration_error) if self.calibration_error is not None else None,
        }


def _cell(label: str, rows: list[dict[str, Any]], unit: str) -> CalibrationCell:
    resolved_rows = [r for r in rows if r["classification"] in (CORRECT, INCORRECT)]
    correct = sum(1 for r in resolved_rows if r["classification"] == CORRECT)
    units = len({r["unit_id"] for r in resolved_rows})
    days = len({r["trading_day"] for r in resolved_rows if r.get("trading_day")})
    scores = [r["confidence"] for r in resolved_rows]
    mean_score = sum(scores) / len(scores) if scores else None
    if not resolved_rows:
        status = STATUS_EMPTY
    elif units >= MIN_UNITS[unit]:
        status = STATUS_SUFFICIENT
    else:
        status = STATUS_INSUFFICIENT
    rate = wilson = error = None
    if status == STATUS_SUFFICIENT:
        rate = correct / len(resolved_rows)
        wilson = wilson_interval(correct, len(resolved_rows))
        error = rate - (mean_score or 0.0) / 100.0
    return CalibrationCell(
        label=label, resolved=len(resolved_rows), correct=correct, incorrect=len(resolved_rows) - correct,
        unresolved=len(rows) - len(resolved_rows), independent_units=units, distinct_days=days,
        mean_score=mean_score, status=status, observed_hit_rate=rate, wilson_95=wilson, calibration_error=error,
    )


def calibrate(evaluations: list[dict[str, Any]], unit: str) -> dict[str, Any]:
    """`evaluations`: one evidence class only (never pooled), each with
    classification, confidence, unit_id and trading_day."""
    if unit not in MIN_UNITS:
        raise ValueError(f"unknown independence unit {unit!r}")
    classes = {e.get("evidence_class") for e in evaluations}
    if len(classes) > 1:
        raise ValueError(f"refusing to pool evidence classes {sorted(map(str, classes))}")
    scored, missing = [], 0
    for e in evaluations:
        conf = e.get("confidence")
        if isinstance(conf, (int, float)) and not isinstance(conf, bool) and 0 <= conf <= 100:
            scored.append({**e, "confidence": float(conf)})
        else:
            missing += 1
    buckets = []
    for lo, hi in BUCKETS:
        label = f"{lo:g}-{hi:g}"
        buckets.append(_cell(label, [r for r in scored if bucket_label(r["confidence"]) == label], unit).to_dict())
    overall = _cell("ALL", scored, unit).to_dict()
    return {
        "calibration_version": CALIBRATION_VERSION,
        "note": CALIBRATION_NOTE,
        "evidence_class": next(iter(classes)) if classes else None,
        "independence_unit": unit,
        "min_independent_units": MIN_UNITS[unit],
        "missing_confidence": missing,
        "overall": overall,
        "buckets": buckets,
    }
