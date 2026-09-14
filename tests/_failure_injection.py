"""Phase 2 Piece 12: reusable, deterministic failure-injection helpers.

Not a test module itself -- no `test_` prefix, so pytest does not
collect this file. Imported by tests/test_reliability_*.py the same
way this project's existing convention already reuses helper functions
across test files (e.g. tests.test_strategy_registry._seed_evaluation).

Every helper here injects a REAL failure mode against REAL objects
(a real competing SQLite connection genuinely holding a real lock, a
real corrupted row written to a real database file, a real subclassed
Database method raising a real exception) -- never a bare Mock/patch
standing in for behavior that was never verified to be realistic.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from storage.database import Database


class Clock:
    """A real, deterministic, injectable clock. Every orchestrator/
    database call in this project already accepts an explicit `now`/
    `today` rather than reading the real wall clock internally (see
    execution/session_state.py's own module docstring for why) -- this
    class exists so one test can walk through several sequential real
    timestamps (e.g. across a simulated restart) without hand-computing
    each one, and without ever calling datetime.now() for real."""

    def __init__(self, start: datetime) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, **kwargs: float) -> datetime:
        self._now = self._now + timedelta(**kwargs)
        return self._now


class FailingDatabase(Database):
    """A real `Database` subclass that raises a real, caller-chosen
    exception the Nth real call (1-indexed) to a named real method,
    then behaves completely normally on every other call -- including
    every other call to every OTHER method, and every call to the SAME
    method before/after the Nth. Every non-injected call still hits the
    real sqlite3 file; nothing here mocks away real persistence
    behavior."""

    def __init__(
        self,
        path: Path,
        fail_method: str,
        fail_on_call: int = 1,
        exception: Exception | None = None,
    ) -> None:
        super().__init__(path)
        self._fail_method = fail_method
        self._fail_on_call = fail_on_call
        self._exception = exception or sqlite3.OperationalError("database is locked")
        self._call_counts: dict[str, int] = {}

    def _maybe_fail(self, method_name: str) -> None:
        self._call_counts[method_name] = self._call_counts.get(method_name, 0) + 1
        if method_name == self._fail_method and self._call_counts[method_name] == self._fail_on_call:
            raise self._exception

    def save_open_position(self, *args: Any, **kwargs: Any) -> None:
        self._maybe_fail("save_open_position")
        return super().save_open_position(*args, **kwargs)

    def close_open_position(self, *args: Any, **kwargs: Any) -> None:
        self._maybe_fail("close_open_position")
        return super().close_open_position(*args, **kwargs)

    def save_session_state(self, *args: Any, **kwargs: Any) -> None:
        self._maybe_fail("save_session_state")
        return super().save_session_state(*args, **kwargs)

    def save_decision_ledger_entry(self, *args: Any, **kwargs: Any) -> None:
        self._maybe_fail("save_decision_ledger_entry")
        return super().save_decision_ledger_entry(*args, **kwargs)

    def save_signal(self, *args: Any, **kwargs: Any) -> None:
        self._maybe_fail("save_signal")
        return super().save_signal(*args, **kwargs)

    def save_event(self, *args: Any, **kwargs: Any) -> None:
        self._maybe_fail("save_event")
        return super().save_event(*args, **kwargs)


@contextmanager
def real_sqlite_exclusive_lock(db_path: Path):
    """Holds a REAL, genuine SQLite lock against `db_path` for the
    duration of the `with` block, via a second real connection issuing
    a real `BEGIN EXCLUSIVE` -- not a mocked exception. Any other real
    connection attempting a write against the same file while this is
    held genuinely raises sqlite3.OperationalError('database is
    locked'), the real SQLite failure mode file-lock contention would
    produce in production (Step 4's own SQLite-specific note). Note:
    `storage/database.py` never overrides sqlite3's own default 5-second
    busy-timeout (out of scope to change here -- that is production
    connection behavior), so a test using this genuinely waits up to a
    few real seconds for that real timeout to fire; this is a bounded,
    deterministic wait caused by real SQLite behavior, not a sleep this
    piece introduced."""
    conn = sqlite3.connect(str(db_path), timeout=0.5)
    conn.execute("BEGIN EXCLUSIVE")
    try:
        yield conn
    finally:
        conn.rollback()
        conn.close()


def corrupt_json_row(
    db_path: Path, table: str, id_column: str, id_value: Any, payload_column: str = "payload"
) -> None:
    """Directly overwrites a real, already-persisted row's payload
    column with genuinely invalid JSON -- simulating a real partial
    write / disk corruption against real, on-disk data, not a
    synthetic in-memory object."""
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            f"UPDATE {table} SET {payload_column} = ? WHERE {id_column} = ?",
            ("{not valid json", id_value),
        )


def row_count(db_path: Path, table: str) -> int:
    """A real, direct row count against the real database file --
    the same technique this project's own production-DB-safety proofs
    already use in every prior piece's completion report."""
    with sqlite3.connect(str(db_path)) as conn:
        (count,) = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    return count
