"""Phase 2 Piece 13, Requirement D layer 3: the Obsidian filesystem
writer -- a thin, optional wrapper around the existing, unmodified
integrations/obsidian.py::ObsidianExporter.export_markdown. Writes real
KnowledgeNote objects (already built by knowledge/entity_notes.py) under
a new, separate vault section ("08-Knowledge/<entity_type>/<slug>.md"),
never touching or renaming any existing 01-07 section this project
already writes.

Requirement H: a real write failure (vault not configured, a real
OSError) already returns None from export_markdown -- inherited
unchanged, never re-raised here. Requirement G: every real write
attempt (success or failure) is recorded as a real, honest audit record
via the existing MemoryStore append-only mechanism (a new memory_type,
not a new SQL table) -- an audit record for a note that could not be
written still records that fact, real and undecorated; never a fake
"success" record for a failed write.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from knowledge.schema import EXPORTER_VERSION, KnowledgeNote
from monitoring.logger import configure_logger

if TYPE_CHECKING:
    from integrations.obsidian import ObsidianExporter
    from learning.memory import MemoryStore

logger = configure_logger(__name__)

KNOWLEDGE_NOTE_EXPORT_MEMORY_TYPE = "knowledge_note_export"
KNOWLEDGE_SECTION_PREFIX = "08-Knowledge"


def render_note_markdown(note: KnowledgeNote) -> str:
    """Real, deterministic markdown -- the note's own real body plus a
    real, visible metadata footer (schema_version/entity_id/
    content_hash/source_record_ids) so a human (or a future reader)
    browsing the vault can see exactly which real canonical record(s)
    produced this note, without needing to trust prose alone."""
    footer = (
        "\n---\n"
        f"- schema_version: {note.schema_version}\n"
        f"- entity_type: {note.entity_type}\n"
        f"- entity_id: {note.entity_id}\n"
        f"- content_hash: {note.content_hash}\n"
        f"- source_record_ids: {', '.join(note.source_record_ids)}\n"
        f"- generated_by: {note.generated_by}\n"
        f"- created_at: {note.created_at}\n"
    )
    if note.links:
        footer += f"- links: {', '.join(note.links)}\n"
    return note.body + footer


def write_knowledge_note(
    exporter: ObsidianExporter,
    note: KnowledgeNote,
    now: datetime,
    memory: MemoryStore | None = None,
) -> Path | None:
    """Never raises. Returns the real written path, or None when the
    vault is unconfigured/unavailable or the real write genuinely
    failed -- exactly ObsidianExporter.export_markdown's own existing
    contract, unchanged. Audit recording (when `memory` is supplied) is
    itself fail-closed and non-fatal -- a MemoryStore failure here must
    never make a successful vault write look like it failed, and vice
    versa."""
    category = f"{KNOWLEDGE_SECTION_PREFIX}/{note.entity_type}"
    path = exporter.export_markdown(category, note.stable_slug(), render_note_markdown(note))
    if memory is not None:
        try:
            memory.append(
                KNOWLEDGE_NOTE_EXPORT_MEMORY_TYPE,
                {
                    "exporter_version": EXPORTER_VERSION,
                    "entity_type": note.entity_type,
                    "entity_id": note.entity_id,
                    "content_hash": note.content_hash,
                    "source_record_ids": list(note.source_record_ids),
                    "schema_version": note.schema_version,
                    "written": path is not None,
                    "path": str(path) if path else None,
                },
                now,
            )
        except Exception as exc:  # noqa: BLE001 - audit logging must never affect the real write's own outcome.
            logger.warning("knowledge_note_export_audit_failed error=%s: %s", type(exc).__name__, exc)
    return path


def write_knowledge_notes(
    exporter: ObsidianExporter,
    notes: list[KnowledgeNote],
    now: datetime,
    memory: MemoryStore | None = None,
) -> list[Path]:
    """Writes each real note independently -- one real failure (a
    locked file, a missing directory permission) never prevents the
    rest from being attempted. Returns only the real, successfully
    written paths."""
    written: list[Path] = []
    for note in notes:
        path = write_knowledge_note(exporter, note, now, memory)
        if path is not None:
            written.append(path)
    return written
