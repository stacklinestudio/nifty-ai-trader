"""Phase 2 Piece 13, Requirement E: knowledge/index.py."""

from __future__ import annotations

from datetime import datetime

from config import IST
from knowledge.index import MAX_INDEX_LIMIT, IndexQuery, query_index
from knowledge.schema import ENTITY_REGIME, ENTITY_TRADE_OUTCOME, build_knowledge_note

NOW = datetime(2026, 9, 10, tzinfo=IST)


def _notes(n: int, entity_type: str = ENTITY_TRADE_OUTCOME, **tags) -> list:
    return [
        build_knowledge_note(
            entity_type=entity_type, entity_id=f"id-{i:03d}", source_record_ids=(f"id-{i:03d}",),
            title=f"T{i}", body=f"body {i}", now=NOW, tags=tags,
        )
        for i in range(n)
    ]


def test_query_by_entity_type():
    notes = _notes(3, ENTITY_TRADE_OUTCOME) + _notes(2, ENTITY_REGIME)

    result = query_index(notes, IndexQuery(entity_type=ENTITY_REGIME))

    assert result.total_matched == 2
    assert all(n.entity_type == ENTITY_REGIME for n in result.returned)


def test_query_by_entity_id():
    notes = _notes(5)

    result = query_index(notes, IndexQuery(entity_id="id-002"))

    assert len(result.returned) == 1
    assert result.returned[0].entity_id == "id-002"


def test_query_by_tag_filter_regime():
    notes = _notes(2, regime="TREND_UP") + _notes(3, regime="TREND_DOWN")

    result = query_index(notes, IndexQuery(tag_filters={"regime": "TREND_UP"}))

    assert result.total_matched == 2


def test_query_by_status():
    a = build_knowledge_note(entity_type=ENTITY_TRADE_OUTCOME, entity_id="a", source_record_ids=(), title="A", body="x", now=NOW, status="WIN")
    b = build_knowledge_note(entity_type=ENTITY_TRADE_OUTCOME, entity_id="b", source_record_ids=(), title="B", body="x", now=NOW, status="LOSS")

    result = query_index([a, b], IndexQuery(status="LOSS"))

    assert result.total_matched == 1
    assert result.returned[0].entity_id == "b"


def test_result_is_bounded_to_the_requested_limit():
    notes = _notes(10)

    result = query_index(notes, IndexQuery(limit=3))

    assert len(result.returned) == 3
    assert result.total_matched == 10
    assert result.truncated is True


def test_a_caller_requested_limit_above_the_hard_cap_is_clamped():
    notes = _notes(MAX_INDEX_LIMIT + 50)

    result = query_index(notes, IndexQuery(limit=MAX_INDEX_LIMIT + 50))

    assert len(result.returned) == MAX_INDEX_LIMIT


def test_ordering_is_deterministic_across_repeated_queries():
    notes = _notes(20)
    import random

    shuffled = notes.copy()
    random.Random(42).shuffle(shuffled)

    first = query_index(notes, IndexQuery(limit=50)).returned
    second = query_index(shuffled, IndexQuery(limit=50)).returned

    assert [n.entity_id for n in first] == [n.entity_id for n in second]
    assert [n.entity_id for n in first] == sorted(n.entity_id for n in notes)


def test_no_match_returns_an_explicit_empty_result_never_raises():
    result = query_index([], IndexQuery(entity_type=ENTITY_REGIME))

    assert result.returned == ()
    assert result.total_matched == 0
    assert result.truncated is False


def test_the_index_never_mutates_its_input_list():
    notes = _notes(5)
    original = list(notes)

    query_index(notes, IndexQuery(limit=2))

    assert notes == original


def test_a_zero_or_negative_limit_returns_nothing_not_an_error():
    notes = _notes(5)

    assert query_index(notes, IndexQuery(limit=0)).returned == ()
    assert query_index(notes, IndexQuery(limit=-1)).returned == ()
