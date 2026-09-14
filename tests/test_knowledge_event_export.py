"""Phase 2 Piece 14, Requirements A/B/D/E: knowledge/event_export.py.

Unit-level tests over the service itself, using hand-built (but
correctly shaped) canonical records -- see
tests/test_knowledge_orchestrator_wiring.py for the real, end-to-end
orchestrator/main.py integration tests (a real trade close, a real
run_cycle regime record, a real SYSTEM_ERROR event, the Piece-12
restart interaction).
"""

from __future__ import annotations

import ast
from datetime import datetime

from config import IST
from integrations.obsidian import ObsidianExporter
from knowledge.event_export import (
    STATUS_EXPORTED,
    STATUS_FAILED_NON_BLOCKING,
    STATUS_SKIPPED_DUPLICATE,
    STATUS_SKIPPED_NO_CANONICAL_RECORD,
    KnowledgeIndexRegistry,
    export_experiment,
    export_hypothesis,
    export_losing_trade,
    export_promotion_decision,
    export_regime,
    export_system_incident,
    export_trade_outcome,
)
from knowledge.index import IndexQuery
from learning.memory import MemoryStore
from learning.trade_outcome import build_trade_outcome_record
from tests.test_trade_outcome import _real_shaped_review_context

NOW = datetime(2026, 9, 10, tzinfo=IST)


def _outcome_record(pnl: float, outcome: str) -> dict:
    return build_trade_outcome_record(_real_shaped_review_context(pnl=pnl, outcome=outcome)).to_dict()


def _ai_experiment_entry(memory_id: str = "exp-1") -> dict:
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
            "requires": [],
        },
    }


def _promotion_entry(memory_id: str = "promo-1") -> dict:
    return {
        "memory_id": memory_id,
        "payload": {
            "condition": {"setup_type": "OPENING_RANGE_BREAKOUT", "regime": "TREND_UP"},
            "structural_evidence": {"has_historical": True, "has_walk_forward": True, "has_out_of_sample": False},
            "outcome_evidence": {"passed": False, "actual_value": 0.6, "sample_size": 5},
            "decision": {"promote": False, "reasons": ["human approval required"]},
            "source_experiment_memory_id": "exp-1",
        },
    }


def _decision_ledger_entry(candidate_id: str = "CAND-20260910-093000-001") -> dict:
    return {
        "candidate_id": candidate_id,
        "regime": "TREND_UP",
        "timestamp": NOW.isoformat(),
        "spot": 24080.0,
        "winning_setup_type": "OPENING_RANGE_BREAKOUT",
        "winning_direction": "CALL",
    }


def _audit_event_row(event_id: str = "evt-1") -> dict:
    return {
        "event_id": event_id, "event_type": "SYSTEM_ERROR", "timestamp": NOW.isoformat(),
        "agent": "orchestrator", "output_summary": "{\"reason\": \"stale_price_during_open_position\"}",
        "source": "system",
    }


# --- F.1-F.7: one real canonical export per entity type ---


def test_export_trade_outcome(tmp_path):
    exporter = ObsidianExporter(str(tmp_path))
    memory = MemoryStore(tmp_path / "memory.db")

    result = export_trade_outcome(exporter, memory, _outcome_record(650.0, "WIN"), NOW)

    assert result.status == STATUS_EXPORTED
    assert result.entity_type == "trade_outcome"
    written = list((tmp_path / "NIFTY AI Trader" / "08-Knowledge" / "trade_outcome").glob("*.md"))
    assert len(written) == 1


def test_export_losing_trade(tmp_path):
    exporter = ObsidianExporter(str(tmp_path))
    memory = MemoryStore(tmp_path / "memory.db")

    result = export_losing_trade(exporter, memory, _outcome_record(-100.0, "LOSS"), NOW)

    assert result.status == STATUS_EXPORTED
    assert result.entity_type == "losing_trade"


def test_losing_trade_export_produces_no_note_for_a_real_win(tmp_path):
    exporter = ObsidianExporter(str(tmp_path))
    memory = MemoryStore(tmp_path / "memory.db")

    result = export_losing_trade(exporter, memory, _outcome_record(650.0, "WIN"), NOW)

    assert result.status == STATUS_SKIPPED_NO_CANONICAL_RECORD
    assert result.entity_id is None


def test_export_hypothesis(tmp_path):
    exporter = ObsidianExporter(str(tmp_path))
    memory = MemoryStore(tmp_path / "memory.db")

    result = export_hypothesis(exporter, memory, _ai_experiment_entry(), NOW)

    assert result.status == STATUS_EXPORTED
    assert result.entity_type == "hypothesis"


def test_export_experiment(tmp_path):
    exporter = ObsidianExporter(str(tmp_path))
    memory = MemoryStore(tmp_path / "memory.db")

    result = export_experiment(exporter, memory, _ai_experiment_entry(), NOW)

    assert result.status == STATUS_EXPORTED
    assert result.entity_type == "experiment"


def test_export_promotion_decision(tmp_path):
    exporter = ObsidianExporter(str(tmp_path))
    memory = MemoryStore(tmp_path / "memory.db")

    result = export_promotion_decision(exporter, memory, _promotion_entry(), NOW)

    assert result.status == STATUS_EXPORTED
    assert result.entity_type == "promotion_decision"


def test_export_regime(tmp_path):
    exporter = ObsidianExporter(str(tmp_path))
    memory = MemoryStore(tmp_path / "memory.db")

    result = export_regime(exporter, memory, _decision_ledger_entry(), NOW)

    assert result.status == STATUS_EXPORTED
    assert result.entity_type == "regime"


def test_export_system_incident(tmp_path):
    exporter = ObsidianExporter(str(tmp_path))
    memory = MemoryStore(tmp_path / "memory.db")

    result = export_system_incident(exporter, memory, _audit_event_row(), NOW)

    assert result.status == STATUS_EXPORTED
    assert result.entity_type == "system_incident"


def test_missing_canonical_record_produces_no_note(tmp_path):
    exporter = ObsidianExporter(str(tmp_path))
    memory = MemoryStore(tmp_path / "memory.db")

    result = export_trade_outcome(exporter, memory, {}, NOW)

    assert result.status == STATUS_SKIPPED_NO_CANONICAL_RECORD
    assert result.entity_id is None
    assert result.content_hash is None
    assert memory.recent(limit=100) == []  # Requirement G: no fabricated audit record


# --- F.8: duplicate export idempotency ---


def test_duplicate_export_is_skipped_and_never_rewrites_the_file(tmp_path):
    exporter = ObsidianExporter(str(tmp_path))
    memory = MemoryStore(tmp_path / "memory.db")
    record = _outcome_record(650.0, "WIN")

    first = export_trade_outcome(exporter, memory, record, NOW)
    assert first.status == STATUS_EXPORTED
    note_path = next((tmp_path / "NIFTY AI Trader" / "08-Knowledge" / "trade_outcome").glob("*.md"))
    note_path.write_text("SENTINEL-UNTOUCHED", encoding="utf-8")

    second = export_trade_outcome(exporter, memory, record, datetime(2099, 1, 1, tzinfo=IST))

    assert second.status == STATUS_SKIPPED_DUPLICATE
    assert second.content_hash == first.content_hash
    assert note_path.read_text(encoding="utf-8") == "SENTINEL-UNTOUCHED"  # never rewritten


# --- F.9: changed-content version behavior ---


def test_changed_content_updates_the_canonical_path_and_preserves_history(tmp_path):
    exporter = ObsidianExporter(str(tmp_path))
    memory = MemoryStore(tmp_path / "memory.db")
    record_v1 = _outcome_record(650.0, "WIN")
    record_v2 = dict(record_v1)
    record_v2["realized_pnl"] = 999.0  # same outcome_id, genuinely different content

    first = export_trade_outcome(exporter, memory, record_v1, NOW)
    second = export_trade_outcome(exporter, memory, record_v2, NOW)

    assert first.content_hash != second.content_hash
    assert second.status == STATUS_EXPORTED
    assert second.version_changed is True
    canonical_path = next((tmp_path / "NIFTY AI Trader" / "08-Knowledge" / "trade_outcome").glob("*.md"))
    assert "999.0" in canonical_path.read_text(encoding="utf-8")  # canonical == latest
    history_dir = tmp_path / "NIFTY AI Trader" / "08-Knowledge" / "trade_outcome" / "_history"
    history_files = sorted(p.name for p in history_dir.glob("*.md"))
    assert len(history_files) == 2  # both real versions permanently preserved
    assert any(first.content_hash[:16] in name for name in history_files)
    assert any(second.content_hash[:16] in name for name in history_files)


# --- F.10: broken vault failure isolation ---


def test_broken_vault_never_raises_and_reports_failed_non_blocking():
    exporter = ObsidianExporter("")  # unconfigured

    result = export_trade_outcome(exporter, None, _outcome_record(650.0, "WIN"), NOW)

    assert result.status == STATUS_FAILED_NON_BLOCKING
    assert result.entity_id is not None  # a real note WAS built, only the write failed


# --- F.11: index failure isolation ---


def test_a_broken_index_registry_never_affects_the_export_result(tmp_path):
    exporter = ObsidianExporter(str(tmp_path))
    memory = MemoryStore(tmp_path / "memory.db")

    class _BrokenRegistry:
        def add(self, note):
            raise RuntimeError("simulated real index failure")

    result = export_trade_outcome(exporter, memory, _outcome_record(650.0, "WIN"), NOW, index_registry=_BrokenRegistry())

    assert result.status == STATUS_EXPORTED  # the real write already succeeded


def test_a_real_working_index_registry_can_find_the_exported_note(tmp_path):
    exporter = ObsidianExporter(str(tmp_path))
    memory = MemoryStore(tmp_path / "memory.db")
    registry = KnowledgeIndexRegistry()

    export_trade_outcome(exporter, memory, _outcome_record(650.0, "WIN"), NOW, index_registry=registry)

    found = registry.query(IndexQuery(entity_type="trade_outcome"))
    assert found.total_matched == 1


# --- F.12: builder failure isolation ---


def test_a_note_builder_exception_is_caught_and_reported_never_raised(tmp_path, monkeypatch):
    exporter = ObsidianExporter(str(tmp_path))
    memory = MemoryStore(tmp_path / "memory.db")

    def _raise(*args, **kwargs):
        raise RuntimeError("simulated real note-builder bug")

    monkeypatch.setattr("knowledge.event_export.build_trade_outcome_note", _raise)

    result = export_trade_outcome(exporter, memory, _outcome_record(650.0, "WIN"), NOW)

    assert result.status == STATUS_FAILED_NON_BLOCKING
    assert "simulated real note-builder bug" in result.reason


# --- F.14: export never mutates canonical DB tables ---


def test_export_never_touches_a_real_database(tmp_path):
    from storage.database import Database

    database = Database(tmp_path / "paper.db")
    database.initialize()
    exporter = ObsidianExporter(str(tmp_path / "vault"))
    memory = MemoryStore(tmp_path / "memory.db")

    export_trade_outcome(exporter, memory, _outcome_record(650.0, "WIN"), NOW)
    export_regime(exporter, memory, _decision_ledger_entry(), NOW)
    export_system_incident(exporter, memory, _audit_event_row(), NOW)

    assert database.events() == []
    assert database.recent_decision_ledger_entries() == []
    assert database.open_positions() == []


# --- F.16/F.17: never calls AI, never places an order (behavioral, in addition
# to tests/test_knowledge_safety.py's structural AST proof) ---


def test_event_export_module_has_no_ai_or_order_placement_side_effects():
    with open("knowledge/event_export.py", encoding="utf-8") as handle:
        source = handle.read()
        tree = ast.parse(source)
    called_names = {
        node.func.id for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert not ({"eval", "exec", "compile"} & called_names)
    assert "AIRouter" not in source
    assert "place_order" not in source
