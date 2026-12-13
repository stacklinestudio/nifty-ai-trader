"""Phase 2 Piece 16: versioned, append-only, human-gated improvement
proposals.

Storage: MemoryStore memory_type "improvement_proposal". Every status
change or new version is a NEW record linked to the previous one by
`previous_record_hash` (a hash chain); nothing is ever updated in place.
Duplicate protection: proposal_id is derived from the content hash, so
the same content can only ever be submitted once.

Lifecycle, enforced in code (ALLOWED_TRANSITIONS):

    GENERATED -> REVIEW_REQUIRED                 (this module, on submit)
    REVIEW_REQUIRED -> ACCEPTED_FOR_EXPERIMENT   (HUMAN: accept_proposal_for_experiment)
    REVIEW_REQUIRED -> REJECTED / INSUFFICIENT_EVIDENCE   (HUMAN)
    ACCEPTED_FOR_EXPERIMENT -> EXPERIMENT_CREATED (link to a real experiment)
    EXPERIMENT_CREATED -> FAILED_EXPERIMENT      (read from the deterministic
                                                  promotion pipeline; permanent)
    any non-terminal -> SUPERSEDED               (HUMAN)

The only path to ACCEPTED_FOR_EXPERIMENT is accept_proposal_for_experiment,
which requires a named human reviewer; no other function, parameter or
flag can set it (same discipline as promotion_engine.decide's
human_approved; enforced by tests/test_improvement_proposals.py via
inspect.signature and source inspection).

BACKTESTED, WALK_FORWARD_VALIDATED and PROMOTION_ELIGIBLE are NEVER
written by this module: pipeline_view() only READS them from the existing
deterministic "promotion_evaluation" records. This module never imports
or calls learning/promotion_engine.py, and never sets a promotion field.

A FAILED_EXPERIMENT stays failed forever. A revised hypothesis is a NEW
proposal (new id, version 1) linked by `revises_proposal_id`; it restarts
the full validation process.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from learning.experiment_manager import Experiment, create_experiment
from learning.hypothesis import parse_hypothesis_condition
from learning.memory import MemoryStore

PROPOSAL_MEMORY_TYPE = "improvement_proposal"
PROPOSAL_SCHEMA_VERSION = "improvement_proposal_v1"
PROMOTION_EVALUATION_MEMORY_TYPE = "promotion_evaluation"
_LOOKBACK = 100_000

GENERATED = "GENERATED"
REVIEW_REQUIRED = "REVIEW_REQUIRED"
ACCEPTED_FOR_EXPERIMENT = "ACCEPTED_FOR_EXPERIMENT"
EXPERIMENT_CREATED = "EXPERIMENT_CREATED"
BACKTESTED = "BACKTESTED"
WALK_FORWARD_VALIDATED = "WALK_FORWARD_VALIDATED"
PROMOTION_ELIGIBLE = "PROMOTION_ELIGIBLE"
REJECTED = "REJECTED"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
FAILED_EXPERIMENT = "FAILED_EXPERIMENT"
SUPERSEDED = "SUPERSEDED"

TERMINAL_STATUSES = frozenset({REJECTED, INSUFFICIENT_EVIDENCE, FAILED_EXPERIMENT, SUPERSEDED})
READ_ONLY_PIPELINE_STATUSES = frozenset({BACKTESTED, WALK_FORWARD_VALIDATED, PROMOTION_ELIGIBLE})

ALLOWED_TRANSITIONS: dict[str | None, frozenset[str]] = {
    None: frozenset({GENERATED}),
    GENERATED: frozenset({REVIEW_REQUIRED}),
    REVIEW_REQUIRED: frozenset({ACCEPTED_FOR_EXPERIMENT, REJECTED, INSUFFICIENT_EVIDENCE, SUPERSEDED}),
    ACCEPTED_FOR_EXPERIMENT: frozenset({EXPERIMENT_CREATED, SUPERSEDED}),
    EXPERIMENT_CREATED: frozenset({FAILED_EXPERIMENT, SUPERSEDED}),
}

CONTENT_FIELDS = (
    "title", "description", "source_evidence_ids", "prediction_record_ids", "trade_outcome_ids",
    "strategy", "regime", "supporting_pattern_ids", "counterevidence", "limitations",
    "expected_improvement", "proposed_experiment", "success_criteria", "failure_criteria",
    "confidence_level", "hypothesis_condition",
)


class ProposalTransitionError(ValueError):
    pass


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def normalized_content(content: dict[str, Any]) -> dict[str, Any]:
    return {key: content.get(key) for key in CONTENT_FIELDS}


def proposal_history(memory: Any, proposal_id: str) -> list[dict[str, Any]]:
    rows = [
        r["payload"] for r in memory.recent(memory_type=PROPOSAL_MEMORY_TYPE, limit=_LOOKBACK)
        if (r.get("payload") or {}).get("proposal_id") == proposal_id
    ]
    return sorted(rows, key=lambda p: p["version"])


def current_record(memory: Any, proposal_id: str) -> dict[str, Any] | None:
    history = proposal_history(memory, proposal_id)
    return history[-1] if history else None


def current_status(memory: Any, proposal_id: str) -> str | None:
    record = current_record(memory, proposal_id)
    return record["status"] if record else None


def _append(memory: MemoryStore, *, proposal_id: str, status: str, now: datetime, actor: str,
            reason: str | None = None, base: dict[str, Any] | None = None,
            extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """The single writer. Enforces the transition table and appends one
    new, hash-chained record; never edits an existing one."""
    previous = current_record(memory, proposal_id)
    prev_status = previous["status"] if previous else None
    if status in READ_ONLY_PIPELINE_STATUSES:
        raise ProposalTransitionError(f"{status} is read from the promotion pipeline, never written here")
    if status not in ALLOWED_TRANSITIONS.get(prev_status, frozenset()):
        raise ProposalTransitionError(f"illegal transition {prev_status} -> {status} for {proposal_id}")
    template = previous or base or {}
    record = {
        "schema_version": PROPOSAL_SCHEMA_VERSION,
        "proposal_id": proposal_id,
        "version": (previous["version"] + 1) if previous else 1,
        "status": status,
        "previous_status": prev_status,
        "previous_record_hash": previous["record_hash"] if previous else None,
        "content": template.get("content"),
        "content_hash": template.get("content_hash"),
        "provenance": template.get("provenance"),
        "revises_proposal_id": template.get("revises_proposal_id"),
        "experiment_memory_id": template.get("experiment_memory_id"),
        "actor": actor,
        "reason": reason,
        "created_at": now.isoformat(),
    }
    record.update(extra or {})
    record["record_hash"] = _hash({k: v for k, v in record.items() if k != "record_hash"})
    memory.append(PROPOSAL_MEMORY_TYPE, record, now)
    return record


def proposal_id_for(content: dict[str, Any]) -> str:
    return "prop-" + _hash(normalized_content(content))[:20]


def submit_generated_proposal(
    memory: MemoryStore,
    content: dict[str, Any],
    provenance: dict[str, Any],
    now: datetime,
    revises_proposal_id: str | None = None,
) -> tuple[str, bool]:
    """Creates GENERATED then REVIEW_REQUIRED. Returns (proposal_id,
    created). Identical content already submitted -> (existing id, False),
    nothing written. This is the ONLY creation path, and it can only ever
    leave a proposal at REVIEW_REQUIRED."""
    normalized = normalized_content(content)
    proposal_id = proposal_id_for(normalized)
    if current_record(memory, proposal_id) is not None:
        return proposal_id, False
    base = {"content": normalized, "content_hash": _hash(normalized), "provenance": provenance,
            "revises_proposal_id": revises_proposal_id}
    _append(memory, proposal_id=proposal_id, status=GENERATED, now=now, actor="system", base=base)
    _append(memory, proposal_id=proposal_id, status=REVIEW_REQUIRED, now=now, actor="system",
            reason="generated proposals always require human review")
    return proposal_id, True


def _human(reviewer: str) -> str:
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise ProposalTransitionError("a named human reviewer is required for this transition")
    return f"human:{reviewer.strip()}"


def accept_proposal_for_experiment(
    memory: MemoryStore, proposal_id: str, *, reviewer: str, now: datetime, note: str | None = None
) -> dict[str, Any]:
    """HUMAN ACTION ONLY. The single code path to ACCEPTED_FOR_EXPERIMENT.
    Never called by any automated pipeline (enforced by tests)."""
    return _append(memory, proposal_id=proposal_id, status=ACCEPTED_FOR_EXPERIMENT, now=now,
                   actor=_human(reviewer), reason=note)


def reject_proposal(memory: MemoryStore, proposal_id: str, *, reviewer: str, reason: str, now: datetime) -> dict[str, Any]:
    return _append(memory, proposal_id=proposal_id, status=REJECTED, now=now, actor=_human(reviewer), reason=reason)


def mark_insufficient_evidence(
    memory: MemoryStore, proposal_id: str, *, reviewer: str, reason: str, now: datetime
) -> dict[str, Any]:
    return _append(memory, proposal_id=proposal_id, status=INSUFFICIENT_EVIDENCE, now=now,
                   actor=_human(reviewer), reason=reason)


def supersede_proposal(
    memory: MemoryStore, proposal_id: str, *, reviewer: str, superseded_by: str, now: datetime
) -> dict[str, Any]:
    return _append(memory, proposal_id=proposal_id, status=SUPERSEDED, now=now, actor=_human(reviewer),
                   reason=f"superseded by {superseded_by}", extra={"superseded_by": superseded_by})


def create_experiment_for_accepted(memory: MemoryStore, proposal_id: str, now: datetime) -> str | None:
    """Reuses learning/experiment_manager.py (the one experiment path). Only
    for an ACCEPTED_FOR_EXPERIMENT proposal carrying a valid, strictly
    parsed hypothesis_condition; returns the new experiment memory_id, or
    None (nothing written) when the proposal has no testable condition.
    The experiment is tagged "ai_proposed" so the existing auto-promote
    pipeline evaluates it -- with human_approved=False, as always."""
    record = current_record(memory, proposal_id)
    if record is None or record["status"] != ACCEPTED_FOR_EXPERIMENT:
        raise ProposalTransitionError(f"{proposal_id} is not ACCEPTED_FOR_EXPERIMENT")
    parsed = parse_hypothesis_condition((record.get("content") or {}).get("hypothesis_condition"))
    if parsed is None:
        return None
    condition = parsed.to_dict()
    experiment_id = create_experiment(
        memory,
        Experiment(
            f"Improvement proposal {proposal_id}: {condition['metric']} on "
            f"{condition['setup_type']}/{condition['regime']} {condition['operator']} {condition['threshold']}",
            {"source": "ai_proposed", "hypothesis_condition": condition, "improvement_proposal_id": proposal_id},
            "v2",
        ),
        now,
    )
    _append(memory, proposal_id=proposal_id, status=EXPERIMENT_CREATED, now=now, actor="system",
            reason="experiment created for a human-accepted proposal",
            extra={"experiment_memory_id": experiment_id})
    return experiment_id


def pipeline_view(memory: Any, proposal_id: str) -> dict[str, Any]:
    """READ-ONLY: which pipeline milestones the deterministic promotion
    pipeline has recorded for this proposal's experiment. Writes nothing."""
    record = current_record(memory, proposal_id)
    experiment_id = (record or {}).get("experiment_memory_id")
    milestones: list[str] = []
    failed_by: str | None = None
    if experiment_id:
        for row in memory.recent(memory_type=PROMOTION_EVALUATION_MEMORY_TYPE, limit=_LOOKBACK):
            p = row.get("payload") or {}
            if p.get("source_experiment_memory_id") != experiment_id:
                continue
            structural = p.get("structural_evidence") or {}
            if structural.get("has_historical"):
                milestones.append(BACKTESTED)
            if structural.get("has_walk_forward"):
                milestones.append(WALK_FORWARD_VALIDATED)
            if (p.get("decision") or {}).get("promote") is True:
                milestones.append(PROMOTION_ELIGIBLE)
            if (p.get("outcome_evidence") or {}).get("passed") is False:
                failed_by = row.get("memory_id")
    return {
        "proposal_id": proposal_id,
        "experiment_memory_id": experiment_id,
        "pipeline_milestones": sorted(set(milestones)),
        "failed_promotion_evaluation_id": failed_by,
    }


def record_failed_experiment_if_failed(memory: MemoryStore, proposal_id: str, now: datetime) -> bool:
    """Appends FAILED_EXPERIMENT (permanent) when the deterministic pipeline
    has recorded an explicit failure for this proposal's experiment."""
    if current_status(memory, proposal_id) != EXPERIMENT_CREATED:
        return False
    view = pipeline_view(memory, proposal_id)
    if not view["failed_promotion_evaluation_id"]:
        return False
    _append(memory, proposal_id=proposal_id, status=FAILED_EXPERIMENT, now=now, actor="system",
            reason="deterministic promotion pipeline recorded outcome_evidence.passed == False",
            extra={"failed_promotion_evaluation_id": view["failed_promotion_evaluation_id"]})
    return True


def revise_failed_proposal(
    memory: MemoryStore, original_proposal_id: str, new_content: dict[str, Any],
    provenance: dict[str, Any], now: datetime,
) -> tuple[str, bool]:
    """A revision of a FAILED_EXPERIMENT is a NEW proposal linked to the
    original; the original stays FAILED_EXPERIMENT."""
    if current_status(memory, original_proposal_id) != FAILED_EXPERIMENT:
        raise ProposalTransitionError("only a FAILED_EXPERIMENT proposal can be revised this way")
    original = current_record(memory, original_proposal_id)
    if normalized_content(new_content) == original["content"]:
        raise ProposalTransitionError("a revision must change the hypothesis content")
    return submit_generated_proposal(memory, new_content, provenance, now, revises_proposal_id=original_proposal_id)


def all_proposals(memory: Any) -> list[dict[str, Any]]:
    """Latest record per proposal, ordered by proposal_id (deterministic)."""
    latest: dict[str, dict[str, Any]] = {}
    for r in memory.recent(memory_type=PROPOSAL_MEMORY_TYPE, limit=_LOOKBACK):
        p = r.get("payload") or {}
        pid = p.get("proposal_id")
        if pid and (pid not in latest or p["version"] > latest[pid]["version"]):
            latest[pid] = p
    return [latest[k] for k in sorted(latest)]
