"""Phase 2 Piece 11: real, browser-executed proof of the dashboard's
polling reliability logic (Requirement D) -- overlapping requests,
out-of-order responses, API failure/disconnected, and recovery. No pure
Python string assertion on the rendered HTML can prove any of this; it
requires the real JS actually running. Uses the same real, manually-
staged Chrome-for-Testing binary tests/test_dashboard_browser.py already
relies on -- skips cleanly, not a failure, on any machine where that
binary isn't staged at the same real path.

`window.__dashboardLiveState` (monitoring/live_status_server.py's own
render_dashboard) is a test-only hook, never referenced by any real
production code path, that exposes the real poll/applyLiveState
functions directly so these tests can drive them deterministically
instead of waiting on real setInterval timing (Playwright's real clock-
mocking API is used for the one scenario that genuinely needs elapsed
time -- DISCONNECTED -- never a real sleep).
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from config import Settings
from monitoring.live_status_server import (
    DISCONNECT_AFTER_SECONDS,
    STALE_AFTER_SECONDS,
    build_live_status_server,
)
from storage.database import Database
from tests._network_guard import (
    block_external_network_allow_loopback,  # noqa: F401 - autouse guard (Piece 20)
)

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright

_CHROME_PATH = Path(
    "C:/Users/prasanth/AppData/Local/ms-playwright/chromium-1243/chrome-win64/chrome.exe"
)

pytestmark = pytest.mark.skipif(
    not _CHROME_PATH.exists(),
    reason=f"real Chrome-for-Testing binary not staged at {_CHROME_PATH} on this machine",
)


def _loopback_only(page) -> None:
    """Phase 2 Piece 20: the browser itself may only reach the test's own
    loopback server -- the chart CDN and any other external request is
    aborted, so a test run never touches the internet."""
    from urllib.parse import urlsplit

    page.route("**/*", lambda route: route.continue_()
               if urlsplit(route.request.url).hostname in ("127.0.0.1", "localhost") else route.abort())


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


@pytest.fixture
def page(dashboard_server):
    port = dashboard_server.server_address[1]
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=str(_CHROME_PATH))
        pg = browser.new_page(viewport={"width": 1440, "height": 900})
        _loopback_only(pg)
        pg.goto(f"http://127.0.0.1:{port}/dashboard", wait_until="networkidle", timeout=20000)
        yield pg
        browser.close()


@pytest.fixture
def clock_page(dashboard_server):
    """For tests that need Playwright's fake-timer clock to govern the
    page's OWN setInterval calls (the periodic 1s connection-state
    ticker, the real LIVE_POLL_SECONDS poll interval) -- the clock must
    be installed BEFORE navigation, since a real `setInterval` already
    scheduled under the real clock is not retroactively governed by a
    fake clock installed afterwards."""
    port = dashboard_server.server_address[1]
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=str(_CHROME_PATH))
        pg = browser.new_page(viewport={"width": 1440, "height": 900})
        _loopback_only(pg)
        pg.clock.install()
        pg.goto(f"http://127.0.0.1:{port}/dashboard", wait_until="networkidle", timeout=20000)
        yield pg
        browser.close()


def _connection_state(page) -> str:
    return page.evaluate("window.__dashboardLiveState.getConnectionState()")


def _wait_poll_idle(page) -> None:
    page.wait_for_function("!window.__dashboardLiveState.isPollInFlight()", timeout=5000)


def _valid_state_payload(**overrides) -> dict:
    payload = {
        "health_computed_at": "2099-01-01T00:00:00+05:30",
        "fast_computed_at": "2099-01-01T00:00:00+05:30",
        "health_age_seconds": 0.0,
        "health_status": "FRESH",
        "market_session": "MARKET OPEN",
        "regime": None,
        "decision_ledger_timestamp": None,
        "latest_signal_timestamp": None,
        "latest_experiment": None,
        "latest_promotion_evaluation": None,
        "gate_verdict": "READY",
        "nifty_ltp": 24000.0,
        "realized_pnl_today": 0.0,
        "unrealized_pnl_today": 0.0,
        "total_pnl_today": 0.0,
        "position_open": False,
        "trades_today_count": 0,
        "events": [],
    }
    payload.update(overrides)
    return payload


# --- G.1: fresh backend response is marked fresh ---


def test_a_real_fresh_poll_marks_the_connection_live(page):
    page.evaluate(
        "(state) => window.__dashboardLiveState.applyLiveState(state)",
        _valid_state_payload(health_computed_at=__import__("datetime").datetime.now().isoformat()),
    )

    assert _connection_state(page) == "live"
    assert page.eval_on_selector("#stale-badge", "el => el.hidden") is True


# --- G.2: old source data is marked stale ---


def test_a_stuck_health_tier_is_marked_stale_while_polls_keep_succeeding(clock_page):
    """The real scenario STALE represents: the server keeps responding
    to every real poll (the connection itself is healthy -- lastSuccessAt
    keeps refreshing), but the real health_computed_at value it reports
    stops advancing (e.g. a genuinely stuck run_system_health_gate).
    Real elapsed time (Playwright's own fake clock, never a real sleep)
    is what makes an already-applied real timestamp become stale --
    injecting an already-old timestamp directly would instead be
    correctly REJECTED by the out-of-order guard (see the dedicated
    out-of-order test below), so this is the only real way to reach
    STALE."""
    frozen_health_timestamp = clock_page.evaluate("() => new Date().toISOString()")
    clock_page.route(
        "**/api/live-state",
        lambda route: route.fulfill(
            json=_valid_state_payload(health_computed_at=frozen_health_timestamp, fast_computed_at=frozen_health_timestamp)
        ),
    )
    clock_page.evaluate("() => window.__dashboardLiveState.poll()")
    _wait_poll_idle(clock_page)
    assert _connection_state(clock_page) == "live"  # real baseline confirmed fresh first

    # Real elapsed virtual time, advanced in real LIVE_POLL_SECONDS-sized
    # steps (not one large leap) so each due poll's real async fetch/
    # promise chain genuinely settles -- refreshing lastSuccessAt --
    # before the next step advances the clock further. Never DISCONNECTED
    # this way, while the health tier's own real age genuinely grows past
    # STALE_AFTER_SECONDS.
    from monitoring.live_status_server import LIVE_POLL_SECONDS

    steps = (STALE_AFTER_SECONDS + 15) // LIVE_POLL_SECONDS + 1
    for _ in range(int(steps)):
        clock_page.clock.fast_forward(LIVE_POLL_SECONDS * 1000)
        _wait_poll_idle(clock_page)

    assert _connection_state(clock_page) == "stale"
    assert clock_page.eval_on_selector("#stale-badge", "el => el.hidden") is False
    assert "STALE" in clock_page.eval_on_selector("#stale-badge", "el => el.textContent")


def test_an_old_response_is_rejected_by_the_out_of_order_guard_not_applied(page):
    """The real, structural reason the test above can't just inject an
    old timestamp directly: applyLiveState only ever moves the applied
    health/fast timestamps FORWARD, matching G.5's out-of-order
    requirement -- proven here directly against a real page's own
    already-fresh baseline from its real initial server render."""
    import datetime as dt

    old_timestamp = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=STALE_AFTER_SECONDS + 10)).isoformat()

    page.evaluate(
        "(state) => window.__dashboardLiveState.applyLiveState(state)",
        _valid_state_payload(health_computed_at=old_timestamp, fast_computed_at=old_timestamp),
    )

    assert _connection_state(page) == "live"  # the real, already-applied fresh baseline is kept


# --- G.3: missing source data is represented explicitly, never fabricated ---


def test_an_empty_payload_is_honestly_no_data_never_fabricated_live(page):
    page.evaluate("() => window.__dashboardLiveState.applyLiveState({})")

    assert _connection_state(page) == "no-data"
    assert "NO DATA" in page.eval_on_selector("#stale-badge", "el => el.textContent")


# --- G.4: API failure produces disconnected/error state ---


def test_a_real_sustained_api_failure_produces_disconnected(clock_page):
    """Uses Playwright's own real clock-mocking (never a real sleep) to
    advance past DISCONNECT_AFTER_SECONDS deterministically after a real
    simulated network failure."""
    clock_page.route("**/api/live-state", lambda route: route.abort("failed"))

    clock_page.clock.fast_forward((DISCONNECT_AFTER_SECONDS + 5) * 1000)

    assert _connection_state(clock_page) == "disconnected"
    assert "DISCONNECTED" in clock_page.eval_on_selector("#stale-badge", "el => el.textContent")


# --- G.5: frontend does not overwrite fresh state with an older response ---


def test_an_older_response_never_overwrites_already_applied_newer_real_data(page):
    newer = "2099-06-01T00:00:00+05:30"
    older = "2099-01-01T00:00:00+05:30"

    page.evaluate(
        "(state) => window.__dashboardLiveState.applyLiveState(state)",
        _valid_state_payload(health_computed_at=newer, fast_computed_at=newer, nifty_ltp=25000.0, realized_pnl_today=500.0),
    )
    page.evaluate(
        "(state) => window.__dashboardLiveState.applyLiveState(state)",
        _valid_state_payload(health_computed_at=older, fast_computed_at=older, nifty_ltp=1.0, realized_pnl_today=-999.0),
    )

    ltp_text = page.eval_on_selector('[data-live="nifty-ltp"]', "el => el.textContent")
    pnl_text = page.eval_on_selector('[data-live="realized-pnl"]', "el => el.textContent")
    assert ltp_text == "25000.00"
    assert "500.00" in pnl_text


# --- G.6: overlapping polling requests are prevented or safely handled ---


def test_overlapping_poll_calls_result_in_exactly_one_real_request(page):
    request_count = {"n": 0}

    def _count_and_delay(route):
        request_count["n"] += 1
        route.fulfill(json=_valid_state_payload())

    page.route("**/api/live-state", _count_and_delay)

    page.evaluate(
        "() => { window.__dashboardLiveState.poll(); window.__dashboardLiveState.poll(); window.__dashboardLiveState.poll(); }"
    )
    _wait_poll_idle(page)

    assert request_count["n"] == 1


# --- G.7: recovery after API failure works ---


def test_the_dashboard_recovers_automatically_once_the_backend_is_available_again(page):
    page.route("**/api/live-state", lambda route: route.abort("failed"))
    page.evaluate("() => window.__dashboardLiveState.poll()")
    _wait_poll_idle(page)

    page.unroute("**/api/live-state")
    page.route("**/api/live-state", lambda route: route.fulfill(
        json=_valid_state_payload(health_computed_at=__import__("datetime").datetime.now().isoformat())
    ))
    page.evaluate("() => window.__dashboardLiveState.poll()")
    _wait_poll_idle(page)

    assert _connection_state(page) == "live"


# --- polling stops/resumes cleanly (timer cleanup) ---


def test_polling_can_be_stopped_and_restarted_cleanly(page):
    page.evaluate("() => window.__dashboardLiveState.stopPolling()")
    calls_while_stopped = {"n": 0}
    page.route("**/api/live-state", lambda route: (calls_while_stopped.__setitem__("n", calls_while_stopped["n"] + 1), route.fulfill(json=_valid_state_payload()))[1])

    page.wait_for_timeout(200)  # brief, real settle time -- not a business-timing wait
    assert calls_while_stopped["n"] == 0

    page.evaluate("() => window.__dashboardLiveState.startPolling()")
    _wait_poll_idle(page)
    assert calls_while_stopped["n"] >= 1
