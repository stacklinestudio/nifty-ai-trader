"""Phase 2 Piece 21: execution isolation and the DRAFT-never-live rule.

- PaperBroker is the only broker any production module calls.
- The dormant live adapter (execution/kite_executor.py) is imported by no
  production module, and even if wired in later it refuses unless live
  execution is explicitly allowed AND the strategy is PROMOTED. A DRAFT
  strategy can therefore never reach a real broker merely because it can
  run in paper mode.
- KILL_SWITCH is the existing deterministic control for STAGE 2 (market-data
  observation without orders): every order is refused with an audited reason
  while the rest of the live decision path still runs.
"""

from __future__ import annotations

import ast
import dataclasses
import sqlite3
from datetime import time
from pathlib import Path

import pytest

from config import Settings
from execution.kite_executor import KiteExecutor
from strategy.registry import STATUS_DRAFT, STATUS_PROMOTED, STATUS_REJECTED, STATUS_VALIDATED
from tests._network_guard import block_real_network  # noqa: F401 - autouse guard

REPO = Path(__file__).resolve().parent.parent
PRODUCTION_PACKAGES = ("agents", "ai", "backtest", "data", "evidence", "execution", "intelligence", "knowledge",
                       "learning", "monitoring", "notifications", "reports", "research", "risk", "storage",
                       "strategy", "auth", "demo", "ops")


def _production_files():
    yield REPO / "main.py"
    for pkg in PRODUCTION_PACKAGES:
        if (REPO / pkg).is_dir():
            yield from (REPO / pkg).rglob("*.py")


class _RecordingKite:
    def __init__(self):
        self.calls = []

    def place_order(self, **kwargs):
        self.calls.append(kwargs)
        return "LIVE-ORDER"


def _live_settings(**kw) -> Settings:
    return dataclasses.replace(Settings(), **{"trading_mode": "live", "live_trading_enabled": True,
                                              "kill_switch": False, **kw})


def test_no_production_module_imports_the_live_adapter():
    offenders = []
    for path in _production_files():
        if path.name == "kite_executor.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.endswith("kite_executor"):
                offenders.append(str(path))
            if isinstance(node, ast.Import) and any(a.name.endswith("kite_executor") for a in node.names):
                offenders.append(str(path))
    assert offenders == []


def test_every_production_order_call_goes_to_the_paper_broker():
    calls = []
    for path in _production_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "place_order":
                calls.append((path.relative_to(REPO).as_posix(), ast.unparse(node.func.value)))
    allowed = {("agents/orchestrator.py", "self.paper_broker"), ("agents/trading_agents.py", "self.paper_broker"),
               ("execution/kite_executor.py", "self.kite")}
    assert set(calls) <= allowed, set(calls) - allowed


def test_default_and_paper_settings_never_allow_live_execution():
    assert Settings().live_execution_allowed is False
    assert dataclasses.replace(Settings(), trading_mode="paper", live_trading_enabled=True).live_execution_allowed is False
    assert _live_settings(kill_switch=True).live_execution_allowed is False
    with pytest.raises(ValueError, match="LIVE_TRADING_ENABLED"):
        dataclasses.replace(Settings(), trading_mode="live").validate()


@pytest.mark.parametrize("status", [STATUS_DRAFT, STATUS_VALIDATED, STATUS_REJECTED, "RETIRED", None, "", "promoted"])
def test_the_live_adapter_refuses_any_strategy_that_is_not_promoted(status):
    kite = _RecordingKite()
    with pytest.raises(PermissionError, match="PROMOTED"):
        KiteExecutor(_live_settings(), kite).place_order(strategy_status=status, tradingsymbol="X")
    assert kite.calls == []


def test_the_live_adapter_refuses_everything_while_live_execution_is_disabled():
    kite = _RecordingKite()
    for settings in (Settings(), dataclasses.replace(Settings(), live_trading_enabled=True),
                     _live_settings(kill_switch=True)):
        with pytest.raises(PermissionError, match="Live execution disabled"):
            KiteExecutor(settings, kite).place_order(strategy_status=STATUS_PROMOTED, tradingsymbol="X")
    with pytest.raises(PermissionError):
        KiteExecutor(_live_settings(), kite).place_order(tradingsymbol="X")  # status must be explicit
    assert kite.calls == []


def test_max_trades_per_day_zero_is_not_a_usable_observation_control():
    with pytest.raises(ValueError, match="max_trades_per_day"):
        dataclasses.replace(Settings(), max_trades_per_day=0).validate()


def test_kill_switch_runs_the_full_live_path_but_places_no_order_and_audits_why(tmp_path):
    """STAGE 2 control: the real scheduler loop on a market that DOES clear
    75 -- with KILL_SWITCH on, zero orders, every refusal audited, signals
    and decision-ledger entries still recorded."""
    from agents.orchestrator import Orchestrator
    from data.calendar import NseCalendar
    from execution.scheduler import run_trading_day
    from learning.evidence_provenance import TEST_FIXTURE_EVIDENCE
    from storage.database import Database
    from tests._e2e_fixtures import (
        SESSION_START,
        TRADING_DAY,
        FakeClock,
        FixtureMarket,
        e2e_settings,
        price_path,
    )

    settings = e2e_settings(tmp_path, kill_switch=True)
    db = Database(settings.database_path)
    db.initialize()
    clock = FakeClock(SESSION_START)
    orchestrator = Orchestrator(settings, db, dry_run=True, now=clock(), evidence_class=TEST_FIXTURE_EVIDENCE)
    market = FixtureMarket()
    calendar = NseCalendar()
    result = run_trading_day(orchestrator, calendar, lambda: market.context(settings, calendar, clock()),
                             price_path([112.5]), clock, clock.sleep, today=TRADING_DAY,
                             entry_scan_cutoff_time=time(9, 35), entry_scan_interval_seconds=60)
    assert result.ran and orchestrator.paper_broker.orders == {} and orchestrator.limits.trades == 0
    with sqlite3.connect(settings.database_path) as conn:
        rejections = conn.execute("SELECT output_summary FROM audit_events WHERE event_type='RISK_REJECTED'").fetchall()
        signals = conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0]
        ledger = conn.execute("SELECT COUNT(*) FROM decision_ledger").fetchone()[0]
        fills = conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type IN "
                             "('PAPER_ORDER_SENT','PAPER_FILL')").fetchone()[0]
    # Cycles that formed a candidate are refused by the kill switch; later scans
    # (the fixture quote goes stale) have no candidate at all. Nothing else passes.
    assert any("emergency kill switch enabled" in r[0] for r in rejections)
    assert all("emergency kill switch enabled" in r[0] or "no candidate" in r[0] for r in rejections)
    assert signals >= 1 and ledger >= 1 and fills == 0


def test_the_decision_artifact_stamps_the_traded_setups_registry_status(tmp_path):
    """Option B evidence: every cycle with a candidate records the candidate
    setup's registry status at entry (DRAFT today) next to the order."""
    from agents.orchestrator import Orchestrator
    from learning.evidence_provenance import TEST_FIXTURE_EVIDENCE
    from learning.memory import MemoryStore
    from storage.database import Database
    from tests._e2e_fixtures import SESSION_START, FixtureMarket, e2e_settings

    settings = e2e_settings(tmp_path)
    db = Database(settings.database_path)
    db.initialize()
    orchestrator = Orchestrator(settings, db, dry_run=True, now=SESSION_START, evidence_class=TEST_FIXTURE_EVIDENCE)
    from data.calendar import NseCalendar

    cycle = orchestrator.run_cycle(FixtureMarket().context(settings, NseCalendar(), SESSION_START))
    assert cycle.order is not None
    [artifact] = [r["payload"] for r in MemoryStore(settings.database_path).recent("decision_artifact", 5)]
    summary = artifact["strategy_eligibility_summary"]
    assert summary["candidate_setup_type"] == "OPENING_RANGE_BREAKOUT"
    assert summary["candidate_setup_registry_status"] == STATUS_DRAFT
    assert summary["candidate_setup_execution_scope"] == "PAPER_RESEARCH_ONLY"
    assert artifact["decision_ledger_id"] == cycle.decision_ledger_candidate_id


def test_paper_surfaces_label_draft_strategies_as_research_only(tmp_path):
    from datetime import datetime

    import monitoring.dashboard_analytics as da
    from config import IST
    from learning.memory import MemoryStore
    from strategy.registry import DRAFT_PAPER_BANNER, paper_research_banner
    from tests._dashboard_fixtures import dashboard_settings

    settings = dashboard_settings(tmp_path)
    now = datetime.now(IST)
    assert paper_research_banner(MemoryStore(settings.database_path), now, "paper") == DRAFT_PAPER_BANNER
    assert DRAFT_PAPER_BANNER == "PAPER — DRAFT STRATEGIES (RESEARCH ONLY)"
    ctx = da.AnalyticsContext(settings=settings, now=now, positions_provider=list)
    for panel in ("command", "trading"):
        texts = [b["text"] for b in da.build_panel(panel, ctx)["view"]["banners"]]
        assert any(t.startswith(DRAFT_PAPER_BANNER) for t in texts), panel


def test_the_day_report_carries_the_draft_banner(tmp_path, monkeypatch):
    from datetime import date

    import reports.day_session_report as dsr
    from strategy.registry import DRAFT_PAPER_BANNER
    from tests._dashboard_fixtures import dashboard_settings

    settings = dashboard_settings(tmp_path)
    from storage.database import Database

    text = dsr.build_day_session_report(Database(settings.database_path), settings, date(2026, 9, 8))
    assert DRAFT_PAPER_BANNER in text
