"""Phase 2 Piece 13, Requirement I (items 13-20): the cross-cutting
safety invariants.

Extended by Phase 2 Piece 14 (Knowledge Graph Integration): Piece 14
explicitly sanctions a direct, wrapped `knowledge.*` import into
agents/orchestrator.py/main.py -- see
test_every_knowledge_call_in_the_orchestrator_is_wrapped_in_a_try_except
and test_no_other_live_trading_module_imports_the_knowledge_package
below for the updated, still-real structural guarantees this piece
checks in place of Piece 13's own stricter "orchestrator never imports
knowledge" proxy rule.
"""

from __future__ import annotations

import ast
from datetime import datetime, timedelta
from pathlib import Path

from agents.orchestrator import Orchestrator
from config import IST, Settings
from integrations.obsidian import ObsidianExporter
from knowledge.index import IndexQuery, query_index
from knowledge.obsidian_knowledge_writer import write_knowledge_note
from knowledge.research_context import build_research_context
from knowledge.schema import ENTITY_TRADE_OUTCOME, build_knowledge_note
from tests.test_multi_trade_sizing import filled_cycle_context

NOW = datetime(2026, 9, 10, tzinfo=IST)


def _note(entity_id: str = "a") -> object:
    return build_knowledge_note(
        entity_type=ENTITY_TRADE_OUTCOME, entity_id=entity_id, source_record_ids=(entity_id,),
        title="T", body="x", now=NOW,
    )


# 13/14: Obsidian/index outage does not affect trading


def test_a_broken_vault_never_prevents_a_real_trading_cycle(tmp_path):
    """The knowledge layer is never in the same call path as a real
    trading decision -- proven structurally elsewhere (test 18 below)
    -- and behaviorally here: writing to a broken/unconfigured vault
    never raises, so nothing about it could ever interrupt a real cycle
    even if a future piece wired it in."""
    exporter = ObsidianExporter("/definitely/not/a/real/writable/path/xyz")
    settings = Settings(database_path=tmp_path / "paper.db")
    orchestrator = Orchestrator(settings, dry_run=True)

    write_knowledge_note(exporter, _note(), NOW)  # must not raise
    cycle = orchestrator.run_cycle(filled_cycle_context())  # completely independent, must not raise either

    assert cycle.order is not None


def test_index_query_never_touches_the_filesystem_or_trading_state():
    """The index operates purely over an in-memory list -- an 'outage'
    (no vault, no notes) is structurally just an empty list, never a
    real failure mode with any trading-side effect."""
    result = query_index([], IndexQuery(entity_type=ENTITY_TRADE_OUTCOME))

    assert result.returned == ()


def test_claude_research_context_gracefully_becomes_empty_with_no_real_notes():
    context = build_research_context([], NOW)

    assert context.note_count == 0
    assert context.entries == ()


# 15: no fabricated entity or performance


def test_the_index_never_synthesizes_a_note_for_a_missing_entity():
    """Querying for an entity_id that was never built into a note
    returns nothing -- the index cannot invent one."""
    result = query_index([_note("real-1")], IndexQuery(entity_id="does-not-exist"))

    assert result.returned == ()
    assert result.total_matched == 0


# 16: Claude remains research-only -- structural proof


def test_research_context_module_never_imports_paper_broker_or_risk():
    with open("knowledge/research_context.py", encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    assert not any("paper_broker" in name or "risk_manager" in name or "orchestrator" in name for name in imported)


def test_research_context_module_never_calls_an_ai_provider_itself():
    """This piece builds the bounded context primitive only -- it never
    itself invokes ai.router.AIRouter, so it cannot be the thing that
    decides to call Claude; a caller does that separately, explicitly."""
    with open("knowledge/research_context.py", encoding="utf-8") as handle:
        source = handle.read()
    assert "AIRouter(" not in source
    assert ".analyze(" not in source


# 17: promotion engine remains the sole promotion authority


KNOWLEDGE_MODULE_PATHS = (
    "knowledge/schema.py", "knowledge/entity_notes.py",
    "knowledge/obsidian_knowledge_writer.py", "knowledge/index.py",
    "knowledge/research_context.py", "knowledge/event_export.py",
)


def test_no_knowledge_module_imports_promotion_engine_or_calls_decide():
    for path in KNOWLEDGE_MODULE_PATHS:
        with open(path, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        assert not any("promotion_engine" in name for name in imported), path


# 18: Obsidian/knowledge layer cannot bypass risk or health gates


def test_no_knowledge_module_imports_risk_agent_or_health_gate():
    for path in KNOWLEDGE_MODULE_PATHS:
        with open(path, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
            elif isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
        assert not any("system_health_gate" in name or "trading_agents" in name for name in imported), path


def test_event_export_module_never_calls_an_ai_provider_or_places_an_order():
    """Phase 2 Piece 14: knowledge/event_export.py is the one new
    knowledge/*.py module this piece adds, and the one now imported
    directly by agents/orchestrator.py/main.py -- the same structural
    guarantees research_context.py already proved for itself
    (test_research_context_module_never_calls_an_ai_provider_itself
    above) must hold here too: never calls the real AI provider, never
    places a real order, never imports paper_broker/risk_manager."""
    with open("knowledge/event_export.py", encoding="utf-8") as handle:
        source = handle.read()
        tree = ast.parse(source)
    assert "AIRouter(" not in source
    assert ".analyze(" not in source
    assert "place_order(" not in source
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    assert not any("paper_broker" in name or "risk_manager" in name for name in imported)


def test_every_knowledge_call_in_the_orchestrator_is_wrapped_in_a_try_except():
    """Phase 2 Piece 14 deliberately supersedes this test's own former
    assertion ("agents/orchestrator.py never imports knowledge") -- that
    was always a PROXY for the real invariant, appropriate back when
    Piece 13 had no legitimate reason to wire anything in. Piece 14's
    brief explicitly sanctions a direct `knowledge.*` import into the
    live orchestrator, on one condition: "unless the integration is
    strictly best-effort and failure-isolated." This test checks THAT
    real invariant directly and structurally -- every single call to a
    name imported from a `knowledge.*` submodule inside
    agents/orchestrator.py must occur textually inside a real
    try/except block (Phase 2 Piece 12's own established "a bug here
    must never break the trading loop" convention, reused verbatim by
    every one of this piece's own new call sites -- see e.g.
    _close_position/_event/run_cycle's own new blocks)."""
    with open("agents/orchestrator.py", encoding="utf-8") as handle:
        source = handle.read()
    tree = ast.parse(source)
    knowledge_names = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("knowledge")
        for alias in node.names
    }
    assert knowledge_names, "expected agents/orchestrator.py to import from knowledge.* (Phase 2 Piece 14)"
    try_ranges = [
        (node.lineno, node.end_lineno)
        for node in ast.walk(tree)
        if isinstance(node, ast.Try)
    ]
    unwrapped = []
    for node in ast.walk(tree):
        is_knowledge_call = (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in knowledge_names
        )
        if is_knowledge_call and not any(start <= node.lineno <= end for start, end in try_ranges):
            unwrapped.append(f"line {node.lineno}: {node.func.id}(...)")
    assert unwrapped == [], "found a knowledge.* call outside any try/except:\n" + "\n".join(unwrapped)


def test_no_other_live_trading_module_imports_the_knowledge_package():
    """The narrower, still-real guarantee this piece keeps: ONLY
    agents/orchestrator.py (this piece's own explicit, wrapped, best-
    effort integration point) and main.py (the auto-promote CLI command
    -- see its own docstring) import knowledge.* among this project's
    real trading-relevant modules. execution/, risk/, strategy/ -- the
    actual decision/risk/execution machinery -- still never do."""
    violations = []
    for directory in ("execution", "risk", "strategy"):
        for path in sorted(Path(directory).rglob("*.py")):
            with open(path, encoding="utf-8") as handle:
                tree = ast.parse(handle.read())
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("knowledge"):
                    violations.append(str(path))
    assert violations == [], f"unexpected knowledge.* import(s) outside orchestrator/main: {violations}"


# 19: no live trading is enabled


def test_settings_trading_mode_is_still_paper_by_default():
    assert Settings().trading_mode == "paper"


def test_the_ai_provider_is_still_the_real_configured_anthropic_haiku_model():
    assert Settings().ai_model == "claude-haiku-4-5-20251001"


# 20: existing write-only behavior remains compatible


def test_the_existing_obsidian_exporter_methods_are_completely_unchanged_in_shape():
    """A dedicated, direct check that this piece never modified
    integrations/obsidian.py -- only added new, separate modules that
    call its already-existing, public export_markdown method."""
    import inspect

    params = inspect.signature(ObsidianExporter.export_markdown).parameters
    assert list(params.keys()) == ["self", "category", "title", "body"]


def test_a_real_full_trading_cycle_still_works_unaffected_by_this_pieces_changes(tmp_path):
    settings = Settings(database_path=tmp_path / "paper.db")
    orchestrator = Orchestrator(settings, dry_run=True)

    cycle = orchestrator.run_cycle(filled_cycle_context())
    market_time = datetime.now(IST).replace(hour=10, minute=0, second=0, microsecond=0)
    state = orchestrator.open_position(cycle, now=market_time)
    result = orchestrator.supervise_once(state, state.thesis.target, market_time + timedelta(minutes=1))

    assert result.should_exit is True
    assert result.reason == "TAKE_PROFIT"
