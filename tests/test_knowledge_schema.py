"""Phase 2 Piece 13: knowledge/schema.py."""

from __future__ import annotations

from datetime import datetime

import pytest

from config import IST
from knowledge.schema import ENTITY_TRADE_OUTCOME, build_knowledge_note

NOW = datetime(2026, 9, 10, tzinfo=IST)


def test_content_hash_is_deterministic_for_identical_body():
    a = build_knowledge_note(
        entity_type=ENTITY_TRADE_OUTCOME, entity_id="abc", source_record_ids=("abc",),
        title="T", body="real body content", now=NOW,
    )
    b = build_knowledge_note(
        entity_type=ENTITY_TRADE_OUTCOME, entity_id="abc", source_record_ids=("abc",),
        title="T", body="real body content", now=datetime(2099, 1, 1, tzinfo=IST),
    )

    assert a.content_hash == b.content_hash  # same real body -- same hash, regardless of when built
    assert a.created_at != b.created_at  # created_at legitimately differs


def test_content_hash_changes_when_the_real_body_changes():
    a = build_knowledge_note(
        entity_type=ENTITY_TRADE_OUTCOME, entity_id="abc", source_record_ids=("abc",),
        title="T", body="real body content", now=NOW,
    )
    b = build_knowledge_note(
        entity_type=ENTITY_TRADE_OUTCOME, entity_id="abc", source_record_ids=("abc",),
        title="T", body="a genuinely different real body", now=NOW,
    )

    assert a.content_hash != b.content_hash


def test_stable_slug_is_derived_from_entity_type_and_id_never_a_timestamp():
    note = build_knowledge_note(
        entity_type=ENTITY_TRADE_OUTCOME, entity_id="real-uuid-1", source_record_ids=("real-uuid-1",),
        title="T", body="x", now=NOW,
    )
    later = build_knowledge_note(
        entity_type=ENTITY_TRADE_OUTCOME, entity_id="real-uuid-1", source_record_ids=("real-uuid-1",),
        title="T", body="x", now=datetime(2099, 1, 1, tzinfo=IST),
    )

    assert note.stable_slug() == later.stable_slug()
    assert "2026" not in note.stable_slug()
    assert "2099" not in later.stable_slug()


def test_wiki_link_uses_the_stable_slug():
    note = build_knowledge_note(
        entity_type=ENTITY_TRADE_OUTCOME, entity_id="real-uuid-1", source_record_ids=("real-uuid-1",),
        title="T", body="x", now=NOW,
    )

    assert note.wiki_link() == f"[[{note.stable_slug()}]]"


def test_unknown_entity_type_is_rejected():
    with pytest.raises(ValueError, match="unknown entity_type"):
        build_knowledge_note(
            entity_type="not_a_real_entity_type", entity_id="x", source_record_ids=(),
            title="T", body="x", now=NOW,
        )


def test_slug_is_filesystem_safe_even_for_ids_with_special_characters():
    note = build_knowledge_note(
        entity_type=ENTITY_TRADE_OUTCOME, entity_id="CAND-2026/09/10 093000:001", source_record_ids=(),
        title="T", body="x", now=NOW,
    )

    unsafe = set('/\\:*?"<>|')
    assert not (unsafe & set(note.stable_slug()))


def test_to_dict_round_trips_every_real_field():
    note = build_knowledge_note(
        entity_type=ENTITY_TRADE_OUTCOME, entity_id="abc", source_record_ids=("abc", "def"),
        title="T", body="x", now=NOW, links=("[[y]]",), status="LOSS", confidence=80.0,
        tags={"regime": "TREND_UP"},
    )

    payload = note.to_dict()

    assert payload["entity_id"] == "abc"
    assert payload["source_record_ids"] == ["abc", "def"]
    assert payload["links"] == ["[[y]]"]
    assert payload["status"] == "LOSS"
    assert payload["confidence"] == 80.0
    assert payload["tags"] == {"regime": "TREND_UP"}
