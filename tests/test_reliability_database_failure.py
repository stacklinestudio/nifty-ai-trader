"""Phase 2 Piece 12, Scenario D: database failure handling.

Real persistence layer is SQLite (a local file), not a networked
database -- failure is modeled as realistic SQLite failure modes (file
lock contention via a real competing connection, a real raised
exception mid-call, a real corrupted row) per this piece's own brief,
not a network outage/reconnect pattern.

Covers the three real, concrete bugs this piece's own audit found and
fixed in agents/orchestrator.py (open_position/supervise_once's
save_open_position, _close_position's close_open_position -- all three
were completely unwrapped before this piece).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

import pytest

from agents.orchestrator import Orchestrator
from config import IST, Settings
from storage.database import Database
from tests._failure_injection import FailingDatabase, real_sqlite_exclusive_lock, row_count
from tests.test_multi_trade_sizing import filled_cycle_context

MARKET_TIME = datetime.now(IST).replace(hour=10, minute=0, second=0, microsecond=0)


def _opened_orchestrator(database, settings):
    orchestrator = Orchestrator(settings, database, dry_run=True)
    cycle = orchestrator.run_cycle(filled_cycle_context())
    assert cycle.order is not None
    return orchestrator, cycle


# --- open_position() persistence failure ---


def test_open_position_db_failure_does_not_crash_and_is_honestly_unpersisted(tmp_path):
    database = FailingDatabase(tmp_path / "paper.db", fail_method="save_open_position", fail_on_call=1)
    database.initialize()
    settings = Settings(database_path=tmp_path / "paper.db")
    orchestrator, cycle = _opened_orchestrator(database, settings)

    state = orchestrator.open_position(cycle, now=MARKET_TIME)  # must not raise

    assert state is not None  # the real fill already happened -- state is still returned for in-process use
    assert database.open_positions() == []  # honestly unpersisted -- never a false "it worked"


def test_open_position_recovers_normally_once_the_database_returns(tmp_path):
    """The failure is real and one-shot (fail_on_call=1) -- a SECOND
    real save_open_position call (e.g. the tick-refresh inside
    supervise_once) must persist normally, proving recovery once the
    database is available again."""
    database = FailingDatabase(tmp_path / "paper.db", fail_method="save_open_position", fail_on_call=1)
    database.initialize()
    settings = Settings(database_path=tmp_path / "paper.db")
    orchestrator, cycle = _opened_orchestrator(database, settings)
    state = orchestrator.open_position(cycle, now=MARKET_TIME)  # call #1 -- the injected failure
    assert database.open_positions() == []

    hold_price = (state.thesis.entry + state.thesis.target) / 2
    orchestrator.supervise_once(state, hold_price, MARKET_TIME + timedelta(minutes=1))  # call #2 -- real, unpatched

    assert len(database.open_positions()) == 1  # persisted successfully once the database "returned"


# --- supervise_once() tick-refresh persistence failure ---


def test_supervise_once_tick_refresh_db_failure_does_not_crash_position_stays_supervised(tmp_path):
    database = FailingDatabase(tmp_path / "paper.db", fail_method="save_open_position", fail_on_call=2)
    database.initialize()
    settings = Settings(database_path=tmp_path / "paper.db")
    orchestrator, cycle = _opened_orchestrator(database, settings)
    state = orchestrator.open_position(cycle, now=MARKET_TIME)  # call #1 -- succeeds
    assert database.open_positions() != []

    # A real hold tick (no exit) -- call #2 to save_open_position, the
    # injected failure -- must not raise, and supervision must continue
    # correctly afterward.
    hold_price = (state.thesis.entry + state.thesis.target) / 2
    result = orchestrator.supervise_once(state, hold_price, MARKET_TIME + timedelta(minutes=1))
    assert result.should_exit is False

    # A later real tick (call #3, past the one-shot failure) persists normally again.
    result2 = orchestrator.supervise_once(state, hold_price, MARKET_TIME + timedelta(minutes=2))
    assert result2.should_exit is False


# --- _close_position()'s close_open_position persistence failure ---


def test_close_position_db_failure_still_records_the_real_close_everywhere_else(tmp_path):
    database = FailingDatabase(tmp_path / "paper.db", fail_method="close_open_position", fail_on_call=1)
    database.initialize()
    settings = Settings(database_path=tmp_path / "paper.db")
    orchestrator, cycle = _opened_orchestrator(database, settings)
    state = orchestrator.open_position(cycle, now=MARKET_TIME)
    before_events = len(database.events())

    orchestrator.supervise_once(state, state.thesis.target, MARKET_TIME + timedelta(minutes=1))  # must not raise

    # The real close's OTHER consequences all still happened, even though
    # the open_positions row could not be deleted:
    assert orchestrator.limits.trades == 1
    assert orchestrator.limits.realized_pnl > 0  # TAKE_PROFIT, real positive pnl
    assert len(database.events()) > before_events  # the real exit event was still recorded
    trades = orchestrator.memory.recent(memory_type="trade", limit=10)
    assert len(trades) == 1  # review_trade / the learning pipeline still ran


def test_close_position_db_failure_leaves_a_documented_stale_open_positions_row(tmp_path):
    """The known, documented consequence of the scenario above: the
    open_positions row could not be deleted, so it is genuinely stale.
    This is not silently hidden -- proven directly here."""
    database = FailingDatabase(tmp_path / "paper.db", fail_method="close_open_position", fail_on_call=1)
    database.initialize()
    settings = Settings(database_path=tmp_path / "paper.db")
    orchestrator, cycle = _opened_orchestrator(database, settings)
    state = orchestrator.open_position(cycle, now=MARKET_TIME)

    orchestrator.supervise_once(state, state.thesis.target, MARKET_TIME + timedelta(minutes=1))

    stale_rows = database.open_positions()
    assert len(stale_rows) == 1
    assert stale_rows[0]["order_id"] == state.entry_order_id


# --- real SQLite lock contention ---


def test_a_real_competing_exclusive_lock_produces_a_real_operational_error(tmp_path):
    db_path = tmp_path / "paper.db"
    database = Database(db_path)
    database.initialize()
    before = row_count(db_path, "signals")

    from storage.models import SignalRecord

    with real_sqlite_exclusive_lock(db_path), pytest.raises(sqlite3.OperationalError):
        database.save_signal(SignalRecord(MARKET_TIME, "CALL", 80.0, {}))

    after_locked = row_count(db_path, "signals")
    assert after_locked == before  # a real failed write leaves no partial row -- real atomicity


def test_the_database_recovers_once_the_real_lock_is_released(tmp_path):
    db_path = tmp_path / "paper.db"
    database = Database(db_path)
    database.initialize()

    from storage.models import SignalRecord

    with real_sqlite_exclusive_lock(db_path), pytest.raises(sqlite3.OperationalError):
        database.save_signal(SignalRecord(MARKET_TIME, "CALL", 80.0, {}))

    # Real lock released (the `with` block above exited) -- a real write now succeeds.
    database.save_signal(SignalRecord(MARKET_TIME, "CALL", 80.0, {}))
    assert row_count(db_path, "signals") == 1


# --- no duplicate records on retry ---


def test_retrying_save_open_position_with_the_same_order_id_never_duplicates(tmp_path):
    """The real, already-existing INSERT OR REPLACE upsert semantics
    (storage/database.py) -- a caller-level retry after a transient
    failure is safe by construction, proven directly here."""
    db_path = tmp_path / "paper.db"
    database = Database(db_path)
    database.initialize()

    database.save_open_position("order-1", MARKET_TIME.isoformat(), {"x": 1})
    database.save_open_position("order-1", MARKET_TIME.isoformat(), {"x": 2})  # a real retry

    rows = database.open_positions()
    assert len(rows) == 1
    assert rows[0]["state"]["x"] == 2  # the real retry's own data wins, never two rows


def test_retrying_save_decision_ledger_entry_with_a_genuine_duplicate_candidate_id_raises_not_overwrites(tmp_path):
    """Unlike open_positions, decision_ledger is immutable evidence -- a
    genuine retry with the SAME candidate_id must raise, never silently
    overwrite real prior evidence (storage/database.py's own docstring)."""
    from execution.decision_ledger import build_market_state_snapshot
    from intelligence.market_regime import Regime

    db_path = tmp_path / "paper.db"
    database = Database(db_path)
    database.initialize()
    kwargs = {
        "now": MARKET_TIME, "spot": 24080.0,
        "features": {"ema_fast": 1, "ema_slow": 1, "close": 24080.0, "vwap": 24080.0, "atr": 5.0, "momentum": 0.0},
        "regime": Regime.TREND_UP, "trend_direction": "CALL", "gap_pct": 0.0,
        "option_quotes": [], "previous_option_quotes": [], "global_context": [], "news_items": [],
        "setups_evaluated": (), "winning_setup_type": "OPENING_RANGE_BREAKOUT", "winning_direction": "CALL",
    }
    snapshot = build_market_state_snapshot(candidate_id="CAND-REPLAY-001", **kwargs)
    database.save_decision_ledger_entry(snapshot)

    with pytest.raises(sqlite3.IntegrityError):
        database.save_decision_ledger_entry(snapshot)  # a real replay of the same candidate_id

    assert row_count(db_path, "decision_ledger") == 1
