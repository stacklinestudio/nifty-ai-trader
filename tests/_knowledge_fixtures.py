"""Phase 2 Piece 15: shared FIXTURE builders for the knowledge-research
tests. Every record built here is synthetic test data in a tmp_path
MemoryStore -- never a claim about a real trade (production has 0
closed trades)."""

from __future__ import annotations

import dataclasses
from datetime import datetime
from pathlib import Path

from ai.prompts import POST_TRADE_HYPOTHESIS
from ai.schemas import AIAnalysis
from config import IST, Settings
from knowledge.research_context import EVIDENCE_CANONICAL_FACT
from knowledge.research_retrieval import PROVENANCE_CANONICAL_MEMORY, KnowledgeCandidate
from knowledge.schema import build_knowledge_note
from learning.experiment_manager import Experiment, create_experiment
from learning.memory import MemoryStore
from learning.trade_memory import record_trade
from learning.trade_outcome import build_trade_outcome_record
from tests.test_trade_outcome import _real_shaped_review_context

T0 = datetime(2026, 9, 10, 9, 0, tzinfo=IST)

VALID_HYPOTHESIS = {
    "metric": "win_rate",
    "setup_type": "OPENING_RANGE_BREAKOUT",
    "regime": "TREND_UP",
    "operator": ">=",
    "threshold": 0.5,
    "min_samples": 20,
    "rationale": "fixture rationale",
}


def isolated_settings(tmp_path: Path, **overrides) -> Settings:
    """Settings with every credential blanked and the AI provider
    unavailable, whatever .env.local contains -- so nothing in a test can
    reach Kite, Anthropic, Discord, or Telegram."""
    blank = {
        "kite_api_key": "", "kite_api_secret": "", "anthropic_api_key": "",
        "ai_provider": "unavailable", "telegram_bot_token": "", "telegram_chat_id": "",
        "discord_webhook_url": "", "discord_webhook_market_research": "", "discord_webhook_signals": "",
        "discord_webhook_trades": "", "discord_webhook_risk": "", "discord_webhook_system": "",
        "discord_webhook_daily_report": "", "obsidian_vault_path": "",
        "database_path": tmp_path / "paper.db",
    }
    blank.update(overrides)
    return dataclasses.replace(Settings(), **blank)


def candidate(
    entity_type: str,
    entity_id: str,
    *,
    at: datetime,
    body: str | None = None,
    status: str | None = None,
    tags: dict[str, str] | None = None,
    evidence_class: str = EVIDENCE_CANONICAL_FACT,
    created_at: datetime | None = None,
    event_time: str | None | object = ...,
) -> KnowledgeCandidate:
    note = build_knowledge_note(
        entity_type=entity_type,
        entity_id=entity_id,
        source_record_ids=(entity_id,),
        title=f"{entity_type} {entity_id}",
        body=body if body is not None else f"# {entity_type} {entity_id}\n\n- **fixture**: true\n",
        now=created_at or at,
        status=status,
        tags=tags,
    )
    return KnowledgeCandidate(
        note=note,
        event_time=at.isoformat() if event_time is ... else event_time,
        evidence_class=evidence_class,
        provenance=PROVENANCE_CANONICAL_MEMORY,
    )


def seed_trade(memory: MemoryStore, at: datetime, outcome: str = "LOSS", pnl: float = -325.0) -> str:
    record = build_trade_outcome_record(_real_shaped_review_context(pnl=pnl, outcome=outcome)).to_dict()
    record_trade(memory, record, at)
    return record["outcome_id"]


def seed_ai_hypothesis_experiment(memory: MemoryStore, at: datetime, rationale: str = "fixture rationale") -> str:
    condition = dict(VALID_HYPOTHESIS, rationale=rationale)
    return create_experiment(
        memory,
        Experiment("AI hypothesis: fixture", {"source": "ai_proposed", "hypothesis_condition": condition}, "v2"),
        at,
    )


def seed_plain_experiment(memory: MemoryStore, at: datetime) -> str:
    return create_experiment(
        memory,
        Experiment(
            "OPENING_RANGE_BREAKOUT exiting via STOP_LOSS produced LOSS (pnl=-325.0).",
            {"setup_type": "OPENING_RANGE_BREAKOUT", "entry_regime": "TREND_UP"},
            "v2",
        ),
        at,
    )


def seed_promotion(memory: MemoryStore, at: datetime, promote: bool = False) -> str:
    return memory.append(
        "promotion_evaluation",
        {
            "condition": {"setup_type": "OPENING_RANGE_BREAKOUT", "regime": "TREND_UP"},
            "decision": {"promote": promote, "reasons": ["human approval"] if not promote else []},
            "structural_evidence": {"has_historical": True, "has_walk_forward": False, "has_out_of_sample": False},
            "outcome_evidence": {"passed": False, "actual_value": 0.4, "sample_size": 5},
            "source_experiment_memory_id": "exp-fixture",
        },
        at,
    )


class RecordingProvider:
    """Deterministic fake Claude: records every (task, facts) it is given
    and returns a fixed response. Never touches the network."""

    model = "claude-haiku-4-5-20251001"

    def __init__(self, structured: dict | None = None, summary: str = "fixture summary") -> None:
        self.calls: list[tuple[str, dict]] = []
        self.structured = dict(VALID_HYPOTHESIS) if structured is None else structured
        self.summary = summary

    def analyze(self, task: str, facts: dict) -> AIAnalysis:
        self.calls.append((task, facts))
        structured = self.structured if task.startswith(POST_TRADE_HYPOTHESIS) else {}
        return AIAnalysis(self.summary, 55.0, source_facts={"task": task, "structured": structured})

    def hypothesis_calls(self) -> list[tuple[str, dict]]:
        return [(t, f) for t, f in self.calls if t.startswith(POST_TRADE_HYPOTHESIS)]
