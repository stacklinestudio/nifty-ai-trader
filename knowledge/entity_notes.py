"""Phase 2 Piece 13, Requirement B: deterministic note generation for
the 8 real canonical entity types.

Every function here is pure (no I/O, no randomness beyond the real
`now` timestamp the caller supplies) and takes a REAL, already-persisted
canonical record -- never invents one. Each returns `None` when the
real record does not exist or does not qualify (e.g. a non-AI-proposed
Experiment for `build_hypothesis_note`, a winning trade for
`build_losing_trade_note`) -- "no real canonical record, no note" is
enforced at every single one of these functions, not just documented.

Canonical sources reused verbatim, never duplicated or re-derived:
- Trade outcome / losing trade: learning/trade_outcome.py::
  TradeOutcomeRecord.to_dict(), as already persisted under MemoryStore's
  "trade" memory_type (learning/trade_memory.py::record_trade).
- Hypothesis / Experiment: learning/experiment_manager.py::Experiment,
  as already persisted under "experiment" (learning/hypothesis.py's own
  HypothesisCondition shape lives inside an AI-proposed Experiment's
  own `parameters["hypothesis_condition"]`, confirmed by agents/
  trading_agents.py::PostTradeAgent._propose_hypothesis).
- Regime: NOT execution/regime_detection.py::RegimeRecord (a real
  object, but never itself persisted anywhere) -- the real, already-
  durable decision_ledger table (storage/database.py), which every real
  evaluated cycle already writes a real regime value into
  (execution/decision_ledger.py::MarketStateSnapshot). The smallest
  safe extension point: build from what is ALREADY durably real,
  never add new persistence to make a note possible.
- Strategy version: strategy/registry.py::StrategyDefinition -- a real,
  static, already-defined catalog entry (DEFAULT_REGISTRY), not itself
  a MemoryStore record.
- Promotion decision: learning/auto_promotion_pipeline.py's real
  "promotion_evaluation" MemoryStore records (Piece 9), unmodified.
- System incident: storage/database.py's real "audit_events" table,
  filtered to EventType.SYSTEM_ERROR rows only (Piece 12's own CRITICAL-
  escalation events already land here).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from knowledge.schema import (
    ENTITY_EXPERIMENT,
    ENTITY_HYPOTHESIS,
    ENTITY_LOSING_TRADE,
    ENTITY_PROMOTION_DECISION,
    ENTITY_REGIME,
    ENTITY_STRATEGY_VERSION,
    ENTITY_SYSTEM_INCIDENT,
    ENTITY_TRADE_OUTCOME,
    KnowledgeNote,
    build_knowledge_note,
)


def _bulleted(pairs: list[tuple[str, Any]]) -> str:
    return "\n".join(f"- **{key}**: {value}" for key, value in pairs if value is not None)


# --- 1 & 2: trade outcome / losing trade ---


def build_trade_outcome_note(outcome_record: dict[str, Any], now: datetime) -> KnowledgeNote | None:
    outcome_id = outcome_record.get("outcome_id")
    if not outcome_id:
        return None
    body = (
        f"# Trade Outcome {outcome_id}\n\n"
        f"Real, canonical source: learning/trade_outcome.py::TradeOutcomeRecord "
        f"(MemoryStore \"trade\" record).\n\n"
        + _bulleted(
            [
                ("outcome", outcome_record.get("outcome")),
                ("setup_type", outcome_record.get("setup_type")),
                ("direction", outcome_record.get("direction")),
                ("entry_regime", outcome_record.get("entry_regime")),
                ("entry_timestamp", outcome_record.get("entry_timestamp")),
                ("entry_price", outcome_record.get("entry_price")),
                ("exit_timestamp", outcome_record.get("exit_timestamp")),
                ("exit_price", outcome_record.get("exit_price")),
                ("realized_pnl", outcome_record.get("realized_pnl")),
                ("exit_reason", outcome_record.get("exit_reason")),
                ("mfe", outcome_record.get("mfe")),
                ("mae", outcome_record.get("mae")),
                ("candidate_id", outcome_record.get("candidate_id")),
                ("decision_ledger_candidate_id", outcome_record.get("decision_ledger_candidate_id")),
                ("ai_hypothesis_reference", outcome_record.get("ai_hypothesis_reference")),
            ]
        )
        + "\n"
    )
    links = ()
    decision_ledger_id = outcome_record.get("decision_ledger_candidate_id")
    if decision_ledger_id:
        links = (f"regime__{decision_ledger_id}",)
    return build_knowledge_note(
        entity_type=ENTITY_TRADE_OUTCOME,
        entity_id=outcome_id,
        source_record_ids=(outcome_id,),
        title=f"Trade Outcome {outcome_id}",
        body=body,
        now=now,
        links=links,
        status=outcome_record.get("outcome"),
        confidence=outcome_record.get("confidence"),
        tags={
            "setup_type": str(outcome_record.get("setup_type") or ""),
            "regime": str(outcome_record.get("entry_regime") or ""),
            "status": str(outcome_record.get("outcome") or ""),
        },
    )


def build_losing_trade_note(outcome_record: dict[str, Any], now: datetime) -> KnowledgeNote | None:
    """Requirement I.6: based ONLY on real loss evidence -- a winning
    (or otherwise non-LOSS) real outcome_record produces no note at
    all, never a fabricated 'loss' framing of a real win."""
    if outcome_record.get("outcome") != "LOSS":
        return None
    base = build_trade_outcome_note(outcome_record, now)
    if base is None:
        return None
    body = (
        f"# Losing Trade {base.entity_id}\n\n"
        "Real loss evidence only (learning/trade_outcome.py::TradeOutcomeRecord, "
        "outcome == \"LOSS\").\n\n"
        + _bulleted(
            [
                ("realized_pnl", outcome_record.get("realized_pnl")),
                ("exit_reason", outcome_record.get("exit_reason")),
                ("mae", outcome_record.get("mae")),
                ("mfe", outcome_record.get("mfe")),
                ("setup_type", outcome_record.get("setup_type")),
                ("entry_regime", outcome_record.get("entry_regime")),
                ("stop_was_trailed", outcome_record.get("stop_was_trailed")),
            ]
        )
        + "\n"
    )
    return build_knowledge_note(
        entity_type=ENTITY_LOSING_TRADE,
        entity_id=base.entity_id,
        source_record_ids=(base.entity_id,),
        title=f"Losing Trade {base.entity_id}",
        body=body,
        now=now,
        links=(base.wiki_link(),) + base.links,
        status="LOSS",
        tags=base.tags,
    )


# --- 3 & 4: hypothesis / experiment ---


def build_hypothesis_note(experiment_entry: dict[str, Any], now: datetime) -> KnowledgeNote | None:
    """`experiment_entry` is a real MemoryStore.recent() row
    ({"memory_id", "timestamp", "memory_type", "payload"}). Only a real
    AI-proposed experiment (parameters["source"] == "ai_proposed") with
    a real, parsed hypothesis_condition qualifies -- the plain,
    deterministic per-trade summary Experiment every real trade close
    also creates is NOT a hypothesis and produces no note here."""
    payload = experiment_entry.get("payload") or {}
    params = payload.get("parameters") or {}
    if params.get("source") != "ai_proposed":
        return None
    condition = params.get("hypothesis_condition")
    if not isinstance(condition, dict):
        return None
    memory_id = experiment_entry.get("memory_id")
    if not memory_id:
        return None
    body = (
        f"# Hypothesis {memory_id}\n\n"
        "Real, canonical source: an AI-proposed learning/experiment_manager.py::"
        "Experiment (MemoryStore \"experiment\" record) -- the AI proposes the "
        "test, learning/hypothesis.py::evaluate_hypothesis (deterministic, never "
        "the AI) decides pass/fail. This note is a plain restatement of the real "
        "proposed condition, never a claim about whether it has passed.\n\n"
        + _bulleted(
            [
                ("metric", condition.get("metric")),
                ("setup_type", condition.get("setup_type")),
                ("regime", condition.get("regime")),
                ("operator", condition.get("operator")),
                ("threshold", condition.get("threshold")),
                ("min_samples", condition.get("min_samples")),
                ("rationale", condition.get("rationale")),
            ]
        )
        + "\n"
    )
    return build_knowledge_note(
        entity_type=ENTITY_HYPOTHESIS,
        entity_id=memory_id,
        source_record_ids=(memory_id,),
        title=f"Hypothesis: {condition.get('metric')} on {condition.get('setup_type')}/{condition.get('regime')}",
        body=body,
        now=now,
        generated_by="ai_proposed+deterministic_exporter",
        tags={
            "setup_type": str(condition.get("setup_type") or ""),
            "regime": str(condition.get("regime") or ""),
        },
    )


def build_experiment_note(experiment_entry: dict[str, Any], now: datetime) -> KnowledgeNote | None:
    payload = experiment_entry.get("payload") or {}
    memory_id = experiment_entry.get("memory_id")
    if not memory_id or not payload.get("hypothesis"):
        return None
    body = (
        f"# Experiment {memory_id}\n\n"
        "Real, canonical source: learning/experiment_manager.py::Experiment "
        "(MemoryStore \"experiment\" record).\n\n"
        + _bulleted(
            [
                ("hypothesis", payload.get("hypothesis")),
                ("status", payload.get("status")),
                ("strategy_version", payload.get("strategy_version")),
                ("source", (payload.get("parameters") or {}).get("source")),
                ("requires", payload.get("requires")),
            ]
        )
        + "\n"
    )
    links = ()
    if (payload.get("parameters") or {}).get("source") == "ai_proposed":
        links = (f"hypothesis__{memory_id}",)
    return build_knowledge_note(
        entity_type=ENTITY_EXPERIMENT,
        entity_id=memory_id,
        source_record_ids=(memory_id,),
        title=f"Experiment {memory_id}",
        body=body,
        now=now,
        links=links,
        status=payload.get("status"),
    )


# --- 5: regime (from the real, durable decision_ledger table) ---


def build_regime_note(decision_ledger_entry: dict[str, Any], now: datetime) -> KnowledgeNote | None:
    candidate_id = decision_ledger_entry.get("candidate_id")
    regime = decision_ledger_entry.get("regime")
    if not candidate_id or not regime:
        return None
    body = (
        f"# Regime {regime} — {candidate_id}\n\n"
        "Real, canonical source: the real, already-durable decision_ledger table "
        "(execution/decision_ledger.py::MarketStateSnapshot) -- never execution/"
        "regime_detection.py::RegimeRecord directly, which is never itself "
        "persisted.\n\n"
        + _bulleted(
            [
                ("regime", regime),
                ("timestamp", decision_ledger_entry.get("timestamp")),
                ("spot", decision_ledger_entry.get("spot")),
                ("trend_direction", decision_ledger_entry.get("trend_direction")),
                ("atr", decision_ledger_entry.get("atr")),
                ("momentum", decision_ledger_entry.get("momentum")),
                ("gap_pct", decision_ledger_entry.get("gap_pct")),
                ("winning_setup_type", decision_ledger_entry.get("winning_setup_type")),
                ("winning_direction", decision_ledger_entry.get("winning_direction")),
            ]
        )
        + "\n"
    )
    return build_knowledge_note(
        entity_type=ENTITY_REGIME,
        entity_id=candidate_id,
        source_record_ids=(candidate_id,),
        title=f"Regime {regime} — {candidate_id}",
        body=body,
        now=now,
        status=regime,
        tags={"regime": str(regime), "setup_type": str(decision_ledger_entry.get("winning_setup_type") or "")},
    )


# --- 6: strategy version (from the real, static registry) ---


def build_strategy_version_note(strategy_definition: Any, now: datetime) -> KnowledgeNote | None:
    """`strategy_definition` is a real strategy/registry.py::
    StrategyDefinition (or None)."""
    if strategy_definition is None:
        return None
    entity_id = f"{strategy_definition.strategy_id}:{strategy_definition.version}"
    body = (
        f"# Strategy {strategy_definition.name} ({entity_id})\n\n"
        "Real, canonical source: strategy/registry.py::DEFAULT_REGISTRY.\n\n"
        + _bulleted(
            [
                ("strategy_id", strategy_definition.strategy_id),
                ("version", strategy_definition.version),
                ("name", strategy_definition.name),
                ("description", strategy_definition.description),
                ("supported_regimes", ", ".join(strategy_definition.supported_regimes)),
                ("created_at", strategy_definition.created_at),
            ]
        )
        + "\n"
    )
    return build_knowledge_note(
        entity_type=ENTITY_STRATEGY_VERSION,
        entity_id=entity_id,
        source_record_ids=(entity_id,),
        title=f"Strategy {strategy_definition.name}",
        body=body,
        now=now,
        tags={"strategy_id": strategy_definition.strategy_id},
    )


# --- 7: promotion decision ---


def build_promotion_decision_note(promotion_entry: dict[str, Any], now: datetime) -> KnowledgeNote | None:
    payload = promotion_entry.get("payload") or {}
    memory_id = promotion_entry.get("memory_id")
    decision = payload.get("decision")
    if not memory_id or not isinstance(decision, dict):
        return None
    condition = payload.get("condition") or {}
    structural = payload.get("structural_evidence") or {}
    outcome = payload.get("outcome_evidence") or {}
    body = (
        f"# Promotion Decision {memory_id}\n\n"
        "Real, canonical source: learning/auto_promotion_pipeline.py's real "
        "\"promotion_evaluation\" MemoryStore record -- promote/reject is decided "
        "SOLELY by learning/promotion_engine.py::decide(), never by this note or "
        "anything that reads it.\n\n"
        + _bulleted(
            [
                ("setup_type", condition.get("setup_type")),
                ("regime", condition.get("regime")),
                ("promote", decision.get("promote")),
                ("reasons", decision.get("reasons")),
                ("has_historical", structural.get("has_historical")),
                ("has_walk_forward", structural.get("has_walk_forward")),
                ("has_out_of_sample", structural.get("has_out_of_sample")),
                ("outcome_passed", outcome.get("passed")),
                ("outcome_actual_value", outcome.get("actual_value")),
                ("outcome_sample_size", outcome.get("sample_size")),
                ("source_experiment_memory_id", payload.get("source_experiment_memory_id")),
            ]
        )
        + "\n"
    )
    links = ()
    source_experiment_id = payload.get("source_experiment_memory_id")
    if source_experiment_id:
        links = (f"experiment__{source_experiment_id}",)
    return build_knowledge_note(
        entity_type=ENTITY_PROMOTION_DECISION,
        entity_id=memory_id,
        source_record_ids=(memory_id,),
        title=f"Promotion Decision {memory_id}",
        body=body,
        now=now,
        links=links,
        status="PROMOTED" if decision.get("promote") else "NOT_PROMOTED",
        tags={
            "setup_type": str(condition.get("setup_type") or ""),
            "regime": str(condition.get("regime") or ""),
            "status": "PROMOTED" if decision.get("promote") else "NOT_PROMOTED",
        },
    )


# --- 8: system incident ---


def build_system_incident_note(audit_event_row: dict[str, Any], now: datetime) -> KnowledgeNote | None:
    """`audit_event_row` is a real storage/database.py::Database.events()
    row. Only a real EventType.SYSTEM_ERROR row qualifies."""
    if audit_event_row.get("event_type") != "SYSTEM_ERROR":
        return None
    event_id = audit_event_row.get("event_id")
    if not event_id:
        return None
    body = (
        f"# System Incident {event_id}\n\n"
        "Real, canonical source: the real audit_events table "
        "(storage/database.py), event_type == \"SYSTEM_ERROR\".\n\n"
        + _bulleted(
            [
                ("timestamp", audit_event_row.get("timestamp")),
                ("agent", audit_event_row.get("agent")),
                ("output_summary", audit_event_row.get("output_summary")),
                ("source", audit_event_row.get("source")),
            ]
        )
        + "\n"
    )
    return build_knowledge_note(
        entity_type=ENTITY_SYSTEM_INCIDENT,
        entity_id=event_id,
        source_record_ids=(event_id,),
        title=f"System Incident {event_id}",
        body=body,
        now=now,
    )
