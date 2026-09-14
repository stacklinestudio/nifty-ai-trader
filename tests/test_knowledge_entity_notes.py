"""Phase 2 Piece 13, Requirement B: knowledge/entity_notes.py.

Every builder is proven twice: once against a real, well-formed
canonical record (produces a real note), and once against a missing/
disqualifying one (produces None -- "no real canonical record, no
note," never a fabricated entity).
"""

from __future__ import annotations

from datetime import datetime

from config import IST
from knowledge.entity_notes import (
    build_experiment_note,
    build_hypothesis_note,
    build_losing_trade_note,
    build_promotion_decision_note,
    build_regime_note,
    build_strategy_version_note,
    build_system_incident_note,
    build_trade_outcome_note,
)
from knowledge.schema import (
    ENTITY_EXPERIMENT,
    ENTITY_HYPOTHESIS,
    ENTITY_LOSING_TRADE,
    ENTITY_PROMOTION_DECISION,
    ENTITY_REGIME,
    ENTITY_STRATEGY_VERSION,
    ENTITY_SYSTEM_INCIDENT,
    ENTITY_TRADE_OUTCOME,
)
from learning.trade_outcome import build_trade_outcome_record
from tests.test_trade_outcome import _real_shaped_review_context

NOW = datetime(2026, 9, 10, tzinfo=IST)


# --- 1: trade outcome ---


def test_trade_outcome_note_from_a_real_outcome_record():
    record = build_trade_outcome_record(_real_shaped_review_context(pnl=650.0, outcome="WIN")).to_dict()

    note = build_trade_outcome_note(record, NOW)

    assert note is not None
    assert note.entity_type == ENTITY_TRADE_OUTCOME
    assert note.entity_id == record["outcome_id"]
    assert note.status == "WIN"
    assert "realized_pnl" in note.body


def test_trade_outcome_note_is_none_without_a_real_outcome_id():
    assert build_trade_outcome_note({}, NOW) is None


# --- 2: losing trade ---


def test_losing_trade_note_from_a_real_loss():
    record = build_trade_outcome_record(_real_shaped_review_context(pnl=-100.0, outcome="LOSS")).to_dict()

    note = build_losing_trade_note(record, NOW)

    assert note is not None
    assert note.entity_type == ENTITY_LOSING_TRADE
    assert note.status == "LOSS"
    assert note.entity_id == record["outcome_id"]


def test_losing_trade_note_is_none_for_a_real_winning_trade():
    """Requirement I.6: never a fabricated 'loss' framing of a real win."""
    record = build_trade_outcome_record(_real_shaped_review_context(pnl=650.0, outcome="WIN")).to_dict()

    assert build_losing_trade_note(record, NOW) is None


def test_losing_trade_note_is_none_without_any_real_outcome():
    assert build_losing_trade_note({}, NOW) is None


# --- 3: hypothesis ---


def _ai_proposed_experiment_entry(memory_id: str = "exp-1") -> dict:
    return {
        "memory_id": memory_id,
        "timestamp": NOW.isoformat(),
        "memory_type": "experiment",
        "payload": {
            "hypothesis": "AI hypothesis: win_rate on OPENING_RANGE_BREAKOUT/TREND_UP",
            "parameters": {
                "source": "ai_proposed",
                "hypothesis_condition": {
                    "metric": "win_rate", "setup_type": "OPENING_RANGE_BREAKOUT", "regime": "TREND_UP",
                    "operator": ">=", "threshold": 0.5, "min_samples": 5, "rationale": "real rationale",
                },
            },
            "strategy_version": "v2",
            "status": "CANDIDATE",
            "requires": ["historical", "walk-forward", "out-of-sample"],
        },
    }


def test_hypothesis_note_from_a_real_ai_proposed_experiment():
    note = build_hypothesis_note(_ai_proposed_experiment_entry(), NOW)

    assert note is not None
    assert note.entity_type == ENTITY_HYPOTHESIS
    assert note.entity_id == "exp-1"
    assert note.tags["setup_type"] == "OPENING_RANGE_BREAKOUT"


def test_hypothesis_note_is_none_for_a_plain_non_ai_experiment():
    """The plain, deterministic per-trade summary Experiment every real
    trade close also creates is NOT a hypothesis."""
    entry = {
        "memory_id": "exp-2",
        "payload": {"hypothesis": "OPENING_STRUCTURE exiting via TAKE_PROFIT produced WIN (pnl=100).", "parameters": {}},
    }

    assert build_hypothesis_note(entry, NOW) is None


def test_hypothesis_note_is_none_without_a_real_memory_id():
    entry = _ai_proposed_experiment_entry()
    entry["memory_id"] = None

    assert build_hypothesis_note(entry, NOW) is None


# --- 4: experiment ---


def test_experiment_note_from_a_real_experiment_entry():
    note = build_experiment_note(_ai_proposed_experiment_entry(), NOW)

    assert note is not None
    assert note.entity_type == ENTITY_EXPERIMENT
    assert note.entity_id == "exp-1"
    assert note.links == ("hypothesis__exp-1",)  # cross-linked to its own real hypothesis note


def test_experiment_note_is_none_without_a_real_hypothesis_field():
    assert build_experiment_note({"memory_id": "exp-3", "payload": {}}, NOW) is None


# --- 5: regime (from the real decision_ledger table) ---


def test_regime_note_from_a_real_decision_ledger_entry():
    entry = {
        "candidate_id": "CAND-20260910-093000-001",
        "regime": "TREND_UP",
        "timestamp": NOW.isoformat(),
        "spot": 24080.0,
        "winning_setup_type": "OPENING_RANGE_BREAKOUT",
        "winning_direction": "CALL",
    }

    note = build_regime_note(entry, NOW)

    assert note is not None
    assert note.entity_type == ENTITY_REGIME
    assert note.entity_id == "CAND-20260910-093000-001"
    assert note.status == "TREND_UP"


def test_regime_note_is_none_without_a_real_candidate_id_or_regime():
    assert build_regime_note({"regime": "TREND_UP"}, NOW) is None
    assert build_regime_note({"candidate_id": "CAND-1"}, NOW) is None


# --- 6: strategy version (from the real, static registry) ---


def test_strategy_version_note_from_a_real_registry_entry():
    from strategy.registry import DEFAULT_REGISTRY

    strategy = DEFAULT_REGISTRY[0]

    note = build_strategy_version_note(strategy, NOW)

    assert note is not None
    assert note.entity_type == ENTITY_STRATEGY_VERSION
    assert note.entity_id == f"{strategy.strategy_id}:{strategy.version}"


def test_strategy_version_note_is_none_for_none():
    assert build_strategy_version_note(None, NOW) is None


# --- 7: promotion decision ---


def _promotion_entry(promote: bool = False, memory_id: str = "promo-1") -> dict:
    return {
        "memory_id": memory_id,
        "payload": {
            "condition": {"setup_type": "OPENING_RANGE_BREAKOUT", "regime": "TREND_UP"},
            "structural_evidence": {"has_historical": True, "has_walk_forward": True, "has_out_of_sample": promote},
            "outcome_evidence": {"passed": promote, "actual_value": 0.6, "sample_size": 5},
            "decision": {"promote": promote, "reasons": [] if promote else ["human approval"]},
            "source_experiment_memory_id": "exp-1",
        },
    }


def test_promotion_decision_note_from_a_real_promotion_evaluation():
    note = build_promotion_decision_note(_promotion_entry(promote=False), NOW)

    assert note is not None
    assert note.entity_type == ENTITY_PROMOTION_DECISION
    assert note.status == "NOT_PROMOTED"
    assert note.links == ("experiment__exp-1",)


def test_promotion_decision_note_is_none_without_a_real_decision():
    assert build_promotion_decision_note({"memory_id": "promo-2", "payload": {}}, NOW) is None


# --- 8: system incident ---


def test_system_incident_note_from_a_real_system_error_event():
    row = {
        "event_id": "evt-1", "event_type": "SYSTEM_ERROR", "timestamp": NOW.isoformat(),
        "agent": "orchestrator", "output_summary": "{\"reason\": \"open_position_recovery_failed\"}",
        "source": "system",
    }

    note = build_system_incident_note(row, NOW)

    assert note is not None
    assert note.entity_type == ENTITY_SYSTEM_INCIDENT
    assert note.entity_id == "evt-1"


def test_system_incident_note_is_none_for_a_non_error_event():
    row = {"event_id": "evt-2", "event_type": "SIGNAL_CREATED"}

    assert build_system_incident_note(row, NOW) is None
