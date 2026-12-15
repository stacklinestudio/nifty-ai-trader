"""Phase 2 Piece 19: read-only dashboard analytics -- the SLOW tier.

Serves `GET /api/analytics/<panel>` for the Command Center's analytics
sections. Everything here READS ALREADY-RECORDED results; nothing here
computes research, learning, reviews or regimes, and nothing here calls
an AI provider or the network:

- SQLite is opened read-only (`mode=ro`) for every request; no table is
  created, no row written, no schema or index changed.
- Every query is bounded (LIMIT / aggregate). `limit` is capped at
  MAX_LIMIT; date ranges at MAX_DATE_SPAN_DAYS.
- The System Health Gate is NEVER run here (it makes live Kite and
  Discord/Telegram probe calls). The health/risk panels only reuse the
  gate result the existing health tier already cached, or say UNKNOWN.
- Strategy status/eligibility come from the existing deterministic
  `strategy/registry.py` / `strategy/eligibility.py` / `strategy/
  selection.py` functions, fed by a bounded read-only store.
- Evidence classes are the backend's own Piece 16 constants, read from
  each record's stamp -- never inferred from content. Missing provenance
  is INSUFFICIENT_EVIDENCE ("PROVENANCE MISSING"), never production.

Each panel returns `{panel, meta, data, view}`. `meta` is the per-panel
freshness/provenance contract; `view` is a small, backend-authored view
model (banners, key/value blocks, tables, bars, untrusted text) that the
front end renders verbatim with textContent only -- the front end never
derives a class, a rate or an eligibility itself.

No authentication exists on this server (it binds the local network by
design). Responses therefore carry only allowlisted, size-bounded fields
and pass through `redact()`, which removes configured secret values and
common key/token shapes.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from config import IST, Settings
from data.calendar import HOLIDAY_LIST_VERIFIED_THROUGH, holiday_list_coverage_warning
from learning.calibration import MIN_INDEPENDENT_DAYS, MIN_INDEPENDENT_TRADES
from learning.evidence_provenance import (
    EVIDENCE_CLASS_FIELD,
    HISTORICAL_ARCHIVE_EVIDENCE,
    INSUFFICIENT_EVIDENCE,
    REAL_PRODUCTION_EVIDENCE,
    SIMULATED_EVIDENCE,
    TEST_FIXTURE_EVIDENCE,
    evidence_class_of,
)
from strategy.eligibility import evaluate_registry_eligibility
from strategy.registry import DEFAULT_REGISTRY, derive_strategy_status
from strategy.selection import select_strategy

ANALYTICS_PREFIX = "/api/analytics/"
PANELS = ("command", "trading", "strategy", "regime", "learning", "review", "research", "risk", "health", "history")

# Slow-tier cache: same order of magnitude as the existing health tier
# (DASHBOARD_REFRESH_SECONDS = 30). The browser polls at the same cadence.
ANALYTICS_TTL_SECONDS = 30
ANALYTICS_POLL_SECONDS = 30
# Client-side freshness thresholds (per panel): STALE once the panel's own
# server `as_of` is older than this; DISCONNECTED once no poll for that
# panel has succeeded for this long.
ANALYTICS_STALE_AFTER_SECONDS = ANALYTICS_TTL_SECONDS * 2 + ANALYTICS_POLL_SECONDS
ANALYTICS_DISCONNECT_AFTER_SECONDS = ANALYTICS_POLL_SECONDS * 3
CACHE_MAX_ENTRIES = 64

MAX_LIMIT = 100
DEFAULT_LIMIT = 25
MAX_OFFSET = 100_000
MAX_DATE_SPAN_DAYS = 93
DEFAULT_HISTORY_DAYS = 31
# Bounded scan for promotion evidence fed to the registry functions. If the
# store holds more than this, status is reported UNKNOWN (never a silently
# truncated answer).
PROMOTION_SCAN_BOUND = 5_000
PROPOSAL_SCAN_BOUND = 500
MAX_TEXT_CHARS = 600
MAX_CELL_CHARS = 200
MAX_LIST_ITEMS = 25

ALLOWED_PARAMS = {
    "trading": frozenset({"limit", "offset", "start", "end"}),
    "regime": frozenset({"limit", "start", "end"}),
    "history": frozenset({"start", "end"}),
}

# --- exact display strings (Piece 19 addendum 26.4; tested verbatim) ----
NO_CLOSED_TRADES = "NO CLOSED TRADES"
INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
NO_RESEARCH_DATA = "NO_RESEARCH_DATA"
NO_REVIEW_DATA = "NO_REVIEW_DATA"
REVIEW_UNAVAILABLE = "REVIEW_UNAVAILABLE"
SINGLE_MODEL_BANNER = "SINGLE-MODEL REVIEW — NOT INDEPENDENT CORROBORATION"
UNDERLYING_PROXY_BANNER = "UNDERLYING INDEX PROXY — NOT OPTION P&L"
ASSUMED = "ASSUMED"
UNAVAILABLE = "UNAVAILABLE"
UNKNOWN = "UNKNOWN"
NO_DATA = "NO_DATA"
UNCLASSIFIED = "UNCLASSIFIED"
PROVENANCE_MISSING = "PROVENANCE MISSING"
SIGNALS_NOT_TRADES = "signals, not trades"
OPERATIONAL_STATE = "OPERATIONAL_STATE"

# Panel status values (server side). Freshness LIVE/STALE/DISCONNECTED/
# NO_DATA is decided per panel in the browser from these plus poll outcomes.
STATUS_OK = "OK"
STATUS_NO_DATA = NO_DATA
STATUS_INSUFFICIENT = INSUFFICIENT_DATA
STATUS_UNKNOWN = UNKNOWN
STATUS_ERROR = "ERROR"

# Display label per backend evidence class. HISTORICAL_RESEARCH is only a
# display label for records the backend stamped HISTORICAL_ARCHIVE_EVIDENCE.
EVIDENCE_LABELS = {
    REAL_PRODUCTION_EVIDENCE: "REAL_PRODUCTION (paper-executed on live data; not real money)",
    HISTORICAL_ARCHIVE_EVIDENCE: "HISTORICAL_RESEARCH (HISTORICAL_ARCHIVE_EVIDENCE)",
    SIMULATED_EVIDENCE: "SIMULATED",
    TEST_FIXTURE_EVIDENCE: "TEST_FIXTURE",
    INSUFFICIENT_EVIDENCE: f"INSUFFICIENT_EVIDENCE — {PROVENANCE_MISSING}",
    OPERATIONAL_STATE: "OPERATIONAL STATE — not performance evidence",
}

# Regimes intelligence/market_regime.classify() can emit, and the enum
# members it never emits (Piece 18 audit). Kept equal to research/
# strategy_research.py's constants by a test -- not imported, because this
# module must not import the research runner.
PRODUCED_REGIMES = ("TREND_UP", "TREND_DOWN", "GAP_UP", "GAP_DOWN", "HIGH_VOLATILITY", "UNCERTAIN")
UNSUPPORTED_REGIMES = {
    "RANGE": "Regime enum member never produced by intelligence/market_regime.classify()",
    "LOW_VOLATILITY": "Regime enum member never produced by intelligence/market_regime.classify()",
}

# Recorded memory types this module reads (written by the Piece 16/17/18
# `--record` commands and the live loop). Literal strings so this module
# never imports those runners; a test pins them to the runners' constants.
MT_TRADE = "trade"
MT_EXPERIMENT = "experiment"
MT_PROMOTION_EVALUATION = "promotion_evaluation"
MT_PROPOSAL = "improvement_proposal"
MT_LEARNING_REPORT = "learning_analysis_report"
MT_REVIEW_ASSESSMENT = "multi_review_assessment"
MT_REVIEW_REPORT = "multi_review_disagreement_report"
MT_REVIEW_SUPERVISOR = "multi_review_supervisor_report"
MT_RESEARCH_REPORT = "strategy_research_report"
MT_HOLDOUT_ACCESS = "strategy_research_holdout_access"

# disagreement_engine independence labels (pinned by a test).
INDEPENDENT = "INDEPENDENT"
ROLE_DIFFERENTIATED_SINGLE_MODEL_REVIEW = "ROLE_DIFFERENTIATED_SINGLE_MODEL_REVIEW"

COST_SCENARIOS = ("BASE_CASE", "MODERATE_SLIPPAGE", "HIGH_SLIPPAGE", "STRESS_CASE")


class QueryError(ValueError):
    """A rejected query string. Its message is fixed text -- never echoes input."""


class UnknownPanel(KeyError):
    pass


# --------------------------------------------------------------- redaction

_SECRET_FIELD_HINTS = ("key", "token", "secret", "webhook", "password")
_SECRET_PATTERNS = (
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{12,}"),
    re.compile(r"https?://(?:[a-z0-9.-]*\.)?discord(?:app)?\.com/api/webhooks/\S+", re.IGNORECASE),
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_\-]{30,}\b"),  # telegram bot token shape
    re.compile(r"(?i)(api[_-]?key|access[_-]?token|secret)\s*[=:]\s*\S+"),
)
REDACTED = "[REDACTED]"


def configured_secrets(settings: Settings | None) -> tuple[str, ...]:
    """Every non-trivial configured credential value (names only matched
    by hint; values never logged or returned)."""
    if settings is None:
        return ()
    values = []
    for name in vars(settings) if hasattr(settings, "__dict__") else ():
        if any(h in name.lower() for h in _SECRET_FIELD_HINTS):
            value = getattr(settings, name, "")
            if isinstance(value, str) and len(value.strip()) >= 8:
                values.append(value.strip())
    for name in getattr(type(settings), "__dataclass_fields__", {}):
        if any(h in name.lower() for h in _SECRET_FIELD_HINTS):
            value = getattr(settings, name, "")
            if isinstance(value, str) and len(value.strip()) >= 8 and value.strip() not in values:
                values.append(value.strip())
    return tuple(sorted(values, key=len, reverse=True))


def redact_text(text: str, secrets: tuple[str, ...] = ()) -> str:
    for secret in secrets:
        text = text.replace(secret, REDACTED)
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


def scrub(obj: Any, secrets: tuple[str, ...] = ()) -> Any:
    """Recursively redacts every string (keys included) WITHOUT clipping --
    applied at the read layer so no later truncation can cut a secret into
    a fragment that no longer matches."""
    if isinstance(obj, str):
        return redact_text(obj, secrets)
    if isinstance(obj, dict):
        return {redact_text(str(k), secrets): scrub(v, secrets) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [scrub(v, secrets) for v in obj]
    return obj


def redact(obj: Any, secrets: tuple[str, ...] = ()) -> Any:
    """Final output pass: redacts (keys included) and bounds every string."""
    if isinstance(obj, str):
        return _clip(redact_text(obj, secrets), MAX_TEXT_CHARS)
    if isinstance(obj, dict):
        return {_clip(redact_text(str(k), secrets), MAX_TEXT_CHARS): redact(v, secrets) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact(v, secrets) for v in obj]
    if isinstance(obj, float) and math.isnan(obj):  # NaN is not valid JSON
        return None
    return obj


def _clip(text: Any, limit: int = MAX_CELL_CHARS) -> str:
    s = "" if text is None else str(text)
    return s if len(s) <= limit else s[: limit - 1] + "…"


# ---------------------------------------------------------------- queries


def parse_query(panel: str, query: str) -> dict[str, Any]:
    """Whitelisted, bounded query parameters. Raises QueryError (fixed
    message, no echo of input) on anything unexpected."""
    if panel not in PANELS:
        raise UnknownPanel(panel)
    allowed = ALLOWED_PARAMS.get(panel, frozenset())
    try:
        pairs = parse_qsl(query or "", keep_blank_values=True, strict_parsing=bool(query), max_num_fields=8)
    except ValueError as exc:
        raise QueryError("malformed query string") from exc
    seen: dict[str, str] = {}
    for key, value in pairs:
        if key not in allowed:
            raise QueryError("unknown query parameter")
        if key in seen:
            raise QueryError("repeated query parameter")
        seen[key] = value
    out: dict[str, Any] = {}
    if "limit" in seen:
        out["limit"] = _bounded_int(seen["limit"], 1, MAX_LIMIT, "limit")
    if "offset" in seen:
        out["offset"] = _bounded_int(seen["offset"], 0, MAX_OFFSET, "offset")
    start = _iso_date(seen["start"], "start") if "start" in seen else None
    end = _iso_date(seen["end"], "end") if "end" in seen else None
    if start and end:
        if start > end:
            raise QueryError("start must not be after end")
        if (end - start).days + 1 > MAX_DATE_SPAN_DAYS:
            raise QueryError(f"date range exceeds {MAX_DATE_SPAN_DAYS} days")
    if start:
        out["start"] = start
    if end:
        out["end"] = end
    return out


def _bounded_int(raw: str, lo: int, hi: int, name: str) -> int:
    if not re.fullmatch(r"\d{1,7}", raw or ""):
        raise QueryError(f"{name} must be a non-negative integer")
    value = int(raw)
    if not lo <= value <= hi:
        raise QueryError(f"{name} must be between {lo} and {hi}")
    return value


def _iso_date(raw: str, name: str) -> date:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw or ""):
        raise QueryError(f"{name} must be YYYY-MM-DD")
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise QueryError(f"{name} must be a valid date") from exc


# ------------------------------------------------------------ read-only DB


class DataUnavailable(RuntimeError):
    """The database itself cannot be read; the reason is fixed text."""


class _ReadOnlyDB:
    """One read-only connection per panel build; every helper is bounded."""

    def __init__(self, path: Path, secrets: tuple[str, ...] = ()) -> None:
        self.path = Path(path)
        self._secrets = secrets
        self._conn: sqlite3.Connection | None = None
        self._tables: set[str] | None = None

    def __enter__(self) -> _ReadOnlyDB:  # noqa: PYI034 - py3.10 has no typing.Self
        if not self.path.exists():
            raise DataUnavailable("database file not found")
        try:
            self._conn = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True, timeout=2.0)
            self._tables = {r[0] for r in self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        except sqlite3.Error as exc:
            raise DataUnavailable("database could not be opened read-only") from exc
        return self

    def __exit__(self, *exc: object) -> None:
        if self._conn is not None:
            self._conn.close()

    def has(self, table: str) -> bool:
        return table in (self._tables or set())

    def _clean(self, row: tuple[Any, ...] | None) -> tuple[Any, ...] | None:
        """Redacts plain text columns. JSON columns (text starting with '{'
        or '[') are left intact here and scrubbed after parsing by json()."""
        if row is None:
            return None
        return tuple(redact_text(v, self._secrets) if isinstance(v, str) and v[:1] not in ("{", "[") else v
                     for v in row)

    def json(self, text: Any) -> dict[str, Any]:
        return scrub(_json(text), self._secrets)

    def rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        assert self._conn is not None
        return [self._clean(r) for r in self._conn.execute(sql, params).fetchall()]

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> tuple[Any, ...] | None:
        assert self._conn is not None
        return self._clean(self._conn.execute(sql, params).fetchone())

    # learning_memory -------------------------------------------------
    def memory(self, memory_type: str, limit: int) -> list[dict[str, Any]]:
        if not self.has("learning_memory"):
            return []
        out = []
        assert self._conn is not None
        # Raw read, then parse, then scrub the parsed structure -- redacting
        # the JSON text first could break its quoting and drop the record.
        for mid, ts, mtype, payload in self._conn.execute(
            "SELECT memory_id,timestamp,memory_type,payload FROM learning_memory WHERE memory_type=? "
            "ORDER BY timestamp DESC LIMIT ?",
            (memory_type, int(limit)),
        ).fetchall():
            try:
                parsed = scrub(json.loads(payload), self._secrets)
            except (TypeError, ValueError):
                parsed = {}
            out.append({"memory_id": mid, "timestamp": ts, "memory_type": mtype,
                        "payload": parsed if isinstance(parsed, dict) else {}})
        return out

    def memory_count(self, memory_type: str) -> int:
        if not self.has("learning_memory"):
            return 0
        return int(self.one("SELECT COUNT(*) FROM learning_memory WHERE memory_type=?", (memory_type,))[0])

    def count(self, table: str, where: str = "", params: tuple[Any, ...] = ()) -> int | None:
        if not self.has(table):
            return None
        return int(self.one(f"SELECT COUNT(*) FROM {table} {where}", params)[0])


class BoundedMemoryReader:
    """Duck-typed `MemoryStore.recent()` for the strategy registry/
    eligibility/selection functions: one bounded query per memory type,
    shared by every call (no N+1), read-only. `exact` is False when the
    store holds more rows than the bound -- callers must then report
    UNKNOWN instead of a possibly truncated status."""

    def __init__(self, db: _ReadOnlyDB, bound: int | None = None) -> None:
        self._db = db
        self._bound = PROMOTION_SCAN_BOUND if bound is None else bound
        self._cache: dict[str, list[dict[str, Any]]] = {}
        self.exact = True

    def recent(self, memory_type: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        key = memory_type or ""
        if key not in self._cache:
            if not memory_type:
                raise ValueError("unscoped memory scans are not served by the dashboard")
            if self._db.memory_count(memory_type) > self._bound:
                self.exact = False
            self._cache[key] = self._db.memory(memory_type, self._bound)
        return self._cache[key][: min(int(limit), self._bound)]


# ------------------------------------------------------------- view model


def _meta(
    status: str,
    now: datetime,
    *,
    reason: str | None = None,
    evidence_class: str | None = None,
    source_id: str | None = None,
    snapshot_id: str | None = None,
    data_as_of: str | None = None,
    limitations: list[str] | None = None,
) -> dict[str, Any]:
    cls = evidence_class or INSUFFICIENT_EVIDENCE
    return {
        "status": status,
        "as_of": now.isoformat(timespec="seconds"),
        "data_as_of": data_as_of,
        "reason": reason,
        "evidence_class": cls,
        "evidence_label": EVIDENCE_LABELS.get(cls, EVIDENCE_LABELS[INSUFFICIENT_EVIDENCE]),
        "source_id": source_id,
        "snapshot_id": snapshot_id,
        "limitations": list(limitations or []),
    }


def _kv(title: str, items: list[tuple[str, Any]] | list[tuple[str, Any, str]]) -> dict[str, Any]:
    out = []
    for item in items:
        label, value = item[0], item[1]
        tone = item[2] if len(item) > 2 else None
        out.append({"label": label, "value": _fmt(value), "tone": tone})
    return {"type": "kv", "title": title, "items": out}


def _table(title: str, columns: list[str], rows: list[list[Any]], empty: str, *,
           page: dict[str, Any] | None = None, note: str | None = None) -> dict[str, Any]:
    return {"type": "table", "title": title, "columns": columns,
            "rows": [[_clip(_fmt(c)) for c in r] for r in rows], "empty": empty, "page": page, "note": note}


def _bars(title: str, metric: str, evidence_label: str, counts: list[tuple[str, int]], empty: str) -> dict[str, Any]:
    total = sum(c for _, c in counts)
    return {"type": "bars", "title": title, "metric": metric, "evidence_label": evidence_label, "empty": empty,
            "total": total,
            "items": [{"label": str(k), "count": int(c), "share": f"{(c / total * 100):.1f}%" if total else "—"}
                      for k, c in counts]}


def _text(title: str, label: str, text: Any) -> dict[str, Any]:
    return {"type": "text", "title": title, "label": label, "text": _clip(text, MAX_TEXT_CHARS)}


def _list(title: str, items: list[Any], empty: str) -> dict[str, Any]:
    return {"type": "list", "title": title, "items": [_clip(i, MAX_TEXT_CHARS) for i in items[:MAX_LIST_ITEMS]],
            "empty": empty}


def _banner(tone: str, text: str) -> dict[str, Any]:
    return {"tone": tone, "text": text}


def _fmt(value: Any) -> str:
    """One number/None formatting rule for every panel. None is never
    rendered as 0 -- it is UNAVAILABLE unless the caller supplied text."""
    if value is None:
        return UNAVAILABLE
    if isinstance(value, bool):
        return "YES" if value else "NO"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        if math.isnan(value):
            return UNAVAILABLE
        return f"{value:,.2f}"
    return str(value)


def _signed(value: float | None) -> str:
    return UNAVAILABLE if value is None else f"{value:+,.2f}"


# ---------------------------------------------------------------- context


@dataclass
class AnalyticsContext:
    settings: Settings
    now: datetime
    # The existing health tier's cached view (or None if it was never
    # built). Read, never triggered -- the gate is not run from here.
    health_view: dict[str, Any] | None = None
    # Injected by the server: returns the existing open-position views
    # (monitoring.live_status_server.all_open_position_views). Kept as an
    # injection so this module imports nothing from execution/.
    positions_provider: Callable[[], list[dict[str, Any]]] | None = None
    market_session: str | None = None
    secrets: tuple[str, ...] = field(default_factory=tuple)

    @property
    def today(self) -> date:
        return self.now.astimezone(IST).date()


def _gate(ctx: AnalyticsContext) -> Any:
    return (ctx.health_view or {}).get("gate")


def _gate_check(ctx: AnalyticsContext, name: str) -> Any:
    gate = _gate(ctx)
    for check in getattr(gate, "checks", ()) or ():
        if check.name == name:
            return check
    return None


def _check_text(check: Any) -> str:
    if check is None:
        return f"{UNKNOWN} — health tier has not computed this check yet"
    return f"{check.status} — {_clip(check.detail, 160)}"


def _session_short(label: str | None) -> str:
    if not label:
        return UNKNOWN
    return {"MARKET OPEN": "OPEN", "MARKET CLOSED": "CLOSED"}.get(label, label.replace("MARKET SESSION: ", ""))


def _day_bounds(day: date) -> tuple[str, str]:
    return day.isoformat(), (day + timedelta(days=1)).isoformat()


def _range_bounds(start: date | None, end: date | None) -> tuple[str, str] | None:
    if start is None and end is None:
        return None
    lo = start.isoformat() if start else "0000-01-01"
    hi = (end + timedelta(days=1)).isoformat() if end else "9999-12-31"
    return lo, hi


def _json(payload: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(payload) if isinstance(payload, str) else payload
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _latest_ledger(db: _ReadOnlyDB) -> dict[str, Any] | None:
    if not db.has("decision_ledger"):
        return None
    row = db.one("SELECT timestamp, payload FROM decision_ledger ORDER BY timestamp DESC LIMIT 1")
    if row is None:
        return None
    payload = db.json(row[1])
    return {"timestamp": row[0], "regime": payload.get("regime"),
            "winning_setup_type": payload.get("winning_setup_type"),
            "winning_direction": payload.get("winning_direction"),
            "candidate_id": payload.get("candidate_id")}


def _max_ts(db: _ReadOnlyDB, table: str, column: str = "timestamp") -> str | None:
    if not db.has(table):
        return None
    row = db.one(f"SELECT MAX({column}) FROM {table}")
    return row[0] if row else None


def _session_state_today(db: _ReadOnlyDB, today: date) -> dict[str, Any] | None:
    if not db.has("daily_metrics"):
        return None
    row = db.one("SELECT payload FROM daily_metrics WHERE date = ?", (today.isoformat(),))
    return db.json(row[0]) if row else None


def _positions(ctx: AnalyticsContext) -> tuple[list[dict[str, Any]] | None, str | None]:
    if ctx.positions_provider is None:
        return None, "open-position reader not connected"
    try:
        return [p for p in ctx.positions_provider() if not p.get("is_demo")], None
    except Exception as exc:  # noqa: BLE001 - shown as UNAVAILABLE with the error type only
        return None, f"open-position read failed ({type(exc).__name__})"


def _latest_research(db: _ReadOnlyDB) -> dict[str, Any] | None:
    rows = db.memory(MT_RESEARCH_REPORT, 1)
    return rows[0] if rows else None


def _current_regime(db: _ReadOnlyDB) -> tuple[str | None, str | None]:
    ledger = _latest_ledger(db)
    if ledger is None:
        return None, None
    return ledger.get("regime"), ledger.get("timestamp")


def _score_headroom(ctx: AnalyticsContext, db: _ReadOnlyDB) -> dict[str, Any]:
    threshold = float(ctx.settings.signal_threshold)
    if not db.has("signals"):
        return {"available": False, "threshold": threshold}
    count, max_conf, cleared = db.one(
        "SELECT COUNT(*), MAX(confidence), SUM(CASE WHEN confidence >= ? THEN 1 ELSE 0 END) FROM signals",
        (threshold,),
    )
    return {"available": bool(count), "threshold": threshold, "signals": int(count or 0),
            "max_confidence": float(max_conf) if max_conf is not None else None,
            "signals_at_or_above_threshold": int(cleared or 0)}


def _headroom_kv(h: dict[str, Any]) -> dict[str, Any]:
    if not h.get("available"):
        return _kv(f"Score headroom ({SIGNALS_NOT_TRADES})",
                   [("Highest recorded signal confidence", "NO RECORDED SIGNALS"),
                    ("Configured threshold", h["threshold"])])
    gap = max(0.0, h["threshold"] - h["max_confidence"]) if h["max_confidence"] is not None else None
    return _kv(f"Score headroom ({SIGNALS_NOT_TRADES})", [
        ("Highest recorded signal confidence", h["max_confidence"]),
        ("Configured threshold", h["threshold"]),
        ("Points below threshold (highest signal)", gap),
        ("Signals at or above threshold", h["signals_at_or_above_threshold"]),
        ("Signals recorded (all time)", h["signals"]),
    ])


# ------------------------------------------------------------------ panels


def _holiday_list_row(today: date) -> tuple:
    warning = holiday_list_coverage_warning(today)
    if warning:
        return ("NSE holiday list", f"EXPIRED — {warning}", "danger")
    return ("NSE holiday list", f"verified through {HOLIDAY_LIST_VERIFIED_THROUGH.isoformat()}")


def build_command_panel(ctx: AnalyticsContext, db: _ReadOnlyDB, params: dict[str, Any]) -> dict[str, Any]:
    s = ctx.settings
    gate = _gate(ctx)
    lo, hi = _day_bounds(ctx.today)
    signals_today = db.count("signals", "WHERE timestamp >= ? AND timestamp < ?", (lo, hi))
    closed_today_records = canonical_trades(db, (lo, hi))
    closed_today = len(closed_today_records)
    regime, regime_ts = _current_regime(db)
    ledger = _latest_ledger(db)
    positions, pos_reason = _positions(ctx)
    session = _session_state_today(db, ctx.today)
    errors = _recent_events(db, ("SYSTEM_ERROR",), 5)
    latest = {
        "signal": _max_ts(db, "signals"),
        "decision_ledger": _max_ts(db, "decision_ledger"),
        "audit_event": _max_ts(db, "audit_events"),
        "trade_closed": (canonical_trades(db) or [{}])[0].get("recorded_at"),
    }
    store = BoundedMemoryReader(db)
    if regime:
        results = evaluate_registry_eligibility(store, DEFAULT_REGISTRY, regime, ctx.now)
        selection = select_strategy(store, regime, results, ctx.now)
        active = selection.selected_strategy_id or selection.reason
        if not store.exact:
            active = f"{UNKNOWN} — promotion evidence exceeds the dashboard's bounded scan"
    else:
        active = f"{UNKNOWN} — no recorded regime"
    unrealized = None
    if positions is not None:
        unrealized = sum(float(p.get("unrealized_pnl") or 0.0) for p in positions) if positions else None
    headroom = _score_headroom(ctx, db)

    blocks = [
        _kv("Application", [
            ("Dashboard server", "RUNNING (this response)"),
            ("Trading mode", f"{s.trading_mode.upper()} TRADING"),
            ("Live trading enabled", "NO — disabled" if not s.live_trading_enabled else "YES", None if not s.live_trading_enabled else "danger"),
            ("Kill switch", "ON" if s.kill_switch else "OFF"),
            # Shown as OPEN/CLOSED: the header already carries the full label, and
            # existing browser tests locate that header text by its exact wording.
            ("Market session", _session_short(ctx.market_session)),
            ("System Health Gate", getattr(gate, "verdict", None) or f"{UNKNOWN} — health tier not computed yet"),
            ("Market connection (Kite)", _check_text(_gate_check(ctx, "kite_connection"))),
            # Piece 22: read-only visibility of the sealed research date and of
            # whether the NSE holiday list still covers today.
            ("Research sealed from", s.research_sealed_from or "NOT SET"),
            _holiday_list_row(ctx.today),
        ]),
        _kv("Market & strategy", [
            ("Current regime (latest decision-ledger entry)", regime or NO_DATA),
            ("Regime recorded at", regime_ts or NO_DATA),
            ("Registry-selected strategy for this regime", active),
            ("Latest recorded winning setup (decision ledger; not an authorisation)",
             (ledger or {}).get("winning_setup_type") or NO_DATA),
        ]),
        _kv("Today", [
            ("Signals recorded today", signals_today if signals_today is not None else UNAVAILABLE),
            ("Closed trades today (canonical outcome records)", closed_today),
            *[(f"  of which {EVIDENCE_LABELS.get(k, k)}", v) for k, v in
              sorted(Counter(t["evidence_class"] for t in closed_today_records).items())],
            ("Open positions", len(positions) if positions is not None else f"{UNAVAILABLE} — {pos_reason}"),
            ("Realised P&L today (session state)",
             _signed(session.get("realized_pnl")) if session else f"{UNAVAILABLE} — no session state recorded today"),
            ("Unrealised P&L", _signed(unrealized) if unrealized is not None else "NO OPEN POSITION"
             if positions == [] else UNAVAILABLE),
            ("Trades used today (session state)",
             f"{session.get('trades')} of {s.max_trades_per_day}" if session else f"{UNAVAILABLE} — no session state recorded today"),
            ("Daily loss limit", s.max_daily_loss),
        ]),
        _kv("Data freshness (latest recorded timestamps)", [
            ("Latest signal", latest["signal"] or NO_DATA),
            ("Latest decision-ledger entry", latest["decision_ledger"] or NO_DATA),
            ("Latest audit event", latest["audit_event"] or NO_DATA),
            ("Latest closed trade (canonical outcome)", latest["trade_closed"] or NO_DATA),
        ]),
        _headroom_kv(headroom),
        _table("Latest operational errors (SYSTEM_ERROR events)", ["Time", "Agent", "Summary"],
               [[e["timestamp"], e["agent"], e["summary"]] for e in errors], "NO RECORDED SYSTEM_ERROR EVENTS"),
    ]
    data_as_of = max((t for t in latest.values() if t), default=None)
    return {
        "meta": _meta(STATUS_OK, ctx.now, evidence_class=OPERATIONAL_STATE, data_as_of=data_as_of,
                      limitations=["Command panel shows operational state, not performance evidence.",
                                   ("Health and market connection reuse the health tier's cached gate; "
                                    "the gate is never run by the analytics tier.")]),
        "data": {"trading_mode": s.trading_mode, "live_trading_enabled": bool(s.live_trading_enabled),
                 "market_session": ctx.market_session, "gate_verdict": getattr(gate, "verdict", None),
                 "regime": regime, "signals_today": signals_today, "closed_trades_today": closed_today,
                 "open_positions": len(positions) if positions is not None else None,
                 "score_headroom": headroom, "latest": latest},
        "view": {"banners": _draft_banner(ctx, store), "blocks": blocks},
    }


def _draft_banner(ctx: AnalyticsContext, store: BoundedMemoryReader) -> list[dict[str, Any]]:
    """Phase 2 Piece 21: the paper-research label, read through the registry."""
    from strategy.registry import paper_research_banner

    text = paper_research_banner(store, ctx.now, ctx.settings.trading_mode)
    return [_banner("warn", f"{text} — paper results are research evidence only; nothing here is live-eligible")] \
        if text else []


def _recent_events(db: _ReadOnlyDB, types: tuple[str, ...], limit: int) -> list[dict[str, Any]]:
    if not db.has("audit_events"):
        return []
    marks = ",".join("?" for _ in types)
    out = []
    for ts, agent, etype, output in db.rows(
        f"SELECT timestamp, agent, event_type, output_summary FROM audit_events WHERE event_type IN ({marks}) "
        "ORDER BY timestamp DESC LIMIT ?", (*types, int(limit))):
        summary = db.json(output)
        text = summary.get("reasons") or summary.get("error") or summary.get("reason") or summary
        out.append({"timestamp": ts, "agent": agent, "event_type": etype,
                    "summary": _clip(json.dumps(text, default=str) if not isinstance(text, str) else text, 160)})
    return out


# One exit event per close (agents/orchestrator.py::_EXIT_REASON_TO_EVENT).
# TRADE_COMPLETED is emitted by the post-trade review of the SAME close, so it
# is shown on its own row and never added to the close count.
_EXIT_EVENTS = ("TAKE_PROFIT", "STOP_LOSS", "THESIS_INVALIDATED", "FORCED_EXIT")
_LIFECYCLE = (
    (("SIGNAL_CREATED",), "Signal created (event)"),
    (("RISK_REJECTED",), "Rejected by risk/validation (event)"),
    (("RISK_APPROVED",), "Approved by risk (event)"),
    (("PAPER_ORDER_SENT",), "Order submitted (paper)"),
    (("PAPER_FILL",), "Order filled / position opened (paper)"),
    (_EXIT_EVENTS, "Position closed (exit events)"),
    (("TRADE_COMPLETED",), "Post-trade review recorded (event)"),
)
# Canonical closed-trade outcomes: the "trade" MemoryStore records written
# at close (learning/trade_outcome.py). Phase 2 Piece 20: the legacy
# `trades` SQL table is NOT written by the live path (learning/
# trade_outcome.py documents it as dead), so it is never used as the source
# of closed trades here.
CANONICAL_TRADE_SCAN = 500


def canonical_trades(db: _ReadOnlyDB, bounds: tuple[str, str] | None = None) -> list[dict[str, Any]]:
    """Bounded read of canonical outcome records, newest first. `bounds`
    filters on the record's own timestamp (the close time)."""
    out = []
    for r in db.memory(MT_TRADE, CANONICAL_TRADE_SCAN):
        if bounds and not (bounds[0] <= r["timestamp"] < bounds[1]):
            continue
        p = r["payload"]
        out.append({
            "recorded_at": r["timestamp"], "evidence_class": evidence_class_of(p),
            "setup_type": p.get("setup_type"), "direction": p.get("direction"),
            "entry_price": p.get("entry_price"), "exit_price": p.get("exit_price"),
            "quantity": p.get("quantity"), "realized_pnl": p.get("realized_pnl", p.get("pnl")),
            "total_costs": p.get("total_costs"), "exit_reason": p.get("exit_reason"),
            "entry_timestamp": p.get("entry_timestamp"), "exit_timestamp": p.get("exit_timestamp"),
            "entry_order_id": p.get("entry_order_id"), "exit_order_id": p.get("exit_order_id"),
        })
    return out


def _pnl_by_class(trades: list[dict[str, Any]]) -> list[tuple[str, Any]]:
    """Per evidence class, never pooled: count + summed realized P&L."""
    rows: list[tuple[str, Any]] = []
    for cls in sorted({t["evidence_class"] for t in trades}):
        members = [t for t in trades if t["evidence_class"] == cls]
        pnls = [t["realized_pnl"] for t in members if isinstance(t["realized_pnl"], (int, float))]
        label = EVIDENCE_LABELS.get(cls, cls)
        rows.append((f"Closed trades — {label}", len(members)))
        rows.append((f"Realised net P&L — {label}", _signed(sum(pnls)) if pnls else UNAVAILABLE))
    return rows


def build_trading_panel(ctx: AnalyticsContext, db: _ReadOnlyDB, params: dict[str, Any]) -> dict[str, Any]:
    limit = params.get("limit", DEFAULT_LIMIT)
    offset = params.get("offset", 0)
    bounds = _range_bounds(params.get("start"), params.get("end"))
    where, args = ("WHERE timestamp >= ? AND timestamp < ?", bounds) if bounds else ("", ())

    signals_total = db.count("signals", where, args) or 0
    signal_rows = []
    if db.has("signals"):
        for ts, direction, conf, payload in db.rows(
            f"SELECT timestamp, direction, confidence, payload FROM signals {where} "
            "ORDER BY timestamp DESC LIMIT ? OFFSET ?", (*args, limit, offset)):
            features = db.json(payload).get("features") or {}
            cleared = features.get("cleared_threshold")
            signal_rows.append([
                ts, direction, conf, features.get("setup_type") or UNAVAILABLE, features.get("regime") or UNAVAILABLE,
                "cleared threshold (signal only)" if cleared is True else "below threshold — no trade"
                if cleared is False else UNAVAILABLE,
            ])
    next_offset = offset + limit if offset + limit < signals_total else None
    page = {"limit": limit, "offset": offset, "total": signals_total, "next_offset": next_offset,
            "prev_offset": max(0, offset - limit) if offset > 0 else None}

    lifecycle, order_rows = [], []
    if db.has("audit_events"):
        types = tuple(t for group, _ in _LIFECYCLE for t in group)
        marks = ",".join("?" for _ in types)
        range_sql = "AND timestamp >= ? AND timestamp < ? " if bounds else ""
        counts = dict(db.rows(
            f"SELECT event_type, COUNT(*) FROM audit_events WHERE event_type IN ({marks}) {range_sql}"
            "GROUP BY event_type", (*types, *(bounds or ()))))
        lifecycle = [[label, sum(counts.get(t, 0) for t in group), "audit_events." + "/".join(group)]
                     for group, label in _LIFECYCLE]
        order_types = ("PAPER_ORDER_SENT", "PAPER_FILL", *_EXIT_EVENTS)
        omarks = ",".join("?" for _ in order_types)
        for ts, etype, output in db.rows(
            f"SELECT timestamp, event_type, output_summary FROM audit_events WHERE event_type IN ({omarks}) "
            f"{range_sql}ORDER BY timestamp DESC LIMIT ?", (*order_types, *(bounds or ()), limit)):
            o = db.json(output)
            order_rows.append([ts, etype, o.get("order_id") or UNAVAILABLE, o.get("entry_order_id") or "—",
                               o.get("fill_price", o.get("exit")) if o.get("fill_price", o.get("exit")) is not None
                               else "—", _signed(o.get("pnl")) if isinstance(o.get("pnl"), (int, float)) else "—"])
    positions, pos_reason = _positions(ctx)

    trades = canonical_trades(db, bounds)
    closed = len(trades)
    trade_rows = [[t["exit_timestamp"] or t["recorded_at"], t["setup_type"], t["direction"], t["entry_price"],
                   t["exit_price"], t["quantity"] if t["quantity"] is not None else UNAVAILABLE,
                   _signed(t["realized_pnl"]) if isinstance(t["realized_pnl"], (int, float)) else UNAVAILABLE,
                   t["total_costs"] if t["total_costs"] is not None else f"{UNAVAILABLE} (not recorded)",
                   t["exit_reason"], EVIDENCE_LABELS.get(t["evidence_class"], t["evidence_class"]),
                   t["entry_order_id"] or UNAVAILABLE, t["exit_order_id"] or UNAVAILABLE]
                  for t in trades[:limit]]
    banners = _draft_banner(ctx, BoundedMemoryReader(db))
    if closed == 0:
        banners.append(_banner("info", NO_CLOSED_TRADES))
    banners.append(_banner("warn", "Signals are candidate scores, not trades. A recorded signal never implies an "
                                   "order, a fill or a position. No win rate is computed from index direction."))
    blocks = [
        _table("Lifecycle stages (each from its own recorded source)", ["Stage", "Count", "Source"], lifecycle,
               "NO RECORDED EVENTS"),
        _kv("Positions & realised P&L (canonical outcome records; never pooled across evidence classes)", [
            ("Open positions", len(positions) if positions is not None else f"{UNAVAILABLE} — {pos_reason}"),
            ("Closed trades (all evidence classes, listed separately below)", closed),
            ("Closed-trade win rate", NO_CLOSED_TRADES if closed == 0 else "not shown — see learning panel"),
            *_pnl_by_class(trades),
        ]),
        _table("Current positions", ["Symbol", "Direction", "Qty", "Entry", "LTP", "Stop", "Target", "Unrealised", "Opened"],
               [[p.get("symbol"), p.get("direction"), p.get("quantity"), p.get("entry"), p.get("current_ltp"),
                 p.get("current_stop"), p.get("target"), _signed(p.get("unrealized_pnl")), p.get("opened_at")]
                for p in (positions or [])], "NO OPEN POSITION" if positions is not None else UNAVAILABLE),
        _table("Closed trades (canonical outcome records)", [
            "Closed", "Setup", "Direction", "Entry fill", "Exit fill", "Qty", "Net P&L", "Costs (entry+exit, paper model)",
            "Exit reason", "Evidence class", "Entry order", "Exit order"], trade_rows, NO_CLOSED_TRADES),
        _table("Paper order history (order / fill / exit events)", ["Time", "Event", "Order", "Entry order",
                                                                     "Fill / exit price", "P&L"],
               order_rows, "NO PAPER ORDERS RECORDED"),
        _table(f"Signal history ({SIGNALS_NOT_TRADES})", ["Time", "Direction", "Confidence", "Setup", "Regime",
                                                          "Outcome"], signal_rows, "NO RECORDED SIGNALS", page=page),
    ]
    status = STATUS_OK if signals_total or closed or positions else STATUS_NO_DATA
    return {
        "meta": _meta(status, ctx.now, evidence_class=INSUFFICIENT_EVIDENCE, data_as_of=_max_ts(db, "signals"),
                      reason="signal rows carry no evidence_class stamp" if signals_total else None,
                      limitations=[(f"Signal rows are not provenance-stamped; shown as {PROVENANCE_MISSING}, never "
                                    "as production performance. Closed trades carry their own per-record class."),
                                   "Costs are the PaperBroker's modelled estimate, not broker statements.",
                                   "The legacy `trades` SQL table is not written by the live path and is not read."]),
        "data": {"signals_total": signals_total, "closed_trades": closed, "page": page,
                 "trade_record_classes": dict(Counter(t["evidence_class"] for t in trades))},
        "view": {"banners": banners, "blocks": blocks},
    }


def build_strategy_panel(ctx: AnalyticsContext, db: _ReadOnlyDB, params: dict[str, Any]) -> dict[str, Any]:
    regime, regime_ts = _current_regime(db)
    store = BoundedMemoryReader(db)
    eligibility = {r.strategy_id: r for r in evaluate_registry_eligibility(store, DEFAULT_REGISTRY, regime, ctx.now)} \
        if regime else {}
    research_row = _latest_research(db)
    research = (research_row or {}).get("payload") or {}
    by_sid = {s.get("strategy_id"): s for s in research.get("strategies") or [] if isinstance(s, dict)}
    promo_ts: dict[str, str] = {}
    for row in store.recent(MT_PROMOTION_EVALUATION, PROMOTION_SCAN_BOUND):
        sid = ((row["payload"].get("condition") or {}).get("setup_type"))
        if sid and sid not in promo_ts:
            promo_ts[sid] = row["timestamp"]
    rows = []
    for strategy in DEFAULT_REGISTRY:
        sid = strategy.strategy_id
        statuses = "; ".join(f"{r}: {derive_strategy_status(store, sid, r, ctx.now)}"
                             for r in strategy.supported_regimes)
        if not store.exact:
            statuses = f"{UNKNOWN} — promotion evidence exceeds bounded scan"
        e = eligibility.get(sid)
        elig = (("ELIGIBLE" if e.eligible else "INELIGIBLE") + f" — {e.reason}") if e else \
            f"{UNKNOWN} — no recorded regime"
        rs = by_sid.get(sid) or {}
        cls = (rs.get("classification") or {}).get("classification") if rs else None
        checks = (rs.get("classification") or {}).get("check_status") or {}
        oos = rs.get("out_of_sample") or {}
        last_eval = max([t for t in (promo_ts.get(sid), (research_row or {}).get("timestamp") if rs else None) if t],
                        default=None)
        rows.append([
            sid, strategy.name, strategy.version, strategy.description, ", ".join(strategy.supported_regimes),
            elig, statuses,
            cls or NO_RESEARCH_DATA,
            (f"out_of_sample {checks.get('out_of_sample', UNKNOWN)}; holdout {checks.get('holdout', UNKNOWN)}"
             if rs else NO_RESEARCH_DATA),
            ("SUFFICIENT" if oos.get("sufficient_for_rates") else INSUFFICIENT_DATA) if rs else NO_RESEARCH_DATA,
            last_eval or "NEVER EVALUATED",
        ])
    banners = [_banner("info", "Promotion status and eligibility come from the deterministic registry "
                               "(promotion evidence + human approval). Research classification is a separate, "
                               "research-only result and never changes eligibility or promotion.")]
    if research:
        banners.append(_banner("warn", UNDERLYING_PROXY_BANNER))
    blocks = [
        _kv("Context", [("Current regime (latest decision-ledger entry)", regime or NO_DATA),
                        ("Regime recorded at", regime_ts or NO_DATA),
                        ("Latest research report", (research_row or {}).get("payload", {}).get("report_id")
                         if research_row else NO_RESEARCH_DATA)]),
        _table("Registered strategies", ["Strategy ID", "Name", "Version", "Description", "Supported regimes",
                                         "Eligibility (current regime)", "Promotion status (registry, per regime)",
                                         "Research classification (research only)", "Latest validation checks",
                                         "Evidence sufficiency (research)", "Last evaluation"],
               rows, "NO REGISTERED STRATEGIES"),
    ]
    return {
        "meta": _meta(STATUS_OK if store.exact else STATUS_UNKNOWN, ctx.now, evidence_class=OPERATIONAL_STATE,
                      source_id=research.get("report_id"), snapshot_id=(research.get("data") or {}).get("snapshot_id"),
                      data_as_of=(research_row or {}).get("timestamp"),
                      reason=None if store.exact else "promotion evidence exceeds the bounded scan",
                      limitations=[("Registry status is read via strategy/registry.py::derive_strategy_status; "
                                    "nothing here can change it.")]),
        "data": {"regime": regime, "strategies": [{"strategy_id": r[0], "eligibility": r[5], "promotion_status": r[6],
                                                   "research_classification": r[7]} for r in rows]},
        "view": {"banners": banners, "blocks": blocks},
    }


def _history_window(db: _ReadOnlyDB, params: dict[str, Any]) -> tuple[date | None, date | None]:
    start, end = params.get("start"), params.get("end")
    if start and end:
        return start, end
    if start and not end:
        return start, start + timedelta(days=MAX_DATE_SPAN_DAYS - 1)
    if end and not start:
        return end - timedelta(days=DEFAULT_HISTORY_DAYS - 1), end
    latest = max((t for t in (_max_ts(db, "signals"), _max_ts(db, "decision_ledger"), _max_ts(db, "audit_events"),
                              (canonical_trades(db) or [{}])[0].get("recorded_at")) if t), default=None)
    if latest is None:
        return None, None
    last_day = date.fromisoformat(latest[:10])
    return last_day - timedelta(days=DEFAULT_HISTORY_DAYS - 1), last_day


def build_regime_panel(ctx: AnalyticsContext, db: _ReadOnlyDB, params: dict[str, Any]) -> dict[str, Any]:
    limit = params.get("limit", DEFAULT_LIMIT)
    start, end = _history_window(db, params)
    regime, regime_ts = _current_regime(db)
    history, dist = [], []
    if db.has("decision_ledger") and start and end:
        lo, hi = _range_bounds(start, end)
        for ts, payload in db.rows("SELECT timestamp, payload FROM decision_ledger WHERE timestamp >= ? AND "
                                   "timestamp < ? ORDER BY timestamp DESC LIMIT ?", (lo, hi, limit)):
            p = db.json(payload)
            history.append([ts, p.get("regime") or UNCLASSIFIED, p.get("trend_direction") or UNAVAILABLE,
                            p.get("winning_setup_type") or "NONE"])
        dist = [(r or UNCLASSIFIED, c) for r, c in db.rows(
            "SELECT json_extract(payload, '$.regime') AS r, COUNT(*) FROM decision_ledger WHERE timestamp >= ? AND "
            "timestamp < ? GROUP BY r ORDER BY COUNT(*) DESC", (lo, hi))]
    changes = []
    chronological = list(reversed(history))
    for prev, cur in pairwise(chronological):
        if prev[1] != cur[1]:
            changes.append([cur[0], prev[1], cur[1]])
    compat = [[r, ", ".join(s.strategy_id for s in DEFAULT_REGISTRY if r in s.supported_regimes) or "NONE",
               "produced by classify()"] for r in PRODUCED_REGIMES]
    compat += [[r, ", ".join(s.strategy_id for s in DEFAULT_REGISTRY if r in s.supported_regimes) or "NONE",
                f"UNSUPPORTED — {why}"] for r, why in UNSUPPORTED_REGIMES.items()]
    blocks = [
        _kv("Detected regime (live decision ledger)", [
            ("Current regime", regime or NO_DATA),
            ("Detection timestamp", regime_ts or NO_DATA),
            ("Regime confidence", "NOT RECORDED — the decision ledger stores no regime confidence"),
            ("History window", f"{start} → {end}" if start else NO_DATA),
        ]),
        _bars("Regime distribution (decision-ledger entries in window)", "entries per detected regime",
              EVIDENCE_LABELS[OPERATIONAL_STATE], dist, NO_DATA),
        _table("Recent regime changes (within the rows shown below)", ["Time", "From", "To"], changes,
               "NO CHANGE WITHIN THE ROWS SHOWN"),
        _table("Regime history (latest first)", ["Time", "Regime", "Trend direction", "Winning setup"], history,
               NO_DATA),
        _table("Strategy compatibility (registry supported_regimes; never an activation)",
               ["Regime", "Strategies that list it", "Detector support"], compat, NO_DATA),
    ]
    return {
        "meta": _meta(STATUS_OK if regime else STATUS_NO_DATA, ctx.now, evidence_class=OPERATIONAL_STATE,
                      data_as_of=regime_ts,
                      reason=None if regime else "no decision-ledger entries recorded",
                      limitations=["Historical regimes are only those recorded live; none are recomputed here.",
                                   "A regime label never activates a strategy; only PROMOTED eligibility can."]),
        "data": {"regime": regime, "distribution": dict(dist), "window": [str(start), str(end)] if start else None},
        "view": {"banners": [], "blocks": blocks},
    }


def build_learning_panel(ctx: AnalyticsContext, db: _ReadOnlyDB, params: dict[str, Any]) -> dict[str, Any]:
    report_row = (db.memory(MT_LEARNING_REPORT, 1) or [None])[0]
    signal_days = 0
    if db.has("signals"):
        signal_days = int(db.one("SELECT COUNT(DISTINCT substr(timestamp, 1, 10)) FROM signals")[0] or 0)
    signals_total = db.count("signals") or 0
    # Only REAL_PRODUCTION closed trades count toward the 20-trade rule (Piece 16).
    closed = sum(1 for t in canonical_trades(db) if t["evidence_class"] == REAL_PRODUCTION_EVIDENCE)
    banners = [_banner("warn", "Underlying direction hit is not option P&L. Confidence-score analysis is not "
                               "probability calibration.")]
    blocks: list[dict[str, Any]] = []
    limitations = ["Rates appear only when the backend marks the evidence SUFFICIENT; otherwise counts only."]
    status = STATUS_INSUFFICIENT
    source_id = None
    if report_row is None:
        banners.insert(0, _banner("info", INSUFFICIENT_DATA))
        blocks.append(_kv("Learning evidence (no learning-analysis report recorded)", [
            ("Evidence sufficiency", INSUFFICIENT_DATA),
            ("Evaluated signal count", f"{UNAVAILABLE} — run `learning-analysis --record` to record an evaluation"),
            ("Signals recorded", signals_total),
            ("Distinct trading days with signals", f"{signal_days} of {MIN_INDEPENDENT_DAYS} required"),
            ("Closed trades (REAL_PRODUCTION)", f"{closed} of {MIN_INDEPENDENT_TRADES} required"),
        ]))
    else:
        a = report_row["payload"]
        source_id = a.get("report_id")
        archive = a.get("archive_evaluations") or {}
        by_cls = archive.get("by_classification") or {}
        days = archive.get("distinct_trading_days")
        sufficiency = a.get("data_sufficiency") or {}
        if any(v == "EXPLORATORY" for v in sufficiency.values()):
            status = STATUS_OK
        blocks.append(_kv("Learning evidence summary (recorded learning-analysis report)", [
            ("Report", a.get("report_id")),
            ("Generated at", a.get("generated_at")),
            ("Evaluated signal observations (archive)", archive.get("total")),
            ("Correct underlying-direction observations", by_cls.get("CORRECT", 0)),
            ("Incorrect underlying-direction observations", by_cls.get("INCORRECT", 0)),
            ("Unresolved observations", by_cls.get("UNRESOLVED", sum(v for k, v in by_cls.items()
                                                                     if k not in ("CORRECT", "INCORRECT")))),
            ("Distinct trading days evaluated", f"{days} of {MIN_INDEPENDENT_DAYS} required" if days is not None
             else UNAVAILABLE),
            ("Closed trades (REAL_PRODUCTION)", f"{a.get('real_closed_trades', 0)} of {MIN_INDEPENDENT_TRADES} required"),
        ]))
        blocks.append(_table("Evidence sufficiency by class", ["Evidence class", "Sufficiency"],
                             [[EVIDENCE_LABELS.get(k, k), v] for k, v in sorted(sufficiency.items())], NO_DATA))
        cal_rows = []
        for cls, cal in sorted((a.get("calibration") or {}).items()):
            for b in (cal or {}).get("buckets") or []:
                ok = b.get("status") == "SUFFICIENT"
                wilson = b.get("wilson_95") if ok else None
                cal_rows.append([EVIDENCE_LABELS.get(cls, cls), b.get("label"), b.get("resolved"), b.get("correct"),
                                 b.get("incorrect"), b.get("unresolved"),
                                 f"{b.get('independent_units')} of {cal.get('min_independent_units')}",
                                 b.get("status"),
                                 f"{b['observed_hit_rate'] * 100:.1f}%" if ok and b.get("observed_hit_rate") is not None
                                 else INSUFFICIENT_DATA,
                                 f"{wilson[0] * 100:.1f}% – {wilson[1] * 100:.1f}%" if wilson else INSUFFICIENT_DATA])
        blocks.append(_table("Confidence bands (score vs underlying direction hit — NOT probability calibration)",
                             ["Class", "Band", "Resolved", "Correct", "Incorrect", "Unresolved", "Independent units",
                              "Status", "Observed hit rate", "Wilson 95%"], cal_rows, INSUFFICIENT_DATA))
        pattern_rows = []
        for cls, c in sorted(((a.get("patterns") or {}).get("evidence_classes") or {}).items()):
            for f in (c.get("findings") or [])[:MAX_LIST_ITEMS]:
                r = f.get("result") or {}
                pattern_rows.append([EVIDENCE_LABELS.get(cls, cls), f.get("pattern_id"),
                                     json.dumps(f.get("slice"), sort_keys=True), r.get("observations"),
                                     r.get("strength")])
        blocks.append(_table("Pattern discovery (findings recorded by the report)",
                             ["Class", "Pattern", "Slice", "Observations", "Strength"], pattern_rows, NO_DATA))
        blocks.append(_list("Learning limitations (recorded)", [json.dumps(x, default=str) if not isinstance(x, str)
                                                                 else x for x in a.get("component_limitations") or []],
                            "NONE RECORDED"))
    proposals = _latest_proposals(db)
    blocks.append(_table("Improvement proposals (human review required; untrusted AI text)",
                         ["Proposal", "Version", "Status", "Title", "Strategy", "Regime"],
                         [[p.get("proposal_id"), p.get("version"), p.get("status"),
                           (p.get("content") or {}).get("title"), (p.get("content") or {}).get("strategy"),
                           (p.get("content") or {}).get("regime")] for p in proposals], "NO PROPOSALS RECORDED"))
    hypotheses = [r["payload"].get("hypothesis") for r in db.memory(MT_EXPERIMENT, 10)
                  if r["payload"].get("hypothesis")]
    blocks.append(_list("Recent hypotheses (experiment records; candidates only, untrusted text)", hypotheses,
                        "NO HYPOTHESES RECORDED"))
    return {
        "meta": _meta(status, ctx.now, evidence_class=HISTORICAL_ARCHIVE_EVIDENCE if report_row else INSUFFICIENT_EVIDENCE,
                      source_id=source_id, data_as_of=(report_row or {}).get("timestamp"),
                      reason=None if report_row else "no learning-analysis report recorded",
                      limitations=limitations),
        "data": {"report_id": source_id, "signals_recorded": signals_total, "signal_trading_days": signal_days,
                 "required_days": MIN_INDEPENDENT_DAYS, "closed_trades": closed, "proposals": len(proposals)},
        "view": {"banners": banners, "blocks": blocks},
    }


def _latest_proposals(db: _ReadOnlyDB) -> list[dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for r in db.memory(MT_PROPOSAL, PROPOSAL_SCAN_BOUND):
        p = r["payload"]
        pid = p.get("proposal_id")
        if pid and (pid not in latest or (p.get("version") or 0) > (latest[pid].get("version") or 0)):
            latest[pid] = p
    return [latest[k] for k in sorted(latest)][:MAX_LIST_ITEMS]


def build_review_panel(ctx: AnalyticsContext, db: _ReadOnlyDB, params: dict[str, Any]) -> dict[str, Any]:
    report_row = (db.memory(MT_REVIEW_REPORT, 1) or [None])[0]
    if report_row is None:
        return {
            "meta": _meta(STATUS_NO_DATA, ctx.now, reason="no multi-model review recorded",
                          limitations=["Reviews are recorded only by `learning-multi-review --record`."]),
            "data": {"run_id": None},
            "view": {"banners": [_banner("info", NO_REVIEW_DATA)], "blocks": []},
        }
    rep = report_row["payload"]
    run_id = rep.get("run_id")
    assessments = [r["payload"] for r in db.memory(MT_REVIEW_ASSESSMENT, 20) if r["payload"].get("run_id") == run_id]
    supervisor = next((r["payload"] for r in db.memory(MT_REVIEW_SUPERVISOR, 10)
                       if r["payload"].get("run_id") == run_id), None)
    identities = rep.get("reviewer_identities") or []
    non_independent = (rep.get("review_mode") == ROLE_DIFFERENTIATED_SINGLE_MODEL_REVIEW
                       or any(i.get("independence") != INDEPENDENT for i in identities if i.get("status") == "OK"))
    cls = rep.get("classification") or {}
    disp = rep.get("disposition") or {}
    banners = [_banner("warn", "AI_INTERPRETATION — reviewer output is untrusted text; never evidence, never "
                               "promotion.")]
    if non_independent:
        banners.insert(0, _banner("danger", SINGLE_MODEL_BANNER))
    if cls.get("classification") == REVIEW_UNAVAILABLE:
        banners.insert(0, _banner("info", REVIEW_UNAVAILABLE))
    primary = rep.get("primary_identity") or {}
    reviewer_rows = []
    for a in assessments or identities:
        ok = a.get("status") == "OK"
        parsed = a.get("parsed") or {}
        usage = a.get("usage") or {}
        reviewer_rows.append([
            a.get("role"), a.get("provider"), a.get("model"), a.get("independence"),
            a.get("status") if ok else f"{REVIEW_UNAVAILABLE} ({a.get('status')})",
            parsed.get("conclusion") if ok else REVIEW_UNAVAILABLE,
            "; ".join(parsed.get("risks") or []) if ok else "—",
            f"in {usage.get('input_tokens', UNAVAILABLE)} / out {usage.get('output_tokens', UNAVAILABLE)}"
            if usage else UNAVAILABLE,
            a.get("cost_usd") if a.get("cost_usd") is not None else UNKNOWN,
            a.get("completed_at") or UNAVAILABLE,
        ])
    blocks = [
        _kv("Review run", [
            ("Research run ID", run_id), ("Proposal", rep.get("proposal_id")),
            ("Evidence snapshot", rep.get("evidence_snapshot_id")),
            ("Primary provider/model", f"{primary.get('provider')} / {primary.get('model')}"),
            ("Review mode", rep.get("review_mode")),
            ("Agreement classification", cls.get("classification")),
            ("Supervisor disposition (deterministic)", disp.get("disposition")),
            ("Snapshot data sufficiency", rep.get("snapshot_data_sufficiency")),
            ("Recorded at", report_row.get("timestamp")),
        ]),
        _text("Original hypothesis (untrusted text)", "HYPOTHESIS", (rep.get("original_hypothesis") or {}).get("title")),
        _table("Reviewers", ["Role", "Provider", "Model", "Independence", "Availability", "Conclusion",
                             "Reviewer comments (risks; untrusted)", "Token usage", "Cost estimate (USD)", "Completed"],
               reviewer_rows, REVIEW_UNAVAILABLE),
        _list("Dissent", [json.dumps(d, default=str) if not isinstance(d, str) else d
                          for d in cls.get("dissent") or []], "NONE RECORDED"),
        _list("Contradictions", [json.dumps(d, default=str) if not isinstance(d, str) else d
                                 for d in cls.get("contradictory_claims") or []], "NONE RECORDED"),
        _list("Missing evidence", rep.get("missing_evidence") or [], "NONE RECORDED"),
    ]
    if supervisor is not None:
        blocks.append(_text("Supervisor narrative (AI_INTERPRETATION; untrusted)", "AI_INTERPRETATION",
                            supervisor.get("narrative") or f"{REVIEW_UNAVAILABLE} ({supervisor.get('status')})"))
    return {
        "meta": _meta(STATUS_OK, ctx.now, evidence_class=INSUFFICIENT_EVIDENCE, source_id=run_id,
                      snapshot_id=rep.get("evidence_snapshot_id"), data_as_of=report_row.get("timestamp"),
                      reason="AI review output is interpretation, not evidence",
                      limitations=["The dashboard never triggers a review or any AI call; records are read-only."]),
        "data": {"run_id": run_id, "non_independent": non_independent,
                 "classification": cls.get("classification"), "disposition": disp.get("disposition")},
        "view": {"banners": banners, "blocks": blocks},
    }


def _scenario_mean(oos: dict[str, Any], scenario: str) -> Any:
    sc = oos.get(scenario) or {}
    if sc.get("status") == INSUFFICIENT_DATA or sc.get("mean_points") is None:
        return INSUFFICIENT_DATA
    return sc.get("mean_points")


def build_research_panel(ctx: AnalyticsContext, db: _ReadOnlyDB, params: dict[str, Any]) -> dict[str, Any]:
    row = _latest_research(db)
    if row is None:
        return {
            "meta": _meta(STATUS_NO_DATA, ctx.now, reason="no strategy-research report recorded",
                          limitations=["Reports are recorded only by `strategy-research --record`."]),
            "data": {"report_id": None},
            "view": {"banners": [_banner("info", NO_RESEARCH_DATA), _banner("warn", UNDERLYING_PROXY_BANNER)],
                     "blocks": []},
        }
    r = row["payload"]
    data = r.get("data") or {}
    m = r.get("methodology") or {}
    wf = m.get("walk_forward") or {}
    cls_ev = evidence_class_of(r)
    holdout_counts = Counter(x["payload"].get("strategy_id") for x in db.memory(MT_HOLDOUT_ACCESS, 500))
    strat_rows, regime_rows, sens_rows, wf_rows = [], [], [], []
    for s in r.get("strategies") or []:
        if not isinstance(s, dict):
            continue
        oos = s.get("out_of_sample") or {}
        base_daily = ((oos.get("BASE_CASE") or {}).get("daily") or {})
        hold = s.get("holdout") or {}
        gate = s.get("live_confidence_gate") or {}
        strat_rows.append([
            s.get("strategy_id"), s.get("strategy_version"), (s.get("classification") or {}).get("classification"),
            oos.get("trade_days"), "SUFFICIENT" if oos.get("sufficient_for_rates") else INSUFFICIENT_DATA,
            oos.get("gross_mean_points") if oos.get("gross_mean_points") is not None else INSUFFICIENT_DATA,
            *[_scenario_mean(oos, sc) for sc in COST_SCENARIOS],
            base_daily.get("max_drawdown") if base_daily else INSUFFICIENT_DATA,
            len((s.get("walk_forward") or {}).get("windows") or []),
            f"{hold.get('days')} days; burned {hold.get('burned')}; recorded looks {holdout_counts.get(s.get('strategy_id'), 0)}",
            f"max {gate.get('max_live_confidence')} vs {gate.get('threshold')}; passed {gate.get('passed_threshold')}"
            if gate.get("evaluated") else "NOT EVALUATED",
        ])
        for regime_name, by in sorted(((s.get("regimes") or {}).get("by_regime") or {}).items()):
            mod = (by or {}).get("MODERATE_SLIPPAGE") or {}
            regime_rows.append([s.get("strategy_id"), regime_name, (by or {}).get("trade_days", by.get("trades")),
                                mod.get("status") or (by or {}).get("status") or "OK",
                                mod.get("mean_points") if mod.get("mean_points") is not None else INSUFFICIENT_DATA])
        ps = s.get("parameter_sensitivity") or {}
        for pname, dist in sorted((ps.get("distribution_base_mean_points") or {}).items()):
            sens_rows.append([s.get("strategy_id"), pname,
                              ", ".join(f"{d.get('value')}: {d.get('mean'):.2f}" for d in dist
                                        if isinstance(d.get("mean"), (int, float)))])
        if ps.get("not_sweepable"):
            sens_rows.append([s.get("strategy_id"), "—", f"NOT SWEEPABLE — {ps.get('not_sweepable')}"])
        for w in ((s.get("walk_forward") or {}).get("windows") or [])[:MAX_LIST_ITEMS]:
            wf_rows.append([s.get("strategy_id"), w.get("index"), f"{w.get('train_start')} → {w.get('train_end')}",
                            f"{w.get('test_start')} → {w.get('test_end')}", json.dumps(w.get("selected_params")),
                            (w.get("test") or {}).get("trades")])
    cost_rows = [[name, ASSUMED, sc.get("cost_rate_per_side"), sc.get("slippage_points_per_side"),
                  sc.get("approx_round_trip_points_at_24000")]
                 for name, sc in sorted((m.get("cost_scenarios") or {}).items()) if isinstance(sc, dict)]
    banners = [_banner("danger", UNDERLYING_PROXY_BANNER),
               _banner("warn", f"Cost figures are {ASSUMED} scenario multipliers — not brokerage records."),
               _banner("info", _clip(r.get("label"), 200))]
    if cls_ev != HISTORICAL_ARCHIVE_EVIDENCE:
        banners.append(_banner("warn", f"Evidence class: {EVIDENCE_LABELS.get(cls_ev, cls_ev)} — "
                                       "not historical archive research."))
    blocks = [
        _kv("Research run", [
            ("Research run ID", r.get("report_id")), ("Recorded at", row.get("timestamp")),
            ("Data snapshot", data.get("snapshot_id")), ("Data", data.get("content")),
            ("Evaluation period", f"{data.get('first_day')} → {data.get('last_day')} ({data.get('trading_days')} days)"),
            ("Training / test / step (days)",
             f"{wf.get('train')} / {wf.get('test')} / {wf.get('step')} ({m.get('walk_forward_mode')})"),
            ("Warm-up days", m.get("warmup_days")),
            ("Pre-holdout days (train+validation)", m.get("pre_holdout_days")),
            ("Out-of-sample final holdout (days)", m.get("final_holdout_days")),
            ("Walk-forward windows", m.get("windows")),
            ("Trials evaluated", r.get("trials_evaluated")),
            ("Evidence unit", m.get("evidence_unit")),
        ]),
        _table("Robustness classification per strategy (exactly as recorded)",
               ["Strategy", "Version", "Classification", "OOS trade days", "Evidence sufficiency",
                "Gross OOS mean (pts)", f"BASE net ({ASSUMED})", f"MODERATE net ({ASSUMED})",
                f"HIGH net ({ASSUMED})", f"STRESS net ({ASSUMED})", f"Max drawdown, BASE ({ASSUMED} costs)",
                "WF windows", "Holdout", "Live 75-gate check"], strat_rows, NO_RESEARCH_DATA),
        _table(f"Transaction-cost scenarios ({ASSUMED})", ["Scenario", "Label", "Cost rate per side",
                                                          "Slippage pts per side", "≈ round trip pts @ 24000"],
               cost_rows, NO_DATA, note=_clip(m.get("cost_scenarios", {}).get("basis"), 300)),
        _table("Regime-specific findings (pre-holdout, MODERATE costs)", ["Strategy", "Regime", "Trade days",
                                                                          "Status", f"Mean pts ({ASSUMED} costs)"],
               regime_rows, NO_DATA),
        _table("Parameter sensitivity (distribution, never best-of-N)", ["Strategy", "Parameter",
                                                                         "Value: mean pts (BASE)"], sens_rows, NO_DATA),
        _table("Walk-forward windows", ["Strategy", "Window", "Train", "Test", "Selected params", "Test trades"],
               wf_rows, NO_DATA),
        _list("Recommended next experiments (deterministic text)",
              [f"{s.get('strategy_id')}: {s.get('recommended_next_experiment')}" for s in r.get("strategies") or []
               if isinstance(s, dict)], "NONE"),
    ]
    ai = r.get("ai_interpretation") or {}
    if ai:
        blocks.append(_text("AI interpretation (untrusted; never changes the classification)", "AI_INTERPRETATION",
                            ai.get("interpretation") or ai.get("text") or ai.get("status")))
    return {
        "meta": _meta(STATUS_OK, ctx.now, evidence_class=cls_ev, source_id=r.get("report_id"),
                      snapshot_id=data.get("snapshot_id"), data_as_of=row.get("timestamp"),
                      limitations=[UNDERLYING_PROXY_BANNER, f"Costs are {ASSUMED}.",
                                   "Research classification never changes eligibility, promotion or risk."]),
        "data": {"report_id": r.get("report_id"),
                 "classifications": {x[0]: x[2] for x in strat_rows}},
        "view": {"banners": banners, "blocks": blocks},
    }


def build_risk_panel(ctx: AnalyticsContext, db: _ReadOnlyDB, params: dict[str, Any]) -> dict[str, Any]:
    s = ctx.settings
    session = _session_state_today(db, ctx.today)
    positions, pos_reason = _positions(ctx)
    rejections = []
    if db.has("audit_events"):
        reasons: Counter[str] = Counter()
        for (output,) in db.rows("SELECT output_summary FROM audit_events WHERE event_type='RISK_REJECTED' "
                                 "ORDER BY timestamp DESC LIMIT 200"):
            for reason in db.json(output).get("reasons") or ["(no reason recorded)"]:
                reasons[_clip(reason, 120)] += 1
        rejections = [[k, v] for k, v in reasons.most_common(10)]
    failures = _recent_events(db, ("SYSTEM_ERROR",), 10)
    exposure = sum(float(p.get("entry") or 0) * float(p.get("quantity") or 0) for p in positions or []) \
        if positions else None
    blocks = [
        _kv("Configured limits (Settings; read-only here)", [
            ("Trading mode", f"{s.trading_mode.upper()} TRADING"),
            ("Live trading enabled", "NO — disabled" if not s.live_trading_enabled else "YES"),
            ("Daily loss limit", s.max_daily_loss),
            ("Max trades per day", s.max_trades_per_day),
            ("Max risk per trade", s.max_risk_per_trade),
            ("Max position value", s.max_position_value),
            ("Maximum open positions", "NOT CONFIGURED — no max-positions setting exists"),
        ]),
        _kv("Today (session state recorded by the live loop)", [
            ("Session state", "RECORDED" if session else f"{NO_DATA} — no session state recorded today"),
            ("Trades used", session.get("trades") if session else UNAVAILABLE),
            ("Realised P&L / current daily loss", _signed(session.get("realized_pnl")) if session else UNAVAILABLE),
            ("Stopped out today", len(session.get("stopped_out_today") or []) if session else UNAVAILABLE),
        ]),
        _kv("Positions & exposure", [
            ("Current open positions", len(positions) if positions is not None else f"{UNAVAILABLE} — {pos_reason}"),
            ("Exposure (entry × qty)", exposure if exposure is not None else "NO OPEN POSITION"
             if positions == [] else UNAVAILABLE),
            ("Stop-loss status", "; ".join(f"{p.get('symbol')}: stop {p.get('current_stop')}"
                                           f"{' (trailed)' if p.get('stop_was_trailed') else ''}"
                                           for p in positions) if positions else "NO OPEN POSITION"
             if positions == [] else UNAVAILABLE),
            ("Take-profit status", "; ".join(f"{p.get('symbol')}: target {p.get('target')}" for p in positions)
             if positions else "NO OPEN POSITION" if positions == [] else UNAVAILABLE),
        ]),
        _kv("Broker & gate (health tier's cached gate)", [
            ("System Health Gate", getattr(_gate(ctx), "verdict", None) or f"{UNKNOWN} — not computed yet"),
            ("Broker connection (Kite)", _check_text(_gate_check(ctx, "kite_connection"))),
            ("PaperBroker / RiskManager construction", _check_text(_gate_check(ctx, "risk_and_broker"))),
        ]),
        _table("Rejected decisions — recorded reasons (latest 200 RISK_REJECTED events)", ["Reason", "Count"],
               rejections, "NO RECORDED REJECTIONS"),
        _table("Execution failures (SYSTEM_ERROR events)", ["Time", "Agent", "Summary"],
               [[f["timestamp"], f["agent"], f["summary"]] for f in failures], "NO RECORDED EXECUTION FAILURES"),
    ]
    return {
        "meta": _meta(STATUS_OK, ctx.now, evidence_class=OPERATIONAL_STATE, data_as_of=_max_ts(db, "audit_events"),
                      limitations=["Limits are displayed, never edited; the dashboard has no write route.",
                                   "Blocked decisions are shown with their recorded reasons and cannot be overridden."]),
        "data": {"max_daily_loss": s.max_daily_loss, "max_trades_per_day": s.max_trades_per_day,
                 "session_state_today": bool(session), "rejection_reasons": {k: v for k, v in rejections}},
        "view": {"banners": [], "blocks": blocks},
    }


def build_health_panel(ctx: AnalyticsContext, db: _ReadOnlyDB, params: dict[str, Any]) -> dict[str, Any]:
    gate = _gate(ctx)
    computed_at = (ctx.health_view or {}).get("computed_at")
    check_rows = [[c.name, c.status, _clip(c.detail, 200)] for c in getattr(gate, "checks", ()) or ()]
    research_row = _latest_research(db)
    learning_row = (db.memory(MT_LEARNING_REPORT, 1) or [None])[0]
    incidents = _recent_events(db, ("SYSTEM_ERROR",), 10)
    error_counts = dict(db.rows("SELECT agent, COUNT(*) FROM audit_events WHERE event_type='SYSTEM_ERROR' "
                                "GROUP BY agent ORDER BY COUNT(*) DESC LIMIT 10")) if db.has("audit_events") else {}
    last_started = _recent_events(db, ("SYSTEM_STARTED",), 1)
    last_research = _recent_events(db, ("MARKET_RESEARCH_COMPLETE",), 1)
    blocks = [
        _kv("Components", [
            ("Application (dashboard server)", "RUNNING (this response)"),
            ("System Health Gate verdict", getattr(gate, "verdict", None) or UNKNOWN),
            ("Gate computed at", computed_at or f"{UNKNOWN} — health tier not computed yet"),
            ("Market data connection (Kite)", _check_text(_gate_check(ctx, "kite_connection"))),
            ("Broker (PaperBroker construction)", _check_text(_gate_check(ctx, "risk_and_broker"))),
            ("Database", "READABLE (read-only connection; integrity not checked in the request path)"),
            ("AI provider availability (configuration check)", _check_text(_gate_check(ctx, "ai_provider"))),
            ("Option tick capture", _check_text(_gate_check(ctx, "option_tick_capture"))),
            ("Scheduler (latest SYSTEM_STARTED event)", last_started[0]["timestamp"] if last_started else UNKNOWN),
            ("Background market research (latest MARKET_RESEARCH_COMPLETE)",
             last_research[0]["timestamp"] if last_research else UNKNOWN),
            ("Research subsystem (latest recorded report)", research_row["timestamp"] if research_row else NO_RESEARCH_DATA),
            ("Learning subsystem (latest recorded report)", learning_row["timestamp"] if learning_row else INSUFFICIENT_DATA),
        ]),
        _table("System Health Gate checks (as cached by the health tier)", ["Check", "Status", "Detail"], check_rows,
               f"{UNKNOWN} — health tier not computed yet"),
        _table("Recent incidents (SYSTEM_ERROR events)", ["Time", "Agent", "Summary"],
               [[i["timestamp"], i["agent"], i["summary"]] for i in incidents], "NO RECORDED INCIDENTS"),
        _table("Error summary by agent", ["Agent", "SYSTEM_ERROR events"], [[k, v] for k, v in error_counts.items()],
               "NO RECORDED ERRORS"),
    ]
    return {
        "meta": _meta(STATUS_OK if gate is not None else STATUS_UNKNOWN, ctx.now, evidence_class=OPERATIONAL_STATE,
                      data_as_of=computed_at, reason=None if gate is not None else "health tier not computed yet",
                      limitations=["A component is never reported healthy just because this endpoint responded.",
                                   "AI availability is a configuration check; no AI call is made."]),
        "data": {"gate_verdict": getattr(gate, "verdict", None), "checks": {r[0]: r[1] for r in check_rows}},
        "view": {"banners": [], "blocks": blocks},
    }


def build_history_panel(ctx: AnalyticsContext, db: _ReadOnlyDB, params: dict[str, Any]) -> dict[str, Any]:
    start, end = _history_window(db, params)
    if start is None:
        return {"meta": _meta(STATUS_NO_DATA, ctx.now, evidence_class=OPERATIONAL_STATE, reason="nothing recorded"),
                "data": {"window": None}, "view": {"banners": [_banner("info", NO_DATA)], "blocks": []}}
    lo, hi = _range_bounds(start, end)
    daily: dict[str, dict[str, Any]] = {}
    if db.has("signals"):
        for day, n, mx in db.rows("SELECT substr(timestamp,1,10) d, COUNT(*), MAX(confidence) FROM signals WHERE "
                                  "timestamp >= ? AND timestamp < ? GROUP BY d", (lo, hi)):
            daily.setdefault(day, {})["signals"] = n
            daily[day]["max_conf"] = mx
    if db.has("audit_events"):
        for day, etype, n in db.rows("SELECT substr(timestamp,1,10) d, event_type, COUNT(*) FROM audit_events WHERE "
                                     "timestamp >= ? AND timestamp < ? AND event_type IN ('RISK_REJECTED','SYSTEM_ERROR')"
                                     " GROUP BY d, event_type", (lo, hi)):
            daily.setdefault(day, {})[etype] = n
    # Closed trades from canonical outcome records, grouped per evidence
    # class -- never one blended P&L figure across classes.
    by_class_day: dict[tuple[str, str], list[float]] = {}
    for t in canonical_trades(db, (lo, hi)):
        day = (t["exit_timestamp"] or t["recorded_at"])[:10]
        pnl = t["realized_pnl"] if isinstance(t["realized_pnl"], (int, float)) else 0.0
        by_class_day.setdefault((t["evidence_class"], day), []).append(pnl)
        daily.setdefault(day, {})
    for (cls, day), pnls in by_class_day.items():
        daily[day].setdefault("closed", []).append(
            f"{EVIDENCE_LABELS.get(cls, cls).split(' ')[0]}: {len(pnls)} ({_signed(sum(pnls))})")
    rows = [[d, v.get("signals", 0), v.get("max_conf"), v.get("RISK_REJECTED", 0), v.get("SYSTEM_ERROR", 0),
             "; ".join(sorted(v["closed"])) if v.get("closed") else NO_CLOSED_TRADES]
            for d, v in sorted(daily.items(), reverse=True)]
    drawdown_rows = []
    for cls in sorted({c for c, _ in by_class_day}):
        equity, peak = 0.0, 0.0
        for day in sorted(d for c, d in by_class_day if c == cls):
            equity += sum(by_class_day[(cls, day)])
            peak = max(peak, equity)
            drawdown_rows.append([EVIDENCE_LABELS.get(cls, cls), day, _signed(equity), _signed(equity - peak)])
    strategy_rows = []
    if db.has("decision_ledger"):
        strategy_rows = [[k or "NONE", v] for k, v in db.rows(
            "SELECT winning_setup_type, COUNT(*) FROM decision_ledger WHERE timestamp >= ? AND timestamp < ? "
            "GROUP BY winning_setup_type ORDER BY COUNT(*) DESC", (lo, hi))]
    regime_dist = [(r or UNCLASSIFIED, c) for r, c in db.rows(
        "SELECT json_extract(payload,'$.regime') r, COUNT(*) FROM decision_ledger WHERE timestamp >= ? AND "
        "timestamp < ? GROUP BY r ORDER BY COUNT(*) DESC", (lo, hi))] if db.has("decision_ledger") else []
    research_hist = [[x["timestamp"], x["payload"].get("report_id"), EVIDENCE_LABELS.get(evidence_class_of(x["payload"])),
                      (x["payload"].get("data") or {}).get("snapshot_id")] for x in db.memory(MT_RESEARCH_REPORT, 10)]
    learning_hist = [[x["timestamp"], x["payload"].get("report_id"),
                      (x["payload"].get("archive_evaluations") or {}).get("total")]
                     for x in db.memory(MT_LEARNING_REPORT, 10)]
    blocks = [
        _kv("Window", [("From", start.isoformat()), ("To", end.isoformat()),
                       ("Default", f"last {DEFAULT_HISTORY_DAYS} days ending at the latest recorded day"
                        if not params else "explicit filter")]),
        _table("Daily activity (each column from its own source; never one blended metric)",
               ["Day", f"Signals ({SIGNALS_NOT_TRADES})", "Max signal confidence", "Rejections", "System errors",
                "Closed trades by evidence class (count, net P&L)"], rows, NO_DATA),
        _table("Closed-trade equity & drawdown (canonical outcomes, per evidence class)",
               ["Evidence class", "Day", "Cumulative net P&L", "Drawdown"], drawdown_rows, NO_CLOSED_TRADES),
        _table("Strategy activity (decision-ledger winning setup; candidates, not trades)", ["Setup", "Entries"],
               strategy_rows, NO_DATA),
        _bars("Market regime distribution (decision ledger)", "entries per detected regime",
              EVIDENCE_LABELS[OPERATIONAL_STATE], regime_dist, NO_DATA),
        _table("Research history (recorded reports; underlying proxy)", ["Recorded", "Report", "Evidence class",
                                                                         "Snapshot"], research_hist, NO_RESEARCH_DATA),
        _table("Learning evidence history (recorded reports)", ["Recorded", "Report", "Archive observations"],
               learning_hist, INSUFFICIENT_DATA),
    ]
    return {
        "meta": _meta(STATUS_OK if daily else STATUS_NO_DATA, ctx.now, evidence_class=OPERATIONAL_STATE,
                      data_as_of=end.isoformat(),
                      limitations=[("Closed-trade P&L, signal observations, research and learning are separate "
                                    "evidence classes and are never combined into one performance figure.")]),
        "data": {"window": [start.isoformat(), end.isoformat()], "days": len(daily)},
        "view": {"banners": [_banner("warn", UNDERLYING_PROXY_BANNER + " (research history rows)")]
                 if research_hist else [], "blocks": blocks},
    }


BUILDERS: dict[str, Callable[[AnalyticsContext, _ReadOnlyDB, dict[str, Any]], dict[str, Any]]] = {
    "command": build_command_panel,
    "trading": build_trading_panel,
    "strategy": build_strategy_panel,
    "regime": build_regime_panel,
    "learning": build_learning_panel,
    "review": build_review_panel,
    "research": build_research_panel,
    "risk": build_risk_panel,
    "health": build_health_panel,
    "history": build_history_panel,
}


def build_panel(panel: str, ctx: AnalyticsContext, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Never raises for data problems: an unreadable DB or a failing
    builder becomes an explicit ERROR panel (error type only -- never a
    message that could carry a path or a secret)."""
    if panel not in BUILDERS:
        raise UnknownPanel(panel)
    params = params or {}
    try:
        with _ReadOnlyDB(ctx.settings.database_path, ctx.secrets) as db:
            out = BUILDERS[panel](ctx, db, params)
    except DataUnavailable as exc:
        out = {"meta": _meta(STATUS_ERROR, ctx.now, reason=str(exc)), "data": {},
               "view": {"banners": [_banner("danger", f"{UNAVAILABLE} — {exc}")], "blocks": []}}
    except Exception as exc:  # noqa: BLE001 - surfaced as an explicit ERROR state, never a crash or a fake value
        out = {"meta": _meta(STATUS_ERROR, ctx.now, reason=f"panel build failed ({type(exc).__name__})"), "data": {},
               "view": {"banners": [_banner("danger", f"{UNAVAILABLE} — panel build failed ({type(exc).__name__})")],
                        "blocks": []}}
    out = {"panel": panel, **out}
    return redact(out, ctx.secrets)


class AnalyticsCache:
    """Per-server TTL cache for the slow tier, keyed by (panel, params)."""

    def __init__(self, ttl_seconds: float = ANALYTICS_TTL_SECONDS, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}

    def get(self, panel: str, params: dict[str, Any], build: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        key = (panel, json.dumps(params, sort_keys=True, default=str))
        with self._lock:
            now = self._clock()
            hit = self._entries.get(key)
            if hit is not None and now - hit[0] < self._ttl:
                return hit[1]
            value = build()
            if len(self._entries) >= CACHE_MAX_ENTRIES:
                self._entries.clear()
            self._entries[key] = (now, value)
            return value


def handle_analytics_request(
    path: str, query: str, ctx_factory: Callable[[], AnalyticsContext], cache: AnalyticsCache
) -> tuple[int, dict[str, Any]]:
    """(status code, JSON body) for one `GET /api/analytics/<panel>?...`."""
    panel = path[len(ANALYTICS_PREFIX):] if path.startswith(ANALYTICS_PREFIX) else ""
    if panel not in PANELS:
        return 404, {"error": "unknown_panel", "panels": list(PANELS)}
    try:
        params = parse_query(panel, query)
    except QueryError as exc:
        return 400, {"error": "invalid_query", "detail": str(exc)}
    body = cache.get(panel, params, lambda: build_panel(panel, ctx_factory(), params))
    # `served_at` is stamped per response (never cached) so the browser can
    # compute a panel's age as served_at - as_of, entirely in server time --
    # immune to a skewed client clock (e.g. a phone on the LAN).
    return 200, {**body, "served_at": datetime.now(IST).isoformat(timespec="seconds")}


__all__ = [
    "ANALYTICS_PREFIX",
    "EVIDENCE_CLASS_FIELD",
    "PANELS",
    "AnalyticsCache",
    "AnalyticsContext",
    "build_panel",
    "configured_secrets",
    "handle_analytics_request",
    "parse_query",
    "redact",
]
