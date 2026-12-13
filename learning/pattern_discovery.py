"""Phase 2 Piece 16: deterministic learning-pattern discovery.

Inputs: canonical evaluations only (learning/learning_evidence.py). Each
evidence class is analysed separately -- classes are never pooled -- and
INSUFFICIENT_EVIDENCE (unknown provenance) is excluded and counted.

Every finding carries: pattern_id (deterministic hash), source record ids,
observation and independent-unit counts, measurement window, slice
(strategy/regime/...), observed result, counterevidence (the complement
slice), limitations, an evidence-strength label, generation timestamp and
analysis version.

Honesty rules (structural):
- Below the independent-unit minimum the strength is INSUFFICIENT_DATA and
  no hit rate is presented as a finding (counts only).
- At or above it the strength is EXPLORATORY -- never "significant": many
  slices are scanned (multiple comparisons) and these are associations,
  not causes. There is no stronger label in this module.
- Evaluations whose outcome was not known before `as_of` are excluded
  (no look-ahead); duplicates (same evaluation_id) count once.
- Component data-quality limitations (learning/score_component_quality.py)
  are attached to every finding, since every signal's confidence depends
  on all seven components.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from learning.calibration import MIN_UNITS, UNIT_DAY, UNIT_TRADE, bucket_label, wilson_interval
from learning.evidence_provenance import HISTORICAL_ARCHIVE_EVIDENCE, INSUFFICIENT_EVIDENCE

ANALYSIS_VERSION = "pattern_discovery_v1"

STRENGTH_INSUFFICIENT = "INSUFFICIENT_DATA"
STRENGTH_EXPLORATORY = "EXPLORATORY"

SLICE_DIMENSIONS: tuple[tuple[str, ...], ...] = (
    ("regime",),
    ("setup_type",),
    ("candidate_direction",),
    ("confidence_bucket",),
    ("volatility_regime",),
    ("regime", "setup_type"),
)

LIMITATION_EXPLORATORY = (
    "Exploratory scan across many slices (multiple comparisons): not a significance claim; "
    "an association, not a cause."
)
LIMITATION_OVERLAP = (
    "Overlapping 15-minute windows within a session are not independent; distinct trading days are the "
    "independent unit."
)
LIMITATION_INDEX_NOT_PNL = "Underlying direction hit measures an index move, not option P&L."


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _summary(rows: list[dict[str, Any]], min_units: int) -> dict[str, Any]:
    resolved = [r for r in rows if r["classification"] in ("CORRECT", "INCORRECT")]
    correct = sum(1 for r in resolved if r["classification"] == "CORRECT")
    units = len({r["unit_id"] for r in resolved if r.get("unit_id")})
    days = len({r["trading_day"] for r in resolved if r.get("trading_day")})
    sufficient = units >= min_units and resolved
    return {
        "observations": len(resolved),
        "unresolved": len(rows) - len(resolved),
        "correct": correct,
        "incorrect": len(resolved) - correct,
        "independent_units": units,
        "distinct_days": days,
        "observed_hit_rate": correct / len(resolved) if sufficient else None,
        "wilson_95": list(wilson_interval(correct, len(resolved))) if sufficient else None,
        "strength": STRENGTH_EXPLORATORY if sufficient else STRENGTH_INSUFFICIENT,
    }


def _slice_value(row: dict[str, Any], dimension: str) -> Any:
    if dimension == "confidence_bucket":
        conf = row.get("confidence")
        return bucket_label(float(conf)) if isinstance(conf, (int, float)) and not isinstance(conf, bool) else None
    return row.get(dimension)


def _pattern_id(evidence_class: str, dims: tuple[str, ...], key: tuple[Any, ...], source_ids: list[str]) -> str:
    material = json.dumps([ANALYSIS_VERSION, evidence_class, list(dims), list(key), source_ids], default=str)
    return "pat-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:20]


def discover_patterns(
    evaluations: list[dict[str, Any]],
    *,
    as_of: datetime,
    generated_at: datetime,
    component_limitations: list[str] | None = None,
) -> dict[str, Any]:
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    excluded = {"unknown_provenance": 0, "outcome_not_before_as_of": 0, "duplicate": 0}
    seen: set[str] = set()
    by_class: dict[str, list[dict[str, Any]]] = {}
    for e in evaluations:
        if e["evaluation_id"] in seen:
            excluded["duplicate"] += 1
            continue
        seen.add(e["evaluation_id"])
        if e.get("evidence_class", INSUFFICIENT_EVIDENCE) == INSUFFICIENT_EVIDENCE:
            excluded["unknown_provenance"] += 1
            continue
        if e["classification"] in ("CORRECT", "INCORRECT"):
            outcome_at = _parse(e.get("outcome_timestamp"))
            if outcome_at is None or not outcome_at < as_of:
                excluded["outcome_not_before_as_of"] += 1
                continue
        by_class.setdefault(e["evidence_class"], []).append(e)

    base_limitations = [LIMITATION_EXPLORATORY] + list(component_limitations or [])
    classes_out = {}
    for evidence_class in sorted(by_class):
        rows = by_class[evidence_class]
        unit = UNIT_DAY if evidence_class == HISTORICAL_ARCHIVE_EVIDENCE else UNIT_TRADE
        min_units = MIN_UNITS[unit]
        limitations = list(base_limitations)
        if evidence_class == HISTORICAL_ARCHIVE_EVIDENCE:
            limitations += [LIMITATION_OVERLAP, LIMITATION_INDEX_NOT_PNL]
        findings = []
        for dims in SLICE_DIMENSIONS:
            groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
            for r in rows:
                key = tuple(_slice_value(r, d) for d in dims)
                if any(v is None for v in key):
                    continue  # never infer a missing slice value
                groups.setdefault(key, []).append(r)
            for key in sorted(groups, key=lambda k: json.dumps(list(k), default=str)):
                members = groups[key]
                member_ids = {m["evaluation_id"] for m in members}
                complement = [r for r in rows if r["evaluation_id"] not in member_ids]
                source_ids = sorted({sid for m in members for sid in m.get("source_record_ids", [])})
                times = sorted(t for t in (m.get("prediction_timestamp") for m in members) if t)
                findings.append({
                    "pattern_id": _pattern_id(evidence_class, dims, key, source_ids),
                    "analysis_version": ANALYSIS_VERSION,
                    "evidence_class": evidence_class,
                    "slice": dict(zip(dims, key, strict=True)),
                    "source_record_ids": source_ids,
                    "measurement_window": {"first": times[0] if times else None, "last": times[-1] if times else None},
                    "result": _summary(members, min_units),
                    "counterevidence": {"description": "all other observations of this evidence class",
                                        **_summary(complement, min_units)},
                    "limitations": limitations,
                    "generated_at": generated_at.isoformat(),
                })
        overall = _summary(rows, min_units)
        classes_out[evidence_class] = {
            "independence_unit": unit,
            "min_independent_units": min_units,
            "overall": overall,
            "data_sufficiency": overall["strength"],
            "slices_scanned": len(findings),
            "findings": findings,
        }
    return {
        "analysis_version": ANALYSIS_VERSION,
        "as_of": as_of.isoformat(),
        "generated_at": generated_at.isoformat(),
        "excluded": excluded,
        "evidence_classes": classes_out,
    }
