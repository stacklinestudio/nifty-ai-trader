"""Phase 2 Piece 13, Requirement A: the versioned knowledge schema.

`KnowledgeNote` is the one canonical shape every entity note (Requirement
B) is built into -- deterministic serialization, a stable `entity_id`
derived from the real canonical record's own existing id (never a fresh
uuid4 minted here, which would make repeated export of the SAME real
entity produce a DIFFERENT note each time), and a `content_hash`
computed ONLY from the real, canonical-derived `body` -- never from
`created_at` or anything else that legitimately varies between two
exports of the identical real source data. This is what makes
Requirement C's guarantee ("repeated export of the same entity produces
identical content") checkable: two notes built from the same real
source record have the same `content_hash` even if built at two
different real wall-clock moments.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

SCHEMA_VERSION = "knowledge_schema_v1"
EXPORTER_VERSION = "knowledge_exporter_v1"
INDEX_VERSION = "knowledge_index_v1"
CONTEXT_BUILDER_VERSION = "knowledge_research_context_v1"

ENTITY_TRADE_OUTCOME = "trade_outcome"
ENTITY_LOSING_TRADE = "losing_trade"
ENTITY_HYPOTHESIS = "hypothesis"
ENTITY_EXPERIMENT = "experiment"
ENTITY_REGIME = "regime"
ENTITY_STRATEGY_VERSION = "strategy_version"
ENTITY_PROMOTION_DECISION = "promotion_decision"
ENTITY_SYSTEM_INCIDENT = "system_incident"

ENTITY_TYPES = (
    ENTITY_TRADE_OUTCOME,
    ENTITY_LOSING_TRADE,
    ENTITY_HYPOTHESIS,
    ENTITY_EXPERIMENT,
    ENTITY_REGIME,
    ENTITY_STRATEGY_VERSION,
    ENTITY_PROMOTION_DECISION,
    ENTITY_SYSTEM_INCIDENT,
)

_SLUG_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _slugify(value: str) -> str:
    """A real, deterministic, filesystem-safe transform -- never a hash
    of the id (which would make the exported filename unreadable and
    unstable-looking to a human browsing the vault); the real id's own
    characters are kept wherever safe."""
    return _SLUG_UNSAFE.sub("-", value).strip("-") or "unknown"


@dataclass(frozen=True)
class KnowledgeNote:
    schema_version: str
    entity_type: str
    entity_id: str
    created_at: str
    source_record_ids: tuple[str, ...]
    content_hash: str
    generated_by: str
    links: tuple[str, ...]
    title: str
    body: str
    status: str | None = None
    confidence: float | None = None
    tags: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "created_at": self.created_at,
            "source_record_ids": list(self.source_record_ids),
            "content_hash": self.content_hash,
            "generated_by": self.generated_by,
            "links": list(self.links),
            "title": self.title,
            "body": self.body,
            "status": self.status,
            "confidence": self.confidence,
            "tags": dict(self.tags),
        }

    def stable_slug(self) -> str:
        """A real, deterministic filesystem name -- the SAME real
        entity_type/entity_id always produces the SAME slug, which is
        what makes Requirement C's stable wiki-links possible: a link
        built from entity_type/entity_id resolves to the same real note
        path every time, never a timestamp-based name that would
        silently break on re-export."""
        return f"{_slugify(self.entity_type)}__{_slugify(self.entity_id)}"

    def wiki_link(self) -> str:
        """A real Obsidian `[[...]]` wiki-link using the stable slug --
        never the note's title (which can legitimately change wording
        without the underlying real entity changing) and never a
        timestamp."""
        return f"[[{self.stable_slug()}]]"


def build_knowledge_note(
    *,
    entity_type: str,
    entity_id: str,
    source_record_ids: tuple[str, ...],
    title: str,
    body: str,
    now: datetime,
    generated_by: str = EXPORTER_VERSION,
    links: tuple[str, ...] = (),
    status: str | None = None,
    confidence: float | None = None,
    tags: dict[str, str] | None = None,
) -> KnowledgeNote:
    """The one real place `content_hash` is computed -- always from
    `body` alone (real canonical-derived markdown content), so it is
    reproducible for the same real source data regardless of when this
    function is called."""
    if entity_type not in ENTITY_TYPES:
        raise ValueError(f"unknown entity_type {entity_type!r} -- not one of {ENTITY_TYPES}")
    content_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return KnowledgeNote(
        schema_version=SCHEMA_VERSION,
        entity_type=entity_type,
        entity_id=entity_id,
        created_at=now.isoformat(),
        source_record_ids=source_record_ids,
        content_hash=content_hash,
        generated_by=generated_by,
        links=links,
        title=title,
        body=body,
        status=status,
        confidence=confidence,
        tags=dict(tags or {}),
    )
