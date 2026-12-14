"""Phase 2 Piece 19: real-browser (Playwright/Chromium) proof of the
analytics sections -- rendering, honest empty states, per-panel
freshness, polling overlap/out-of-order/timeout handling, paging and
date filters, responsive layout, and that untrusted text (hypotheses,
reviewer comments, supervisor narratives, proposals, research
summaries) never executes.

Isolation: tmp fixture DBs only; the real dashboard server on loopback;
the in-process network guard allows loopback ONLY; the browser itself is
routed so any non-loopback request is aborted (the chart CDN included).
The health gate and live-LTP/candle readers are stubbed. Clock-
independent: no assertion depends on the wall-clock session; Playwright's
fake clock drives every elapsed-time scenario.
"""

from __future__ import annotations

import contextlib
import socket
from pathlib import Path
from urllib.parse import urlsplit

import pytest

import monitoring.dashboard_analytics as da
from tests._dashboard_fixtures import (
    _REAL_CONNECT,
    DAY2,
    MALICIOUS,
    NOW,
    append_memory,
    fixture_world,
    record_fixture_research,
    seed_ledger,
    seed_signals,
    serve,
)
from tests._network_guard import block_real_network  # noqa: F401 - autouse guard

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright

_CHROME_PATH = Path("C:/Users/prasanth/AppData/Local/ms-playwright/chromium-1243/chrome-win64/chrome.exe")

pytestmark = pytest.mark.skipif(
    not _CHROME_PATH.exists(),
    reason=f"real Chrome-for-Testing binary not staged at {_CHROME_PATH} on this machine",
)

SESSION_LABELS = {"MARKET OPEN", "MARKET CLOSED"}
COMBINED = " ".join(MALICIOUS)


@pytest.fixture
def allow_loopback(monkeypatch):
    """Playwright's own driver plumbing uses loopback sockets on Windows.
    Loopback is allowed; every other address stays blocked by the guard."""
    guarded = socket.socket.connect

    def _connect(sock, address, *args, **kwargs):
        if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1", "localhost"):
            return _REAL_CONNECT(sock, address, *args, **kwargs)
        return guarded(sock, address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", _connect)


def _rich_world(tmp_path):
    """Recorded learning report + proposals (Piece 16, fake Claude), a recorded
    single-model review with a supervisor narrative (Piece 17, fake reviewer),
    a recorded research report (Piece 18, synthetic candles) -- with every
    untrusted text field carrying the malicious payloads."""
    from tests.test_multi_model_review import (
        REFUTES,
        SUPPORTS,
        RoleReviewer,
        _proposal_world,
        _review,
    )

    settings, writer, pid = _proposal_world(tmp_path)
    answers = {
        "independent_reviewer": lambda facts: {**SUPPORTS(facts), "risks": list(MALICIOUS)},
        "adversarial_reviewer": {**REFUTES, "risks": list(MALICIOUS)},
        "supervisor": {"narrative": COMBINED},
    }
    _review(writer, pid, RoleReviewer(answers), writer=writer, supervisor_narrative=True)
    for i, payload in enumerate(MALICIOUS):
        append_memory(settings, "experiment", {"hypothesis": payload, "status": "PROPOSED"},
                      NOW.replace(second=i))
        append_memory(settings, "improvement_proposal", {
            "proposal_id": f"prop-xss-{i}", "version": 1, "status": "REVIEW_REQUIRED",
            "content": {"title": payload, "strategy": "TREND_CONTINUATION", "regime": "TREND_UP"}},
            NOW.replace(second=i))
    record_fixture_research(settings, ai_interpretation={"interpretation": COMBINED})
    seed_signals(settings)
    seed_ledger(settings)
    return settings


def _open(port, viewport=(1440, 900), install_clock=False, clock_time=None):
    p = sync_playwright().start()
    browser = p.chromium.launch(executable_path=str(_CHROME_PATH))
    context = browser.new_context(viewport={"width": viewport[0], "height": viewport[1]})
    requests_seen: list[tuple[str, str]] = []

    def _route(route):
        parts = urlsplit(route.request.url)
        if parts.hostname not in ("127.0.0.1", "localhost"):
            return route.abort()
        requests_seen.append((route.request.method, route.request.url))
        if parts.path == "/dashboard":
            # Test harness only: the page's 30 s <meta refresh> (real time,
            # not governed by the fake clock) must not reload mid-assertion.
            response = route.fetch()
            body = response.text().replace('<meta http-equiv="refresh"', '<meta data-test-disabled-refresh')
            return route.fulfill(response=response, body=body)
        return route.continue_()

    context.route("**/*", _route)
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    if install_clock:
        page.clock.install(time=clock_time) if clock_time is not None else page.clock.install()
    page.goto(f"http://127.0.0.1:{port}/dashboard", wait_until="domcontentloaded", timeout=30000)
    return p, browser, page, errors, requests_seen


def _close(p, browser):
    browser.close()
    p.stop()


def _wait_all_loaded(page):
    page.wait_for_function(
        "Array.from(document.querySelectorAll('[data-analytics-fresh]')).every(b => b.textContent !== 'LOADING')",
        timeout=30000)


def _badge(page, panel):
    return page.text_content(f'[data-analytics-fresh="{panel}"]')


def _section_text(page, panel):
    return page.eval_on_selector(f'[data-analytics-body="{panel}"]', "el => el.textContent")


# --- rendering and honest states ---------------------------------------------------


def test_every_panel_renders_with_its_own_badge_and_exact_empty_states(tmp_path, monkeypatch, allow_loopback):
    settings = fixture_world(tmp_path)
    with serve(settings, monkeypatch) as port:
        p, browser, page, errors, seen = _open(port)
        try:
            _wait_all_loaded(page)
            for panel in da.PANELS:
                assert _badge(page, panel) in {"LIVE", "NO_DATA"}, panel
            assert _badge(page, "research") == "NO_DATA" and _badge(page, "review") == "NO_DATA"
            assert _badge(page, "command") == "LIVE"
            assert "NO CLOSED TRADES" in _section_text(page, "trading")
            assert "NO_RESEARCH_DATA" in _section_text(page, "research")
            assert "UNDERLYING INDEX PROXY — NOT OPTION P&L" in _section_text(page, "research")
            assert "NO_REVIEW_DATA" in _section_text(page, "review")
            assert "INSUFFICIENT_DATA" in _section_text(page, "learning")
            assert "signals, not trades" in _section_text(page, "command")
            assert "UNSUPPORTED" in _section_text(page, "regime")
            meta = page.text_content('[data-analytics-meta="trading"]')
            assert "PROVENANCE MISSING" in meta and "Last successful update" in meta
            assert errors == []
            assert {m for m, _ in seen} == {"GET"}  # the page never issues a write
        finally:
            _close(p, browser)


def test_session_status_is_one_of_the_supported_labels_at_any_hour(tmp_path, monkeypatch, allow_loopback):
    settings = fixture_world(tmp_path)
    with serve(settings, monkeypatch) as port:
        p, browser, page, _, _ = _open(port)
        try:
            _wait_all_loaded(page)
            assert page.text_content('[data-live="market-session"]').strip() in SESSION_LABELS
            values = page.eval_on_selector_all('[data-analytics-body="command"] dt', """els => els
                .filter(e => e.textContent === 'Market session').map(e => e.nextElementSibling.textContent)""")
            assert len(values) == 1 and values[0] in {"OPEN", "CLOSED"}
            assert values[0] == page.text_content('[data-live="market-session"]').strip().replace("MARKET ", "")
        finally:
            _close(p, browser)


def test_research_review_and_learning_render_recorded_results(tmp_path, monkeypatch, allow_loopback):
    settings = _rich_world(tmp_path)
    with serve(settings, monkeypatch) as port:
        p, browser, page, errors, _ = _open(port)
        try:
            _wait_all_loaded(page)
            review = _section_text(page, "review")
            assert "SINGLE-MODEL REVIEW — NOT INDEPENDENT CORROBORATION" in review
            assert "MATERIAL_DISAGREEMENT" in review or "PARTIAL_AGREEMENT" in review
            research = _section_text(page, "research")
            assert research.count("ASSUMED") >= 5
            assert "TEST_FIXTURE" in page.text_content('[data-analytics-meta="research"]')
            assert "Wilson 95%" in _section_text(page, "learning")
            assert errors == []
        finally:
            _close(p, browser)


# --- untrusted text never executes -------------------------------------------------------


def test_malicious_text_in_all_five_untrusted_fields_never_executes(tmp_path, monkeypatch, allow_loopback):
    settings = _rich_world(tmp_path)
    with serve(settings, monkeypatch) as port:
        p, browser, page, errors, _ = _open(port)
        try:
            _wait_all_loaded(page)
            page.wait_for_timeout(500)
            assert page.evaluate("window.__xss") is None
            assert page.evaluate("document.querySelectorAll('[data-analytics-body] script, "
                                 "[data-analytics-body] img, [data-analytics-body] svg').length") == 0
            learning, review, research = (_section_text(page, x) for x in ("learning", "review", "research"))
            for payload in MALICIOUS:
                assert payload in learning      # hypothesis titles + improvement proposals
                assert payload in review        # reviewer comments + supervisor narrative
                assert payload in research      # research report summary (AI interpretation)
            hyp = page.eval_on_selector_all('[data-analytics-body="learning"] .a-list li', "els => els.map(e => e.textContent)")
            assert set(MALICIOUS) <= set(hyp)
            proposals = page.eval_on_selector_all('[data-analytics-body="learning"] td',
                                                  "els => els.map(e => e.textContent)")
            assert set(MALICIOUS) <= set(proposals)
            narrative = page.eval_on_selector_all('[data-analytics-body="review"] pre.a-text',
                                                  "els => els.map(e => e.textContent)")
            assert any(COMBINED in t for t in narrative)
            assert errors == []
        finally:
            _close(p, browser)


# --- per-panel freshness, failures, recovery -------------------------------------------------


def test_one_panel_failing_never_makes_it_live_and_recovers_after_reconnection(tmp_path, monkeypatch, allow_loopback):
    settings = fixture_world(tmp_path)
    with serve(settings, monkeypatch) as port:
        p, browser, page, _, _ = _open(port, install_clock=True)
        try:
            _wait_all_loaded(page)
            page.evaluate("window.__dashboardAnalytics.stopPolling()")
            page.route("**/api/analytics/research", lambda route: route.abort())
            page.evaluate("window.__dashboardAnalytics.fetchPanel('research', true)")
            page.wait_for_function("!window.__dashboardAnalytics.isInFlight('research')")
            page.clock.run_for((da.ANALYTICS_DISCONNECT_AFTER_SECONDS + 5) * 1000)
            page.evaluate("window.__dashboardAnalytics.fetchPanel('command', true)")
            page.wait_for_function("!window.__dashboardAnalytics.isInFlight('command')")
            page.clock.run_for(1500)
            assert _badge(page, "research") == "DISCONNECTED"
            assert _badge(page, "command") == "LIVE"   # its own success; never shared
            assert _badge(page, "risk") == "DISCONNECTED"  # no success for too long; not made LIVE by command
            assert "connection failed" in page.text_content('[data-analytics-meta="research"]')
            page.unroute("**/api/analytics/research")
            page.evaluate("window.__dashboardAnalytics.fetchPanel('research', true)")
            page.wait_for_function("!window.__dashboardAnalytics.isInFlight('research')")
            page.clock.run_for(1500)
            assert _badge(page, "research") == "NO_DATA"  # recovered: reachable, nothing recorded
        finally:
            _close(p, browser)


def test_stale_response_is_marked_stale_and_old_responses_never_overwrite_newer(tmp_path, monkeypatch, allow_loopback):
    settings = fixture_world(tmp_path)
    with serve(settings, monkeypatch) as port:
        p, browser, page, _, _ = _open(port, install_clock=True)
        try:
            _wait_all_loaded(page)
            page.evaluate("window.__dashboardAnalytics.stopPolling()")
            result = page.evaluate("""(staleS) => {
              const A = window.__dashboardAnalytics;
              const body = (text, asOf) => ({meta: {status: 'OK', as_of: asOf}, served_at: new Date(Date.now()).toISOString(),
                                             view: {banners: [{tone: 'info', text}], blocks: []}});
              const now = Date.now();
              const seq = A.nextSeq('history');
              const newer = A.applyResponse('history', body('NEWER', new Date(now).toISOString()), seq + 10);
              const older = A.applyResponse('history', body('OLDER', new Date(now - 5000).toISOString()), seq + 5);
              const sameSeqOlder = A.applyResponse('history', body('OLDER-SAME-SEQ', new Date(now - 9000).toISOString()), seq + 10);
              const staleSeq = A.nextSeq('health') + 20;
              A.applyResponse('health', body('STALE-BODY', new Date(now - (staleS + 30) * 1000).toISOString()), staleSeq);
              return {newer, older, sameSeqOlder};
            }""", da.ANALYTICS_STALE_AFTER_SECONDS)
            assert result == {"newer": True, "older": False, "sameSeqOlder": False}
            assert "NEWER" in _section_text(page, "history") and "OLDER" not in _section_text(page, "history")
            page.clock.run_for(1500)
            assert _badge(page, "health") == "STALE"
            assert "STALE-BODY" in _section_text(page, "health")  # shown, but marked STALE -- never as LIVE
        finally:
            _close(p, browser)


def test_polling_never_overlaps_and_a_hung_request_times_out(tmp_path, monkeypatch, allow_loopback):
    settings = fixture_world(tmp_path)
    with serve(settings, monkeypatch) as port:
        p, browser, page, _, _ = _open(port, install_clock=True)
        try:
            _wait_all_loaded(page)
            page.evaluate("window.__dashboardAnalytics.stopPolling()")
            held = []
            page.route("**/api/analytics/command", lambda route: held.append(route))
            before = page.evaluate("window.__dashboardAnalytics.attempts('command')")
            page.evaluate("window.__dashboardAnalytics.fetchPanel('command')")
            page.wait_for_function("window.__dashboardAnalytics.isInFlight('command')")
            page.evaluate("window.__dashboardAnalytics.fetchPanel('command'); window.__dashboardAnalytics.fetchPanel('command')")
            assert page.evaluate("window.__dashboardAnalytics.attempts('command')") == before + 1  # no overlap
            from monitoring.dashboard_analytics_ui import ANALYTICS_REQUEST_TIMEOUT_SECONDS

            page.clock.run_for((ANALYTICS_REQUEST_TIMEOUT_SECONDS + 1) * 1000)
            page.wait_for_function("!window.__dashboardAnalytics.isInFlight('command')", timeout=10000)
            page.clock.run_for((da.ANALYTICS_DISCONNECT_AFTER_SECONDS + 5) * 1000)
            assert _badge(page, "command") == "DISCONNECTED"
            assert "request timed out" in page.text_content('[data-analytics-meta="command"]')
            for route in held:
                with contextlib.suppress(Exception):  # the browser already cancelled it
                    route.abort()
        finally:
            _close(p, browser)


# --- paging, date filters, responsive -----------------------------------------------------------


def test_pagination_links_and_date_filters_drive_bounded_queries(tmp_path, monkeypatch, allow_loopback):
    settings = fixture_world(tmp_path)
    seed_signals(settings, per_day=30, days=(DAY2.replace(day=1),))  # 6 + 30 signals
    with serve(settings, monkeypatch) as port:
        p, browser, page, _, seen = _open(port)
        try:
            _wait_all_loaded(page)
            info = page.text_content('[data-analytics-body="trading"] .a-page-info')
            assert info.startswith("1–25 of 36")
            page.click('[data-analytics-next="trading"]')
            page.wait_for_function("document.querySelector('[data-analytics-body=\"trading\"] .a-page-info')"
                                   ".textContent.startsWith('26–36')", timeout=15000)
            assert any("offset=25" in url for _, url in seen)
            page.fill('[data-analytics-start="trading"]', "2026-09-07")
            page.fill('[data-analytics-end="trading"]', "2026-09-07")
            page.click('[data-analytics-apply="trading"]')
            page.wait_for_function("document.querySelector('[data-analytics-body=\"trading\"] .a-page-info')"
                                   ".textContent.startsWith('1–3 of 3')", timeout=15000)
            page.fill('[data-analytics-start="history"]', "2026-01-01")
            page.fill('[data-analytics-end="history"]', "2026-09-07")
            page.click('[data-analytics-apply="history"]')
            page.wait_for_function("document.querySelector('[data-analytics-filter-error=\"history\"]').textContent"
                                   ".includes('date range exceeds 93 days')", timeout=15000)
            assert "<" not in page.text_content('[data-analytics-filter-error="history"]')
        finally:
            _close(p, browser)


@pytest.mark.parametrize("viewport", [(390, 844), (768, 1024), (1440, 900)])
def test_analytics_sections_fit_the_viewport(tmp_path, monkeypatch, allow_loopback, viewport):
    settings = fixture_world(tmp_path)
    with serve(settings, monkeypatch) as port:
        p, browser, page, errors, _ = _open(port, viewport=viewport)
        try:
            _wait_all_loaded(page)
            overflow = page.evaluate("""() => Array.from(document.querySelectorAll('.analytics-panel'))
                .map(s => s.getBoundingClientRect()).filter(r => r.right > window.innerWidth + 1).length""")
            assert overflow == 0
            assert page.is_visible("#analytics-command") and page.is_visible("#analytics-history")
            assert errors == []
        finally:
            _close(p, browser)


def test_a_skewed_client_clock_does_not_make_fresh_panels_stale(tmp_path, monkeypatch, allow_loopback):
    """Freshness is computed in server time (served_at - as_of), so a device
    whose clock is 10 minutes ahead still sees fresh panels as LIVE."""
    import time as _time

    settings = fixture_world(tmp_path)
    with serve(settings, monkeypatch) as port:
        p, browser, page, _, _ = _open(port, install_clock=True, clock_time=(_time.time() + 600) * 1000)
        try:
            _wait_all_loaded(page)
            page.clock.run_for(1500)
            assert _badge(page, "command") == "LIVE" and _badge(page, "risk") == "LIVE"
        finally:
            _close(p, browser)
