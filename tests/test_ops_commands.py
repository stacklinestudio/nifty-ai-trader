"""Phase 2 Piece 21: backup / restore-check / daily-reconcile (FIXTURE ONLY).

A real fixture lifecycle (one closed trade + one open position, through the
real orchestrator and PaperBroker) is backed up, restored into a temp dir
and reconciled; then each class of inconsistency is injected into a COPY and
must be detected. Nothing here touches production data or the network.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import main
from config import IST
from data.calendar import NseCalendar
from ops.backup import REPO_ROOT, BackupError, backup_database, recovery_state, restore_check
from ops.reconcile import FAIL, PASS, reconcile_day
from tests._e2e_fixtures import SESSION_START, TRADING_DAY, FakeClock, FixtureMarket, e2e_settings
from tests._network_guard import block_real_network  # noqa: F401 - autouse guard

TODAY = datetime.now(IST).date()  # events/outcomes carry wall-clock timestamps


@pytest.fixture
def world(tmp_path):
    from agents.orchestrator import Orchestrator
    from learning.evidence_provenance import TEST_FIXTURE_EVIDENCE
    from storage.database import Database

    settings = e2e_settings(tmp_path)
    db = Database(settings.database_path)
    db.initialize()
    clock = FakeClock(SESSION_START)
    orch = Orchestrator(settings, db, dry_run=True, now=clock(), evidence_class=TEST_FIXTURE_EVIDENCE)
    cal = NseCalendar()
    cycle = orch.run_cycle(FixtureMarket(clock()).context(settings, cal, clock()))
    state = orch.open_position(cycle, now=clock())
    clock.sleep(30)
    orch.supervise_once(state, state.thesis.target + 0.5, clock())  # trade 1 closed
    clock.sleep(30)
    cycle2 = orch.run_cycle(FixtureMarket(clock()).context(settings, cal, clock()))
    orch.open_position(cycle2, now=clock())  # trade 2 still open
    assert cycle2.order is not None
    return settings


def _fingerprint(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _reconcile(settings, db=None):
    return reconcile_day(Path(db or settings.database_path), TODAY, settings=settings, session_day=TRADING_DAY)


def _status(report) -> dict[str, str]:
    return {c["check"]: c["status"] for c in report["checks"]}


# --- backup / restore ----------------------------------------------------------------


def test_backup_is_verified_and_never_touches_the_source(world, tmp_path):
    before = _fingerprint(world.database_path)
    out = backup_database(Path(world.database_path), tmp_path / "backups", datetime(2026, 9, 1, 16, 0, tzinfo=IST))
    assert out["verified"] and out["integrity_check"] == "ok" and out["counts_match"]
    assert _fingerprint(world.database_path) == before
    assert out["sha256"] == hashlib.sha256(Path(out["backup_path"]).read_bytes()).hexdigest()
    assert json.loads(Path(out["manifest_path"]).read_text())["table_counts"]["learning_memory"] > 0


def test_backup_refuses_the_repository_and_never_overwrites(world, tmp_path):
    with pytest.raises(BackupError, match="inside the repository"):
        backup_database(Path(world.database_path), REPO_ROOT / "backups_here", datetime.now(IST))
    assert not (REPO_ROOT / "backups_here").exists()
    at = datetime(2026, 9, 1, 16, 0, tzinfo=IST)
    backup_database(Path(world.database_path), tmp_path / "b", at)
    with pytest.raises(BackupError, match="overwrite"):
        backup_database(Path(world.database_path), tmp_path / "b", at)


def test_restore_check_reproduces_open_positions_daily_limits_and_outcomes(world, tmp_path):
    out = backup_database(Path(world.database_path), tmp_path / "b", datetime(2026, 9, 1, 16, 0, tzinfo=IST))
    restored = restore_check(Path(out["backup_path"]), trading_day=TRADING_DAY.isoformat(), work_dir=tmp_path / "r")
    assert restored["passed"] and restored["sha256_matches_manifest"]
    source = recovery_state(Path(world.database_path), TRADING_DAY.isoformat())
    assert restored["recovery_state"] == source
    assert len(source["open_position_order_ids"]) == 1 and source["trade_outcomes"] == 1
    assert source["session_state"]["trades"] == 2


def test_restore_check_detects_a_tampered_backup(world, tmp_path):
    out = backup_database(Path(world.database_path), tmp_path / "b", datetime(2026, 9, 1, 16, 0, tzinfo=IST))
    with open(out["backup_path"], "ab") as fh:
        fh.write(b"\x00tamper")
    assert restore_check(Path(out["backup_path"]), work_dir=tmp_path / "r")["passed"] is False


def test_restored_copy_resumes_the_open_position_without_duplicating_anything(world, tmp_path):
    from agents.orchestrator import Orchestrator
    from storage.database import Database

    out = backup_database(Path(world.database_path), tmp_path / "b", datetime(2026, 9, 1, 16, 0, tzinfo=IST))
    restored = restore_check(Path(out["backup_path"]), work_dir=tmp_path / "r")
    (tmp_path / "x").mkdir()
    settings = e2e_settings(tmp_path / "x", database_path=Path(restored["restored_path"]))
    orch = Orchestrator(settings, Database(settings.database_path), dry_run=True,
                        now=SESSION_START + timedelta(minutes=5))
    assert len(orch.recover_open_positions()) == 1
    assert orch.limits.trades == 2  # restored daily limits, not reset


# --- daily-reconcile -------------------------------------------------------------------


def test_reconcile_passes_on_a_consistent_day_and_never_writes(world):
    before = _fingerprint(world.database_path)
    report = _reconcile(world)
    assert report["result"] == PASS, report
    assert all(c["status"] == PASS for c in report["checks"])
    assert len(report["checks"]) == 9
    assert _fingerprint(world.database_path) == before
    with sqlite3.connect(world.database_path) as conn:  # decision-time rows, fixture day
        day = TRADING_DAY.isoformat()
        signals = conn.execute("SELECT COUNT(*) FROM signals WHERE timestamp LIKE ?", (day + "%",)).fetchone()[0]
        ledger = conn.execute("SELECT COUNT(*) FROM decision_ledger WHERE timestamp LIKE ?", (day + "%",)).fetchone()[0]
    assert signals == ledger == 2


def _copy(world, tmp_path) -> Path:
    target = tmp_path / "copy.db"
    shutil.copyfile(world.database_path, target)
    return target


def _mutate(db: Path, sql: str, params: tuple = ()) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(sql, params)


@pytest.mark.parametrize("name,injection,expected_failures", [
    ("duplicate outcome", lambda db: _mutate(db, "INSERT INTO learning_memory SELECT memory_id || '-dup', timestamp, "
                                                 "memory_type, payload FROM learning_memory WHERE memory_type='trade'"),
     {"every filled entry is open or closed exactly once",
      "no duplicate entries, exits, outcomes or learning events"}),
    ("P&L disagrees with fills", lambda db: _mutate(db, "UPDATE learning_memory SET payload = json_set(payload, "
                                                        "'$.realized_pnl', 99999.0) WHERE memory_type='trade'"),
     {"realized P&L equals fills", "daily-limit state equals the day's records"}),
    ("exit event missing", lambda db: _mutate(db, "DELETE FROM audit_events WHERE event_type='TAKE_PROFIT'"),
     {"every filled entry is open or closed exactly once"}),
    ("fill missing", lambda db: _mutate(db, "DELETE FROM audit_events WHERE rowid = (SELECT MIN(rowid) FROM "
                                            "audit_events WHERE event_type='PAPER_FILL')"),
     {"every entry order has a fill"}),
    ("daily-limit state tampered", lambda db: _mutate(db, "UPDATE daily_metrics SET payload = json_set(payload, "
                                                          "'$.realized_pnl', 0.0, '$.trades', 0)"),
     {"daily-limit state equals the day's records"}),
    ("duplicate learning event", lambda db: _mutate(db, "INSERT INTO learning_memory SELECT memory_id || '-dup', "
                                                        "timestamp, memory_type, payload FROM learning_memory "
                                                        "WHERE memory_type='learning_event'"),
     {"no duplicate entries, exits, outcomes or learning events"}),
    ("orphan outcome", lambda db: _mutate(db, "UPDATE learning_memory SET payload = json_set(payload, "
                                              "'$.entry_order_id', 'PAPER-ghost') WHERE memory_type='trade'"),
     {"every filled entry is open or closed exactly once", "no exit or outcome without its entry"}),
    ("order without risk approval", lambda db: _mutate(db, "DELETE FROM audit_events WHERE event_type='RISK_APPROVED'"),
     {"every paper order was risk-approved first"}),
    ("signal without ledger entry", lambda db: _mutate(db, "DELETE FROM decision_ledger WHERE rowid = "
                                                           "(SELECT MIN(rowid) FROM decision_ledger)"),
     {"one decision-ledger entry per recorded signal"}),
])
def test_reconcile_detects_each_injected_inconsistency(world, tmp_path, name, injection, expected_failures):
    db = _copy(world, tmp_path)
    injection(db)
    # Signals and decision-ledger rows carry the (fake-clock) decision time; events and
    # outcomes carry wall-clock time. In production both are the same trading day.
    day = TRADING_DAY if name == "signal without ledger entry" else TODAY
    report = reconcile_day(db, day, settings=None, session_day=TRADING_DAY)
    failed = {c["check"] for c in report["checks"] if c["status"] == FAIL}
    assert report["result"] == FAIL, name
    assert expected_failures <= failed, (name, failed)


def test_reconcile_dashboard_check_detects_a_dashboard_mismatch(world, monkeypatch):
    import monitoring.dashboard_analytics as da

    monkeypatch.setattr(da, "canonical_trades", lambda db, bounds=None: [])
    report = _reconcile(world)
    assert _status(report)["dashboard closed-trade total equals canonical outcomes"] == FAIL


def test_cli_exit_codes_follow_the_result(world, tmp_path, capsys):
    ok = main.run_ops_command(argparse.Namespace(command="backup", dest=str(tmp_path / "cli")), world)
    assert ok == 0 and '"verified": true' in capsys.readouterr().out
    assert main.run_ops_command(argparse.Namespace(command="daily-reconcile", day="2001-01-01"), world) == 0
    assert "PASS" in capsys.readouterr().out
    with sqlite3.connect(world.database_path) as conn:
        conn.execute("DELETE FROM audit_events WHERE event_type='TAKE_PROFIT'")
    code = main.run_ops_command(argparse.Namespace(command="daily-reconcile", day=TODAY.isoformat()), world)
    assert code == 1 and "FAIL" in capsys.readouterr().out
    missing = main.run_ops_command(argparse.Namespace(command="restore-check", backup=str(tmp_path / "nope.db"),
                                                      day=None), world)
    assert missing == 1
