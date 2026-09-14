"""Phase 2 Piece 12, Scenario E: duplicate/replay protection.

Confirms the real, already-existing dedup mechanisms this project has
at each layer: PaperBroker's in-process order fingerprint, audit_events'
real INSERT OR IGNORE on event_id, decision_ledger's real PK collision
raise, and Piece 9's auto_promotion_pipeline idempotency (re-derived
fresh from durable storage every call, never in-memory tracking).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

import pytest

from config import IST
from events.bus import EventBus
from events.contracts import Event, EventType
from execution.paper_broker import PaperBroker
from storage.database import Database

NOW = datetime(2026, 9, 10, 10, 0, 0, tzinfo=IST)


# --- duplicate order ---


def test_an_exact_duplicate_order_is_rejected_by_the_real_fingerprint():
    broker = PaperBroker()
    broker.place_order("NIFTY24CE", "BUY", 25, 100.0, NOW, "ENTRY")

    with pytest.raises(ValueError, match="Duplicate order prevented"):
        broker.place_order("NIFTY24CE", "BUY", 25, 100.0, NOW, "ENTRY")  # a real, exact replay

    assert len(broker.orders) == 1  # no duplicate order was created


def test_the_same_symbol_at_a_genuinely_different_real_timestamp_is_not_a_duplicate():
    """A real, distinct second trade the same day must not be falsely
    rejected -- Brief 6's own real fix (fingerprint keys on the full
    timestamp, not just the date)."""
    from datetime import timedelta

    broker = PaperBroker()
    broker.place_order("NIFTY24CE", "BUY", 25, 100.0, NOW, "ENTRY")
    broker.place_order("NIFTY24CE", "BUY", 25, 100.0, NOW + timedelta(hours=1), "ENTRY")

    assert len(broker.orders) == 2


# --- duplicate event ---


def test_the_event_bus_itself_ignores_an_exact_duplicate_event_object():
    published = []
    bus = EventBus(audit_sink=published.append)
    event = Event(EventType.SIGNAL_CREATED, "signal_hunter", NOW)

    first = bus.publish(event)
    second = bus.publish(event)  # the SAME real object, republished -- a real in-process replay

    assert first is True
    assert second is False
    assert len(published) == 1  # never reaches the audit sink twice


def test_the_real_audit_events_table_ignores_a_genuine_duplicate_event_id_across_a_fresh_bus(tmp_path):
    """A real, durable replay -- a FRESH EventBus (e.g. a new process,
    empty in-memory _seen set) attempting to persist an event whose
    event_id already exists in the real database (e.g. a retried,
    already-partially-processed write). storage/database.py's own real
    INSERT OR IGNORE on the event_id primary key is what actually
    protects this, independent of any one EventBus instance's memory."""
    db_path = tmp_path / "paper.db"
    database = Database(db_path)
    database.initialize()
    event = Event(EventType.SIGNAL_CREATED, "signal_hunter", NOW, event_id="replayed-event-1")

    database.save_event(event)
    database.save_event(event)  # a real replay against a fresh call, same real event_id

    with sqlite3.connect(db_path) as conn:
        (count,) = conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_id = ?", ("replayed-event-1",)
        ).fetchone()
    assert count == 1


def test_a_fresh_event_bus_replaying_an_already_persisted_event_id_still_only_persists_once(tmp_path):
    """The real, combined, end-to-end proof: a genuinely NEW EventBus
    (a fresh process's own in-memory _seen set, empty) publishing an
    event whose id was ALREADY durably saved by a prior process. The
    bus itself does not know about the prior save (in-memory only), but
    the real audit_sink -> Database.save_event's own PK protection still
    prevents a duplicate DURABLE record."""
    db_path = tmp_path / "paper.db"
    database = Database(db_path)
    database.initialize()
    event = Event(EventType.SIGNAL_CREATED, "signal_hunter", NOW, event_id="replayed-event-2")
    database.save_event(event)  # simulates a PRIOR process already having durably recorded this

    fresh_bus = EventBus(audit_sink=database.save_event)  # simulates a NEW process, empty _seen
    published = fresh_bus.publish(event)  # a real replay of the same event_id

    assert published is True  # the fresh bus's own in-memory check has no record of it -- correctly processes it once
    with sqlite3.connect(db_path) as conn:
        (count,) = conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_id = ?", ("replayed-event-2",)
        ).fetchone()
    assert count == 1  # but the real durable row is still never duplicated


# --- duplicate decision ledger / decision artifact / learning event ---


def test_a_replayed_decision_ledger_candidate_id_is_rejected_never_silently_overwritten(tmp_path):
    from execution.decision_ledger import build_market_state_snapshot
    from intelligence.market_regime import Regime

    db_path = tmp_path / "paper.db"
    database = Database(db_path)
    database.initialize()
    kwargs = {
        "now": NOW, "spot": 24080.0,
        "features": {"ema_fast": 1, "ema_slow": 1, "close": 24080.0, "vwap": 24080.0, "atr": 5.0, "momentum": 0.0},
        "regime": Regime.TREND_UP, "trend_direction": "CALL", "gap_pct": 0.0,
        "option_quotes": [], "previous_option_quotes": [], "global_context": [], "news_items": [],
        "setups_evaluated": (), "winning_setup_type": "OPENING_RANGE_BREAKOUT", "winning_direction": "CALL",
    }
    original = build_market_state_snapshot(candidate_id="CAND-REPLAY-999", **kwargs)
    database.save_decision_ledger_entry(original)
    stored_before = database.decision_ledger_entry("CAND-REPLAY-999")

    replay = build_market_state_snapshot(candidate_id="CAND-REPLAY-999", spot=99999.0, **{k: v for k, v in kwargs.items() if k != "spot"})
    with pytest.raises(sqlite3.IntegrityError):
        database.save_decision_ledger_entry(replay)

    stored_after = database.decision_ledger_entry("CAND-REPLAY-999")
    assert stored_after == stored_before  # the real original record is completely unchanged
    assert stored_after["spot"] == 24080.0  # never overwritten by the replay's different value


def test_a_replayed_decision_artifact_correlation_id_produces_two_real_but_independently_immutable_records(tmp_path):
    """Unlike decision_ledger (PK-constrained), evidence/decision_
    artifact.py's DecisionArtifact records are keyed by their OWN fresh
    artifact_id (never the caller-supplied decision_ledger_id) --
    replaying the same decision_ledger_id twice genuinely produces two
    separate, real, independently-immutable evidence records (each
    still traceable back to the same real candidate), never a silent
    overwrite of the first. Proven directly, not assumed."""
    from datetime import datetime as dt

    from evidence.decision_artifact import build_decision_artifact, record_decision_artifact
    from learning.memory import MemoryStore

    memory = MemoryStore(tmp_path / "memory.db")
    now = dt(2026, 9, 10, 10, 0, tzinfo=IST)
    first = build_decision_artifact(now, "v2", {}, decision_ledger_id="CAND-REPLAY-1")
    second = build_decision_artifact(now, "v2", {}, decision_ledger_id="CAND-REPLAY-1")  # a real replay
    record_decision_artifact(memory, first, now)
    record_decision_artifact(memory, second, now)

    stored = memory.recent(memory_type="decision_artifact", limit=10)
    assert len(stored) == 2
    assert stored[0]["payload"]["artifact_id"] != stored[1]["payload"]["artifact_id"]
    assert {s["payload"]["decision_ledger_id"] for s in stored} == {"CAND-REPLAY-1"}


def test_piece_9_auto_promotion_idempotency_survives_a_replayed_run_call(tmp_path):
    """Piece 9's own real, already-tested idempotency mechanism
    (learning/auto_promotion_pipeline.py) -- re-derived fresh from
    durable storage every call, so replaying the SAME real run call
    twice against the same real memory/settings never re-evaluates an
    already-processed experiment. Re-confirmed here under this piece's
    own replay framing (see tests/test_auto_promotion_pipeline.py's own
    dedicated coverage for the original proof)."""
    from datetime import date

    from config import Settings
    from learning.auto_promotion_pipeline import run_automatic_promotion_cycle
    from learning.experiment_manager import Experiment, create_experiment
    from learning.hypothesis import HypothesisCondition
    from learning.memory import MemoryStore
    from tests.test_daily_walk_forward import _continuous_trending_days

    memory = MemoryStore(tmp_path / "memory.db")
    condition = HypothesisCondition("win_rate", "OPENING_RANGE_BREAKOUT", "TREND_UP", ">=", 0.5, 1000, "test")
    create_experiment(
        memory,
        Experiment("AI hypothesis: replay test", {"source": "ai_proposed", "hypothesis_condition": condition.to_dict()}, "v2"),
        NOW,
    )
    candles = _continuous_trending_days(date(2026, 8, 3), 3, 24000.0, 1.0)
    settings = Settings(signal_threshold=50.0, database_path=tmp_path / "settings.db")

    first_run = run_automatic_promotion_cycle(settings, candles, memory, NOW)
    replayed_run = run_automatic_promotion_cycle(settings, candles, memory, NOW)  # a real replay of the same call

    assert first_run.total_pending_before_run == 1
    assert replayed_run.total_pending_before_run == 0  # already processed -- never re-evaluated
