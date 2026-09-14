"""Phase 2 Piece 13: a safe, versioned, deterministic knowledge layer
around the project's existing canonical trading evidence and learning
records.

**The one non-negotiable boundary, inherited unchanged from Brief 20
(integrations/obsidian.py) and extended, never weakened, here**:
nothing in this package ever reads from an Obsidian vault path, and
nothing in this package can ever influence a real trading decision.
`evidence/reconstruction.py` (Piece 8) and `strategy/eligibility.py`
(Piece 10) already established the pattern this package follows: pure,
read-only, observability/research infrastructure, never imported by
`agents/orchestrator.py`'s decision path, never a second promotion
mechanism, never a live-data source.

Five deliberately separate layers (Requirement D), none depending on
the others being available:

1. Canonical DB/evidence -- unchanged, already exists (storage/
   database.py, learning/memory.py, strategy/registry.py).
2. Deterministic note exporter (knowledge/entity_notes.py) -- pure
   functions, canonical record in, KnowledgeNote or None out. Never
   fabricates an entity: no real canonical record means no note.
3. Obsidian filesystem writer (knowledge/obsidian_knowledge_writer.py)
   -- a thin, optional, fail-closed wrapper around the EXISTING
   integrations/obsidian.py::ObsidianExporter.export_markdown. Vault
   unavailable or a write failure never raises and never blocks
   trading.
4. Read-only knowledge index (knowledge/index.py) -- queries a list of
   already-built KnowledgeNote objects (never the vault filesystem,
   never a live trading dependency). Bounded, deterministic ordering,
   explicit empty-result behavior.
5. Claude research-context builder (knowledge/research_context.py) --
   bounded (notes/chars), provenance-labeled, content-hash-carrying.
   Note content is always framed as DATA, never as an instruction;
   nothing here can place an order or bypass promotion_engine.

Obsidian availability is never required for any of the above except
layer 3 itself (the write step), and layer 3's own failure is always
non-fatal.
"""
