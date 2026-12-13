"""Candidate option analysis, thesis building, adversarial validation, and supervision."""

from __future__ import annotations

import dataclasses
from datetime import datetime
from typing import Any

from agents.base import BaseAgent
from agents.contracts import AgentResult, Decision, TradeCandidate, TradeThesis, Validation
from ai.prompts import (
    POST_TRADE_EXPLANATION,
    POST_TRADE_HYPOTHESIS,
    POST_TRADE_HYPOTHESIS_WITH_KNOWLEDGE,
    POST_TRADE_LESSON,
)
from ai.router import AIRouter
from config import IST, Settings
from data.option_chain import OptionQuote
from evidence.ai_evidence import build_ai_evidence, record_ai_evidence
from evidence.decision_artifact import (
    DECISION_ARTIFACT_MEMORY_TYPE,
    build_decision_artifact_correction,
    record_decision_artifact_correction,
)
from intelligence.oi_buildup import detect_buildup
from knowledge.research_context import (
    CONTEXT_STATUS_POPULATED,
    KnowledgeResearchContext,
    unavailable_knowledge_context,
)
from knowledge.research_retrieval import (
    RETRIEVAL_VERSION,
    ResearchRetrievalQuery,
    build_context_from_memory,
)
from knowledge.schema import INDEX_VERSION
from learning.evidence_provenance import EVIDENCE_CLASS_FIELD, validate_evidence_stamp
from learning.experiment_manager import Experiment, create_experiment
from learning.hypothesis import HypothesisCondition, evaluate_hypothesis, parse_hypothesis_condition
from learning.learning_event import build_learning_event, record_learning_event
from learning.memory import MemoryStore
from learning.prediction_review import compute_prediction_error, record_prediction_review
from learning.trade_memory import record_trade
from learning.trade_outcome import build_trade_outcome_record
from monitoring.logger import configure_logger
from risk.confidence_scaling import scale_quantity
from risk.risk_manager import RiskManager
from risk.trade_limits import DailyLimits
from strategy.option_selector import OptionSelector

logger = configure_logger(__name__)

# Phase 2 Piece 15: the one facts key historical knowledge is carried
# under -- only ever on the POST_TRADE_HYPOTHESIS_WITH_KNOWLEDGE task.
HISTORICAL_KNOWLEDGE_FACTS_KEY = "historical_knowledge_context"


def result(name: str, confidence: float, evidence: tuple[str, ...], **data: Any) -> AgentResult:
    return AgentResult(name, datetime.now(IST), confidence, evidence, data)


class OptionsAgent(BaseAgent):
    """Ranks/selects the tradeable option contract, and separately reports
    OI buildup/unwinding by strike (intelligence/oi_buildup.py) as
    informational evidence -- the closest honest public-data equivalent to
    "watching where large participants are positioning." This never gates
    selection or overrides the adversarial validator/risk veto on its own;
    it is recorded for audit and for the learning loop to later evaluate
    whether it actually correlated with anything."""

    name = "options"

    def analyze(self, context: dict[str, Any]) -> AgentResult:
        candidate: TradeCandidate | None = context.get("candidate")
        options: list[OptionQuote] = context.get("option_quotes", [])
        buildup = detect_buildup(options, context.get("previous_option_quotes", []))
        if not candidate or not options:
            return result(
                self.name,
                0,
                ("Candidate option quotes unavailable.",),
                ranked=[],
                oi_buildup_bias=buildup.bias,
                oi_buildup_reasons=buildup.reasons,
            )
        selected = OptionSelector().select(
            options,
            candidate.direction,
            float(context.get("spot", 0)),
            float(context.get("max_position_value", 5000)),
        )
        if selected is None:
            return result(
                self.name,
                0,
                ("No liquid, affordable option contract met constraints.",),
                ranked=[],
                oi_buildup_bias=buildup.bias,
                oi_buildup_reasons=buildup.reasons,
            )
        return result(
            self.name,
            min(100, max(0, selected.score + 90)),
            ("Liquidity, spread, expiry, and affordability ranked.", *buildup.reasons),
            ranked=[selected],
            oi_buildup_bias=buildup.bias,
            oi_buildup_reasons=buildup.reasons,
        )


class TradeBuilderAgent(BaseAgent):
    """Builds the thesis's entry/stop/target/size from the risk-approved
    plan, then scales the quantity within that same approved envelope by
    confidence (risk/confidence_scaling.py) -- this changes how much of the
    already-approved size to take, never the ceiling itself, and never
    bypasses RiskAgent's veto downstream."""

    name = "trade_builder"

    def __init__(
        self, risk: RiskManager, low_confidence: float = 75.0, high_confidence: float = 95.0
    ) -> None:
        self.risk = risk
        self.low_confidence = low_confidence
        self.high_confidence = high_confidence

    def analyze(self, context: dict[str, Any]) -> AgentResult:
        candidate: TradeCandidate | None = context.get("candidate")
        selected = context.get("selected_option")
        if not candidate or not selected:
            return result(
                self.name,
                0,
                ("Cannot build thesis without candidate and option selection.",),
                thesis=None,
            )
        quote = selected.quote
        plan = self.risk.plan_long_option(
            quote.ltp,
            max(float(context.get("option_atr", quote.ltp * 0.08)), quote.ltp * 0.02),
            quote.instrument.lot_size,
        )
        if plan is None:
            return result(
                self.name, 0, ("Risk manager could not form a safe position plan.",), thesis=None
            )
        scaled_quantity = scale_quantity(
            plan.quantity,
            candidate.confidence,
            quote.instrument.lot_size,
            self.low_confidence,
            self.high_confidence,
        )
        scaled_risk = (plan.entry - plan.stop) * scaled_quantity
        sizing_note = (
            f"Risk-based entry/stop/target computed; sized to {scaled_quantity} of "
            f"{plan.quantity} max affordable at confidence {candidate.confidence:.0f}."
        )
        thesis = TradeThesis(
            candidate,
            quote.instrument.symbol,
            plan.entry,
            plan.stop,
            plan.target,
            scaled_quantity,
            scaled_risk,
            min(candidate.confidence, 95),
            candidate.evidence + (sizing_note,),
            candidate.invalidations,
        )
        return result(self.name, thesis.confidence, thesis.evidence, thesis=thesis)


class RiskAgent(BaseAgent):
    name = "risk"

    def __init__(self, settings: Settings, limits: DailyLimits) -> None:
        self.settings, self.limits = settings, limits

    def analyze(self, context: dict[str, Any]) -> AgentResult:
        thesis: TradeThesis | None = context.get("thesis")
        validation: Validation | None = context.get("validation")
        health_ok = bool(context.get("market_data_fresh", False)) and bool(
            context.get("market_open", False)
        )
        reasons: list[str] = []
        if self.settings.kill_switch:
            reasons.append("emergency kill switch enabled")
        if not thesis:
            reasons.append("missing trade thesis")
        elif thesis.estimated_risk > self.settings.max_risk_per_trade:
            reasons.append("trade risk exceeds configured maximum")
        elif thesis.quantity <= 0:
            reasons.append("invalid quantity")
        if validation and validation.decision is not Decision.APPROVE:
            reasons.append("independent validation did not approve")
        if not self.limits.can_open():
            reasons.append("daily trade or loss limit reached")
        if not health_ok:
            reasons.append("market data is stale/unavailable or market is closed")
        approved = not reasons
        return result(
            self.name,
            100 if approved else 0,
            ("Deterministic risk veto evaluated.",),
            approved=approved,
            reasons=reasons,
        )


class TradeSupervisorAgent(BaseAgent):
    """Supervises one open position per poll tick.

    Distinguishes three separate exit signals because they carry different
    learning meaning: EXIT_TARGET/EXIT_STOP are price-level events (the
    trade played out as planned, win or lose), while EXIT_INVALIDATED means
    the thesis itself broke — a regime flip or a volatility spike after
    entry — independent of where price happens to be. The stop level this
    checks against is whatever the caller currently has (context["current_stop"]),
    not the original thesis.stop, since trailing-stop math (risk/trailing_stop.py)
    may have already moved it.
    """

    name = "trade_supervisor"

    def analyze(self, context: dict[str, Any]) -> AgentResult:
        thesis: TradeThesis | None = context.get("thesis")
        ltp = context.get("ltp")
        current_stop = context.get("current_stop")
        if thesis is None or ltp is None or current_stop is None:
            return result(
                self.name,
                0,
                ("Position, live price, or current stop unavailable; no recommendation.",),
                thesis_state="UNKNOWN",
                recommendation="HOLD",
            )
        entry_regime = context.get("entry_regime")
        current_regime = context.get("current_regime")
        entry_volatility = context.get("entry_volatility_regime")
        current_volatility = context.get("current_volatility_regime")
        regime_flip = bool(entry_regime and current_regime and entry_regime != current_regime)
        volatility_spike = current_volatility == "HIGH" and entry_volatility != "HIGH"
        if regime_flip or volatility_spike:
            reasons = (
                *(
                    (f"regime flipped from {entry_regime} to {current_regime}",)
                    if regime_flip
                    else ()
                ),
                *(("volatility expanded to HIGH after entry",) if volatility_spike else ()),
            )
            return result(
                self.name, 80, reasons, thesis_state="INVALIDATED", recommendation="EXIT_INVALIDATED"
            )
        if ltp >= thesis.target:
            return result(
                self.name,
                90,
                (f"LTP {ltp} reached target {thesis.target}.",),
                thesis_state="TARGET_HIT",
                recommendation="EXIT_TARGET",
            )
        if ltp <= current_stop:
            return result(
                self.name,
                90,
                (f"LTP {ltp} reached current stop {current_stop}.",),
                thesis_state="STOPPED",
                recommendation="EXIT_STOP",
            )
        state = "STRENGTHENING" if ltp >= thesis.entry else "WEAKENING"
        return result(
            self.name,
            55,
            ("Original thesis and current LTP compared.",),
            thesis_state=state,
            recommendation="HOLD",
        )


class ExecutionAgent(BaseAgent):
    name = "execution"

    def __init__(self, paper_broker: Any, settings: Settings) -> None:
        self.paper_broker, self.settings = paper_broker, settings

    def analyze(self, context: dict[str, Any]) -> AgentResult:
        thesis: TradeThesis | None = context.get("thesis")
        risk_approved = bool(context.get("risk_approved", False))
        if self.settings.trading_mode != "paper":
            return result(self.name, 0, ("Execution agent refuses non-paper mode.",), order=None)
        if not thesis or not risk_approved:
            return result(
                self.name,
                0,
                ("Paper order blocked until deterministic risk approval.",),
                order=None,
            )
        order = self.paper_broker.place_order(
            thesis.symbol,
            "BUY",
            thesis.quantity,
            thesis.entry,
            datetime.now(IST),
            "V2 agent workflow approved",
        )
        return result(self.name, 100, ("Paper order submitted after risk approval.",), order=order)


class PostTradeAgent(BaseAgent):
    """Reviews a closed trade's own facts and records a candidate hypothesis.

    This never modifies live risk/strategy parameters — it only appends to
    MemoryStore and creates a CANDIDATE Experiment. Promotion still requires
    learning.promotion_engine.decide() to see historical, walk-forward, and
    out-of-sample evidence plus explicit human approval.

    Runs strictly AFTER a trade has already closed (agents/orchestrator.py
    ::_close_position calls review_trade only once the paper SELL order
    has already filled) -- record_trade/create_experiment above use only
    the real deterministic outcome facts already established by then.
    ai_explanation (Brief 8 Part C) is generated from those SAME
    already-recorded facts, strictly for human review of the trading log;
    it is appended to this method's own return value only, after
    record_trade/create_experiment have already run on the deterministic
    facts alone -- it cannot retroactively affect a trade that has
    already closed, and no other code anywhere reads it.
    """

    name = "post_trade"
    timeout_seconds = 20.0  # see GlobalResearchAgent's identical comment on why

    def __init__(
        self, memory: MemoryStore, ai_router: AIRouter | None = None, evidence_class: str | None = None
    ) -> None:
        self.memory = memory
        self.ai_router = ai_router or AIRouter()
        # Phase 2 Piece 16: provenance stamp for the canonical "trade"
        # record this agent writes. None (the default) writes no stamp ->
        # INSUFFICIENT_EVIDENCE downstream, exactly as every pre-Piece-16
        # record. Only main.py's live session passes REAL_PRODUCTION.
        self.evidence_class = validate_evidence_stamp(evidence_class)

    def analyze(self, context: dict[str, Any]) -> AgentResult:
        outcome = context.get("outcome", "NO_TRADE")
        pnl = context.get("pnl")
        if outcome == "NO_TRADE" or pnl is None:
            return result(
                self.name,
                0,
                ("Post-trade review is fact-grounded and deferred until trade closure.",),
                review={"outcome": outcome, "learning_hypothesis": "None without closed trade facts"},
            )
        setup_type = context.get("setup_type", "unspecified setup")
        exit_reason = context.get("exit_reason", "unspecified exit")
        mae = context.get("mae", 0.0)
        mfe = context.get("mfe", 0.0)
        entry_regime = context.get("entry_regime")
        hold_seconds = context.get("hold_seconds")
        hypothesis = f"{setup_type} exiting via {exit_reason} produced {outcome} (pnl={pnl})."
        review_context_facts = context.get("trade_review_context")
        # Phase 2 Piece 15: the research as-of cut-off, captured BEFORE
        # this close's own canonical "trade"/"experiment" records are
        # written below. Knowledge retrieval keeps only records persisted
        # strictly before this instant, so this trade's own outcome (and
        # anything exported because of this close) can never leak into
        # its own hypothesis context. Close-persistence timing unchanged.
        research_as_of = datetime.now(IST)

        # Phase 2 Piece 5, Requirement 2: when the real decision-ledger/
        # candidate/execution context is available, record_trade is called
        # with the canonical TradeOutcomeRecord -- a strict superset of the
        # older inline dict (learning/trade_outcome.py::TradeOutcomeRecord.
        # to_dict() keeps the exact "pnl"/"setup_type"/"entry_regime" keys
        # learning/pattern_memory.py::stats_for already depends on) --
        # instead of the thinner ad hoc dict. Falls back to that original
        # minimal dict, completely unchanged, when no real context is
        # available (every existing test's hand-built outcome_facts) --
        # fully backward compatible.
        outcome_record = None
        persisted_trade_payload: dict[str, Any] | None = None
        if review_context_facts is not None:
            outcome_record = build_trade_outcome_record(review_context_facts)
            persisted_trade_payload = self._stamped(outcome_record.to_dict())
            record_trade(self.memory, persisted_trade_payload, datetime.now(IST))
        else:
            record_trade(
                self.memory,
                self._stamped({
                    "outcome": outcome,
                    "pnl": pnl,
                    "setup_type": setup_type,
                    "exit_reason": exit_reason,
                    "mae": mae,
                    "mfe": mfe,
                    "entry_regime": entry_regime,
                    "entry_volatility_regime": context.get("entry_volatility_regime"),
                    "entry_consensus": context.get("entry_consensus"),
                    "agent_agreement": context.get("agent_agreement"),
                    "confidence": context.get("confidence"),
                    "stop_was_trailed": context.get("stop_was_trailed"),
                    "hold_seconds": hold_seconds,
                }),
                datetime.now(IST),
            )
        # Phase 2 Piece 14: the exact real dict just persisted above as
        # the canonical "trade" MemoryStore record -- captured HERE,
        # before `outcome_record` (the dataclass) is later reassigned via
        # dataclasses.replace(...) below (to attach ai_hypothesis_
        # reference once an AI hypothesis exists). The already-persisted
        # "trade" record is never retroactively updated (MemoryStore is
        # append-only), so a knowledge-export reader must see the SAME
        # dict that was actually written, not the later-mutated one.
        persisted_outcome_record = persisted_trade_payload
        # Phase 2 Piece 14: the real memory_id this plain Experiment was
        # just committed under, read back immediately (see _read_back's
        # own docstring for why a read-back rather than trusting the
        # in-process dict) -- purely additive, carried out on review.data
        # below so agents/orchestrator.py's own post-commit knowledge-
        # export hook (_close_position) can export a real Experiment note
        # for THIS exact already-persisted record without guessing at,
        # or re-deriving, its id.
        experiment_memory_id = create_experiment(
            self.memory,
            Experiment(hypothesis, {"setup_type": setup_type, "entry_regime": entry_regime}, "v2"),
            datetime.now(IST),
        )
        experiment_entry = self._read_back("experiment", experiment_memory_id)
        ai_explanation = self._explain(outcome, pnl, setup_type, exit_reason, mae, mfe, hold_seconds)

        # Phase 2 Pieces 2-3, extended by Piece 5: real historical context
        # -> AI hypothesis -> deterministic evaluation, prediction-error ->
        # AI lesson, and (Piece 5, Requirement 4) the canonical learning
        # event -- generated unconditionally for both winning and losing
        # trades, no branch on outcome sign anywhere below. Purely
        # additive to the deterministic recording above (already run,
        # unchanged): absent (None-valued, never fabricated) whenever
        # context["trade_review_context"] wasn't supplied.
        ai_hypothesis_condition: HypothesisCondition | None = None
        ai_hypothesis_evaluation_dict: dict[str, Any] | None = None
        ai_lesson: str | None = None
        ai_hypothesis_entry: dict[str, Any] | None = None
        if review_context_facts is not None:
            # Phase 2 Piece 8: the real Phase 1 decision-ledger candidate id
            # this closed trade traces back to, when known -- the same
            # real correlation key evidence/decision_artifact.py's
            # DecisionArtifact was built with at decision time. Used below
            # to link the AI hypothesis in via a correction, never to
            # change what the deterministic recording above already did.
            decision_ledger_candidate_id = (review_context_facts.get("candidate") or {}).get(
                "decision_ledger_candidate_id"
            )
            current_entity_ids = tuple(
                str(value)
                for value in (
                    outcome_record.outcome_id if outcome_record else None,
                    experiment_memory_id,
                    decision_ledger_candidate_id,
                    (review_context_facts.get("candidate") or {}).get("candidate_id"),
                )
                if value
            )
            ai_hypothesis_condition, ai_evidence_id, knowledge_reference = self._propose_hypothesis(
                review_context_facts,
                decision_ledger_candidate_id,
                research_as_of=research_as_of,
                current_entity_ids=current_entity_ids,
            )
            ai_hypothesis_experiment_id: str | None = None
            if ai_hypothesis_condition is not None:
                evaluation = evaluate_hypothesis(ai_hypothesis_condition, self.memory, datetime.now(IST))
                ai_hypothesis_evaluation_dict = evaluation.to_dict()
                ai_hypothesis_experiment_id = create_experiment(
                    self.memory,
                    Experiment(
                        f"AI hypothesis: {ai_hypothesis_condition.metric} on "
                        f"{ai_hypothesis_condition.setup_type}/{ai_hypothesis_condition.regime} "
                        f"{ai_hypothesis_condition.operator} {ai_hypothesis_condition.threshold}",
                        {
                            "source": "ai_proposed",
                            "hypothesis_condition": ai_hypothesis_condition.to_dict(),
                            "evaluated_at_creation": ai_hypothesis_evaluation_dict,
                            "outcome_id": outcome_record.outcome_id if outcome_record else None,
                            # Phase 2 Piece 15: links this persisted
                            # hypothesis to the AI call and the exact
                            # knowledge context it was proposed with.
                            "ai_evidence_id": ai_evidence_id,
                            "knowledge_context_id": knowledge_reference.get("context_id"),
                            "knowledge_context_status": knowledge_reference.get("status"),
                        },
                        "v2",
                    ),
                    datetime.now(IST),
                )
                # Phase 2 Piece 14: same real read-back pattern as the
                # plain Experiment above, applied to this AI-proposed one
                # -- the exact already-persisted record, by its own real
                # memory_id, never reconstructed.
                ai_hypothesis_entry = self._read_back("experiment", ai_hypothesis_experiment_id)
                # Requirement 2's "original AI prediction/hypothesis
                # reference": the already-persisted "trade" record can't
                # be retroactively updated (MemoryStore is deliberately
                # append-only, no UPDATE method exists at all -- see its
                # own docstring), so the reference is carried on the
                # richer, synthesized learning-event snapshot below
                # instead, built moments later in this same real flow.
                if outcome_record is not None:
                    outcome_record = dataclasses.replace(
                        outcome_record, ai_hypothesis_reference=ai_hypothesis_experiment_id
                    )
                # Phase 2 Piece 8, Requirement 6: the AI hypothesis is only
                # ever known AFTER a trade closes -- strictly later than
                # the DecisionArtifact built at candidate-decision time
                # (agents/orchestrator.py::_record_decision_artifact). The
                # original artifact is never rewritten; this appends a
                # separate, explicit DecisionArtifactCorrection record
                # instead, linking the real ai_hypothesis_experiment_id/
                # ai_evidence_id in without touching anything already
                # persisted. Absent (no correction recorded) whenever no
                # real decision artifact for this candidate can be found
                # -- e.g. every test that hand-builds outcome_facts without
                # ever having gone through a real run_cycle.
                if decision_ledger_candidate_id:
                    self._record_decision_artifact_correction(
                        decision_ledger_candidate_id, ai_hypothesis_experiment_id, ai_evidence_id
                    )

            prediction_error = compute_prediction_error(review_context_facts)
            ai_lesson = self._generate_lesson(prediction_error)
            record_prediction_review(self.memory, prediction_error, ai_lesson, datetime.now(IST))

            if outcome_record is not None:
                learning_event = build_learning_event(outcome_record, prediction_error, datetime.now(IST))
                record_learning_event(self.memory, learning_event, datetime.now(IST))

        return result(
            self.name,
            60,
            ("Closed-trade facts recorded; hypothesis is a candidate only, not a promotion.",),
            review={"outcome": outcome, "pnl": pnl, "mae": mae, "mfe": mfe, "learning_hypothesis": hypothesis},
            ai_explanation=ai_explanation,
            ai_hypothesis_condition=ai_hypothesis_condition.to_dict() if ai_hypothesis_condition else None,
            ai_hypothesis_evaluation=ai_hypothesis_evaluation_dict,
            ai_lesson=ai_lesson,
            outcome_id=outcome_record.outcome_id if outcome_record else None,
            # Phase 2 Piece 14: the exact real, already-persisted
            # canonical records this call just committed -- never
            # rebuilt/guessed by a caller. None whenever the underlying
            # real commit above never happened (e.g. no real
            # review_context_facts, or no real AI hypothesis this
            # trade). agents/orchestrator.py::_close_position reads
            # these to drive its own best-effort, failure-isolated
            # knowledge-graph export -- see that method's own docstring.
            outcome_record=persisted_outcome_record,
            experiment_entry=experiment_entry,
            ai_hypothesis_entry=ai_hypothesis_entry,
        )

    def _stamped(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Phase 2 Piece 16: adds the provenance stamp only when one was
        supplied -- with no stamp the payload is byte-identical to before."""
        if self.evidence_class is not None:
            payload[EVIDENCE_CLASS_FIELD] = self.evidence_class
        return payload

    def _read_back(self, memory_type: str, memory_id: str | None) -> dict[str, Any] | None:
        """Phase 2 Piece 14: a real, bounded read-back (limit=5) of a
        record THIS SAME CALL just wrote via memory.append, by its own
        real memory_id -- confirms the exact persisted row (post-JSON-
        round-trip, exactly what any future real reader would see)
        rather than trusting the in-process dict, which could in
        principle diverge from what was actually serialized/stored.
        None (never guessed or fabricated) whenever memory_id is falsy
        or the row can't be found in the most recent 5 rows of that real
        memory_type -- structurally impossible in normal operation
        (single-threaded, called immediately after the matching
        memory.append), so a miss here is treated as "nothing to export
        this time," never an error."""
        if not memory_id:
            return None
        for entry in self.memory.recent(memory_type=memory_type, limit=5):
            if entry.get("memory_id") == memory_id:
                return entry
        return None

    def _explain(
        self,
        outcome: str,
        pnl: float,
        setup_type: str,
        exit_reason: str,
        mae: float,
        mfe: float,
        hold_seconds: float | None,
    ) -> str | None:
        """Real, plain-language explanation of an already-closed trade,
        for human review only -- see this class's own docstring for why
        that's structurally guaranteed, not just a convention. Any
        failure (no provider configured, network, parsing) is caught
        LOCALLY and returns None, same reasoning as GlobalResearchAgent's
        identical pattern: must never escape to BaseAgent.run()'s outer
        try/except and discard the already-recorded real trade facts.
        """
        try:
            facts = {
                "outcome": outcome,
                "pnl": pnl,
                "setup_type": setup_type,
                "exit_reason": exit_reason,
                "mae": mae,
                "mfe": mfe,
                "hold_seconds": hold_seconds,
            }
            analysis = self.ai_router.analyze(POST_TRADE_EXPLANATION, facts)
            return analysis.summary or None
        except Exception as exc:  # noqa: BLE001 - AI enrichment is optional; failure must not affect the already-recorded real trade facts.
            logger.warning("post_trade_ai_explanation_failed error=%s", exc)
            return None

    def _knowledge_context(
        self,
        review_context_facts: dict[str, Any],
        research_as_of: datetime | None,
        current_entity_ids: tuple[str, ...],
    ) -> KnowledgeResearchContext:
        """Phase 2 Piece 15: bounded, as-of-filtered historical knowledge
        for THIS hypothesis call only. Never raises -- an index/memory
        failure or a missing as-of becomes an explicit UNAVAILABLE
        context and the hypothesis call proceeds exactly as before."""
        retrieved_at = datetime.now(IST)
        try:
            if research_as_of is None:
                raise ValueError("no research as-of supplied -- knowledge retrieval skipped (fail closed)")
            setup_type = (review_context_facts.get("candidate") or {}).get("setup_type")
            query = ResearchRetrievalQuery(
                as_of=research_as_of,
                setup_type=setup_type if isinstance(setup_type, str) and setup_type else None,
                exclude_entity_ids=tuple(sorted(current_entity_ids)),
            )
            return build_context_from_memory(self.memory, query, retrieved_at)
        except Exception as exc:  # noqa: BLE001 - knowledge is optional; never blocks the hypothesis call or the close.
            logger.warning("post_trade_knowledge_context_unavailable error=%s", exc)
            return unavailable_knowledge_context(
                as_of=research_as_of.isoformat() if research_as_of else "",
                retrieved_at=retrieved_at.isoformat(),
                retrieval_filters={},
                retrieval_version=RETRIEVAL_VERSION,
                index_version=INDEX_VERSION,
                error=f"{type(exc).__name__}: {exc}",
            )

    def _propose_hypothesis(
        self,
        review_context_facts: dict[str, Any],
        correlation_id: str | None,
        research_as_of: datetime | None = None,
        current_entity_ids: tuple[str, ...] = (),
    ) -> tuple[HypothesisCondition | None, str | None, dict[str, Any]]:
        """Phase 2 Piece 2: asks the real AI provider for exactly one
        falsifiable hypothesis, given the real trade + real prior pattern
        stats already assembled by learning/trade_review_context.py.
        Strictly parsed/validated by learning.hypothesis::
        parse_hypothesis_condition -- a malformed or empty AI response
        becomes None here, never a guessed condition. Any failure (no
        provider configured, network, parsing) is caught locally, same
        reasoning as _explain above: must never escape and discard the
        already-recorded deterministic trade facts.

        Phase 2 Piece 8, Requirement 4: also records real evidence of the
        AI call itself (evidence/ai_evidence.py) -- provider, model,
        timestamp, structured output -- something no AI call site in this
        codebase captured before this piece (confirmed by its own audit).
        Returns the real ai_evidence_id alongside the parsed condition so
        the caller can later link it into a decision-artifact correction;
        never changes what hypothesis is parsed or how.

        Phase 2 Piece 15: optionally enriched with bounded, as-of-filtered
        historical knowledge (knowledge/research_retrieval.py). Only when
        that context is POPULATED does the task switch to
        POST_TRADE_HYPOTHESIS_WITH_KNOWLEDGE and the facts gain the one
        extra key HISTORICAL_KNOWLEDGE_FACTS_KEY; EMPTY/UNAVAILABLE leave
        the task and facts exactly as before. Parsing, validation,
        evaluation and persistence downstream are unchanged. The third
        return value is the context REFERENCE (ids/hashes/status, no
        note bodies), also recorded on the AI evidence.
        """
        knowledge_context = self._knowledge_context(review_context_facts, research_as_of, current_entity_ids)
        knowledge_reference = knowledge_context.to_reference()
        task = POST_TRADE_HYPOTHESIS
        facts = review_context_facts
        if knowledge_context.status == CONTEXT_STATUS_POPULATED:
            task = POST_TRADE_HYPOTHESIS_WITH_KNOWLEDGE
            facts = {**review_context_facts, HISTORICAL_KNOWLEDGE_FACTS_KEY: knowledge_context.to_prompt_dict()}
        analysis, evidence = build_ai_evidence(
            self.ai_router, task, facts, datetime.now(IST), correlation_id, knowledge_context=knowledge_reference
        )
        # The real, stable id to hand back to the caller (for a later
        # decision-artifact correction) is `evidence.ai_evidence_id` --
        # the id embedded in the record's own payload, which is what
        # evidence/reconstruction.py matches against. record_ai_evidence's
        # own return value is MemoryStore's separate internal memory_id,
        # a different id space -- a real bug caught while writing this
        # piece's own tests: using the memory_id here would make the
        # correction's reference unfindable by any reader.
        ai_evidence_id = evidence.ai_evidence_id
        try:
            record_ai_evidence(self.memory, evidence, datetime.now(IST))
        except Exception as exc:  # noqa: BLE001 - evidence persistence must never affect the already-recorded real trade facts.
            logger.warning("ai_evidence_persist_failed error=%s", exc)
            ai_evidence_id = None
        if analysis is None:
            return None, ai_evidence_id, knowledge_reference
        try:
            structured = analysis.source_facts.get("structured")
            return parse_hypothesis_condition(structured), ai_evidence_id, knowledge_reference
        except Exception as exc:  # noqa: BLE001 - AI enrichment is optional; failure must not affect the already-recorded real trade facts.
            logger.warning("post_trade_ai_hypothesis_failed error=%s", exc)
            return None, ai_evidence_id, knowledge_reference

    def _record_decision_artifact_correction(
        self, decision_ledger_candidate_id: str, ai_hypothesis_experiment_id: str | None, ai_evidence_id: str | None
    ) -> None:
        """Phase 2 Piece 8, Requirement 6: finds the real DecisionArtifact
        this closed trade traces back to (by its decision_ledger_id,
        scanned via MemoryStore -- see evidence/reconstruction.py for the
        same real scan pattern used to read this back) and appends a
        correction linking the AI hypothesis in. Silently does nothing
        (never fabricates a correction against a nonexistent artifact)
        when no matching artifact is found -- e.g. this trade's original
        cycle never produced a decision_ledger_components context (most
        hand-built test facts) or ran before this piece existed. Fail-
        closed and non-fatal, same as every other evidence-persistence
        call in this module."""
        try:
            original = None
            for entry in self.memory.recent(memory_type=DECISION_ARTIFACT_MEMORY_TYPE, limit=100_000):
                if entry["payload"].get("decision_ledger_id") == decision_ledger_candidate_id:
                    original = entry["payload"]
                    break
            if original is None:
                return
            correction = build_decision_artifact_correction(
                original["artifact_id"],
                "AI hypothesis proposed after trade close",
                {"ai_hypothesis_reference": ai_hypothesis_experiment_id, "ai_evidence_id": ai_evidence_id},
                datetime.now(IST),
            )
            record_decision_artifact_correction(self.memory, correction, datetime.now(IST))
        except Exception as exc:  # noqa: BLE001 - evidence persistence must never affect the already-recorded real trade facts.
            logger.warning("decision_artifact_correction_persist_failed error=%s", exc)

    def _generate_lesson(self, prediction_error: dict[str, Any]) -> str | None:
        """Phase 2 Piece 3: asks the real AI provider to narrate a lesson
        from the already-computed, real prediction_error facts (learning.
        prediction_review::compute_prediction_error) -- the AI never
        computes the error itself, only interprets numbers already true.
        Same local-failure-never-escapes reasoning as _explain/
        _propose_hypothesis above."""
        try:
            analysis = self.ai_router.analyze(POST_TRADE_LESSON, {"prediction_error": prediction_error})
            return analysis.summary or None
        except Exception as exc:  # noqa: BLE001 - AI enrichment is optional; failure must not affect the already-recorded real trade facts.
            logger.warning("post_trade_ai_lesson_failed error=%s", exc)
            return None
