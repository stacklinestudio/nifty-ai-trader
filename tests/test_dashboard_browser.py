"""Real, browser-driven behavior that no pure-HTML assertion can prove:
the notifications popover's click-outside-to-close JS, and that a click
on its own icon still toggles it normally. Uses the real, manually-
staged Chrome-for-Testing binary this project's own visual-QA passes
already rely on (Playwright's own downloader fails to reach its CDN in
this environment, confirmed earlier this session) -- skips cleanly,
not a failure, on any machine where that binary isn't staged at the
same real path.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from config import Settings
from monitoring.live_status_server import build_live_status_server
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


def _popover_open_and_visible(page) -> bool:
    return page.eval_on_selector(
        "#notifications",
        "el => el.hasAttribute('open') && "
        "getComputedStyle(el.querySelector('.popover-content')).display !== 'none'",
    )


def test_clicking_outside_the_open_popover_closes_it(page):
    """The real, explicit requirement under test: a click anywhere else
    on the real page must close the real, already-open popover -- not
    just that a click listener exists somewhere."""
    page.click("#notifications summary")
    assert _popover_open_and_visible(page) is True

    # A real click well outside the <details> element -- the page body,
    # on the session-status chip. Its label is computed from the wall
    # clock ("MARKET OPEN" during NSE hours, "MARKET CLOSED" otherwise);
    # matching either keeps this test independent of when it runs
    # (Phase 2 Piece 18 fix: it previously failed during market hours).
    page.click("text=/MARKET (OPEN|CLOSED)/", timeout=5000)

    assert _popover_open_and_visible(page) is False
    assert page.eval_on_selector("#notifications", "el => el.hasAttribute('open')") is False


def test_clicking_the_icon_itself_still_toggles_normally(page):
    """The click-outside listener must never interfere with the native
    open/close toggle on the icon itself."""
    assert _popover_open_and_visible(page) is False

    page.click("#notifications summary")
    assert _popover_open_and_visible(page) is True

    page.click("#notifications summary")
    assert _popover_open_and_visible(page) is False


def test_clicking_real_chrome_text_no_longer_produces_a_text_selection_caret(page):
    """The real bug this fixes, reproduced exactly as it was found: a
    plain click on real UI chrome text ("MARKET CLOSED") used to leave
    window.getSelection() in a real "Caret" state (the browser's own
    native text-insertion-point indicator) because that text was
    genuinely selectable (user-select: auto, the default) -- not a
    contenteditable/input bug, confirmed separately. user-select: none
    on chrome classes prevents the browser from placing that caret at
    all."""
    # Either clock-dependent label of the same chrome chip (see above).
    market_status = page.locator("text=/MARKET (OPEN|CLOSED)/").last
    box = market_status.bounding_box()
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)

    selection_type = page.evaluate("window.getSelection().type")
    assert selection_type != "Caret"


def test_real_values_stay_selectable_after_the_caret_fix(page):
    """The fix must be scoped, not blanket -- a real numeric value
    (the hero NIFTY price / no-data label) must still be genuinely
    selectable, since a person may want to copy it."""
    computed_user_select = page.eval_on_selector(".hero-ltp", "el => getComputedStyle(el).userSelect")
    assert computed_user_select == "text"


# A first pass at this fix used a deny-list of chrome classes and missed
# real elements a follow-up Playwright sweep found still selectable
# (.blocked-banner's <strong>/<li> text, .health-tile-label/-status/
# -detail, .hero-change, bare label <span>s like "Realized"/"Unrealized").
# The fix was inverted to an allow-list (user-select: none on <body> by
# default, specific value classes opt back into user-select: text) --
# this samples one real element from each of the sections the user
# flagged as still broken and proves none of them produce a caret,
# while a real value elsewhere on the same page still does.
_CARET_FREE_LOCATIONS = {
    "sidebar nav-group-label": ".nav-group-label",
    "topbar brand": ".topbar-brand",
    "System Health tile label": ".health-tile-label",
    "P&L card bare label": "text=Realized",
    "Data Foundation stage-label": ".stage-label",
    "AI Pipeline node-label": ".node-label",
    "event timeline empty-state text": ".not-yet",
}


@pytest.mark.parametrize("location_name,selector", list(_CARET_FREE_LOCATIONS.items()))
def test_no_caret_appears_across_real_sections(page, location_name, selector):
    target = page.locator(selector).first
    target.scroll_into_view_if_needed()
    box = target.bounding_box()
    assert box is not None, f"{location_name} ({selector}) not found/visible on the real page"
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)

    selection_type = page.evaluate("window.getSelection().type")
    assert selection_type != "Caret", f"{location_name} ({selector}) still produces a text-selection caret"


def test_a_real_value_still_shows_a_real_selection_when_clicked(page):
    """Proves the allow-list works both ways on the same page as the
    zero-caret sweep above: the hero NIFTY price area is a real value
    slot (user-select: text) and clicking it must still place a real
    browser selection -- confirming the fix didn't over-correct into a
    blanket suppression."""
    hero = page.locator(".hero-ltp").first
    box = hero.bounding_box()
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)

    selection_type = page.evaluate("window.getSelection().type")
    assert selection_type in ("Caret", "Range")
