"""Phase 2 Piece 14, Requirement A: the event-driven export service.

Bridges real, already-committed canonical records (a closed trade, an
AI-proposed hypothesis, a plain or AI-proposed Experiment, a promotion
evaluation, a durable decision_ledger regime row, a SYSTEM_ERROR audit
event) to Piece 13's deterministic note builders (knowledge/
entity_notes.py) plus its optional Obsidian writer (knowledge/
obsidian_knowledge_writer.py) -- best-effort, idempotent, and
failure-isolated.

Every public function here:
- accepts ONLY an already-persisted canonical record (a dict shaped
  exactly like what the caller already wrote to storage/MemoryStore) --
  never builds, derives, or fabricates one itself. A record that does
  not qualify for a note (entity_notes.py returning None -- e.g. a
  winning trade handed to export_losing_trade) produces
  SKIPPED_NO_CANONICAL_RECORD, never a fabricated note.
- NEVER raises. Every real failure (a broken vault, a note-builder bug,
  an idempotency-ledger read failure) is caught locally and reported as
  FAILED_NON_BLOCKING -- callers (agents/orchestrator.py, main.py) still
  wrap every call site in Piece 12's own fail-closed try/except
  convention as a second, redundant safety net, but nothing in this
  module depends on that outer wrapper to stay safe.
- is idempotent: exporting the same (entity_type, entity_id,
  content_hash) triple twice is a genuine no-op the second time
  (SKIPPED_DUPLICATE, no real write attempted) -- proven via the real,
  durable audit ledger Piece 13's own write_knowledge_note already
  records (KNOWLEDGE_NOTE_EXPORT_MEMORY_TYPE), never a random uuid or
  a timestamp. When the SAME real entity_id later carries genuinely
  different content (content_hash differs from the last real export),
  the canonical "latest" path is updated AND a separate, permanent,
  hash-keyed history copy is written -- prior real evidence is never
  silently overwritten. See _export_note's own docstring.
- never calls an AI provider, never touches risk/execution/promotion
  thresholds, never places an order, never reads from the Obsidian
  vault (write-only, unchanged from Piece 13).

This module is imported directly by agents/orchestrator.py and main.py
(Piece 14's brief explicitly permits this, unlike Piece 13's own
stricter "orchestrator never imports knowledge" proxy rule -- see
tests/test_knowledge_safety.py's updated structural test for the real
invariant this piece actually needs: every such call site is wrapped in
the exact fail-closed try/except convention Phase 2 Piece 12 already
established, so a bug here can never break the trading loop).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from knowledge.entity_notes import (
    build_experiment_note,
    build_hypothesis_note,
    build_losing_trade_note,
    build_promotion_decision_note,
    build_regime_note,
    build_system_incident_note,
    build_trade_outcome_note,
)
from knowledge.index import IndexQuery, IndexResult, query_index
from knowledge.obsidian_knowledge_writer import (
    KNOWLEDGE_NOTE_EXPORT_MEMORY_TYPE,
    KNOWLEDGE_SECTION_PREFIX,
    render_note_markdown,
    write_knowledge_note,
)
from knowledge.schema import EXPORTER_VERSION, KnowledgeNote
from monitoring.logger import configure_logger

if TYPE_CHECKING:
    from integrations.obsidian import ObsidianExporter
    from learning.memory import MemoryStore

logger = configure_logger(__name__)

STATUS_EXPORTED = "EXPORTED"
STATUS_SKIPPED_NO_CANONICAL_RECORD = "SKIPPED_NO_CANONICAL_RECORD"
STATUS_SKIPPED_DUPLICATE = "SKIPPED_DUPLICATE"
STATUS_FAILED_NON_BLOCKING = "FAILED_NON_BLOCKING"

# A real, explicit, bounded lookback -- the same "bounded, deterministic"
# principle Piece 13's own index (MAX_INDEX_LIMIT) and research context
# (MAX_CONTEXT_NOTES) already use. Idempotency only ever needs to find
# the MOST RECENT real export for a given (entity_type, entity_id); this
# is generous enough for this project's real, paper-only trading volume
# without ever becoming an unbounded scan.
IDEMPOTENCY_LOOKBACK_LIMIT = 5000


@dataclass(frozen=True)
class ExportResult:
    status: str
    entity_type: str
    entity_id: str | None
    content_hash: str | None
    schema_version: str | None
    exporter_version: str
    reason: str
    timestamp: str
    version_changed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "content_hash": self.content_hash,
            "schema_version": self.schema_version,
            "exporter_version": self.exporter_version,
            "reason": self.reason,
            "timestamp": self.timestamp,
            "version_changed": self.version_changed,
        }


class KnowledgeIndexRegistry:
    """Phase 2 Piece 14, Requirement A/event-flow diagram's "Optional
    index update": a real, in-memory, in-process list of exported notes
    a caller MAY hand to _export_note so a real export is immediately
    reflected in query_index results without waiting for a separate
    re-scan. Entirely optional -- Piece 13's index (knowledge/index.py)
    is a pure function over whatever list it's given, with no
    persistence of its own; nothing in this project's live trading path
    holds a reference to this registry or depends on it existing. Never
    raises from `add` in a way that could affect the caller's already-
    successful export result -- see _export_note's own try/except
    around its use.
    """

    def __init__(self) -> None:
        self._notes: list[KnowledgeNote] = []

    def add(self, note: KnowledgeNote) -> None:
        self._notes.append(note)

    def query(self, query: IndexQuery) -> IndexResult:
        return query_index(self._notes, query)


def _last_export_for_entity(
    memory: MemoryStore, entity_type: str, entity_id: str
) -> dict[str, Any] | None:
    """The most recent real `knowledge_note_export` audit record (Piece
    13's own write_knowledge_note already writes these) for this real
    (entity_type, entity_id) -- MemoryStore.recent orders newest-first,
    so the first match found IS the latest real export. None (never
    guessed) when no real prior export exists, or the prior attempt
    never actually wrote a note (payload["written"] is False)."""
    for entry in memory.recent(memory_type=KNOWLEDGE_NOTE_EXPORT_MEMORY_TYPE, limit=IDEMPOTENCY_LOOKBACK_LIMIT):
        payload = entry.get("payload") or {}
        if payload.get("entity_type") == entity_type and payload.get("entity_id") == entity_id and payload.get("written"):
            return payload
    return None


def _export_note(
    exporter: ObsidianExporter,
    memory: MemoryStore | None,
    note: KnowledgeNote | None,
    now: datetime,
    *,
    entity_type_if_missing: str,
    index_registry: KnowledgeIndexRegistry | None = None,
    builder_error: str | None = None,
) -> ExportResult:
    """The one real place every entity-type wrapper below funnels
    through. Never raises -- every branch below is either a pure,
    non-raising computation, or is itself wrapped locally.

    Idempotency (Requirement B): `memory` (when supplied) is queried for
    the most recent real export of this exact (entity_type, entity_id).
    Unchanged content -> SKIPPED_DUPLICATE, no real write attempted at
    all (this IS the "no duplicate notes" guarantee -- not just a
    do-nothing-on-write, an actual skip before any I/O). Changed content
    -> the canonical path is updated (Piece 13's write_knowledge_note,
    unchanged, records its own real audit entry) AND a permanent,
    content_hash-keyed history copy is written alongside it -- so a
    legitimately different past version, once it was ever really
    exported, is never silently lost even though the canonical path
    always resolves to "latest." `memory=None` (a caller with no
    MemoryStore available) disables idempotency/audit entirely and
    always attempts a real write -- matches Requirement H: a MemoryStore
    outage must not block the export itself.
    """
    if note is None:
        # Requirement F.12: a real note-builder exception is reported as
        # FAILED_NON_BLOCKING (a genuine failure, caught and reported --
        # never silently equated with the honest "no qualifying
        # canonical record" case a well-formed but disqualifying real
        # record produces via SKIPPED_NO_CANONICAL_RECORD).
        return ExportResult(
            status=STATUS_FAILED_NON_BLOCKING if builder_error else STATUS_SKIPPED_NO_CANONICAL_RECORD,
            entity_type=entity_type_if_missing,
            entity_id=None,
            content_hash=None,
            schema_version=None,
            exporter_version=EXPORTER_VERSION,
            reason=(
                f"note builder raised: {builder_error}"
                if builder_error
                else "no qualifying canonical record -- the note builder returned None"
            ),
            timestamp=now.isoformat(),
        )

    prior = None
    if memory is not None:
        try:
            prior = _last_export_for_entity(memory, note.entity_type, note.entity_id)
        except Exception as exc:  # noqa: BLE001 - an idempotency-ledger read failure must never block a real export.
            logger.warning(
                "knowledge_event_export_idempotency_check_failed entity_type=%s entity_id=%s error=%s",
                note.entity_type, note.entity_id, exc,
            )

    if prior is not None and prior.get("content_hash") == note.content_hash:
        return ExportResult(
            status=STATUS_SKIPPED_DUPLICATE,
            entity_type=note.entity_type,
            entity_id=note.entity_id,
            content_hash=note.content_hash,
            schema_version=note.schema_version,
            exporter_version=EXPORTER_VERSION,
            reason="unchanged content already exported for this real entity",
            timestamp=now.isoformat(),
        )
    version_changed = prior is not None and prior.get("content_hash") != note.content_hash

    path = write_knowledge_note(exporter, note, now, memory=memory)

    if path is not None:
        # Phase 2 Piece 14: a real, permanent, content_hash-keyed history
        # copy -- written on every genuine (non-duplicate) real export,
        # not only on a detected version change, so version history is
        # complete from the very first real export of this entity
        # onward without ever needing to read the vault back (Obsidian
        # remains write-only -- see this module's own docstring).
        try:
            history_category = f"{KNOWLEDGE_SECTION_PREFIX}/{note.entity_type}/_history"
            exporter.export_markdown(
                history_category, f"{note.stable_slug()}__{note.content_hash[:16]}", render_note_markdown(note)
            )
        except Exception as exc:  # noqa: BLE001 - history preservation is best-effort; the canonical write above already succeeded.
            logger.warning(
                "knowledge_event_export_history_write_failed entity_type=%s entity_id=%s error=%s",
                note.entity_type, note.entity_id, exc,
            )

    if index_registry is not None:
        try:
            index_registry.add(note)
        except Exception as exc:  # noqa: BLE001 - an index-update failure must never affect an already-successful export.
            logger.warning(
                "knowledge_event_export_index_update_failed entity_type=%s entity_id=%s error=%s",
                note.entity_type, note.entity_id, exc,
            )

    return ExportResult(
        status=STATUS_EXPORTED if path is not None else STATUS_FAILED_NON_BLOCKING,
        entity_type=note.entity_type,
        entity_id=note.entity_id,
        content_hash=note.content_hash,
        schema_version=note.schema_version,
        exporter_version=EXPORTER_VERSION,
        reason="written" if path is not None else "vault unconfigured or the real write failed",
        timestamp=now.isoformat(),
        version_changed=version_changed,
    )


def export_trade_outcome(
    exporter: ObsidianExporter,
    memory: MemoryStore | None,
    outcome_record: dict[str, Any],
    now: datetime,
    index_registry: KnowledgeIndexRegistry | None = None,
) -> ExportResult:
    """`outcome_record` is the real, already-persisted TradeOutcomeRecord
    dict (learning/trade_outcome.py::TradeOutcomeRecord.to_dict(), the
    exact same dict already written to MemoryStore's "trade" record --
    see agents/trading_agents.py::PostTradeAgent.analyze's own
    `persisted_outcome_record`)."""
    note, builder_error = None, None
    try:
        note = build_trade_outcome_note(outcome_record, now)
    except Exception as exc:  # noqa: BLE001 - a note-builder bug must never block the real trading loop.
        logger.warning("knowledge_event_export_builder_failed entity_type=trade_outcome error=%s", exc)
        builder_error = f"{type(exc).__name__}: {exc}"
    return _export_note(
        exporter, memory, note, now,
        entity_type_if_missing="trade_outcome", index_registry=index_registry, builder_error=builder_error,
    )


def export_losing_trade(
    exporter: ObsidianExporter,
    memory: MemoryStore | None,
    outcome_record: dict[str, Any],
    now: datetime,
    index_registry: KnowledgeIndexRegistry | None = None,
) -> ExportResult:
    """Same real `outcome_record` as export_trade_outcome -- produces no
    note (SKIPPED_NO_CANONICAL_RECORD) for anything but a real, already-
    persisted LOSS outcome; see build_losing_trade_note's own docstring
    for why that is enforced by the builder, not this caller."""
    note, builder_error = None, None
    try:
        note = build_losing_trade_note(outcome_record, now)
    except Exception as exc:  # noqa: BLE001 - a note-builder bug must never block the real trading loop.
        logger.warning("knowledge_event_export_builder_failed entity_type=losing_trade error=%s", exc)
        builder_error = f"{type(exc).__name__}: {exc}"
    return _export_note(
        exporter, memory, note, now,
        entity_type_if_missing="losing_trade", index_registry=index_registry, builder_error=builder_error,
    )


def export_hypothesis(
    exporter: ObsidianExporter,
    memory: MemoryStore | None,
    experiment_entry: dict[str, Any],
    now: datetime,
    index_registry: KnowledgeIndexRegistry | None = None,
) -> ExportResult:
    """`experiment_entry` is a real MemoryStore row
    ({"memory_id", "timestamp", "memory_type", "payload"}) for an
    "experiment" record -- only a real AI-proposed one qualifies, see
    build_hypothesis_note's own docstring."""
    note, builder_error = None, None
    try:
        note = build_hypothesis_note(experiment_entry, now)
    except Exception as exc:  # noqa: BLE001 - a note-builder bug must never block the real trading loop.
        logger.warning("knowledge_event_export_builder_failed entity_type=hypothesis error=%s", exc)
        builder_error = f"{type(exc).__name__}: {exc}"
    return _export_note(
        exporter, memory, note, now,
        entity_type_if_missing="hypothesis", index_registry=index_registry, builder_error=builder_error,
    )


def export_experiment(
    exporter: ObsidianExporter,
    memory: MemoryStore | None,
    experiment_entry: dict[str, Any],
    now: datetime,
    index_registry: KnowledgeIndexRegistry | None = None,
) -> ExportResult:
    """Same real `experiment_entry` shape as export_hypothesis -- both
    the plain, deterministic per-trade summary Experiment and an
    AI-proposed one qualify here (see build_experiment_note)."""
    note, builder_error = None, None
    try:
        note = build_experiment_note(experiment_entry, now)
    except Exception as exc:  # noqa: BLE001 - a note-builder bug must never block the real trading loop.
        logger.warning("knowledge_event_export_builder_failed entity_type=experiment error=%s", exc)
        builder_error = f"{type(exc).__name__}: {exc}"
    return _export_note(
        exporter, memory, note, now,
        entity_type_if_missing="experiment", index_registry=index_registry, builder_error=builder_error,
    )


def export_promotion_decision(
    exporter: ObsidianExporter,
    memory: MemoryStore | None,
    promotion_entry: dict[str, Any],
    now: datetime,
    index_registry: KnowledgeIndexRegistry | None = None,
) -> ExportResult:
    """`promotion_entry` is a real MemoryStore row for a
    "promotion_evaluation" record (learning/auto_promotion_pipeline.py,
    Piece 9 -- promote/reject is decided SOLELY by
    learning/promotion_engine.py::decide(), unmodified, unaffected by
    this export)."""
    note, builder_error = None, None
    try:
        note = build_promotion_decision_note(promotion_entry, now)
    except Exception as exc:  # noqa: BLE001 - a note-builder bug must never block the real trading loop.
        logger.warning("knowledge_event_export_builder_failed entity_type=promotion_decision error=%s", exc)
        builder_error = f"{type(exc).__name__}: {exc}"
    return _export_note(
        exporter, memory, note, now,
        entity_type_if_missing="promotion_decision", index_registry=index_registry, builder_error=builder_error,
    )


def export_regime(
    exporter: ObsidianExporter,
    memory: MemoryStore | None,
    decision_ledger_entry: dict[str, Any],
    now: datetime,
    index_registry: KnowledgeIndexRegistry | None = None,
) -> ExportResult:
    """`decision_ledger_entry` is a real, already-persisted
    decision_ledger row (execution/decision_ledger.py::
    MarketStateSnapshot.to_dict()) -- never execution/regime_detection.py
    ::RegimeRecord directly, which is never itself persisted; see
    build_regime_note's own docstring."""
    note, builder_error = None, None
    try:
        note = build_regime_note(decision_ledger_entry, now)
    except Exception as exc:  # noqa: BLE001 - a note-builder bug must never block the real trading loop.
        logger.warning("knowledge_event_export_builder_failed entity_type=regime error=%s", exc)
        builder_error = f"{type(exc).__name__}: {exc}"
    return _export_note(
        exporter, memory, note, now,
        entity_type_if_missing="regime", index_registry=index_registry, builder_error=builder_error,
    )


def export_system_incident(
    exporter: ObsidianExporter,
    memory: MemoryStore | None,
    audit_event_row: dict[str, Any],
    now: datetime,
    index_registry: KnowledgeIndexRegistry | None = None,
) -> ExportResult:
    """`audit_event_row` is a real storage/database.py::Database.events()
    row -- only a real EventType.SYSTEM_ERROR row qualifies; see
    build_system_incident_note's own docstring."""
    note, builder_error = None, None
    try:
        note = build_system_incident_note(audit_event_row, now)
    except Exception as exc:  # noqa: BLE001 - a note-builder bug must never block the real trading loop.
        logger.warning("knowledge_event_export_builder_failed entity_type=system_incident error=%s", exc)
        builder_error = f"{type(exc).__name__}: {exc}"
    return _export_note(
        exporter, memory, note, now,
        entity_type_if_missing="system_incident", index_registry=index_registry, builder_error=builder_error,
    )
