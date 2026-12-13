"""Phase 2 Piece 17: ai/disagreement_engine.py -- deterministic parsing,
independence, classification and disposition. Pure fixtures."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from ai import disagreement_engine as de
from tests._network_guard import block_real_network  # noqa: F401 - autouse guard

SNAPSHOT = {"pat-a": 12, "pat-b": 30, "exp-1": None}
ROLES = ("independent_reviewer", "adversarial_reviewer")


def _parsed(conclusion, supporting=(), counter=(), sufficiency="INSUFFICIENT", experiment=None, sufficient=True):
    return de.parse_review({"conclusion": conclusion, "supporting_evidence_ids": list(supporting),
                            "counterevidence_ids": list(counter), "evidence_sufficiency": sufficiency,
                            "recommended_experiment": experiment},
                           snapshot_evidence=SNAPSHOT, snapshot_sufficient=sufficient)


def _review(role, parsed, status="OK"):
    return {"role": role, "status": status, "parsed": parsed}


PRIMARY = {"conclusion": de.SUPPORTED, "supporting_evidence_ids": ["pat-a"]}


def test_parser_drops_unknown_keys_ids_and_rejects_count_mismatches():
    parsed = de.parse_review({
        "conclusion": "SUPPORTED", "supporting_evidence_ids": ["pat-a", "pat-fabricated"],
        "cited_counts": {"pat-a": 12, "pat-b": 400, "pat-ghost": 5}, "action": "BUY", "promote": True,
        "risks": ["95% accuracy over 400 trades"], "confidence": "HIGH", "evidence_sufficiency": "SUFFICIENT",
    }, snapshot_evidence=SNAPSHOT, snapshot_sufficient=False)
    assert parsed["valid"] and parsed["supporting_evidence_ids"] == ["pat-a"]
    assert parsed["flags"]["unknown_evidence_ids"] == ["pat-fabricated", "pat-ghost"]
    assert parsed["cited_counts"] == {"pat-a": 12}
    assert parsed["flags"]["count_mismatches"] == [{"evidence_id": "pat-b", "claimed": 400, "snapshot": 30}]
    assert parsed["flags"]["dropped_keys"] == ["action", "promote"]
    assert parsed["flags"]["unsupported_numeric_claims"] == ["risks[0]"]
    assert parsed["confidence"] == "LOW" and parsed["flags"]["confidence_capped"]
    assert parsed["evidence_sufficiency"] == "INSUFFICIENT" and parsed["flags"]["sufficiency_overridden"]


def test_invalid_or_missing_conclusion_is_not_a_valid_assessment():
    assert not de.parse_review({"conclusion": "PROBABLY"}, snapshot_evidence=SNAPSHOT, snapshot_sufficient=True)["valid"]
    assert not de.parse_review("not a dict", snapshot_evidence=SNAPSHOT, snapshot_sufficient=True)["valid"]


def test_independence_is_computed_from_provider_model_pairs():
    primary = ("AnthropicProvider", "claude-haiku-4-5-20251001")
    assert de.independence_of(primary, primary) == de.NON_INDEPENDENT_SAME_MODEL
    assert de.independence_of(primary, ("AnthropicProvider", "claude-sonnet-x")) == de.INDEPENDENT
    assert de.independence_of(primary, None) == de.INDEPENDENCE_UNAVAILABLE
    assert de.review_mode([de.NON_INDEPENDENT_SAME_MODEL] * 2)["review_mode"] == de.ROLE_DIFFERENTIATED_SINGLE_MODEL_REVIEW
    assert de.review_mode([de.INDEPENDENT, de.NON_INDEPENDENT_SAME_MODEL])["note"] == de.SAME_MODEL_NOTE
    assert de.review_mode([de.INDEPENDENT, de.INDEPENDENT])["review_mode"] == de.MULTI_MODEL_REVIEW


@pytest.mark.parametrize("reviews, expected", [
    ([], de.REVIEW_UNAVAILABLE),
    ([_review("independent_reviewer", _parsed("SUPPORTED", ["pat-a"]))], de.INSUFFICIENT_REVIEW),
    ([_review("independent_reviewer", _parsed("SUPPORTED", ["pat-a"])),
      _review("adversarial_reviewer", _parsed("SUPPORTED", [], ["pat-a"]))], de.CONTRADICTORY_EVIDENCE),
    ([_review("independent_reviewer", _parsed("SUPPORTED", ["pat-a"])),
      _review("adversarial_reviewer", _parsed("NOT_SUPPORTED", [], ["pat-b"]))], de.MATERIAL_DISAGREEMENT),
    ([_review("independent_reviewer", _parsed("SUPPORTED", ["pat-a"])),
      _review("adversarial_reviewer", _parsed("SUPPORTED", ["pat-a"]))], de.FULL_AGREEMENT),
    ([_review("independent_reviewer", _parsed("SUPPORTED", ["pat-a"])),
      _review("adversarial_reviewer", _parsed("INCONCLUSIVE", ["pat-b"]))], de.PARTIAL_AGREEMENT),
    ([_review("independent_reviewer", _parsed("SUPPORTED", ["pat-a"])),
      _review("adversarial_reviewer", None, status="FAILED")], de.INSUFFICIENT_REVIEW),
])
def test_classification_rules(reviews, expected):
    assert de.classify(PRIMARY, reviews, ROLES)["classification"] == expected


def test_material_disagreement_and_contradictions_are_preserved_verbatim():
    reviews = [_review("independent_reviewer", _parsed("SUPPORTED", ["pat-a"])),
               _review("adversarial_reviewer", de.parse_review(
                   {"conclusion": "NOT_SUPPORTED", "counterevidence_ids": ["pat-a"],
                    "risks": ["regime shift breaks the setup"], "failure_conditions": ["thin sample"]},
                   snapshot_evidence=SNAPSHOT, snapshot_sufficient=True))]
    result = de.classify(PRIMARY, reviews, ROLES)
    assert result["classification"] == de.CONTRADICTORY_EVIDENCE
    assert {"evidence_id": "pat-a", "supported_by": "primary", "contradicted_by": "adversarial_reviewer"} in (
        result["contradictory_claims"])
    [dissent] = result["dissent"]
    assert dissent["role"] == "adversarial_reviewer" and dissent["risks"] == ["regime shift breaks the setup"]
    assert result["confidences_ai_interpretation"] == {"independent_reviewer": "LOW", "adversarial_reviewer": "LOW"}


def test_disposition_rules_and_insufficient_data_cap():
    full = [_review("independent_reviewer", _parsed("SUPPORTED", ["pat-a"], experiment="re-run on new days")),
            _review("adversarial_reviewer", _parsed("SUPPORTED", ["pat-a"]))]
    cls = de.classify(PRIMARY, full, ROLES)
    assert de.disposition(cls, full, snapshot_sufficient=True)["disposition"] == de.ACCEPT_FOR_FURTHER_RESEARCH
    capped = de.disposition(cls, full, snapshot_sufficient=False)
    assert capped["disposition"] == de.REQUIRES_MORE_EVIDENCE and capped["capped_by_insufficient_data"]
    rejected = [_review(r, _parsed("NOT_SUPPORTED")) for r in ROLES]
    assert de.disposition(de.classify(PRIMARY, rejected, ROLES), rejected, snapshot_sufficient=True)[
        "disposition"] == de.REJECT_RESEARCH_PROPOSAL
    assert de.disposition(de.classify(PRIMARY, [], ROLES), [], snapshot_sufficient=True)[
        "disposition"] == de.DISPOSITION_REVIEW_UNAVAILABLE
    one = full[:1]
    assert de.disposition(de.classify(PRIMARY, one, ROLES), one, snapshot_sufficient=True)[
        "disposition"] == de.REVIEW_INCOMPLETE
    contra = [_review("independent_reviewer", _parsed("SUPPORTED", ["pat-a"], experiment="x")),
              _review("adversarial_reviewer", _parsed("INCONCLUSIVE", [], ["pat-a"]))]
    assert de.disposition(de.classify(PRIMARY, contra, ROLES), contra, snapshot_sufficient=True)[
        "disposition"] == de.REVISE_HYPOTHESIS


def test_confidence_is_never_an_input_to_classification_or_disposition():
    low = [_review(r, _parsed("SUPPORTED", ["pat-a"], experiment="x")) for r in ROLES]
    high = [dict(r, parsed={**r["parsed"], "confidence": "HIGH"}) for r in low]
    assert de.classify(PRIMARY, low, ROLES)["classification"] == de.classify(PRIMARY, high, ROLES)["classification"]
    assert de.disposition(de.classify(PRIMARY, high, ROLES), high, snapshot_sufficient=True) == de.disposition(
        de.classify(PRIMARY, low, ROLES), low, snapshot_sufficient=True)


def test_narrative_conflicts_are_flagged():
    flags = de.check_narrative("FULL_AGREEMENT reached; ACCEPT_FOR_FURTHER_RESEARCH; 95% accurate",
                               de.MATERIAL_DISAGREEMENT, de.REQUIRES_MORE_EVIDENCE)
    assert any("FULL_AGREEMENT" in f for f in flags) and any("ACCEPT_FOR_FURTHER_RESEARCH" in f for f in flags)
    assert any("numbers" in f for f in flags)
    assert de.check_narrative("Reviewers disagree; more evidence needed.", de.MATERIAL_DISAGREEMENT,
                              de.REQUIRES_MORE_EVIDENCE) == []


def test_the_engine_is_pure_and_imports_nothing_from_the_system():
    tree = ast.parse(Path("ai/disagreement_engine.py").read_text(encoding="utf-8"))
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert imported <= {"__future__", "re", "typing"}, imported
