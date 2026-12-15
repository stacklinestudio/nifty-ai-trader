"""Phase 2 Piece 22 (RC2): corrections before Stage 2.

1. Session evidence provenance: REAL_PRODUCTION only for a genuine session.
2. NSE holiday calendar (2026-12-25) and the holiday-list coverage warning.
3. Kill switch at the exact decision-to-execution boundary (fixture grade).
4. RESEARCH_SEALED_FROM format validation and clean CLI refusals.

FIXTURE data only: tmp databases, blanked credentials, network hard-blocked.
Nothing here reads .env.local, the production DB, RAW files or private CSVs.
"""

from __future__ import annotations

import ast
import dataclasses
import json
import os
import sqlite3
import subprocess
import sys
import types
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

# Imported at collection time: importing kiteconnect opens a loopback socketpair (Windows event loop).
from kiteconnect import KiteConnect

import main
import monitoring.dashboard_analytics as da
from agents.contracts import Decision
from agents.orchestrator import Orchestrator
from agents.trading_agents import RiskAgent
from config import IST, validate_research_sealed_from
from data.calendar import (
    HOLIDAY_LIST_VERIFIED_THROUGH,
    NSE_TRADING_HOLIDAYS,
    NseCalendar,
    holiday_list_coverage_warning,
)
from data.instrument_archive import (
    REQUIRED_INSTRUMENT_FIELDS,
    find_missing_previous_archive,
    real_gap_check_status,
    validate_archive,
)
from execution.paper_broker import PaperBroker
from execution.scheduler import run_trading_day
from learning.evidence_provenance import (
    INSUFFICIENT_EVIDENCE,
    REAL_PRODUCTION_EVIDENCE,
    TEST_FIXTURE_EVIDENCE,
    evidence_class_of,
)
from learning.learning_evidence import trade_prediction_evaluations
from learning.memory import MemoryStore
from monitoring.system_health_gate import run_system_health_gate
from research import strategy_research as sr
from risk.trade_limits import DailyLimits
from storage.database import Database
from tests._knowledge_fixtures import isolated_settings
from tests._network_guard import block_real_network  # noqa: F401 - autouse guard
from tests._research_fixtures import make_candles
from tests.test_knowledge_orchestrator_wiring import filled_cycle_context, market_open_time

REPO = Path(__file__).resolve().parents[1]
XMAS = date(2026, 12, 25)
MON_21 = datetime(2026, 12, 21, 9, 30, tzinfo=IST)


def _genuine_kite():
    """A REAL kiteconnect.KiteConnect instance. Construction makes no network
    call (it only builds a requests session); nothing here calls its API."""
    return KiteConnect(api_key="fixture-key")


def _session_settings(tmp_path, **kw):
    return isolated_settings(tmp_path, kite_access_token="fixture-token", **kw)


# =====================================================================
# 1. Session evidence provenance
# =====================================================================


def test_genuine_session_conditions_resolve_to_real_production(tmp_path):
    stamp = main.resolve_session_evidence_class(_session_settings(tmp_path), NseCalendar(), _genuine_kite(), MON_21)
    assert stamp == REAL_PRODUCTION_EVIDENCE


@pytest.mark.parametrize("case", ["stub_kite", "no_kite", "christmas", "saturday", "dry_run", "no_token", "live_mode"])
def test_anything_short_of_a_genuine_session_is_never_real_production(tmp_path, case):
    settings = _session_settings(tmp_path)
    kite, now, dry_run = _genuine_kite(), MON_21, False
    if case == "stub_kite":
        kite = types.SimpleNamespace(quote=lambda *a: {}, profile=lambda: {"user_id": "X"})
    elif case == "no_kite":
        kite = None
    elif case == "christmas":
        now = datetime(2026, 12, 25, 10, 0, tzinfo=IST)
    elif case == "saturday":
        now = datetime(2026, 12, 19, 10, 0, tzinfo=IST)
    elif case == "dry_run":
        dry_run = True
    elif case == "no_token":
        settings = dataclasses.replace(settings, kite_access_token="")
    elif case == "live_mode":
        settings = dataclasses.replace(settings, trading_mode="live", live_trading_enabled=True)
    assert main.resolve_session_evidence_class(settings, NseCalendar(), kite, now, dry_run=dry_run) is None


def _capture_scheduled_day_orchestrator(tmp_path, monkeypatch, kite):
    from execution.scheduler import DayResult

    seen = {}

    class _Recording(Orchestrator):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            seen["evidence_class"] = self.evidence_class

    monkeypatch.setattr(main, "Orchestrator", _Recording)
    monkeypatch.setattr(main, "build_kite_session", lambda settings: kite)
    monkeypatch.setattr(main, "_start_live_status_server_in_background_safely", lambda settings: None)
    monkeypatch.setattr(main, "resume_open_positions", lambda *a, **k: [])
    monkeypatch.setattr(main, "run_trading_day", lambda *a, **k: DayResult(False, "fixture", []))
    main.run_scheduled_day(isolated_settings(tmp_path))
    return seen["evidence_class"]


def test_run_scheduled_day_with_a_stub_market_client_is_not_stamped_real(tmp_path, monkeypatch):
    """The root cause: this entry point used to pass REAL_PRODUCTION as a
    constant, whatever client or day it ran with."""
    stub = types.SimpleNamespace(quote=lambda *a: {})
    assert _capture_scheduled_day_orchestrator(tmp_path, monkeypatch, stub) is None
    assert _capture_scheduled_day_orchestrator(tmp_path, monkeypatch, None) is None


def test_run_scheduled_day_passes_whatever_the_resolver_concludes(tmp_path, monkeypatch):
    calls = []

    def fake_resolver(settings, calendar, kite, now, **kw):
        calls.append((type(calendar).__name__, kite, now.tzinfo is not None))
        return TEST_FIXTURE_EVIDENCE

    monkeypatch.setattr(main, "resolve_session_evidence_class", fake_resolver)
    assert _capture_scheduled_day_orchestrator(tmp_path, monkeypatch, "client") == TEST_FIXTURE_EVIDENCE
    assert calls == [("NseCalendar", "client", True)]


def _orchestrator_calls(path: Path) -> list[ast.Call]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [c for c in ast.walk(tree) if isinstance(c, ast.Call) and getattr(c.func, "id", None) == "Orchestrator"]


def test_every_production_orchestrator_construction_has_its_expected_stamp():
    """path -> stamp. Only the live-session entry point can ever be REAL, and
    only through the resolver; nothing passes the REAL constant directly."""
    table = {}
    for path in [REPO / "main.py", *[p for d in ("agents", "backtest", "demo", "execution", "learning", "monitoring",
                                                  "scripts", "reports", "research", "ops")
                                      for p in (REPO / d).rglob("*.py")]]:
        for call in _orchestrator_calls(path):
            kws = {kw.arg: ast.unparse(kw.value) for kw in call.keywords}
            table.setdefault(path.relative_to(REPO).as_posix(), []).append(
                kws.get("evidence_class") or ("SIMULATED (dry_run)" if kws.get("dry_run") == "True" else "None"))
    assert table == {
        "main.py": ["session_evidence", "None"],
        "backtest/daily_backtest.py": ["SIMULATED (dry_run)"],
        "demo/demo_trade.py": ["SIMULATED_EVIDENCE"],
    }
    source = (REPO / "main.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    users = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
             and "REAL_PRODUCTION_EVIDENCE" in ast.unparse(node)}
    assert users == {"resolve_session_evidence_class"}


def test_unstamped_trade_records_are_excluded_from_real_production_counts(tmp_path):
    memory = MemoryStore(tmp_path / "m.db")
    now = datetime(2026, 12, 21, 15, 0, tzinfo=IST)
    memory.append("trade", {"outcome_id": "o-unstamped", "outcome": "WIN"}, now)
    memory.append("trade", {"outcome_id": "o-fixture", "outcome": "WIN", "evidence_class": TEST_FIXTURE_EVIDENCE}, now)
    classes = {e["unit_id"]: e["evidence_class"] for e in trade_prediction_evaluations(memory)}
    assert classes == {"o-unstamped": INSUFFICIENT_EVIDENCE, "o-fixture": TEST_FIXTURE_EVIDENCE}
    assert REAL_PRODUCTION_EVIDENCE not in classes.values()


# =====================================================================
# 2. NSE holiday calendar
# =====================================================================


def test_christmas_2026_is_a_holiday_and_the_surrounding_days_trade():
    cal = NseCalendar()
    assert NSE_TRADING_HOLIDAYS[XMAS] == "Christmas"
    assert not cal.is_trading_day(XMAS)
    assert not cal.is_market_open(datetime(2026, 12, 25, 10, 0, tzinfo=IST))
    for day in (date(2026, 12, 24), date(2026, 12, 28), date(2026, 12, 21), date(2026, 9, 7), date(2026, 9, 8)):
        assert cal.is_trading_day(day), day
    assert NseCalendar(holidays=set()).is_trading_day(XMAS)  # explicit override still possible


def test_monday_28_dec_expects_thursday_24_dec_and_reports_no_false_gap(tmp_path):
    for day in ("2026-12-18", "2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24"):
        (tmp_path / f"nfo_instruments_{day}.json").write_text("[]")
    assert find_missing_previous_archive(tmp_path, NseCalendar(), date(2026, 12, 28)) is None
    assert real_gap_check_status(tmp_path, today=date(2026, 12, 28)) == "NO_GAP"
    (tmp_path / "nfo_instruments_2026-12-24.json").unlink()
    assert find_missing_previous_archive(tmp_path, NseCalendar(), date(2026, 12, 28)) == date(2026, 12, 24)


def test_a_christmas_archive_is_rejected_as_not_a_trading_day(tmp_path):
    row = {f: "x" for f in REQUIRED_INSTRUMENT_FIELDS}
    row.update(exchange="NFO", name="NIFTY", segment="NFO-OPT")
    path = tmp_path / "nfo_instruments_2026-12-25.json"
    path.write_text(json.dumps([row]))
    result = validate_archive(path, XMAS, NseCalendar(), [])
    assert not result.valid and "not a real NSE trading day" in result.reason


def test_run_trading_day_on_christmas_runs_nothing_and_writes_nothing(tmp_path):
    settings = isolated_settings(tmp_path)
    db = Database(settings.database_path)
    db.initialize()
    orchestrator = Orchestrator(settings, db, dry_run=True, evidence_class=TEST_FIXTURE_EVIDENCE)
    clock = lambda: datetime(2026, 12, 25, 9, 15, tzinfo=IST)
    calls = []
    result = run_trading_day(orchestrator, NseCalendar(), lambda: calls.append("context") or {},
                             lambda symbol: (lambda: None), clock, lambda s: calls.append("sleep"), today=XMAS)
    assert (result.ran, result.reason, calls) == (False, "not_a_trading_day", [])
    with sqlite3.connect(settings.database_path) as conn:
        for table in ("signals", "decision_ledger", "audit_events"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table


def test_start_day_on_christmas_skips_capture_and_produces_no_day_report(tmp_path):
    from monitoring.system_health_gate import GateCheck, GateReport

    gate = GateReport("BLOCKED", (GateCheck("kite_connection", "OK", "fixture"),))
    seen = []
    result = main.start_day(
        isolated_settings(tmp_path), gate=gate, archive_runner=lambda s: None,
        capture_starter=lambda s: seen.append("capture"),
        scheduler_runner=lambda s: {"day_ran": False},
        dashboard_starter=lambda s: None, report_generator=lambda s, today: seen.append("report"),
        today=XMAS,
    )
    assert result["capture"]["status"] == "SKIPPED" and "not a real NSE trading day" in result["capture"]["detail"]
    assert result["report"] is None and seen == []


def test_holiday_list_coverage_warning_is_loud_after_the_verified_year():
    assert HOLIDAY_LIST_VERIFIED_THROUGH == date(2026, 12, 31)
    assert holiday_list_coverage_warning(date(2026, 12, 21)) is None
    assert holiday_list_coverage_warning(date(2026, 12, 31)) is None
    warning = holiday_list_coverage_warning(date(2027, 1, 4))
    assert warning and "2026-12-31" in warning and "holiday" in warning.lower()


def test_health_gate_shows_the_coverage_warning_without_changing_the_verdict(tmp_path):
    settings = isolated_settings(tmp_path)
    db = Database(settings.database_path)
    db.initialize()
    kw = {"capture_dir": tmp_path / "cap", "archive_dir": tmp_path / "arch"}
    inside = run_system_health_gate(settings, db, today=date(2026, 12, 21), **kw)
    after = run_system_health_gate(settings, db, today=date(2027, 1, 4), **kw)
    assert inside.warnings == () and len(after.warnings) == 1
    assert [(c.name, c.status) for c in inside.checks] == [(c.name, c.status) for c in after.checks]
    assert inside.verdict == after.verdict
    assert "WARNING" in after.describe() and "2026-12-31" in after.describe()


def _command_application(tmp_path, now, **settings_kw):
    settings = isolated_settings(tmp_path, **settings_kw)
    Database(settings.database_path).initialize()
    ctx = da.AnalyticsContext(settings=settings, now=now, health_view=None, positions_provider=list,
                              market_session="MARKET CLOSED", secrets=da.configured_secrets(settings))
    out = da.build_panel("command", ctx, {})
    block = next(b for b in out["view"]["blocks"] if b["type"] == "kv" and b["title"].startswith("Application"))
    return {i["label"]: i["value"] for i in block["items"]}


def test_command_center_shows_kill_switch_sealed_date_and_holiday_coverage(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    on = _command_application(tmp_path / "a", datetime(2026, 12, 21, 9, 0, tzinfo=IST),
                              kill_switch=True, research_sealed_from="2026-12-21")
    assert on["Kill switch"] == "ON"
    assert on["Research sealed from"] == "2026-12-21"
    assert on["NSE holiday list"].startswith("verified through 2026-12-31")
    off = _command_application(tmp_path / "b", datetime(2027, 1, 4, 9, 0, tzinfo=IST))
    assert off["Kill switch"] == "OFF"
    assert off["Research sealed from"] == "NOT SET"
    assert off["NSE holiday list"].startswith("EXPIRED")


# =====================================================================
# 3. Kill switch at the decision-to-execution boundary (FIXTURE grade)
# =====================================================================


def test_risk_agent_refuses_a_fully_qualifying_trade_with_only_the_kill_switch_reason(tmp_path):
    context = {
        "thesis": types.SimpleNamespace(estimated_risk=1.0, quantity=25),
        "validation": types.SimpleNamespace(decision=Decision.APPROVE),
        "market_data_fresh": True, "market_open": True,
    }
    on = isolated_settings(tmp_path, kill_switch=True)
    off = isolated_settings(tmp_path, kill_switch=False)
    refused = RiskAgent(on, DailyLimits(on.max_trades_per_day, on.max_daily_loss)).analyze(context)
    approved = RiskAgent(off, DailyLimits(off.max_trades_per_day, off.max_daily_loss)).analyze(context)
    assert refused.data["approved"] is False
    assert refused.data["reasons"] == ["emergency kill switch enabled"]
    assert approved.data["approved"] is True and approved.data["reasons"] == []


def _boundary_cycle(tmp_path, kill_switch: bool):
    settings = isolated_settings(tmp_path, kill_switch=kill_switch, max_trades_per_day=1)
    orchestrator = Orchestrator(settings, evidence_class=TEST_FIXTURE_EVIDENCE)
    calls = []
    real_place_order = orchestrator.paper_broker.place_order

    def spy(*args, **kwargs):
        calls.append(args)
        return real_place_order(*args, **kwargs)

    orchestrator.paper_broker.place_order = spy
    result = orchestrator.run_cycle(filled_cycle_context())
    with sqlite3.connect(settings.database_path) as conn:
        events = dict(conn.execute("SELECT event_type, COUNT(*) FROM audit_events GROUP BY 1").fetchall())
        rejected = [r[0] for r in conn.execute(
            "SELECT output_summary FROM audit_events WHERE event_type='RISK_REJECTED'")]
        positions = conn.execute("SELECT COUNT(*) FROM open_positions").fetchone()[0]
        signals = conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0]
    return orchestrator, result, calls, events, rejected, positions, signals


def test_kill_switch_blocks_a_qualifying_candidate_at_the_execution_boundary(tmp_path):
    orchestrator, result, calls, events, rejected, positions, _signals = _boundary_cycle(tmp_path, True)
    assert calls == [] and result.order is None and orchestrator.paper_broker.orders == {}
    assert positions == 0
    assert events.get("PAPER_ORDER_SENT", 0) == 0 and events.get("PAPER_FILL", 0) == 0
    assert len(rejected) == 1 and json.loads(rejected[0])["reasons"] == ["emergency kill switch enabled"]
    # The candidate qualified: SIGNAL_CREATED and TRADE_PROPOSED were audited before the refusal.
    assert events.get("SIGNAL_CREATED", 0) == 1 and events.get("TRADE_PROPOSED", 0) == 1
    assert orchestrator.evidence_class == TEST_FIXTURE_EVIDENCE
    assert isinstance(orchestrator.execution_agent.paper_broker, PaperBroker)


def test_mutation_control_the_same_cycle_without_the_kill_switch_places_exactly_one_paper_order(tmp_path):
    orchestrator, result, calls, _events, rejected, _, _ = _boundary_cycle(tmp_path, False)
    assert len(calls) == 1 and calls[0][1] == "BUY"
    assert result.order is not None and len(orchestrator.paper_broker.orders) == 1
    assert rejected == []


@pytest.mark.parametrize("kill_switch", [True, False])
def test_live_pipeline_boundary_signal_and_ledger_are_recorded_and_only_the_switch_decides(tmp_path, kill_switch):
    """Same boundary through the REAL build_live_context on the Piece 20
    fixture market (81.25 >= 75): the signal and decision-ledger rows are
    written either way; only the kill switch decides whether the ONE paper
    order happens (mutation control = the False case)."""
    from tests._e2e_fixtures import SESSION_START, FixtureMarket

    settings = isolated_settings(tmp_path, kill_switch=kill_switch, max_trades_per_day=1)
    db = Database(settings.database_path)
    db.initialize()
    orchestrator = Orchestrator(settings, db, dry_run=True, now=SESSION_START, evidence_class=TEST_FIXTURE_EVIDENCE)
    calls = []
    real_place_order = orchestrator.paper_broker.place_order
    orchestrator.paper_broker.place_order = lambda *a, **k: calls.append(a) or real_place_order(*a, **k)
    result = orchestrator.run_cycle(FixtureMarket().context(settings, NseCalendar(), SESSION_START))
    with sqlite3.connect(settings.database_path) as conn:
        signals = conn.execute("SELECT confidence FROM signals").fetchall()
        ledger = conn.execute("SELECT COUNT(*) FROM decision_ledger").fetchone()[0]
        rejected = [json.loads(r[0])["reasons"] for r in conn.execute(
            "SELECT output_summary FROM audit_events WHERE event_type='RISK_REJECTED'")]
        fills = conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type IN "
                             "('PAPER_ORDER_SENT','PAPER_FILL')").fetchone()[0]
    assert len(signals) == 1 and signals[0][0] >= settings.signal_threshold == 75 and ledger == 1
    if kill_switch:
        assert calls == [] and result.order is None and fills == 0
        assert rejected == [["emergency kill switch enabled"]]
    else:
        assert len(calls) == 1 and calls[0][1] == "BUY" and result.order is not None and rejected == []


def test_setting_the_kill_switch_never_strands_an_open_position(tmp_path):
    settings = isolated_settings(tmp_path, max_trades_per_day=1)
    orchestrator = Orchestrator(settings, evidence_class=TEST_FIXTURE_EVIDENCE)
    state = orchestrator.open_position(orchestrator.run_cycle(filled_cycle_context()), now=market_open_time())
    assert state is not None
    switched = dataclasses.replace(settings, kill_switch=True)
    orchestrator.settings = switched
    orchestrator.risk_agent.settings = switched
    orchestrator.supervise_once(state, 20.0, market_open_time() + timedelta(minutes=5))
    sides = [o["side"] for o in orchestrator.paper_broker.orders.values()]
    assert sides == ["BUY", "SELL"]
    with sqlite3.connect(settings.database_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM open_positions").fetchone()[0] == 0
    [trade] = MemoryStore(settings.database_path).recent(memory_type="trade", limit=5)
    assert evidence_class_of(trade["payload"]) == TEST_FIXTURE_EVIDENCE


def test_a_powershell_kill_switch_variable_overrides_env_local(tmp_path):
    """Documented precedence (not changed): main.py loads .env.local without
    override, so a process environment value wins. Mitigation: the morning
    dashboard check. Runs in a subprocess from an empty tmp working dir."""
    (tmp_path / ".env.local").write_text("KILL_SWITCH=true\n", encoding="utf-8")
    code = "import main; from config import Settings; print(Settings().kill_switch)"
    base = {k: v for k, v in os.environ.items() if k not in {"KILL_SWITCH"}}
    base["PYTHONPATH"] = str(REPO)
    from_file = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=base, check=False,
                               capture_output=True, text=True, timeout=120)
    overridden = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env={**base, "KILL_SWITCH": "false"},
                                check=False, capture_output=True, text=True, timeout=120)
    assert from_file.stdout.strip().splitlines()[-1] == "True", from_file.stderr[-400:]
    assert overridden.stdout.strip().splitlines()[-1] == "False", overridden.stderr[-400:]


# =====================================================================
# 4. RESEARCH_SEALED_FROM validation and clean refusals
# =====================================================================

BAD_SEALED = ["20261221", "2026-2-1", "21-12-2026", "2026-12-32", "2026-13-01", " 2026-12-21", "2026-12-21 ",
              "2026-12-21 # stage 2", "2026-12-2l", "yyyy-mm-dd", "2026/12/21", "2026-12-21T00:00", "true"]


@pytest.mark.parametrize("value", BAD_SEALED)
def test_malformed_sealed_dates_stop_settings_validation_with_a_clear_message(tmp_path, value):
    with pytest.raises(ValueError, match=r"RESEARCH_SEALED_FROM.*YYYY-MM-DD"):
        isolated_settings(tmp_path, research_sealed_from=value).validate()
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        validate_research_sealed_from(value)


def test_valid_and_empty_sealed_dates_are_accepted(tmp_path):
    isolated_settings(tmp_path, research_sealed_from="2026-12-21").validate()
    isolated_settings(tmp_path, research_sealed_from="").validate()
    assert validate_research_sealed_from("2026-12-21") == "2026-12-21"
    assert validate_research_sealed_from("") is None


@pytest.mark.parametrize("value", ["21-12-2026", "20261221", "2026-12-32"])
def test_the_research_guard_itself_fails_closed_on_a_malformed_sealed_date(value):
    with pytest.raises(sr.SealedPeriodError, match="YYYY-MM-DD"):
        sr.check_research_periods(["2026-09-07"], ["2026-09-08"], value)


@pytest.mark.parametrize("day,refused", [("2026-08-09", False), ("2026-08-10", True), ("2026-09-04", True),
                                         ("2026-09-05", False)])
def test_burned_holdout_boundaries_for_training_and_selection(day, refused):
    pre = ["2026-07-31", day]
    if refused:
        with pytest.raises(sr.SealedPeriodError, match="burned holdout 2026-08-10..2026-09-04"):
            sr.check_research_periods(pre, [], "2026-12-21")
    else:
        assert sr.check_research_periods(pre, [], "2026-12-21") == []


def test_stage2_sealed_boundary_touching_21_dec_is_refused_and_ending_18_dec_is_allowed():
    assert sr.check_research_periods(["2026-12-14", "2026-12-15"], ["2026-12-17", "2026-12-18"], "2026-12-21") == []
    with pytest.raises(sr.SealedPeriodError, match="sealed forward holdout start 2026-12-21"):
        sr.check_research_periods(["2026-12-15"], ["2026-12-18", "2026-12-21"], "2026-12-21")


def _run_main(monkeypatch, settings, argv):
    monkeypatch.setattr(main, "Settings", lambda: settings)
    monkeypatch.setattr(sys, "argv", ["main.py", *argv])
    return main.main()


def test_cli_sealed_refusal_is_one_clear_line_without_a_traceback(tmp_path, monkeypatch, capsys):
    path = tmp_path / "candles.csv"
    frame = make_candles(40, 20, seed=9)
    frame.to_csv(path)
    first_day = str(frame.index[0].date())
    settings = isolated_settings(tmp_path, research_sealed_from=first_day)
    rc = _run_main(monkeypatch, settings, ["strategy-research", "--data", str(path), "--strategy", "VWAP_BREAKOUT",
                                           "--no-sensitivity", "--no-live-gate"])
    err = capsys.readouterr().err.strip().splitlines()
    assert rc == 1
    assert len(err) == 1 and err[0].startswith("strategy-research refused:") and "sealed forward holdout" in err[0]
    assert "Traceback" not in "\n".join(err)
    assert not (tmp_path / "paper.db").exists() or sqlite3.connect(tmp_path / "paper.db").execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='learning_memory'").fetchone()[0] in (0, 1)


def test_cli_malformed_sealed_setting_stops_startup_with_one_line(tmp_path, monkeypatch, capsys):
    settings = isolated_settings(tmp_path, research_sealed_from="21-12-2026")
    rc = _run_main(monkeypatch, settings, ["daily-reconcile", "--day", "2026-09-07"])
    err = capsys.readouterr().err.strip().splitlines()
    assert rc == 2
    assert len(err) == 1 and "RESEARCH_SEALED_FROM" in err[0] and "YYYY-MM-DD" in err[0]
    assert not (tmp_path / "paper.db").exists()
