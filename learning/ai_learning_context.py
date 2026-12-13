"""Phase 2 Piece 5, Requirement 6: the first bounded AI-learning context
interface for the real Anthropic provider.

Reuses the existing ai/router.py::AIRouter / ai/provider.py::
AnthropicProvider / ai/schemas.py::AIAnalysis machinery completely
unmodified -- only a new prompt (ai/prompts.py::AI_LEARNING_CONTEXT_
ANALYSIS) and a new, bounded fact payload. The AI never grades anything
here: every statistic and every per-trade evaluation_result in the
supplied facts was already computed deterministically (learning/
learning_aggregation.py, learning/prediction_review.py) before this
call -- the AI only writes a narrative synthesis over already-true,
already-graded numbers.

Bounded, not arbitrary raw history: recent_learning_events is capped at
MAX_RECENT_LEARNING_EVENTS real records, not the full unbounded
"learning_event" history -- a real, fixed limit, so the size of the
real context sent to the AI does not grow without bound as more trades
close.

Advisory only, by construction: this module has no write path of any
kind into Settings, SignalEngine, RiskAgent, TradeBuilderAgent,
ExecutionAgent, or promotion_engine -- it returns an AIAnalysis (a plain,
read-only dataclass) and nothing calls it automatically from the live
trading path; it exists to be invoked deliberately (a CLI command, a
notebook, a human review), the same way learning/ai_learning_context.py
::analyze_learning_context's caller chooses to.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from ai.prompts import AI_LEARNING_CONTEXT_ANALYSIS, LEARNING_ANALYSIS_PROPOSALS
from ai.router import AIRouter
from ai.schemas import AIAnalysis
from evidence.ai_evidence import AIEvidence, build_ai_evidence
from learning.hypothesis import ALLOWED_REGIMES, ALLOWED_SETUP_TYPES, parse_hypothesis_condition
from learning.learning_aggregation import aggregate_all_learning_evidence
from learning.memory import MemoryStore

MAX_RECENT_LEARNING_EVENTS = 20


def build_bounded_ai_learning_context(memory: MemoryStore) -> dict[str, Any]:
    """Pure, deterministic assembly -- no AI call here. Real, structured
    statistics (learning/learning_aggregation.py, already grouped/
    averaged) plus a real, bounded sample of the most recent individual
    learning events, never the full unbounded history."""
    aggregates = aggregate_all_learning_evidence(memory)
    recent_events = [
        e["payload"] for e in memory.recent(memory_type="learning_event", limit=MAX_RECENT_LEARNING_EVENTS)
    ]
    return {
        "aggregated_statistics": [a.to_dict() for a in aggregates],
        "recent_learning_events": recent_events,
        "recent_learning_events_count": len(recent_events),
        "recent_learning_events_bound": MAX_RECENT_LEARNING_EVENTS,
    }


def analyze_learning_context(ai_router: AIRouter, memory: MemoryStore) -> AIAnalysis:
    """The one real AI call this module makes -- advisory only. Returns
    whatever ai_router.analyze() returns (UnavailableProvider's honest
    "not configured" analysis when no real AI is wired, exactly like
    every other real AI call site in this codebase); never raises past
    this point for a normal AI failure, since ai_router.analyze() already
    validates its own result."""
    facts = build_bounded_ai_learning_context(memory)
    return ai_router.analyze(AI_LEARNING_CONTEXT_ANALYSIS, facts)


# ---------------------------------------------------------------------
# Phase 2 Piece 16: the bounded learning-analysis Claude call.
#
# At most ONE call per `learning-analysis` run, never in the trade-close
# path. Facts are labelled sections; every number in them comes from
# deterministic code (learning/calibration.py, learning/pattern_discovery.py,
# learning/learning_evidence.py). Earlier AI text (hypothesis rationale,
# proposal titles) is UNTRUSTED_TEXT, framed with Piece 15's escaped
# delimiters -- the framing function is INJECTED by the caller
# (learning/learning_analysis.py passes knowledge.research_context.
# frame_untrusted_text), so this module never imports the knowledge layer
# (Piece 15 invariant: this call site receives no knowledge context). The
# response goes through a strict allow-list parser: unknown
# keys dropped, strings bounded, enums validated, pattern ids checked
# against the real analysis. Numbers in Claude's free text are flagged
# AI_INTERPRETATION and never stored as measured results.
# ---------------------------------------------------------------------

LEARNING_CONTEXT_VERSION = "learning_analysis_context_v1"
MAX_FINDINGS_IN_CONTEXT = 20
MAX_HYPOTHESES_IN_CONTEXT = 10
MAX_PRIOR_PROPOSALS_IN_CONTEXT = 10
MAX_EXPERIMENT_RESULTS_IN_CONTEXT = 20
MAX_UNTRUSTED_ITEM_CHARS = 400

MAX_PROPOSALS = 3
QUESTION_KEYS = (
    "reliable_patterns", "poor_calibration", "strategy_weaknesses", "regime_errors", "failed_hypotheses",
    "failure_explanations", "investigate_next", "experiment_worthy", "disconfirming_evidence",
)
MAX_ANSWER_CHARS = 600
PROPOSAL_TEXT_LIMITS = {
    "title": 120, "description": 1000, "counterevidence": 600, "limitations": 600,
    "expected_improvement": 400, "proposed_experiment": 600, "success_criteria": 400, "failure_criteria": 400,
}
CONFIDENCE_LEVELS = ("LOW", "MEDIUM", "HIGH")
_DIGIT = re.compile(r"\d")

LABEL_CANONICAL_FACT = "CANONICAL_FACT"
LABEL_DETERMINISTIC_ANALYSIS = "DETERMINISTIC_ANALYSIS"
LABEL_AI_INTERPRETATION = "AI_INTERPRETATION"
LABEL_HYPOTHESIS = "HYPOTHESIS"
LABEL_UNTRUSTED_TEXT = "UNTRUSTED_TEXT"


UntrustedFramer = Callable[[str], tuple[str, tuple[str, ...]]]


def _untrusted(text: Any, frame: UntrustedFramer) -> dict[str, Any]:
    framed, transforms = frame(str(text or "")[:MAX_UNTRUSTED_ITEM_CHARS])
    return {"label": LABEL_UNTRUSTED_TEXT, "content": framed, "body_transforms": list(transforms)}


def _compact_finding(f: dict[str, Any]) -> dict[str, Any]:
    r, c = f["result"], f["counterevidence"]
    return {
        "pattern_id": f["pattern_id"], "evidence_class": f["evidence_class"], "slice": f["slice"],
        "observations": r["observations"], "independent_units": r["independent_units"],
        "correct": r["correct"], "incorrect": r["incorrect"], "unresolved": r["unresolved"],
        "observed_hit_rate": r["observed_hit_rate"], "wilson_95": r["wilson_95"], "strength": r["strength"],
        "counterevidence": {"observations": c["observations"], "correct": c["correct"],
                            "observed_hit_rate": c["observed_hit_rate"], "strength": c["strength"]},
    }


def build_learning_analysis_facts(analysis: dict[str, Any], *, frame: UntrustedFramer) -> dict[str, Any]:
    """Bounded, labelled facts from a deterministic learning_analysis
    report (learning/learning_analysis.py). Deterministic ordering and
    truncation; the facts carry their own content-derived context_id."""
    patterns = analysis.get("patterns") or {}
    findings = [
        f for cls in sorted(patterns.get("evidence_classes", {}))
        for f in patterns["evidence_classes"][cls]["findings"]
    ]
    findings.sort(key=lambda f: (f["evidence_class"], -f["result"]["independent_units"], f["pattern_id"]))
    facts = {
        "context_version": LEARNING_CONTEXT_VERSION,
        "canonical_facts": {
            "label": LABEL_CANONICAL_FACT,
            "real_closed_trades": analysis.get("real_closed_trades", 0),
            "trade_evaluations_by_evidence_class": analysis.get("trade_evaluations_by_class", {}),
            "experiment_results": (analysis.get("experiment_results") or [])[:MAX_EXPERIMENT_RESULTS_IN_CONTEXT],
        },
        "deterministic_analysis": {
            "label": LABEL_DETERMINISTIC_ANALYSIS,
            "data_sufficiency": analysis.get("data_sufficiency", {}),
            "calibration": analysis.get("calibration", {}),
            "findings": [_compact_finding(f) for f in findings[:MAX_FINDINGS_IN_CONTEXT]],
            "findings_total": len(findings),
            "component_limitations": analysis.get("component_limitations", []),
        },
        "hypotheses": {
            "label": LABEL_HYPOTHESIS,
            "note": "earlier AI-proposed hypotheses; not validated strategies",
            "items": [
                {"experiment_id": h.get("experiment_id"),
                 "condition": {k: v for k, v in (h.get("condition") or {}).items() if k != "rationale"},
                 "rationale": _untrusted((h.get("condition") or {}).get("rationale"), frame)}
                for h in (analysis.get("prior_hypotheses") or [])[:MAX_HYPOTHESES_IN_CONTEXT]
            ],
        },
        "ai_interpretations": {
            "label": LABEL_AI_INTERPRETATION,
            "note": "earlier AI proposals and their human/pipeline status; text is not evidence",
            "items": [
                {"proposal_id": p.get("proposal_id"), "status": p.get("status"),
                 "title": _untrusted((p.get("content") or {}).get("title"), frame)}
                for p in (analysis.get("prior_proposals") or [])[:MAX_PRIOR_PROPOSALS_IN_CONTEXT]
            ],
        },
    }
    facts["context_id"] = "lctx-" + hashlib.sha256(
        json.dumps(facts, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:32]
    return facts


def _bounded_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:limit]


def parse_learning_response(
    structured: Any, *, known_pattern_ids: set[str], data_sufficient: bool
) -> dict[str, Any]:
    """Strict allow-list parser. Never raises; anything malformed is dropped."""
    out: dict[str, Any] = {"answers": {}, "proposals": [], "dropped_keys": [], "unsupported_numeric_claims": []}
    if not isinstance(structured, dict):
        return out
    out["dropped_keys"] = sorted(k for k in structured if k not in ("answers", "proposals"))
    answers = structured.get("answers")
    if isinstance(answers, dict):
        for key in QUESTION_KEYS:
            text = _bounded_text(answers.get(key), MAX_ANSWER_CHARS)
            if text:
                out["answers"][key] = {"label": LABEL_AI_INTERPRETATION, "text": text}
                if _DIGIT.search(text):
                    out["unsupported_numeric_claims"].append(f"answers.{key}")
        out["dropped_keys"] += sorted(f"answers.{k}" for k in answers if k not in QUESTION_KEYS)
    proposals = structured.get("proposals")
    if isinstance(proposals, list):
        for index, raw in enumerate(proposals[:MAX_PROPOSALS]):
            if not isinstance(raw, dict):
                continue
            title = _bounded_text(raw.get("title"), PROPOSAL_TEXT_LIMITS["title"])
            if not title:
                continue
            proposal: dict[str, Any] = {}
            for field, limit in PROPOSAL_TEXT_LIMITS.items():
                proposal[field] = _bounded_text(raw.get(field), limit)
                if proposal[field] and _DIGIT.search(proposal[field]):
                    out["unsupported_numeric_claims"].append(f"proposals[{index}].{field}")
            ids = raw.get("supporting_pattern_ids")
            proposal["supporting_pattern_ids"] = sorted(
                {i for i in ids if isinstance(i, str) and i in known_pattern_ids}
            ) if isinstance(ids, list) else []
            proposal["strategy"] = raw.get("strategy") if raw.get("strategy") in ALLOWED_SETUP_TYPES else None
            proposal["regime"] = raw.get("regime") if raw.get("regime") in ALLOWED_REGIMES else None
            level = raw.get("confidence_level")
            level = level if level in CONFIDENCE_LEVELS else "LOW"
            proposal["confidence_capped"] = not data_sufficient and level != "LOW"
            proposal["confidence_level"] = level if data_sufficient else "LOW"
            condition = parse_hypothesis_condition(raw.get("hypothesis_condition"))
            proposal["hypothesis_condition"] = condition.to_dict() if condition else None
            proposal["label"] = LABEL_AI_INTERPRETATION
            out["dropped_keys"] += sorted(
                f"proposals[{index}].{k}" for k in raw
                if k not in (*PROPOSAL_TEXT_LIMITS, "supporting_pattern_ids", "strategy", "regime",
                             "confidence_level", "hypothesis_condition")
            )
            out["proposals"].append(proposal)
    return out


def run_learning_ai_analysis(
    router: AIRouter, facts: dict[str, Any], now: datetime
) -> tuple[AIAnalysis | None, AIEvidence]:
    """Exactly one router call, recorded as AI evidence with a reference
    to the learning context (never the facts themselves)."""
    reference = {
        "status": "POPULATED",
        "kind": "learning_analysis",
        "context_id": facts.get("context_id"),
        "context_builder_version": LEARNING_CONTEXT_VERSION,
        "findings_in_context": len(facts.get("deterministic_analysis", {}).get("findings", [])),
    }
    return build_ai_evidence(router, LEARNING_ANALYSIS_PROPOSALS, facts, now, knowledge_context=reference)
