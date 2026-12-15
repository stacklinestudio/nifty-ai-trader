"""Brief 25: a small, local, READ-ONLY live trade-monitoring web page.

Reuses Python's own standard library `http.server` -- no new
dependency. This project's stack currently has zero web frameworks;
adding one (Flask/FastAPI) just for a single, tiny, read-only status
page would be a much larger real addition than the page itself. The
stdlib's `ThreadingHTTPServer` is the real, already-available "simplest
thing given the current stack."

Real data source: the exact same `storage.database.Database::
open_positions` table `Orchestrator` already maintains for real crash
recovery -- never a new one. Previously that row was only ever written
once, at `open_position()` time, and went stale immediately; Brief 25
also makes `Orchestrator.supervise_once` re-persist it on every real
observed tick (see agents/orchestrator.py) so this page's real LTP/
trailed-stop are genuinely current, not a snapshot from entry.

Read-only by construction, not just by convention: this module defines
no `do_POST`/`do_PUT`/`do_DELETE` handler anywhere -- `BaseHTTPRequest
Handler`'s own default response for any of those is a real 501 Not
Implemented. There is no route, anywhere, that can close or modify a
position.

Network exposure (Phase 2 Piece 20): the server binds LOOPBACK
(127.0.0.1, this machine only) by default. Local-network access is an
explicit opt-in (DASHBOARD_BIND_HOST) that requires a DASHBOARD_ACCESS_TOKEN
of at least DASHBOARD_MIN_TOKEN_CHARS characters; every non-loopback request
must then authenticate on every route. Nothing here forwards a port, opens a
tunnel or does any cloud hosting.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import socket
import threading
from collections.abc import Callable
from datetime import date, datetime, time
from datetime import timezone as _dt_timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from config import IST, Settings
from storage.database import Database

logger = logging.getLogger(__name__)

DEFAULT_PORT = 8765
REFRESH_SECONDS = 7
LIVE_PATH = "/live"
DASHBOARD_PATHS = ("/", "/dashboard")
CANDLES_API_PATH = "/api/candles"
LIVE_STATE_API_PATH = "/api/live-state"
# Phase 2 Piece 19: read-only analytics slow tier (see
# monitoring/dashboard_analytics.py). Separate from LIVE_STATE_API_PATH.
ANALYTICS_API_PREFIX = "/api/analytics/"
# Command Center v3: the client polls LIVE_STATE_API_PATH this often to
# patch specific real values (LTP, P&L, verdict, latest events) without
# a full page reload -- see build_live_state_payload's own docstring
# for why this real, tested AJAX-poll fallback was chosen over
# real SSE/WebSocket streaming. Faster than DASHBOARD_REFRESH_SECONDS
# (below) since it reuses the same cached view -- a real, cheap client
# poll, not a new expensive backend recomputation.
LIVE_POLL_SECONDS = 10
STATIC_FONTS_PREFIX = "/static/fonts/"

# UI redesign v2: real, self-hosted WOFF2 font binaries (see
# monitoring/static/fonts/README.md) -- the dashboard's typography must
# not depend on an external Google Fonts request succeeding at render
# time. Served by a real, read-only, GET-only route below; never a new
# write path. Filename allowlist, not a free-form path join, so this
# route can never be tricked into reading an arbitrary file off disk.
STATIC_FONTS_DIR = Path(__file__).resolve().parent / "static" / "fonts"
STATIC_FONT_FILES = {
    "inter-400.woff2", "inter-500.woff2", "inter-600.woff2", "inter-700.woff2",
    "jetbrains-mono-400.woff2", "jetbrains-mono-500.woff2", "jetbrains-mono-600.woff2", "jetbrains-mono-700.woff2",
}

# Final Brief: the dashboard's own real System Health Gate call makes a
# real live Kite API request AND sends real Discord/Telegram probe
# messages (see check_kite_connection/check_notifications). Recomputing
# it on every single browser poll would mean a real Kite API hit and
# two real chat messages every few seconds -- this throttles real
# recomputation to once per this many seconds; requests in between
# reuse the last real computed view (still labeled with its own real
# "as of" timestamp, never silently stale-and-unmarked).
DASHBOARD_REFRESH_SECONDS = 30

# A real value is considered stale on the client once the server's own
# real `computed_at` is older than this -- dims the live-marked values
# and shows an honest STALE badge rather than silently leaving an old
# number looking current.
STALE_AFTER_SECONDS = DASHBOARD_REFRESH_SECONDS * 2

# Phase 2 Piece 11: a real, explicit, dashboard-only threshold -- no
# existing project convention already covers "how long can the browser
# go without a genuinely SUCCESSFUL /api/live-state poll before we tell
# the viewer the connection itself looks down," so this is a new,
# conservative one, chosen the same way STALE_AFTER_SECONDS already was
# (a small multiple of the real poll interval it measures against), not
# tuned against any real trading/backtest data. This governs ONLY the
# dashboard's own DISCONNECTED badge -- it can never block, delay, or
# alter a real trading decision; the live trading loop has no dependency
# on this module at all.
DISCONNECT_AFTER_SECONDS = LIVE_POLL_SECONDS * 3

# Final Brief: real, already-archived candle data (Brief 4-15's own
# real minute-bar CSVs). No live tick-to-candle pipeline exists yet in
# this project -- this is the most recent REAL archived data, read
# fresh on every real poll (so it picks up anything a future real
# process appends), not a live intraday feed. Stated honestly on the
# dashboard itself, not implied to be more than it is.
CANDLE_DATA_DIR = Path("data/private")


_REPO_ROOT = Path(__file__).resolve().parent.parent
_cached_git_commit_hash: str | None = None


def real_git_commit_hash() -> str:
    """The real current git commit this server is running from -- a
    real, visible build marker (rendered in the page footer) so
    staleness -- an old cached page, a browser tab that never reloaded,
    a server process still running a previous build -- is immediately
    obvious, the same way the DEMO DATA banner already makes demo mode
    unmistakable. A real bug report tonight (a redesign that looked
    unchanged) turned out to need exactly this: no prior way existed to
    tell, from the page itself, whether what's on screen was actually
    built from the current code. A real `git rev-parse` subprocess
    call, cached for this process's lifetime (the commit a running
    process was started from cannot change without restarting it, so
    re-running this every single render would only add real latency for
    no real new information) -- honestly "unknown" if git or a real
    checkout isn't available, never a fabricated hash."""
    global _cached_git_commit_hash
    if _cached_git_commit_hash is None:
        import subprocess

        try:
            result = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                capture_output=True, text=True, timeout=3, cwd=_REPO_ROOT, check=False,
            )
            _cached_git_commit_hash = result.stdout.strip() if result.returncode == 0 else "unknown"
        except (OSError, subprocess.SubprocessError):
            _cached_git_commit_hash = "unknown"
    return _cached_git_commit_hash


def real_local_ip() -> str:
    """The machine's real local network address -- never a public IP,
    never localhost, so a link handed to another real device on the
    same real local network actually resolves. The UDP "connect" below
    sends nothing real over the wire (UDP has no handshake); it only
    asks the OS which real local interface/address would be used to
    route toward that address, which is exactly the real local IP other
    devices on the same network should use. Falls back to 127.0.0.1 on
    any real socket error -- never raises, never guesses further."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


# --- Phase 2 Piece 20: network exposure ---------------------------------
#
# Loopback by default. LAN binding is an explicit opt-in that REQUIRES a
# strong access token; without one the server stays on loopback (never a
# crash -- a misconfigured dashboard must not stop the trading day).
LOOPBACK_HOST = "127.0.0.1"
DASHBOARD_MIN_TOKEN_CHARS = 24
AUTH_COOKIE_NAME = "nifty_dashboard_session"
AUTH_QUERY_PARAM = "token"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def is_loopback_address(address: str | None) -> bool:
    if not address:
        return False
    address = address.removeprefix("::ffff:")
    return address in _LOOPBACK_HOSTS or address.startswith("127.")


def dashboard_token_valid(settings: Settings | None) -> bool:
    token = (getattr(settings, "dashboard_access_token", "") or "").strip()
    return len(token) >= DASHBOARD_MIN_TOKEN_CHARS


def effective_bind_host(settings: Settings | None) -> str:
    """The host the server will actually bind. A non-loopback request
    without a valid token is downgraded to loopback (and logged, without
    the token)."""
    requested = (getattr(settings, "dashboard_bind_host", "") or LOOPBACK_HOST).strip()
    if is_loopback_address(requested):
        return LOOPBACK_HOST if requested == "localhost" else requested
    if not dashboard_token_valid(settings):
        logger.warning(
            "dashboard_lan_binding_refused requested_host=%s reason=DASHBOARD_ACCESS_TOKEN missing or shorter "
            "than %d characters; binding %s instead", requested, DASHBOARD_MIN_TOKEN_CHARS, LOOPBACK_HOST,
        )
        return LOOPBACK_HOST
    return requested


def _session_value(token: str) -> str:
    """The cookie carries an HMAC of the token, never the token itself."""
    return hmac.new(token.encode("utf-8"), b"nifty-dashboard-session-v1", hashlib.sha256).hexdigest()


def _url_host(settings: Settings, ip: str | None) -> str:
    if ip:
        return ip
    # A loopback-bound server is unreachable from any other device, so a
    # LAN address in a notification link would be a dead link.
    return LOOPBACK_HOST if is_loopback_address(effective_bind_host(settings)) else real_local_ip()


def live_status_url(settings: Settings, ip: str | None = None) -> str:
    return f"http://{_url_host(settings, ip)}:{settings.live_status_port}{LIVE_PATH}"


def dashboard_url(settings: Settings, ip: str | None = None) -> str:
    """Final Brief: the one-page Command Center dashboard's own real
    URL -- same host/port as `live_status_url`, different path. Piece 20:
    the host follows the real binding (loopback by default). The access
    token is NEVER placed in this URL (it would land in chat history)."""
    return f"http://{_url_host(settings, ip)}:{settings.live_status_port}/dashboard"


def build_mock_demo_position(now: datetime | None = None) -> dict[str, Any]:
    """Brief 26: a clearly synthetic position view -- round, obviously
    fake numbers and a symbol literally prefixed "DEMO-", never derived
    from any real trade -- for `python main.py demo-live-link` to write
    via `Database.save_demo_position` (a wholly separate real table,
    never `open_positions`). `is_demo=True` is the real, structural flag
    `render_page` checks to show the DEMO banner; it is never left to a
    string match on the symbol or any other incidental field."""
    timestamp = (now or datetime.now(IST)).isoformat()
    entry, current_ltp, quantity = 100.0, 108.5, 65
    return {
        "open": True,
        # A real-shaped, obviously-fake instrument_token -- present so
        # `demo-live-link` can exercise the exact same kite_chart_url()
        # call the real PAPER_FILL path makes, without ever pointing at
        # a real, tradeable contract. 999999999 is not a real Kite
        # instrument_token in this project's real archived instrument
        # dumps; the resulting URL is clearly a demo, not a working
        # chart link.
        "instrument_token": 999999999,
        "is_demo": True,
        "symbol": "DEMO-NIFTY00000CE",
        "direction": "CALL",
        "setup_type": "DEMO_SETUP",
        "entry": entry,
        "current_ltp": current_ltp,
        "current_stop": 96.0,
        "original_stop": 95.0,
        "stop_was_trailed": True,
        "target": 130.0,
        "quantity": quantity,
        "unrealized_pnl": (current_ltp - entry) * quantity,
        "opened_at": timestamp,
        "last_quote_at": timestamp,
        "mae": 0.0,
        "mfe": 8.5,
    }


def _position_view_from_state(state: Any) -> dict[str, Any]:
    """Shapes one real `PositionState` into the dict both `/live` and
    the dashboard render. `instrument_token` (Final Brief follow-up):
    the same real value the PAPER_FILL notification's Kite chart link
    is built from -- carried through PositionState/its persistence so
    the dashboard's own position card can build the identical real
    `kite_chart_url()`, not just the outbound notification."""
    unrealized_pnl = (state.last_valid_ltp - state.thesis.entry) * state.thesis.quantity
    return {
        "open": True,
        "is_demo": False,
        "symbol": state.thesis.symbol,
        "direction": state.thesis.candidate.direction,
        "setup_type": state.thesis.candidate.setup_type,
        "entry": state.thesis.entry,
        "current_ltp": state.last_valid_ltp,
        "current_stop": state.current_stop,
        "original_stop": state.thesis.stop,
        "stop_was_trailed": state.current_stop != state.thesis.stop,
        "target": state.thesis.target,
        "quantity": state.thesis.quantity,
        "unrealized_pnl": unrealized_pnl,
        "opened_at": state.opened_at.isoformat(),
        "last_quote_at": state.last_quote_at.isoformat(),
        "mae": state.mae,
        "mfe": state.mfe,
        "instrument_token": state.entry_instrument_token,
        "order_id": state.entry_order_id,
    }


def all_open_position_views(database: Database) -> list[dict[str, Any]]:
    """Every real row currently in `open_positions`, most-recently-opened
    first. Defensive-only: the real architecture (DailyLimits + entry-
    scan pausing during supervision, since Brief 3/6) only ever allows
    ONE real open position at a time -- this returning more than one
    entry is NOT an expected scenario, and Monday's real session should
    never actually exercise that path. This exists purely so the
    dashboard can render safely (show every real row plainly) rather
    than silently dropping all but one, or crashing, if that invariant
    were ever violated. Never includes demo data -- callers that want
    the demo fallback handle it themselves (see
    `current_position_view`/`build_dashboard_view`)."""
    from execution.position_persistence import position_state_from_dict

    rows = database.open_positions()
    views = [_position_view_from_state(position_state_from_dict(row["state"])) for row in rows]
    return list(reversed(views))


def current_position_view(database: Database) -> dict[str, Any]:
    """The real, current open-position state, read directly from the
    real, already-existing `open_positions` table -- no new data
    source. `{"open": False}` plainly whenever nothing real is open and
    no real demo state exists, never stale data from the last real
    trade. If more than one real row somehow exists (see
    `all_open_position_views`'s own docstring -- not an expected
    scenario), this returns only the most recently opened, matching
    `/live`'s single-position display; the dashboard's own position
    card uses `all_open_position_views` directly so it can render every
    real row instead.

    Brief 26: a real open position ALWAYS takes priority over demo/mock
    data -- checked first, and if present, demo state is never even
    read. This means lingering demo data (e.g. a forgotten `demo-live-
    link` run) can never mask or be confused with a real position; at
    worst it fills in for the "no open position" case until cleared.

    `position_state_from_dict` (via `all_open_position_views`) is
    imported lazily, not at module level -- it pulls in execution.
    position_persistence -> agents.contracts, and `agents/__init__.py`
    eagerly imports agents.orchestrator, which itself now imports this
    module (for `live_status_url`). Importing at module level here
    would create a real circular import that only fails depending on
    which module happens to be imported first -- confirmed live
    (`python -c "from monitoring.live_status_server import
    live_status_url"` failed before this fix, while `python main.py
    ...` happened to work only because main.py's own import order loads
    agents.orchestrator first by chance). Deferring this import avoids
    depending on import order at all."""
    views = all_open_position_views(database)
    if views:
        return views[0]
    demo = database.demo_position()
    if demo is not None:
        return demo  # already real-shaped, with is_demo=True baked in by _mock_demo_position
    return {"open": False}


def render_page(view: dict[str, Any], refresh_seconds: int = REFRESH_SECONDS, now: datetime | None = None) -> str:
    """A pure function -- no I/O -- so its real output is directly
    testable against a real or synthetic `view` dict without a live
    server. Auto-refreshes via a plain `<meta http-equiv="refresh">` --
    the real, simplest mechanism given zero JS is already needed for
    anything else on this page."""
    is_demo = bool(view.get("is_demo"))
    demo_banner = (
        '<div class="demo-banner">DEMO DATA &mdash; NOT A REAL POSITION</div>' if is_demo else ""
    )
    if not view.get("open"):
        body = (
            "<h1>No open position</h1>"
            "<p>Nothing is currently open. This page keeps checking -- "
            "it will show the real position the moment one opens.</p>"
        )
    else:
        pnl = view["unrealized_pnl"]
        pnl_class = "profit" if pnl >= 0 else "loss"
        trailed_note = " (trailed from entry stop)" if view["stop_was_trailed"] else ""
        quote_label = "Last quote at" if is_demo else "Last real quote at"
        pnl_label = "Unrealized P&amp;L (demo, not real)" if is_demo else "Unrealized P&amp;L (before real exit costs)"
        body = f"""
{demo_banner}
<h1>{view['symbol']} &mdash; {view['direction']} ({view['setup_type']})</h1>
<table>
<tr><td>Entry</td><td>{view['entry']:.2f}</td></tr>
<tr><td>Current LTP</td><td>{view['current_ltp']:.2f}</td></tr>
<tr><td>Current stop{trailed_note}</td><td>{view['current_stop']:.2f}</td></tr>
<tr><td>Original stop</td><td>{view['original_stop']:.2f}</td></tr>
<tr><td>Target</td><td>{view['target']:.2f}</td></tr>
<tr><td>Quantity</td><td>{view['quantity']}</td></tr>
<tr><td>{pnl_label}</td><td class="{pnl_class}">{pnl:+.2f}</td></tr>
<tr><td>MAE / MFE</td><td>{view['mae']:.2f} / {view['mfe']:.2f}</td></tr>
<tr><td>Opened at</td><td>{view['opened_at']}</td></tr>
<tr><td>{quote_label}</td><td>{view['last_quote_at']}</td></tr>
</table>
{demo_banner}
"""
    timestamp = (now or datetime.now(IST)).isoformat(timespec="seconds")
    title = "NIFTY AI Trader -- Live Position (DEMO DATA)" if is_demo else "NIFTY AI Trader -- Live Position"
    footer_demo_note = (
        " This is DEMO DATA, not a real position -- see python main.py demo-live-link." if is_demo else ""
    )
    return f"""<!doctype html>
<html>
<head>
<meta http-equiv="refresh" content="{refresh_seconds}">
<meta charset="utf-8">
<title>{title}</title>
<style>
body {{ font-family: system-ui, sans-serif; padding: 2em; background: #fafafa; color: #111; }}
table {{ border-collapse: collapse; margin-top: 1em; }}
td {{ padding: 6px 16px; border-bottom: 1px solid #ddd; }}
td:first-child {{ color: #555; }}
.profit {{ color: #0a7a2a; font-weight: bold; }}
.loss {{ color: #b30000; font-weight: bold; }}
.footer {{ margin-top: 2em; color: #888; font-size: 0.9em; }}
.demo-banner {{
  background: #b30000; color: #fff; font-weight: bold; font-size: 1.3em;
  padding: 12px 20px; margin: 0 0 1em 0; text-align: center; letter-spacing: 0.05em;
  border: 3px solid #7a0000;
}}
</style>
</head>
<body>
{body}
<p class="footer">Read-only, viewing only -- no controls here.
Auto-refreshes every {refresh_seconds}s. Rendered at {timestamp}.{footer_demo_note}</p>
</body>
</html>"""


# --- Final brief: real Kite chart link ----------------------------------


def kite_chart_url(exchange: str, tradingsymbol: str, instrument_token: int | None) -> str | None:
    """The real, documented Kite chart URL pattern:
    https://kite.zerodha.com/chart/ext/tvc/{exchange}/{tradingsymbol}/{instrument_token}
    -- confirmed live (2026-09-06) to send real X-Frame-Options:
    SAMEORIGIN and Content-Security-Policy: frame-ancestors 'self'
    https://*.zerodha.com ...; headers, meaning it genuinely CANNOT be
    embedded in an iframe on this (or any non-Zerodha) origin. Never
    embedded here -- only ever offered as a real, clickable link that
    opens in the viewer's own browser tab, where it works exactly like
    any other kite.zerodha.com page IF that browser already has a real,
    active Kite login session (the bot's own API access token is
    separate and has no bearing on this). Returns None, never a
    fabricated URL, when the real tradingsymbol/instrument_token aren't
    both known."""
    if not tradingsymbol or instrument_token is None:
        return None
    return f"https://kite.zerodha.com/chart/ext/tvc/{exchange}/{tradingsymbol}/{instrument_token}"


# --- Final brief: real NIFTY LTP (reuses the gate's own live-session pattern) ---


def check_nifty_ltp(settings: Settings, kite_factory: Callable[[], object] | None = None) -> dict[str, Any]:
    """Real, live NIFTY LTP via the same real Kite REST pattern already
    used throughout this project (Brief 19's own kite.quote(["NSE:NIFTY
    50"]) calls, monitoring/system_health_gate.py's own kite_connection
    check) -- not a new data source, the same real mechanism reused."""
    if not (settings.kite_api_key and settings.kite_access_token):
        return {"status": "FAIL", "detail": "no real Kite credentials configured", "ltp": None}
    if kite_factory is None:
        try:
            from kiteconnect import KiteConnect
        except ImportError:
            return {"status": "FAIL", "detail": "kiteconnect not installed", "ltp": None}

        def kite_factory() -> object:
            kite = KiteConnect(api_key=settings.kite_api_key)
            kite.set_access_token(settings.kite_access_token)
            return kite

    try:
        kite = kite_factory()
        quote = kite.quote(["NSE:NIFTY 50"])
        ltp = quote["NSE:NIFTY 50"]["last_price"]
    except Exception as exc:  # noqa: BLE001 - any real API/auth failure means no real LTP is available right now.
        return {"status": "FAIL", "detail": f"real quote fetch failed: {type(exc).__name__}: {exc}", "ltp": None}
    return {"status": "OK", "detail": f"real NIFTY LTP {ltp}", "ltp": ltp}


# Kite's own fixed instrument_token for the NSE NIFTY 50 index -- a stable,
# Kite-assigned value (not something this project computes), so duplicating
# it here is safe. Not imported from execution/live_context.py's own
# identical NIFTY_INDEX_TOKEN: that module pulls in agents.* at import
# time, a real circular-import hazard this file already hit once (see
# _build_pnl_position_events_view's own history). data/option_tick_
# capture.py duplicates this same real constant for the same reason --
# this is the third, not a new pattern.
NIFTY_INDEX_TOKEN = 256265


def check_live_intraday_candles(
    settings: Settings, kite_factory: Callable[[], object] | None = None, now: datetime | None = None
) -> list[dict[str, Any]] | None:
    """Real, live intraday NIFTY candles for TODAY's actual session, via
    the exact same real, already-in-production Kite REST wrapper the
    trading pipeline itself uses for technical features
    (`data.historical.KiteHistoricalData`, `execution/live_context.py`'s
    own real `candles(NIFTY_INDEX_TOKEN, ...)` call) -- not a new Kite
    integration, the same real historical_data() endpoint reused for a
    second real read. Returns None (never a fabricated/partial chart)
    whenever a real live fetch genuinely isn't possible right now: no
    real Kite credentials configured, a real API/auth failure, or a
    real empty response (e.g. before market open, or a non-trading
    day) -- the caller falls back to the honest archived-file path in
    exactly that case, the same fail-closed shape `check_nifty_ltp`
    already uses for the exact same real reason."""
    if not (settings.kite_api_key and settings.kite_access_token):
        return None
    if kite_factory is None:
        try:
            from kiteconnect import KiteConnect
        except ImportError:
            return None

        def kite_factory() -> object:
            kite = KiteConnect(api_key=settings.kite_api_key)
            kite.set_access_token(settings.kite_access_token)
            return kite

    now = now or datetime.now(IST)
    try:
        from data.historical import KiteHistoricalData

        market_open_today = datetime.combine(now.date(), time(9, 15), tzinfo=IST)
        frame = KiteHistoricalData(kite_factory()).candles(NIFTY_INDEX_TOKEN, market_open_today, now, interval="minute")
    except Exception:  # noqa: BLE001 - any real API/auth/data-shape failure means no real live candles right now.
        return None
    if frame.empty:
        return None
    return [
        {
            "time": int(index.timestamp()),
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
        }
        for index, row in frame.iterrows()
    ]


# --- Final brief: real, already-archived candle data ---------------------


def find_latest_candle_csv(candle_dir: Path = CANDLE_DATA_DIR) -> Path | None:
    """The most recently modified real archived NIFTY minute-candle CSV
    -- never invented, never a placeholder file."""
    files = sorted(candle_dir.glob("nifty_index_minute_*.csv"), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None


def load_recent_candles(path: Path, limit: int = 300) -> list[dict[str, Any]]:
    """The real, last `limit` rows of a real archived candle file, in
    the exact shape TradingView Lightweight Charts' candlestick series
    expects (`time` as real Unix seconds, real open/high/low/close)."""
    import pandas as pd

    frame = pd.read_csv(path, parse_dates=["date"]).tail(limit)
    candles = []
    for _, row in frame.iterrows():
        timestamp = row["date"]
        if timestamp.tzinfo is None:
            timestamp = timestamp.tz_localize(IST)
        candles.append(
            {
                "time": int(timestamp.timestamp()),
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
            }
        )
    return candles


# --- Final brief: the one dashboard page's real data aggregation --------


def _is_same_real_day(iso_timestamp: str | None, today: date) -> bool:
    if not iso_timestamp:
        return False
    try:
        return datetime.fromisoformat(iso_timestamp).date() == today
    except ValueError:
        return False


def _latest_event_by_type(events: list[dict[str, Any]], event_types: tuple[str, ...]) -> dict[str, dict | None]:
    """`events` is real, already ordered most-recent-first (`Database.
    events()`). Returns the single most recent real event of each real
    type -- each carries its OWN real timestamp, deliberately not
    presented as if they all belong to one unified "current cycle" the
    real event log doesn't actually let us reconstruct that precisely."""
    result: dict[str, dict | None] = dict.fromkeys(event_types)
    for event in events:
        event_type = event.get("event_type")
        if event_type in result and result[event_type] is None:
            result[event_type] = event
    return result


def _gate_check(gate: Any, name: str) -> Any:
    """Finds one real check by name inside an already-computed GateReport
    -- never recomputes it. Used so sections 2/7/8 can reuse the gate's
    own real kite_connection/option_tick_capture/notifications checks
    instead of calling them a second time. `check_notifications` in
    particular has a real side effect (it sends a real Discord/Telegram
    probe message) -- calling it twice per dashboard load would mean
    two real messages sent on every single auto-refresh, which this
    dashboard must never do."""
    for check in gate.checks:
        if check.name == name:
            return check
    return None


def _build_canonical_state_view(settings: Settings, database: Database, now: datetime) -> dict[str, Any]:
    """Phase 2 Piece 11: the remaining canonical fields the dashboard
    audit found genuinely absent from the payload -- market session,
    the real regime the live system's own setup selection last used,
    the latest real decision-ledger timestamp, and the latest real
    learning/experiment and promotion evidence (Pieces 8-10). Every
    field is read straight from its own existing canonical store --
    never recomputed, never a second source of truth. Slow-moving,
    control-plane data (changes on the order of minutes, not seconds),
    so it belongs on the real DASHBOARD_REFRESH_SECONDS-cached HEALTH
    tier alongside the gate/LTP fields it's assembled next to (see
    build_dashboard_view), not the fast, uncached tier.

    Explicit None (never fabricated) whenever the underlying real store
    has nothing yet -- e.g. this project's own real, current state:
    zero real closed trades exist anywhere, so `latest_experiment`/
    `latest_promotion_evaluation` are honestly None on the real
    production database today."""
    from learning.memory import MemoryStore
    from learning.promotion_evidence_types import PROMOTION_EVALUATION_MEMORY_TYPE

    regime = None
    decision_ledger_timestamp = None
    entries = database.recent_decision_ledger_entries(limit=1)
    if entries:
        latest_entry = entries[-1]
        regime = latest_entry.get("regime")
        decision_ledger_timestamp = latest_entry.get("timestamp")

    memory = MemoryStore(settings.database_path)

    latest_experiment = None
    experiment_rows = memory.recent(memory_type="experiment", limit=1)
    if experiment_rows:
        row = experiment_rows[0]
        latest_experiment = {
            "hypothesis": row["payload"].get("hypothesis"),
            "status": row["payload"].get("status"),
            "timestamp": row["timestamp"],
        }

    latest_promotion_evaluation = None
    promotion_rows = memory.recent(memory_type=PROMOTION_EVALUATION_MEMORY_TYPE, limit=1)
    if promotion_rows:
        row = promotion_rows[0]
        decision = row["payload"].get("decision", {})
        latest_promotion_evaluation = {
            "promote": decision.get("promote"),
            "reasons": decision.get("reasons"),
            "timestamp": row["timestamp"],
        }

    return {
        "market_session": _market_session_label(settings, now),
        "regime": regime,
        "decision_ledger_timestamp": decision_ledger_timestamp,
        "latest_experiment": latest_experiment,
        "latest_promotion_evaluation": latest_promotion_evaluation,
    }


def _build_pnl_position_events_view(settings: Settings, database: Database, today: date) -> dict[str, Any]:
    """The cheap, real, DB-only slice of the dashboard's data -- real
    open position(s), real today's realized/unrealized P&L, real
    today's trade count, real recent events. Deliberately makes no live
    Kite call and never touches `run_system_health_gate` -- nothing
    here costs more than a real local SQLite read, so unlike
    `build_dashboard_view`'s other fields (the gate's checks, live NIFTY
    LTP) it does not need DASHBOARD_REFRESH_SECONDS throttling and is
    safe to recompute on every single `/api/live-state` poll (see
    build_live_state_payload). Extracted out of `build_dashboard_view`
    so both real callers share one real implementation -- never two
    that could silently drift."""
    from learning.memory import MemoryStore

    events = database.events(limit=200)

    # Defensive-only (see all_open_position_views' own docstring): the
    # real architecture never allows more than one real open position at
    # a time, so `real_positions` normally has 0 or 1 entries. Demo data
    # is used only when there are genuinely zero real ones, matching
    # current_position_view's own real-always-wins rule.
    real_positions = all_open_position_views(database)
    if real_positions:
        open_positions = real_positions
    else:
        demo = database.demo_position()
        open_positions = [demo] if demo is not None else []
    position = open_positions[0] if open_positions else {"open": False}
    unrealized_pnl_today = sum(p["unrealized_pnl"] for p in open_positions)

    memory = MemoryStore(settings.database_path)
    all_trades = memory.recent(memory_type="trade", limit=1000)
    todays_trades = [t for t in all_trades if _is_same_real_day(t.get("timestamp"), today)]
    realized_pnl_today = sum(float(t["payload"].get("pnl") or 0.0) for t in todays_trades)

    return {
        "events": events,
        "position": position,
        "open_positions": open_positions,
        "unrealized_pnl_today": unrealized_pnl_today,
        "trades_today_count": len(todays_trades),
        "realized_pnl_today": realized_pnl_today,
    }


def build_dashboard_view(
    settings: Settings,
    database: Database,
    gate: Any = None,
    kite_factory: Callable[[], object] | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Assembles every real, already-computed value the ten dashboard
    sections need. Every field here is read straight from a real,
    already-built function/table elsewhere in this project -- including
    `candles`/`candles_live`, which reuse the trading pipeline's own
    existing `KiteHistoricalData` Kite integration (see
    `check_live_intraday_candles`) rather than adding a new one.
    `gate`/`kite_factory`/`today` are injectable purely for
    deterministic tests; production callers never pass them.

    Calls `run_system_health_gate` at most once per invocation (never
    twice) -- that real gate itself makes a real live Kite API call and
    sends real Discord/Telegram probe messages as part of its own
    `check_notifications`/`check_kite_connection` checks, so this
    function's own caller (the dashboard's request handler) is
    responsible for throttling how often `build_dashboard_view` itself
    is invoked (see DASHBOARD_REFRESH_SECONDS / the handler's cache)."""
    from learning.memory import MemoryStore
    from monitoring.system_health_gate import run_system_health_gate
    from research.expected_value import compute_ev

    now_dt = datetime.now(IST)
    today = today or now_dt.date()
    gate = gate or run_system_health_gate(settings, database, kite_factory=kite_factory, today=today)
    nifty_ltp = check_nifty_ltp(settings, kite_factory)

    # Real live intraday candles for today's actual session when a real
    # Kite session exists and the real fetch succeeds; the honest
    # archived-file fallback (unchanged) otherwise -- never a silent mix
    # of the two, never a fabricated/partial chart. See
    # check_live_intraday_candles' own docstring for why this is a real
    # reuse of the trading pipeline's own existing Kite integration, not
    # new plumbing.
    live_candles = check_live_intraday_candles(settings, kite_factory, now=now_dt)
    candles_live = live_candles is not None
    csv_path = None if candles_live else find_latest_candle_csv()
    candles = live_candles if candles_live else (load_recent_candles(csv_path) if csv_path else [])

    signals = database.recent_signals(limit=1000)
    todays_signals = [s for s in signals if _is_same_real_day(s.get("timestamp"), today)]
    latest_signal = todays_signals[-1] if todays_signals else None
    score_component_limitations = _score_component_limitations(todays_signals)

    memory = MemoryStore(settings.database_path)
    ev_estimate = None
    if latest_signal is not None:
        ev_estimate = compute_ev(
            latest_signal.get("setup_type", ""), latest_signal.get("regime", ""), settings, memory, []
        )

    pnl_view = _build_pnl_position_events_view(settings, database, today)
    events = pnl_view["events"]
    pipeline = _latest_event_by_type(
        events,
        ("MARKET_RESEARCH_COMPLETE", "SIGNAL_CREATED", "TRADE_VALIDATED", "RISK_APPROVED", "RISK_REJECTED"),
    )
    canonical_state = _build_canonical_state_view(settings, database, now_dt)

    return {
        "today": today.isoformat(),
        "computed_at": datetime.now(IST).isoformat(timespec="seconds"),
        "gate": gate,
        "nifty_ltp": nifty_ltp,
        "candles": candles,
        "candles_live": candles_live,
        "candles_source": csv_path.name if csv_path else None,
        "latest_signal": latest_signal,
        "latest_signal_timestamp": latest_signal.get("timestamp") if latest_signal else None,
        "score_component_limitations": score_component_limitations,
        "score_component_signal_count": len(todays_signals),
        "ev_estimate": ev_estimate,
        "pipeline": pipeline,
        "position": pnl_view["position"],
        "open_positions": pnl_view["open_positions"],
        "unrealized_pnl_today": pnl_view["unrealized_pnl_today"],
        "trades_today_count": pnl_view["trades_today_count"],
        "realized_pnl_today": pnl_view["realized_pnl_today"],
        "max_trades_per_day": settings.max_trades_per_day,
        "max_daily_loss": settings.max_daily_loss,
        "capture_status": _gate_check(gate, "option_tick_capture"),
        "notifications_status": _gate_check(gate, "notifications"),
        "kite_status": _gate_check(gate, "kite_connection"),
        "events": events,
        "market_session": canonical_state["market_session"],
        "regime": canonical_state["regime"],
        "decision_ledger_timestamp": canonical_state["decision_ledger_timestamp"],
        "latest_experiment": canonical_state["latest_experiment"],
        "latest_promotion_evaluation": canonical_state["latest_promotion_evaluation"],
    }


# --- Command Center v3: live partial updates (no full page reload) -----
#
# Section 3's own explicit sequencing note: real SSE/WebSocket streaming
# is the highest-risk, most novel item in this brief -- a genuinely new
# backend mechanism, not presentation. Deliberately NOT built. Chosen
# fallback instead, exactly as the brief itself pre-authorized: a real,
# lightweight AJAX poll against a new read-only JSON endpoint
# (LIVE_STATE_API_PATH) that patches specific real DOM values in place
# -- no full-page `<meta refresh>` reload for the values that change
# most often (NIFTY LTP, P&L, verdict, latest events). `<meta refresh>`
# stays as a slower, whole-page fallback (structural changes -- a new
# section appearing, e.g. a position opening for the first time) at
# `refresh_seconds`; the JS poll below runs faster, at LIVE_POLL_SECONDS.
#
# Two genuinely different freshnesses feed this one payload, not one
# shared cache:
#   - "health" tier (gate verdict, NIFTY LTP): sourced from the SAME
#     DASHBOARD_REFRESH_SECONDS-cached `_cached_dashboard_view()` the
#     HTML route uses -- these real fields cost a real live Kite call
#     and real Discord/Telegram probe sends, so they stay throttled.
#   - "fast" tier (P&L, position, events): built fresh on every single
#     call via `_build_pnl_position_events_view` -- a real local SQLite
#     read costs nothing that justifies sharing the health gate's
#     expensive cache, so these are never stale beyond one real poll.


def _classify_event_kind(event_type: str) -> str:
    """The one, shared real/no-trade/system classification -- used by
    both the HTML event timeline (`_render_event_row`) and the JSON
    live-state payload below, so the two can never silently diverge."""
    if event_type in _FILL_EVENT_TYPES:
        return "fill"
    if event_type in _NO_TRADE_EVENT_TYPES:
        return "no-trade"
    return "system"


def build_live_state_payload(
    health_view: dict[str, Any], fast_view: dict[str, Any], now: datetime | None = None
) -> dict[str, Any]:
    """Combines the two real, independently-fresh tiers into one JSON
    payload. `health_view` is the real `DASHBOARD_REFRESH_SECONDS`-
    cached dashboard view (its own real `computed_at` is up to that many
    real seconds old -- reported as `health_computed_at` so the client
    can dim only the fields that actually came from it). `fast_view` is
    a fresh, uncached `_build_pnl_position_events_view` result, real as
    of right now -- reported as `fast_computed_at`. `events` carries
    `event_id` specifically so the client can tell a genuinely NEW real
    event apart from one it has already rendered (for the real
    slide-in animation), without guessing from timestamps alone.

    Phase 2 Piece 11: `health_age_seconds`/`health_status` make the
    real freshness contract explicit IN the payload itself, computed
    server-side against `now` (injectable for deterministic tests;
    defaults to a real wall-clock read) using the SAME real
    STALE_AFTER_SECONDS threshold the client already applies -- never a
    new, second threshold. There is no equivalent `fast_status`: the
    fast tier is always built fresh, right before this call, so a
    server-computed "fast age" would always read ~0 regardless of
    whether the BROWSER's own polls are actually succeeding -- that
    would be a fabricated signal, not real freshness information. The
    real, meaningful "is the browser's connection to this server
    healthy" question can only be answered client-side, from whether
    its own polls have kept succeeding -- see render_dashboard's JS."""
    now = now or datetime.now(IST)
    gate = health_view["gate"]
    nifty_ltp = health_view["nifty_ltp"]
    position = fast_view["position"]
    realized = fast_view["realized_pnl_today"]
    unrealized = fast_view["unrealized_pnl_today"]
    health_computed_at = datetime.fromisoformat(health_view["computed_at"])
    health_age_seconds = max(0.0, (now - health_computed_at).total_seconds())
    return {
        "health_computed_at": health_view["computed_at"],
        "fast_computed_at": now.isoformat(timespec="seconds"),
        "health_age_seconds": round(health_age_seconds, 1),
        "health_status": "STALE" if health_age_seconds > STALE_AFTER_SECONDS else "FRESH",
        "market_session": health_view.get("market_session"),
        "regime": health_view.get("regime"),
        "decision_ledger_timestamp": health_view.get("decision_ledger_timestamp"),
        "latest_signal_timestamp": health_view.get("latest_signal_timestamp"),
        "latest_experiment": health_view.get("latest_experiment"),
        "latest_promotion_evaluation": health_view.get("latest_promotion_evaluation"),
        "gate_verdict": gate.verdict,
        "nifty_ltp": nifty_ltp.get("ltp"),
        "realized_pnl_today": realized,
        "unrealized_pnl_today": unrealized,
        "total_pnl_today": realized + unrealized,
        "position_open": bool(position.get("open")),
        "trades_today_count": fast_view["trades_today_count"],
        "events": [
            {
                "event_id": e.get("event_id"),
                "event_type": e.get("event_type"),
                "timestamp": e.get("timestamp"),
                "agent": e.get("agent"),
                "kind": _classify_event_kind(e.get("event_type", "")),
            }
            for e in fast_view["events"][:8]
        ],
    }


# --- Final brief: the one-page dashboard's real HTML -----------------

# NO_TRADE-shaped event types -- rendered with an honest amber "not a
# trade" treatment in the timeline, never allowed to look like a fill.
_NO_TRADE_EVENT_TYPES = frozenset({"RISK_REJECTED", "TRADE_VALIDATED", "SIGNAL_CREATED"})
_FILL_EVENT_TYPES = frozenset({"PAPER_FILL", "TRADE_COMPLETED", "STOP_LOSS", "TAKE_PROFIT", "FORCED_EXIT"})

_SEVEN_COMPONENTS = (
    ("technical_score", "Technical"),
    ("opening_score", "Opening range"),
    ("volume_score", "Volume"),
    ("option_score", "Option flow"),
    ("global_score", "Global"),
    ("news_score", "News (alignment vs candidate direction)"),
    ("risk_penalty", "Risk penalty"),
)


def _esc(value: Any) -> str:
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _check_row(check: Any) -> str:
    """A real bug found from an actual browser screenshot: with the dot
    and name+detail all on one flex line, a real long detail string
    wrapping onto several lines left the dot vertically centered
    against the whole wrapped paragraph instead of aligned with the
    name -- name and detail now stack in their own column so the dot
    aligns with the first line, matching the health highlight tiles'
    already-correct pattern."""
    if check is None:
        return '<div class="check"><span class="dot dot-unknown"></span><span class="check-body"><strong>not run</strong></span></div>'
    dot = "dot-ok" if check.status == "OK" else "dot-fail"
    return (
        f'<div class="check"><span class="dot {dot}"></span>'
        f'<span class="check-body"><strong>{_esc(check.name)}</strong>'
        f'<span class="check-detail">{_esc(check.detail)}</span></span></div>'
    )


_NO_DATA_HTML = '<span class="no-data">NO REAL DATA YET</span>'
_EV_TAG_HTML = '<span class="ev-tag">MEASUREMENT ONLY</span>'


def _ev_value_html(ev: Any) -> str:
    """Hard requirement #2: EV is visually labeled MEASUREMENT ONLY
    wherever it appears -- this single helper is the one place that
    label is generated, so every caller (Intelligence pipeline stage)
    gets it identically, never a spot where EV shows without it. Hard
    requirement #1: no candidate yet means no real EV measurement
    exists -- rendered as the same explicit NO REAL DATA YET state
    every other absent-value uses, never a numeric placeholder. The
    real, full `ev.describe()` sentence -- used here, in the roomier
    pipeline row -- is genuinely too long for a compact stat tile (see
    `_ev_short_value_html` for that context)."""
    return _esc(ev.describe()) if ev is not None else _NO_DATA_HTML


def _ev_short_value_html(ev: Any) -> str:
    """The same real EV, compacted for a narrow stat tile (Candidate
    card) -- a real bug found from an actual browser screenshot: the
    full `ev.describe()` sentence (e.g. "MOMENTUM_CONTINUATION/TREND:
    ev_source=INSUFFICIENT_DATA (sample_size=0) -- no real EV, not
    fabricated") overflowed a ~150px tile. `ev.ev_r` is the same real
    number `describe()` itself reports, just without the surrounding
    real prose -- never a different, recomputed value. None (tier 3,
    INSUFFICIENT_DATA) still renders the same honest NO REAL DATA YET
    state as `_ev_value_html`, never a fabricated number."""
    if ev is None or ev.ev_r is None:
        return _NO_DATA_HTML
    return f"{ev.ev_r:+.2f}R"


def _render_blocked_banner(gate: Any) -> str:
    """Hard requirement #4: a BLOCKED verdict must be visually
    impossible to miss -- not a quiet red dot among green ones. This is
    a real, page-level element (not just a badge inside the Health
    card) that only exists at all when `gate.verdict != "READY"`, paired
    with `body.blocked` in the stylesheet for a real, site-wide
    presentation change (accent color, top border) beyond this one
    banner. Empty string, not a hidden/zero-height element, when the
    real gate is READY -- nothing to visually suppress."""
    if gate.verdict == "READY":
        return ""
    reasons = "".join(f"<li>{_esc(reason)}</li>" for reason in gate.blocking_reasons)
    return f"""
<div class="blocked-banner" role="alert">
<strong>&#9888; SYSTEM HEALTH: BLOCKED</strong>
<ul>{reasons}</ul>
</div>
"""


def _render_highlight_tile(check: Any, label: str) -> str:
    """One of the 3 headline health tiles (Kite / AI Provider / Tick
    Capture) -- same real `GateCheck` `_check_row` already renders
    elsewhere, just given more visual weight since these three are the
    ones a person needs to see first."""
    if check is None:
        return f'<div class="health-tile"><p class="health-tile-label">{_esc(label)}</p><p class="health-tile-status"><span class="dot dot-unknown"></span>NOT RUN</p></div>'
    dot = "dot-ok" if check.status == "OK" else "dot-fail"
    return (
        f'<div class="health-tile"><p class="health-tile-label">{_esc(label)}</p>'
        f'<p class="health-tile-status"><span class="dot {dot}"></span>{_esc(check.status)}</p>'
        f'<p class="health-tile-detail">{_esc(check.detail)}</p></div>'
    )


def _render_health_section(gate: Any) -> str:
    """Item 7: system health as a real status panel -- the same real 7
    checks `run_system_health_gate` already computes, never
    recomputed. The 3 a person most needs to see first (Kite, AI
    provider, option tick capture) get a headline highlight grid; the
    remaining 4 real checks (instrument archive, data completeness,
    notifications, risk/broker construction) list below with equal
    visual weight to each other. The real overall verdict is prominent
    here (reinforced page-wide by `_render_blocked_banner` above, which
    is the one real place the specific blocking-reason sentences are
    stated -- hard requirement #4 -- not repeated a third time in this
    card on top of the per-check tiles/rows already showing them)."""
    verdict_class = "verdict-ready" if gate.verdict == "READY" else "verdict-blocked"
    highlight_names = ("kite_connection", "ai_provider", "option_tick_capture")
    highlight_labels = {"kite_connection": "Kite", "ai_provider": "AI Provider", "option_tick_capture": "Tick Capture"}
    highlights_html = "".join(
        _render_highlight_tile(_gate_check(gate, name), highlight_labels[name]) for name in highlight_names
    )
    remaining_checks = [c for c in gate.checks if c.name not in highlight_names]
    checks_html = "".join(_check_row(c) for c in remaining_checks)
    # Real bug found by the adversarial visual-review workflow: the same
    # real blocking-reason sentences were printed a THIRD time here,
    # verbatim, on top of the page-level blocked banner above and the
    # per-check tiles/rows just above this line -- real redundancy, not
    # restraint. The top banner (hard requirement #4) already states
    # every real reason plainly; dropped here rather than duplicated.
    command_class = " health-command-blocked" if gate.verdict != "READY" else ""
    return f"""
<section class="card card-wide health-command{command_class}" id="health">
<h2>{_NAV_ICONS['health']}System Health <span class="verdict {verdict_class}">{gate.verdict}</span></h2>
<div class="health-highlights">{highlights_html}</div>
<div class="checks-grid">{checks_html}</div>
</section>
"""


def _render_market_section(view: dict[str, Any]) -> str:
    """Item 7: the chart is a major visual element on its own -- real
    NIFTY LTP and the real Kite connection detail already appear in the
    command bar / Health section above, so this section is no longer a
    small redundant "status card" duplicating them (item 17: avoid
    every section looking like an identical bordered rectangle); it is
    just the real chart, given real screen real estate."""
    if view.get("candles_live"):
        source_note = (
            "real live intraday candles from Kite's own historical_data() -- today's actual "
            "session, refreshed on every poll"
        )
    elif view["candles_source"]:
        source_note = (
            f"real archived candles from {_esc(view['candles_source'])} -- real, already-archived "
            "minute bars, not a live intraday feed (no real Kite session available right now). "
            "Refreshed from disk on every poll"
        )
    else:
        source_note = "no real archived candle file found, and no real Kite session available right now"
    return f"""
<section class="card card-wide chart-card" id="market">
<h2>{_NAV_ICONS['market']}NIFTY Price</h2>
<p class="label">{source_note}.</p>
<div id="chart-container" style="height:560px;"></div>
</section>
"""


def _render_intelligence_section(view: dict[str, Any]) -> str:
    """Item 9/10: a genuine connected-node pipeline visualization -- 5
    real stages as nodes joined by connector lines, never a fake
    "Analyzing..."/"Thinking..." animation implying activity no real
    event actually reports. Each node also carries an explicit real
    state label -- COMPLETED, REJECTED (Supervisor only, when the real
    event is RISK_REJECTED rather than RISK_APPROVED -- a genuinely
    different real outcome, never shown identically to an approval), or
    NOT RUN. Deliberately does NOT fabricate a RUNNING/FAILED/NO DATA
    state: this system has no real signal for "currently executing"
    (every stage here is a discrete completed-or-not event, not a
    live-polled process), so inventing one would be exactly the kind of
    fake activity this project's own honesty rules forbid. The detail
    list beneath keeps every real timestamp/conclusion this section
    already had -- the node row is an additional at-a-glance summary,
    not a replacement for the real detail."""
    pipeline = view["pipeline"]
    ev = view["ev_estimate"]
    risk_approved = pipeline.get("RISK_APPROVED")
    risk_rejected = pipeline.get("RISK_REJECTED")
    stages = [
        ("Research", "Research", pipeline.get("MARKET_RESEARCH_COMPLETE")),
        ("Signal", "Signal", pipeline.get("SIGNAL_CREATED")),
        ("Adversarial", "Adversarial (validation)", pipeline.get("TRADE_VALIDATED")),
        ("Supervisor", "Supervisor (risk)", risk_approved or risk_rejected),
    ]
    ev_done = ev is not None

    def _node(label: str, done: bool, rejected: bool = False, not_run_label: str = "NOT RUN", extra_class: str = "") -> str:
        state_class = "node-rejected" if rejected else "node-done" if done else "node-pending"
        state_label = "REJECTED" if rejected else "COMPLETED" if done else not_run_label
        return (
            f'<div class="node {state_class} {extra_class}"><span class="node-dot"></span>'
            f'<span class="node-label">{label}</span><span class="node-state">{state_label}</span></div>'
        )

    def _connector(left_done: bool) -> str:
        return f'<div class="node-connector{" node-connector-done" if left_done else ""}"></div>'

    supervisor_rejected = risk_rejected is not None and risk_approved is None
    node_flow = (
        _node(stages[0][0], stages[0][2] is not None)
        + _connector(stages[0][2] is not None)
        + _node(stages[1][0], stages[1][2] is not None)
        + _connector(stages[1][2] is not None)
        + _node("EV", ev_done, not_run_label="NO REAL DATA YET", extra_class="node-measurement" if not ev_done else "")
        + _connector(ev_done)
        + _node(stages[2][0], stages[2][2] is not None)
        + _connector(stages[2][2] is not None)
        + _node(stages[3][0], stages[3][2] is not None, rejected=supervisor_rejected)
    )

    def _detail_row(label: str, event: Any) -> str:
        if event is None:
            return f'<div class="stage"><span class="stage-label">{label}</span><span class="not-yet">NOT RUN</span></div>'
        return (
            f'<div class="stage stage-done"><span class="stage-label">{label}</span>'
            f'<span class="stage-value">{_esc(event["event_type"])} @ {_esc(event["timestamp"])}</span></div>'
        )

    detail_rows = [_detail_row(stages[0][1], stages[0][2]), _detail_row(stages[1][1], stages[1][2])]
    ev_detail = (
        f'<div class="stage{" stage-done" if ev_done else ""}"><span class="stage-label">EV {_EV_TAG_HTML}</span>'
        f'<span class="stage-value">{_ev_value_html(ev)}</span></div>'
    )
    detail_rows += [ev_detail, _detail_row(stages[2][1], stages[2][2]), _detail_row(stages[3][1], stages[3][2])]

    return f"""
<section class="card card-wide pipeline-card" id="intelligence">
<div class="pipeline-mesh" aria-hidden="true"></div>
<h2>{_NAV_ICONS['intelligence']}AI Pipeline</h2>
<div class="node-flow">{node_flow}</div>
<div class="pipeline">{''.join(detail_rows)}</div>
</section>
"""


def _score_component_limitations(todays_signals: list[dict[str, Any]]) -> list[str]:
    """Phase 2 Piece 16 Part 0: data-quality flags over the score
    components of the signals this view ALREADY read (no new query, no
    probe). Never raises -- a bug here must never break the dashboard."""
    try:
        from learning.score_component_quality import component_limitations

        return component_limitations(todays_signals)
    except Exception as exc:  # noqa: BLE001 - presentation-only; the dashboard must keep rendering.
        from monitoring.logger import configure_logger

        configure_logger(__name__).warning("score_component_quality_failed error=%s", exc)
        return []


def _render_score_quality_html(view: dict[str, Any], signal: dict[str, Any]) -> str:
    """Additive Part 0 text under the Score attribution bars: the news
    and global SENTIMENT direction shown separately from their ALIGNMENT
    score, plus any component data-quality flags for today's signals."""
    sentiment = (
        f'<p class="label">News sentiment direction: {_esc(signal.get("news_direction") or "not recorded")}'
        f' &middot; Global sentiment direction: {_esc(signal.get("global_direction") or "not recorded")}'
        " (the News/Global bars are alignment with the candidate direction, not sentiment)</p>"
    )
    limitations = view.get("score_component_limitations") or []
    if not limitations:
        return sentiment
    items = "".join(f"<li>{_esc(text)}</li>" for text in limitations)
    count = view.get("score_component_signal_count", 0)
    return (
        sentiment
        + f'<p class="label">Data quality ({count} signal(s) today) &mdash; limitations on any finding using these:</p>'
        + f'<ul class="data-quality">{items}</ul>'
    )


def _render_candidate_section(view: dict[str, Any]) -> str:
    signal = view["latest_signal"]
    if signal is None:
        return f"""
<section class="card" id="candidate">
<h2>{_NAV_ICONS['candidate']}Current Candidate</h2>
<p class="not-yet">No candidate evaluated yet today.</p>
</section>
"""
    confidence = signal.get("confidence")
    confidence_html = f"{confidence:.1f}" if isinstance(confidence, (int, float)) else _NO_DATA_HTML
    ev_html = _ev_short_value_html(view["ev_estimate"])
    # Item 5: the real 7-component score_attribution as horizontal
    # contribution bars instead of a plain table -- same real numbers
    # (technical/opening/volume/option/global/news are real 0-100
    # scores, risk_penalty a real 0-25 penalty), only the layout is new.
    bars = []
    for key, label in _SEVEN_COMPONENTS:
        value = signal.get(key)
        if isinstance(value, (int, float)):
            width = max(0.0, min(100.0, value))
            bars.append(
                f'<div class="bar-row"><span class="bar-label">{label}</span>'
                f'<div class="bar-track"><div class="bar-fill" style="width:{width:.1f}%"></div></div>'
                f'<span class="bar-value mono">{value:.1f}</span></div>'
            )
        else:
            bars.append(
                f'<div class="bar-row"><span class="bar-label">{label}</span>'
                f'<div class="bar-track"></div><span class="bar-value not-yet">not present</span></div>'
            )
    return f"""
<section class="card" id="candidate">
<h2>{_NAV_ICONS['candidate']}Current Candidate &mdash; {_esc(signal.get('setup_type', 'unknown'))} ({_esc(signal.get('direction', '?'))})</h2>
<p class="label">regime {_esc(signal.get('regime', 'unknown'))} &middot; {_esc(signal.get('timestamp', ''))}</p>
<div class="stat-row">
<div class="stat"><p class="kpi-label">Confidence</p><p class="kpi-value">{confidence_html}</p></div>
<div class="stat"><p class="kpi-label">EV {_EV_TAG_HTML}</p><p class="kpi-value">{ev_html}</p></div>
</div>
<p class="label">Score attribution</p>
{''.join(bars)}
{_render_score_quality_html(view, signal)}
</section>
"""


def _render_position_card(pos: dict[str, Any], index: int | None = None) -> str:
    """One real open position's own detail card, including the real
    Kite chart link (Final Brief follow-up) built from the same real
    `kite_chart_url()` the outbound PAPER_FILL notification uses --
    here fed by the position's own persisted `instrument_token`
    (`PositionState.entry_instrument_token`), not just at fill time.
    `index` is set only in the defensive multi-position fallback (see
    `_render_pnl_section`) so each real row is distinguishable."""
    chart_url = kite_chart_url("NFO", pos.get("symbol", ""), pos.get("instrument_token"))
    chart_row = (
        f'<div class="attr-row"><span>Kite chart</span>'
        f'<a class="kite-link" href="{_esc(chart_url)}" target="_blank" rel="noopener">open chart &#8599;</a></div>'
        if chart_url
        else '<div class="attr-row"><span>Kite chart</span><span class="not-yet">no real instrument token known</span></div>'
    )
    demo_tag = ' <span class="demo-tag">DEMO</span>' if pos.get("is_demo") else ""
    label = f"Position {index} of several (defensive)" if index is not None else "Current position"
    trailed_note = " (trailed)" if pos.get("stop_was_trailed") else ""
    pnl = pos["unrealized_pnl"]
    pnl_class = "profit" if pnl >= 0 else "loss"
    return f"""
<div class="position-card">
<p class="label">{label}{demo_tag}</p>
<div class="attr-row"><span>Symbol</span><span class="mono">{_esc(pos.get('symbol', ''))} ({_esc(pos.get('direction', ''))})</span></div>
<div class="attr-row"><span>Quantity</span><span class="mono">{pos.get('quantity', '')}</span></div>
<div class="attr-row"><span>Entry / current LTP</span><span class="mono">{pos['entry']:.2f} / {pos['current_ltp']:.2f}</span></div>
<div class="attr-row"><span>Stop{trailed_note} / target</span><span class="mono">{pos['current_stop']:.2f} / {pos['target']:.2f}</span></div>
<div class="attr-row"><span>Unrealized P&amp;L</span><span class="mono {pnl_class}">{pnl:+.2f}</span></div>
{chart_row}
</div>
"""


def _render_position_section(view: dict[str, Any]) -> str:
    """The one, real, consolidated Position card -- merges what were
    previously two separate cards (the KPI row's compact OPEN/NO OPEN
    badge and this section's own fuller entry/LTP/stop/target/P&L/Kite-
    chart detail) into a single card, since the KPI badge was showing
    nothing the detail card didn't already cover. Zero new data: the
    same real `view["position"]`/`view["open_positions"]` fields
    `build_dashboard_view` already computes; the same literal "No
    position currently open." honest empty state as before (kept
    verbatim; changing this exact string would break the existing,
    still-correct regression checks for it), real Kite chart link when
    a real instrument token exists."""
    position = view["position"]
    if position.get("open"):
        status_html = '<span class="profit" data-live="position-badge">OPEN POSITION</span>'
    else:
        status_html = '<span class="no-data" data-live="position-badge">NO OPEN POSITION</span>'

    open_positions = view["open_positions"]
    if not open_positions:
        position_html = '<p class="not-yet">No position currently open.</p>'
    elif len(open_positions) == 1:
        position_html = _render_position_card(open_positions[0])
    else:
        # Defensive-only fallback -- see all_open_position_views' own
        # docstring. NOT an expected real scenario: the real risk
        # architecture (DailyLimits + entry-scan pausing during
        # supervision, Brief 3/6) only ever allows one open position at
        # a time. Rendered plainly, labeled as a safety fallback, never
        # silently hidden or crashed on.
        warning = (
            '<div class="multi-position-warning">&#9888; '
            f"{len(open_positions)} real open positions found at once &mdash; this should "
            "never happen under this project's real risk architecture (one position "
            "at a time by construction). Showing all of them as a safety fallback, "
            "not expected behavior.</div>"
        )
        position_html = warning + "".join(
            _render_position_card(pos, index=i + 1) for i, pos in enumerate(open_positions)
        )

    return f"""
<section class="card" id="position">
<h2>{_NAV_ICONS['position']}Position</h2>
<p class="big-number mono">{status_html}</p>
{position_html}
</section>
"""


def _render_kpi_row(view: dict[str, Any]) -> str:
    """P&L / Risk as the strongest KPI cards on the page, placed
    immediately after System Health -- above the chart, above
    everything else. Consolidation pass: the separate compact
    "Position" KPI badge and the separate "Paper Trading" card were
    real duplicates of content the fuller Position card (`_render_
    position_section`) and this same P&L card already show -- both
    folded in rather than kept as their own cards. Every number here is
    the exact same real value `build_dashboard_view` already computes
    (`realized_pnl_today`, `unrealized_pnl_today`, `trades_today_count`,
    `max_daily_loss`) -- zero new computation, same `data-live` markers
    so the existing `/api/live-state` poll keeps patching them."""
    realized = view["realized_pnl_today"]
    unrealized = view["unrealized_pnl_today"]
    total_pnl = realized + unrealized
    total_class = "profit" if total_pnl >= 0 else "loss"
    realized_class = "profit" if realized >= 0 else "loss"

    position = view["position"]
    if position.get("open"):
        unrealized_class = "profit" if unrealized >= 0 else "loss"
        unrealized_html = f'<span class="{unrealized_class}" data-live="unrealized-pnl">{unrealized:+.2f}</span>'
    else:
        unrealized_html = '<span class="no-data" data-live="unrealized-pnl">NO OPEN POSITION</span>'

    trades_used = view["trades_today_count"]
    trades_cap = view["max_trades_per_day"]
    realized_sub = f"{trades_used} real trade(s) today" if trades_used else "0 REAL TRADES today"

    loss_cap = view["max_daily_loss"]
    loss_used = max(0.0, -realized)
    risk_pct = min(100.0, (loss_used / loss_cap * 100.0)) if loss_cap else 0.0
    risk_pct_html = f"{risk_pct:.0f}%" if loss_cap else "NO REAL DATA YET"
    remaining_html = f"Rs{max(0.0, loss_cap - loss_used):.0f}" if loss_cap else "NO REAL DATA YET"
    limit_html = f"Rs{loss_cap:.0f}" if loss_cap else "NO REAL DATA YET"
    utilization_html = f"{risk_pct:.1f}% of Rs{loss_cap:.0f}" if loss_cap else "NO REAL DATA YET"

    return f"""
<section class="card card-kpi" id="pnl">
<h2>{_NAV_ICONS['market']}P&amp;L</h2>
<p class="big-number mono {total_class}" data-live="total-pnl-compact">{total_pnl:+.2f}</p>
<div class="attr-row"><span>Realized</span><span class="mono {realized_class}" data-live="realized-pnl">{realized:+.2f}</span></div>
<div class="attr-row"><span>Unrealized</span>{unrealized_html}</div>
<div class="attr-row"><span>Trades used today</span><span class="mono">{trades_used} / {trades_cap} ({realized_sub})</span></div>
<div class="attr-row"><span>Daily risk utilization</span><span class="mono">{utilization_html}</span></div>
</section>
<section class="card card-kpi" id="kpi-risk">
<h2>{_NAV_ICONS['risk']}Risk</h2>
<p class="big-number mono" data-live="risk-pct-compact">{risk_pct_html}</p>
<div class="risk-track"><div class="risk-fill" style="width:{risk_pct:.1f}%"></div></div>
<div class="attr-row"><span>Daily limit</span><span class="mono">{limit_html}</span></div>
<div class="attr-row"><span>Remaining</span><span class="mono">{remaining_html}</span></div>
</section>
"""


# _render_paper_trading_section (the old, separate "Paper Trading" card)
# has been removed -- real consolidation pass, not a deletion of real
# content. Every real value it showed (realized/unrealized P&L,
# trades-used count, daily risk utilization) now lives in the merged
# P&L card above (`_render_kpi_row`'s id="pnl" section), which already
# computed the exact same real fields.


# The real, already-computed detail string check_option_tick_capture
# formats (see monitoring/system_health_gate.py): "{N} real segment(s),
# {N} real ticks, {N} real gap(s) for {date}". Parsed here purely for
# DISPLAY -- pulling the same three real numbers already inside that
# one real string out into their own labeled tiles, never computing
# anything new. Deliberately labeled "Segments" (this check's own real
# vocabulary -- one real capture-session file, not a per-contract
# count) rather than "Contracts": renaming it to something the real
# check doesn't actually measure would be exactly the kind of
# real-looking-but-wrong number this project's own honesty rules exist
# to prevent.
_CAPTURE_DETAIL_PATTERN = re.compile(r"(\d+) real segment\(s\), (\d+) real ticks, (\d+) real gap\(s\)")


def _render_capture_metrics(capture: Any) -> str:
    match = _CAPTURE_DETAIL_PATTERN.search(capture.detail) if capture and capture.status == "OK" else None
    if not match:
        return ""
    segments, ticks, gaps = match.groups()
    tiles = (("Segments", segments), ("Ticks", ticks), ("Gaps", gaps))
    return '<div class="capture-metrics">' + "".join(
        f'<div class="capture-metric"><p class="kpi-label">{label}</p><p class="kpi-value mono">{value}</p></div>'
        for label, value in tiles
    ) + "</div>"


def _render_data_foundation_section(view: dict[str, Any]) -> str:
    """Restyled to visually match AI Pipeline's own connected-node +
    detail-list presentation (`_render_intelligence_section`) instead of
    the plain check-row/foundation-fact look -- same real node/connector
    CSS classes, same `.pipeline`/`.stage` detail-row typography. Purely
    a visual change: the real instrument archive validity (a real gate
    check, never recomputed), the real RAW->NORMALIZED->VALIDATED->
    RESEARCH layering (a permanent architectural guarantee, Brief 20),
    and the same two honest facts about this project's own current real
    limitations are all still here, same real data, no new computation
    -- only how they're drawn changed."""
    archive = _gate_check(view["gate"], "instrument_archive")

    def _static_node(label: str) -> str:
        return (
            f'<div class="node node-static"><span class="node-dot"></span>'
            f'<span class="node-label">{label}</span><span class="node-state">ACTIVE</span></div>'
        )

    _static_connector = '<div class="node-connector node-connector-static"></div>'
    raw_flow = _static_connector.join(_static_node(label) for label in ("RAW", "NORMALIZED", "VALIDATED", "RESEARCH"))

    if archive is None:
        archive_stage = '<div class="stage"><span class="stage-label">Instrument archive</span><span class="not-yet">NOT RUN</span></div>'
    elif archive.status == "OK":
        archive_stage = (
            '<div class="stage stage-done"><span class="stage-label">Instrument archive</span>'
            f'<span class="stage-value">{_esc(archive.detail)}</span></div>'
        )
    else:
        archive_stage = (
            '<div class="stage"><span class="stage-label">Instrument archive</span>'
            f'<span class="stage-value loss">{_esc(archive.detail)}</span></div>'
        )
    integrity_stage = (
        '<div class="stage stage-done"><span class="stage-label">Raw data integrity</span>'
        '<span class="stage-value">Permanent guarantee &mdash; real Kite ticks never modified in place</span></div>'
    )
    pnl_stage = (
        '<div class="stage"><span class="stage-label">Historical option P&amp;L reconstruction</span>'
        '<span class="not-yet">NOT AVAILABLE YET</span></div>'
    )
    calib_stage = (
        '<div class="stage"><span class="stage-label">Real trade calibration sample</span>'
        '<span class="not-yet">0 REAL TRADES</span></div>'
    )

    return f"""
<section class="card card-wide" id="data-foundation">
<h2>{_NAV_ICONS['data-foundation']}Data Foundation</h2>
<div class="node-flow node-flow-compact">{raw_flow}</div>
<div class="pipeline">{archive_stage}{integrity_stage}{pnl_stage}{calib_stage}</div>
</section>
"""


def _render_capture_section(view: dict[str, Any]) -> str:
    """This round's brief, Section 12: Option Capture as its own card --
    real segment/tick/gap counts (parsed from the real, already-computed
    check detail string, see `_CAPTURE_DETAIL_PATTERN`'s own docstring)
    and the real capture status check. Data Foundation (archive/RAW
    flow) now lives in its own separate card -- see
    `_render_data_foundation_section`."""
    capture = view["capture_status"]
    return f"""
<section class="card" id="capture">
<h2>{_NAV_ICONS['capture']}Option Capture</h2>
{_check_row(capture)}
{_render_capture_metrics(capture)}
</section>
"""


# _render_notifications_section (the old, always-visible standalone
# "Notifications" card) has been removed -- real relocation, not a
# deletion of real content. The same real view["notifications_status"]
# check now renders inside _render_topbar's own on-demand popover.


_KIND_BADGE_HTML = {
    "fill": '<span class="badge badge-fill">REAL FILL/EXIT</span>',
    "no-trade": '<span class="badge badge-no-trade">NO TRADE</span>',
    "system": '<span class="badge badge-system">SYSTEM</span>',
}


def _render_event_row(event: dict[str, Any]) -> str:
    event_type = event.get("event_type", "")
    kind = _classify_event_kind(event_type)
    badge = _KIND_BADGE_HTML[kind]
    # `data-kind` (not an extra class) is a real, additional visual cue
    # (a left-border accent, see .event-row[data-kind] in the
    # stylesheet) -- deliberately not added to `class="event-row"`
    # itself, since existing tests match that exact literal attribute
    # string to split real event rows apart; a second class there would
    # silently break that real structural check.
    event_id = event.get("event_id", "")
    return (
        f'<div class="event-row" data-kind="{kind}" data-event-id="{_esc(str(event_id))}">{badge}<span class="event-type">{_esc(event_type)}</span>'
        f'<span class="event-time mono">{_esc(event.get("timestamp", ""))}</span>'
        f'<span class="event-agent">{_esc(event.get("agent", ""))}</span></div>'
    )


def _render_events_section(view: dict[str, Any]) -> str:
    events = view["events"]
    if not events:
        rows = '<p class="not-yet">No events recorded yet today.</p>'
    else:
        rows = "".join(_render_event_row(e) for e in events[:100])
    return f"""
<section class="card card-wide" id="events">
<h2>{_NAV_ICONS['events']}Recent Decisions &amp; Live Event Timeline</h2>
<p class="label">Every real recorded event -- NO_TRADE/RISK_REJECTED entries are always labeled distinctly from real fills, never shown as completed trades.</p>
<div class="timeline" id="live-event-list" data-live="event-list">{rows}</div>
</section>
"""


_SIDEBAR_GROUPS = (
    ("Command", (("overview", "Overview"), ("market", "Market"), ("intelligence", "Intelligence"))),
    ("Trading", (("candidate", "Candidate"), ("position", "Position"), ("events", "Events"))),
    (
        "Operations",
        (
            ("health", "System Health"),
            ("data-foundation", "Data Foundation"),
            ("capture", "Option Capture"),
        ),
    ),
)
# Notifications is no longer a standalone sidebar-linked section -- see
# _render_topbar's own real, on-demand popover (id="notifications" on
# a <details> element in the topbar, not a scroll target).

# Simple, single-color (currentColor) 16x16 stroke icons -- inline SVG,
# zero external requests, zero new dependencies. Purely decorative
# navigation aids; never a real data source.
_NAV_ICONS = {
    "overview": '<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.4"><rect x="1.6" y="1.6" width="5.6" height="5.6" rx="1"/><rect x="8.8" y="1.6" width="5.6" height="5.6" rx="1"/><rect x="1.6" y="8.8" width="5.6" height="5.6" rx="1"/><rect x="8.8" y="8.8" width="5.6" height="5.6" rx="1"/></svg>',
    "market": '<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><path d="M1.5 13.5 5 8l3 3 5.5-7"/><path d="M10 4h3.5v3.5"/></svg>',
    "intelligence": '<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.4"><circle cx="8" cy="8" r="6"/><path d="M8 4.5v3.5l2.2 2.2" stroke-linecap="round"/></svg>',
    "candidate": '<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.4"><circle cx="8" cy="8" r="6"/><circle cx="8" cy="8" r="2.3"/></svg>',
    "position": '<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.4"><rect x="1.6" y="5" width="12.8" height="8.4" rx="1.2"/><path d="M5.5 5V3.6a1 1 0 0 1 1-1h3a1 1 0 0 1 1 1V5"/></svg>',
    "health": '<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"><path d="M8 13.6S1.8 9.9 1.8 5.9a3 3 0 0 1 5.5-1.7l.7.9.7-.9a3 3 0 0 1 5.5 1.7C14.2 9.9 8 13.6 8 13.6Z"/></svg>',
    "capture": '<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.4"><ellipse cx="8" cy="3.3" rx="5.4" ry="1.7"/><path d="M2.6 3.3v9.4c0 .95 2.4 1.7 5.4 1.7s5.4-.75 5.4-1.7V3.3"/><path d="M2.6 8c0 .95 2.4 1.7 5.4 1.7s5.4-.75 5.4-1.7"/></svg>',
    "notifications": '<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"><path d="M4 6.5a4 4 0 0 1 8 0c0 3 1.2 4 1.2 4H2.8s1.2-1 1.2-4Z"/><path d="M6.3 12.5a1.8 1.8 0 0 0 3.4 0"/></svg>',
    "events": '<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"><path d="M2 4h12M2 8h12M2 12h8"/></svg>',
    "risk": '<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"><path d="M8 1.8 13 3.6v4.1c0 3.4-2.2 5.9-5 6.6-2.8-.7-5-3.2-5-6.6V3.6L8 1.8Z"/></svg>',
    "data-foundation": '<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"><path d="M8 1.8 14 5 8 8.2 2 5Z"/><path d="M2 8.4 8 11.6l6-3.2"/><path d="M2 11.6 8 14.8l6-3.2"/></svg>',
    "connection": '<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><path d="M5.5 2v3M10.5 2v3M4 5h8v2.5a4 4 0 0 1-4 4 4 4 0 0 1-4-4V5Z"/><path d="M8 11.5V14"/></svg>',
}


def _market_session_label(settings: Settings | None, now: datetime) -> str:
    """Item 2: real market open/closed state -- derived purely from
    `settings.market_open`/`settings.market_close` (already-real,
    already-loaded config fields, zero new data) compared against the
    same real render-time clock `render_dashboard` already computes for
    its own timestamp. Never guesses when `settings` isn't available
    (only the structural/unit tests that don't pass it)."""
    if settings is None:
        return "MARKET SESSION: NOT AVAILABLE"
    current_time = now.timetz().replace(tzinfo=None)
    return "MARKET OPEN" if settings.market_open <= current_time <= settings.market_close else "MARKET CLOSED"


def _render_sidebar(view: dict[str, Any], settings: Settings | None) -> str:
    """Item 1: the sidebar -- scroll-anchors to areas of this same one
    page (plain `#anchor` links, native browser behavior, no routing,
    no JS required), a real current mode indicator, and real Kite/AI
    connection status at the bottom (both reused gate checks, never
    recomputed)."""
    from monitoring.dashboard_analytics_ui import analytics_nav_html  # Phase 2 Piece 19

    kite = view["kite_status"]
    ai = _gate_check(view["gate"], "ai_provider")
    kite_dot = "dot-ok" if kite and kite.status == "OK" else "dot-fail"
    ai_dot = "dot-ok" if ai and ai.status == "OK" else "dot-fail"
    mode_label = f"{settings.trading_mode.upper()} TRADING" if settings is not None else "MODE: NOT AVAILABLE"
    # One flat <ul class="side-nav"> (not one per group) -- group headers
    # are plain, non-link <li> items inside the same list. Keeps the
    # real structural guarantee every sidebar test relies on (exactly
    # one `class="side-nav"...</ul>` block containing all 9 real
    # anchors) while still giving the two-group visual hierarchy.
    nav_html = "".join(
        f'<li class="nav-group-label">{_esc(group_label)}</li>'
        + "".join(
            f'<li><a href="#{anchor}"><span class="nav-icon">{_NAV_ICONS[anchor]}</span>{label}</a></li>'
            for anchor, label in items
        )
        for group_label, items in _SIDEBAR_GROUPS
    )
    return f"""
<nav class="sidebar">
<div class="brand"><span class="brand-mark">N</span><div><div class="brand-name">NIFTY AI Trader</div><div class="brand-sub">Command Center</div></div></div>
<div class="mode-pill">{_esc(mode_label)}</div>
<ul class="side-nav">{nav_html}</ul>
{analytics_nav_html()}
<div class="side-footer">
<div class="side-status"><span class="dot {kite_dot}"></span>Kite: {_esc(kite.status if kite else "N/A")}</div>
<div class="side-status"><span class="dot {ai_dot}"></span>AI: {_esc(ai.status if ai else "N/A")}</div>
<div class="side-build">build {_esc(real_git_commit_hash())}</div>
</div>
</nav>
"""


def _render_hero(view: dict[str, Any], settings: Settings | None, now: datetime) -> str:
    """Item 6: a real 3-column top command bar -- NIFTY price, real
    market open/closed state, real overall system verdict -- the three
    Level-1 facts a person needs in the first five seconds, side by
    side rather than stacked. Real Kite/AI/Capture detail lives one
    section down in the System Health command panel (right after this
    one) rather than duplicated here as small pips -- this bar states
    the headline, that section explains it.

    Intraday change is honestly NOT shown as a number: no real
    reference/previous price is plumbed anywhere in this project's real
    data layer, and computing one here would be new data this brief's
    own ground rules forbid -- stated plainly rather than fabricated."""
    ltp = view["nifty_ltp"]
    ltp_available = ltp.get("ltp") is not None
    ltp_html = f'{ltp["ltp"]:.2f}' if ltp_available else _NO_DATA_HTML
    change_line = "Change: not tracked yet" if ltp_available else f'no real LTP available &mdash; {_esc(ltp["detail"])}'
    session_label = _market_session_label(settings, now)
    session_dot = "dot-ok dot-live" if session_label == "MARKET OPEN" else "dot-unknown"
    gate = view["gate"]
    verdict_class = "verdict-ready" if gate.verdict == "READY" else "verdict-blocked"
    system_sub = (
        f"{len(gate.blocking_reasons)} blocking condition(s)"
        if gate.verdict != "READY"
        else f"{len(gate.checks)} real checks passing"
    )
    return f"""
<div class="command-bar">
<div class="command-cell command-cell-price">
<p class="hero-eyebrow">NIFTY 50</p>
<div class="hero-ltp" data-live="nifty-ltp">{ltp_html}</div>
<p class="hero-change">{change_line}</p>
</div>
<div class="command-cell">
<p class="hero-eyebrow">Market Status</p>
<div class="command-status"><span class="dot {session_dot}" data-live-dot="market-session"></span><span data-live="market-session">{_esc(session_label)}</span></div>
<p class="command-sub">Last update {now.strftime('%H:%M:%S')} IST</p>
</div>
<div class="command-cell">
<p class="hero-eyebrow">System</p>
<div class="command-status"><span class="verdict {verdict_class}" data-live="gate-verdict">{gate.verdict}</span></div>
<p class="command-sub">{system_sub}</p>
</div>
</div>
"""


def _render_topbar(view: dict[str, Any], settings: Settings | None, now: datetime) -> str:
    """Item 7 (this round's brief): the real STICKY command bar -- now
    explicitly asked to surface the top KPIs themselves (NIFTY LTP,
    P&L total, risk utilization), not just connectivity/verdict. A
    prior round deliberately kept this bar connectivity-only to avoid
    duplicating P&L/position numbers already shown once below; this
    round's brief explicitly asks for the fuller Bloomberg-style ribbon
    instead, so that judgment call is superseded here -- real trading
    terminals routinely repeat their most-glanced-at numbers in a top
    ribbon AND in a fuller detail panel. Every field here is the exact
    same real value already computed once in `view`/`build_dashboard_
    view` -- zero new computation, just an additional real place the
    same real number is displayed."""
    gate = view["gate"]
    kite = view["kite_status"]
    ai = _gate_check(gate, "ai_provider")
    verdict_dot = "dot-ok" if gate.verdict == "READY" else "dot-fail"
    kite_dot = "dot-ok" if kite and kite.status == "OK" else "dot-fail"
    ai_dot = "dot-ok" if ai and ai.status == "OK" else "dot-fail"
    session_label = _market_session_label(settings, now)
    session_dot = "dot-ok dot-live" if session_label == "MARKET OPEN" else "dot-unknown"
    utc_now = now.astimezone(_dt_timezone.utc)

    ltp = view["nifty_ltp"]
    ltp_html = f'{ltp["ltp"]:.2f}' if ltp.get("ltp") is not None else "NO REAL DATA YET"

    realized = view["realized_pnl_today"]
    unrealized = view["unrealized_pnl_today"]
    total_pnl = realized + unrealized
    pnl_class = "profit" if total_pnl >= 0 else "loss"

    loss_cap = view["max_daily_loss"]
    risk_pct = min(100.0, max(0.0, (-realized / loss_cap * 100.0))) if loss_cap else 0.0
    risk_html = f"{risk_pct:.0f}%" if loss_cap else "NO REAL DATA YET"

    # Consolidation pass: Notifications is no longer its own standalone
    # panel -- the exact same real check (view["notifications_status"])
    # now surfaces here instead, on demand (hover or click, via a real
    # native <details> disclosure -- no new JS), right next to the
    # clock. Same real data, same OK/FAIL semantic dot color, just
    # relocated from an always-visible card to an on-demand popover.
    notif = view["notifications_status"]
    notif_dot = "dot-ok" if notif and notif.status == "OK" else "dot-fail"
    notif_status_text = _esc(notif.status) if notif else "NOT RUN"
    notif_detail_text = _esc(notif.detail) if notif else "not run"

    icon = _NAV_ICONS
    # Real bug found from an actual screenshot: the notifications
    # popover was getting clipped by .topbar's own height because it
    # was a descendant of the SAME element whose horizontal scroll
    # (overflow-x: auto) implicitly computes overflow-y to auto too
    # (a real, well-known CSS interaction -- overflow-x set to anything
    # but visible forces overflow-y to auto if it isn't explicitly
    # visible either), clipping the popover vertically along with it.
    # Real fix: the horizontally-scrollable items now live in their own
    # inner .topbar-scroll wrapper; the popover (and the clock) sit in
    # the OUTER .topbar, which is never overflow-clipped, so its real
    # dropdown can render below the bar without being cut off.
    return f"""
<div class="topbar">
<div class="topbar-scroll">
<div class="topbar-brand"><span class="topbar-mark">N</span>NIFTY AI TRADER</div>
<div class="topbar-item">{icon['health']}<span class="dot {verdict_dot}"></span>SYSTEM <span data-live="gate-verdict-compact">{_esc(gate.verdict)}</span></div>
<div class="topbar-item">{icon['market']}<span class="dot {session_dot}" data-live-dot="market-session-compact"></span><span data-live="market-session-compact">{_esc(session_label)}</span></div>
<div class="topbar-item">NIFTY <span class="mono" data-live="nifty-ltp-compact">{ltp_html}</span></div>
<div class="topbar-item">P&amp;L <span class="mono {pnl_class}" data-live="total-pnl-compact">{total_pnl:+.2f}</span></div>
<div class="topbar-item">{icon['risk']}RISK <span class="mono" data-live="risk-pct-compact">{risk_html}</span></div>
<div class="topbar-item">{icon['connection']}<span class="dot {kite_dot}"></span>KITE</div>
<div class="topbar-item">{icon['intelligence']}<span class="dot {ai_dot}"></span>AI</div>
<span id="stale-badge" class="badge badge-stale" hidden>STALE</span>
</div>
<div class="topbar-spacer"></div>
<details class="topbar-item topbar-popover" id="notifications">
<summary>{icon['notifications']}<span class="dot {notif_dot}"></span></summary>
<div class="popover-content">
<p class="popover-title">Notifications <span class="mono">{notif_status_text}</span></p>
<p class="popover-detail">{notif_detail_text}</p>
</div>
</details>
<div class="topbar-clock">IST {now.strftime('%I:%M:%S %p')} &middot; UTC {utc_now.strftime('%H:%M:%S')}</div>
</div>
"""


def render_dashboard(
    view: dict[str, Any],
    refresh_seconds: int = DASHBOARD_REFRESH_SECONDS,
    now: datetime | None = None,
    settings: Settings | None = None,
) -> str:
    """The one, single Command Center page -- every section above is a
    `<section>` on this one document (or a scroll-anchor target inside
    it), never a separate route/page. Read-only: no `<form>`, no
    `<button>`, no write-triggering JS anywhere. TradingView Lightweight
    Charts (CDN, real, free, open-source) renders the chart card using
    its own documented incremental `series.update()` pattern for live
    polls, seeded once via `setData()` from `/api/candles` -- never a
    full-series tear-down/rebuild on every poll.

    `settings` is optional and used only for two purely-presentational,
    zero-new-computation reads (`settings.trading_mode` for the sidebar
    mode pill, `settings.market_open`/`market_close` for the hero's
    open/closed label) -- both already-real, already-loaded config
    values this function did not have direct access to before. No other
    real data source changed; `build_dashboard_view` (the actual data
    aggregation) is untouched by this redesign."""
    now = now or datetime.now(IST)
    timestamp = now.isoformat(timespec="seconds")
    candles_json = json.dumps(view["candles"])
    gate = view["gate"]
    body_class = "" if gate.verdict == "READY" else " class=\"blocked\""
    # Real bug report: a redesign was reported as visually unchanged --
    # rule out staleness (an old cached page, a browser tab that never
    # reloaded, a server still running a previous build) before ever
    # assuming the redesign itself failed. A real, visible build marker
    # -- the real current git commit + a real generation timestamp,
    # computed fresh on every real render -- makes that unambiguous
    # going forward, the same way the DEMO DATA banner already makes
    # demo mode unmistakable.
    build_marker = f"build {_esc(real_git_commit_hash())} &middot; generated {timestamp}"
    kind_badges_json = json.dumps(_KIND_BADGE_HTML)
    # Phase 2 Piece 19: analytics sections (empty skeletons; data arrives as
    # JSON from the separate /api/analytics/ slow tier, rendered with
    # textContent only -- see monitoring/dashboard_analytics_ui.py).
    from monitoring.dashboard_analytics_ui import (
        ANALYTICS_CSS,
        analytics_js,
        analytics_sections_html,
    )

    overview_html = f"""
<section class="hero-section" id="overview">
{_render_hero(view, settings, now)}
</section>
"""
    # Real structural ordering, matching the requested Level-1/2/3/4
    # information hierarchy: Level 1 (System Health, Market chart) comes
    # first, right after the command bar; Level 2 (Intelligence,
    # Candidate) next; Level 3 (Paper Trading, Data Foundation) after
    # that; Level 4 (Notifications) and the live Event Timeline last.
    # The sidebar's own nav grouping (Command/Trading/Operations) is a
    # separate, intentional organizational grouping and is unaffected
    # by this real page-order choice -- anchors work identically
    # regardless of DOM order.
    # This round's brief, Section 6: SYSTEM STATUS -> P&L/POSITION/RISK
    # -> NIFTY PRICE -> AI PIPELINE -> CANDIDATE -> DATA FOUNDATION ->
    # OPTION CAPTURE -> EVENT TIMELINE, in that literal top-to-bottom
    # order. Position/Paper Trading's own fuller detail cards (entry/
    # stop/target/trades-used, real data the condensed KPI row doesn't
    # repeat) stay grouped immediately after the KPI row rather than
    # deleted -- the brief's hierarchy is a Level-1 summary order, not
    # an instruction to remove real detail sections or their existing,
    # tested anchors.
    # This round's brief: Current Candidate and Option Capture moved up
    # to sit alongside P&L/Risk/Position -- one cohesive "current state"
    # section right after System Health, rather than further down the
    # page. Data Foundation stays in place (restyled only, not moved).
    # Notifications is no longer a section here at all -- see
    # _render_topbar's own real, on-demand popover.
    grid_html = "".join(
        [
            _render_health_section(gate),
            _render_kpi_row(view),
            _render_position_section(view),
            _render_candidate_section(view),
            _render_capture_section(view),
            _render_market_section(view),
            _render_intelligence_section(view),
            _render_data_foundation_section(view),
            _render_events_section(view),
        ]
    )
    return f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta http-equiv="refresh" content="{refresh_seconds}">
<title>NIFTY AI Trader &mdash; Command Center</title>
<script src="https://cdn.jsdelivr.net/npm/lightweight-charts@4.1.3/dist/lightweight-charts.standalone.production.js"></script>
<style>
/* UI redesign v2: real, self-hosted fonts (see monitoring/static/
   fonts/README.md) -- served by this same real, read-only, GET-only
   local server, never fetched from Google Fonts. If a real request to
   this same-origin file genuinely fails, the stack below (system-ui/
   Consolas) is a deliberate, real fallback -- never a silent blank. */
@font-face {{ font-family: "Inter"; font-weight: 400; src: url("{STATIC_FONTS_PREFIX}inter-400.woff2") format("woff2"); font-display: swap; }}
@font-face {{ font-family: "Inter"; font-weight: 500; src: url("{STATIC_FONTS_PREFIX}inter-500.woff2") format("woff2"); font-display: swap; }}
@font-face {{ font-family: "Inter"; font-weight: 600; src: url("{STATIC_FONTS_PREFIX}inter-600.woff2") format("woff2"); font-display: swap; }}
@font-face {{ font-family: "Inter"; font-weight: 700; src: url("{STATIC_FONTS_PREFIX}inter-700.woff2") format("woff2"); font-display: swap; }}
@font-face {{ font-family: "JetBrains Mono"; font-weight: 400; src: url("{STATIC_FONTS_PREFIX}jetbrains-mono-400.woff2") format("woff2"); font-display: swap; }}
@font-face {{ font-family: "JetBrains Mono"; font-weight: 500; src: url("{STATIC_FONTS_PREFIX}jetbrains-mono-500.woff2") format("woff2"); font-display: swap; }}
@font-face {{ font-family: "JetBrains Mono"; font-weight: 600; src: url("{STATIC_FONTS_PREFIX}jetbrains-mono-600.woff2") format("woff2"); font-display: swap; }}
@font-face {{ font-family: "JetBrains Mono"; font-weight: 700; src: url("{STATIC_FONTS_PREFIX}jetbrains-mono-700.woff2") format("woff2"); font-display: swap; }}
:root {{
  /* Command Center v4: the brief's own exact hex color system --
     replaces the prior round's blue/purple palette with cyan (system/
     live/information) + violet (AI pipeline specifically), token-only
     so every existing var()-based rule repaints automatically. */
  --bg: #07090D; --card: #0C1017; --card-alt: #111823; --border: rgba(255,255,255,0.10); --border-soft: rgba(255,255,255,0.06);
  --text: #E6EDF3; --text-dim: #8B95A7; --muted: #5A6474;
  --ok: #10B981; --fail: #EF4444; --amber: #F59E0B; --accent: #22D3EE; --purple: #8B5CF6;
  --glass-bg: rgba(17,24,35,0.55); --glass-border: rgba(255,255,255,0.06); --glass-blur: blur(14px) saturate(140%);
  --font-ui: "Inter", -apple-system, "Segoe UI", system-ui, sans-serif;
  --font-mono: "JetBrains Mono", "SFMono-Regular", Consolas, "Liberation Mono", monospace;
  --radius: 14px; --radius-sm: 10px; --sidebar-w: 252px; --topbar-h: 40px;
  --sp-1: 4px; --sp-2: 8px; --sp-3: 12px; --sp-4: 16px; --sp-5: 24px; --sp-6: 32px;
  --fs-xs: 0.72rem; --fs-sm: 0.82rem; --fs-base: 0.92rem; --fs-md: 1rem; --fs-lg: 1.2rem; --fs-xl: 1.55rem; --fs-2xl: 2.5rem; --fs-hero: 4.2rem;
}}
* {{ box-sizing: border-box; }}
html {{ scroll-behavior: smooth; }}
body {{
  margin: 0; background: var(--bg); color: var(--text);
  font-family: var(--font-ui);
  font-size: var(--fs-base); line-height: 1.5; -webkit-font-smoothing: antialiased;
  border-top: 4px solid transparent; overflow-x: hidden;
}}
body.blocked {{ border-top-color: var(--fail); }}
h1 {{ font-size: var(--fs-xl); font-weight: 650; margin: 0; letter-spacing: -0.01em; }}
h2 {{
  font-size: var(--fs-md); font-weight: 600; margin: 0 0 var(--sp-4) 0; color: var(--text);
  display: flex; align-items: baseline; gap: var(--sp-2); padding-bottom: var(--sp-3);
  border-bottom: 1px solid var(--border-soft); letter-spacing: -0.005em; scroll-margin-top: var(--sp-5);
}}
/* Real bug found via a real Playwright investigation (window.getSelection()
   confirmed `type: "Caret"` after a plain click on real chrome text, e.g.
   "MARKET CLOSED") -- not a contenteditable/input/tabindex bug (none exist
   anywhere in the real DOM; document.activeElement stayed on <body>).
   This is the browser's own native text-selection caret, which appears on
   any click inside genuinely selectable text -- real, standard behavior,
   just wrong for dense UI chrome that isn't meant to be selected.
   A first pass used a deny-list of chrome classes (sidebar/topbar/labels/
   badges/...) and a follow-up real Playwright sweep of every visible,
   direct-text-bearing element on the page proved that list incomplete --
   e.g. .blocked-banner's real <strong>/<li> text, .health-tile-label/
   -status/-detail, .hero-change, and several bare, class-less label
   <span>s (Realized/Unrealized/Trades used today/...) all still resolved
   to the CSS default (user-select: auto) because no deny-list entry
   happened to match their real selector. A deny-list only prevents carets
   on elements someone remembered to add.
   Inverted to an allow-list instead: user-select: none is now the default
   for the whole page, and only the specific classes holding real values a
   person might want to copy (prices, P&L, timestamps, detail text) opt
   back into user-select: text below. Anything added later is
   non-selectable by default unless deliberately opted in -- no gap to
   leave open. */
body {{
  user-select: none;
}}
.mono, .kpi-value, .big-number, .hero-ltp, .stage-value, .popover-detail,
.check-detail, .event-time, .event-type, .event-agent {{
  user-select: text;
}}
.topbar {{
  position: sticky; top: 0; z-index: 20; height: var(--topbar-h);
  display: flex; align-items: center; gap: var(--sp-5);
  background: var(--card); border-bottom: 1px solid var(--border);
  padding: 0 var(--sp-4); font-size: var(--fs-xs); color: var(--text-dim);
  font-family: var(--font-mono); white-space: nowrap;
  /* Deliberately no overflow rule here (stays the real default,
     visible/visible) -- see _render_topbar's own docstring: putting
     overflow-x: auto directly on this outer element also clips
     vertically (a real CSS interaction, not a guess), cutting off the
     real notifications popover below. The scrollable items live in
     .topbar-scroll instead, so this element never clips anything. */
}}
.topbar-scroll {{
  display: flex; align-items: center; gap: var(--sp-5); overflow-x: auto; min-width: 0; height: 100%;
}}
.topbar-brand {{ display: flex; align-items: center; gap: var(--sp-2); font-family: var(--font-ui); font-weight: 700; color: var(--text); flex-shrink: 0; }}
.topbar-mark {{
  width: 18px; height: 18px; border-radius: 5px; background: var(--accent); color: #fff;
  display: inline-flex; align-items: center; justify-content: center; font-size: 0.65rem; font-weight: 700;
}}
.topbar-item {{ display: flex; align-items: center; gap: var(--sp-2); flex-shrink: 0; }}
.topbar-item svg {{ opacity: 0.65; flex-shrink: 0; }}
.topbar-spacer {{ flex: 1; }}
.topbar-clock {{ color: var(--muted); flex-shrink: 0; }}
/* Real, on-demand Notifications popover -- a native <details> element
   (no new JS): click-to-toggle via the browser's own real disclosure
   behavior, plus a real CSS-only :hover reveal for mouse users. Same
   real check data _render_notifications_section used to always show;
   just relocated and made on-demand. */
.topbar-popover {{ position: relative; cursor: pointer; }}
.topbar-popover summary {{ display: flex; align-items: center; gap: var(--sp-2); list-style: none; }}
.topbar-popover summary::-webkit-details-marker {{ display: none; }}
.topbar-popover summary::marker {{ content: ""; }}
.topbar-popover .popover-content {{
  display: none; position: absolute; top: calc(100% + var(--sp-2)); right: 0; z-index: 40;
  min-width: 280px; max-width: 380px; width: max-content; background: var(--card-alt); border: 1px solid var(--glass-border);
  border-radius: var(--radius-sm); padding: var(--sp-3) var(--sp-4);
  box-shadow: 0 1px 0 rgba(255,255,255,0.02) inset, 0 12px 32px -8px rgba(0,0,0,0.6);
  font-family: var(--font-ui); white-space: normal; text-align: left;
}}
.topbar-popover:hover .popover-content, .topbar-popover[open] .popover-content {{ display: block; }}
.popover-title {{ margin: 0 0 var(--sp-2) 0; font-weight: 700; color: var(--text); display: flex; justify-content: space-between; gap: var(--sp-3); }}
.popover-detail {{ margin: 0; color: var(--text-dim); font-size: var(--fs-sm); line-height: 1.5; }}
@media (max-width: 560px) {{
  .topbar-brand span:last-child {{ display: none; }}
}}
.shell {{ display: grid; grid-template-columns: var(--sidebar-w) 1fr; min-height: calc(100vh - var(--topbar-h)); align-items: start; max-width: 100vw; }}
.sidebar {{
  position: sticky; top: var(--topbar-h); height: calc(100vh - var(--topbar-h)); overflow-y: auto;
  background: var(--card); border-right: 1px solid var(--border);
  padding: var(--sp-5) var(--sp-4); display: flex; flex-direction: column; gap: var(--sp-5);
}}
.brand {{ display: flex; align-items: center; gap: var(--sp-3); }}
.brand-mark {{
  width: 32px; height: 32px; border-radius: 8px; background: var(--accent); color: #fff;
  display: flex; align-items: center; justify-content: center; font-weight: 700; flex-shrink: 0;
}}
.brand-name {{ font-weight: 650; font-size: var(--fs-base); }}
.brand-sub {{ color: var(--muted); font-size: var(--fs-xs); }}
.mode-pill {{
  background: rgba(34,211,238,0.15); color: var(--accent); font-weight: 700; font-size: var(--fs-xs);
  letter-spacing: 0.05em; text-align: center; padding: var(--sp-2); border-radius: var(--radius-sm);
}}
.side-nav {{ list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 2px; flex: 1; }}
.nav-group-label {{
  color: var(--muted); font-size: var(--fs-xs); font-weight: 700; letter-spacing: 0.08em;
  text-transform: uppercase; padding: var(--sp-4) var(--sp-3) var(--sp-1) var(--sp-3);
}}
.nav-group-label:first-child {{ padding-top: 0; }}
.side-nav a {{
  display: flex; align-items: center; gap: var(--sp-3); color: var(--text-dim); text-decoration: none; font-size: var(--fs-sm);
  padding: var(--sp-2) var(--sp-3); border-radius: var(--radius-sm); border-left: 2px solid transparent;
  transition: background-color 0.12s ease, color 0.12s ease;
}}
.side-nav a:hover {{ background: var(--card-alt); color: var(--text); border-left-color: var(--accent); }}
.nav-icon {{ display: inline-flex; flex-shrink: 0; opacity: 0.85; }}
.side-footer {{ display: flex; flex-direction: column; gap: var(--sp-2); padding-top: var(--sp-4); border-top: 1px solid var(--border-soft); }}
.side-status {{ display: flex; align-items: center; gap: var(--sp-2); font-size: var(--fs-xs); color: var(--muted); }}
.main {{ padding: var(--sp-6) var(--sp-5); min-width: 0; }}
.blocked-banner {{
  background: rgba(234,57,67,0.15); border: 1px solid var(--fail); color: var(--fail);
  border-radius: var(--radius-sm); padding: var(--sp-4); margin-bottom: var(--sp-5);
  font-size: var(--fs-sm); line-height: 1.6;
}}
.blocked-banner strong {{ display: block; font-size: var(--fs-md); letter-spacing: 0.02em; margin-bottom: var(--sp-2); }}
.blocked-banner ul {{ margin: 0; padding-left: 1.2em; }}
.blocking-reasons {{ margin-top: var(--sp-4); padding-top: var(--sp-4); border-top: 1px solid var(--border-soft); }}
.blocking-reasons ul {{ margin: var(--sp-2) 0 0 0; padding-left: 1.2em; color: var(--fail); font-size: var(--fs-sm); }}
.hero-section {{ margin-bottom: var(--sp-6); scroll-margin-top: var(--sp-5); }}
.command-bar {{
  display: grid; grid-template-columns: 1.6fr 1fr 1fr; gap: 0;
  background: linear-gradient(135deg, rgba(34,211,238,0.1), rgba(139,92,246,0.04) 45%, var(--card) 85%);
  border: 1px solid var(--border); border-radius: var(--radius);
  margin-bottom: var(--sp-4); overflow: hidden;
}}
.command-cell {{ padding: var(--sp-6); border-left: 1px solid var(--border-soft); }}
.command-cell:first-child {{ border-left: none; }}
.hero-eyebrow {{ color: var(--muted); font-size: var(--fs-sm); font-weight: 700; letter-spacing: 0.08em; text-transform: uppercase; margin: 0 0 var(--sp-3) 0; }}
.hero-ltp {{ font-family: var(--font-mono); font-size: var(--fs-hero); font-weight: 700; letter-spacing: -0.02em; line-height: 1; font-variant-numeric: tabular-nums; }}
.hero-change {{ color: var(--muted); font-size: var(--fs-base); margin: var(--sp-3) 0 0 0; }}
.command-status {{ display: flex; align-items: center; gap: var(--sp-2); font-size: var(--fs-xl); font-weight: 650; font-family: var(--font-mono); font-variant-numeric: tabular-nums; }}
.command-sub {{ color: var(--muted); font-size: var(--fs-sm); margin: var(--sp-2) 0 0 0; }}
.stat-row {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: var(--sp-4); margin: var(--sp-4) 0; }}
.stat {{ background: var(--card-alt); border: 1px solid var(--border-soft); border-radius: var(--radius-sm); padding: var(--sp-4); min-width: 0; }}
/* Real bug found by the adversarial visual-review workflow: at 0%
   utilization (the common real case) the fill was fully invisible and
   the track itself was nearly indistinguishable from a plain divider
   -- a real gauge, not a decoration, needs to read as a gauge even
   empty. A real border + slightly lighter track + a thin always-visible
   end-cap fixes both. */
.risk-track {{ background: rgba(255,255,255,0.08); border: 1px solid var(--border); border-radius: 20px; height: 8px; overflow: hidden; margin-top: var(--sp-2); position: relative; }}
.risk-fill {{ background: linear-gradient(90deg, var(--ok), var(--amber)); height: 100%; min-width: 3px; border-radius: 20px; transition: width 0.3s ease; }}
.kpi-label {{ color: var(--muted); font-size: var(--fs-xs); margin: 0 0 var(--sp-2) 0; letter-spacing: 0.03em; text-transform: uppercase; }}
.kpi-value {{ font-family: var(--font-mono); font-size: var(--fs-lg); font-weight: 650; margin: 0; font-variant-numeric: tabular-nums; overflow-wrap: break-word; word-break: break-word; }}
.no-data {{ color: var(--amber); font-style: italic; font-weight: 600; font-size: var(--fs-sm); letter-spacing: 0.01em; }}
.ev-tag {{
  background: rgba(34,211,238,0.15); color: var(--accent); font-size: var(--fs-xs); font-weight: 700;
  padding: 1px 6px; border-radius: 4px; letter-spacing: 0.03em; vertical-align: middle;
}}
.grid {{
  /* Real bug found by the adversarial visual-review workflow:
     align-items: start let short cards (e.g. Current Candidate/Option
     Capture) end far above a tall neighbor (Data Foundation) in the
     same row, leaving a large ragged band of bare page background
     before the next section. Stretching keeps each row's cards equal
     height -- any leftover space stays contained inside a card's own
     border instead of spilling out as unbordered empty background. */
  display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
  gap: var(--sp-5) var(--sp-5); align-items: stretch;
}}
.card {{
  /* Section 5: restrained glassmorphism -- a translucent surface over
     the flat dark base, not a permanently-glowing gaming-dashboard
     card. No large transforms, no neon border, no constant glow. */
  background: var(--glass-bg); -webkit-backdrop-filter: var(--glass-blur); backdrop-filter: var(--glass-blur);
  border: 1px solid var(--glass-border); border-radius: var(--radius);
  padding: var(--sp-5); box-shadow: 0 1px 0 rgba(255,255,255,0.02) inset, 0 8px 20px -12px rgba(0,0,0,0.5);
  scroll-margin-top: var(--sp-5); transition: border-color 0.15s ease, box-shadow 0.15s ease;
}}
.card:hover {{ border-color: rgba(255,255,255,0.12); box-shadow: 0 1px 0 rgba(255,255,255,0.02) inset, 0 10px 26px -12px rgba(0,0,0,0.6); }}
@keyframes live-pulse {{ 0%, 100% {{ box-shadow: 0 0 0 0 rgba(16,185,129,0.4); }} 50% {{ box-shadow: 0 0 0 5px rgba(16,185,129,0); }} }}
.dot-live {{ animation: live-pulse 2s ease-in-out infinite; }}
.card-wide {{ grid-column: 1 / -1; }}
.card-kpi h2 {{ display: flex; align-items: center; gap: var(--sp-2); }}
.card-kpi .big-number {{ font-size: 2.1rem; margin: var(--sp-2) 0 var(--sp-3) 0; }}
.card-kpi .no-data {{ font-size: 1.1rem; }}
/* Real bug found by the adversarial visual-review workflow: inside the
   narrow ~140px Paper Trading stat tile, "NO OPEN POSITION" in the
   inherited mono/italic/0.82rem .no-data style wrapped awkwardly onto
   two lines. Smaller, upright, single-line in this one narrow context
   only -- the shared .no-data rule elsewhere is untouched. */
.stat .no-data {{ font-size: var(--fs-xs); font-style: normal; font-family: var(--font-ui); letter-spacing: 0; white-space: nowrap; }}
.mono {{ font-family: var(--font-mono); font-variant-numeric: tabular-nums; }}
.label {{ color: var(--muted); font-size: var(--fs-sm); margin: 0 0 var(--sp-3) 0; letter-spacing: 0.01em; }}
.big-number {{ font-family: var(--font-mono); font-size: var(--fs-2xl); font-weight: 650; letter-spacing: -0.01em; font-variant-numeric: tabular-nums; }}
.not-yet {{ color: var(--muted); font-style: italic; font-size: var(--fs-sm); }}
.verdict {{ font-size: var(--fs-sm); padding: 4px 14px; border-radius: 20px; font-weight: 700; letter-spacing: 0.06em; }}
.verdict-ready {{ background: rgba(16,185,129,0.15); color: var(--ok); }}
.verdict-blocked {{ background: rgba(239,68,68,0.15); color: var(--fail); }}
.health-command {{ border-width: 1.5px; }}
.health-command h2 {{ font-size: var(--fs-lg); }}
.health-command-blocked {{ border-color: rgba(239,68,68,0.5); background: linear-gradient(180deg, rgba(239,68,68,0.06), var(--card) 40%); }}
.health-highlights {{
  display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: var(--sp-4);
  margin-bottom: var(--sp-5);
}}
.health-tile {{
  background: var(--card-alt); border: 1px solid var(--border-soft); border-radius: var(--radius-sm);
  padding: var(--sp-4);
}}
.health-tile-label {{ color: var(--muted); font-size: var(--fs-xs); font-weight: 700; letter-spacing: 0.05em; text-transform: uppercase; margin: 0 0 var(--sp-2) 0; }}
.health-tile-status {{ display: flex; align-items: center; gap: var(--sp-2); font-size: var(--fs-md); font-weight: 650; margin: 0; }}
.health-tile-detail {{ color: var(--text-dim); font-size: var(--fs-xs); margin: var(--sp-2) 0 0 0; line-height: 1.4; }}
.checks-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 0 var(--sp-4); }}
.check {{ display: flex; align-items: flex-start; gap: var(--sp-2); padding: var(--sp-2) 0; font-size: var(--fs-sm); border-bottom: 1px solid var(--border-soft); }}
.check:last-child {{ border-bottom: none; padding-bottom: 0; }}
.check .dot {{ margin-top: 5px; }}
.check-body {{ display: flex; flex-direction: column; gap: 3px; min-width: 0; }}
.check-detail {{ color: var(--muted); font-size: var(--fs-xs); }}
.dot {{ width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }}
.dot-ok {{ background: var(--ok); box-shadow: 0 0 0 3px rgba(16,185,129,0.15); }}
.dot-fail {{ background: var(--fail); box-shadow: 0 0 0 3px rgba(239,68,68,0.15); }}
.dot-unknown {{ background: var(--muted); }}
.node-flow {{ display: flex; align-items: center; margin-bottom: var(--sp-5); overflow-x: auto; padding: var(--sp-2) 0; }}
.node {{ display: flex; flex-direction: column; align-items: center; gap: var(--sp-2); flex-shrink: 0; min-width: 64px; }}
.node-dot {{ width: 14px; height: 14px; border-radius: 50%; background: var(--card-alt); border: 2px solid var(--border-soft); }}
.node-done .node-dot {{ background: var(--purple); border-color: var(--purple); box-shadow: 0 0 0 4px rgba(139,92,246,0.15); }}
.node-label {{ font-size: var(--fs-xs); color: var(--text-dim); font-weight: 600; letter-spacing: 0.02em; text-align: center; }}
.node-done .node-label {{ color: var(--text); }}
.node-state {{ font-size: 0.62rem; color: var(--muted); font-weight: 700; letter-spacing: 0.06em; text-align: center; }}
.node-done .node-state {{ color: var(--purple); }}
/* EV's own honest "no measurement yet" wording (not a plain NOT RUN
   discrete-event stage) gets the same amber treatment .no-data uses
   elsewhere -- keeps the stepper and the detail row beneath it visually
   consistent, not just textually. */
.node-measurement .node-state {{ color: var(--amber); }}
.node-rejected .node-dot {{ background: var(--fail); border-color: var(--fail); box-shadow: 0 0 0 4px rgba(239,68,68,0.15); }}
.node-rejected .node-label {{ color: var(--text); }}
.node-rejected .node-state {{ color: var(--fail); }}
.node-connector {{ flex: 1; height: 2px; background: var(--border-soft); min-width: var(--sp-5); margin: 0 -2px 22px -2px; }}
.node-connector-done {{ background: var(--purple); opacity: 0.5; }}
.pipeline-card {{ position: relative; overflow: hidden; }}
.pipeline-card > *:not(.pipeline-mesh) {{ position: relative; z-index: 1; }}
/* Section 17: the ONE permitted subtle depth flourish -- a slow,
   low-opacity animated gradient mesh behind the AI Pipeline card only.
   opacity capped at 0.25, ~20s cycle, no particles/starfields/3D. */
.pipeline-mesh {{
  position: absolute; inset: -20%; z-index: 0; opacity: 0.22; pointer-events: none;
  background:
    radial-gradient(circle at 20% 30%, rgba(139,92,246,0.5), transparent 45%),
    radial-gradient(circle at 80% 70%, rgba(34,211,238,0.4), transparent 45%);
  animation: mesh-drift 22s ease-in-out infinite alternate;
}}
@keyframes mesh-drift {{ from {{ transform: translate(0, 0) scale(1); }} to {{ transform: translate(-3%, 3%) scale(1.06); }} }}
.pipeline {{ position: relative; padding-left: var(--sp-5); }}
.pipeline::before {{ content: ""; position: absolute; left: 3px; top: 6px; bottom: 6px; width: 1px; background: var(--border-soft); }}
.stage {{ position: relative; display: flex; justify-content: space-between; gap: var(--sp-3); padding: var(--sp-2) 0; border-bottom: 1px solid var(--border-soft); font-size: var(--fs-sm); }}
.stage::before {{ content: ""; position: absolute; left: calc(-1 * var(--sp-5) + 0px); top: 50%; transform: translateY(-50%); width: 7px; height: 7px; border-radius: 50%; background: var(--border-soft); }}
.stage.stage-done::before {{ background: var(--purple); }}
.stage:last-child {{ border-bottom: none; padding-bottom: 0; }}
.stage-label {{ color: var(--muted); }}
.stage-value {{ text-align: right; }}
.attr-row {{ display: flex; justify-content: space-between; align-items: baseline; gap: var(--sp-3); padding: var(--sp-2) 0; border-bottom: 1px solid var(--border-soft); font-size: var(--fs-sm); }}
.attr-row:last-child {{ border-bottom: none; padding-bottom: 0; }}
.attr-row > span:first-child {{ color: var(--text-dim); }}
.profit {{ color: var(--ok); }} .loss {{ color: var(--fail); }}
.bar-row {{ display: grid; grid-template-columns: 110px 1fr 52px; align-items: center; gap: var(--sp-3); padding: var(--sp-2) 0; }}
.bar-label {{ color: var(--text-dim); font-size: var(--fs-sm); }}
.bar-track {{ background: var(--card-alt); border-radius: 20px; height: 8px; overflow: hidden; }}
.bar-fill {{ background: linear-gradient(90deg, var(--accent), var(--purple)); height: 100%; border-radius: 20px; }}
.bar-value {{ text-align: right; font-size: var(--fs-sm); font-family: var(--font-mono); }}
.position-card {{
  background: var(--card-alt); border: 1px solid var(--border-soft); border-radius: var(--radius-sm);
  padding: var(--sp-4); margin-bottom: var(--sp-4);
}}
.position-card .attr-row, .position-card .label {{ margin-bottom: 0; }}
.demo-tag {{
  background: rgba(245,158,11,0.18); color: var(--amber); font-size: var(--fs-xs); font-weight: 700;
  padding: 1px 6px; border-radius: 4px; letter-spacing: 0.04em; vertical-align: middle;
}}
.kite-link {{ color: var(--accent); text-decoration: none; font-size: var(--fs-sm); font-weight: 600; }}
.kite-link:hover {{ text-decoration: underline; }}
.multi-position-warning {{
  background: rgba(245,158,11,0.1); border: 1px solid rgba(245,158,11,0.35); color: var(--amber);
  border-radius: var(--radius-sm); padding: var(--sp-3) var(--sp-4); font-size: var(--fs-sm);
  margin-bottom: var(--sp-4); line-height: 1.5;
}}
.capture-metrics {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: var(--sp-4); margin: var(--sp-3) 0 var(--sp-4) 0; }}
.capture-metric {{ background: var(--card-alt); border: 1px solid var(--border-soft); border-radius: var(--radius-sm); padding: var(--sp-3) var(--sp-4); }}
.foundation-fact {{ display: flex; align-items: center; gap: var(--sp-2); padding: var(--sp-2) 0; font-size: var(--fs-sm); color: var(--text-dim); border-bottom: 1px solid var(--border-soft); }}
.foundation-fact:last-child {{ border-bottom: none; padding-bottom: 0; }}
/* Real bug found by the adversarial visual-review workflow: at the
   1440px breakpoint the auto-fit grid packs 3 narrower columns (~316px
   usable card width), which is LESS room than the 2-column 1280px
   layout -- the 4-node RAW/NORMALIZED/VALIDATED/RESEARCH stepper's old
   88px-per-node floor (392px+) overflowed and silently scrolled the
   last node off-screen. Shrunk to fit the narrowest real card width,
   plus a wrap fallback so any future overflow is visible, not hidden. */
.node-flow-compact {{ margin-bottom: var(--sp-4); flex-wrap: wrap; row-gap: var(--sp-3); }}
.node-flow-compact .node {{ min-width: 56px; }}
.node-flow-compact .node-label {{ font-size: 0.62rem; }}
.node-flow-compact .node-connector {{ min-width: 8px; }}
.node-static .node-dot {{ background: var(--ok); border-color: var(--ok); box-shadow: 0 0 0 4px rgba(16,185,129,0.15); }}
.node-static .node-label {{ color: var(--text); }}
.node-connector-static {{ background: var(--ok); opacity: 0.4; }}
.timeline {{ max-height: 420px; overflow-y: auto; margin-top: var(--sp-1); }}
.event-row {{
  display: grid; grid-template-columns: auto 1fr auto auto; gap: var(--sp-3); align-items: center;
  padding: var(--sp-2) var(--sp-3); border-bottom: 1px solid var(--border-soft); font-size: var(--fs-sm);
  border-left: 3px solid transparent; margin-left: calc(-1 * var(--sp-3));
}}
.event-row[data-kind="fill"] {{ border-left-color: var(--ok); }}
.event-row[data-kind="no-trade"] {{ border-left-color: var(--amber); }}
.event-row[data-kind="system"] {{ border-left-color: var(--border); }}
.event-row:last-child {{ border-bottom: none; }}
.event-type {{ font-weight: 500; }}
.badge {{ font-size: var(--fs-xs); font-weight: 700; padding: 2px 8px; border-radius: 4px; letter-spacing: 0.03em; white-space: nowrap; }}
.badge-fill {{ background: rgba(16,185,129,0.18); color: var(--ok); }}
.badge-no-trade {{ background: rgba(245,158,11,0.18); color: var(--amber); }}
.badge-system {{ background: rgba(124,133,152,0.18); color: var(--muted); }}
.badge-stale {{ background: rgba(245,158,11,0.18); color: var(--amber); }}
.badge-disconnected {{ background: rgba(239,68,68,0.18); color: var(--fail); }}
.badge-no-data {{ background: rgba(90,100,116,0.25); color: var(--muted); }}
[data-live] {{ transition: opacity 0.2s ease; }}
[data-live].is-stale {{ opacity: 0.6; }}
[data-live].flash {{ animation: live-flash 0.4s ease; }}
[data-live].flash-up {{ animation: live-flash-up 0.4s ease; }}
[data-live].flash-down {{ animation: live-flash-down 0.4s ease; }}
@keyframes live-flash {{ 0% {{ background: rgba(34,211,238,0.25); }} 100% {{ background: transparent; }} }}
@keyframes live-flash-up {{ 0% {{ background: rgba(16,185,129,0.28); }} 100% {{ background: transparent; }} }}
@keyframes live-flash-down {{ 0% {{ background: rgba(239,68,68,0.28); }} 100% {{ background: transparent; }} }}
.event-row-live {{ animation: event-slide-in 0.18s ease-out; }}
@keyframes event-slide-in {{ from {{ opacity: 0; transform: translateY(-6px); }} to {{ opacity: 1; transform: translateY(0); }} }}
.reduced-motion * {{ animation-duration: 0.001ms !important; animation-iteration-count: 1 !important; transition-duration: 0.001ms !important; }}
/* Section 22: a real, native CSS fallback -- the .reduced-motion class
   above is JS-applied (so it can also gate the live-poll's JS-driven
   flash/slide-in triggers), but a user with this real OS setting gets
   instant animations even if JS is slow, blocked, or hasn't run yet. */
@media (prefers-reduced-motion: reduce) {{
  * {{ animation-duration: 0.001ms !important; animation-iteration-count: 1 !important; transition-duration: 0.001ms !important; }}
}}
.event-time {{ color: var(--muted); }}
.event-agent {{ color: var(--muted); }}
.footer {{ margin-top: var(--sp-6); color: var(--muted); font-size: var(--fs-sm); padding-top: var(--sp-4); border-top: 1px solid var(--border); }}
.build-marker {{ margin: var(--sp-2) 0 0 0; color: var(--muted); font-size: var(--fs-xs); font-family: var(--font-mono); letter-spacing: 0.02em; }}
.side-build {{ font-family: var(--font-mono); font-size: var(--fs-xs); color: var(--muted); opacity: 0.7; margin-top: var(--sp-1); }}
@media (max-width: 900px) {{
  .shell {{ grid-template-columns: 1fr; }}
  .sidebar {{ position: static; height: auto; flex-direction: row; flex-wrap: wrap; align-items: center; }}
  .side-nav {{ flex-direction: row; flex-wrap: wrap; }}
  .nav-group-label {{ display: none; }}
  .side-footer {{ flex-direction: row; border-top: none; padding-top: 0; }}
}}
@media (max-width: 900px) {{
  :root {{ --fs-hero: 3rem; }}
  .command-bar {{ grid-template-columns: 1fr; }}
  .command-cell {{ border-left: none; border-top: 1px solid var(--border-soft); }}
  .command-cell:first-child {{ border-top: none; }}
}}
@media (max-width: 560px) {{
  .main {{ padding: var(--sp-4); }}
  :root {{ --fs-2xl: 1.9rem; --fs-hero: 2.4rem; }}
}}
{ANALYTICS_CSS}
</style>
</head>
<body{body_class}>
{_render_topbar(view, settings, now)}
<div class="shell">
{_render_sidebar(view, settings)}
<main class="main">
{_render_blocked_banner(gate)}
{overview_html}
<div class="grid">
{grid_html}
</div>
{analytics_sections_html()}
<p class="footer">This page never accepts writes: no form, no button, nothing here can close, open, or modify a position. It is a window into the system, not a control surface. Page rendered {timestamp} &middot; data as of {_esc(view.get('computed_at', timestamp))} &middot; auto-refresh every {refresh_seconds}s &middot; <a href="{LIVE_PATH}" style="color: var(--accent);">live position page</a></p>
<p class="build-marker">{build_marker}</p>
</main>
</div>
<script>
(function() {{
  var container = document.getElementById('chart-container');
  if (!container || typeof LightweightCharts === 'undefined') return;
  // Command Center v4, Section 9: the brief's own exact literal chart
  // hex values -- background #07090D, grid #1A2130, positive #10B981,
  // negative #EF4444, crosshair #22D3EE.
  var chart = LightweightCharts.createChart(container, {{
    layout: {{ background: {{ color: '#07090D' }}, textColor: '#8B95A7', fontFamily: 'JetBrains Mono, monospace', fontSize: 11 }},
    grid: {{ vertLines: {{ color: '#1A2130' }}, horzLines: {{ color: '#1A2130' }} }},
    crosshair: {{
      mode: LightweightCharts.CrosshairMode.Normal,
      vertLine: {{ color: '#22D3EE', width: 1, style: 2, labelBackgroundColor: '#22D3EE' }},
      horzLine: {{ color: '#22D3EE', width: 1, style: 2, labelBackgroundColor: '#22D3EE' }}
    }},
    rightPriceScale: {{ borderColor: '#1A2130' }},
    // Real bug found by the adversarial visual-review workflow: with no
    // rightOffset, the last real candle sits flush against the plot's
    // right edge, clipping both the last-price pill and the last x-axis
    // time label. A few bars of empty space fixes both.
    timeScale: {{ borderColor: '#1A2130', timeVisible: true, rightOffset: 5 }},
    width: container.clientWidth,
    height: 560,
  }});
  var series = chart.addCandlestickSeries({{
    upColor: '#10B981', downColor: '#EF4444', borderVisible: false,
    wickUpColor: '#10B981', wickDownColor: '#EF4444',
    priceFormat: {{ type: 'price', precision: 2, minMove: 0.05 }}
  }});
  var initial = {candles_json};
  series.setData(initial);
  var lastTime = initial.length ? initial[initial.length - 1].time : null;
  // Phase 2 Piece 11, Requirement D: a real in-flight guard -- a slow
  // real /api/candles response must not overlap with the next real
  // timer tick firing a second concurrent request.
  var pollInFlight = false;

  function poll() {{
    if (pollInFlight) return;
    pollInFlight = true;
    fetch('{CANDLES_API_PATH}').then(function(r) {{ return r.json(); }}).then(function(candles) {{
      pollInFlight = false;
      if (!candles.length) return;
      var last = candles[candles.length - 1];
      if (lastTime === null || last.time >= lastTime) {{
        // Real incremental update -- series.update() upserts the latest
        // bar (or appends a new one) without re-rendering the whole
        // series, per TradingView's own documented live-update pattern.
        series.update(last);
        lastTime = last.time;
      }}
    }}).catch(function() {{ pollInFlight = false; }});
  }}
  var chartIntervalId = setInterval(poll, {refresh_seconds * 1000});
  window.addEventListener('resize', function() {{ chart.applyOptions({{ width: container.clientWidth }}); }});
  window.addEventListener('pagehide', function() {{ clearInterval(chartIntervalId); }});
}})();

(function() {{
  // Command Center v3, Section 3 fallback: a real AJAX poll against
  // {LIVE_STATE_API_PATH} (see build_live_state_payload's own docstring
  // for why this was chosen over SSE/WebSocket) that patches only the
  // specific [data-live] DOM values that actually changed, in place --
  // never a full page reload for these fast-moving numbers. Never
  // fabricates: a missing/None value is left exactly as the server
  // rendered it (already an honest NO REAL DATA YET string).
  var KIND_BADGES = {kind_badges_json};
  var knownEventIds = {{}};
  document.querySelectorAll('[data-event-id]').forEach(function(el) {{ knownEventIds[el.getAttribute('data-event-id')] = true; }});

  function escapeHtml(s) {{
    return String(s).replace(/[&<>"']/g, function(c) {{
      return {{'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}}[c];
    }});
  }}

  // Section 15: a real numeric increase/decrease gets a brief, direction-
  // aware accent (green up, red down) instead of one generic neutral
  // flash -- triggers ONLY when the underlying real value actually
  // changed (patchText already short-circuits on equal text).
  function flash(el, direction) {{
    el.classList.remove('flash', 'flash-up', 'flash-down');
    void el.offsetWidth;
    el.classList.add(direction === 'up' ? 'flash-up' : direction === 'down' ? 'flash-down' : 'flash');
  }}

  function patchText(el, text, colorClass, direction) {{
    if (el.textContent === text) return;
    el.textContent = text;
    if (colorClass) {{
      el.classList.remove('profit', 'loss', 'no-data');
      el.classList.add(colorClass);
    }}
    flash(el, direction);
  }}

  function numericDirection(oldText, newValue) {{
    var oldValue = parseFloat(oldText);
    if (isNaN(oldValue) || isNaN(newValue) || oldValue === newValue) return null;
    return newValue > oldValue ? 'up' : 'down';
  }}

  // Phase 2 Piece 11: explicit freshness/connection state -- Requirement
  // E. Only the "health" tier (gate verdict, NIFTY LTP, market session,
  // regime) rides the real DASHBOARD_REFRESH_SECONDS-cached view and can
  // genuinely go stale -- see build_live_state_payload's own docstring.
  // The "fast" tier (P&L, position, events) is rebuilt fresh on every
  // real poll, so the SERVER can never report it as stale (see that
  // function's own docstring for why) -- but the connection to the
  // server itself can still genuinely fail, which is what
  // DISCONNECTED represents, tracked here from real poll outcomes,
  // never from whether the setInterval timer merely happens to be
  // running.
  var CONNECTION_STATE = {{ NO_DATA: 'no-data', LIVE: 'live', STALE: 'stale', DISCONNECTED: 'disconnected' }};
  var HEALTH_TIER_SELECTOR = '[data-live="nifty-ltp"], [data-live="nifty-ltp-compact"], [data-live="gate-verdict"], [data-live="gate-verdict-compact"]';
  var STALE_AFTER_SECONDS = {STALE_AFTER_SECONDS};
  var DISCONNECT_AFTER_SECONDS = {DISCONNECT_AFTER_SECONDS};
  // Seeded from the real, just-rendered server view -- the page itself
  // IS a real, fresh response, so the connection state starts from that
  // real evidence, never from an assumed/fabricated LIVE or a wrongly
  // pessimistic NO DATA before the first client poll has even run.
  var initialHealthComputedAt = {json.dumps(view.get("computed_at"))};
  var lastHealthComputedAt = initialHealthComputedAt ? new Date(initialHealthComputedAt).getTime() : null;
  var lastSuccessAt = Date.now();
  var backendHasNoSettings = false;
  var currentConnectionState = CONNECTION_STATE.LIVE;

  function computeConnectionState() {{
    if (backendHasNoSettings) return CONNECTION_STATE.NO_DATA;
    if (lastSuccessAt === null) return CONNECTION_STATE.DISCONNECTED;
    var secondsSinceSuccess = (Date.now() - lastSuccessAt) / 1000;
    if (secondsSinceSuccess > DISCONNECT_AFTER_SECONDS) return CONNECTION_STATE.DISCONNECTED;
    if (lastHealthComputedAt !== null && (Date.now() - lastHealthComputedAt) / 1000 > STALE_AFTER_SECONDS) {{
      return CONNECTION_STATE.STALE;
    }}
    return CONNECTION_STATE.LIVE;
  }}

  // Section 16 (this piece's own predecessor)'s STALE badge, generalized
  // into the fuller LIVE/STALE/DISCONNECTED/NO DATA state Requirement E
  // asks for -- id="stale-badge" kept unchanged (existing tests assert
  // its presence), its meaning widened rather than a second badge added.
  function applyConnectionState() {{
    currentConnectionState = computeConnectionState();
    document.body.setAttribute('data-connection-state', currentConnectionState);
    var dim = currentConnectionState === CONNECTION_STATE.STALE || currentConnectionState === CONNECTION_STATE.DISCONNECTED;
    document.querySelectorAll(HEALTH_TIER_SELECTOR).forEach(function(el) {{ el.classList.toggle('is-stale', dim); }});
    var badge = document.getElementById('stale-badge');
    if (!badge) return;
    if (currentConnectionState === CONNECTION_STATE.LIVE) {{
      badge.hidden = true;
      return;
    }}
    badge.hidden = false;
    badge.className = 'badge ' + (
      currentConnectionState === CONNECTION_STATE.DISCONNECTED ? 'badge-disconnected'
      : currentConnectionState === CONNECTION_STATE.NO_DATA ? 'badge-no-data'
      : 'badge-stale'
    );
    if (currentConnectionState === CONNECTION_STATE.DISCONNECTED) {{
      badge.textContent = 'DISCONNECTED';
    }} else if (currentConnectionState === CONNECTION_STATE.NO_DATA) {{
      badge.textContent = 'NO DATA';
    }} else {{
      var ageSeconds = lastHealthComputedAt !== null ? Math.floor((Date.now() - lastHealthComputedAt) / 1000) : null;
      badge.textContent = 'STALE' + (ageSeconds !== null ? ' · ' + ageSeconds + 's' : '');
    }}
  }}

  // The badge's own displayed age (and a DISCONNECTED transition) must
  // keep updating between polls (real elapsed time), not just at the
  // moment a poll happens to land -- a real 1s local tick, never a
  // fabricated countdown.
  setInterval(applyConnectionState, 1000);
  applyConnectionState();

  function prependEvents(events) {{
    var list = document.getElementById('live-event-list');
    if (!list || !events.length) return;
    var fresh = events.filter(function(e) {{ return e.event_id !== null && e.event_id !== undefined && !knownEventIds[e.event_id]; }});
    if (!fresh.length) return;
    var placeholder = list.querySelector('p.not-yet');
    if (placeholder) placeholder.remove();
    fresh.slice().reverse().forEach(function(e) {{
      knownEventIds[e.event_id] = true;
      var row = document.createElement('div');
      row.className = 'event-row event-row-live';
      row.setAttribute('data-kind', e.kind);
      row.setAttribute('data-event-id', String(e.event_id));
      row.innerHTML = (KIND_BADGES[e.kind] || KIND_BADGES.system)
        + '<span class="event-type">' + escapeHtml(e.event_type || '') + '</span>'
        + '<span class="event-time mono">' + escapeHtml(e.timestamp || '') + '</span>'
        + '<span class="event-agent">' + escapeHtml(e.agent || '') + '</span>';
      list.insertBefore(row, list.firstChild);
    }});
  }}

  // A real, static config value baked in at render time (never
  // recomputed client-side) -- the same real settings.max_daily_loss
  // Paper Trading's own risk-utilization bar already uses, so the
  // topbar's compact RISK figure can never silently drift from it.
  var MAX_DAILY_LOSS = {json.dumps(view["max_daily_loss"])};

  function signedText(value) {{ return (value >= 0 ? '+' : '') + value.toFixed(2); }}

  function patchMarketSession(sessionLabel) {{
    if (sessionLabel === null || sessionLabel === undefined) return;
    document.querySelectorAll('[data-live="market-session"], [data-live="market-session-compact"]').forEach(function(el) {{
      patchText(el, sessionLabel, null, null);
    }});
    var live = sessionLabel === 'MARKET OPEN';
    document.querySelectorAll('[data-live-dot="market-session"], [data-live-dot="market-session-compact"]').forEach(function(el) {{
      el.className = 'dot ' + (live ? 'dot-ok dot-live' : 'dot-unknown');
    }});
  }}

  // Requirement A/D/G-5: the last real health/fast timestamp this page
  // has actually APPLIED to the DOM -- a response reporting an older
  // real timestamp than what's already on screen is real, but stale
  // relative to what the viewer already sees, and must never overwrite
  // newer, already-applied real data (out-of-order response handling).
  var lastAppliedHealthComputedAt = lastHealthComputedAt;
  var lastAppliedFastComputedAt = null;

  // Requirement G-3/G-4: a payload with no `health_computed_at` at all
  // (the real `settings is None` server shape) is honestly NO DATA --
  // never silently ignored, never treated as a successful live update.
  function applyLiveState(state) {{
    if (!state || !state.health_computed_at) {{
      backendHasNoSettings = true;
      applyConnectionState();
      return;
    }}
    backendHasNoSettings = false;

    var healthComputedAtMs = new Date(state.health_computed_at).getTime();
    var applyHealthTier = lastAppliedHealthComputedAt === null || healthComputedAtMs >= lastAppliedHealthComputedAt;
    if (applyHealthTier) {{
      lastAppliedHealthComputedAt = healthComputedAtMs;
      lastHealthComputedAt = healthComputedAtMs;

      if (state.nifty_ltp !== null && state.nifty_ltp !== undefined) {{
        document.querySelectorAll('[data-live="nifty-ltp"], [data-live="nifty-ltp-compact"]').forEach(function(el) {{
          patchText(el, state.nifty_ltp.toFixed(2), null, numericDirection(el.textContent, state.nifty_ltp));
        }});
      }}
      document.querySelectorAll('[data-live="gate-verdict"], [data-live="gate-verdict-compact"]').forEach(function(el) {{
        patchText(el, state.gate_verdict, null, null);
      }});
      patchMarketSession(state.market_session);
    }}

    var fastComputedAtMs = state.fast_computed_at ? new Date(state.fast_computed_at).getTime() : healthComputedAtMs;
    var applyFastTier = lastAppliedFastComputedAt === null || fastComputedAtMs >= lastAppliedFastComputedAt;
    if (applyFastTier) {{
      lastAppliedFastComputedAt = fastComputedAtMs;

      document.querySelectorAll('[data-live="realized-pnl"]').forEach(function(el) {{
        patchText(el, signedText(state.realized_pnl_today), state.realized_pnl_today >= 0 ? 'profit' : 'loss',
          numericDirection(el.textContent, state.realized_pnl_today));
      }});
      document.querySelectorAll('[data-live="unrealized-pnl"]').forEach(function(el) {{
        if (!state.position_open) {{ patchText(el, 'NO OPEN POSITION', 'no-data', null); return; }}
        patchText(el, signedText(state.unrealized_pnl_today), state.unrealized_pnl_today >= 0 ? 'profit' : 'loss',
          numericDirection(el.textContent, state.unrealized_pnl_today));
      }});
      document.querySelectorAll('[data-live="total-pnl-compact"]').forEach(function(el) {{
        patchText(el, signedText(state.total_pnl_today), state.total_pnl_today >= 0 ? 'profit' : 'loss',
          numericDirection(el.textContent, state.total_pnl_today));
      }});
      document.querySelectorAll('[data-live="risk-pct-compact"]').forEach(function(el) {{
        if (!MAX_DAILY_LOSS) {{ patchText(el, 'NO REAL DATA YET', null, null); return; }}
        var pct = Math.min(100, Math.max(0, (-state.realized_pnl_today / MAX_DAILY_LOSS) * 100));
        patchText(el, Math.round(pct) + '%', null, numericDirection(el.textContent, pct));
      }});
      prependEvents(state.events || []);
    }}

    lastSuccessAt = Date.now();
    applyConnectionState();
  }}

  // Requirement D: a real in-flight guard -- the timer never fires a
  // second concurrent request while one is still outstanding, so a
  // slow real response can never overlap with the next real poll.
  var pollInFlight = false;

  function poll() {{
    if (pollInFlight) return;
    pollInFlight = true;
    fetch('{LIVE_STATE_API_PATH}').then(function(r) {{ return r.json(); }}).then(function(state) {{
      pollInFlight = false;
      applyLiveState(state);
    }}).catch(function() {{
      // Requirement D/G-4: a real fetch/network failure must never be
      // silently swallowed into looking like nothing happened -- it
      // degrades the connection state (and, once DISCONNECT_AFTER_
      // SECONDS of real elapsed time with no success passes, the
      // DISCONNECTED badge) rather than leaving stale data looking
      // current.
      pollInFlight = false;
      applyConnectionState();
    }});
  }}

  if (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches) {{
    document.documentElement.classList.add('reduced-motion');
  }}

  // Requirement D: pause polling while the tab is hidden (real, unread
  // responses serve no one and cost a real server-side DB read every
  // time) and resume -- with an immediate real poll, not a wait for the
  // next full interval -- when it becomes visible again; explicit
  // cleanup on pagehide so no timer keeps firing after real navigation
  // away from this page.
  var liveStateIntervalId = null;

  function startLiveStatePolling() {{
    if (liveStateIntervalId !== null) return;
    poll();
    liveStateIntervalId = setInterval(poll, {LIVE_POLL_SECONDS * 1000});
  }}

  function stopLiveStatePolling() {{
    if (liveStateIntervalId === null) return;
    clearInterval(liveStateIntervalId);
    liveStateIntervalId = null;
  }}

  document.addEventListener('visibilitychange', function() {{
    if (document.hidden) {{ stopLiveStatePolling(); }} else {{ startLiveStatePolling(); }}
  }});
  window.addEventListener('pagehide', stopLiveStatePolling);
  startLiveStatePolling();

  // Test-only hooks (Playwright-driven, tests/test_dashboard_browser.py)
  // -- never referenced by any real production code path. Lets a real
  // browser test call/inspect this real polling logic directly and
  // deterministically, instead of waiting on real setInterval timing
  // (which would make tests slow and flaky).
  window.__dashboardLiveState = {{
    poll: poll,
    applyLiveState: applyLiveState,
    getConnectionState: function() {{ return currentConnectionState; }},
    isPollInFlight: function() {{ return pollInFlight; }},
    stopPolling: stopLiveStatePolling,
    startPolling: startLiveStatePolling,
  }};
}})();

(function() {{
  // Real, minimal click-outside-to-close for the notifications
  // popover -- native <details> only closes on a second click on its
  // own <summary>, which isn't the usual dropdown UX. A click INSIDE
  // the <details> element (including its own summary) is left alone,
  // so the native open/close toggle on the icon itself keeps working
  // unchanged; only a click genuinely outside it closes it early.
  var popover = document.getElementById('notifications');
  if (!popover) return;
  document.addEventListener('click', function(e) {{
    if (popover.open && !popover.contains(e.target)) {{
      popover.open = false;
    }}
  }});
}})();
</script>
<script>
{analytics_js()}
</script>
</body>
</html>"""


def _make_handler(
    database: Database, settings: Settings | None = None, require_auth_for_loopback: bool = False
) -> type[BaseHTTPRequestHandler]:
    """A fresh handler class bound to `database`/`settings` via closure --
    avoids a module-level mutable global, and lets tests point a real
    server at an isolated real tmp_path database. `settings` is optional
    only so the pre-existing structural test
    (`_make_handler(database=None)`, which never issues a real request)
    keeps working unchanged -- any real server serving `/`/`/dashboard`/
    `/api/candles` is always constructed with a real `Settings` by its
    caller (`build_live_status_server`/`run_live_status_server_in_
    background`, both called with real settings from main.py).

    The dashboard's own real data (`build_dashboard_view`) is cached per
    handler-class instance and reused for `DASHBOARD_REFRESH_SECONDS`
    real seconds -- see that constant's own docstring for why: it is not
    an optimization, it exists so a browser polling this page every few
    seconds cannot cause a real repeated Kite API hit or repeated real
    Discord/Telegram probe sends."""

    cache_lock = threading.Lock()
    cache: dict[str, Any] = {"view": None, "built_at": 0.0}

    def _cached_dashboard_view() -> dict[str, Any]:
        import time

        with cache_lock:
            now = time.monotonic()
            if cache["view"] is None or (now - cache["built_at"]) >= DASHBOARD_REFRESH_SECONDS:
                cache["view"] = build_dashboard_view(settings, database)
                cache["built_at"] = now
            return cache["view"]

    # Phase 2 Piece 19: the analytics slow tier's own cache and context.
    # `cache["view"]` is read WITHOUT taking cache_lock and without ever
    # building it -- the analytics tier must never trigger (or wait on)
    # the health gate's live Kite / Discord / Telegram probes.
    from monitoring.dashboard_analytics import AnalyticsCache, AnalyticsContext, configured_secrets

    analytics_cache = AnalyticsCache()

    def _analytics_context() -> AnalyticsContext:
        now = datetime.now(IST)
        return AnalyticsContext(
            settings=settings,
            now=now,
            health_view=cache["view"],
            positions_provider=lambda: all_open_position_views(database),
            market_session=_market_session_label(settings, now),
            secrets=configured_secrets(settings),
        )

    class _LiveStatusHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            # Phase 2 Piece 20: one gate in front of EVERY route (pages,
            # every /api/*, static files) -- there is no path that skips it.
            if not self._authorize():
                return
            if self.path == LIVE_PATH:
                view = current_position_view(database)
                self._respond_html(render_page(view))
            elif self.path in DASHBOARD_PATHS:
                if settings is None:
                    self._respond_html("<h1>Dashboard unavailable</h1><p>no real Settings configured for this server.</p>")
                    return
                self._respond_html(render_dashboard(_cached_dashboard_view(), settings=settings))
            elif self.path == CANDLES_API_PATH:
                if settings is None:
                    self._respond_json([])
                    return
                self._respond_json(_cached_dashboard_view()["candles"])
            elif self.path == LIVE_STATE_API_PATH:
                if settings is None:
                    self._respond_json({})
                    return
                # Slow (health) tier first, fast tier second -- NOT an
                # arbitrary ordering choice: build_dashboard_view (inside
                # _cached_dashboard_view) always resolves the real
                # execution.position_persistence/agents circular import
                # by importing the gate's own agents-package dependency
                # first. Building the fast tier before this on a cold
                # process can hit that same import mid-initialization
                # from the other direction and raise ImportError -- see
                # this project's own real incident, not a hypothetical.
                health_view = _cached_dashboard_view()
                # Fast tier: a real, uncached DB read on every single
                # poll (see _build_pnl_position_events_view's own
                # docstring for why this one does NOT share the health
                # gate's DASHBOARD_REFRESH_SECONDS cache).
                fast_view = _build_pnl_position_events_view(settings, database, datetime.now(IST).date())
                self._respond_json(build_live_state_payload(health_view, fast_view))
            elif self.path.startswith(STATIC_FONTS_PREFIX):
                self._respond_static_font(self.path[len(STATIC_FONTS_PREFIX) :])
            elif self.path.startswith(ANALYTICS_API_PREFIX):
                self._respond_analytics()
            else:
                self.send_response(404)
                self.end_headers()

        def _respond_analytics(self) -> None:
            # Phase 2 Piece 19: the separate, read-only SLOW analytics
            # tier (monitoring/dashboard_analytics.py). Its own TTL cache;
            # never runs the System Health Gate -- it only reads the view
            # the health tier already cached (None => panels say UNKNOWN).
            # Adds nothing to the /api/live-state fast tier.
            from urllib.parse import urlsplit

            from monitoring.dashboard_analytics import handle_analytics_request

            if settings is None:
                self._respond_json({"error": "no_settings"}, status=503)
                return
            parts = urlsplit(self.path)
            status, body = handle_analytics_request(parts.path, parts.query, _analytics_context, analytics_cache)
            self._respond_json(body, status=status)

        def _authorize(self) -> bool:
            """Loopback clients (this machine) need no token. Any other
            client must present the session cookie, an `Authorization:
            Bearer` header, or `?token=` once (exchanged for an HttpOnly,
            SameSite=Strict cookie and redirected to a token-free URL).
            Comparisons are constant-time; nothing is echoed or logged."""
            if is_loopback_address(self.client_address[0]) and not require_auth_for_loopback:
                return True
            token = (getattr(settings, "dashboard_access_token", "") or "").strip()
            if not dashboard_token_valid(settings):
                self._deny(403, "dashboard access is restricted to this machine")
                return False
            session = _session_value(token)
            cookies = self.headers.get("Cookie", "") or ""
            for part in cookies.split(";"):
                name, _, value = part.strip().partition("=")
                if name == AUTH_COOKIE_NAME and hmac.compare_digest(value, session):
                    return True
            auth = self.headers.get("Authorization", "") or ""
            if auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].strip(), token):
                return True
            from urllib.parse import parse_qsl, urlencode, urlsplit

            parts = urlsplit(self.path)
            pairs = parse_qsl(parts.query, keep_blank_values=True)
            offered = [v for k, v in pairs if k == AUTH_QUERY_PARAM]
            if len(offered) == 1 and hmac.compare_digest(offered[0], token):
                rest = urlencode([(k, v) for k, v in pairs if k != AUTH_QUERY_PARAM])
                self.send_response(303)
                self.send_header("Location", parts.path + (f"?{rest}" if rest else ""))
                self.send_header(
                    "Set-Cookie", f"{AUTH_COOKIE_NAME}={session}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200"
                )
                self.send_header("Content-Length", "0")
                self._send_no_cache_headers()
                self.end_headers()
                return False
            self._deny(401, "authentication required")
            return False

        def _deny(self, status: int, message: str) -> None:
            body = json.dumps({"error": message}).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self._send_no_cache_headers()
            self.end_headers()
            self.wfile.write(body)

        def _respond_static_font(self, filename: str) -> None:
            # A real, deliberate allowlist -- never a raw path join --
            # so this GET-only route can never be tricked into reading
            # any other file on disk. Real, self-hosted WOFF2 binaries
            # (see monitoring/static/fonts/README.md); a real, long
            # cache lifetime is safe since each real filename is
            # version-pinned by its own weight, never overwritten.
            if filename not in STATIC_FONT_FILES:
                self.send_response(404)
                self.end_headers()
                return
            body = (STATIC_FONTS_DIR / filename).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "font/woff2")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=2592000, immutable")
            self.end_headers()
            self.wfile.write(body)

        def _respond_html(self, html: str) -> None:
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._send_no_cache_headers()
            self.end_headers()
            self.wfile.write(body)

        def _respond_json(self, data: Any, status: int = 200) -> None:
            body = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self._send_no_cache_headers()
            self.end_headers()
            self.wfile.write(body)

        def _send_no_cache_headers(self) -> None:
            # Phase 2 Piece 11: every dynamic route (/, /dashboard, /live,
            # /api/candles, /api/live-state) reflects real, changing
            # backend state -- a browser or intermediary proxy applying
            # its own heuristic caching to any of these could silently
            # serve an old response as if it were current, exactly the
            # staleness ambiguity this piece exists to remove. Deliberately
            # NOT applied to /static/fonts/... (its own long, immutable
            # Cache-Control above is correct and unrelated -- real,
            # version-pinned, content-addressed-by-filename binary assets).
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return _LiveStatusHandler


def build_live_status_server(
    database: Database,
    settings: Settings | None = None,
    port: int = DEFAULT_PORT,
    require_auth_for_loopback: bool = False,
) -> ThreadingHTTPServer:
    """Phase 2 Piece 20: binds `effective_bind_host(settings)` -- loopback
    (this machine only) by default; a LAN address only when explicitly
    configured WITH a valid DASHBOARD_ACCESS_TOKEN, in which case every
    non-loopback request must authenticate (see _authorize).
    `require_auth_for_loopback` exists only so tests can exercise the
    token gate over loopback; production never sets it."""
    host = effective_bind_host(settings)
    return ThreadingHTTPServer((host, port), _make_handler(database, settings, require_auth_for_loopback))


def run_live_status_server_in_background(
    database: Database, settings: Settings | None = None, port: int = DEFAULT_PORT
) -> tuple[threading.Thread, ThreadingHTTPServer]:
    server = build_live_status_server(database, settings, port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread, server
