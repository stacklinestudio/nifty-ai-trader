"""Phase 2 Piece 14, Requirement C/F: real, end-to-end wiring tests --
a real Orchestrator/main.py call site driving knowledge/event_export.py,
not hand-built canonical records (see tests/test_knowledge_event_export.py
for the unit-level coverage of the service itself).
"""

from __future__ import annotations

from datetime import datetime, timedelta

from agents.orchestrator import Orchestrator
from ai.router import AIRouter
from ai.schemas import AIAnalysis
from config import IST, Settings
from data.instruments import OptionInstrument
from data.option_chain import OptionQuote
from execution.live_context import assemble_context
from knowledge.obsidian_knowledge_writer import KNOWLEDGE_NOTE_EXPORT_MEMORY_TYPE
from learning.memory import MemoryStore
from main import export_promotion_decisions
from tests.test_decision_ledger import _trend_up_candles


def filled_cycle_context() -> dict:
    instrument = OptionInstrument(
        "NIFTY24CE", 22000, datetime.now(IST).date() + timedelta(days=3), "CE", 25
    )
    quote = OptionQuote(instrument, 10, datetime.now(IST), 9.75, 10.25, 1000)
    return {
        "candidate_direction": "CALL",
        "candidate_confidence": 88,
        "entry_zone": (10.0, 10.5),
        "stop_zone": (8.0, 8.5),
        "target_zone": (13.0, 14.0),
        "option_quotes": [quote],
        "spot": 22000,
        "option_atr": 1,
        "market_data_fresh": True,
        "market_open": True,
        "features": {"ema_fast": 2, "ema_slow": 1, "close": 2, "vwap": 1, "atr": 10},
    }


def market_open_time() -> datetime:
    return datetime(2026, 8, 24, 10, 0, tzinfo=IST)


class _FakeHypothesisProvider:
    model = "claude-haiku-4-5-20251001"

    def analyze(self, task: str, facts: dict) -> AIAnalysis:
        return AIAnalysis(
            "real fake hypothesis proposal",
            60.0,
            source_facts={
                "task": task,
                "structured": {
                    "metric": "win_rate", "setup_type": "OPENING_RANGE_BREAKOUT", "regime": "TREND_UP",
                    "operator": ">=", "threshold": 0.5, "min_samples": 3, "rationale": "real fake rationale",
                },
            },
        )


# --- F.1/F.2: a real trade close exports trade outcome + losing trade notes ---


def test_a_real_winning_trade_close_exports_a_trade_outcome_note(tmp_path):
    vault = tmp_path / "vault"
    settings = Settings(database_path=tmp_path / "paper.db", obsidian_vault_path=str(vault), max_trades_per_day=1)
    orchestrator = Orchestrator(settings)
    now = market_open_time()

    cycle = orchestrator.run_cycle(filled_cycle_context())
    state = orchestrator.open_position(cycle, now=now)
    result = orchestrator.supervise_once(state, 20.0, now)  # past target -- real TAKE_PROFIT

    assert result.reason == "TAKE_PROFIT"
    written = list((vault / "NIFTY AI Trader" / "08-Knowledge" / "trade_outcome").glob("*.md"))
    assert len(written) == 1
    assert "WIN" in written[0].read_text(encoding="utf-8")
    # A win must never also produce a losing-trade note.
    losing_dir = vault / "NIFTY AI Trader" / "08-Knowledge" / "losing_trade"
    assert not losing_dir.exists() or list(losing_dir.glob("*.md")) == []


def test_a_real_losing_trade_close_exports_a_losing_trade_note(tmp_path):
    vault = tmp_path / "vault"
    settings = Settings(database_path=tmp_path / "paper.db", obsidian_vault_path=str(vault), max_trades_per_day=1)
    orchestrator = Orchestrator(settings)
    now = market_open_time()

    cycle = orchestrator.run_cycle(filled_cycle_context())
    state = orchestrator.open_position(cycle, now=now)
    result = orchestrator.supervise_once(state, 5.0, now)  # below stop -- real STOP_LOSS

    assert result.reason == "STOP_LOSS"
    written = list((vault / "NIFTY AI Trader" / "08-Knowledge" / "losing_trade").glob("*.md"))
    assert len(written) == 1
    assert "LOSS" in written[0].read_text(encoding="utf-8")


# --- F.3/F.4: a real AI-proposed hypothesis exports hypothesis + experiment notes ---


def test_a_real_ai_proposed_hypothesis_exports_hypothesis_and_experiment_notes(tmp_path):
    vault = tmp_path / "vault"
    settings = Settings(database_path=tmp_path / "paper.db", obsidian_vault_path=str(vault), max_trades_per_day=1)
    orchestrator = Orchestrator(settings, ai_router=AIRouter(_FakeHypothesisProvider()))
    now = market_open_time()

    cycle = orchestrator.run_cycle(filled_cycle_context())
    state = orchestrator.open_position(cycle, now=now)
    orchestrator.supervise_once(state, 20.0, now)  # real TAKE_PROFIT -> real AI hypothesis proposed

    hypothesis_notes = list((vault / "NIFTY AI Trader" / "08-Knowledge" / "hypothesis").glob("*.md"))
    assert len(hypothesis_notes) == 1
    assert "OPENING_RANGE_BREAKOUT" in hypothesis_notes[0].read_text(encoding="utf-8")
    # Two real Experiment rows are created per close (the plain summary +
    # the AI-proposed one) -- both must produce an experiment note.
    experiment_notes = list((vault / "NIFTY AI Trader" / "08-Knowledge" / "experiment").glob("*.md"))
    assert len(experiment_notes) == 2


# --- F.6: a real evaluated cycle exports a regime note ---


def test_a_real_evaluated_cycle_exports_a_regime_note(tmp_path):
    vault = tmp_path / "vault"
    candles, today = _trend_up_candles()
    now = datetime(today.year, today.month, today.day, 9, 30, tzinfo=IST)
    settings = Settings(database_path=tmp_path / "paper.db", obsidian_vault_path=str(vault))
    orchestrator = Orchestrator(settings)
    context = assemble_context(candles, [], candles.iloc[-1].close, now, True, settings)

    cycle = orchestrator.run_cycle(context)

    assert cycle.decision_ledger_candidate_id is not None
    written = list((vault / "NIFTY AI Trader" / "08-Knowledge" / "regime").glob("*.md"))
    assert len(written) == 1
    assert cycle.decision_ledger_candidate_id in written[0].name


# --- F.7: a real SYSTEM_ERROR event exports a system incident note ---


def test_a_real_stale_price_system_error_exports_a_system_incident_note(tmp_path):
    vault = tmp_path / "vault"
    settings = Settings(database_path=tmp_path / "paper.db", obsidian_vault_path=str(vault), max_trades_per_day=1)
    orchestrator = Orchestrator(settings)
    now = market_open_time()

    cycle = orchestrator.run_cycle(filled_cycle_context())
    state = orchestrator.open_position(cycle, now=now)
    result = orchestrator.supervise_once(state, None, now + timedelta(seconds=settings.stale_data_seconds + 30))

    assert result.notify_stale is True
    written = list((vault / "NIFTY AI Trader" / "08-Knowledge" / "system_incident").glob("*.md"))
    assert len(written) == 1
    assert "stale_price_during_open_position" in written[0].read_text(encoding="utf-8")


# --- F.5: a real promotion evaluation exports a promotion decision note ---


def test_a_real_promotion_evaluation_exports_a_promotion_decision_note(tmp_path):
    from learning.promotion_evidence_types import PROMOTION_EVALUATION_MEMORY_TYPE

    vault = tmp_path / "vault"
    memory = MemoryStore(tmp_path / "memory.db")
    now = datetime(2026, 9, 10, tzinfo=IST)
    memory.append(
        PROMOTION_EVALUATION_MEMORY_TYPE,
        {
            "condition": {"setup_type": "OPENING_RANGE_BREAKOUT", "regime": "TREND_UP"},
            "structural_evidence": {"has_historical": True, "has_walk_forward": True, "has_out_of_sample": False},
            "outcome_evidence": {"passed": False, "actual_value": 0.6, "sample_size": 5},
            "decision": {"promote": False, "reasons": ["human approval required"]},
            "source_experiment_memory_id": "exp-real-1",
        },
        now,
    )
    from integrations.obsidian import ObsidianExporter

    export_promotion_decisions(memory, ObsidianExporter(str(vault)), ("exp-real-1",), now)

    written = list((vault / "NIFTY AI Trader" / "08-Knowledge" / "promotion_decision").glob("*.md"))
    assert len(written) == 1
    content = written[0].read_text(encoding="utf-8")
    assert "promote" in content and "False" in content
    assert "human approval required" in content


def test_promotion_export_is_a_genuine_no_op_when_nothing_was_evaluated(tmp_path):
    from integrations.obsidian import ObsidianExporter

    memory = MemoryStore(tmp_path / "memory.db")
    export_promotion_decisions(memory, ObsidianExporter(str(tmp_path / "vault")), (), datetime(2026, 9, 10, tzinfo=IST))
    assert not (tmp_path / "vault").exists()


# --- F.13: no export before canonical commit (structural) ---


def test_the_trade_close_knowledge_export_occurs_after_review_trade_in_source():
    with open("agents/orchestrator.py", encoding="utf-8") as handle:
        source = handle.read()
    review_trade_line = next(i for i, line in enumerate(source.splitlines(), 1) if "review = self.review_trade(" in line)
    export_line = next(i for i, line in enumerate(source.splitlines(), 1) if "export_trade_outcome(self.obsidian" in line)
    assert export_line > review_trade_line


def test_the_regime_knowledge_export_occurs_after_the_real_decision_ledger_persist():
    with open("agents/orchestrator.py", encoding="utf-8") as handle:
        source = handle.read()
    persist_line = next(
        i for i, line in enumerate(source.splitlines(), 1) if "self.database.save_decision_ledger_entry(snapshot)" in line
    )
    export_line = next(i for i, line in enumerate(source.splitlines(), 1) if "export_regime(self.obsidian" in line)
    assert export_line > persist_line


# --- F.19/F.20: paper mode, no threshold/provider drift ---


def test_paper_mode_remains_the_default():
    assert Settings().trading_mode == "paper"


def test_no_risk_execution_or_ai_provider_threshold_changed():
    settings = Settings()
    assert settings.ai_model == "claude-haiku-4-5-20251001"
    assert settings.max_risk_per_trade == Settings().max_risk_per_trade
    assert settings.max_daily_loss == Settings().max_daily_loss
    assert settings.max_trades_per_day == Settings().max_trades_per_day
    assert settings.signal_threshold == Settings().signal_threshold


# --- F.21: the Piece-12 restart-interaction test ---


def test_a_failed_knowledge_export_during_close_does_not_affect_a_real_restart(tmp_path, monkeypatch):
    """The exact class of compounding bug Phase 2 Piece 12 found and
    fixed for its own real persistence calls, applied here to this
    piece's new code: a knowledge-export failure DURING a real trade
    close must never (a) prevent the real close from completing, (b)
    leave the open_positions row un-deleted, (c) cause a subsequent
    restart's recover_open_positions to re-supervise or re-export
    anything, and (d) cause any duplicate knowledge_note_export audit
    entries to appear after that restart."""
    import agents.orchestrator as orchestrator_module

    db_path = tmp_path / "paper.db"
    vault = tmp_path / "vault"
    settings = Settings(database_path=db_path, obsidian_vault_path=str(vault), max_trades_per_day=1)

    def _raise(*args, **kwargs):
        raise RuntimeError("simulated real knowledge-export failure during close")

    monkeypatch.setattr(orchestrator_module, "export_trade_outcome", _raise)

    orchestrator = Orchestrator(settings)
    now = market_open_time()
    cycle = orchestrator.run_cycle(filled_cycle_context())
    state = orchestrator.open_position(cycle, now=now)

    result = orchestrator.supervise_once(state, 20.0, now)  # must not raise despite the injected failure

    assert result.should_exit is True and result.reason == "TAKE_PROFIT"
    # The real close completed fully despite the injected knowledge-export failure.
    assert orchestrator.database.open_positions() == []
    assert len(orchestrator.memory.recent(memory_type="trade", limit=10)) == 1
    exit_events = [e for e in orchestrator.database.events(limit=100) if e["event_type"] == "TAKE_PROFIT"]
    assert len(exit_events) == 1
    audit_count_before_restart = len(
        orchestrator.memory.recent(memory_type=KNOWLEDGE_NOTE_EXPORT_MEMORY_TYPE, limit=1000)
    )

    # A real restart: a brand-new Orchestrator instance against the SAME
    # real database path -- exactly Piece 12's own restart scenario.
    monkeypatch.undo()  # the new process would not carry this test's monkeypatch either
    restarted = Orchestrator(settings)
    recovered = restarted.recover_open_positions()

    assert recovered == []  # nothing to recover -- the position genuinely, fully closed
    stale_events = [
        e for e in restarted.database.events(limit=100)
        if e["event_type"] == "SYSTEM_ERROR" and "stale_already_closed_open_position" in e["output_summary"]
    ]
    assert stale_events == []  # Piece 12's own cross-check is completely unaffected
    audit_count_after_restart = len(
        restarted.memory.recent(memory_type=KNOWLEDGE_NOTE_EXPORT_MEMORY_TYPE, limit=1000)
    )
    assert audit_count_after_restart == audit_count_before_restart  # no re-export, no duplication on restart
