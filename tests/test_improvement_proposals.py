"""Phase 2 Piece 16: append-only, human-gated improvement proposals.
FIXTURE data only."""

from __future__ import annotations

import ast
import inspect
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from config import IST
from learning import improvement_proposals as ip
from learning.memory import MemoryStore
from tests._network_guard import block_real_network  # noqa: F401 - autouse guard

NOW = datetime(2026, 12, 14, 10, 0, tzinfo=IST)
CONDITION = {"metric": "win_rate", "setup_type": "OPENING_RANGE_BREAKOUT", "regime": "TREND_UP", "operator": ">=",
             "threshold": 0.55, "min_samples": 20, "rationale": "fixture"}


def _content(title="Investigate ORB in TREND_UP", **kw):
    return {"title": title, "description": "fixture description", "hypothesis_condition": CONDITION,
            "supporting_pattern_ids": ["pat-1"], "confidence_level": "LOW", **kw}


def _memory(tmp_path):
    return MemoryStore(tmp_path / "m.db")


def test_submission_creates_generated_then_review_required_with_provenance(tmp_path):
    memory = _memory(tmp_path)
    pid, created = ip.submit_generated_proposal(memory, _content(), {"ai_model": "claude-haiku-4-5-20251001",
                                                                      "learning_context_id": "lctx-1"}, NOW)
    history = ip.proposal_history(memory, pid)
    assert created and [h["status"] for h in history] == ["GENERATED", "REVIEW_REQUIRED"]
    assert [h["version"] for h in history] == [1, 2]
    assert history[1]["previous_record_hash"] == history[0]["record_hash"]
    assert history[0]["provenance"]["ai_model"] == "claude-haiku-4-5-20251001"
    assert history[0]["content"]["title"] == "Investigate ORB in TREND_UP"


def test_identical_content_is_deduplicated(tmp_path):
    memory = _memory(tmp_path)
    pid, created = ip.submit_generated_proposal(memory, _content(), {}, NOW)
    pid2, created2 = ip.submit_generated_proposal(memory, _content(), {"different": "provenance"}, NOW)
    assert pid == pid2 and created and not created2
    assert len(memory.recent(memory_type=ip.PROPOSAL_MEMORY_TYPE, limit=100)) == 2


def test_human_acceptance_and_rejection_and_history_is_preserved(tmp_path):
    memory = _memory(tmp_path)
    pid, _ = ip.submit_generated_proposal(memory, _content(), {}, NOW)
    with pytest.raises(ip.ProposalTransitionError):
        ip.accept_proposal_for_experiment(memory, pid, reviewer="  ", now=NOW)
    record = ip.accept_proposal_for_experiment(memory, pid, reviewer="prasanth", now=NOW)
    assert record["status"] == "ACCEPTED_FOR_EXPERIMENT" and record["actor"] == "human:prasanth"
    with pytest.raises(ip.ProposalTransitionError):
        ip.reject_proposal(memory, pid, reviewer="prasanth", reason="late", now=NOW)  # not from ACCEPTED
    other, _ = ip.submit_generated_proposal(memory, _content("Other idea"), {}, NOW)
    rejected = ip.reject_proposal(memory, other, reviewer="prasanth", reason="no evidence", now=NOW)
    assert rejected["status"] == "REJECTED"
    with pytest.raises(ip.ProposalTransitionError):
        ip.accept_proposal_for_experiment(memory, other, reviewer="prasanth", now=NOW)  # terminal
    assert [h["status"] for h in ip.proposal_history(memory, other)] == ["GENERATED", "REVIEW_REQUIRED", "REJECTED"]


def test_pipeline_statuses_can_never_be_written(tmp_path):
    memory = _memory(tmp_path)
    pid, _ = ip.submit_generated_proposal(memory, _content(), {}, NOW)
    for status in (ip.BACKTESTED, ip.WALK_FORWARD_VALIDATED, ip.PROMOTION_ELIGIBLE):
        with pytest.raises(ip.ProposalTransitionError):
            ip._append(memory, proposal_id=pid, status=status, now=NOW, actor="system")


def test_experiment_linkage_reuses_the_existing_experiment_path_and_failure_is_permanent(tmp_path):
    memory = _memory(tmp_path)
    pid, _ = ip.submit_generated_proposal(memory, _content(), {}, NOW)
    with pytest.raises(ip.ProposalTransitionError):
        ip.create_experiment_for_accepted(memory, pid, NOW)  # not accepted yet
    ip.accept_proposal_for_experiment(memory, pid, reviewer="prasanth", now=NOW)
    experiment_id = ip.create_experiment_for_accepted(memory, pid, NOW)
    [experiment] = [e for e in memory.recent(memory_type="experiment") if e["memory_id"] == experiment_id]
    params = experiment["payload"]["parameters"]
    assert params["source"] == "ai_proposed" and params["improvement_proposal_id"] == pid
    assert experiment["payload"]["status"] == "CANDIDATE"
    assert ip.current_status(memory, pid) == "EXPERIMENT_CREATED"

    # the deterministic pipeline (not this module) records the result
    memory.append("promotion_evaluation", {
        "source_experiment_memory_id": experiment_id,
        "structural_evidence": {"has_historical": True, "has_walk_forward": True, "has_out_of_sample": False},
        "outcome_evidence": {"passed": False, "actual_value": 0.41, "sample_size": 22},
        "decision": {"promote": False, "reasons": ["human approval"]},
    }, NOW + timedelta(hours=1))
    view = ip.pipeline_view(memory, pid)
    assert view["pipeline_milestones"] == ["BACKTESTED", "WALK_FORWARD_VALIDATED"]
    assert ip.current_status(memory, pid) == "EXPERIMENT_CREATED"  # pipeline_view writes nothing
    assert ip.record_failed_experiment_if_failed(memory, pid, NOW + timedelta(hours=2)) is True
    assert ip.current_status(memory, pid) == "FAILED_EXPERIMENT"
    assert ip.record_failed_experiment_if_failed(memory, pid, NOW + timedelta(hours=3)) is False
    for attempt in (lambda: ip.accept_proposal_for_experiment(memory, pid, reviewer="x", now=NOW),
                    lambda: ip._append(memory, proposal_id=pid, status="EXPERIMENT_CREATED", now=NOW, actor="s")):
        with pytest.raises(ip.ProposalTransitionError):
            attempt()


def test_revision_of_a_failed_proposal_is_a_new_linked_proposal(tmp_path):
    memory = _memory(tmp_path)
    pid, _ = ip.submit_generated_proposal(memory, _content(), {}, NOW)
    with pytest.raises(ip.ProposalTransitionError):
        ip.revise_failed_proposal(memory, pid, _content("revised"), {}, NOW)  # not failed
    ip.accept_proposal_for_experiment(memory, pid, reviewer="prasanth", now=NOW)
    experiment_id = ip.create_experiment_for_accepted(memory, pid, NOW)
    memory.append("promotion_evaluation", {"source_experiment_memory_id": experiment_id,
                                           "outcome_evidence": {"passed": False}}, NOW)
    ip.record_failed_experiment_if_failed(memory, pid, NOW)
    with pytest.raises(ip.ProposalTransitionError):
        ip.revise_failed_proposal(memory, pid, _content(), {}, NOW)  # unchanged content
    new_id, created = ip.revise_failed_proposal(memory, pid, _content("revised ORB threshold"), {}, NOW)
    assert created and new_id != pid
    assert ip.current_record(memory, new_id)["revises_proposal_id"] == pid
    assert ip.current_status(memory, new_id) == "REVIEW_REQUIRED"
    assert ip.current_status(memory, pid) == "FAILED_EXPERIMENT"


def test_superseding_and_insufficient_evidence_are_human_actions(tmp_path):
    memory = _memory(tmp_path)
    a, _ = ip.submit_generated_proposal(memory, _content("A"), {}, NOW)
    b, _ = ip.submit_generated_proposal(memory, _content("B"), {}, NOW)
    assert ip.supersede_proposal(memory, a, reviewer="prasanth", superseded_by=b, now=NOW)["superseded_by"] == b
    assert ip.mark_insufficient_evidence(memory, b, reviewer="prasanth", reason="2 days", now=NOW)["status"] == (
        "INSUFFICIENT_EVIDENCE")


def test_no_automatic_path_to_accepted_exists():
    for fn in (ip.submit_generated_proposal, ip.create_experiment_for_accepted, ip.revise_failed_proposal,
               ip.record_failed_experiment_if_failed, ip.pipeline_view):
        params = set(inspect.signature(fn).parameters)
        assert not params & {"status", "accepted", "approved", "human_approved", "auto_accept"}, fn.__name__
    assert set(inspect.signature(ip.accept_proposal_for_experiment).parameters) >= {"reviewer"}
    tree = ast.parse(Path("learning/improvement_proposals.py").read_text(encoding="utf-8"))
    uses = []
    for fn in (n for n in tree.body if isinstance(n, ast.FunctionDef)):
        for node in ast.walk(fn):
            if isinstance(node, ast.keyword) and node.arg == "status" and ast.unparse(node.value) == (
                    "ACCEPTED_FOR_EXPERIMENT"):
                uses.append(fn.name)
    assert uses == ["accept_proposal_for_experiment"]
    for path in ("learning/learning_analysis.py", "learning/ai_learning_context.py"):
        assert "accept_proposal_for_experiment" not in Path(path).read_text(encoding="utf-8"), path


def test_the_proposal_module_cannot_reach_the_promotion_engine_or_execution():
    tree = ast.parse(Path("learning/improvement_proposals.py").read_text(encoding="utf-8"))
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert imported <= {"__future__", "hashlib", "json", "datetime", "typing", "learning.experiment_manager",
                        "learning.hypothesis", "learning.memory"}, imported
    called = {getattr(c.func, "attr", getattr(c.func, "id", "")) for c in ast.walk(tree) if isinstance(c, ast.Call)}
    assert not called & {"decide", "evaluate_experiment_for_promotion", "place_order", "run_system_health_gate"}
    keywords = {k.arg for c in ast.walk(tree) if isinstance(c, ast.Call) for k in c.keywords}
    assert "human_approved" not in keywords
    dict_keys = {k.value for d in ast.walk(tree) if isinstance(d, ast.Dict) for k in d.keys
                 if isinstance(k, ast.Constant)}
    assert not dict_keys & {"promote", "human_approved", "promoted"}
