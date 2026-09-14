"""Phase 2 Piece 12, Scenario F: health gate degradation.

Individual check trigger conditions (kite_connection, ai_provider,
option_tick_capture, instrument_archive, data_completeness,
notifications, risk_and_broker) are already covered by
tests/test_system_health_gate.py. This file covers the cross-cutting
reliability questions this piece's own audit found needed a real,
direct answer:

CONFIRMED FINDING (monitoring/system_health_gate.py's own module
docstring, verified structurally below, not assumed): the gate is a
REPORTING tool only. It is never imported by agents/orchestrator.py or
any agent -- RiskAgent/ExecutionAgent/trade decisions are structurally
independent of gate status. The ONE real exception is main.py::
start_day's own outer sequencing: a failed kite_connection check stops
the whole real sequence (the scheduler never even starts); every OTHER
BLOCKED condition is an explicit, documented, pre-existing decision
(Brief 23) to continue anyway, observing the real gate before deciding
whether to hard-block. This is not a bug for this piece to fix --
Piece 12's own scope is failure-injection and recovery VALIDATION, not
a change to execution/trading behavior. Reported here plainly, tested
precisely as it actually behaves.
"""

from __future__ import annotations

import ast

from config import Settings
from monitoring.system_health_gate import GateCheck, GateReport

# --- structural proof: the gate cannot influence a trading decision ---


def test_agents_orchestrator_never_imports_the_health_gate_module():
    """Structural proof (the same technique tests/test_obsidian_write_
    only.py already uses for its own boundary) that RiskAgent/
    ExecutionAgent/TradeBuilderAgent cannot possibly consult, let alone
    bypass, the health gate -- the whole module is never imported."""
    with open("agents/orchestrator.py", encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    assert not any("system_health_gate" in name for name in imported)


def test_agents_trading_agents_never_imports_the_health_gate_module():
    with open("agents/trading_agents.py", encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    assert not any("system_health_gate" in name for name in imported)


# --- start_day's real, documented, narrow enforcement ---


def test_a_failed_kite_connection_check_stops_start_day_before_the_scheduler_ever_runs():
    from main import start_day

    scheduler_calls = []
    gate = GateReport(
        "BLOCKED",
        (GateCheck("kite_connection", "FAIL", "real session invalid"),),
    )

    result = start_day(
        Settings(),
        gate=gate,
        archive_runner=lambda s: None,
        capture_starter=lambda *a, **k: None,
        scheduler_runner=lambda s: scheduler_calls.append(1),
        dashboard_starter=lambda s: None,
        report_generator=lambda *a, **k: None,
    )

    assert result["stopped_after_gate"] is True
    assert scheduler_calls == []  # the real scheduler never ran -- no cycle, no order, possible


def test_a_blocked_gate_for_any_other_reason_does_not_stop_start_day():
    """The real, documented, pre-existing (Brief 23) behavior -- every
    OTHER FAIL is observed and notified, but does not stop the real
    sequence. Tested precisely as it actually behaves, not assumed."""
    from main import start_day

    scheduler_calls = []
    gate = GateReport(
        "BLOCKED",
        (
            GateCheck("kite_connection", "OK", "real session valid"),
            GateCheck("ai_provider", "FAIL", "AI provider unavailable"),
            GateCheck("notifications", "FAIL", "unreachable"),
        ),
    )

    result = start_day(
        Settings(),
        gate=gate,
        archive_runner=lambda s: None,
        capture_starter=lambda *a, **k: None,
        scheduler_runner=lambda s: scheduler_calls.append(1),
        dashboard_starter=lambda s: None,
        report_generator=lambda *a, **k: None,
    )

    assert result["stopped_after_gate"] is False
    assert scheduler_calls == [1]  # the real scheduler DOES still run -- the documented, current behavior


def test_a_ready_gate_runs_the_full_sequence_normally():
    from main import start_day

    scheduler_calls = []
    gate = GateReport("READY", (GateCheck("kite_connection", "OK", "real session valid"),))

    result = start_day(
        Settings(),
        gate=gate,
        archive_runner=lambda s: None,
        capture_starter=lambda *a, **k: None,
        scheduler_runner=lambda s: scheduler_calls.append(1),
        dashboard_starter=lambda s: None,
        report_generator=lambda *a, **k: None,
    )

    assert result["stopped_after_gate"] is False
    assert scheduler_calls == [1]


# --- open-position supervision remains safe regardless of gate status ---


def test_orchestrator_has_no_gate_parameter_at_all_structural_independence():
    """Orchestrator.__init__ never accepts, stores, or reads a gate
    object -- position supervision (already-open positions) is
    structurally incapable of being affected by gate status, since
    there is no code path for it to even reach the gate."""
    import inspect

    from agents.orchestrator import Orchestrator

    params = inspect.signature(Orchestrator.__init__).parameters
    assert "gate" not in params
    assert "health_gate" not in params


# --- the dashboard correctly reports the degraded state (Piece 11's own machinery) ---


def test_the_dashboard_correctly_reports_a_blocked_gate(tmp_path):
    from datetime import date

    from monitoring.live_status_server import build_dashboard_view
    from storage.database import Database

    settings = Settings(database_path=tmp_path / "paper.db")
    database = Database(settings.database_path)
    database.initialize()
    blocked_gate = GateReport(
        "BLOCKED", (GateCheck("kite_connection", "FAIL", "real session invalid"),)
    )

    view = build_dashboard_view(settings, database, gate=blocked_gate, today=date(2026, 9, 10))

    assert view["gate"].verdict == "BLOCKED"
    assert view["kite_status"].status == "FAIL"


def test_the_dashboard_correctly_reports_a_ready_gate(tmp_path):
    from datetime import date

    from monitoring.live_status_server import build_dashboard_view
    from storage.database import Database

    settings = Settings(database_path=tmp_path / "paper.db")
    database = Database(settings.database_path)
    database.initialize()
    ready_gate = GateReport("READY", (GateCheck("kite_connection", "OK", "real session valid"),))

    view = build_dashboard_view(settings, database, gate=ready_gate, today=date(2026, 9, 10))

    assert view["gate"].verdict == "READY"
