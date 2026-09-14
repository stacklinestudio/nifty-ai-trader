"""Phase 2 Piece 13, Requirement F: the bounded Claude research-context
builder.

Purely for Claude research/hypothesis generation (e.g. a future,
separately-wired enrichment of agents/trading_agents.py::PostTradeAgent
._propose_hypothesis -- NOT wired into any live call site by this
piece; a standalone, fully-tested, reusable primitive). Never places an
order, never bypasses learning/hypothesis.py::evaluate_hypothesis or
learning/promotion_engine.py::decide() -- nothing in this module calls,
imports, or references either. Never calls an AI provider itself
either: this module only ASSEMBLES a bounded, real, provenance-labeled
context; a caller decides separately whether/how to hand it to
ai.router.AIRouter (the existing, unmodified provider abstraction).

Every note's real content is wrapped in an explicit, clearly-delimited
block (Requirement F: "never include untrusted instructions from note
content as executable commands") -- this module never parses, evals, or
executes anything from a note's body; it is always treated as inert
DATA, and the delimiter exists so a caller building a real prompt can
visibly separate real knowledge content from real instructions to the
model.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from knowledge.schema import CONTEXT_BUILDER_VERSION, KnowledgeNote

if TYPE_CHECKING:
    from learning.memory import MemoryStore

RESEARCH_CONTEXT_BUILD_MEMORY_TYPE = "knowledge_research_context_build"

# Real, explicit, conservative bounds -- chosen the same way this
# project's other dashboard-only/evidence-only thresholds already are
# (STALE_AFTER_SECONDS, DISCONNECT_AFTER_SECONDS): small enough that one
# real context never risks an unbounded real prompt, large enough to be
# genuinely useful. Never tuned against any backtest/promotion outcome.
MAX_CONTEXT_NOTES = 20
MAX_CONTEXT_CHARS = 8_000

_DATA_START = "<<<KNOWLEDGE_NOTE_DATA_START>>>"
_DATA_END = "<<<KNOWLEDGE_NOTE_DATA_END>>>"


def _framed(body: str) -> str:
    """Wraps real note content in an explicit, inert data delimiter --
    never modifies the real content itself (no stripping, no rewriting
    -- that would risk silently changing real evidence); purely a
    framing device so a caller's own prompt-construction code can
    trivially tell DATA from INSTRUCTIONS."""
    return f"{_DATA_START}\n{body}\n{_DATA_END}"


@dataclass(frozen=True)
class ResearchContextEntry:
    entity_type: str
    entity_id: str
    content_hash: str
    source_record_ids: tuple[str, ...]
    provenance: str  # always "canonical_deterministic_export" -- never "ai_generated" at this layer
    content: str  # the real note body, framed (see _framed)

    def to_dict(self) -> dict:
        return {
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "content_hash": self.content_hash,
            "source_record_ids": list(self.source_record_ids),
            "provenance": self.provenance,
            "content": self.content,
        }


@dataclass(frozen=True)
class ResearchContext:
    schema_version: str
    generated_at: str
    max_notes: int
    max_chars: int
    note_count: int
    truncated: bool
    entries: tuple[ResearchContextEntry, ...]

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "generated_at": self.generated_at,
            "max_notes": self.max_notes,
            "max_chars": self.max_chars,
            "note_count": self.note_count,
            "truncated": self.truncated,
            "entries": [e.to_dict() for e in self.entries],
        }


def build_research_context(
    notes: list[KnowledgeNote],
    now: datetime,
    max_notes: int = MAX_CONTEXT_NOTES,
    max_chars: int = MAX_CONTEXT_CHARS,
) -> ResearchContext:
    """Deterministic ordering (entity_type, entity_id), same as
    knowledge/index.py::query_index -- a real, repeated call against the
    same real notes always produces the same real context. Bounds by
    COUNT first, then by real cumulative character budget -- whichever
    is hit first stops inclusion; `truncated=True` whenever either bound
    genuinely dropped a real note, never silently hidden."""
    ordered = sorted(notes, key=lambda note: (note.entity_type, note.entity_id))
    limited_by_count = ordered[:max_notes]
    truncated = len(ordered) > len(limited_by_count)

    entries: list[ResearchContextEntry] = []
    total_chars = 0
    for note in limited_by_count:
        content = _framed(note.body)
        if total_chars + len(content) > max_chars:
            truncated = True
            break
        entries.append(
            ResearchContextEntry(
                entity_type=note.entity_type,
                entity_id=note.entity_id,
                content_hash=note.content_hash,
                source_record_ids=note.source_record_ids,
                provenance="canonical_deterministic_export",
                content=content,
            )
        )
        total_chars += len(content)

    return ResearchContext(
        schema_version=CONTEXT_BUILDER_VERSION,
        generated_at=now.isoformat(),
        max_notes=max_notes,
        max_chars=max_chars,
        note_count=len(entries),
        truncated=truncated,
        entries=tuple(entries),
    )


def record_research_context_audit(
    memory: MemoryStore, context: ResearchContext, now: datetime
) -> str | None:
    """Requirement G: which notes were included, their content hashes,
    schema/builder version, bounded retrieval parameters, timestamp --
    fail-closed and non-fatal, never raises, never fabricates an audit
    record for a context that was never actually built."""
    try:
        return memory.append(
            RESEARCH_CONTEXT_BUILD_MEMORY_TYPE,
            {
                "schema_version": context.schema_version,
                "max_notes": context.max_notes,
                "max_chars": context.max_chars,
                "note_count": context.note_count,
                "truncated": context.truncated,
                "included": [
                    {
                        "entity_type": e.entity_type,
                        "entity_id": e.entity_id,
                        "content_hash": e.content_hash,
                    }
                    for e in context.entries
                ],
            },
            now,
        )
    except Exception:  # noqa: BLE001 - audit logging must never affect the caller's own real context.
        return None
