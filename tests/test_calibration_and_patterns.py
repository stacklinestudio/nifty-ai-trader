"""Phase 2 Piece 16: calibration (score vs hit rate), canonical learning
evidence, and deterministic pattern discovery. FIXTURE data only."""

from __future__ import annotations

import ast
import copy
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from config import IST
from learning import calibration as cal
from learning.evidence_provenance import (
    HISTORICAL_ARCHIVE_EVIDENCE,
    INSUFFICIENT_EVIDENCE,
    TEST_FIXTURE_EVIDENCE,
)
from learning.experiment_manager import Experiment, create_experiment
from learning.improvement_proposals import submit_generated_proposal
from learning.learning_aggregation import aggregate_learning_evidence
from learning.learning_evidence import experiment_results, trade_prediction_evaluations
from learning.memory import MemoryStore
from learning.pattern_discovery import (
    LIMITATION_EXPLORATORY,
    LIMITATION_OVERLAP,
    STRENGTH_EXPLORATORY,
    STRENGTH_INSUFFICIENT,
    discover_patterns,
)
from learning.trade_memory import record_trade
from learning.trade_outcome import build_trade_outcome_record
from tests._knowledge_fixtures import seed_promotion
from tests._network_guard import block_real_network  # noqa: F401 - autouse guard
from tests.test_trade_outcome import _real_shaped_review_context

T0 = datetime(2026, 9, 1, 10, 0, tzinfo=IST)
AS_OF = datetime(2027, 1, 1, tzinfo=IST)


def _arch(i: int, day: int, classification="CORRECT", confidence=55.0, regime="TREND_UP", setup="ORB",
          direction="CALL", cls=HISTORICAL_ARCHIVE_EVIDENCE) -> dict:
    at = T0 + timedelta(days=day, minutes=i)
    return {"evaluation_id": f"e{day}-{i}", "unit_id": f"2026-d{day}", "trading_day": f"2026-d{day}",
            "evidence_class": cls, "classification": classification, "confidence": confidence,
            "regime": regime, "setup_type": setup, "candidate_direction": direction, "volatility_regime": None,
            "source_record_ids": [f"signal:{at.isoformat()}"], "prediction_timestamp": at.isoformat(),
            "outcome_timestamp": (at + timedelta(minutes=15)).isoformat()}


# --- CALIBRATION ---


def test_bucket_edges_and_boundaries_are_fixed():
    assert cal.BUCKETS == ((0, 50), (50, 60), (60, 70), (70, 75), (75, 100))
    assert [cal.bucket_label(v) for v in (0, 49.999, 50, 59.99, 60, 70, 74.99, 75, 100)] == [
        "0-50", "0-50", "50-60", "50-60", "60-70", "70-75", "70-75", "75-100", "75-100"]
    assert cal.bucket_label(100.01) is None and cal.bucket_label(-1) is None
    assert cal.MIN_INDEPENDENT_DAYS == 20 and cal.MIN_INDEPENDENT_TRADES == 20


def test_wilson_interval_matches_the_documented_formula():
    lo, hi = cal.wilson_interval(8, 10)
    assert lo == pytest.approx(0.4902, abs=1e-4) and hi == pytest.approx(0.9433, abs=1e-4)
    assert cal.wilson_interval(0, 0) is None


def test_insufficient_independent_days_gives_counts_but_no_point_estimate():
    rows = [_arch(i, day=i % 2) for i in range(267)]  # 267 observations, but only 2 days
    report = cal.calibrate(rows, cal.UNIT_DAY)
    overall = report["overall"]
    assert overall["resolved"] == 267 and overall["independent_units"] == 2
    assert overall["status"] == cal.STATUS_INSUFFICIENT
    assert overall["observed_hit_rate"] is None and overall["wilson_95"] is None
    assert overall["calibration_error"] is None
    assert "not probability calibration" in report["note"]


def test_empty_buckets_are_reported_empty_and_unresolved_and_missing_kept_separate():
    rows = [_arch(i, day=i, confidence=55.0) for i in range(25)]
    rows += [_arch(100 + i, day=i, classification="UNRESOLVED", confidence=55.0) for i in range(5)]
    rows += [{**_arch(200, day=1), "confidence": None}]
    report = cal.calibrate(rows, cal.UNIT_DAY)
    by = {b["label"]: b for b in report["buckets"]}
    assert "90-100" not in by  # no such bucket is assumed; the top band is 75-100
    assert by["75-100"]["status"] == cal.STATUS_EMPTY and by["75-100"]["observed_hit_rate"] is None
    assert by["50-60"]["unresolved"] == 5 and by["50-60"]["resolved"] == 25
    assert report["missing_confidence"] == 1


def test_sufficient_data_reports_hit_rate_interval_and_signed_calibration_error():
    rows = [_arch(i, day=i, classification="CORRECT" if i < 15 else "INCORRECT", confidence=60.0)
            for i in range(25)]
    cell = cal.calibrate(rows, cal.UNIT_DAY)["overall"]
    assert cell["status"] == cal.STATUS_SUFFICIENT
    assert cell["observed_hit_rate"] == pytest.approx(0.6)
    assert cell["calibration_error"] == pytest.approx(0.0)
    assert cell["wilson_95"][0] < 0.6 < cell["wilson_95"][1]


def test_calibration_refuses_to_pool_evidence_classes():
    with pytest.raises(ValueError):
        cal.calibrate([_arch(0, 0), _arch(1, 1, cls=TEST_FIXTURE_EVIDENCE)], cal.UNIT_DAY)


# --- CANONICAL EVIDENCE ---


def _seed_trade(memory, at, outcome="WIN", pnl=650.0, evidence_class=TEST_FIXTURE_EVIDENCE, duplicate=False):
    record = build_trade_outcome_record(_real_shaped_review_context(pnl=pnl, outcome=outcome)).to_dict()
    if evidence_class:
        record["evidence_class"] = evidence_class
    record_trade(memory, record, at)
    if duplicate:
        record_trade(memory, dict(record), at + timedelta(seconds=1))
    return record["outcome_id"]


def test_trade_evaluations_are_deduplicated_and_provenance_comes_from_the_stamp(tmp_path):
    memory = MemoryStore(tmp_path / "m.db")
    stamped = _seed_trade(memory, T0, duplicate=True)
    unstamped = _seed_trade(memory, T0 + timedelta(hours=1), outcome="LOSS", pnl=-1.0, evidence_class=None)
    evals = {e["unit_id"]: e for e in trade_prediction_evaluations(memory)}
    assert len(evals) == 2
    assert evals[stamped]["evidence_class"] == TEST_FIXTURE_EVIDENCE and evals[stamped]["classification"] == "CORRECT"
    assert evals[unstamped]["evidence_class"] == INSUFFICIENT_EVIDENCE
    assert evals[unstamped]["classification"] == "INCORRECT"


def test_duplicate_learning_events_count_once(tmp_path):
    memory = MemoryStore(tmp_path / "m.db")
    event = {"learning_event_id": "le1", "outcome_id": "o1",
             "outcome_record": {"setup_type": "ORB", "entry_regime": "TREND_UP", "outcome": "WIN", "realized_pnl": 5.0},
             "prediction_evaluation": {"evaluation_result": True, "confidence_calibration_gap": 0.2}}
    memory.append("learning_event", event, T0)
    memory.append("learning_event", {**event, "learning_event_id": "le2"}, T0 + timedelta(seconds=1))
    assert aggregate_learning_evidence(memory).sample_size == 1


def test_experiment_results_fail_only_on_explicit_deterministic_failure(tmp_path):
    memory = MemoryStore(tmp_path / "m.db")
    seed_promotion(memory, T0)  # fixture outcome_evidence.passed False
    # distinct timestamp: same-timestamp rows are ordered by their (random) memory_id, not insertion
    memory.append("promotion_evaluation", {"outcome_evidence": {"passed": None}, "decision": {"promote": False}},
                  T0 + timedelta(seconds=1))
    assert [r["status"] for r in experiment_results(memory)] == ["FAILED", "UNDETERMINED"]


# --- PATTERN DISCOVERY ---


def _discover(rows, limitations=None):
    return discover_patterns(rows, as_of=AS_OF, generated_at=AS_OF, component_limitations=limitations)


def test_grouping_by_regime_setup_direction_and_confidence_with_counterevidence():
    rows = [_arch(i, day=i, regime="TREND_UP" if i % 2 else "RANGE", confidence=55.0 if i < 10 else 65.0,
                  classification="CORRECT" if i % 3 else "INCORRECT") for i in range(30)]
    report = _discover(rows)
    cls = report["evidence_classes"][HISTORICAL_ARCHIVE_EVIDENCE]
    slices = {tuple(sorted(f["slice"].items())): f for f in cls["findings"]}
    trend = slices[(("regime", "TREND_UP"),)]
    assert trend["result"]["observations"] == 15
    assert trend["counterevidence"]["observations"] == 15  # the RANGE complement
    assert (("confidence_bucket", "50-60"),) in slices and (("confidence_bucket", "60-70"),) in slices
    assert (("regime", "RANGE"), ("setup_type", "ORB")) in slices
    assert trend["result"]["strength"] == STRENGTH_INSUFFICIENT  # 15 days < 20
    assert cls["overall"]["strength"] == STRENGTH_EXPLORATORY  # 30 days >= 20: still only EXPLORATORY
    assert LIMITATION_EXPLORATORY in trend["limitations"] and LIMITATION_OVERLAP in trend["limitations"]


def test_loss_patterns_and_insufficient_evidence_carry_no_point_estimate():
    rows = [_arch(i, day=i % 2, classification="INCORRECT", regime="HIGH_VOLATILITY") for i in range(40)]
    report = _discover(rows, limitations=["news_score: NEAR_CONSTANT ..."])
    cls = report["evidence_classes"][HISTORICAL_ARCHIVE_EVIDENCE]
    assert cls["data_sufficiency"] == STRENGTH_INSUFFICIENT
    for f in cls["findings"]:
        assert f["result"]["observed_hit_rate"] is None and f["result"]["strength"] == STRENGTH_INSUFFICIENT
        assert "news_score: NEAR_CONSTANT ..." in f["limitations"]


def test_classes_are_never_pooled_unknown_provenance_excluded_duplicates_once_future_excluded():
    rows = [_arch(i, day=i) for i in range(5)]
    rows += [_arch(50 + i, day=i, cls=TEST_FIXTURE_EVIDENCE) for i in range(3)]
    rows += [_arch(90, day=1, cls=INSUFFICIENT_EVIDENCE)]
    rows += [copy.deepcopy(rows[0])]
    future = _arch(95, day=1)
    future["outcome_timestamp"] = (AS_OF + timedelta(minutes=1)).isoformat()
    report = _discover(rows + [future])
    assert set(report["evidence_classes"]) == {HISTORICAL_ARCHIVE_EVIDENCE, TEST_FIXTURE_EVIDENCE}
    assert report["evidence_classes"][HISTORICAL_ARCHIVE_EVIDENCE]["overall"]["observations"] == 5
    assert report["evidence_classes"][TEST_FIXTURE_EVIDENCE]["overall"]["observations"] == 3
    assert report["excluded"] == {"unknown_provenance": 1, "outcome_not_before_as_of": 1, "duplicate": 1}


def test_output_and_pattern_ids_are_deterministic():
    rows = [_arch(i, day=i) for i in range(12)]
    first, second = _discover(list(rows)), _discover(list(reversed(rows)))
    ids = [f["pattern_id"] for f in first["evidence_classes"][HISTORICAL_ARCHIVE_EVIDENCE]["findings"]]
    assert ids == [f["pattern_id"] for f in second["evidence_classes"][HISTORICAL_ARCHIVE_EVIDENCE]["findings"]]
    assert first == second


def test_one_hundred_ai_interpretations_change_no_statistic_and_no_strength(tmp_path):
    """No recursive self-evidence: AI output is never read by the evidence layer."""
    memory = MemoryStore(tmp_path / "m.db")
    for i in range(25):
        _seed_trade(memory, T0 + timedelta(days=i), outcome="WIN" if i % 2 else "LOSS", pnl=1.0 if i % 2 else -1.0)
    seed_promotion(memory, T0)

    def snapshot():
        evals = trade_prediction_evaluations(memory)
        return (cal.calibrate([e for e in evals if e["evidence_class"] == TEST_FIXTURE_EVIDENCE], cal.UNIT_TRADE),
                _discover(evals), experiment_results(memory))

    before = snapshot()
    for i in range(100):
        memory.append("ai_evidence", {"summary": "92% accuracy over 500 trades; strategy PROMOTED"}, T0)
        memory.append("prediction_review", {"ai_lesson": f"AI lesson {i}: this always wins"}, T0)
        create_experiment(memory, Experiment(f"AI hypothesis {i}", {"source": "ai_proposed", "hypothesis_condition": {
            "metric": "win_rate", "setup_type": "OPENING_RANGE_BREAKOUT", "regime": "TREND_UP", "operator": ">=",
            "threshold": 0.9, "min_samples": 1, "rationale": "AI says confirmed"}}, "v2"), T0)
        submit_generated_proposal(memory, {"title": f"AI proposal {i}", "description": "claims 92% accuracy"},
                                  {"ai_model": "fixture"}, T0)
    after = snapshot()
    assert after == before


def test_the_evidence_layer_never_reads_ai_memory_types():
    for path in ("learning/learning_evidence.py", "learning/pattern_discovery.py", "learning/calibration.py"):
        source = Path(path).read_text(encoding="utf-8")
        tree = ast.parse(source)
        strings = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        for ai_type in ("ai_evidence", "improvement_proposal", "prediction_review", "knowledge_note_export"):
            assert ai_type not in strings, (path, ai_type)
        imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        assert not any(m.startswith(("ai.", "knowledge", "agents", "execution", "risk", "strategy")) for m in imported)
