"""Phase 2 Piece 13, Requirement D layer 3 / H: knowledge/
obsidian_knowledge_writer.py."""

from __future__ import annotations

from datetime import datetime

from config import IST
from integrations.obsidian import ObsidianExporter
from knowledge.obsidian_knowledge_writer import (
    KNOWLEDGE_NOTE_EXPORT_MEMORY_TYPE,
    write_knowledge_note,
    write_knowledge_notes,
)
from knowledge.schema import ENTITY_TRADE_OUTCOME, build_knowledge_note
from learning.memory import MemoryStore

NOW = datetime(2026, 9, 10, tzinfo=IST)


def _note(entity_id: str = "outcome-1") -> object:
    return build_knowledge_note(
        entity_type=ENTITY_TRADE_OUTCOME, entity_id=entity_id, source_record_ids=(entity_id,),
        title="T", body="real body", now=NOW,
    )


def test_a_real_write_against_a_real_configured_vault_succeeds(tmp_path):
    exporter = ObsidianExporter(str(tmp_path))
    note = _note()

    path = write_knowledge_note(exporter, note, NOW)

    assert path is not None
    assert path.exists()
    assert note.content_hash in path.read_text(encoding="utf-8")
    assert "08-Knowledge" in str(path)


def test_the_same_entity_written_twice_produces_the_same_real_path():
    """Requirement C: repeated export resolves to the same real note
    location -- a stable link, never a new timestamped file each time."""
    import tempfile

    with tempfile.TemporaryDirectory() as vault:
        exporter = ObsidianExporter(vault)
        note = _note()

        first = write_knowledge_note(exporter, note, NOW)
        second = write_knowledge_note(exporter, note, datetime(2099, 1, 1, tzinfo=IST))

        assert first == second


def test_an_unconfigured_vault_returns_none_never_raises():
    exporter = ObsidianExporter("")  # real, unconfigured -- ObsidianExporter.root is None

    path = write_knowledge_note(exporter, _note(), NOW)

    assert path is None


def test_write_knowledge_notes_continues_past_one_unconfigured_vault():
    exporter = ObsidianExporter("")

    written = write_knowledge_notes(exporter, [_note("a"), _note("b")], NOW)

    assert written == []  # honest: nothing was actually written


def test_a_real_write_records_a_real_audit_entry(tmp_path):
    exporter = ObsidianExporter(str(tmp_path))
    memory = MemoryStore(tmp_path / "memory.db")
    note = _note()

    write_knowledge_note(exporter, note, NOW, memory=memory)

    audits = memory.recent(memory_type=KNOWLEDGE_NOTE_EXPORT_MEMORY_TYPE, limit=10)
    assert len(audits) == 1
    assert audits[0]["payload"]["entity_id"] == note.entity_id
    assert audits[0]["payload"]["content_hash"] == note.content_hash
    assert audits[0]["payload"]["written"] is True


def test_a_failed_write_records_an_honest_not_written_audit_entry(tmp_path):
    """Requirement G: never a fake 'success' record for a failed write."""
    exporter = ObsidianExporter("")  # unconfigured -- real write will not happen
    memory = MemoryStore(tmp_path / "memory.db")
    note = _note()

    write_knowledge_note(exporter, note, NOW, memory=memory)

    audits = memory.recent(memory_type=KNOWLEDGE_NOTE_EXPORT_MEMORY_TYPE, limit=10)
    assert len(audits) == 1
    assert audits[0]["payload"]["written"] is False
    assert audits[0]["payload"]["path"] is None


def test_audit_recording_failure_never_prevents_a_real_successful_write(tmp_path):
    """Requirement H: note-writing failure/audit failure never stops
    the underlying real write."""
    exporter = ObsidianExporter(str(tmp_path))

    class _BrokenMemory:
        def append(self, *args, **kwargs):
            raise RuntimeError("simulated real MemoryStore failure")

    path = write_knowledge_note(exporter, _note(), NOW, memory=_BrokenMemory())

    assert path is not None
    assert path.exists()


def test_knowledge_writer_never_touches_any_existing_01_to_07_vault_section(tmp_path):
    """Requirement D: a new, separate vault section -- never collides
    with or renames any real section this project already writes."""
    exporter = ObsidianExporter(str(tmp_path))

    path = write_knowledge_note(exporter, _note(), NOW)

    existing_sections = {"01-Market-Knowledge", "03-Risk", "04-Data", "05-Research", "06-Trades", "07-Learning"}
    assert not any(section in str(path) for section in existing_sections)
