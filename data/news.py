from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

Sentiment = Literal["POSITIVE", "NEGATIVE", "NEUTRAL", "UNKNOWN"]

# Phase 2 Piece 16 Part 0: which classifier produced `sentiment`. AI and
# keyword classifications can carry the same `confidence` (0.6 = AI, and
# also = a two-keyword match), so without this field the two were
# indistinguishable after the fact. Trailing + defaulted: every existing
# positional NewsItem(...) construction keeps working unchanged.
CLASSIFICATION_SOURCE_AI = "AI"
CLASSIFICATION_SOURCE_KEYWORD = "KEYWORD"
CLASSIFICATION_SOURCE_UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class NewsItem:
    timestamp: datetime
    headline: str
    source: str
    relevance: float
    sentiment: Sentiment
    confidence: float
    classification_source: str = CLASSIFICATION_SOURCE_UNKNOWN


def aggregate_sentiment(items: list[NewsItem]) -> float:
    """News is a bounded supporting feature, never a trade trigger."""
    if not items:
        return 0.0
    weights = {"POSITIVE": 1.0, "NEGATIVE": -1.0, "NEUTRAL": 0.0, "UNKNOWN": 0.0}
    return sum(weights[i.sentiment] * i.confidence * i.relevance for i in items) / len(items)
