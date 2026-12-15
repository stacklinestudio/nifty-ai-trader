"""Phase 2 Piece 21: SQLite backup and restore verification.

`backup_database` copies the live database through the SQLite online-backup
API from a READ-ONLY source connection into a NEW timestamped file (never
overwriting, never inside the repository), inside one read transaction so
the copy and the row counts describe the same snapshot. It then verifies the
copy (`PRAGMA integrity_check`, per-table row counts equal to the source) and
writes a JSON manifest with the SHA-256.

`restore_check` restores a backup into a fresh temporary directory (never
over production) and re-verifies integrity, row counts and the SHA-256
against the manifest, and reads back the recovery-critical state (open
positions, today's daily limits, canonical trade outcomes).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKUP_PREFIX = "nifty_ai_trader_backup_"


class BackupError(RuntimeError):
    pass


def _ro(path: Path) -> sqlite3.Connection:
    if not Path(path).is_file():
        raise BackupError(f"database not found: {Path(path).name}")
    return sqlite3.connect(f"file:{Path(path).resolve().as_posix()}?mode=ro", uri=True)


def _tables(conn: sqlite3.Connection) -> list[str]:
    return sorted(r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"))


def table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {t: int(conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]) for t in _tables(conn)}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _inside_repo(path: Path) -> bool:
    try:
        path.resolve().relative_to(REPO_ROOT)
        return True
    except ValueError:
        return False


def backup_database(source: Path, dest_dir: Path, now: datetime) -> dict[str, Any]:
    dest_dir = Path(dest_dir)
    if _inside_repo(dest_dir):
        raise BackupError("refusing to write a backup inside the repository; choose a directory outside it")
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / f"{BACKUP_PREFIX}{now.strftime('%Y%m%dT%H%M%S')}.db"
    if target.exists():
        raise BackupError(f"refusing to overwrite existing backup {target.name}")
    src = _ro(Path(source))
    try:
        src.execute("BEGIN")  # one consistent read snapshot for counts + copy
        source_counts = table_counts(src)
        with open(target, "xb"):
            pass  # exclusive create: never overwrite
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
        src.execute("COMMIT")
    finally:
        src.close()
    check = verify_copy(target, source_counts)
    manifest = {
        "backup_file": target.name, "created_at": now.isoformat(), "source_file": Path(source).name,
        "sha256": sha256_file(target), "table_counts": source_counts, **check,
    }
    manifest_path = target.with_suffix(".manifest.json")
    with open(manifest_path, "x", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2, sort_keys=True)
    return {**manifest, "backup_path": str(target), "manifest_path": str(manifest_path)}


def verify_copy(path: Path, expected_counts: dict[str, int]) -> dict[str, Any]:
    conn = _ro(path)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        counts = table_counts(conn)
    finally:
        conn.close()
    mismatches = {t: {"expected": expected_counts.get(t), "copy": counts.get(t)}
                  for t in sorted(set(expected_counts) | set(counts)) if expected_counts.get(t) != counts.get(t)}
    return {"integrity_check": integrity, "counts_match": not mismatches, "count_mismatches": mismatches,
            "verified": integrity == "ok" and not mismatches}


def restore_check(backup_path: Path, trading_day: str | None = None, work_dir: Path | None = None) -> dict[str, Any]:
    backup_path = Path(backup_path)
    manifest_path = backup_path.with_suffix(".manifest.json")
    if not manifest_path.is_file():
        raise BackupError("manifest not found next to the backup; restore-check needs it")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    sha_ok = sha256_file(backup_path) == manifest["sha256"]
    restore_dir = Path(work_dir) if work_dir else Path(tempfile.mkdtemp(prefix="nifty_restore_check_"))
    restore_dir.mkdir(parents=True, exist_ok=True)
    restored = restore_dir / "restored.db"
    if restored.exists():
        raise BackupError("refusing to overwrite an existing restore target")
    shutil.copyfile(backup_path, restored)
    check = verify_copy(restored, manifest["table_counts"])
    state = recovery_state(restored, trading_day)
    return {"restored_path": str(restored), "sha256_matches_manifest": sha_ok, **check, "recovery_state": state,
            "passed": sha_ok and check["verified"]}


def recovery_state(db_path: Path, trading_day: str | None) -> dict[str, Any]:
    """The state a restart needs, read back from a (restored) copy."""
    conn = _ro(db_path)
    try:
        tables = set(_tables(conn))
        open_positions = sorted(r[0] for r in conn.execute("SELECT order_id FROM open_positions")) \
            if "open_positions" in tables else []
        session = None
        if trading_day and "daily_metrics" in tables:
            row = conn.execute("SELECT payload FROM daily_metrics WHERE date=?", (trading_day,)).fetchone()
            session = json.loads(row[0]) if row else None
        outcomes = [json.loads(r[0]) for r in conn.execute(
            "SELECT payload FROM learning_memory WHERE memory_type='trade' ORDER BY timestamp")] \
            if "learning_memory" in tables else []
    finally:
        conn.close()
    return {"open_position_order_ids": open_positions, "session_state": session,
            "trade_outcomes": len(outcomes),
            "trade_outcome_keys": sorted((o.get("entry_order_id") or "", o.get("realized_pnl")) for o in outcomes)}
