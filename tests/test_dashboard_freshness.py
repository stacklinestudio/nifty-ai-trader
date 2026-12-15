"""Phase 2 Piece 11: the dashboard's explicit freshness contract --
health_age_seconds/health_status on `/api/live-state`, the new
canonical fields (market_session, regime, decision_ledger_timestamp,
latest_signal_timestamp, latest_experiment, latest_promotion_evaluation),
and no-cache HTTP headers on every dynamic route.

Real end-to-end tests run an actual `ThreadingHTTPServer` against a real
tmp_path SQLite database and make real HTTP GET requests, the same
established pattern tests/test_dashboard.py already uses.
"""

from __future__ import annotations

import threading
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta

import pytest

from config import IST, Settings
from execution.decision_ledger import build_market_state_snapshot
from intelligence.market_regime import Regime
from learning.experiment_manager import Experiment, create_experiment
from learning.memory import MemoryStore
from monitoring.live_status_server import (
    DISCONNECT_AFTER_SECONDS,
    STALE_AFTER_SECONDS,
    _build_canonical_state_view,
    build_dashboard_view,
    build_live_state_payload,
    build_live_status_server,
)
from storage.database import Database
from tests._network_guard import (
    block_external_network_allow_loopback,  # noqa: F401 - autouse guard (Piece 20)
)

NOW = datetime(2026, 9, 10, 10, 0, 0, tzinfo=IST)


def _health_view(computed_at: datetime, **overrides) -> dict:
    from monitoring.system_health_gate import GateCheck, GateReport

    gate = GateReport("READY", (GateCheck("kite_connection", "OK", "ok"),))
    base = {
        "computed_at": computed_at.isoformat(timespec="seconds"),
        "gate": gate,
        "nifty_ltp": {"ltp": 24000.0, "detail": "ok"},
        "market_session": "MARKET OPEN",
        "regime": None,
        "decision_ledger_timestamp": None,
        "latest_signal_timestamp": None,
        "latest_experiment": None,
        "latest_promotion_evaluation": None,
    }
    base.update(overrides)
    return base


def _fast_view() -> dict:
    return {
        "position": {"open": False},
        "realized_pnl_today": 0.0,
        "unrealized_pnl_today": 0.0,
        "trades_today_count": 0,
        "events": [],
    }


# --- health_age_seconds / health_status ---


def test_a_fresh_health_computed_at_is_marked_fresh():
    payload = build_live_state_payload(_health_view(NOW), _fast_view(), now=NOW)

    assert payload["health_status"] == "FRESH"
    assert payload["health_age_seconds"] == 0.0


def test_an_old_health_computed_at_is_marked_stale_using_the_real_existing_threshold():
    old = NOW - timedelta(seconds=STALE_AFTER_SECONDS + 5)
    payload = build_live_state_payload(_health_view(old), _fast_view(), now=NOW)

    assert payload["health_status"] == "STALE"
    assert payload["health_age_seconds"] == pytest.approx(STALE_AFTER_SECONDS + 5, abs=0.1)


def test_exactly_at_the_threshold_is_still_fresh_not_stale():
    """The existing convention is a strict '>' comparison -- confirmed
    here so a future edit can't silently flip the boundary."""
    boundary = NOW - timedelta(seconds=STALE_AFTER_SECONDS)
    payload = build_live_state_payload(_health_view(boundary), _fast_view(), now=NOW)

    assert payload["health_status"] == "FRESH"


def test_freshness_uses_an_injectable_clock_not_real_wall_clock_time():
    """Requirement: deterministic timestamps and injectable clocks --
    the same fixed `now` always produces the same real age, with no
    dependency on when the test itself actually runs."""
    old = datetime(2020, 1, 1, tzinfo=IST)
    later = datetime(2020, 1, 1, 0, 5, 0, tzinfo=IST)

    payload = build_live_state_payload(_health_view(old), _fast_view(), now=later)

    assert payload["health_age_seconds"] == 300.0
    assert payload["health_status"] == "STALE"


def test_the_disconnect_threshold_is_a_real_explicit_documented_multiple_of_the_poll_interval():
    from monitoring.live_status_server import LIVE_POLL_SECONDS

    assert DISCONNECT_AFTER_SECONDS == LIVE_POLL_SECONDS * 3


# --- canonical fields: never fabricated when absent ---


def test_canonical_fields_are_honestly_none_with_zero_real_evidence(tmp_path):
    settings = Settings(database_path=tmp_path / "paper.db")
    database = Database(settings.database_path)
    database.initialize()

    state = _build_canonical_state_view(settings, database, NOW)

    assert state["regime"] is None
    assert state["decision_ledger_timestamp"] is None
    assert state["latest_experiment"] is None
    assert state["latest_promotion_evaluation"] is None
    assert state["market_session"] in ("MARKET OPEN", "MARKET CLOSED", "MARKET SESSION: NOT AVAILABLE")


def test_canonical_fields_surface_the_real_latest_decision_ledger_entry(tmp_path):
    settings = Settings(database_path=tmp_path / "paper.db")
    database = Database(settings.database_path)
    database.initialize()
    kwargs = {
        "now": NOW, "spot": 24080.0,
        "features": {"ema_fast": 1, "ema_slow": 1, "close": 24080.0, "vwap": 24080.0, "atr": 5.0, "momentum": 0.0},
        "regime": Regime.TREND_UP, "trend_direction": "CALL", "gap_pct": 0.0,
        "option_quotes": [], "previous_option_quotes": [], "global_context": [], "news_items": [],
        "setups_evaluated": (), "winning_setup_type": "OPENING_RANGE_BREAKOUT", "winning_direction": "CALL",
    }
    database.save_decision_ledger_entry(build_market_state_snapshot(candidate_id="CAND-REAL-001", **kwargs))

    state = _build_canonical_state_view(settings, database, NOW)

    assert state["regime"] == "TREND_UP"
    assert state["decision_ledger_timestamp"] == NOW.isoformat()


def test_canonical_fields_surface_the_real_latest_experiment_and_promotion_evaluation(tmp_path):
    settings = Settings(database_path=tmp_path / "paper.db")
    database = Database(settings.database_path)
    database.initialize()
    memory = MemoryStore(settings.database_path)
    create_experiment(memory, Experiment("real hypothesis", {"setup_type": "OPENING_RANGE_BREAKOUT"}, "v2"), NOW)
    memory.append(
        "promotion_evaluation",
        {"condition": {}, "structural_evidence": {}, "outcome_evidence": {}, "decision": {"promote": False, "reasons": ["human approval"]}},
        NOW,
    )

    state = _build_canonical_state_view(settings, database, NOW)

    assert state["latest_experiment"]["hypothesis"] == "real hypothesis"
    assert state["latest_experiment"]["status"] == "CANDIDATE"
    assert state["latest_promotion_evaluation"]["promote"] is False
    assert state["latest_promotion_evaluation"]["reasons"] == ["human approval"]


def test_build_dashboard_view_includes_every_new_canonical_field(tmp_path):
    settings = Settings(database_path=tmp_path / "paper.db")
    database = Database(settings.database_path)
    database.initialize()

    view = build_dashboard_view(settings, database, today=date(2026, 9, 10))

    for key in (
        "market_session", "regime", "decision_ledger_timestamp",
        "latest_signal_timestamp", "latest_experiment", "latest_promotion_evaluation",
    ):
        assert key in view


def test_live_state_payload_carries_the_new_canonical_fields_through_from_the_health_tier():
    health = _health_view(NOW, regime="TREND_UP", decision_ledger_timestamp="2026-09-10T09:30:00+05:30")

    payload = build_live_state_payload(health, _fast_view(), now=NOW)

    assert payload["regime"] == "TREND_UP"
    assert payload["decision_ledger_timestamp"] == "2026-09-10T09:30:00+05:30"
    assert payload["market_session"] == "MARKET OPEN"


# --- backward compatibility: every pre-existing key is still present ---


def test_live_state_payload_still_carries_every_pre_existing_key():
    payload = build_live_state_payload(_health_view(NOW), _fast_view(), now=NOW)

    for key in (
        "health_computed_at", "fast_computed_at", "gate_verdict", "nifty_ltp",
        "realized_pnl_today", "unrealized_pnl_today", "total_pnl_today",
        "position_open", "trades_today_count", "events",
    ):
        assert key in payload


def test_build_live_state_payload_now_defaults_to_real_wall_clock_when_omitted():
    """Backward compatible: every existing caller that never passes
    `now` (the real production handler) is unaffected."""
    payload = build_live_state_payload(_health_view(NOW), _fast_view())

    assert "health_age_seconds" in payload
    assert isinstance(payload["health_age_seconds"], float)


# --- no-cache headers ---


@pytest.fixture
def dashboard_server(tmp_path):
    settings = Settings(database_path=tmp_path / "paper.db")
    database = Database(settings.database_path)
    database.initialize()
    server = build_live_status_server(database, settings, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _fetch_headers(server, path: str) -> dict:
    port = server.server_address[1]
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
            return dict(response.headers)
    except urllib.error.HTTPError as exc:
        return dict(exc.headers)


@pytest.mark.parametrize("path", ["/", "/dashboard", "/live", "/api/candles", "/api/live-state"])
def test_every_dynamic_route_ships_no_cache_headers(dashboard_server, path):
    headers = _fetch_headers(dashboard_server, path)

    cache_control = headers.get("Cache-Control", "")
    assert "no-store" in cache_control
    assert "no-cache" in cache_control
    assert headers.get("Pragma") == "no-cache"


def test_the_static_font_route_keeps_its_own_long_cache_header_unaffected(dashboard_server):
    """Regression proof: no-cache must not have been accidentally
    applied to the one route that genuinely wants long-lived caching."""
    from monitoring.live_status_server import STATIC_FONT_FILES

    filename = min(STATIC_FONT_FILES)
    headers = _fetch_headers(dashboard_server, f"/static/fonts/{filename}")

    assert headers.get("Cache-Control") == "public, max-age=2592000, immutable"
    assert "no-store" not in (headers.get("Cache-Control") or "")


# --- dashboard remains read-only even on the new/changed surface ---


def test_a_post_to_the_live_state_api_is_still_rejected(dashboard_server):
    import urllib.request as _u

    port = dashboard_server.server_address[1]
    request = _u.Request(f"http://127.0.0.1:{port}/api/live-state", method="POST", data=b"{}")
    with pytest.raises(urllib.error.HTTPError):
        _u.urlopen(request, timeout=5)
