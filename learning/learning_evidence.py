"""Phase 2 Piece 16: canonical learning evidence -- the ONLY inputs that
may feed calibration, pattern discovery, or any evidence-strength label.

Reads exclusively canonical, deterministic records:
- "trade" records with an outcome_id (learning/trade_outcome.py), as
  per-trade prediction evaluations under prediction_review.py's existing
  success condition ("realized_outcome == WIN");
- "promotion_evaluation" records (the deterministic promotion pipeline's
  output) as experiment results;
- archive evaluations passed in by the caller
  (learning/signal_outcome_evaluation.py).

Never reads AI output: ai_evidence, improvement proposals, AI lessons,
AI-proposed hypotheses/experiments, or knowledge notes. AI text therefore
cannot become evidence, cannot inflate a count, and cannot raise its own
evidence strength (no recursive self-evidence -- structural, tested).
Duplicates count once: per outcome_id (first persisted wins) and per
evaluation_id. Everything here is read-only.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any, Protocol

from learning.evidence_provenance import evidence_class_of

TRADE_MEMORY_TYPE = "trade"
PROMOTION_EVALUATION_MEMORY_TYPE = "promotion_evaluation"
CANONICAL_LOOKBACK = 100_000  # same bound as learning/pattern_memory.py

EXPERIMENT_PASSED = "PASSED"
EXPERIMENT_FAILED = "FAILED"
EXPERIMENT_UNDETERMINED = "UNDETERMINED"


class MemoryReader(Protocol):
    def recent(self, memory_type: str | None = None, limit: int = 20) -> list[dict[str, Any]]: ...


def _day(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value).date().isoformat()
    except ValueError:
        return None


def trade_prediction_evaluations(memory: MemoryReader) -> list[dict[str, Any]]:
    """One evaluation per distinct outcome_id, oldest persisted first.
    The class is the record's stamp (INSUFFICIENT_EVIDENCE when absent)."""
    rows = sorted(memory.recent(memory_type=TRADE_MEMORY_TYPE, limit=CANONICAL_LOOKBACK),
                  key=lambda r: (r.get("timestamp") or "", r.get("memory_id") or ""))
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        p = row.get("payload") or {}
        outcome_id = p.get("outcome_id")
        if not outcome_id or outcome_id in seen:
            continue
        seen.add(outcome_id)
        outcome = p.get("outcome")
        classification = "CORRECT" if outcome == "WIN" else "INCORRECT" if outcome == "LOSS" else "UNRESOLVED"
        out.append({
            "evaluation_id": f"trade:{outcome_id}",
            "unit_id": outcome_id,
            "evidence_class": evidence_class_of(p),
            "source_record_ids": [outcome_id],
            "classification": classification,
            "success_condition": "realized_outcome == WIN",
            "confidence": p.get("confidence"),
            "candidate_direction": p.get("direction"),
            "setup_type": p.get("setup_type"),
            "regime": p.get("entry_regime"),
            "volatility_regime": p.get("entry_volatility_regime"),
            "prediction_timestamp": p.get("entry_timestamp"),
            "outcome_timestamp": p.get("exit_timestamp") or row.get("timestamp"),
            "trading_day": _day(p.get("exit_timestamp")) or _day(row.get("timestamp")),
            "realized_pnl": p.get("realized_pnl", p.get("pnl")),
        })
    return out


def archive_evaluations_as_evidence(evaluations: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalises signal_outcome_evaluation output (unit = trading day);
    duplicates by evaluation_id count once."""
    seen: set[str] = set()
    out = []
    for e in evaluations:
        if e["evaluation_id"] in seen:
            continue
        seen.add(e["evaluation_id"])
        out.append({**e, "unit_id": e.get("trading_day"), "volatility_regime": None})
    return out


def experiment_results(memory: MemoryReader) -> list[dict[str, Any]]:
    """Deterministic promotion-pipeline outcomes, one per record (oldest
    first). FAILED only on an explicit deterministic failure
    (outcome_evidence.passed is False) -- never inferred."""
    rows = sorted(memory.recent(memory_type=PROMOTION_EVALUATION_MEMORY_TYPE, limit=CANONICAL_LOOKBACK),
                  key=lambda r: (r.get("timestamp") or "", r.get("memory_id") or ""))
    out = []
    for row in rows:
        p = row.get("payload") or {}
        outcome = p.get("outcome_evidence") or {}
        structural = p.get("structural_evidence") or {}
        passed = outcome.get("passed")
        status = EXPERIMENT_PASSED if passed is True else EXPERIMENT_FAILED if passed is False else EXPERIMENT_UNDETERMINED
        out.append({
            "promotion_evaluation_id": row.get("memory_id"),
            "source_experiment_memory_id": p.get("source_experiment_memory_id"),
            "persisted_at": row.get("timestamp"),
            "status": status,
            "condition": p.get("condition"),
            "actual_value": outcome.get("actual_value"),
            "sample_size": outcome.get("sample_size"),
            "has_historical": structural.get("has_historical"),
            "has_walk_forward": structural.get("has_walk_forward"),
            "has_out_of_sample": structural.get("has_out_of_sample"),
            "promote": (p.get("decision") or {}).get("promote"),
        })
    return out
