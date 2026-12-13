"""Phase 2 Piece 17: deterministic disagreement engine for research-only
multi-model review.

Everything here is pure, rule-based code over VALIDATED structured fields.
No LLM decides the agreement classification or the research disposition,
and no confidence value is ever averaged, combined, or used to override
anything -- confidences are only shown side by side, labelled
AI_INTERPRETATION.

Independence (deterministic, from (provider, model) pairs): a reviewer is
INDEPENDENT only when its pair differs from the primary's; the same pair is
NON_INDEPENDENT_SAME_MODEL. With no secondary provider configured, every
review is a role-differentiated single-model review, and agreement between
same-model reviewers is never presented as corroboration.

Classification rules, applied in this order (first match wins):
 1. no valid reviewer assessment                     -> REVIEW_UNAVAILABLE
 2. fewer valid assessments than required roles      -> INSUFFICIENT_REVIEW
 3. an evidence id cited as SUPPORTING by one assessment and as
    COUNTEREVIDENCE by another (primary included)    -> CONTRADICTORY_EVIDENCE
 4. both SUPPORTED and NOT_SUPPORTED conclusions present (primary counts as
    SUPPORTED: it proposed the hypothesis)            -> MATERIAL_DISAGREEMENT
 5. every reviewer: same conclusion as the primary, same evidence
    sufficiency, same supporting-id set               -> FULL_AGREEMENT
 6. otherwise                                         -> PARTIAL_AGREEMENT

Disposition rules (advisory research records only -- never promotion,
never a proposal-lifecycle transition):
 - REVIEW_UNAVAILABLE classification   -> REVIEW_UNAVAILABLE
 - INSUFFICIENT_REVIEW                 -> REVIEW_INCOMPLETE
 - every reviewer NOT_SUPPORTED        -> REJECT_RESEARCH_PROPOSAL
 - CONTRADICTORY_EVIDENCE              -> REVISE_HYPOTHESIS
 - a reviewer recommended an experiment -> ACCEPT_FOR_FURTHER_RESEARCH
   (disagreement carried forward verbatim, for the experiment to test)
 - otherwise                           -> REQUIRES_MORE_EVIDENCE
 - snapshot INSUFFICIENT_DATA caps ACCEPT_FOR_FURTHER_RESEARCH at
   REQUIRES_MORE_EVIDENCE.
"""

from __future__ import annotations

import re
from typing import Any

SUPPORTED = "SUPPORTED"
NOT_SUPPORTED = "NOT_SUPPORTED"
INCONCLUSIVE = "INCONCLUSIVE"
CONCLUSIONS = (SUPPORTED, NOT_SUPPORTED, INCONCLUSIVE)
SUFFICIENT = "SUFFICIENT"
INSUFFICIENT = "INSUFFICIENT"
CONFIDENCE_LEVELS = ("LOW", "MEDIUM", "HIGH")

FULL_AGREEMENT = "FULL_AGREEMENT"
PARTIAL_AGREEMENT = "PARTIAL_AGREEMENT"
MATERIAL_DISAGREEMENT = "MATERIAL_DISAGREEMENT"
CONTRADICTORY_EVIDENCE = "CONTRADICTORY_EVIDENCE"
INSUFFICIENT_REVIEW = "INSUFFICIENT_REVIEW"
REVIEW_UNAVAILABLE = "REVIEW_UNAVAILABLE"
CLASSIFICATIONS = (FULL_AGREEMENT, PARTIAL_AGREEMENT, MATERIAL_DISAGREEMENT, CONTRADICTORY_EVIDENCE,
                   INSUFFICIENT_REVIEW, REVIEW_UNAVAILABLE)

ACCEPT_FOR_FURTHER_RESEARCH = "ACCEPT_FOR_FURTHER_RESEARCH"
REQUIRES_MORE_EVIDENCE = "REQUIRES_MORE_EVIDENCE"
REVISE_HYPOTHESIS = "REVISE_HYPOTHESIS"
REJECT_RESEARCH_PROPOSAL = "REJECT_RESEARCH_PROPOSAL"
REVIEW_INCOMPLETE = "REVIEW_INCOMPLETE"
DISPOSITION_REVIEW_UNAVAILABLE = "REVIEW_UNAVAILABLE"
DISPOSITIONS = (ACCEPT_FOR_FURTHER_RESEARCH, REQUIRES_MORE_EVIDENCE, REVISE_HYPOTHESIS, REJECT_RESEARCH_PROPOSAL,
                REVIEW_INCOMPLETE, DISPOSITION_REVIEW_UNAVAILABLE)

INDEPENDENT = "INDEPENDENT"
NON_INDEPENDENT_SAME_MODEL = "NON_INDEPENDENT_SAME_MODEL"
INDEPENDENCE_UNAVAILABLE = "UNAVAILABLE"
ROLE_DIFFERENTIATED_SINGLE_MODEL_REVIEW = "ROLE_DIFFERENTIATED_SINGLE_MODEL_REVIEW"
MULTI_MODEL_REVIEW = "MULTI_MODEL_REVIEW"
SAME_MODEL_NOTE = (
    "Reviewers share the primary's provider and model: this is a role-differentiated single-model review. "
    "Agreement between them is NOT independent corroboration."
)

MAX_LIST_ITEMS = 8
MAX_ITEM_CHARS = 200
MAX_EXPERIMENT_CHARS = 600
LIST_FIELDS = ("risks", "missing_evidence", "alternative_explanations", "failure_conditions", "data_leakage_concerns")
ALLOWED_KEYS = frozenset({"conclusion", "evidence_sufficiency", "supporting_evidence_ids", "counterevidence_ids",
                          "cited_counts", "recommended_experiment", "confidence", *LIST_FIELDS})
_DIGIT = re.compile(r"\d")


def independence_of(primary: tuple[str | None, str | None], reviewer: tuple[str | None, str | None] | None) -> str:
    if reviewer is None or not reviewer[0]:
        return INDEPENDENCE_UNAVAILABLE
    return NON_INDEPENDENT_SAME_MODEL if tuple(reviewer) == tuple(primary) else INDEPENDENT


def _text(value: Any, limit: int) -> str | None:
    return value.strip()[:limit] if isinstance(value, str) and value.strip() else None


def parse_review(
    structured: Any, *, snapshot_evidence: dict[str, int | None], snapshot_sufficient: bool
) -> dict[str, Any]:
    """Strict allow-list parse. `snapshot_evidence` maps every citable id in
    the evidence snapshot to its deterministic observation count (None when
    the id has no count). Never raises."""
    out: dict[str, Any] = {
        "valid": False, "conclusion": None, "evidence_sufficiency": INSUFFICIENT,
        "supporting_evidence_ids": [], "counterevidence_ids": [], "cited_counts": {},
        "recommended_experiment": None, "confidence": "LOW", **{f: [] for f in LIST_FIELDS},
        "flags": {"dropped_keys": [], "unknown_evidence_ids": [], "count_mismatches": [],
                  "unsupported_numeric_claims": [], "sufficiency_overridden": False, "confidence_capped": False},
        "label": "AI_INTERPRETATION",
    }
    if not isinstance(structured, dict):
        return out
    flags = out["flags"]
    flags["dropped_keys"] = sorted(str(k) for k in structured if k not in ALLOWED_KEYS)
    if structured.get("conclusion") in CONCLUSIONS:
        out["conclusion"] = structured["conclusion"]
        out["valid"] = True
    sufficiency = structured.get("evidence_sufficiency")
    sufficiency = sufficiency if sufficiency in (SUFFICIENT, INSUFFICIENT) else INSUFFICIENT
    if sufficiency == SUFFICIENT and not snapshot_sufficient:
        sufficiency, flags["sufficiency_overridden"] = INSUFFICIENT, True
    out["evidence_sufficiency"] = sufficiency
    for field in ("supporting_evidence_ids", "counterevidence_ids"):
        raw = structured.get(field)
        ids = [i for i in raw if isinstance(i, str)] if isinstance(raw, list) else []
        out[field] = sorted({i for i in ids if i in snapshot_evidence})
        flags["unknown_evidence_ids"] += sorted({i for i in ids if i not in snapshot_evidence})
    counts = structured.get("cited_counts")
    if isinstance(counts, dict):
        for evidence_id, value in counts.items():
            truth = snapshot_evidence.get(evidence_id) if evidence_id in snapshot_evidence else None
            if evidence_id not in snapshot_evidence:
                flags["unknown_evidence_ids"].append(str(evidence_id))
            elif truth is None or value != truth or isinstance(value, bool):
                flags["count_mismatches"].append({"evidence_id": evidence_id, "claimed": value, "snapshot": truth})
            else:
                out["cited_counts"][evidence_id] = truth  # deterministic value, checked
    flags["unknown_evidence_ids"] = sorted(set(flags["unknown_evidence_ids"]))
    for field in LIST_FIELDS:
        raw = structured.get(field)
        items = [_text(i, MAX_ITEM_CHARS) for i in raw[:MAX_LIST_ITEMS]] if isinstance(raw, list) else []
        out[field] = [i for i in items if i]
        flags["unsupported_numeric_claims"] += [f"{field}[{n}]" for n, i in enumerate(out[field]) if _DIGIT.search(i)]
    out["recommended_experiment"] = _text(structured.get("recommended_experiment"), MAX_EXPERIMENT_CHARS)
    if out["recommended_experiment"] and _DIGIT.search(out["recommended_experiment"]):
        flags["unsupported_numeric_claims"].append("recommended_experiment")
    confidence = structured.get("confidence")
    confidence = confidence if confidence in CONFIDENCE_LEVELS else "LOW"
    if not snapshot_sufficient and confidence != "LOW":
        confidence, flags["confidence_capped"] = "LOW", True
    out["confidence"] = confidence
    return out


def classify(primary: dict[str, Any], reviews: list[dict[str, Any]], required_roles: tuple[str, ...]) -> dict[str, Any]:
    """`primary`: {"conclusion": SUPPORTED, "supporting_evidence_ids": [...]}
    `reviews`: [{"role", "status", "parsed"}]. Returns the classification
    plus every contradiction and dissent, verbatim."""
    valid = [r for r in reviews if r.get("status") == "OK" and (r.get("parsed") or {}).get("valid")]
    missing = sorted(set(required_roles) - {r["role"] for r in valid})
    assessments = [("primary", primary)] + [(r["role"], r["parsed"]) for r in valid]
    contradictions = []
    for role_a, a in assessments:
        for role_b, b in assessments:
            if role_a == role_b:
                continue
            for evidence_id in sorted(set(a.get("supporting_evidence_ids", [])) & set(b.get("counterevidence_ids", []))):
                contradictions.append({"evidence_id": evidence_id, "supported_by": role_a, "contradicted_by": role_b})
    dissent = [
        {"role": role, "conclusion": p["conclusion"], "counterevidence_ids": p.get("counterevidence_ids", []),
         "risks": p.get("risks", []), "failure_conditions": p.get("failure_conditions", []),
         "missing_evidence": p.get("missing_evidence", [])}
        for role, p in assessments[1:] if p["conclusion"] != primary.get("conclusion")
    ]
    conclusions = {p["conclusion"] for _, p in assessments}
    if not valid:
        classification, rule = REVIEW_UNAVAILABLE, "1:no valid reviewer assessment"
    elif missing:
        classification, rule = INSUFFICIENT_REVIEW, f"2:missing roles {missing}"
    elif contradictions:
        classification, rule = CONTRADICTORY_EVIDENCE, "3:an evidence id is cited both for and against"
    elif {SUPPORTED, NOT_SUPPORTED} <= conclusions:
        classification, rule = MATERIAL_DISAGREEMENT, "4:SUPPORTED and NOT_SUPPORTED both concluded"
    elif (
        conclusions == {primary.get("conclusion")}
        and len({p["evidence_sufficiency"] for _, p in assessments[1:]}) == 1
        and len({tuple(p["supporting_evidence_ids"]) for _, p in assessments[1:]}) == 1
    ):
        classification, rule = FULL_AGREEMENT, "5:same conclusion, sufficiency and supporting ids"
    else:
        classification, rule = PARTIAL_AGREEMENT, "6:otherwise"
    return {
        "classification": classification,
        "rule": rule,
        "missing_roles": missing,
        "contradictory_claims": contradictions,
        "dissent": dissent,
        "conclusions": {role: p["conclusion"] for role, p in assessments},
        "confidences_ai_interpretation": {r["role"]: r["parsed"]["confidence"] for r in valid},
    }


def disposition(
    classification: dict[str, Any], reviews: list[dict[str, Any]], *, snapshot_sufficient: bool
) -> dict[str, Any]:
    label = classification["classification"]
    valid = [r["parsed"] for r in reviews if r.get("status") == "OK" and (r.get("parsed") or {}).get("valid")]
    if label == REVIEW_UNAVAILABLE:
        result, rule = DISPOSITION_REVIEW_UNAVAILABLE, "no reviewer completed"
    elif label == INSUFFICIENT_REVIEW:
        result, rule = REVIEW_INCOMPLETE, "a required reviewer is missing or failed"
    elif all(p["conclusion"] == NOT_SUPPORTED for p in valid):
        result, rule = REJECT_RESEARCH_PROPOSAL, "every reviewer concluded NOT_SUPPORTED"
    elif label == CONTRADICTORY_EVIDENCE:
        result, rule = REVISE_HYPOTHESIS, "the same evidence is cited both for and against"
    elif any(p.get("recommended_experiment") for p in valid):
        result, rule = ACCEPT_FOR_FURTHER_RESEARCH, "a reviewer designed an experiment; disagreement carried forward"
    else:
        result, rule = REQUIRES_MORE_EVIDENCE, "no experiment designed"
    capped = False
    if not snapshot_sufficient and result == ACCEPT_FOR_FURTHER_RESEARCH:
        result, capped = REQUIRES_MORE_EVIDENCE, True
    return {"disposition": result, "rule": rule, "capped_by_insufficient_data": capped,
            "note": "Advisory research disposition only: never promotion approval, never a proposal status change."}


def review_mode(independence_labels: list[str]) -> dict[str, Any]:
    available = [x for x in independence_labels if x != INDEPENDENCE_UNAVAILABLE]
    if available and all(x == INDEPENDENT for x in available):
        return {"review_mode": MULTI_MODEL_REVIEW, "note": None}
    return {"review_mode": ROLE_DIFFERENTIATED_SINGLE_MODEL_REVIEW, "note": SAME_MODEL_NOTE}


_AGREEMENT_WORDS = re.compile(r"\b(full agreement|consensus|unanimous|all reviewers agree)\b", re.IGNORECASE)


def check_narrative(narrative: str | None, classification: str, disposition_label: str) -> list[str]:
    """Flags narrative text that contradicts the deterministic report. The
    narrative never changes the report; these flags just record the conflict."""
    if not narrative:
        return []
    flags = []
    for label in CLASSIFICATIONS:
        if label != classification and label in narrative:
            flags.append(f"mentions classification {label} (deterministic: {classification})")
    for label in DISPOSITIONS:
        if label != disposition_label and label in narrative:
            flags.append(f"mentions disposition {label} (deterministic: {disposition_label})")
    if classification != FULL_AGREEMENT and _AGREEMENT_WORDS.search(narrative):
        flags.append(f"claims agreement/consensus (deterministic: {classification})")
    if _DIGIT.search(narrative):
        flags.append("contains numbers (AI_INTERPRETATION, unverified)")
    return flags
