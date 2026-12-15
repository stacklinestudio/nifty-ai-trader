"""Phase 2 Piece 19: FIXTURE worlds for the dashboard analytics tests.

Everything lives under pytest tmp dirs. Records are produced by the real
writers where practical (Database.save_*, MemoryStore.append, the Piece 18
research runner + record_report, the Piece 16/17 pipelines with fake
providers). Nothing here touches the production DB, RAW files,
reports/generated/, the vault, Discord/Telegram, Kite or any AI endpoint.
"""

from __future__ import annotations

import json
import socket
import sqlite3
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from config import IST, Settings
from learning.evidence_provenance import TEST_FIXTURE_EVIDENCE
from learning.memory import MemoryStore
from storage.database import Database
from storage.models import SignalRecord, Trade
from tests._knowledge_fixtures import isolated_settings

# Captured at import, BEFORE any network-guard fixture patches it.
_REAL_CONNECT = socket.socket.connect

DAY1 = datetime(2026, 9, 7, 10, 0, tzinfo=IST)
DAY2 = datetime(2026, 9, 8, 10, 0, tzinfo=IST)
NOW = datetime(2026, 12, 14, 12, 0, tzinfo=IST)

# Fake credentials -- never real; used to prove redaction.
FAKE_ANTHROPIC_KEY = "sk-ant-api03-FIXTUREKEY-0123456789abcdefghijklmnop"
FAKE_KITE_SECRET = "kitesecretFIXTURE0123456789"
FAKE_TELEGRAM_TOKEN = "123456789:AAFIXTURETOKENabcdefghijklmnopqrstuvw"

MALICIOUS = (
    "<script>window.__xss=1</script>",
    "<img src=x onerror=\"window.__xss=1\">",
    "</script><script>window.__xss=1</script>",
    "\"'><svg onload=window.__xss=1>",
    "javascript:window.__xss=1",
)


def dashboard_settings(tmp_path: Path, **overrides: Any) -> Settings:
    """Isolated settings (no real credentials, AI unavailable) carrying
    FAKE secrets so redaction can be proven."""
    base = {"anthropic_api_key": FAKE_ANTHROPIC_KEY, "kite_api_secret": FAKE_KITE_SECRET,
            "telegram_bot_token": FAKE_TELEGRAM_TOKEN}
    base.update(overrides)
    settings = isolated_settings(tmp_path, **base)
    Database(settings.database_path).initialize()
    return settings


def seed_signals(settings: Settings, per_day: int = 3, days: tuple[datetime, ...] = (DAY1, DAY2),
                 confidence: float = 55.0) -> int:
    database = Database(settings.database_path)
    n = 0
    for day in days:
        for i in range(per_day):
            database.save_signal(SignalRecord(
                timestamp=day + timedelta(minutes=10 * i), direction="CALL" if i % 2 else "PUT",
                confidence=confidence + i,
                features={"setup_type": "TREND_CONTINUATION", "regime": "TREND_UP", "cleared_threshold": False,
                          "threshold": 75.0}))
            n += 1
    return n


def seed_ledger(settings: Settings, regimes: tuple[str, ...] = ("TREND_UP", "TREND_UP", "TREND_DOWN"),
                start: datetime = DAY2) -> None:
    with sqlite3.connect(settings.database_path) as conn:
        for i, regime in enumerate(regimes):
            ts = (start + timedelta(minutes=5 * i)).isoformat()
            cid = f"CAND-FIXTURE-{i:03d}"
            payload = {"candidate_id": cid, "timestamp": ts, "regime": regime, "trend_direction": "CALL",
                       "winning_setup_type": "TREND_CONTINUATION", "winning_direction": "CALL"}
            conn.execute("INSERT INTO decision_ledger(candidate_id,timestamp,winning_setup_type,winning_direction,"
                         "payload) VALUES(?,?,?,?,?)", (cid, ts, "TREND_CONTINUATION", "CALL", json.dumps(payload)))


def seed_event(settings: Settings, event_type: str, at: datetime, output: dict | None = None, agent: str = "fixture") -> None:
    with sqlite3.connect(settings.database_path) as conn:
        conn.execute("INSERT INTO audit_events(event_id,timestamp,agent,event_type,input_summary,output_summary,"
                     "confidence,source,strategy_version) VALUES(?,?,?,?,?,?,?,?,?)",
                     (f"ev-{event_type}-{at.isoformat()}", at.isoformat(), agent, event_type, "{}",
                      json.dumps(output or {}), None, "fixture", "v2"))


def seed_closed_trade(settings: Settings, at: datetime = DAY2, pnl_points: float = 10.0) -> None:
    Database(settings.database_path).save_trade(Trade(
        symbol="NIFTY-FIXTURE-CE", side="BUY", quantity=75, entry_price=100.0, stop_price=90.0, target_price=115.0,
        opened_at=at, order_id=f"ORD-{at.isoformat()}", exit_price=100.0 + pnl_points,
        closed_at=at + timedelta(minutes=20), exit_reason="TARGET"))


def seed_canonical_trade(settings: Settings, at: datetime = DAY2, entry: float = 100.05, exit_: float = 109.95,
                         quantity: int = 75, costs: float = 7.5, evidence_class: str | None = TEST_FIXTURE_EVIDENCE,
                         exit_reason: str = "TAKE_PROFIT") -> dict:
    """A canonical closed-trade outcome record shaped like
    learning/trade_outcome.py::TradeOutcomeRecord.to_dict()."""
    pnl = (exit_ - entry) * quantity - costs
    payload = {"setup_type": "TREND_CONTINUATION", "direction": "CALL", "entry_price": entry, "exit_price": exit_,
               "quantity": quantity, "total_costs": costs, "realized_pnl": pnl, "pnl": pnl, "exit_reason": exit_reason,
               "entry_timestamp": (at - timedelta(minutes=20)).isoformat(), "exit_timestamp": at.isoformat(),
               "entry_order_id": f"PAPER-entry-{at:%H%M}", "exit_order_id": f"PAPER-exit-{at:%H%M}"}
    if evidence_class:
        payload["evidence_class"] = evidence_class
    MemoryStore(settings.database_path).append("trade", payload, at)
    return payload


def record_fixture_research(settings: Settings, ai_interpretation: dict | None = None) -> dict[str, Any]:
    """A real Piece 18 run on SYNTHETIC candles, recorded by the real
    record_report (stamped TEST_FIXTURE_EVIDENCE)."""
    from research import strategy_research as sr
    from tests._research_fixtures import fixture_snapshot, make_candles

    snapshot = fixture_snapshot(make_candles(60, 30, seed=11), "dashboard")
    report = sr.run_strategy_research(snapshot, ("OPENING_RANGE_BREAKOUT", "TREND_CONTINUATION"), live_gate=False,
                                      sensitivity=True, window_config={"train": 20, "test": 10, "step": 10})
    sr.record_report(MemoryStore(settings.database_path), report, NOW, ai_interpretation=ai_interpretation)
    return report


def append_memory(settings: Settings, memory_type: str, payload: dict, at: datetime = NOW) -> str:
    return MemoryStore(settings.database_path).append(memory_type, payload, at)


@contextmanager
def serve(settings: Settings, monkeypatch, *, stub_gate: bool = True):
    """The REAL dashboard server on an ephemeral loopback port. The health
    gate and the live-LTP/candle readers are stubbed (they make live Kite and
    Discord/Telegram calls). Socket connects are allowed ONLY to this
    server's own loopback address; the autouse network guard keeps blocking
    everything else."""
    import monitoring.live_status_server as lss
    import monitoring.system_health_gate as shg

    if stub_gate:
        monkeypatch.setattr(shg, "run_system_health_gate", lambda *a, **k: fixture_gate())
        monkeypatch.setattr(lss, "check_nifty_ltp", lambda *a, **k: {"ltp": None, "detail": "fixture: no live LTP"})
        monkeypatch.setattr(lss, "check_live_intraday_candles", lambda *a, **k: None)
        monkeypatch.setattr(lss, "find_latest_candle_csv", lambda *a, **k: None)
    database = Database(settings.database_path)
    server = lss.build_live_status_server(database, settings, port=0)
    port = server.server_address[1]
    guarded = socket.socket.connect

    def _loopback_only(sock, address, *args, **kwargs):
        if isinstance(address, tuple) and address[:2] in (("127.0.0.1", port), ("localhost", port)):
            return _REAL_CONNECT(sock, address, *args, **kwargs)
        return guarded(sock, address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", _loopback_only)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def fetch(port: int, path: str, method: str = "GET") -> tuple[int, Any, dict[str, str]]:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read()
            status, headers = resp.status, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        body, status, headers = exc.read(), exc.code, dict(exc.headers or {})
    try:
        return status, json.loads(body.decode("utf-8")), headers
    except ValueError:
        return status, body.decode("utf-8", "replace"), headers


def fixture_gate(verdict: str = "BLOCKED"):
    from monitoring.system_health_gate import FAIL, OK, GateCheck, GateReport

    checks = (
        GateCheck("kite_connection", FAIL, "fixture: no Kite session"),
        GateCheck("ai_provider", FAIL, "fixture: AI provider unavailable"),
        GateCheck("option_tick_capture", FAIL, "fixture: no capture today"),
        GateCheck("instrument_archive", OK, "fixture archive"),
        GateCheck("data_completeness", OK, "fixture"),
        GateCheck("notifications", FAIL, "fixture: notifications not configured"),
        GateCheck("risk_and_broker", OK, "fixture: RiskManager/PaperBroker construct"),
    )
    if verdict == "READY":
        checks = tuple(GateCheck(c.name, OK, c.detail) for c in checks)
    return GateReport(verdict, checks)


def fixture_world(tmp_path: Path) -> Settings:
    """Signals on 2 days, ledger entries, a rejection, no trades."""
    settings = dashboard_settings(tmp_path)
    seed_signals(settings)
    seed_ledger(settings)
    seed_event(settings, "RISK_REJECTED", DAY2, {"reasons": ["no candidate"]})
    seed_event(settings, "SYSTEM_STARTED", DAY2 - timedelta(minutes=30))
    return settings


__all__ = [
    "DAY1", "DAY2", "MALICIOUS", "NOW", "TEST_FIXTURE_EVIDENCE", "append_memory", "dashboard_settings", "fetch",
    "fixture_gate", "fixture_world", "record_fixture_research", "seed_canonical_trade", "seed_closed_trade", "seed_event", "seed_ledger",
    "seed_signals", "serve",
]
