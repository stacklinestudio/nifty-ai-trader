"""Phase 2 Piece 12, Scenario C: process restart.

Extensive existing coverage already proves the individual pieces
(tests/test_orchestrator_resume.py: DailyLimits/realized_pnl survive a
restart, stopped_out_today survives, a genuinely new day starts fresh,
corrupted state fails closed, repeated recovery is idempotent, the real
RiskAgent/DailyLimits object-identity fix, a new-day reset). This file
adds the genuinely NEW, more adversarial scenarios this piece's own
audit found were not yet covered: several real restart conditions
occurring SIMULTANEOUSLY, and what happens when the database itself is
unavailable at the moment of restart/recovery (Step 1's own instruction:
confirm the existing fixes still hold under more adversarial testing,
report rather than silently patch around any fragility found).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

import pytest

from agents.orchestrator import Orchestrator
from config import IST, Settings
from execution.process_lock import AlreadyRunningError, ProcessLock
from execution.session_state import RestartDiagnosis
from storage.database import Database
from tests._failure_injection import real_sqlite_exclusive_lock
from tests.test_multi_trade_sizing import filled_cycle_context

MARKET_TIME = datetime.now(IST).replace(hour=10, minute=0, second=0, microsecond=0)


def _distinct_open_position(order_id: str, now: datetime):
    """A real PositionState for a DIFFERENT setup_type than
    filled_cycle_context() produces -- built and persisted directly
    (bypassing run_cycle/open_position, which this test doesn't need for
    its second position) specifically so it can coexist with a same-day
    stop-out from filled_cycle_context()'s own setup_type without
    tripping the real re-entry guard (_blocked_reentry), which is a
    separate, already-covered concern (tests/test_multi_trade_sizing.py
    ::test_reentry_blocked_after_same_direction_setup_and_regime_stop_out),
    not what THIS test is about."""
    from agents.contracts import TradeCandidate, TradeThesis
    from execution.position_supervisor import PositionState

    candidate = TradeCandidate(
        "CALL", "MOMENTUM_CONTINUATION", "NIFTY", 82.0, ("real evidence",), (),
        (100.0, 100.5), (92.0, 92.5), (114.0, 115.0),
    )
    thesis = TradeThesis(candidate, "NIFTY24CE", 100.0, 92.0, 114.0, 25, 200.0, 82.0, ("real evidence",), ())
    return PositionState.opening(
        thesis, now, None, None, "BULLISH", {}, order_id, None, (), None, None
    )


def test_a_restart_with_an_open_position_partial_limits_and_a_stop_out_all_at_once(tmp_path):
    """The real, combined adversarial case: not one restart condition in
    isolation, but all three genuinely true at the same time -- proving
    they don't interfere with each other's recovery."""
    settings = Settings(database_path=tmp_path / "paper.db")
    db = Database(settings.database_path)
    db.initialize()
    first = Orchestrator(settings, db, dry_run=True, now=MARKET_TIME)

    stop_out_cycle = first.run_cycle(filled_cycle_context())
    stop_out_state = first.open_position(stop_out_cycle, now=MARKET_TIME)
    first.supervise_once(stop_out_state, stop_out_state.thesis.stop - 0.5, MARKET_TIME + timedelta(minutes=1))

    open_state = _distinct_open_position("order-distinct-1", MARKET_TIME + timedelta(minutes=2))
    db.save_open_position(open_state.entry_order_id, open_state.opened_at.isoformat(), _to_dict(open_state))
    first.limits.register_open()  # the real, matching in-memory mutation a genuine second entry would also make
    first._persist_session_state(MARKET_TIME + timedelta(minutes=2))

    assert first.limits.trades == 2  # one stopped-out, one still open
    assert len(db.open_positions()) == 1

    # Real restart -- a fresh process, same real database, same real day.
    second = Orchestrator(settings, db, dry_run=True, now=MARKET_TIME + timedelta(minutes=5))

    assert second.limits.trades == first.limits.trades  # partial limits recovered
    assert second.limits.realized_pnl == pytest.approx(first.limits.realized_pnl)
    assert second.restart_diagnosis is RestartDiagnosis.INTERRUPTED_WITH_OPEN_POSITION
    recovered = second.recover_open_positions()
    assert len(recovered) == 1
    assert recovered[0].entry_order_id == "order-distinct-1"
    # The real re-entry guard from the earlier stop-out survives the restart too.
    candidate = stop_out_cycle.thesis.candidate
    assert (candidate.direction, candidate.setup_type, stop_out_state.entry_regime) in second._stopped_out_today
    assert second._blocked_reentry(stop_out_cycle.thesis, stop_out_state.entry_regime) is True


def _to_dict(state):
    from execution.position_persistence import position_state_to_dict

    return position_state_to_dict(state)


def test_corrupted_session_state_still_correctly_recovers_a_genuinely_open_position(tmp_path):
    """A corrupted daily_metrics row must fail closed on LIMITS (Piece
    6's own guarantee), but must NOT prevent recover_open_positions
    from still finding a genuinely open real position -- these are two
    independent real recovery paths, proven here to not interfere."""
    settings = Settings(database_path=tmp_path / "paper.db")
    db = Database(settings.database_path)
    db.initialize()
    first = Orchestrator(settings, db, dry_run=True, now=MARKET_TIME)
    cycle = first.run_cycle(filled_cycle_context())
    state = first.open_position(cycle, now=MARKET_TIME)
    assert len(db.open_positions()) == 1

    with sqlite3.connect(str(settings.database_path)) as conn:
        conn.execute(
            "UPDATE daily_metrics SET payload = ? WHERE date = ?",
            ('{"session_date": "not valid: trades missing"}', MARKET_TIME.date().isoformat()),
        )

    second = Orchestrator(settings, db, dry_run=True, now=MARKET_TIME + timedelta(minutes=5))

    assert second.restart_diagnosis is RestartDiagnosis.CORRUPTED_STATE
    assert second.limits.can_open() is False  # fails closed on new entries
    recovered = second.recover_open_positions()
    assert len(recovered) == 1
    assert recovered[0].entry_order_id == state.entry_order_id  # still recovers the real open position


def test_orchestrator_construction_fails_loudly_when_the_database_is_genuinely_locked_at_startup(tmp_path):
    """Step 1/Step 4's own adversarial question: what happens if the
    database itself is unavailable at the exact moment of restart? The
    real, current, and CORRECT behavior: load_session_state/
    open_positions() are unwrapped reads inside Orchestrator.__init__,
    so a real lock genuinely propagates and construction raises --
    never silently proceeding as if today's real state were fresh/
    empty. This is the right fail-closed behavior (no cycle can ever
    run, so no unsafe order can ever be placed), not a bug -- confirmed
    and documented here, not silently patched around."""
    settings = Settings(database_path=tmp_path / "paper.db")
    db = Database(settings.database_path)
    db.initialize()

    with real_sqlite_exclusive_lock(settings.database_path), pytest.raises(sqlite3.OperationalError):
        Orchestrator(settings, db, dry_run=True, now=MARKET_TIME)

    # Real recovery once the lock is released.
    orchestrator = Orchestrator(settings, db, dry_run=True, now=MARKET_TIME)
    assert orchestrator.restart_diagnosis is RestartDiagnosis.FIRST_RUN_TODAY


def test_repeated_restarts_in_a_row_never_compound_the_recovered_limits(tmp_path):
    """A real crash-loop (restart, restart, restart, same real day) must
    keep recovering the SAME real trades/realized_pnl each time, never
    accumulating across restarts themselves."""
    settings = Settings(database_path=tmp_path / "paper.db")
    db = Database(settings.database_path)
    db.initialize()
    first = Orchestrator(settings, db, dry_run=True, now=MARKET_TIME)
    cycle = first.run_cycle(filled_cycle_context())
    state = first.open_position(cycle, now=MARKET_TIME)
    first.supervise_once(state, state.thesis.target, MARKET_TIME + timedelta(minutes=1))
    expected_trades, expected_pnl = first.limits.trades, first.limits.realized_pnl

    for i in range(5):
        restarted = Orchestrator(settings, db, dry_run=True, now=MARKET_TIME + timedelta(minutes=2 + i))
        assert restarted.limits.trades == expected_trades
        assert restarted.limits.realized_pnl == pytest.approx(expected_pnl)


# --- ProcessLock: stale-PID takeover (a real crash's real consequence) ---


def test_process_lock_allows_takeover_after_a_real_crashed_pid(tmp_path):
    lock_path = tmp_path / "paper.db.lock"
    # A real, genuinely-dead PID -- 999999 is astronomically unlikely to
    # be a real running process on any real machine; os.kill(pid, 0)
    # against it raises OSError, which ProcessLock treats as "stale."
    lock_path.write_text("999999")

    lock = ProcessLock(lock_path)
    lock.acquire()  # must not raise -- a real crash's lock is safely taken over

    assert lock_path.read_text().strip() != "999999"
    lock.release()


def test_process_lock_refuses_a_genuinely_live_concurrent_process(tmp_path):
    lock_path = tmp_path / "paper.db.lock"
    import os

    lock_path.write_text(str(os.getpid()))  # this real, live test process's own real PID

    lock = ProcessLock(lock_path)
    with pytest.raises(AlreadyRunningError):
        lock.acquire()
