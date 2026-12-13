"""Phase 2 Piece 15: knowledge/research_retrieval.py -- bounded, read-only,
as-of-aware retrieval, plus the structural (AST) safety proofs.

All data here is FIXTURE data in tmp_path stores."""

from __future__ import annotations

import ast
import hashlib
import random
from datetime import timedelta
from pathlib import Path

import pytest

from knowledge.research_context import (
    CONTEXT_STATUS_EMPTY,
    CONTEXT_STATUS_POPULATED,
    CONTEXT_STATUS_UNAVAILABLE,
    EVIDENCE_AI_INTERPRETATION,
    EVIDENCE_CANONICAL_FACT,
    MAX_CONTEXT_NOTES,
    MAX_NOTES_PER_ENTITY_TYPE,
    package_knowledge_context,
)
from knowledge.research_retrieval import (
    EXCLUDED_AT_OR_AFTER_AS_OF,
    EXCLUDED_CREATED_AFTER_AS_OF,
    EXCLUDED_ENTITY_ID,
    EXCLUDED_MISSING_TIMESTAMP,
    EXCLUDED_UNPARSEABLE_TIMESTAMP,
    EXPERIMENT_MEMORY_TYPE,
    MAX_RETRIEVED_CANDIDATES,
    PROMOTION_EVALUATION_MEMORY_TYPE,
    RESEARCH_CONTEXT_LIMITS,
    TRADE_MEMORY_TYPE,
    ResearchRetrievalQuery,
    UnsupportedFilterError,
    build_context_from_memory,
    build_knowledge_research_context,
    materialize_candidates_from_memory,
    retrieve_knowledge,
)
from learning.memory import MemoryStore
from tests._knowledge_fixtures import (
    T0,
    candidate,
    seed_ai_hypothesis_experiment,
    seed_plain_experiment,
    seed_promotion,
    seed_trade,
)
from tests._network_guard import block_real_network  # noqa: F401 - autouse guard

AS_OF = T0 + timedelta(days=1)


def _q(**kwargs) -> ResearchRetrievalQuery:
    return ResearchRetrievalQuery(as_of=kwargs.pop("as_of", AS_OF), **kwargs)


def _ids(result) -> list[str]:
    return [c.note.entity_id for c in result.candidates]


def _mixed() -> list:
    return [
        candidate("trade_outcome", "t1", at=T0, status="WIN", tags={"setup_type": "ORB", "regime": "TREND_UP"}),
        candidate("trade_outcome", "t2", at=T0 + timedelta(hours=1), status="LOSS",
                  tags={"setup_type": "ORB", "regime": "RANGE"}),
        candidate("losing_trade", "t2", at=T0 + timedelta(hours=1), status="LOSS",
                  tags={"setup_type": "ORB", "regime": "RANGE"}),
        candidate("hypothesis", "h1", at=T0 + timedelta(hours=2), evidence_class=EVIDENCE_AI_INTERPRETATION,
                  tags={"setup_type": "VWAP_BREAKOUT", "regime": "TREND_UP"}),
        candidate("experiment", "h1", at=T0 + timedelta(hours=2), status="CANDIDATE"),
        candidate("promotion_decision", "p1", at=T0 + timedelta(hours=3), status="NOT_PROMOTED",
                  tags={"setup_type": "ORB", "regime": "TREND_UP", "status": "NOT_PROMOTED"}),
    ]


# --- RETRIEVAL 1-10 ---


def test_retrieval_by_entity_type():
    result = retrieve_knowledge(_mixed(), _q(entity_types=("trade_outcome",)))
    assert sorted(_ids(result)) == ["t1", "t2"]
    assert {c.note.entity_type for c in result.candidates} == {"trade_outcome"}


def test_retrieval_by_canonical_entity_id_hypothesis_and_experiment():
    assert _ids(retrieve_knowledge(_mixed(), _q(entity_ids=("p1",)))) == ["p1"]
    by_hyp = retrieve_knowledge(_mixed(), _q(hypothesis_id="h1"))
    assert [(c.note.entity_type, c.note.entity_id) for c in by_hyp.candidates] == [("hypothesis", "h1")]
    by_exp = retrieve_knowledge(_mixed(), _q(experiment_id="h1"))
    assert [(c.note.entity_type, c.note.entity_id) for c in by_exp.candidates] == [("experiment", "h1")]


def test_retrieval_by_regime_never_infers_a_missing_regime_tag():
    result = retrieve_knowledge(_mixed(), _q(regime="TREND_UP"))
    assert sorted(_ids(result)) == ["h1", "p1", "t1"]
    # the experiment note has no regime tag -> never included by a regime filter
    assert all(c.note.entity_type != "experiment" for c in result.candidates)


def test_retrieval_by_strategy_setup_type():
    result = retrieve_knowledge(_mixed(), _q(setup_type="ORB"))
    assert sorted((c.note.entity_type, c.note.entity_id) for c in result.candidates) == [
        ("losing_trade", "t2"), ("promotion_decision", "p1"), ("trade_outcome", "t1"), ("trade_outcome", "t2"),
    ]


def test_retrieval_by_outcome_status_and_losing_trade_evidence():
    assert sorted(_ids(retrieve_knowledge(_mixed(), _q(outcome_status="LOSS")))) == ["t2", "t2"]
    losing = retrieve_knowledge(_mixed(), _q(losing_trades_only=True))
    assert [(c.note.entity_type, c.note.entity_id) for c in losing.candidates] == [("losing_trade", "t2")]


def test_retrieval_time_window():
    result = retrieve_knowledge(_mixed(), _q(window_start=T0 + timedelta(minutes=90)))
    assert sorted(_ids(result)) == ["h1", "h1", "p1"]


def test_ordering_is_deterministic_newest_first_then_type_and_id():
    items = _mixed()
    expected = [(c.note.entity_type, c.note.entity_id) for c in retrieve_knowledge(items, _q()).candidates]
    assert expected[0] == ("promotion_decision", "p1")
    assert expected[-1] == ("trade_outcome", "t1")
    # ties at the same event_time are broken by (entity_type, entity_id)
    assert expected[1:3] == [("experiment", "h1"), ("hypothesis", "h1")]
    for seed in range(5):
        shuffled = list(items)
        random.Random(seed).shuffle(shuffled)
        got = [(c.note.entity_type, c.note.entity_id) for c in retrieve_knowledge(shuffled, _q()).candidates]
        assert got == expected


def test_per_entity_type_limit_is_enforced():
    items = [candidate("trade_outcome", f"t{i:02d}", at=T0 + timedelta(minutes=i)) for i in range(9)]
    result = retrieve_knowledge(items, _q())
    context = package_knowledge_context(
        list(result.candidates), as_of=AS_OF.isoformat(), retrieved_at=AS_OF.isoformat(),
        retrieval_filters={}, retrieval_version="r", index_version="i",
    )
    assert context.note_count == MAX_NOTES_PER_ENTITY_TYPE == 5
    assert context.truncated is True
    # the newest five, deterministically
    assert [e.entity_id for e in context.entries] == ["t08", "t07", "t06", "t05", "t04"]


def test_overall_note_limit_and_candidate_cap_are_enforced():
    types = ("trade_outcome", "losing_trade", "hypothesis", "experiment", "promotion_decision", "regime")
    items = [
        candidate(t, f"{t}-{i:02d}", at=T0 + timedelta(minutes=i), body="x")
        for t in types for i in range(15)
    ]
    result = retrieve_knowledge(items, _q())
    assert len(result.candidates) == MAX_RETRIEVED_CANDIDATES == 50
    assert result.total_matched == 90 and result.truncated is True
    context = package_knowledge_context(
        list(result.candidates), as_of=AS_OF.isoformat(), retrieved_at=AS_OF.isoformat(),
        retrieval_filters={}, retrieval_version="r", index_version="i",
    )
    assert context.note_count <= MAX_CONTEXT_NOTES == 20
    per_type: dict[str, int] = {}
    for entry in context.entries:
        per_type[entry.entity_type] = per_type.get(entry.entity_type, 0) + 1
    assert max(per_type.values()) <= 5


def test_caller_supplied_limits_can_only_lower_the_hard_limits():
    items = [candidate(t, f"{t}-{i}", at=T0 + timedelta(minutes=i), body="x")
             for t in ("trade_outcome", "hypothesis", "experiment", "regime", "losing_trade") for i in range(5)]
    context = package_knowledge_context(
        items, as_of=AS_OF.isoformat(), retrieved_at=AS_OF.isoformat(), retrieval_filters={},
        retrieval_version="r", index_version="i", max_notes=10_000, max_notes_per_type=10_000,
        max_chars=10_000_000, max_note_chars=10_000_000,
    )
    assert context.note_count == 20
    assert RESEARCH_CONTEXT_LIMITS == {
        "max_notes": 20, "max_notes_per_entity_type": 5, "max_total_chars": 8000, "max_note_chars": 1500,
        "max_retrieved_candidates": 50, "canonical_source_lookback": 200,
    }


def test_empty_index_produces_an_explicit_empty_context():
    context = build_knowledge_research_context(lambda: ([], {}), _q(), AS_OF)
    assert context.status == CONTEXT_STATUS_EMPTY
    assert context.entries == () and context.char_count == 0 and context.error is None


def test_index_failure_produces_an_explicit_unavailable_context_never_raises():
    def _broken():
        raise RuntimeError("index exploded")

    context = build_knowledge_research_context(_broken, _q(), AS_OF)
    assert context.status == CONTEXT_STATUS_UNAVAILABLE
    assert context.error == "RuntimeError: index exploded"
    assert context.entries == ()


def test_broken_memory_store_produces_unavailable_never_raises():
    class _BrokenMemory:
        def recent(self, memory_type=None, limit=20):
            raise OSError("database is locked")

    context = build_context_from_memory(_BrokenMemory(), _q(), AS_OF)
    assert context.status == CONTEXT_STATUS_UNAVAILABLE
    assert "database is locked" in context.error


def test_unsupported_filters_are_rejected_explicitly():
    with pytest.raises(UnsupportedFilterError):
        ResearchRetrievalQuery.from_filters(AS_OF, {"win_rate_above": 0.6})
    with pytest.raises(UnsupportedFilterError):
        ResearchRetrievalQuery.from_filters(AS_OF, {"entity_types": ["not_a_real_entity"]})
    with pytest.raises(ValueError):
        ResearchRetrievalQuery(as_of=AS_OF.replace(tzinfo=None))  # naive as_of is unreliable
    ok = ResearchRetrievalQuery.from_filters(AS_OF, {"setup_type": "ORB", "entity_types": ["trade_outcome"]})
    assert ok.filters_dict() == {"setup_type": "ORB", "entity_types": ["trade_outcome"]}


# --- canonical materialization (read-only) ---


def test_memory_type_names_match_the_canonical_writers():
    import inspect

    from learning import experiment_manager, trade_memory
    from learning.promotion_evidence_types import PROMOTION_EVALUATION_MEMORY_TYPE as WRITER_TYPE

    assert PROMOTION_EVALUATION_MEMORY_TYPE == WRITER_TYPE
    assert f'"{TRADE_MEMORY_TYPE}"' in inspect.getsource(trade_memory.record_trade)
    assert f'"{EXPERIMENT_MEMORY_TYPE}"' in inspect.getsource(experiment_manager.create_experiment)


def test_materialization_labels_canonical_facts_and_ai_interpretations(tmp_path):
    memory = MemoryStore(tmp_path / "m.db")
    loss_id = seed_trade(memory, T0, outcome="LOSS", pnl=-325.0)
    win_id = seed_trade(memory, T0 + timedelta(minutes=5), outcome="WIN", pnl=650.0)
    hyp_id = seed_ai_hypothesis_experiment(memory, T0 + timedelta(minutes=10))
    plain_id = seed_plain_experiment(memory, T0 + timedelta(minutes=11))
    promo_id = seed_promotion(memory, T0 + timedelta(minutes=12))
    memory.append("trade", {"outcome": "WIN", "pnl": 1.0}, T0)  # legacy dict: no outcome_id -> no note

    candidates, skipped = materialize_candidates_from_memory(memory)
    labels = {(c.note.entity_type, c.note.entity_id): c.evidence_class for c in candidates}
    assert labels == {
        ("trade_outcome", loss_id): EVIDENCE_CANONICAL_FACT,
        ("losing_trade", loss_id): EVIDENCE_CANONICAL_FACT,
        ("trade_outcome", win_id): EVIDENCE_CANONICAL_FACT,
        ("hypothesis", hyp_id): EVIDENCE_AI_INTERPRETATION,
        ("experiment", hyp_id): EVIDENCE_AI_INTERPRETATION,
        ("experiment", plain_id): EVIDENCE_CANONICAL_FACT,
        ("promotion_decision", promo_id): EVIDENCE_CANONICAL_FACT,
    }
    assert skipped == {}
    # event time is the canonical persistence time; note created_at matches it
    loss_note = next(c for c in candidates if c.note.entity_id == loss_id and c.note.entity_type == "trade_outcome")
    assert loss_note.event_time == T0.isoformat() == loss_note.note.created_at


def test_retrieval_never_mutates_canonical_storage(tmp_path):
    db = tmp_path / "m.db"
    memory = MemoryStore(db)
    seed_trade(memory, T0)
    seed_ai_hypothesis_experiment(memory, T0 + timedelta(minutes=1))
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    rows_before = len(memory.recent(limit=1000))

    for _ in range(3):
        context = build_context_from_memory(memory, _q(), AS_OF)
        assert context.status == CONTEXT_STATUS_POPULATED

    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    assert len(memory.recent(limit=1000)) == rows_before


# --- TEMPORAL INTEGRITY 35-40 ---


def test_a_trade_outcome_is_unavailable_before_its_canonical_persistence(tmp_path):
    memory = MemoryStore(tmp_path / "m.db")
    persisted_at = T0 + timedelta(hours=2)
    outcome_id = seed_trade(memory, persisted_at)

    before = build_context_from_memory(memory, _q(as_of=persisted_at - timedelta(microseconds=1)), AS_OF)
    exactly_at = build_context_from_memory(memory, _q(as_of=persisted_at), AS_OF)
    after = build_context_from_memory(memory, _q(as_of=persisted_at + timedelta(microseconds=1)), AS_OF)

    assert before.status == CONTEXT_STATUS_EMPTY
    assert exactly_at.status == CONTEXT_STATUS_EMPTY  # strict: persisted AT as_of is not yet history
    assert exactly_at.excluded_counts[EXCLUDED_AT_OR_AFTER_AS_OF] == 2  # trade_outcome + losing_trade
    assert {e.entity_id for e in after.entries} == {outcome_id}


def test_future_experiments_and_promotions_are_excluded(tmp_path):
    memory = MemoryStore(tmp_path / "m.db")
    past_promo = seed_promotion(memory, T0)
    seed_promotion(memory, AS_OF + timedelta(days=30), promote=True)
    seed_ai_hypothesis_experiment(memory, AS_OF + timedelta(seconds=1))

    context = build_context_from_memory(memory, _q(), AS_OF)
    assert [(e.entity_type, e.entity_id) for e in context.entries] == [("promotion_decision", past_promo)]
    assert context.excluded_counts[EXCLUDED_AT_OR_AFTER_AS_OF] == 3  # future promotion + hypothesis + experiment


def test_notes_created_after_as_of_are_excluded_even_if_the_event_was_earlier():
    late_export = candidate("trade_outcome", "t-late", at=T0, created_at=AS_OF + timedelta(minutes=1))
    result = retrieve_knowledge([late_export], _q())
    assert result.candidates == ()
    assert result.excluded_counts == {EXCLUDED_CREATED_AFTER_AS_OF: 1}


def test_missing_unparseable_and_naive_timestamps_fail_closed(tmp_path):
    items = [
        candidate("trade_outcome", "missing", at=T0, event_time=None),
        candidate("trade_outcome", "garbage", at=T0, event_time="not-a-timestamp"),
        candidate("trade_outcome", "naive", at=T0, event_time=T0.replace(tzinfo=None).isoformat()),
        candidate("trade_outcome", "good", at=T0),
    ]
    result = retrieve_knowledge(items, _q())
    assert _ids(result) == ["good"]
    assert result.excluded_counts == {EXCLUDED_MISSING_TIMESTAMP: 1, EXCLUDED_UNPARSEABLE_TIMESTAMP: 2}

    # A canonical row whose stored timestamp is unusable is skipped, never built with a guessed time.
    import sqlite3

    db = tmp_path / "m.db"
    memory = MemoryStore(db)
    good_id = seed_trade(memory, T0)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO learning_memory(memory_id,timestamp,memory_type,payload) VALUES(?,?,?,?)",
            ("bad-row", "yesterday-ish", "trade", '{"outcome_id": "bad-outcome", "outcome": "WIN"}'),
        )
    context = build_context_from_memory(memory, _q(), AS_OF)
    assert {e.entity_id for e in context.entries} == {good_id}
    assert context.excluded_counts[EXCLUDED_UNPARSEABLE_TIMESTAMP] == 1


def test_explicit_entity_exclusion_removes_the_current_trade_even_inside_the_window(tmp_path):
    memory = MemoryStore(tmp_path / "m.db")
    current = seed_trade(memory, T0)
    other = seed_trade(memory, T0 + timedelta(minutes=1))
    context = build_context_from_memory(memory, _q(exclude_entity_ids=(current,)), AS_OF)
    assert {e.entity_id for e in context.entries} == {other}
    assert context.excluded_counts[EXCLUDED_ENTITY_ID] == 2


def test_identical_inputs_produce_identical_context(tmp_path):
    memory = MemoryStore(tmp_path / "m.db")
    seed_trade(memory, T0)
    seed_ai_hypothesis_experiment(memory, T0 + timedelta(minutes=1))
    seed_promotion(memory, T0 + timedelta(minutes=2))
    first = build_context_from_memory(memory, _q(setup_type="OPENING_RANGE_BREAKOUT"), AS_OF)
    second = build_context_from_memory(memory, _q(setup_type="OPENING_RANGE_BREAKOUT"), AS_OF)
    later_wall_clock = build_context_from_memory(
        memory, _q(setup_type="OPENING_RANGE_BREAKOUT"), AS_OF + timedelta(days=9)
    )
    assert first.to_prompt_dict() == second.to_prompt_dict()
    assert first.context_id == second.context_id == later_wall_clock.context_id
    assert first.context_id.startswith("kctx-")


# --- STRUCTURAL SAFETY (addendum 18.7) ---

_ALLOWED_IMPORTS = {
    "__future__", "collections.abc", "dataclasses", "datetime", "typing", "hashlib", "json",
    "learning.memory",  # TYPE_CHECKING-only annotation import in research_context.py
}


def _imports(path: str) -> set[str]:
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
        elif isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
    return names


@pytest.mark.parametrize("path", ["knowledge/research_retrieval.py", "knowledge/research_context.py"])
def test_retrieval_and_context_modules_import_only_an_explicit_allowlist(path):
    disallowed = {
        name for name in _imports(path)
        if name not in _ALLOWED_IMPORTS and not name.startswith("knowledge.")
    }
    assert disallowed == set(), f"{path} imports outside the allowlist: {disallowed}"
    # Belt and braces on top of the allowlist: no execution / risk / order /
    # promotion-decision / health-gate / AI-provider / file / network module.
    forbidden_substrings = (
        "execution", "risk", "broker", "promotion", "health", "strategy", "agents", "integrations",
        "requests", "subprocess", "socket", "importlib", "sqlite3", "pathlib",
    )
    for name in _imports(path):
        assert not any(fragment in name for fragment in forbidden_substrings), (path, name)
        assert name not in ("ai", "os") and not name.startswith(("ai.", "os.")), (path, name)


@pytest.mark.parametrize("path", ["knowledge/research_retrieval.py", "knowledge/research_context.py"])
def test_retrieval_and_context_modules_never_execute_read_files_or_call_ai(path):
    source = Path(path).read_text(encoding="utf-8")
    tree = ast.parse(source)
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    called_names = {c.func.id for c in calls if isinstance(c.func, ast.Name)}
    called_attrs = {c.func.attr for c in calls if isinstance(c.func, ast.Attribute)}
    assert not ({"eval", "exec", "compile", "__import__", "open", "AIRouter", "decide"} & called_names)
    assert not (
        {"analyze", "place_order", "read_text", "read_bytes", "glob", "rglob", "iterdir", "decide", "open",
         "append", "execute", "write_text", "export_markdown"} & called_attrs
        - {"append"}  # list.append on local lists is fine; MemoryStore writes are checked below
    ), called_attrs
    # The only MemoryStore write in either module is Piece 13's pre-existing
    # record_research_context_audit (unused by Piece 15); retrieval itself
    # only ever calls memory.recent(...).
    memory_writes = [
        ast.unparse(c) for c in calls
        if isinstance(c.func, ast.Attribute) and c.func.attr == "append" and ast.unparse(c.func.value) == "memory"
    ]
    expected = ["memory.append(RESEARCH_CONTEXT_BUILD_MEMORY_TYPE"] if path.endswith("research_context.py") else []
    assert [w.split(",")[0] for w in memory_writes] == expected, memory_writes


def test_no_execution_risk_or_strategy_module_imports_research_retrieval():
    for directory in ("execution", "risk", "strategy"):
        for path in sorted(Path(directory).rglob("*.py")):
            names = _imports(str(path))
            assert not any(n.startswith("knowledge") for n in names), str(path)


def test_trading_agents_uses_knowledge_retrieval_only_inside_post_trade_agent_and_a_try_block():
    tree = ast.parse(Path("agents/trading_agents.py").read_text(encoding="utf-8"))
    knowledge_callables = {"build_context_from_memory", "ResearchRetrievalQuery"}
    found = []
    for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
        for fn in (n for n in cls.body if isinstance(n, ast.FunctionDef)):
            tries = [(t.lineno, t.end_lineno) for t in ast.walk(fn) if isinstance(t, ast.Try)]
            for call in (n for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)):
                if call.func.id in knowledge_callables:
                    wrapped = any(start <= call.lineno <= end for start, end in tries)
                    found.append((cls.name, fn.name, call.func.id, wrapped))
    assert found, "expected the knowledge retrieval call in PostTradeAgent"
    assert all(cls == "PostTradeAgent" and fn == "_knowledge_context" and wrapped for cls, fn, _, wrapped in found), found


def test_the_knowledge_prompt_variant_is_selected_only_under_a_populated_status_check():
    tree = ast.parse(Path("agents/trading_agents.py").read_text(encoding="utf-8"))
    uses = []
    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            test_src = ast.unparse(node.test)
            for inner in ast.walk(node):
                if isinstance(inner, ast.Name) and inner.id == "POST_TRADE_HYPOTHESIS_WITH_KNOWLEDGE":
                    uses.append(test_src)
    all_uses = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Name) and n.id == "POST_TRADE_HYPOTHESIS_WITH_KNOWLEDGE"
    ]
    assert len(all_uses) == 1 == len(uses)
    assert uses[0] == "knowledge_context.status == CONTEXT_STATUS_POPULATED"
