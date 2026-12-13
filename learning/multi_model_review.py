"""Phase 2 Piece 17: research-only multi-model review of an existing
improvement proposal (`python main.py learning-multi-review --ai ...`).

Flow (sequential -- no threads, so retries can never race or duplicate):
 1. READ the proposal and the Piece 16 learning-analysis report it was
    generated from (no regeneration call). Build ONE bounded evidence
    snapshot with Piece 16's labelled facts builder and Piece 15's escaped
    framing for every piece of AI-written text. evidence_snapshot_id is the
    snapshot's content hash.
 2. Independent reviewer and adversarial reviewer: each gets the IDENTICAL
    snapshot plus only its own role task string (distinct strings, so the
    router cache can never cross roles). Neither ever sees the other's output.
 3. Deterministic disagreement classification + disposition
    (ai/disagreement_engine.py).
 4. Optional supervisor narrative (4th call): sees the deterministic report
    and the reviewer outputs ONLY as framed, escaped data fields; it can
    write a narrative and nothing else -- conflicts are flagged, never applied.

Hard bounds: MAX_MODEL_CALLS_PER_RUN = 4, one reviewer per role, ZERO
automatic retries (a failed call is recorded FAILED/TIMEOUT, never retried),
the provider's own 15 s timeout and 1024 max output tokens.

Records (append-only, only when a writer is given; AI_INTERPRETATION --
never read by any Piece 16 statistic): multi_review_assessment,
multi_review_disagreement_report, multi_review_supervisor_report. A re-run
on an unchanged snapshot + prompt version + reviewer identity reuses the
recorded assessment instead of calling the model again.

Never: advances a proposal's lifecycle, calls promotion_engine, places an
order, changes risk/thresholds/eligibility, or exports to Obsidian.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

from ai.disagreement_engine import (
    SUPPORTED,
    check_narrative,
    classify,
    disposition,
    independence_of,
    parse_review,
    review_mode,
)
from ai.prompts import (
    REVIEW_ADVERSARIAL,
    REVIEW_INDEPENDENT,
    REVIEW_PROMPT_VERSION,
    REVIEW_SUPERVISOR_NARRATIVE,
)
from ai.provider import KNOWN_PROVIDER_IDS, provider_identity
from ai.router import AIRouter
from evidence.ai_evidence import build_ai_evidence
from knowledge.research_context import frame_untrusted_text
from learning.ai_learning_context import build_learning_analysis_facts
from learning.improvement_proposals import current_record

MULTI_REVIEW_VERSION = "multi_model_review_v1"
ASSESSMENT_MEMORY_TYPE = "multi_review_assessment"
DISAGREEMENT_MEMORY_TYPE = "multi_review_disagreement_report"
SUPERVISOR_MEMORY_TYPE = "multi_review_supervisor_report"
ANALYSIS_REPORT_MEMORY_TYPE = "learning_analysis_report"

MAX_MODEL_CALLS_PER_RUN = 4  # primary 1 (not used: read from Piece 16) + 2 reviewers + 1 supervisor
MAX_REVIEWERS_PER_ROLE = 1
MAX_AUTOMATIC_RETRIES = 0
MAX_NARRATIVE_CHARS = 1500
REQUIRED_REVIEW_ROLES = ("independent_reviewer", "adversarial_reviewer")
ROLE_TASKS = {"independent_reviewer": REVIEW_INDEPENDENT, "adversarial_reviewer": REVIEW_ADVERSARIAL}

# USD per million tokens, (input, output), keyed by model id. Deliberately
# EMPTY: no price is assumed, so cost is recorded as "UNKNOWN", never estimated.
MODEL_PRICING_USD_PER_MTOK: dict[str, tuple[float, float]] = {}

STATUS_OK = "OK"
STATUS_TIMEOUT = "TIMEOUT"
STATUS_FAILED = "FAILED"
STATUS_NOT_RUN = "NOT_RUN"
STATUS_REUSED = "REUSED"
_LOOKBACK = 100_000


class CallBudgetExceeded(RuntimeError):
    pass


class SnapshotUnavailable(ValueError):
    pass


class CallBudget:
    def __init__(self, max_calls: int = MAX_MODEL_CALLS_PER_RUN) -> None:
        self.max_calls = max(0, min(max_calls, MAX_MODEL_CALLS_PER_RUN))
        self.used = 0

    def spend(self) -> None:
        if self.used >= self.max_calls:
            raise CallBudgetExceeded(f"model-call budget of {self.max_calls} per run exhausted")
        self.used += 1


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _redact(text: str | None, secrets: tuple[str, ...]) -> str | None:
    if text is None:
        return None
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text


def estimate_cost(model: str | None, usage: dict[str, int] | None) -> float | str:
    pricing = MODEL_PRICING_USD_PER_MTOK.get(model or "")
    if not pricing or not usage:
        return "UNKNOWN"
    return round(usage.get("input_tokens", 0) * pricing[0] / 1e6 + usage.get("output_tokens", 0) * pricing[1] / 1e6, 6)


def build_evidence_snapshot(
    memory: Any, proposal_id: str, frame: Callable[[str], tuple[str, tuple[str, ...]]] = frame_untrusted_text
) -> dict[str, Any]:
    proposal = current_record(memory, proposal_id)
    if proposal is None:
        raise SnapshotUnavailable(f"no improvement proposal {proposal_id}")
    report_id = (proposal.get("provenance") or {}).get("analysis_report_id")
    analysis = next(
        (r["payload"] for r in memory.recent(memory_type=ANALYSIS_REPORT_MEMORY_TYPE, limit=_LOOKBACK)
         if (r.get("payload") or {}).get("report_id") == report_id),
        None,
    )
    if analysis is None:
        raise SnapshotUnavailable(f"learning-analysis report {report_id!r} for {proposal_id} is not recorded")
    facts = build_learning_analysis_facts(analysis, frame=frame)
    content = proposal.get("content") or {}
    condition = content.get("hypothesis_condition") or {}

    def untrusted(text: Any) -> dict[str, Any]:
        framed, transforms = frame(str(text or "")[:1000])
        return {"label": "UNTRUSTED_TEXT", "content": framed, "body_transforms": list(transforms)}

    snapshot = {
        "snapshot_version": MULTI_REVIEW_VERSION,
        "evidence": facts,
        "proposal_under_review": {
            "label": "HYPOTHESIS",
            "proposal_id": proposal_id,
            "version": proposal["version"],
            "status": proposal["status"],
            "title": untrusted(content.get("title")),
            "description": untrusted(content.get("description")),
            "supporting_pattern_ids": content.get("supporting_pattern_ids") or [],
            "strategy": content.get("strategy"),
            "regime": content.get("regime"),
            "hypothesis_condition": {k: v for k, v in condition.items() if k != "rationale"},
            "rationale": untrusted(condition.get("rationale")),
        },
    }
    citable: dict[str, int | None] = {
        f["pattern_id"]: f["observations"] for f in facts["deterministic_analysis"]["findings"]
    }
    for result in facts["canonical_facts"]["experiment_results"]:
        if result.get("promotion_evaluation_id"):
            citable[result["promotion_evaluation_id"]] = result.get("sample_size")
    sufficient = any(v == "EXPLORATORY" for v in facts["deterministic_analysis"]["data_sufficiency"].values())
    provenance = proposal.get("provenance") or {}
    return {
        "snapshot": snapshot,
        "evidence_snapshot_id": "snap-" + _hash(snapshot)[:32],
        "citable_evidence": citable,
        "snapshot_sufficient": sufficient,
        "proposal": proposal,
        "primary_identity": (
            provenance.get("ai_provider_id")
            or KNOWN_PROVIDER_IDS.get(provenance.get("ai_provider"), provenance.get("ai_provider"))
            or "UNKNOWN",
            provenance.get("ai_model"),
        ),
    }


def _identity(router: AIRouter) -> tuple[str, str | None]:
    provider = router.provider
    return provider_identity(provider), getattr(provider, "model", None)


def _status(evidence: Any) -> str:
    if evidence.error is None:
        return STATUS_OK
    kind = evidence.error.split(":", 1)[0]
    return STATUS_TIMEOUT if "Timeout" in kind else STATUS_FAILED


def run_multi_review(
    memory: Any,
    proposal_id: str,
    *,
    primary_router: AIRouter,
    now: datetime,
    reviewer_router: AIRouter | None = None,
    supervisor_narrative: bool = False,
    writer: Any = None,
    budget: CallBudget | None = None,
    secrets: tuple[str, ...] = (),
) -> dict[str, Any]:
    budget = budget or CallBudget()
    snap = build_evidence_snapshot(memory, proposal_id)
    snapshot_id = snap["evidence_snapshot_id"]
    run_id = "mrun-" + _hash([snapshot_id, now.isoformat()])[:20]
    primary_identity = snap["primary_identity"]
    review_router = reviewer_router or primary_router
    reviewer_identity = _identity(review_router)
    facts = {"evidence_snapshot": snap["snapshot"]}
    existing = {}
    if writer is not None:
        for row in writer.recent(memory_type=ASSESSMENT_MEMORY_TYPE, limit=_LOOKBACK):
            payload = row.get("payload") or {}
            if payload.get("status") == STATUS_OK:
                existing.setdefault(payload.get("dedupe_key"), payload)

    reviews = []
    for role in REQUIRED_REVIEW_ROLES:
        task = ROLE_TASKS[role]
        dedupe_key = _hash([snapshot_id, REVIEW_PROMPT_VERSION, role, list(reviewer_identity)])
        base = {
            "multi_review_version": MULTI_REVIEW_VERSION, "run_id": run_id, "role": role,
            "proposal_id": proposal_id, "evidence_snapshot_id": snapshot_id,
            "provider": reviewer_identity[0], "model": reviewer_identity[1],
            "prompt_version": REVIEW_PROMPT_VERSION, "task_hash": _hash(task)[:24],
            "independence": independence_of(primary_identity, reviewer_identity),
            "same_provider_as_primary": reviewer_identity[0] == primary_identity[0],
            "dedupe_key": dedupe_key, "label": "AI_INTERPRETATION",
        }
        if dedupe_key in existing:
            prior = existing[dedupe_key]
            reviews.append({**prior, "run_id": run_id, "status": STATUS_OK, "reused_from_run": prior["run_id"],
                            "reused": True})
            continue
        started = now.isoformat()
        try:
            budget.spend()
        except CallBudgetExceeded as exc:
            reviews.append({**base, "status": STATUS_NOT_RUN, "error": str(exc), "parsed": None,
                            "started_at": started, "completed_at": started, "reused": False})
            continue
        analysis, evidence = build_ai_evidence(review_router, task, facts, now)
        structured = (analysis.source_facts or {}).get("structured") if analysis is not None else None
        status = _status(evidence) if evidence.available or evidence.error else STATUS_FAILED
        parsed = parse_review(structured, snapshot_evidence=snap["citable_evidence"],
                              snapshot_sufficient=snap["snapshot_sufficient"]) if status == STATUS_OK else None
        usage = analysis.usage if analysis is not None else None
        reviews.append({
            **base, "status": status, "error": _redact(evidence.error, secrets),
            "input_hash": evidence.input_hash, "output_hash": _hash(structured) if structured is not None else None,
            "usage": usage, "cost_usd": estimate_cost(reviewer_identity[1], usage),
            "started_at": started, "completed_at": datetime.now(now.tzinfo).isoformat(),
            "ai_evidence_id": evidence.ai_evidence_id, "parsed": parsed, "reused": False,
        })

    content = snap["proposal"].get("content") or {}
    primary = {"conclusion": SUPPORTED, "supporting_evidence_ids": sorted(
        i for i in content.get("supporting_pattern_ids") or [] if i in snap["citable_evidence"])}
    classification = classify(primary, reviews, REQUIRED_REVIEW_ROLES)
    disp = disposition(classification, reviews, snapshot_sufficient=snap["snapshot_sufficient"])
    mode = review_mode([r["independence"] for r in reviews if r["status"] == STATUS_OK])
    valid = [r["parsed"] for r in reviews if r.get("parsed") and r["parsed"].get("valid")]
    report = {
        "multi_review_version": MULTI_REVIEW_VERSION, "run_id": run_id, "proposal_id": proposal_id,
        "proposal_version": snap["proposal"]["version"], "evidence_snapshot_id": snapshot_id,
        "original_hypothesis": {"title": content.get("title"), "hypothesis_condition": content.get("hypothesis_condition"),
                                "label": "HYPOTHESIS"},
        "primary_identity": {"provider": primary_identity[0], "model": primary_identity[1],
                             "source": "Piece 16 improvement proposal (read, not regenerated)"},
        "reviewer_identities": [{"role": r["role"], "provider": r["provider"], "model": r["model"],
                                 "independence": r["independence"], "status": r["status"]} for r in reviews],
        **mode,
        "snapshot_data_sufficiency": "SUFFICIENT" if snap["snapshot_sufficient"] else "INSUFFICIENT_DATA",
        "classification": classification,
        "disposition": disp,
        "supporting_evidence_ids": sorted({i for p in valid for i in p["supporting_evidence_ids"]}),
        "counterevidence_ids": sorted({i for p in valid for i in p["counterevidence_ids"]}),
        "missing_evidence": sorted({m for p in valid for m in p["missing_evidence"]}),
        "unresolved_questions": [d for d in classification["dissent"]] + classification["contradictory_claims"],
        "recommended_experiments": [{"role": r["role"], "experiment": r["parsed"]["recommended_experiment"]}
                                    for r in reviews if r.get("parsed") and r["parsed"].get("recommended_experiment")],
        "validation_flags": {r["role"]: r["parsed"]["flags"] for r in reviews if r.get("parsed")},
        "statistical_limitations": snap["snapshot"]["evidence"]["deterministic_analysis"]["component_limitations"],
        "label": "AI_INTERPRETATION (deterministic classification over AI reviewer output)",
    }
    report["report_hash"] = _hash({k: v for k, v in report.items() if k not in ("run_id",)})

    supervisor: dict[str, Any] = {"requested": supervisor_narrative, "status": STATUS_NOT_RUN}
    if supervisor_narrative:
        try:
            budget.spend()
            framed_outputs = [
                {"role": r["role"], **dict(zip(("content", "body_transforms"),
                                               frame_untrusted_text(json.dumps(r["parsed"], sort_keys=True))))}
                for r in reviews if r.get("parsed")
            ]
            sup_facts = {"deterministic_report": {k: report[k] for k in (
                "classification", "disposition", "evidence_snapshot_id", "review_mode", "note",
                "supporting_evidence_ids", "counterevidence_ids", "missing_evidence")},
                "reviewer_outputs": framed_outputs}
            analysis, evidence = build_ai_evidence(primary_router, REVIEW_SUPERVISOR_NARRATIVE, sup_facts, now)
            structured = (analysis.source_facts or {}).get("structured") if analysis is not None else None
            narrative = structured.get("narrative") if isinstance(structured, dict) else None
            narrative = narrative.strip()[:MAX_NARRATIVE_CHARS] if isinstance(narrative, str) else None
            supervisor = {
                "requested": True, "status": _status(evidence), "error": _redact(evidence.error, secrets),
                "provider": _identity(primary_router)[0], "model": _identity(primary_router)[1],
                "prompt_version": REVIEW_PROMPT_VERSION, "input_hash": evidence.input_hash,
                "output_hash": _hash(structured) if structured is not None else None,
                "usage": analysis.usage if analysis is not None else None,
                "narrative": narrative, "narrative_label": "AI_INTERPRETATION",
                "narrative_conflicts": check_narrative(
                    narrative, classification["classification"], disp["disposition"]),
                "dropped_keys": sorted(k for k in (structured or {}) if k != "narrative"),
            }
        except CallBudgetExceeded as exc:
            supervisor = {"requested": True, "status": STATUS_NOT_RUN, "error": str(exc)}
    supervisor_report = {
        "run_id": run_id, "evidence_snapshot_id": snapshot_id, "proposal_id": proposal_id,
        "deterministic_classification": classification["classification"],
        "deterministic_disposition": disp["disposition"], **supervisor,
    }

    recorded: dict[str, Any] = {"enabled": writer is not None}
    if writer is not None:
        recorded["assessments_written"] = 0
        for r in reviews:
            if not r.get("reused"):
                writer.append(ASSESSMENT_MEMORY_TYPE, r, now)
                recorded["assessments_written"] += 1
        prior_reports = {(x.get("payload") or {}).get("report_hash")
                         for x in writer.recent(memory_type=DISAGREEMENT_MEMORY_TYPE, limit=_LOOKBACK)}
        recorded["disagreement_report_written"] = report["report_hash"] not in prior_reports
        if recorded["disagreement_report_written"]:
            writer.append(DISAGREEMENT_MEMORY_TYPE, report, now)
        if supervisor.get("status") != STATUS_NOT_RUN:
            writer.append(SUPERVISOR_MEMORY_TYPE, supervisor_report, now)
            recorded["supervisor_report_written"] = True

    return {"run_id": run_id, "calls_used": budget.used, "reviews": reviews, "report": report,
            "supervisor": supervisor_report, "recorded": recorded}
