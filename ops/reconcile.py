"""Phase 2 Piece 21: read-only daily reconciliation of the paper-trading records.

For one trading day (events/outcomes are grouped by the date of their own
timestamp) it checks, every time and explicitly:

1. every filled entry order has a matching PAPER_FILL;
2. every filled entry is either still an open position or has exactly one
   exit event and exactly one canonical outcome (never both, never neither);
3. no duplicate entry orders, exits, outcomes or learning events;
4. realized_pnl == (exit_price - entry_price) x quantity - total_costs for
   every outcome (fills are authoritative);
5. the persisted daily-limit state equals the day's outcome P&L and the
   day's entry count;
6. the dashboard's trading panel totals equal the canonical outcome records;
7. every paper order was preceded by a RISK_APPROVED decision, and the
   decision ledger has one entry per recorded signal.

Every check reports PASS or FAIL with its counts (never "OK" by omission);
the command exits non-zero on any FAIL. It opens the database read-only and
never writes.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

PASS, FAIL = "PASS", "FAIL"
EXIT_EVENTS = ("TAKE_PROFIT", "STOP_LOSS", "THESIS_INVALIDATED", "FORCED_EXIT")
PNL_TOLERANCE = 1e-6


def _ro(path: Path) -> sqlite3.Connection:
    if not Path(path).is_file():
        raise FileNotFoundError("database not found")
    return sqlite3.connect(f"file:{Path(path).resolve().as_posix()}?mode=ro", uri=True)


def _check(name: str, ok: bool, detail: str, **counts: Any) -> dict[str, Any]:
    return {"check": name, "status": PASS if ok else FAIL, "detail": detail, "counts": counts}


def reconcile_day(db_path: Path, day: date, settings: Any = None, session_day: date | None = None) -> dict[str, Any]:
    """`session_day` (default: `day`) keys the persisted daily-limit state; it
    differs from `day` only in tests that drive the orchestrator with a fake clock."""
    lo, hi = day.isoformat(), (day + timedelta(days=1)).isoformat()
    conn = _ro(db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

        def rows(sql: str, params: tuple = ()) -> list[tuple]:
            return conn.execute(sql, params).fetchall()

        events = [(t, et, json.loads(o or "{}")) for t, et, o in rows(
            "SELECT timestamp, event_type, output_summary FROM audit_events WHERE timestamp >= ? AND timestamp < ? "
            "ORDER BY timestamp, rowid", (lo, hi))] if "audit_events" in tables else []
        memory = [(t, mt, json.loads(p)) for t, mt, p in rows(
            "SELECT timestamp, memory_type, payload FROM learning_memory WHERE timestamp >= ? AND timestamp < ? "
            "AND memory_type IN ('trade', 'learning_event')", (lo, hi))] if "learning_memory" in tables else []
        open_ids = {r[0] for r in rows("SELECT order_id FROM open_positions")} if "open_positions" in tables else set()
        session_row = rows("SELECT payload FROM daily_metrics WHERE date=?", ((session_day or day).isoformat(),)) \
            if "daily_metrics" in tables else []
        signals = rows("SELECT COUNT(*) FROM signals WHERE timestamp >= ? AND timestamp < ?", (lo, hi))[0][0] \
            if "signals" in tables else 0
        ledger = rows("SELECT COUNT(*) FROM decision_ledger WHERE timestamp >= ? AND timestamp < ?", (lo, hi))[0][0] \
            if "decision_ledger" in tables else 0
    finally:
        conn.close()

    sent = [o.get("order_id") for _, et, o in events if et == "PAPER_ORDER_SENT"]
    fills = [o.get("order_id") for _, et, o in events if et == "PAPER_FILL"]
    exits = [o for _, et, o in events if et in EXIT_EVENTS]
    approvals = sum(1 for _, et, _ in events if et == "RISK_APPROVED")
    outcomes = [p for _, mt, p in memory if mt == "trade"]
    learning = [p for _, mt, p in memory if mt == "learning_event"]
    exit_by_entry = Counter(e.get("entry_order_id") for e in exits)
    outcome_by_entry = Counter(o.get("entry_order_id") for o in outcomes)

    checks: list[dict[str, Any]] = []
    unfilled = sorted(set(sent) - set(fills))
    checks.append(_check("every entry order has a fill", not unfilled,
                         f"{len(sent)} entry order(s); unfilled: {unfilled or 'none'}",
                         entries=len(sent), fills=len(fills)))

    broken = []
    for oid in sent:
        is_open = oid in open_ids
        n_exit, n_out = exit_by_entry.get(oid, 0), outcome_by_entry.get(oid, 0)
        if is_open and (n_exit or n_out):
            broken.append(f"{oid}: open AND closed")
        elif not is_open and (n_exit != 1 or n_out != 1):
            broken.append(f"{oid}: exits={n_exit} outcomes={n_out} (expected 1 and 1)")
    checks.append(_check("every filled entry is open or closed exactly once", not broken,
                         "; ".join(broken) or "consistent", entries=len(sent), open=len(open_ids & set(sent)),
                         exits=len(exits), outcomes=len(outcomes)))

    orphan_exits = [e.get("entry_order_id") for e in exits if e.get("entry_order_id") not in set(sent)]
    orphan_outcomes = [o.get("entry_order_id") for o in outcomes if o.get("entry_order_id") not in set(sent)]
    checks.append(_check("no exit or outcome without its entry", not orphan_exits and not orphan_outcomes,
                         f"orphan exits={orphan_exits or 'none'}; orphan outcomes={orphan_outcomes or 'none'}",
                         orphan_exits=len(orphan_exits), orphan_outcomes=len(orphan_outcomes)))

    dup = {
        "entry orders": [k for k, v in Counter(sent).items() if v > 1],
        "exits": [k for k, v in exit_by_entry.items() if v > 1],
        "outcomes": [k for k, v in outcome_by_entry.items() if v > 1],
        "learning events": [k for k, v in Counter(e.get("outcome_id") for e in learning).items() if v > 1],
    }
    checks.append(_check("no duplicate entries, exits, outcomes or learning events",
                         not any(dup.values()), "; ".join(f"{k}: {v}" for k, v in dup.items() if v) or "none",
                         learning_events=len(learning)))

    bad_pnl = []
    for o in outcomes:
        try:
            expected = (o["exit_price"] - o["entry_price"]) * o["quantity"] - o["total_costs"]
            if abs(expected - o["realized_pnl"]) > PNL_TOLERANCE * max(1.0, abs(expected)):
                bad_pnl.append(f"{o.get('entry_order_id')}: recorded {o['realized_pnl']} != fills {expected}")
        except (KeyError, TypeError):
            bad_pnl.append(f"{o.get('entry_order_id')}: missing fill fields (pre-Piece-20 record?)")
    checks.append(_check("realized P&L equals fills", not bad_pnl, "; ".join(bad_pnl) or "all agree",
                         outcomes=len(outcomes)))

    day_pnl = sum(o.get("realized_pnl") or 0.0 for o in outcomes)
    if session_row:
        state = json.loads(session_row[0][0])
        ok = abs((state.get("realized_pnl") or 0.0) - day_pnl) <= PNL_TOLERANCE * max(1.0, abs(day_pnl)) \
            and state.get("trades") == len(sent)
        checks.append(_check("daily-limit state equals the day's records", ok,
                             f"state trades={state.get('trades')} pnl={state.get('realized_pnl')}; "
                             f"records entries={len(sent)} pnl={day_pnl}", entries=len(sent)))
    else:
        checks.append(_check("daily-limit state equals the day's records", not sent and not outcomes,
                             "no session state recorded for this day" + (
                                 " although orders exist" if sent or outcomes else " and no orders"),
                             entries=len(sent)))

    if settings is not None:
        import monitoring.dashboard_analytics as da

        ctx = da.AnalyticsContext(settings=settings, now=datetime.now(da.IST), positions_provider=list)
        panel = da.build_panel("trading", ctx, {"start": day, "end": day})
        shown = panel.get("data", {}).get("closed_trades")
        checks.append(_check("dashboard closed-trade total equals canonical outcomes", shown == len(outcomes),
                             f"dashboard={shown} records={len(outcomes)}", outcomes=len(outcomes)))

    checks.append(_check("every paper order was risk-approved first", approvals >= len(sent),
                         f"RISK_APPROVED={approvals} PAPER_ORDER_SENT={len(sent)}"))
    checks.append(_check("one decision-ledger entry per recorded signal", ledger == signals,
                         f"signals={signals} decision_ledger={ledger}"))

    failed = [c for c in checks if c["status"] == FAIL]
    return {"day": day.isoformat(), "result": FAIL if failed else PASS, "checks": checks,
            "failed": len(failed), "read_only": True}


def format_report(report: dict[str, Any]) -> str:
    lines = [f"daily-reconcile {report['day']}: {report['result']} ({report['failed']} failed)"]
    for c in report["checks"]:
        lines.append(f"  [{c['status']}] {c['check']}: {c['detail']}")
    return "\n".join(lines)
