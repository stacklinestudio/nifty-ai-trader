"""Phase 2 Piece 13, Requirement E: the read-only knowledge index.

Queries an already-built, in-memory list of real KnowledgeNote objects
-- this module never performs any filesystem traversal or read of its
own, and never touches any live trading state -- confirmed by this
piece's own structural test, the same technique
tests/test_obsidian_write_only.py already established. Pure, bounded,
deterministic: the same real input list and query always produce the
same real output list, in the same real order.
"""

from __future__ import annotations

from dataclasses import dataclass

from knowledge.schema import INDEX_VERSION, KnowledgeNote

# A real, explicit hard cap -- a caller-requested `limit` above this is
# silently clamped, never honored, so a single real query can never
# return an unbounded result set regardless of what a caller asks for.
MAX_INDEX_LIMIT = 200
DEFAULT_INDEX_LIMIT = 50


@dataclass(frozen=True)
class IndexQuery:
    entity_type: str | None = None
    entity_id: str | None = None
    status: str | None = None
    tag_filters: dict[str, str] | None = None  # e.g. {"regime": "TREND_UP"}, {"strategy_id": "..."}
    limit: int = DEFAULT_INDEX_LIMIT

    def bounded_limit(self) -> int:
        return max(0, min(self.limit, MAX_INDEX_LIMIT))


@dataclass(frozen=True)
class IndexResult:
    index_version: str
    query: IndexQuery
    total_matched: int  # real count BEFORE the bound was applied -- so a caller can tell "0 results" apart from "47 results, only 50 returned, none clipped"
    returned: tuple[KnowledgeNote, ...]

    @property
    def truncated(self) -> bool:
        return self.total_matched > len(self.returned)


def _matches(note: KnowledgeNote, query: IndexQuery) -> bool:
    if query.entity_type is not None and note.entity_type != query.entity_type:
        return False
    if query.entity_id is not None and note.entity_id != query.entity_id:
        return False
    if query.status is not None and note.status != query.status:
        return False
    if query.tag_filters:
        for key, value in query.tag_filters.items():
            if note.tags.get(key) != value:
                return False
    return True


def query_index(notes: list[KnowledgeNote], query: IndexQuery) -> IndexResult:
    """Deterministic ordering: (entity_type, entity_id) -- a real, total
    order over the two fields every note always has, never insertion
    order (which would silently depend on caller iteration order) and
    never `created_at` (which would silently depend on wall-clock
    timing). Explicit missing/empty result: `IndexResult.returned == ()`
    with `total_matched == 0` when nothing real matches -- never
    raises, never fabricates a placeholder note."""
    matched = sorted(
        (note for note in notes if _matches(note, query)),
        key=lambda note: (note.entity_type, note.entity_id),
    )
    bounded = query.bounded_limit()
    return IndexResult(
        index_version=INDEX_VERSION,
        query=query,
        total_matched=len(matched),
        returned=tuple(matched[:bounded]),
    )
