"""Phase 2 Piece 16, Part 0: deterministic data-quality check over the
seven SignalEngine score components of recorded signals.

Read-only and pure: takes signal dicts (storage.database.Database.
recent_signals() rows, features flattened to the top level) and reports,
per component, whether it is constant, near-constant, low-cardinality,
always-neutral, missing, or -- for news/global -- carries a score whose
sign contradicts its own direction label under the documented alignment
semantics. It never changes a score, a weight, a threshold or a signal.

Alignment semantics (execution/live_context.py::_alignment_score, pinned
by tests/test_news_score_investigation.py): `news_score`/`global_score`
are NOT sentiment -- they are the sentiment's ALIGNMENT with the
candidate direction. BULLISH news on a CALL candidate scores +confidence,
BULLISH news on a PUT candidate scores -confidence (and the mirror for
BEARISH); NEUTRAL/UNKNOWN score exactly 0.0. The separately stored
`news_direction`/`global_direction` is the sentiment label itself. So
"BULLISH with -16.0" on a PUT candidate is correct, not a sign bug; only
a score whose sign differs from that rule is flagged SIGN_LABEL_CONFLICT.

Findings that depend on a flagged component must carry the flag as a
LIMITATION (see learning/pattern_discovery.py).

Known recommendation, deliberately NOT acted on here (scoring changes go
through experiment -> backtest -> walk-forward -> human approval):
GlobalResearchAgent uses the average percent move as its confidence, so
across the 267 real signals global_score stayed within -0.32..+0.26 of a
documented 80 ceiling and contributed a near-constant ~5.0 points -- a
unit mismatch with news (which scales a -1..1 sentiment by 100).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

COMPONENTS = (
    "technical_score",
    "opening_score",
    "volume_score",
    "option_score",
    "global_score",
    "news_score",
    "risk_penalty",
)

# Mirrors intelligence/signal_engine.py::SignalEngine.evaluate's weights
# (risk_penalty subtracts). Asserted equal to the engine by a test, so a
# drift there fails loudly instead of silently mis-reporting here.
WEIGHTS = {
    "technical_score": 0.35,
    "opening_score": 0.25,
    "volume_score": 0.15,
    "option_score": 0.10,
    "global_score": 0.05,
    "news_score": 0.025,
    "risk_penalty": 0.125,
}

# Documented achievable magnitudes (reports/score_diagnostic.py's REAL_CEILINGS
# for the two alignment inputs): the most each can move confidence away from
# its neutral contribution.
ALIGNMENT_CEILINGS = {"news_score": 40.0, "global_score": 80.0}

# Fixed in advance, not tuned to any result:
NEAR_CONSTANT_SPAN_POINTS = 0.5  # weighted span below half a confidence point
LOW_CARDINALITY_MAX_DISTINCT = 3  # <= 3 distinct values across the window
_ROUND = 6  # distinct-value comparison precision

FLAG_MISSING = "MISSING_VALUES"
FLAG_CONSTANT = "CONSTANT"
FLAG_NEAR_CONSTANT = "NEAR_CONSTANT"
FLAG_LOW_CARDINALITY = "LOW_CARDINALITY"
FLAG_ALWAYS_NEUTRAL = "ALWAYS_NEUTRAL"
FLAG_SIGN_LABEL_CONFLICT = "SIGN_LABEL_CONFLICT"

_DIRECTION_FIELD = {"news_score": "news_direction", "global_score": "global_direction"}


def expected_alignment_sign(sentiment_direction: str | None, candidate_direction: str | None) -> int | None:
    """+1 / -1 / 0 per the documented alignment rule; None when the
    candidate direction is not CALL/PUT (no rule applies)."""
    if candidate_direction not in ("CALL", "PUT"):
        return None
    if sentiment_direction == "BULLISH":
        return 1 if candidate_direction == "CALL" else -1
    if sentiment_direction == "BEARISH":
        return 1 if candidate_direction == "PUT" else -1
    return 0


def _sign(value: float) -> int:
    return 0 if value == 0 else (1 if value > 0 else -1)


@dataclass(frozen=True)
class ComponentQuality:
    component: str
    observations: int
    missing: int
    distinct_values: int
    minimum: float | None
    maximum: float | None
    weighted_span_points: float | None
    sign_label_conflicts: int
    flags: tuple[str, ...]
    limitation: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "component": self.component,
            "observations": self.observations,
            "missing": self.missing,
            "distinct_values": self.distinct_values,
            "min": self.minimum,
            "max": self.maximum,
            "weighted_span_points": self.weighted_span_points,
            "sign_label_conflicts": self.sign_label_conflicts,
            "flags": list(self.flags),
            "limitation": self.limitation,
        }


def _limitation(component: str, flags: tuple[str, ...], q: dict[str, Any]) -> str | None:
    if not flags:
        return None
    parts = [f"{component}: {', '.join(flags)} over {q['n']} signal(s)"]
    if q["distinct"]:
        parts.append(f"{q['distinct']} distinct value(s), range {q['min']:g}..{q['max']:g}")
    if q["span"] is not None:
        parts.append(f"weighted span {q['span']:.2f} confidence pts")
    if component in ALIGNMENT_CEILINGS:
        cap = ALIGNMENT_CEILINGS[component] * WEIGHTS[component]
        parts.append(f"contributes at most +/-{cap:.1f} confidence pt(s) at its documented ceiling")
    if q["conflicts"]:
        parts.append(f"{q['conflicts']} score/label sign conflict(s) under the alignment rule")
    return "; ".join(parts)


def assess_component_quality(signals: list[dict[str, Any]]) -> list[ComponentQuality]:
    """One ComponentQuality per component, in COMPONENTS order. An empty
    signal list yields components with observations=0 and no flags --
    nothing is asserted about data that does not exist."""
    results: list[ComponentQuality] = []
    for component in COMPONENTS:
        values = [s.get(component) for s in signals]
        numeric = [float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
        missing = len(values) - len(numeric)
        distinct = len({round(v, _ROUND) for v in numeric})
        lo = min(numeric) if numeric else None
        hi = max(numeric) if numeric else None
        span = (hi - lo) * WEIGHTS[component] if numeric else None

        conflicts = 0
        all_neutral = False
        direction_field = _DIRECTION_FIELD.get(component)
        if direction_field and numeric:
            labels = [s.get(direction_field) for s in signals]
            all_neutral = all(v == 0 for v in numeric) and all(label in ("NEUTRAL", "UNKNOWN", None) for label in labels)
            for s in signals:
                value = s.get(component)
                if not isinstance(value, (int, float)):
                    continue
                expected = expected_alignment_sign(s.get(direction_field), s.get("direction"))
                if expected is not None and _sign(float(value)) != expected:
                    conflicts += 1

        flags: list[str] = []
        if missing:
            flags.append(FLAG_MISSING)
        if numeric:
            if distinct == 1:
                flags.append(FLAG_CONSTANT)
            elif span is not None and span < NEAR_CONSTANT_SPAN_POINTS:
                flags.append(FLAG_NEAR_CONSTANT)
            if 1 < distinct <= LOW_CARDINALITY_MAX_DISTINCT:
                flags.append(FLAG_LOW_CARDINALITY)
            if all_neutral:
                flags.append(FLAG_ALWAYS_NEUTRAL)
            if conflicts:
                flags.append(FLAG_SIGN_LABEL_CONFLICT)
        flag_tuple = tuple(flags)
        summary = {"n": len(numeric), "distinct": distinct, "min": lo, "max": hi, "span": span, "conflicts": conflicts}
        results.append(
            ComponentQuality(
                component=component,
                observations=len(numeric),
                missing=missing,
                distinct_values=distinct,
                minimum=lo,
                maximum=hi,
                weighted_span_points=span,
                sign_label_conflicts=conflicts,
                flags=flag_tuple,
                limitation=_limitation(component, flag_tuple, summary),
            )
        )
    return results


def component_limitations(signals: list[dict[str, Any]]) -> list[str]:
    """Plain-language LIMITATION strings for every flagged component."""
    return [q.limitation for q in assess_component_quality(signals) if q.limitation]
