"""Phase 2 Piece 15: bounded, read-only, as-of-aware knowledge retrieval
for Claude research/hypothesis generation ONLY.

Where the knowledge comes from (audit finding, Piece 15 Phase A): no
runtime index is ever populated -- Piece 14 exports notes write-only to
Obsidian plus a hash-only audit ledger, and no KnowledgeIndexRegistry is
held anywhere. So this module never reads the vault or any file. It
MATERIALIZES notes from the canonical MemoryStore records ("trade",
"experiment", "promotion_evaluation") through Piece 13's own unchanged
builders (knowledge/entity_notes.py), then filters them in memory. All
access to canonical storage is a bounded SELECT via MemoryStore.recent;
nothing is ever written, updated, or deleted.

Temporal integrity (no look-ahead):
- A candidate's `event_time` is the canonical record's persistence time
  (MemoryStore row timestamp) -- the moment the fact became knowable.
  A trade outcome therefore does not exist before its canonical record
  was persisted.
- A materialized note's `created_at` is set to that same event time, so
  "note creation time <= as_of" holds by construction; for externally
  supplied candidates both are checked independently.
- Inclusion requires event_time < as_of (strict) AND created_at <= as_of.
- Missing, unparseable or timezone-naive timestamps EXCLUDE the
  candidate (fail closed) and are counted, never guessed.
- `exclude_entity_ids` removes any candidate whose entity_id or any
  source_record_id matches -- used to drop the CURRENT trade's own
  records in addition to the as-of cut-off (belt and braces).

Hard limits live here (retrieval) and in knowledge/research_context.py
(packaging). Caller-supplied values can only lower them.

Never: places orders, approves risk, touches execution, calls an AI
provider, decides promotion, reads a file, evals/execs content.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from knowledge.entity_notes import (
    build_experiment_note,
    build_hypothesis_note,
    build_losing_trade_note,
    build_promotion_decision_note,
    build_trade_outcome_note,
)
from knowledge.research_context import (
    EVIDENCE_AI_INTERPRETATION,
    EVIDENCE_CANONICAL_FACT,
    EVIDENCE_CLASSES,
    MAX_CONTEXT_CHARS,
    MAX_CONTEXT_NOTES,
    MAX_NOTE_CHARS,
    MAX_NOTES_PER_ENTITY_TYPE,
    KnowledgeResearchContext,
    package_knowledge_context,
    unavailable_knowledge_context,
)
from knowledge.schema import (
    ENTITY_EXPERIMENT,
    ENTITY_HYPOTHESIS,
    ENTITY_LOSING_TRADE,
    ENTITY_TYPES,
    INDEX_VERSION,
    KnowledgeNote,
)

RETRIEVAL_VERSION = "knowledge_research_retrieval_v1"

# Hard retrieval limits (documented; internal constants only).
MAX_RETRIEVED_CANDIDATES = 50  # after filtering, before final context selection
CANONICAL_SOURCE_LOOKBACK = 200  # newest rows read per canonical memory_type

# Re-exported so callers/tests see every limit in one place.
RESEARCH_CONTEXT_LIMITS = {
    "max_notes": MAX_CONTEXT_NOTES,
    "max_notes_per_entity_type": MAX_NOTES_PER_ENTITY_TYPE,
    "max_total_chars": MAX_CONTEXT_CHARS,
    "max_note_chars": MAX_NOTE_CHARS,
    "max_retrieved_candidates": MAX_RETRIEVED_CANDIDATES,
    "canonical_source_lookback": CANONICAL_SOURCE_LOOKBACK,
}

# Canonical MemoryStore memory_type names, mirrored (not imported) so this
# module never imports the trade/promotion machinery that writes them.
# tests/test_knowledge_research_retrieval.py asserts they still match.
TRADE_MEMORY_TYPE = "trade"
EXPERIMENT_MEMORY_TYPE = "experiment"
PROMOTION_EVALUATION_MEMORY_TYPE = "promotion_evaluation"

PROVENANCE_CANONICAL_MEMORY = "canonical_memory_store_record"

EXCLUDED_MISSING_TIMESTAMP = "missing_timestamp"
EXCLUDED_UNPARSEABLE_TIMESTAMP = "unparseable_or_naive_timestamp"
EXCLUDED_AT_OR_AFTER_AS_OF = "event_at_or_after_as_of"
EXCLUDED_CREATED_AFTER_AS_OF = "created_after_as_of"
EXCLUDED_BEFORE_WINDOW = "before_window_start"
EXCLUDED_ENTITY_ID = "explicitly_excluded_entity"
EXCLUDED_INVALID_CANDIDATE = "invalid_candidate"

SUPPORTED_FILTERS = (
    "entity_types",
    "entity_ids",
    "regime",
    "setup_type",
    "hypothesis_id",
    "experiment_id",
    "outcome_status",
    "losing_trades_only",
    "window_start",
    "exclude_entity_ids",
)


class UnsupportedFilterError(ValueError):
    """A filter the canonical note metadata cannot back -- rejected
    explicitly, never silently ignored or inferred."""


class CanonicalMemoryReader(Protocol):
    def recent(self, memory_type: str | None = None, limit: int = 20) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class KnowledgeCandidate:
    note: KnowledgeNote
    event_time: str | None
    evidence_class: str
    provenance: str


def _parse_aware(value: Any) -> datetime | None:
    """Timezone-aware datetime, or None for anything missing, malformed
    or naive (naive timestamps are unreliable -- excluded, not guessed)."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


@dataclass(frozen=True)
class ResearchRetrievalQuery:
    as_of: datetime
    entity_types: tuple[str, ...] = ()
    entity_ids: tuple[str, ...] = ()
    regime: str | None = None
    setup_type: str | None = None
    hypothesis_id: str | None = None
    experiment_id: str | None = None
    outcome_status: str | None = None
    losing_trades_only: bool = False
    window_start: datetime | None = None
    exclude_entity_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if _parse_aware(self.as_of) is None:
            raise ValueError("as_of must be an explicit, timezone-aware datetime")
        if self.window_start is not None and _parse_aware(self.window_start) is None:
            raise ValueError("window_start must be timezone-aware when supplied")
        for entity_type in self.entity_types:
            if entity_type not in ENTITY_TYPES:
                raise UnsupportedFilterError(f"unknown entity_type {entity_type!r}")

    @classmethod
    def from_filters(cls, as_of: datetime, filters: dict[str, Any]) -> ResearchRetrievalQuery:
        unknown = sorted(set(filters) - set(SUPPORTED_FILTERS))
        if unknown:
            raise UnsupportedFilterError(
                f"unsupported retrieval filter(s) {unknown}; supported: {list(SUPPORTED_FILTERS)}"
            )
        kwargs = dict(filters)
        for key in ("entity_types", "entity_ids", "exclude_entity_ids"):
            if key in kwargs:
                kwargs[key] = tuple(sorted(str(v) for v in kwargs[key]))
        if isinstance(kwargs.get("window_start"), str):
            parsed = _parse_aware(kwargs["window_start"])
            if parsed is None:
                raise ValueError("window_start must be a timezone-aware ISO timestamp")
            kwargs["window_start"] = parsed
        return cls(as_of=as_of, **kwargs)

    def filters_dict(self) -> dict[str, Any]:
        """Deterministic, JSON-safe record of every active filter (as_of
        is recorded separately)."""
        out: dict[str, Any] = {}
        if self.entity_types:
            out["entity_types"] = sorted(self.entity_types)
        if self.entity_ids:
            out["entity_ids"] = sorted(self.entity_ids)
        for key in ("regime", "setup_type", "hypothesis_id", "experiment_id", "outcome_status"):
            value = getattr(self, key)
            if value is not None:
                out[key] = value
        if self.losing_trades_only:
            out["losing_trades_only"] = True
        if self.window_start is not None:
            out["window_start"] = self.window_start.isoformat()
        if self.exclude_entity_ids:
            out["exclude_entity_ids"] = sorted(self.exclude_entity_ids)
        return out


@dataclass(frozen=True)
class RetrievalResult:
    candidates: tuple[KnowledgeCandidate, ...]
    total_matched: int
    excluded_counts: dict[str, int] = field(default_factory=dict)

    @property
    def truncated(self) -> bool:
        return self.total_matched > len(self.candidates)


def _matches(candidate: KnowledgeCandidate, query: ResearchRetrievalQuery) -> bool:
    note = candidate.note
    tags = note.tags or {}
    if query.entity_types and note.entity_type not in query.entity_types:
        return False
    if query.entity_ids and note.entity_id not in query.entity_ids:
        return False
    # Tag-backed filters: a note WITHOUT the tag never matches -- the
    # value is never inferred from the body or any other field.
    if query.regime is not None and tags.get("regime") != query.regime:
        return False
    if query.setup_type is not None and tags.get("setup_type") != query.setup_type:
        return False
    if query.hypothesis_id is not None and not (
        note.entity_type == ENTITY_HYPOTHESIS and note.entity_id == query.hypothesis_id
    ):
        return False
    if query.experiment_id is not None and not (
        note.entity_type == ENTITY_EXPERIMENT and note.entity_id == query.experiment_id
    ):
        return False
    if query.outcome_status is not None and note.status != query.outcome_status:
        return False
    return not (query.losing_trades_only and note.entity_type != ENTITY_LOSING_TRADE)


def retrieve_knowledge(candidates: list[KnowledgeCandidate], query: ResearchRetrievalQuery) -> RetrievalResult:
    """Pure and deterministic: as-of + exclusion + metadata filters, then
    order by (event_time DESC, entity_type, entity_id), de-duplicate on
    (entity_type, entity_id), and bound to MAX_RETRIEVED_CANDIDATES."""
    as_of = _parse_aware(query.as_of)
    excluded_ids = set(query.exclude_entity_ids)
    excluded: dict[str, int] = {}

    def _drop(reason: str) -> None:
        excluded[reason] = excluded.get(reason, 0) + 1

    kept: list[tuple[datetime, KnowledgeCandidate]] = []
    for candidate in candidates:
        if not isinstance(candidate, KnowledgeCandidate) or candidate.evidence_class not in EVIDENCE_CLASSES:
            _drop(EXCLUDED_INVALID_CANDIDATE)
            continue
        note = candidate.note
        if note.entity_id in excluded_ids or excluded_ids.intersection(note.source_record_ids):
            _drop(EXCLUDED_ENTITY_ID)
            continue
        if not candidate.event_time or not note.created_at:
            _drop(EXCLUDED_MISSING_TIMESTAMP)
            continue
        event_time = _parse_aware(candidate.event_time)
        created_at = _parse_aware(note.created_at)
        if event_time is None or created_at is None:
            _drop(EXCLUDED_UNPARSEABLE_TIMESTAMP)
            continue
        if not event_time < as_of:
            _drop(EXCLUDED_AT_OR_AFTER_AS_OF)
            continue
        if created_at > as_of:
            _drop(EXCLUDED_CREATED_AFTER_AS_OF)
            continue
        if query.window_start is not None and event_time < query.window_start:
            _drop(EXCLUDED_BEFORE_WINDOW)
            continue
        if not _matches(candidate, query):
            continue
        kept.append((event_time, candidate))

    kept.sort(key=lambda item: (item[1].note.entity_type, item[1].note.entity_id))
    kept.sort(key=lambda item: item[0], reverse=True)  # stable: newest first, ties by (type, id)

    seen: set[tuple[str, str]] = set()
    unique: list[KnowledgeCandidate] = []
    for _, candidate in kept:
        key = (candidate.note.entity_type, candidate.note.entity_id)
        if key in seen:
            continue
        seen.add(key)
        unique.append(candidate)

    return RetrievalResult(
        candidates=tuple(unique[:MAX_RETRIEVED_CANDIDATES]),
        total_matched=len(unique),
        excluded_counts=excluded,
    )


def materialize_candidates_from_memory(
    memory: CanonicalMemoryReader, lookback: int = CANONICAL_SOURCE_LOOKBACK
) -> tuple[list[KnowledgeCandidate], dict[str, int]]:
    """Builds notes from canonical MemoryStore rows via Piece 13's
    builders. Read-only (bounded MemoryStore.recent SELECTs). A row with
    an unusable timestamp is skipped and counted -- never built with a
    guessed time."""
    lookback = max(0, min(lookback, CANONICAL_SOURCE_LOOKBACK))
    candidates: list[KnowledgeCandidate] = []
    skipped: dict[str, int] = {}

    def _rows(memory_type: str) -> list[tuple[datetime, dict[str, Any]]]:
        usable = []
        for row in memory.recent(memory_type=memory_type, limit=lookback):
            persisted_at = _parse_aware(row.get("timestamp"))
            if persisted_at is None:
                reason = EXCLUDED_MISSING_TIMESTAMP if not row.get("timestamp") else EXCLUDED_UNPARSEABLE_TIMESTAMP
                skipped[reason] = skipped.get(reason, 0) + 1
                continue
            usable.append((persisted_at, row))
        return usable

    def _add(note: KnowledgeNote | None, persisted_at: datetime, evidence_class: str) -> None:
        if note is not None:
            candidates.append(
                KnowledgeCandidate(
                    note=note,
                    event_time=persisted_at.isoformat(),
                    evidence_class=evidence_class,
                    provenance=PROVENANCE_CANONICAL_MEMORY,
                )
            )

    for persisted_at, row in _rows(TRADE_MEMORY_TYPE):
        payload = row.get("payload") or {}
        # Backed by a real persisted TradeOutcomeRecord (outcome_id) ->
        # canonical fact. The builders return None otherwise.
        _add(build_trade_outcome_note(payload, persisted_at), persisted_at, EVIDENCE_CANONICAL_FACT)
        _add(build_losing_trade_note(payload, persisted_at), persisted_at, EVIDENCE_CANONICAL_FACT)

    for persisted_at, row in _rows(EXPERIMENT_MEMORY_TYPE):
        params = (row.get("payload") or {}).get("parameters") or {}
        ai_proposed = params.get("source") == "ai_proposed"
        _add(
            build_experiment_note(row, persisted_at),
            persisted_at,
            EVIDENCE_AI_INTERPRETATION if ai_proposed else EVIDENCE_CANONICAL_FACT,
        )
        # A hypothesis is an earlier AI proposal: never a confirmed fact.
        _add(build_hypothesis_note(row, persisted_at), persisted_at, EVIDENCE_AI_INTERPRETATION)

    for persisted_at, row in _rows(PROMOTION_EVALUATION_MEMORY_TYPE):
        _add(build_promotion_decision_note(row, persisted_at), persisted_at, EVIDENCE_CANONICAL_FACT)

    return candidates, skipped


def build_knowledge_research_context(
    candidate_source: Callable[[], tuple[list[KnowledgeCandidate], dict[str, int]]],
    query: ResearchRetrievalQuery,
    retrieved_at: datetime,
) -> KnowledgeResearchContext:
    """The one entry point a research caller uses. NEVER raises: any
    failure (index/source error, malformed record, builder bug) becomes
    an explicit UNAVAILABLE context with the error recorded."""
    as_of_iso = query.as_of.isoformat()
    filters = query.filters_dict()
    try:
        candidates, skipped = candidate_source()
        result = retrieve_knowledge(candidates, query)
        excluded = dict(skipped)
        for reason, count in result.excluded_counts.items():
            excluded[reason] = excluded.get(reason, 0) + count
        return package_knowledge_context(
            list(result.candidates),
            as_of=as_of_iso,
            retrieved_at=retrieved_at.isoformat(),
            retrieval_filters=filters,
            retrieval_version=RETRIEVAL_VERSION,
            index_version=INDEX_VERSION,
            excluded_counts=excluded,
            pre_truncated=result.truncated,
        )
    except Exception as exc:  # noqa: BLE001 - retrieval is optional; failure must be explicit, never fatal.
        return unavailable_knowledge_context(
            as_of=as_of_iso,
            retrieved_at=retrieved_at.isoformat(),
            retrieval_filters=filters,
            retrieval_version=RETRIEVAL_VERSION,
            index_version=INDEX_VERSION,
            error=f"{type(exc).__name__}: {exc}",
        )


def build_context_from_memory(
    memory: CanonicalMemoryReader, query: ResearchRetrievalQuery, retrieved_at: datetime
) -> KnowledgeResearchContext:
    return build_knowledge_research_context(
        lambda: materialize_candidates_from_memory(memory), query, retrieved_at
    )


def reconstruct_knowledge_context(
    reference: dict[str, Any], memory: CanonicalMemoryReader
) -> KnowledgeResearchContext:
    """Rebuilds a context from its recorded reference (filters + as_of)
    and the canonical records. Because canonical storage is append-only
    and selection is as-of bounded, the rebuilt context_id equals the
    recorded one unless canonical history was altered."""
    as_of = _parse_aware(reference.get("as_of"))
    if as_of is None:
        raise ValueError("reference has no usable as_of")
    query = ResearchRetrievalQuery.from_filters(as_of, dict(reference.get("retrieval_filters") or {}))
    retrieved_at = _parse_aware(reference.get("retrieved_at")) or as_of
    return build_context_from_memory(memory, query, retrieved_at)
