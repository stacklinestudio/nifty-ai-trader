"""Chief coordinator for the V2 paper-only, event-driven agent workflow."""

from __future__ import annotations

import json
import time as time_module
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from agents.contracts import AgentResult, Decision, TradeThesis, Validation
from agents.research_agents import (
    BreadthAgent,
    GlobalResearchAgent,
    IndiaMarketAgent,
    NewsAgent,
    SignalHunterAgent,
    TechnicalAgent,
    VolatilityAgent,
)
from agents.trade_validator import IndependentTradeValidator
from agents.trading_agents import (
    ExecutionAgent,
    OptionsAgent,
    PostTradeAgent,
    RiskAgent,
    TradeBuilderAgent,
    TradeSupervisorAgent,
)
from ai.provider import build_ai_provider
from ai.refresh_cache import RefreshingAIRouter
from ai.router import AIRouter
from config import IST, Settings
from events.bus import EventBus
from events.contracts import Event, EventType
from evidence.agent_output_artifact import (
    build_agent_output_artifacts,
    record_agent_output_artifacts,
)
from evidence.decision_artifact import build_decision_artifact, record_decision_artifact
from execution.paper_broker import PaperBroker
from execution.position_persistence import position_state_from_dict, position_state_to_dict
from execution.position_supervisor import PositionState, TickResult
from execution.position_supervisor import tick as supervise_tick
from execution.session_state import (
    RestartDiagnosis,
    SessionState,
    build_fail_closed_state,
    diagnose_restart,
    fresh_session_state,
    load_session_state,
    parse_session_state,
    save_session_state,
)
from integrations.discord import DiscordNotifier, webhooks_by_category_from_settings
from integrations.obsidian import ObsidianExporter, render_decision_note
from integrations.telegram import TelegramNotifier
from knowledge.event_export import (
    export_experiment,
    export_hypothesis,
    export_losing_trade,
    export_regime,
    export_system_incident,
    export_trade_outcome,
)
from learning.evidence_provenance import SIMULATED_EVIDENCE, validate_evidence_stamp
from learning.memory import MemoryStore
from learning.trade_review_context import build_trade_review_context
from monitoring.live_status_server import dashboard_url, kite_chart_url, live_status_url
from monitoring.logger import configure_logger
from risk.risk_manager import RiskManager
from risk.trade_limits import DailyLimits
from storage.database import Database
from storage.models import SignalRecord
from strategy.eligibility import evaluate_registry_eligibility
from strategy.registry import DEFAULT_REGISTRY as DEFAULT_STRATEGY_REGISTRY
from strategy.registry import STATUS_PROMOTED, derive_strategy_status
from strategy.selection import select_strategy

logger = configure_logger(__name__)

# Phase 2 Piece 10: the honest provenance tag for a DecisionArtifact's
# `regime` field when it was read back off this cycle's own real
# score_attribution (execution/live_context.py::classify(), which
# carries no version of its own) -- distinct from execution/
# regime_detection.py::DETECTOR_VERSION, which tags a regime genuinely
# produced by that new, standalone, versioned detector instead.
LIVE_CONTEXT_REGIME_SOURCE = "live_context_inline"

_EXIT_REASON_TO_EVENT = {
    "TAKE_PROFIT": EventType.TAKE_PROFIT,
    "STOP_LOSS": EventType.STOP_LOSS,
    "THESIS_INVALIDATED": EventType.THESIS_INVALIDATED,
    "FORCED_EXIT": EventType.FORCED_EXIT,
}


@dataclass(frozen=True)
class CycleResult:
    timestamp: datetime
    agent_results: dict[str, AgentResult]
    consensus: str
    conflicting_evidence: bool
    thesis: TradeThesis | None
    validation: Validation
    risk_approved: bool
    order: dict[str, Any] | None
    # Brief 20 (Obsidian knowledge layer): the same real score_attribution
    # dict already persisted via database.save_signal below -- exposed here
    # too so open_position can carry it into PositionState without a
    # separate DB read/join. None whenever supplied_context never went
    # through the live-context pipeline (see the save_signal guard above).
    score_attribution: dict[str, Any] | None = None
    # Final Brief follow-up: the same real instrument_token _on_risk_
    # decision uses for the notification's Kite chart link, exposed here
    # too so open_position can carry it into PositionState the same way
    # score_attribution above is carried through -- letting the
    # dashboard's own current-position card build the identical real
    # kite_chart_url() for an open position, not just the notification.
    instrument_token: int | None = None
    # Phase 1 (Decision Ledger + Market State Snapshot): the real
    # candidate_id assigned this cycle (see run_cycle's own decision-ledger
    # block), when a real evaluated cycle produced one. Exposed here the
    # same way score_attribution/instrument_token already are -- callers
    # that want to cross-reference a cycle's decision-ledger row don't
    # need a separate DB read/join. None whenever decision_ledger_
    # components was absent or persistence failed (see the same fail-
    # closed try/except pattern as score_attribution above).
    decision_ledger_candidate_id: str | None = None


def _selected_option_instrument_token(context: dict[str, Any]) -> int | None:
    """The real instrument_token of whatever option OptionsAgent most
    recently selected for this cycle (`context["selected_option"]`,
    Brief 5's option_selector.py), or None when no real option was ever
    selected -- e.g. the no-candidate/backtest paths, which never
    populate this key. Never fabricated."""
    selected_option = context.get("selected_option")
    return selected_option.quote.instrument.instrument_token if selected_option else None


@dataclass
class _CycleState:
    """Scratch space bus subscribers fill in as each stage's event arrives.

    This — not a hand-threaded local variable — is how one stage's output
    reaches the next stage's handler: run_cycle populates it as far as
    research goes, then publish() synchronously runs the whole subscriber
    chain (each handler publishes the next event before returning) before
    control comes back to run_cycle to read the final state.
    """

    context: dict[str, Any]
    results: dict[str, AgentResult] = field(default_factory=dict)
    consensus: str = "UNCERTAIN"
    conflict: bool = False
    thesis: TradeThesis | None = None
    validation: Validation | None = None
    risk_approved: bool = False
    order: dict[str, Any] | None = None


def realized_pnl_from_fills(state: PositionState, exit_order: dict[str, Any]) -> float:
    """Phase 2 Piece 20: realized P&L from the PaperBroker's own fills --
    (exit fill - entry fill) x quantity - entry costs - exit costs. Before
    this, P&L used the REQUESTED entry price and ignored entry costs, which
    overstated every trade by the entry slippage and entry costs (and so
    understated the day's loss against max_daily_loss). A position persisted
    before entry fills were recorded falls back to the previous formula."""
    quantity = state.thesis.quantity
    if state.entry_fill_price is None:
        return (exit_order["fill_price"] - state.thesis.entry) * quantity - exit_order["estimated_costs"]
    return (
        (exit_order["fill_price"] - state.entry_fill_price) * quantity
        - (state.entry_costs or 0.0)
        - exit_order["estimated_costs"]
    )


class Orchestrator:
    """Each stage publishes an event on completion; the next stage is a bus
    subscriber reacting to that event, not a direct call from the previous
    stage. Risk remains a deterministic final veto."""

    def __init__(
        self,
        settings: Settings,
        database: Database | None = None,
        paper_broker: PaperBroker | None = None,
        ai_router: AIRouter | None = None,
        dry_run: bool = False,
        now: datetime | None = None,
        evidence_class: str | None = None,
    ) -> None:
        """dry_run (Brief 10): the safe, explicit replacement for manually
        zeroing every Settings notification/vault field one at a time in a
        one-off investigation script -- a real incident this session, where
        an unpatched `Orchestrator(Settings())` picked up this session's
        real Discord/Telegram credentials from .env.local and sent a
        synthetic test cycle as real notifications. dry_run=True builds
        real, genuinely unconfigured (no-op-by-construction) Telegram/
        Discord/Obsidian regardless of what settings carries -- one flag,
        not eight fields to remember. Never touches ai_router/AI provider
        selection (a separate, already-explicit mechanism via
        settings.ai_provider) -- a script that wants real AI output but no
        real notifications is exactly Brief 10 Part A's use case.

        now (Phase 2 Piece 6): the real "what day is it" this construction
        uses to load/reset today's session_state (DailyLimits.trades/
        realized_pnl, _stopped_out_today) -- defaults to a fresh real
        wall-clock read, injectable so a restart scenario can be tested
        deterministically against a real, fixed date rather than
        whatever the real calendar happens to be when tests run.
        """
        self.settings = settings
        self.database = database or Database(settings.database_path)
        self.database.initialize()
        self.bus = EventBus(self.database.save_event)
        self.paper_broker = paper_broker or PaperBroker(
            settings.tick_size, settings.entry_slippage_ticks, settings.exit_slippage_ticks
        )
        self.limits = DailyLimits(settings.max_trades_per_day, settings.max_daily_loss)
        # Brief 8 Part C: real AI enrichment, strictly synthesis/narrative
        # -- see GlobalResearchAgent/PostTradeAgent's own docstrings for
        # exactly which fields this can and cannot touch. Defaults to
        # UnavailableProvider (build_ai_provider) whenever
        # settings.ai_provider isn't explicitly "anthropic" with a real
        # key configured -- identical behavior to every prior brief.
        # Injectable (like database/paper_broker above) so
        # tests/test_ai_safety.py can prove an adversarial provider
        # cannot change a single real trade decision.
        self.ai_router = ai_router or AIRouter(build_ai_provider(settings))
        # Brief 10: GlobalResearchAgent's synthesis (and, separately,
        # data/rss_news.py's news classification via main.py's
        # context_provider -- see orchestrator.synthesis_ai_router's use
        # there) only actually calls the real provider once per
        # ai_synthesis_refresh_seconds, not once per real entry scan --
        # global market conditions/news don't meaningfully change minute to
        # minute the way price-based setup detection correctly does. Wraps
        # whatever self.ai_router ends up being (default-built or injected,
        # e.g. tests/test_ai_safety.py's adversarial provider), so this is
        # additive, not a behavior change for any test that calls run_cycle
        # once. PostTradeAgent below deliberately keeps the raw,
        # un-throttled self.ai_router -- each closed trade's own real facts
        # are genuinely different from the last one's, so reusing a cached
        # explanation across trades would be wrong, not just wasteful.
        self.synthesis_ai_router = RefreshingAIRouter(
            self.ai_router.provider, settings.ai_synthesis_refresh_seconds
        )
        self.research_agents = [
            GlobalResearchAgent(self.synthesis_ai_router),
            IndiaMarketAgent(),
            NewsAgent(),
            TechnicalAgent(),
            VolatilityAgent(),
            BreadthAgent(),
            SignalHunterAgent(),
        ]
        self.options_agent = OptionsAgent()
        self.trade_builder = TradeBuilderAgent(
            RiskManager(settings.max_risk_per_trade, settings.max_position_value),
            settings.signal_threshold,
        )
        self.risk_agent = RiskAgent(settings, self.limits)
        self.execution_agent = ExecutionAgent(self.paper_broker, settings)
        self.validator = IndependentTradeValidator()
        self.memory = MemoryStore(settings.database_path)
        # Phase 2 Piece 16: provenance stamp for canonical trade records.
        # Explicit only -- never inferred from "not dry_run" (demo_trade.py
        # builds a non-dry-run Orchestrator). dry_run=True means a
        # backtest/investigation run, so it defaults to SIMULATED; every
        # other caller writes no stamp unless it passes one.
        self.evidence_class = validate_evidence_stamp(
            evidence_class if evidence_class is not None else (SIMULATED_EVIDENCE if dry_run else None)
        )
        self.post_trade_agent = PostTradeAgent(self.memory, self.ai_router, evidence_class=self.evidence_class)
        self.trade_supervisor_agent = TradeSupervisorAgent()
        if dry_run:
            self.telegram = TelegramNotifier()
            self.discord = DiscordNotifier("")
            self.obsidian = ObsidianExporter("")
        else:
            self.telegram = TelegramNotifier(settings.telegram_bot_token, settings.telegram_chat_id)
            self.discord = DiscordNotifier(
                settings.discord_webhook_url,
                webhooks_by_category=webhooks_by_category_from_settings(settings),
            )
            self.obsidian = ObsidianExporter(settings.obsidian_vault_path)
        self._state: _CycleState | None = None
        # (direction, setup_type, entry_regime) of every stop-out closed
        # today, for the re-entry re-validation gate below.
        self._stopped_out_today: list[tuple[str, str, str | None]] = []

        # Phase 2 Piece 6: real, date-keyed recovery of self.limits.trades/
        # realized_pnl and self._stopped_out_today -- a real, named gap
        # this project's own audit found (both were plain in-memory state,
        # silently reset to 0/0.0/[] on every restart, permitting a
        # mid-day crash-restart to exceed max_trades_per_day/max_daily_
        # loss and slip a same-day stop-out past the re-entry guard). A
        # genuinely NEW real trading day (a different real date than
        # whatever is persisted) still correctly starts fresh -- see
        # execution/session_state.py's own module docstring for exactly
        # why that reset is intended, not a bug this closes.
        real_now = now or datetime.now(IST)
        today = real_now.date()
        raw_state = load_session_state(self.database, today)
        open_position_count = len(self.database.open_positions())
        self.restart_diagnosis = diagnose_restart(raw_state, open_position_count)
        if self.restart_diagnosis is RestartDiagnosis.CORRUPTED_STATE:
            message = (
                f"Real daily_metrics row for {today.isoformat()} failed validation -- "
                "today's real trade count/realized P&L cannot be safely determined. "
                "Failing closed: today's limits are being treated as already exhausted "
                "rather than silently reset to 0, until a human confirms the real state."
            )
            logger.error("session_state_corrupted %s", message)
            self.telegram.send_message("CRITICAL", message)
            self.discord.send_message("CRITICAL", message)
            self.session_state = build_fail_closed_state(today, "v2", real_now)
        elif raw_state is not None:
            self.session_state = parse_session_state(raw_state)
        else:
            self.session_state = fresh_session_state(today, "v2", real_now)
        # Mutates the SAME real DailyLimits instance already constructed
        # above and already handed by reference to self.risk_agent
        # (RiskAgent(settings, self.limits)) -- rebinding self.limits to a
        # brand-new object here would leave RiskAgent silently enforcing
        # stale, non-recovered trade/loss numbers, a real bug caught while
        # writing this piece's own tests.
        self.limits.trades = self.session_state.trades
        self.limits.realized_pnl = self.session_state.realized_pnl
        self._stopped_out_today = list(self.session_state.stopped_out_today)
        try:
            save_session_state(self.database, self.session_state)
        except Exception as exc:  # noqa: BLE001 - a persistence bug must never block startup.
            logger.warning("session_state_initial_persist_failed error=%s", exc)

        self.bus.subscribe(EventType.MARKET_RESEARCH_COMPLETE, self._on_research_complete)
        self.bus.subscribe(EventType.SIGNAL_CREATED, self._on_signal_created)
        self.bus.subscribe(EventType.TRADE_PROPOSED, self._on_trade_proposed)
        self.bus.subscribe(EventType.TRADE_VALIDATED, self._on_trade_validated)
        self.bus.subscribe(EventType.RISK_APPROVED, self._on_risk_decision)
        self.bus.subscribe(EventType.RISK_REJECTED, self._on_risk_decision)

    def _event(
        self,
        kind: EventType,
        output: dict[str, Any],
        confidence: float | None = None,
        agent: str = "orchestrator",
    ) -> None:
        event = Event(kind, agent, datetime.now(IST), output_summary=output, confidence=confidence)
        self.bus.publish(event)
        try:
            self.discord.send_event(event)
        except Exception as exc:  # noqa: BLE001 - a notification bug must never break the trading loop.
            logger.warning("discord_event_dispatch_failed event_type=%s error=%s", kind, exc)
        # Separate try/except from Discord's above, deliberately -- a
        # Discord failure must not prevent Telegram from being attempted,
        # and vice versa. Previously self.telegram was only ever reached
        # from the crash-recovery CRITICAL path (see recover_open_
        # positions below); a normal research/signal/entry/exit cycle
        # never notified Telegram at all, only Discord.
        try:
            self.telegram.send_event(event)
        except Exception as exc:  # noqa: BLE001 - a notification bug must never break the trading loop.
            logger.warning("telegram_event_dispatch_failed event_type=%s error=%s", kind, exc)
        if kind == EventType.SYSTEM_ERROR:
            # Phase 2 Piece 14: best-effort system-incident knowledge
            # export, centralized here so every real SYSTEM_ERROR call
            # site in this class (recover_open_positions,
            # supervise_once's stale-price path, run_supervised's
            # failure handler) is covered without touching each one
            # individually. The real audit_events row is ALREADY
            # durably committed by self.bus.publish above (its
            # audit_sink is self.database.save_event, called
            # synchronously before this line ever runs) -- nothing here
            # can run before that real commit. Separate try/except from
            # Discord/Telegram above, same fail-closed, non-fatal
            # convention Phase 2 Piece 12 already established elsewhere
            # in this class (see e.g. _persist_session_state's own
            # docstring): a knowledge-export bug must never break the
            # trading loop.
            try:
                rows = self.database.events(limit=5)
                row = next((r for r in rows if r.get("event_id") == event.event_id), None)
                if row is not None:
                    export_system_incident(self.obsidian, self.memory, row, datetime.now(IST))
            except Exception as exc:  # noqa: BLE001 - a knowledge-export bug must never break the trading loop.
                logger.warning(
                    "knowledge_export_failed entity_type=system_incident event_id=%s error=%s",
                    event.event_id, exc,
                )

    def _record_decision_artifact(
        self, state: _CycleState, decision_ledger_candidate_id: str | None
    ) -> None:
        """Phase 2 Piece 8: builds and persists this cycle's real,
        immutable evidence -- one evidence/agent_output_artifact.py
        record per real AgentResult that ran this cycle, plus one
        canonical evidence/decision_artifact.py DecisionArtifact
        referencing them (never a second copy of decision_ledger's
        market-state snapshot, score_attribution, or any agent's own
        `data` -- see that module's own docstring). Fail-closed and
        non-fatal, the same pattern as the score_attribution/decision_
        ledger persistence above: a bug here must never block the real
        trading loop. This is pure evidence -- nothing it writes is ever
        read back by any agent, risk, or execution decision path.

        Phase 2 Piece 10: also records, purely as evidence, the real
        regime this cycle's own setup selection already used (read back
        off score_attribution -- never independently recomputed, so it
        cannot diverge from what the live cycle actually saw) and the
        real, deterministic strategy-eligibility/selection result for
        that regime (strategy/eligibility.py, strategy/selection.py --
        both read-only over Piece 9's real promotion evidence). This
        NEVER changes which setup_type SignalHunterAgent/live_context.py
        already chose, and never gates order placement -- it is
        additional evidence only, exactly like the rest of this method.
        While no strategy has genuinely cleared the real promotion bar
        yet (confirmed: zero real closed trades anywhere in this
        project's history), selection will honestly and correctly read
        NO STRATEGY SELECTED every real cycle -- the expected, honest
        result, not a bug."""
        try:
            candidate = state.context.get("candidate")
            now = datetime.now(IST)
            agent_artifacts = build_agent_output_artifacts(
                state.results, decision_ledger_candidate_id, self.session_state.strategy_version
            )
            artifact_ids = record_agent_output_artifacts(self.memory, agent_artifacts, now)
            risk_result = state.results.get("risk")

            regime = None
            regime_detector_version = None
            selected_strategy_id = None
            selected_strategy_version = None
            strategy_selection_reason = None
            strategy_eligibility_summary = None
            score_attribution = state.context.get("score_attribution")
            regime_value = score_attribution.get("regime") if score_attribution else None
            if regime_value:
                regime = regime_value
                regime_detector_version = LIVE_CONTEXT_REGIME_SOURCE
                eligibility_results = evaluate_registry_eligibility(
                    self.memory, DEFAULT_STRATEGY_REGISTRY, regime, now
                )
                selection = select_strategy(self.memory, regime, eligibility_results, now)
                selected_strategy_id = selection.selected_strategy_id
                selected_strategy_version = selection.selected_strategy_version
                strategy_selection_reason = selection.reason
                strategy_eligibility_summary = {
                    "evaluated_count": selection.evaluated_count,
                    "eligible_count": selection.eligible_count,
                    "eligible_strategy_ids": [r.strategy_id for r in eligibility_results if r.eligible],
                }
                # Phase 2 Piece 21, evidence only (never gates the order):
                # the traded candidate setup's own registry status at entry,
                # so every paper order/outcome is explicitly labelled as a
                # research-only (non-PROMOTED) strategy where that applies.
                candidate_setup = score_attribution.get("setup_type") if score_attribution else None
                if candidate_setup:
                    setup_status = derive_strategy_status(self.memory, candidate_setup, regime, now)
                    strategy_eligibility_summary.update(
                        candidate_setup_type=candidate_setup,
                        candidate_setup_registry_status=setup_status,
                        candidate_setup_execution_scope=(
                            "PROMOTED" if setup_status == STATUS_PROMOTED else "PAPER_RESEARCH_ONLY"
                        ),
                    )

            artifact = build_decision_artifact(
                now=now,
                strategy_version=self.session_state.strategy_version,
                agent_output_artifact_ids=artifact_ids,
                decision_ledger_id=decision_ledger_candidate_id,
                candidate_id=candidate.candidate_id if candidate else None,
                direction=candidate.direction if candidate else None,
                confidence=candidate.confidence if candidate else None,
                score_attribution=score_attribution,
                consensus=state.consensus,
                conflicting_evidence=state.conflict,
                validation_decision=state.validation.decision.value if state.validation else None,
                validation_reasons=state.validation.reasons if state.validation else (),
                validation_confidence=state.validation.confidence if state.validation else None,
                risk_approved=risk_result.data.get("approved") if risk_result else None,
                risk_reasons=tuple(risk_result.data.get("reasons", [])) if risk_result else (),
                regime=regime,
                regime_detector_version=regime_detector_version,
                selected_strategy_id=selected_strategy_id,
                selected_strategy_version=selected_strategy_version,
                strategy_selection_reason=strategy_selection_reason,
                strategy_eligibility_summary=strategy_eligibility_summary,
            )
            record_decision_artifact(self.memory, artifact, now)
        except Exception as exc:  # noqa: BLE001 - evidence persistence must never block the trading loop.
            logger.warning("decision_artifact_persist_failed error=%s", exc)

    @staticmethod
    def _consensus(results: dict[str, AgentResult]) -> tuple[str, bool]:
        opinions = [
            results[name].data.get("direction")
            or results[name].data.get("market_direction")
            or results[name].data.get("global_direction")
            for name in ("global_research", "india_market", "technical")
            if name in results
        ]
        bullish = sum(item == "BULLISH" for item in opinions)
        bearish = sum(item == "BEARISH" for item in opinions)
        conflicting = bullish > 0 and bearish > 0
        if conflicting:
            return "CONFLICTED", True
        if bullish >= 2:
            return "BULLISH", False
        if bearish >= 2:
            return "BEARISH", False
        return "UNCERTAIN", False

    def run_cycle(self, supplied_context: dict[str, Any] | None = None) -> CycleResult:
        self.settings.validate()
        state = _CycleState(context=dict(supplied_context or {}))
        self._state = state
        # Brief 12 Part A: persist this cycle's real score attribution
        # (execution/live_context.py::_add_candidate sets this key
        # unconditionally, before its own confidence-threshold check) --
        # every real evaluation, not just ones that become a trade.
        # live_context.py stays I/O-free by its own design; this is the
        # one real place that both sees supplied_context and already owns
        # a Database connection. Absent for a supplied_context that never
        # went through the live-context pipeline (e.g. most tests'
        # hand-built dicts) -- nothing to persist, not an error.
        attribution = state.context.get("score_attribution")
        if attribution is not None:
            try:
                self.database.save_signal(
                    SignalRecord(
                        timestamp=datetime.fromisoformat(attribution["now"]),
                        direction=attribution["direction"],
                        confidence=attribution["confidence"],
                        features=attribution,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - a persistence bug must never break the trading loop.
                logger.warning("score_attribution_persist_failed error=%s", exc)

        # Phase 1 (Decision Ledger + Market State Snapshot): same real
        # shape as score_attribution just above -- execution/live_context.py
        # ::_add_candidate sets decision_ledger_components unconditionally
        # (before its own early-return), this is the one real place that
        # both sees it and already owns a Database connection, and a
        # missing/failed persist here can never break the trading loop.
        # The real candidate_id is generated HERE, not in live_context.py,
        # specifically so live_context.py's I/O-free contract holds: id
        # generation needs a DB-backed sequence number (see Database.
        # next_decision_ledger_sequence's own docstring for why that's
        # DB-backed and not an in-memory counter), which is real I/O.
        decision_ledger_candidate_id = None
        components = state.context.get("decision_ledger_components")
        if components is not None:
            try:
                from execution.decision_ledger import (
                    build_market_state_snapshot,
                    generate_candidate_id,
                )

                now = components["now"]
                seq = self.database.next_decision_ledger_sequence(now.strftime("%Y%m%d"))
                snapshot = build_market_state_snapshot(
                    candidate_id=generate_candidate_id(now, seq),
                    now=now,
                    spot=components["spot"],
                    features=components["features"],
                    regime=components["regime"],
                    trend_direction=components["trend_direction"],
                    gap_pct=components["gap_pct"],
                    option_quotes=components["option_quotes"],
                    previous_option_quotes=components["previous_option_quotes"],
                    global_context=components["global_context"],
                    news_items=components["news_items"],
                    setups_evaluated=components["setups_evaluated"],
                    winning_setup_type=components["winning_setup_type"],
                    winning_direction=components["winning_direction"],
                )
                self.database.save_decision_ledger_entry(snapshot)
                decision_ledger_candidate_id = snapshot.candidate_id
            except Exception as exc:  # noqa: BLE001 - a persistence bug must never break the trading loop.
                logger.warning("decision_ledger_persist_failed error=%s", exc)
            if decision_ledger_candidate_id is not None:
                # Phase 2 Piece 14: best-effort regime knowledge export --
                # a SEPARATE try/except from the real persistence above,
                # deliberately, so a knowledge-export bug can never be
                # mistaken for (or mask) a real decision-ledger
                # persistence failure, and can never prevent
                # decision_ledger_candidate_id (already set above, used
                # by the rest of this real cycle) from being available.
                # `snapshot` is guaranteed bound here -- this branch only
                # runs when the try block above completed without
                # raising.
                try:
                    export_regime(self.obsidian, self.memory, snapshot.to_dict(), datetime.now(IST))
                except Exception as exc:  # noqa: BLE001 - a knowledge-export bug must never break the trading loop.
                    logger.warning(
                        "knowledge_export_failed entity_type=regime candidate_id=%s error=%s",
                        decision_ledger_candidate_id, exc,
                    )

        self._event(EventType.SYSTEM_STARTED, {"trading_mode": self.settings.trading_mode})
        self._event(EventType.MARKET_PREP_STARTED, {"workflow": "research"})

        # signal_hunter runs after its siblings, not alongside them, so its
        # regime-aware confidence weighting (strategy/regime_selector.py) can
        # see their real output instead of requiring the caller to duplicate
        # india_market/volatility/breadth's own findings by hand.
        context_agents = [a for a in self.research_agents if a.name != "signal_hunter"]
        signal_hunter = next(a for a in self.research_agents if a.name == "signal_hunter")
        state.results = {agent.name: agent.run(state.context) for agent in context_agents}
        signal_context = {
            **state.context,
            "market_regime": state.results["india_market"].data.get("market_regime"),
            "volatility_regime": state.results["volatility"].data.get("volatility_regime"),
            "breadth_participation": state.results["breadth"].data.get("participation"),
            "news_direction": state.results["news"].data.get("direction"),
            "news_confidence": state.results["news"].confidence,
        }
        # Persisted onto state.context (not just the local signal_context) so
        # _on_trade_proposed's re-entry check can see the regime this
        # candidate was found in.
        state.context["market_regime"] = signal_context["market_regime"]
        state.results[signal_hunter.name] = signal_hunter.run(signal_context)
        state.consensus, state.conflict = self._consensus(state.results)
        # Publishing this event synchronously runs the entire subscriber chain
        # below (research -> signal -> options/build -> validate -> risk ->
        # execute) before this call returns; by the next line, `state` holds
        # the cycle's final outcome.
        self._event(
            EventType.MARKET_RESEARCH_COMPLETE, {"consensus": state.consensus, "conflict": state.conflict}
        )
        assert state.validation is not None  # always set by _on_research_complete's chain
        self._record_decision_artifact(state, decision_ledger_candidate_id)
        return CycleResult(
            datetime.now(IST),
            state.results,
            state.consensus,
            state.conflict,
            state.thesis,
            state.validation,
            state.risk_approved,
            state.order,
            attribution,
            _selected_option_instrument_token(state.context),
            decision_ledger_candidate_id,
        )

    def _on_research_complete(self, event: Event) -> None:
        state = self._state
        candidates = (
            state.results["signal_hunter"].data.get("candidates", []) if not state.conflict else []
        )
        if not candidates:
            state.validation = Validation(
                Decision.REJECT, ("No candidate passed the evidence-consensus stage.",), 0
            )
            self._event(
                EventType.TRADE_VALIDATED,
                {"decision": state.validation.decision.value, "reasons": state.validation.reasons},
            )
            self._event(EventType.RISK_REJECTED, {"reasons": ["no candidate"]})
            return
        candidate = candidates[0]
        state.context["candidate"] = candidate
        self._event(
            EventType.SIGNAL_CREATED,
            {"candidate_id": candidate.candidate_id},
            candidate.confidence,
            "signal_hunter",
        )

    def _on_signal_created(self, event: Event) -> None:
        state = self._state
        candidate = state.context["candidate"]
        options = self.options_agent.run(
            {**state.context, "max_position_value": self.settings.max_position_value}
        )
        state.results[options.agent] = options
        ranked = options.data.get("ranked", [])
        state.context["ranked"] = ranked
        state.context["selected_option"] = ranked[0] if ranked else None
        builder = self.trade_builder.run(state.context)
        state.results[builder.agent] = builder
        state.thesis = builder.data.get("thesis")
        self._event(
            EventType.TRADE_PROPOSED,
            {"candidate_id": candidate.candidate_id, "built": state.thesis is not None},
            builder.confidence,
            builder.agent,
        )

    def _on_trade_proposed(self, event: Event) -> None:
        state = self._state
        ranked = state.context.get("ranked", [])
        validation = self.validator.validate(
            state.thesis,
            getattr(ranked[0].quote, "spread", None) if ranked else None,
            bool(state.context.get("market_data_fresh", False)),
            state.conflict,
            self._blocked_reentry(state.thesis, state.context.get("market_regime")),
        )
        state.validation = validation
        self._event(
            EventType.TRADE_VALIDATED,
            {"decision": validation.decision.value, "reasons": validation.reasons},
            validation.confidence,
            "validator",
        )

    def _on_trade_validated(self, event: Event) -> None:
        state = self._state
        if state.thesis is None:
            # TRADE_VALIDATED also fires from _on_research_complete's early
            # no-candidate branch (for the audit trail); there's nothing for
            # risk to evaluate yet, and RISK_REJECTED is already published
            # directly by that branch.
            return
        risk = self.risk_agent.run(
            {
                "thesis": state.thesis,
                "validation": state.validation,
                "market_data_fresh": state.context.get("market_data_fresh", False),
                "market_open": state.context.get("market_open", False),
            }
        )
        state.results[risk.agent] = risk
        state.risk_approved = bool(risk.data.get("approved", False))
        self._event(
            EventType.RISK_APPROVED if state.risk_approved else EventType.RISK_REJECTED,
            {"reasons": risk.data.get("reasons", [])},
            risk.confidence,
            risk.agent,
        )

    def _on_risk_decision(self, event: Event) -> None:
        state = self._state
        if state.thesis is None:
            # The "no candidate" path publishes RISK_REJECTED directly without
            # a thesis ever having been built; there is nothing to execute.
            return
        execution = self.execution_agent.run(
            {"thesis": state.thesis, "risk_approved": state.risk_approved}
        )
        state.results[execution.agent] = execution
        order = execution.data.get("order")
        state.order = order
        if order:
            self.limits.register_open()
            self._persist_session_state(datetime.now(IST))
            self._event(
                EventType.PAPER_ORDER_SENT, {"order_id": order["order_id"]}, 100, execution.agent
            )
            instrument_token = _selected_option_instrument_token(state.context)
            paper_fill_summary = {
                "order_id": order["order_id"],
                "fill_price": order["fill_price"],
                # Follow-up to Brief 25/Final Brief: the dashboard is now
                # the fuller, better view (10 real sections vs. one
                # position card), so it -- not /live -- is the primary
                # link a person actually clicks from a notification.
                # /live stays real and reachable for anything that still
                # wants just the position card. Same real machine local
                # network address for both (never a public URL);
                # real_local_ip() itself never raises (falls back to
                # 127.0.0.1 on any real socket error).
                "dashboard_url": dashboard_url(self.settings),
                "live_status_url": live_status_url(self.settings),
            }
            # Final Brief Part B: the real Kite web chart for this exact
            # traded contract -- NFO is the real, only exchange option
            # contracts trade on in this project. None (never a
            # fabricated URL) when `selected_option`/its real
            # instrument_token isn't available -- e.g. the demo/backtest
            # paths, which never populate context["selected_option"].
            # Requires the person's OWN browser to already have an
            # active kite.zerodha.com login session, entirely separate
            # from and outside the bot's own API access token.
            chart_url = kite_chart_url("NFO", state.thesis.symbol, instrument_token)
            if chart_url:
                paper_fill_summary["kite_chart_url"] = chart_url
            self._event(
                EventType.PAPER_FILL,
                paper_fill_summary,
                100,
                execution.agent,
            )

    def review_trade(self, outcome_facts: dict[str, Any]) -> AgentResult:
        """Runs the post-trade review once a trade has closed.

        Recording facts and proposing a hypothesis happens inside
        PostTradeAgent; this method's only job is to make that reachable and
        auditable. It never touches live risk/strategy parameters — promotion
        of a hypothesis still requires learning.promotion_engine.decide() to
        see historical, walk-forward, and out-of-sample evidence plus human
        approval.
        """
        review = self.post_trade_agent.run(outcome_facts)
        self._event(
            EventType.TRADE_COMPLETED,
            {"outcome": outcome_facts.get("outcome", "NO_TRADE")},
            review.confidence,
            review.agent,
        )
        hypothesis = review.data.get("review", {}).get("learning_hypothesis")
        if hypothesis and hypothesis != "None without closed trade facts":
            self._event(
                EventType.LEARNING_CREATED, {"hypothesis": hypothesis}, review.confidence, review.agent
            )
        return review

    def open_position(
        self, cycle: CycleResult, now: datetime | None = None
    ) -> PositionState | None:
        """Builds trackable state for a just-filled entry order and persists
        it immediately (storage.database's open_positions table) so a
        process restart can find and resume it — see recover_open_positions.
        Returns None when the cycle produced no fill — there is nothing to
        supervise or persist."""
        if not cycle.order or cycle.thesis is None:
            return None
        india_market = cycle.agent_results.get("india_market")
        volatility = cycle.agent_results.get("volatility")
        state = PositionState.opening(
            cycle.thesis,
            now or datetime.now(IST),
            india_market.data.get("market_regime") if india_market else None,
            volatility.data.get("volatility_regime") if volatility else None,
            cycle.consensus,
            self._agent_directions(cycle.agent_results),
            cycle.order["order_id"],
            cycle.score_attribution,
            cycle.validation.reasons,
            cycle.instrument_token,
            cycle.decision_ledger_candidate_id,
        )
        # Phase 2 Piece 20: record the ACTUAL entry fill (requested price +
        # adverse slippage) and its costs, so the realized P&L computed at
        # close agrees with the PaperBroker's own fill records.
        state.entry_fill_price = cycle.order.get("fill_price")
        state.entry_costs = cycle.order.get("estimated_costs")
        # Phase 2 Piece 12: a real bug found by this piece's own failure-
        # injection testing -- this call was completely unwrapped. The
        # real order has ALREADY filled (paper_broker.place_order, inside
        # _on_risk_decision, before open_position() is ever reached) by
        # the time this runs; a real sqlite3 failure here (a locked file,
        # a full disk) would previously propagate straight up and crash
        # the caller with NO persisted record of a position that is, in
        # real economic terms, already open -- invisible to
        # recover_open_positions on the next restart, and a crash here
        # could also interrupt whatever else the caller was doing. Now
        # caught, logged, and escalated at CRITICAL severity (the same
        # real pattern _persist_session_state already uses) so a human
        # is alerted to reconcile the real, unpersisted position by hand
        # -- never silently lost, never allowed to crash the process.
        try:
            self.database.save_open_position(
                state.entry_order_id, state.opened_at.isoformat(), position_state_to_dict(state)
            )
        except Exception as exc:  # noqa: BLE001 - a persistence bug must never crash the process after a real fill.
            message = (
                f"Failed to persist the real open position order_id={state.entry_order_id} "
                f"symbol={state.thesis.symbol} entry={state.thesis.entry} -- the real paper fill "
                f"already happened, but this position is NOT recoverable on the next restart: "
                f"{type(exc).__name__}: {exc}. Check the real paper broker state and open_positions "
                "table by hand."
            )
            logger.error("open_position_persist_failed %s", message)
            self.telegram.send_message("CRITICAL", message)
            self.discord.send_message("CRITICAL", message)
        return state

    def _entry_order_ids_with_a_real_exit_event(self) -> set[str]:
        """Phase 2 Piece 12: the real, narrow cross-check this piece's
        own failure-injection testing found necessary -- a real
        close_open_position persistence failure (caught, see
        close_open_position_persist_failed) leaves a stale open_positions
        row for a position that, in real economic terms, has ALREADY
        closed (the real PaperBroker SELL and self.limits.register_close
        both already happened; only the row deletion failed). Without
        this, recover_open_positions would re-supervise and potentially
        RE-CLOSE it a second real time on the next restart -- empirically
        confirmed while building this piece: a second real "trade"
        record and doubled realized_pnl. Every real exit event already
        carries its own real entry_order_id (added this piece,
        additively, to the exit event's existing output_summary) -- a
        pure read of already-persisted real audit evidence, never a new
        decision path."""
        exit_event_types = {event_type.value for event_type in _EXIT_REASON_TO_EVENT.values()}
        already_closed: set[str] = set()
        for row in self.database.events(limit=100_000):
            if row["event_type"] not in exit_event_types:
                continue
            try:
                summary = json.loads(row["output_summary"])
            except (TypeError, ValueError):
                continue
            order_id = summary.get("entry_order_id")
            if order_id:
                already_closed.add(order_id)
        return already_closed

    def recover_open_positions(self) -> list[PositionState]:
        """Reconstructs any position left open by a prior process (crash,
        restart, kill) from storage.database's open_positions table. A row
        that fails to reconstruct is NOT silently dropped or assumed fine —
        it is escalated via a CRITICAL notification and left in the table
        for a human to check the actual paper/broker state by hand. A row
        whose real entry_order_id already has a real exit event on record
        (see _entry_order_ids_with_a_real_exit_event's own docstring) is
        equally never silently resumed -- also escalated, also left in
        the table for a human to verify and remove by hand, never
        auto-deleted (removing it automatically would be one more
        real write that could itself fail)."""
        already_closed = self._entry_order_ids_with_a_real_exit_event()
        recovered: list[PositionState] = []
        for row in self.database.open_positions():
            if row["order_id"] in already_closed:
                message = (
                    f"Stale open_positions row for order_id={row['order_id']} -- a real exit "
                    "event already exists for this exact entry, meaning it was already closed "
                    "in a prior real process (almost certainly a close_open_position "
                    "persistence failure that could not delete the row). NOT being resumed -- "
                    "resuming would risk a real duplicate close. Verify the real prior close and "
                    "remove this stale row by hand."
                )
                logger.error("stale_already_closed_open_position %s", message)
                self.telegram.send_message("CRITICAL", message)
                self.discord.send_message("CRITICAL", message)
                self._event(
                    EventType.SYSTEM_ERROR,
                    {"reason": "stale_already_closed_open_position", "order_id": row["order_id"]},
                )
                continue
            try:
                recovered.append(position_state_from_dict(row["state"]))
            except (KeyError, ValueError, TypeError) as exc:
                message = (
                    f"Could not reconstruct open position order_id={row['order_id']} "
                    f"opened_at={row['opened_at']}: {type(exc).__name__}: {exc}. "
                    "This position is NOT being resumed automatically -- check the "
                    "actual paper broker/database state by hand."
                )
                logger.error("open_position_recovery_failed %s", message)
                self.telegram.send_message("CRITICAL", message)
                self.discord.send_message("CRITICAL", message)
                self._event(
                    EventType.SYSTEM_ERROR,
                    {"reason": "open_position_recovery_failed", "order_id": row["order_id"]},
                )
        return recovered

    def _persist_session_state(self, now: datetime) -> None:
        """Phase 2 Piece 6: re-saves today's real daily_metrics row from
        the CURRENT real self.limits.trades/realized_pnl/
        self._stopped_out_today -- called right after each real mutation
        (register_open, register_close, a real stop-out) so a restart
        moments later recovers the real up-to-date count, not whatever
        was true at process start. A persistence bug here must never
        block the trading loop (same fail-closed-but-non-fatal pattern
        every other real persistence call in this class already uses),
        but is escalated at CRITICAL severity -- unlike an AI-commentary
        enrichment failure, losing this write is a real safety-relevant
        gap for the NEXT restart, not just missing narrative text.
        """
        self.session_state = SessionState(
            session_date=self.session_state.session_date,
            trades=self.limits.trades,
            realized_pnl=self.limits.realized_pnl,
            stopped_out_today=tuple(self._stopped_out_today),
            strategy_version=self.session_state.strategy_version,
            last_processed_timestamp=now.isoformat(),
            updated_at=now.isoformat(),
        )
        try:
            save_session_state(self.database, self.session_state)
        except Exception as exc:  # noqa: BLE001 - a persistence bug must never break the trading loop.
            message = (
                f"Failed to persist today's real session state (trades={self.limits.trades}, "
                f"realized_pnl={self.limits.realized_pnl}) after a real mutation: "
                f"{type(exc).__name__}: {exc}. A restart before the next successful save would "
                "recover a STALE, undercounted trade/loss total -- check the real daily_metrics "
                f"row for {self.session_state.session_date} by hand."
            )
            logger.error("session_state_persist_failed %s", message)
            self.telegram.send_message("CRITICAL", message)
            self.discord.send_message("CRITICAL", message)

    @staticmethod
    def _agent_directions(results: dict[str, AgentResult]) -> dict[str, str]:
        """Which research agents agreed/disagreed on direction at entry —
        recorded for the learning loop (Part C), not used to gate anything
        here; consensus/conflict already did that during run_cycle."""
        directions = {}
        for name in ("global_research", "india_market", "technical"):
            agent_result = results.get(name)
            if agent_result:
                directions[name] = (
                    agent_result.data.get("direction")
                    or agent_result.data.get("market_direction")
                    or agent_result.data.get("global_direction")
                    or "UNKNOWN"
                )
        return directions

    def _blocked_reentry(self, thesis: TradeThesis | None, current_regime: str | None) -> bool:
        """True when this candidate repeats a same-day stop-out: same
        direction, same setup type, same regime it was stopped out in. A
        different setup type or a regime change is enough to prove this
        isn't just the same broken thesis re-firing (Brief 3, Part B item 4,
        user decision)."""
        if thesis is None:
            return False
        candidate = thesis.candidate
        return any(
            direction == candidate.direction
            and setup_type == candidate.setup_type
            and entry_regime == current_regime
            for direction, setup_type, entry_regime in self._stopped_out_today
        )

    def supervise_once(
        self,
        state: PositionState,
        ltp: float | None,
        now: datetime,
        current_regime: str | None = None,
        current_volatility_regime: str | None = None,
    ) -> TickResult:
        """One deterministic tick: updates the trailing stop and MAE/MFE,
        decides HOLD/EXIT via position_supervisor.tick, and on EXIT actually
        closes the position — a real paper SELL, the matching audit event,
        and review_trade with real outcome facts. Side-effecting by design;
        run_supervised (or a test) supplies ltp/now for each call.
        """
        regime_context = {
            "entry_regime": state.entry_regime,
            "current_regime": current_regime,
            "entry_volatility_regime": state.entry_volatility_regime,
            "current_volatility_regime": current_volatility_regime,
        }
        result = supervise_tick(
            state,
            ltp,
            now,
            self.settings.forced_exit_time,
            self.settings.stale_data_seconds,
            self.trade_supervisor_agent,
            regime_context,
            self.settings.trail_percent,
        )
        if ltp is not None and state.entry_order_id:
            # Brief 25: previously save_open_position was only ever
            # called once, at open_position() time -- the persisted row
            # went stale immediately (real crash recovery still worked,
            # since it only needs entry/stop/target, but nothing could
            # read a real, current LTP/trailed-stop from storage). Kept
            # fresh on every real observed tick so the live status page
            # (and any future reader) sees genuinely current state, not
            # a snapshot from whenever the position opened. Harmless on
            # an exit tick too -- _close_position's own close_open_
            # position() call below deletes the row moments later.
            #
            # Phase 2 Piece 12: wrapped after this piece's own failure-
            # injection testing found it unguarded -- a real sqlite3
            # failure on a routine tick-refresh must never crash the
            # supervision loop; the position stays correctly supervised
            # in memory for the rest of THIS process's life either way,
            # only the persisted row goes stale (recoverable via the
            # entry values already durably saved by open_position()
            # above, just without the latest trailed-stop/MAE/MFE). Logged
            # at WARNING, not escalated to CRITICAL like open_position's
            # own persist failure -- losing one tick's refresh is real but
            # materially less severe than losing the position record
            # entirely.
            try:
                self.database.save_open_position(
                    state.entry_order_id, state.opened_at.isoformat(), position_state_to_dict(state)
                )
            except Exception as exc:  # noqa: BLE001 - a persistence bug must never crash the supervision loop.
                logger.warning(
                    "open_position_tick_refresh_persist_failed order_id=%s error=%s: %s",
                    state.entry_order_id, type(exc).__name__, exc,
                )
        if result.notify_stale:
            logger.warning("stale_price_during_open_position symbol=%s", state.thesis.symbol)
            self._event(
                EventType.SYSTEM_ERROR,
                {"reason": "stale_price_during_open_position", "symbol": state.thesis.symbol},
            )
        if result.should_exit:
            self._close_position(state, result, now)
        return result

    def _close_position(self, state: PositionState, result: TickResult, now: datetime) -> None:
        order = self.paper_broker.place_order(
            state.thesis.symbol, "SELL", state.thesis.quantity, result.exit_price, now, result.reason
        )
        pnl = realized_pnl_from_fills(state, order)
        self.limits.register_close(pnl)
        if state.entry_order_id:
            # Phase 2 Piece 12: a real bug found by this piece's own
            # failure-injection testing -- this call was completely
            # unwrapped, and a real sqlite3 failure here would have
            # propagated straight up and aborted the REST of this method
            # (the exit event, review_trade, the whole learning pipeline
            # below never run) even though the real economic close
            # already happened (paper_broker.place_order above,
            # self.limits already mutated). Caught, logged, and escalated
            # at CRITICAL severity so a human is alerted that the real
            # open_positions row could NOT be deleted. The row itself is
            # still stale (a human should remove it once verified), but
            # recover_open_positions on the next restart no longer
            # blindly trusts it -- see
            # _entry_order_ids_with_a_real_exit_event's own docstring for
            # the real cross-check this piece added after finding
            # exactly this residual risk empirically (a real, second
            # duplicate close). Never silently swallowed, and never
            # allowed to skip the rest of this method -- the real close
            # already happened and must still be recorded everywhere it
            # safely can be.
            try:
                self.database.close_open_position(state.entry_order_id)
            except Exception as exc:  # noqa: BLE001 - a persistence bug must never abort recording an already-real close.
                message = (
                    f"Failed to delete the real open_positions row for order_id="
                    f"{state.entry_order_id} after a genuine real close (reason={result.reason}, "
                    f"pnl={pnl}) -- the row is now STALE: {type(exc).__name__}: {exc}. "
                    "recover_open_positions will refuse to resume it (a real exit event now "
                    "exists for this entry_order_id) -- but the stale row itself still needs "
                    "manual removal after verifying the real close."
                )
                logger.error("close_open_position_persist_failed %s", message)
                self.telegram.send_message("CRITICAL", message)
                self.discord.send_message("CRITICAL", message)
        if result.reason == "STOP_LOSS":
            candidate = state.thesis.candidate
            self._stopped_out_today.append(
                (candidate.direction, candidate.setup_type, state.entry_regime)
            )
        # Phase 2 Piece 6: one real persist covering both real mutations
        # just above (realized_pnl and, on a stop-out, _stopped_out_today)
        # -- a restart moments after this real close recovers both,
        # not just whichever one a caller happened to persist first.
        self._persist_session_state(now)
        hold_seconds = (now - state.opened_at).total_seconds()
        self._event(
            _EXIT_REASON_TO_EVENT.get(result.reason, EventType.FORCED_EXIT),
            {
                "order_id": order["order_id"],
                # Phase 2 Piece 12: the real ENTRY order_id, additive --
                # every other key here already existed. This is what
                # recover_open_positions below cross-checks against to
                # detect the one real, confirmed residual risk this
                # piece's own failure-injection testing found: a real
                # close_open_position persistence failure (now caught,
                # see close_open_position_persist_failed) leaves a stale
                # open_positions row for a position that, in real
                # economic terms, has ALREADY closed. Without this,
                # recover_open_positions on the next restart would
                # re-supervise and potentially re-close it a second real
                # time (empirically confirmed: doubled realized_pnl, a
                # second real "trade" record). Never used to change any
                # real trading/risk/execution decision -- purely a real
                # audit-trail field a later read cross-checks against.
                "entry_order_id": state.entry_order_id,
                "reason": result.reason,
                "entry": state.thesis.entry,
                # Phase 2 Piece 20, additive: the actual entry fill P&L uses.
                "entry_fill": state.entry_fill_price,
                "exit": order["fill_price"],
                "pnl": pnl,
                "mae": state.mae,
                "mfe": state.mfe,
                "hold_seconds": hold_seconds,
            },
            100,
            "execution",
        )
        # Phase 2 Piece 1: real historical context for PostTradeAgent --
        # the actual decision ledger, market state, candidate, execution,
        # and prior-pattern-stats context for this exact trade. Additive
        # only: every key review_trade's outcome_facts dict already
        # carried above is unchanged; this is one more key, absent
        # (None-valued via build_trade_review_context's own fail-closed
        # reads) rather than fabricated whenever the underlying real data
        # isn't available. A failure here must never prevent the
        # deterministic facts above from still reaching review_trade.
        trade_review_context = None
        try:
            trade_review_context = build_trade_review_context(
                self.database, self.memory, state, order, pnl, result.reason, hold_seconds, now
            ).to_facts()
        except Exception as exc:  # noqa: BLE001 - enrichment only; must never block the real close.
            logger.warning("trade_review_context_build_failed error=%s", exc)

        # Phase 2 Piece 14: `review` was previously discarded here --
        # capturing it is a pure, backward-compatible widening (every
        # other caller of review_trade still ignores its return value
        # exactly as before). review.data below carries the real,
        # already-persisted canonical records this exact call commits
        # (agents/trading_agents.py::PostTradeAgent.analyze's own
        # outcome_record/experiment_entry/ai_hypothesis_entry) -- read
        # back by PostTradeAgent itself via their own real memory_id,
        # never reconstructed here.
        review = self.review_trade(
            {
                "outcome": "WIN" if pnl > 0 else "LOSS",
                "pnl": pnl,
                "mae": state.mae,
                "mfe": state.mfe,
                "setup_type": state.thesis.candidate.setup_type,
                "exit_reason": result.reason,
                "hold_seconds": hold_seconds,
                "entry_regime": state.entry_regime,
                "entry_volatility_regime": state.entry_volatility_regime,
                "entry_consensus": state.entry_consensus,
                "agent_agreement": state.entry_agent_directions,
                "confidence": state.thesis.confidence,
                "stop_was_trailed": state.current_stop != state.thesis.stop,
                "trade_review_context": trade_review_context,
            }
        )
        # Real per-trade journal entry, written as the day happens -- was
        # previously only reachable via the standalone `export-obsidian`
        # CLI command (a single placeholder "Daily Research" note on
        # manual request), never during a normal live day. Brief 20:
        # reorganized into 06-Trades/YYYY/YYYY-MM-DD/, and enriched with
        # the real score_attribution 7-component breakdown and real
        # validator reasoning carried on `state` since open_position()
        # (see PositionState.entry_score_attribution/entry_validation_
        # reasons) -- falls back to a minimal real attribution dict for a
        # cycle that never went through the live-context pipeline (most
        # tests' hand-built contexts), never a fabricated one.
        # ObsidianExporter.export_markdown() already fails closed on
        # OSError internally (returns None, no vault configured or a real
        # write failure); this broader except also catches anything else
        # a bad value could raise, matching the same non-fatal try/except
        # pattern Discord/Telegram already use in _event() -- a vault
        # write failure must never break the trading loop.
        try:
            attribution = state.entry_score_attribution or {
                "setup_type": state.thesis.candidate.setup_type,
                "direction": state.thesis.candidate.direction,
                "regime": state.entry_regime,
                "confidence": state.thesis.confidence,
                "now": now.isoformat(),
            }
            outcome = {
                "symbol": state.thesis.symbol,
                "entry": state.thesis.entry,
                "exit": order["fill_price"],
                "quantity": state.thesis.quantity,
                "pnl": pnl,
                "exit_reason": result.reason,
                "mae": state.mae,
                "mfe": state.mfe,
                "hold_seconds": hold_seconds,
                "stop_was_trailed": state.current_stop != state.thesis.stop,
            }
            self.obsidian.export_markdown(
                f"06-Trades/{now.year}/{now.date().isoformat()}",
                f"{state.thesis.symbol}-{order['order_id']}",
                render_decision_note(attribution, validation_reasons=state.entry_validation_reasons, outcome=outcome),
            )
        except Exception as exc:  # noqa: BLE001 - a vault write failure must never break the trading loop.
            logger.warning("obsidian_trade_journal_export_failed order_id=%s error=%s", order["order_id"], exc)

        # Phase 2 Piece 14: best-effort knowledge-graph export for this
        # real closed trade -- the exact same fail-closed, non-fatal
        # try/except convention as the real Obsidian trade-journal
        # export directly above (and Piece 12's own "a persistence bug
        # must never break the trading loop" pattern elsewhere in this
        # class). The real trade has ALREADY closed (paper_broker.
        # place_order above) and review_trade above has ALREADY
        # committed every canonical record read here -- nothing below
        # can run before those real commits, and nothing below can ever
        # undo them. knowledge/event_export.py's own functions already
        # never raise on their own; this outer except is a second,
        # redundant safety net, matching how the Obsidian write above is
        # still wrapped even though export_markdown also already fails
        # closed internally.
        try:
            outcome_record = review.data.get("outcome_record")
            if outcome_record is not None:
                export_trade_outcome(self.obsidian, self.memory, outcome_record, now)
                export_losing_trade(self.obsidian, self.memory, outcome_record, now)
            experiment_entry = review.data.get("experiment_entry")
            if experiment_entry is not None:
                export_experiment(self.obsidian, self.memory, experiment_entry, now)
            ai_hypothesis_entry = review.data.get("ai_hypothesis_entry")
            if ai_hypothesis_entry is not None:
                export_hypothesis(self.obsidian, self.memory, ai_hypothesis_entry, now)
                export_experiment(self.obsidian, self.memory, ai_hypothesis_entry, now)
        except Exception as exc:  # noqa: BLE001 - a knowledge-export bug must never break the trading loop.
            logger.warning("knowledge_export_failed order_id=%s error=%s", order["order_id"], exc)

    def run_supervised(
        self,
        state: PositionState,
        quote_source: Callable[[], float | None],
        poll_seconds: float | None = None,
        clock: Callable[[], datetime] | None = None,
        sleeper: Callable[[float], None] | None = None,
        regime_source: Callable[[], tuple[str | None, str | None]] | None = None,
        max_consecutive_failures: int | None = None,
    ) -> TickResult:
        """Real-time polling loop for live/paper use: blocks until the
        position closes (target, stop, invalidation, the 15:15 forced exit,
        or repeated data-fetch failure). All HOLD/EXIT decision logic lives
        in supervise_once/tick — this function wires real time and IO to it,
        plus the bounded-retry failure handling below, since an unhandled
        exception here would silently stop monitoring a real open position.
        Deliberately the one piece of this feature not covered by a
        real-time test; tests drive supervise_once/tick directly with
        synthetic clocks instead, and test this method's retry/give-up
        behavior with an injected failing quote_source.
        """
        poll_seconds = (
            poll_seconds if poll_seconds is not None else self.settings.supervision_poll_seconds
        )
        max_consecutive_failures = (
            max_consecutive_failures
            if max_consecutive_failures is not None
            else self.settings.max_consecutive_tick_failures
        )
        clock = clock or (lambda: datetime.now(IST))
        sleeper = sleeper or time_module.sleep
        consecutive_failures = 0
        while True:
            try:
                now = clock()
                ltp = quote_source()
                current_regime, current_volatility_regime = (
                    regime_source() if regime_source else (None, None)
                )
                result = self.supervise_once(
                    state, ltp, now, current_regime, current_volatility_regime
                )
                consecutive_failures = 0
            except Exception as exc:  # noqa: BLE001 - outermost guard for a live position monitor.
                consecutive_failures += 1
                logger.error(
                    "supervision_tick_failed attempt=%d/%d error=%s: %s",
                    consecutive_failures,
                    max_consecutive_failures,
                    type(exc).__name__,
                    exc,
                )
                self._event(
                    EventType.SYSTEM_ERROR,
                    {
                        "reason": "supervision_tick_failed",
                        "attempt": consecutive_failures,
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                )
                if consecutive_failures >= max_consecutive_failures:
                    logger.error(
                        "supervision_giving_up_forcing_exit consecutive_failures=%d symbol=%s",
                        consecutive_failures,
                        state.thesis.symbol,
                    )
                    forced = TickResult(
                        True, "FORCED_EXIT_DATA_FAILURE", state.last_valid_ltp
                    )
                    self._close_position(state, forced, state.last_quote_at)
                    return forced
                sleeper(poll_seconds)
                continue
            if result.should_exit:
                return result
            sleeper(poll_seconds)
