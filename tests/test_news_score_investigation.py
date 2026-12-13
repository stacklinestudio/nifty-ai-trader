"""Phase 2 Piece 16 Part 0: news-score investigation -- regression tests
pinning the alignment semantics, the component data-quality check, the
classification_source provenance, and the additive report/dashboard
labels. Fixtures and fakes only (network hard-blocked)."""

from __future__ import annotations

import inspect
from datetime import date, datetime

import pytest

from agents.research_agents import NewsAgent
from ai.router import AIRouter
from ai.schemas import AIAnalysis
from config import IST, Settings
from data import rss_news
from data.news import CLASSIFICATION_SOURCE_UNKNOWN, NewsItem
from execution.decision_ledger import build_market_state_snapshot
from execution.live_context import _alignment_score, _news_score
from intelligence.market_regime import Regime
from intelligence.signal_engine import SignalEngine
from learning.score_component_quality import (
    COMPONENTS,
    FLAG_ALWAYS_NEUTRAL,
    FLAG_CONSTANT,
    FLAG_LOW_CARDINALITY,
    FLAG_NEAR_CONSTANT,
    FLAG_SIGN_LABEL_CONFLICT,
    WEIGHTS,
    assess_component_quality,
    component_limitations,
    expected_alignment_sign,
)
from monitoring import live_status_server
from reports.day_session_report import build_day_session_report
from storage.database import Database, SignalRecord
from tests._network_guard import block_real_network  # noqa: F401 - autouse guard

NOW = datetime(2026, 9, 8, 11, 45, tzinfo=IST)


def _item(sentiment: str, confidence: float = 0.6, relevance: float = 1.0) -> NewsItem:
    return NewsItem(NOW, "fixture headline", "fixture", relevance, sentiment, confidence)


# --- alignment semantics (pinned) ---


def test_bullish_news_on_a_put_candidate_scores_negative_and_on_a_call_positive():
    assert _alignment_score("BULLISH", "PUT", 16.0) == -16.0
    assert _alignment_score("BULLISH", "CALL", 16.0) == 16.0
    assert _alignment_score("BEARISH", "PUT", 12.0) == 12.0
    assert _alignment_score("BEARISH", "CALL", 12.0) == -12.0


@pytest.mark.parametrize("direction", ["NEUTRAL", "UNKNOWN"])
@pytest.mark.parametrize("candidate", ["CALL", "PUT"])
def test_neutral_and_unknown_score_exactly_zero(direction, candidate):
    assert _alignment_score(direction, candidate, 40.0) == 0.0


def test_empty_news_is_unknown_with_zero_score_and_zero_confidence():
    result = NewsAgent().run({"news_items": []})
    assert result.data["direction"] == "UNKNOWN" and result.confidence == 0
    assert _news_score({"news_items": []}, "PUT") == (0.0, "UNKNOWN")


def test_news_confidence_is_capped_at_40():
    result = NewsAgent().run({"news_items": [_item("POSITIVE", confidence=1.0)] * 3})
    assert result.data["direction"] == "BULLISH" and result.confidence == 40.0
    assert _news_score({"news_items": [_item("POSITIVE", confidence=1.0)]}, "PUT") == (-40.0, "BULLISH")


def test_the_real_minus_16_case_reproduces_from_the_formula():
    """The 8 real rows: aggregate sentiment +0.16 -> BULLISH, confidence 16;
    on a PUT candidate the alignment score is -16.0 (correct, not a bug)."""
    items = [_item("POSITIVE", confidence=0.4, relevance=0.4)]  # 1 * 0.4 * 0.4 = 0.16
    score, direction = _news_score({"news_items": items}, "PUT")
    assert direction == "BULLISH" and score == pytest.approx(-16.0)


def test_news_moves_confidence_by_at_most_one_point_either_side_of_neutral():
    engine = SignalEngine()
    base = {"timestamp": NOW, "regime": Regime.TREND_UP, "technical": 75, "opening": 80, "volume": 50, "option": 75}
    neutral = engine.evaluate(**base, news=0).confidence
    assert engine.evaluate(**base, news=40).confidence - neutral == pytest.approx(1.0)
    assert neutral - engine.evaluate(**base, news=-40).confidence == pytest.approx(1.0)


# --- component data-quality check ---


def test_quality_weights_mirror_the_signal_engine():
    source = inspect.getsource(SignalEngine.evaluate)
    for component, weight in WEIGHTS.items():
        assert f"{weight}" in source.replace("0.10", "0.1") or f"{weight:.3f}".rstrip("0") in source, component
    assert set(WEIGHTS) == set(COMPONENTS)


def _sig(direction="PUT", **kw):
    base = {"direction": direction, "technical_score": 75.0, "opening_score": 50.0, "volume_score": 50.0,
            "option_score": 20.0, "global_score": 0.1, "news_score": 0.0, "risk_penalty": 0.0,
            "news_direction": "NEUTRAL", "global_direction": "BULLISH"}
    base.update(kw)
    return base


def test_quality_flags_constant_near_constant_low_cardinality_and_always_neutral():
    signals = [_sig(technical_score=45.0 if i % 2 else 75.0, opening_score=40.0 + i,
                    option_score=(20.0, 50.0, 75.0)[i % 3], global_score=0.1 + i / 1000,
                    volume_score=50.0 + i) for i in range(12)]
    by = {q.component: q for q in assess_component_quality(signals)}
    assert by["technical_score"].flags == (FLAG_LOW_CARDINALITY,)
    assert by["option_score"].flags == (FLAG_LOW_CARDINALITY,)
    assert FLAG_NEAR_CONSTANT in by["global_score"].flags
    assert by["risk_penalty"].flags == (FLAG_CONSTANT,)
    assert FLAG_ALWAYS_NEUTRAL in by["news_score"].flags and FLAG_CONSTANT in by["news_score"].flags
    assert by["opening_score"].flags == () and by["opening_score"].limitation is None
    assert "+/-1.0 confidence pt" in by["news_score"].limitation


def test_sign_label_conflicts_are_flagged_only_against_the_alignment_rule():
    correct = [_sig("PUT", news_score=-16.0, news_direction="BULLISH")] * 4
    assert assess_component_quality(correct)[COMPONENTS.index("news_score")].sign_label_conflicts == 0
    broken = correct + [_sig("CALL", news_score=-16.0, news_direction="BULLISH")]
    quality = assess_component_quality(broken)[COMPONENTS.index("news_score")]
    assert quality.sign_label_conflicts == 1 and FLAG_SIGN_LABEL_CONFLICT in quality.flags
    assert expected_alignment_sign("BULLISH", "PUT") == -1 and expected_alignment_sign("NEUTRAL", "CALL") == 0
    assert expected_alignment_sign("BULLISH", "NO_TRADE") is None


def test_no_signals_produce_no_flags():
    assert component_limitations([]) == []
    assert all(q.observations == 0 and q.flags == () for q in assess_component_quality([]))


# --- classification_source provenance ---

_HEADLINES = [
    {"title": "Nifty surges to record high", "description": "", "timestamp": NOW, "source": "fixture"},
    {"title": "Markets mixed ahead of data", "description": "", "timestamp": NOW, "source": "fixture"},
]


class _ClassifyingProvider:
    model = "claude-haiku-4-5-20251001"

    def __init__(self, shape_ok: bool = True) -> None:
        self.shape_ok = shape_ok

    def analyze(self, task, facts):
        n = len(facts["headlines"]) if self.shape_ok else 1
        return AIAnalysis("s", 50.0, source_facts={"structured": {
            "classifications": [{"sentiment": "NEUTRAL", "relevance": 0.5}] * n}})


def test_positional_news_items_keep_working_and_default_to_unknown_source():
    item = NewsItem(NOW, "h", "s", 1.0, "POSITIVE", 1.0)
    assert item.classification_source == CLASSIFICATION_SOURCE_UNKNOWN == "UNKNOWN"


def test_rss_items_record_ai_or_keyword_classification_source(monkeypatch):
    monkeypatch.setattr(rss_news, "fetch_raw_headlines", lambda feeds=None: [dict(h) for h in _HEADLINES])
    ai_items = rss_news.fetch_recent_news(AIRouter(_ClassifyingProvider()))
    assert [i.classification_source for i in ai_items] == ["AI", "AI"]
    fallback = rss_news.fetch_recent_news(AIRouter(_ClassifyingProvider(shape_ok=False)))
    assert [i.classification_source for i in fallback] == ["KEYWORD", "KEYWORD"]
    assert [i.classification_source for i in rss_news.fetch_recent_news(None)] == ["KEYWORD", "KEYWORD"]


def test_the_decision_ledger_persists_classification_source():
    features = {"ema_fast": 1, "ema_slow": 1, "close": 24080.0, "vwap": 24080.0, "atr": 5.0, "momentum": 0.0}
    snapshot = build_market_state_snapshot(
        candidate_id="CAND-20260908-114500-001", now=NOW, spot=24080.0, features=features,
        regime=Regime.TREND_UP, trend_direction="CALL", gap_pct=0.0, option_quotes=[], previous_option_quotes=[],
        global_context=[], news_items=[NewsItem(NOW, "h", "s", 1.0, "POSITIVE", 0.6, "AI"),
                                       NewsItem(NOW, "h2", "s", 1.0, "NEUTRAL", 0.2)],
        setups_evaluated=(), winning_setup_type="OPENING_RANGE_BREAKOUT", winning_direction="CALL",
    )
    stored = snapshot.to_dict()["news_items"]
    assert [n["classification_source"] for n in stored] == ["AI", "UNKNOWN"]


# --- additive presentation ---


def test_dashboard_tile_labels_news_as_alignment_and_shows_sentiment_separately():
    signal = _sig("PUT", news_score=-16.0, news_direction="BULLISH", setup_type="TREND_CONTINUATION",
                  regime="TREND_DOWN", confidence=60.0, timestamp=NOW.isoformat())
    view = {"latest_signal": signal, "ev_estimate": None,
            "score_component_limitations": component_limitations([signal] * 3),
            "score_component_signal_count": 3}
    html = live_status_server._render_candidate_section(view)
    assert "News (alignment vs candidate direction)" in html
    assert "News sentiment direction: BULLISH" in html
    assert "Data quality (3 signal(s) today)" in html and "risk_penalty: CONSTANT" in html
    # existing behaviour intact without the new view keys
    legacy = live_status_server._render_candidate_section({"latest_signal": signal, "ev_estimate": None})
    assert "Score attribution" in legacy and "Data quality" not in legacy


def test_day_report_labels_news_alignment_and_adds_a_sentiment_column_and_quality_flags(tmp_path):
    settings = Settings(database_path=tmp_path / "paper.db")
    database = Database(settings.database_path)
    database.initialize()
    for minute in range(3):
        database.save_signal(SignalRecord(
            timestamp=datetime(2026, 9, 8, 11, 43 + minute, tzinfo=IST), direction="PUT", confidence=58.0,
            features={"setup_type": "TREND_CONTINUATION", "regime": "TREND_DOWN", "technical_score": 75.0,
                      "opening_score": 58.9 + minute, "volume_score": 50.2 + minute, "option_score": 20.0,
                      "global_score": 0.1, "global_direction": "BULLISH", "news_score": -16.0,
                      "news_direction": "BULLISH", "risk_penalty": 0.0, "data_completeness": 100.0,
                      "cleared_threshold": False},
        ))
    report = build_day_session_report(database, settings, date(2026, 9, 8))
    assert "News (alignment vs candidate direction) | News Sentiment" in report
    assert "| -16.0 | BULLISH |" in report
    assert "**Score-component data quality**" in report
    assert "news_score: CONSTANT" in report
