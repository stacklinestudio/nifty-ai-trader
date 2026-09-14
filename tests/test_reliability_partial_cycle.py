"""Phase 2 Piece 12, Scenario G: partial-cycle recovery.

`run_cycle` is one synchronous Python call -- a real OS-level "kill mid-
function" cannot be simulated inside a pytest process, so each real
persistence boundary is tested the way this project's own established
convention already does: inject a real failure exactly at that boundary
(tests/_failure_injection.py::FailingDatabase) and confirm (a) the cycle
does not crash, (b) no fabricated success is ever recorded for the
failed step, and (c) everything AFTER that boundary still runs
correctly on the real data that IS available.

The open_position()/_close_position() boundaries ("before execution",
"after execution acknowledgement") are covered by
tests/test_reliability_database_failure.py -- cross-referenced here,
not duplicated.
"""

from __future__ import annotations

from datetime import datetime

from agents.orchestrator import Orchestrator
from config import IST, Settings
from tests._failure_injection import FailingDatabase
from tests.test_multi_trade_sizing import filled_cycle_context

MARKET_TIME = datetime.now(IST).replace(hour=10, minute=0, second=0, microsecond=0)


# --- after market snapshot / signal persistence ---


def test_a_save_signal_failure_does_not_abort_the_cycle_and_is_honestly_unpersisted(tmp_path):
    database = FailingDatabase(tmp_path / "paper.db", fail_method="save_signal", fail_on_call=1)
    database.initialize()
    settings = Settings(database_path=tmp_path / "paper.db")
    orchestrator = Orchestrator(settings, database, dry_run=True)

    cycle = orchestrator.run_cycle(filled_cycle_context())  # must not raise

    assert cycle.order is not None  # the rest of the real cycle still completed normally
    assert database.recent_signals() == []  # honestly unpersisted, never a false "it worked"


# --- after decision ledger persistence ---


def test_a_decision_ledger_persist_failure_leaves_the_cycle_result_honestly_without_a_candidate_id(tmp_path):
    """The core 'no false success' proof for this scenario: when the
    real decision-ledger write genuinely fails, CycleResult.decision_
    ledger_candidate_id must be None -- never a fabricated id pointing
    at a row that was never actually written."""
    from execution.live_context import assemble_context
    from tests.test_decision_ledger import _trend_up_candles

    database = FailingDatabase(
        tmp_path / "paper.db", fail_method="save_decision_ledger_entry", fail_on_call=1
    )
    database.initialize()
    settings = Settings(database_path=tmp_path / "paper.db", signal_threshold=50.0)
    orchestrator = Orchestrator(settings, database, dry_run=True)
    candles, today = _trend_up_candles()
    now = datetime(today.year, today.month, today.day, 9, 30, tzinfo=IST)
    context = assemble_context(candles, [], candles.iloc[-1].close, now, True, settings)

    result = orchestrator.run_cycle(context)  # must not raise

    assert result.decision_ledger_candidate_id is None  # honest -- the real write genuinely failed
    assert database.recent_decision_ledger_entries() == []  # confirmed: no row exists


def test_a_decision_ledger_persist_failure_does_not_prevent_the_rest_of_the_cycle_from_completing(tmp_path):
    database = FailingDatabase(
        tmp_path / "paper.db", fail_method="save_decision_ledger_entry", fail_on_call=1
    )
    database.initialize()
    settings = Settings(database_path=tmp_path / "paper.db")
    orchestrator = Orchestrator(settings, database, dry_run=True)

    cycle = orchestrator.run_cycle(filled_cycle_context())

    assert cycle.order is not None  # a real order can still be placed on the same real data
    assert cycle.thesis is not None


def test_the_next_real_cycle_after_a_decision_ledger_failure_persists_normally(tmp_path):
    """Recovery: the failure was real and one-shot -- the VERY NEXT real
    cycle (matching how a real scheduler naturally retries by evaluating
    the next real market moment, not by literally replaying the failed
    one) persists its own decision-ledger entry normally."""
    from execution.live_context import assemble_context
    from tests.test_decision_ledger import _trend_up_candles

    database = FailingDatabase(
        tmp_path / "paper.db", fail_method="save_decision_ledger_entry", fail_on_call=1
    )
    database.initialize()
    settings = Settings(database_path=tmp_path / "paper.db", signal_threshold=50.0)
    orchestrator = Orchestrator(settings, database, dry_run=True)
    candles, today = _trend_up_candles()
    now = datetime(today.year, today.month, today.day, 9, 30, tzinfo=IST)
    context = assemble_context(candles, [], candles.iloc[-1].close, now, True, settings)
    first = orchestrator.run_cycle(context)
    assert first.decision_ledger_candidate_id is None

    second = orchestrator.run_cycle(context)  # call #2 -- real, unpatched

    assert second.decision_ledger_candidate_id is not None
    assert len(database.recent_decision_ledger_entries()) == 1


# --- after decision artifact (Piece 8's own evidence layer) ---


def test_a_decision_artifact_persist_failure_never_aborts_the_cycle(tmp_path, monkeypatch):
    """Piece 8's own established fail-closed wrap around
    _record_decision_artifact, re-confirmed under Piece 12's own
    adversarial framing -- a genuine exception deep inside evidence
    recording must never propagate out of run_cycle."""
    import agents.orchestrator as orchestrator_module

    settings = Settings(database_path=tmp_path / "paper.db")
    orchestrator = Orchestrator(settings, dry_run=True)

    def _raise(*args, **kwargs):
        raise RuntimeError("simulated real evidence-layer failure")

    monkeypatch.setattr(orchestrator_module, "record_decision_artifact", _raise)

    cycle = orchestrator.run_cycle(filled_cycle_context())  # must not raise

    assert cycle.order is not None  # the real trading decision is completely unaffected
    assert orchestrator.memory.recent(memory_type="decision_artifact", limit=10) == []  # honestly absent


# --- explicit cycle state: no ambiguity about what happened ---


def test_a_no_candidate_cycle_is_never_confused_with_a_persistence_failure(tmp_path):
    """A cycle that legitimately found no candidate must report
    decision_ledger_candidate_id as None for an honest reason (no
    decision_ledger_components were ever supplied), the same observable
    result as a genuine persistence failure -- but never silently
    treated as a 'success.' CycleResult.order is also None, distinct
    from a real persistence-failure case (Scenario D) where a real
    order DID fill. This is the real, existing, minimal supplied_context
    shape (tests/test_orchestrator_dry_run.py's own established
    pattern)."""
    settings = Settings(database_path=tmp_path / "paper.db")
    orchestrator = Orchestrator(settings, dry_run=True)

    cycle = orchestrator.run_cycle({"market_data_fresh": False, "market_open": False})

    assert cycle.order is None
    assert cycle.decision_ledger_candidate_id is None
    assert cycle.validation.decision.value == "REJECT"  # explicit, never ambiguous
