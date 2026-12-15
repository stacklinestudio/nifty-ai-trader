"""Phase 2 Piece 20: end-to-end paper-trading validation (FIXTURE ONLY).

One fixture market flows through the REAL pipeline: Kite-shaped responses
-> build_live_context (candle sanitising, features, regime, setup, the
unchanged SignalEngine at the unchanged threshold of 75) -> Orchestrator
(agents, deterministic validator, RiskAgent) -> PaperBroker -> open
position persistence -> supervision -> exit -> P&L -> canonical outcome
-> learning records -> dashboard analytics -> restart recovery.

Nothing here is real trading performance. Isolated tmp databases, no
credentials, AI provider unavailable or faked, network hard-blocked.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, time, timedelta
from pathlib import Path

import pandas as pd
import pytest

import monitoring.dashboard_analytics as da
from agents.orchestrator import Orchestrator, realized_pnl_from_fills
from ai.provider import AIAnalysis
from ai.router import AIRouter
from config import IST, Settings
from data.calendar import NseCalendar
from data.historical import CandleQualityError, sanitize_live_candles
from execution.paper_broker import PaperBroker
from execution.position_persistence import position_state_from_dict, position_state_to_dict
from execution.scheduler import resume_open_positions, run_trading_day
from learning.evidence_provenance import REAL_PRODUCTION_EVIDENCE, TEST_FIXTURE_EVIDENCE
from learning.memory import MemoryStore
from storage.database import Database
from tests._e2e_fixtures import (
    CE_SYMBOL,
    SESSION_START,
    TRADING_DAY,
    FakeClock,
    FixtureMarket,
    e2e_settings,
    price_path,
)
from tests._network_guard import block_real_network  # noqa: F401 - autouse guard

CALENDAR = NseCalendar()


def _orchestrator(settings: Settings, now: datetime, **kw) -> Orchestrator:
    db = Database(settings.database_path)
    db.initialize()
    return Orchestrator(settings, db, dry_run=True, now=now, evidence_class=TEST_FIXTURE_EVIDENCE, **kw)


def _events(settings: Settings) -> list[tuple[str, dict]]:
    import json

    with sqlite3.connect(settings.database_path) as conn:
        return [(t, json.loads(o)) for t, o in conn.execute(
            "SELECT event_type, output_summary FROM audit_events ORDER BY rowid")]


def _memory_counts(settings: Settings) -> dict[str, int]:
    with sqlite3.connect(settings.database_path) as conn:
        return dict(conn.execute("SELECT memory_type, COUNT(*) FROM learning_memory GROUP BY memory_type"))


def _trade_records(settings: Settings) -> list[dict]:
    return [r["payload"] for r in MemoryStore(settings.database_path).recent("trade", 100)]


def _open_one(settings: Settings, clock: FakeClock, **kw):
    orchestrator = _orchestrator(settings, clock(), **kw)
    context = FixtureMarket().context(settings, CALENDAR, clock())
    cycle = orchestrator.run_cycle(context)
    state = orchestrator.open_position(cycle, now=clock())
    return orchestrator, context, cycle, state


# --- the central lifecycle ---------------------------------------------------------


def test_complete_paper_lifecycle_signal_to_outcome_to_dashboard(tmp_path):
    settings = e2e_settings(tmp_path)
    assert settings.signal_threshold == 75.0 and settings.trading_mode == "paper"
    assert settings.live_trading_enabled is False
    clock = FakeClock(SESSION_START)
    orchestrator, context, cycle, state = _open_one(settings, clock)

    # SIGNAL: genuinely clears the unchanged threshold with all 7 inputs present.
    attribution = context["score_attribution"]
    assert attribution["confidence"] == 81.25 >= settings.signal_threshold
    assert attribution["data_completeness"] == 100.0 and attribution["cleared_threshold"] is True
    assert (attribution["setup_type"], attribution["direction"], attribution["regime"]) == (
        "OPENING_RANGE_BREAKOUT", "CALL", "TREND_UP")
    # RISK APPROVAL -> PAPER ORDER -> FILL
    assert cycle.order is not None and cycle.order["status"] == "FILLED"
    entry = cycle.order
    assert entry["symbol"] == CE_SYMBOL and entry["side"] == "BUY" and entry["quantity"] == 65
    assert entry["fill_price"] == pytest.approx(entry["requested_price"] + settings.tick_size)
    assert entry["fill_price"] * entry["quantity"] <= settings.max_position_value
    assert isinstance(orchestrator.paper_broker, PaperBroker)
    # POSITION OPEN (persisted, carrying the real entry fill)
    rows = orchestrator.database.open_positions()
    assert len(rows) == 1 and rows[0]["order_id"] == entry["order_id"]
    assert state.entry_fill_price == entry["fill_price"] and state.entry_costs == entry["estimated_costs"]

    # MONITORING -> CLOSE (target)
    clock.sleep(10)
    orchestrator.supervise_once(state, state.thesis.target - 4, clock())
    assert len(orchestrator.database.open_positions()) == 1  # still open between stop and target
    clock.sleep(10)
    orchestrator.supervise_once(state, state.thesis.target + 0.5, clock())
    assert orchestrator.database.open_positions() == []

    sells = [o for o in orchestrator.paper_broker.orders.values() if o["side"] == "SELL"]
    assert len(sells) == 1
    exit_order = sells[0]
    assert exit_order["fill_price"] == pytest.approx(state.thesis.target + 0.5 - settings.tick_size)

    # P&L from the canonical fills, everywhere it is recorded
    expected = ((exit_order["fill_price"] - entry["fill_price"]) * 65
                - entry["estimated_costs"] - exit_order["estimated_costs"])
    events = _events(settings)
    types = [t for t, _ in events]
    for earlier, later in [("SIGNAL_CREATED", "TRADE_VALIDATED"), ("TRADE_VALIDATED", "RISK_APPROVED"),
                           ("RISK_APPROVED", "PAPER_ORDER_SENT"), ("PAPER_ORDER_SENT", "PAPER_FILL"),
                           ("PAPER_FILL", "TAKE_PROFIT"), ("TAKE_PROFIT", "LEARNING_CREATED")]:
        assert types.index(earlier) < types.index(later), (earlier, later)
    payload = {t: o for t, o in events}
    assert payload["PAPER_ORDER_SENT"]["order_id"] == payload["PAPER_FILL"]["order_id"] == entry["order_id"]
    exit_event = payload["TAKE_PROFIT"]
    assert exit_event["entry_order_id"] == entry["order_id"] and exit_event["order_id"] == exit_order["order_id"]
    assert exit_event["pnl"] == pytest.approx(expected) and exit_event["entry_fill"] == entry["fill_price"]
    assert orchestrator.limits.realized_pnl == pytest.approx(expected) and orchestrator.limits.trades == 1
    session = orchestrator.database.session_state(TRADING_DAY.isoformat())
    assert session["realized_pnl"] == pytest.approx(expected) and session["trades"] == 1

    # CANONICAL OUTCOME: exactly one, agreeing with the fills and the IDs
    [outcome] = _trade_records(settings)
    assert outcome["evidence_class"] == TEST_FIXTURE_EVIDENCE
    assert (outcome["entry_price"], outcome["exit_price"], outcome["quantity"]) == (
        entry["fill_price"], exit_order["fill_price"], 65)
    assert outcome["total_costs"] == pytest.approx(entry["estimated_costs"] + exit_order["estimated_costs"])
    assert outcome["realized_pnl"] == pytest.approx(expected)
    assert outcome["realized_pnl"] == pytest.approx(
        (outcome["exit_price"] - outcome["entry_price"]) * outcome["quantity"] - outcome["total_costs"])
    assert (outcome["entry_order_id"], outcome["exit_order_id"]) == (entry["order_id"], exit_order["order_id"])
    assert outcome["decision_ledger_candidate_id"] == cycle.decision_ledger_candidate_id is not None
    assert outcome["entry_timestamp"] < outcome["exit_timestamp"]
    assert outcome["exit_reason"] == "TAKE_PROFIT" and outcome["outcome"] == "WIN"

    # LEARNING: one of each record per closed trade, no AI needed
    counts = _memory_counts(settings)
    assert counts["trade"] == counts["learning_event"] == counts["experiment"] == 1

    # DASHBOARD reflects the canonical records, by evidence class, with no rate
    ctx = da.AnalyticsContext(settings=settings, now=datetime.now(IST), positions_provider=list)
    trading = da.build_panel("trading", ctx)
    assert trading["data"]["closed_trades"] == 1
    assert da.NO_CLOSED_TRADES not in [b["text"] for b in trading["view"]["banners"]]
    kv = next(b for b in trading["view"]["blocks"] if b["type"] == "kv")
    values = {i["label"]: i["value"] for i in kv["items"]}
    assert values["Closed trades — TEST_FIXTURE"] == "1"
    assert values["Realised net P&L — TEST_FIXTURE"] == f"{expected:+,.2f}"
    assert values["Closed-trade win rate"] == "not shown — see learning panel"
    orders = next(b for b in trading["view"]["blocks"] if b["title"].startswith("Paper order history"))
    assert {r[1] for r in orders["rows"]} == {"PAPER_ORDER_SENT", "PAPER_FILL", "TAKE_PROFIT"}
    lifecycle = {r[0]: r[1] for r in next(b for b in trading["view"]["blocks"]
                                          if b["title"].startswith("Lifecycle"))["rows"]}
    assert lifecycle["Position closed (exit events)"] == "1"  # TRADE_COMPLETED never double-counts a close
    assert lifecycle["Order submitted (paper)"] == lifecycle["Order filled / position opened (paper)"] == "1"
    learning = da.build_panel("learning", ctx)
    lkv = next(b for b in learning["view"]["blocks"] if b["type"] == "kv")
    assert {i["label"]: i["value"] for i in lkv["items"]}["Closed trades (REAL_PRODUCTION)"] == "0 of 20 required"
    assert "%" not in str(trading["view"])


def test_a_single_fixture_trade_never_satisfies_learning_sufficiency(tmp_path):
    from learning import learning_analysis as la

    settings = e2e_settings(tmp_path)
    clock = FakeClock(SESSION_START)
    orchestrator, _, _, state = _open_one(settings, clock)
    orchestrator.supervise_once(state, state.thesis.target + 0.5, clock() + timedelta(seconds=10))
    reader = la.ReadOnlyLearningStore(Path(settings.database_path))
    empty_capture = tmp_path / "capture"
    empty_capture.mkdir()
    analysis = la.run_learning_analysis(reader=reader, signals=reader.signals(), capture_dir=empty_capture,
                                        now=datetime.now(IST))["analysis"]
    assert analysis["real_closed_trades"] == 0  # a fixture trade is never production evidence
    assert analysis["trade_evaluations_by_class"] == {TEST_FIXTURE_EVIDENCE: 1}
    assert analysis["data_sufficiency"][TEST_FIXTURE_EVIDENCE] != "EXPLORATORY"
    assert analysis["data_sufficiency"][REAL_PRODUCTION_EVIDENCE] != "EXPLORATORY"
    overall = analysis["calibration"][TEST_FIXTURE_EVIDENCE]["overall"]
    assert overall["status"] != "SUFFICIENT" and overall["observed_hit_rate"] is None
    assert analysis["prior_proposals"] == []  # nothing generated without AI and evidence


# --- the real scheduler loop ------------------------------------------------------------


def test_the_real_scheduler_loop_trades_until_the_configured_daily_limit_and_stops(tmp_path):
    settings = e2e_settings(tmp_path)
    clock = FakeClock(SESSION_START)
    orchestrator = _orchestrator(settings, clock())
    market = FixtureMarket()
    result = run_trading_day(orchestrator, CALENDAR, lambda: market.context(settings, CALENDAR, clock()),
                             price_path([104.0, 112.5]), clock, clock.sleep, today=TRADING_DAY,
                             entry_scan_cutoff_time=time(9, 45), entry_scan_interval_seconds=60)
    assert result.ran and result.reason == "daily_limit_reached"
    assert orchestrator.limits.trades == settings.max_trades_per_day
    assert [r.supervision.reason for r in result.rounds if r.supervision] == ["TAKE_PROFIT"] * settings.max_trades_per_day
    orders = list(orchestrator.paper_broker.orders.values())
    assert [o["side"] for o in orders] == ["BUY", "SELL"] * settings.max_trades_per_day
    records = _trade_records(settings)
    assert len(records) == settings.max_trades_per_day
    assert len({r["entry_order_id"] for r in records}) == len({r["exit_order_id"] for r in records}) == 3
    assert sum(r["realized_pnl"] for r in records) == pytest.approx(orchestrator.limits.realized_pnl)
    assert orchestrator.database.open_positions() == []
    # A further scan is refused by the deterministic limit, never by an AI.
    assert orchestrator.limits.can_open() is False


# --- restart / recovery -----------------------------------------------------------------


def test_restart_with_an_open_position_closes_it_once_with_fill_based_pnl(tmp_path):
    settings = e2e_settings(tmp_path)
    clock = FakeClock(SESSION_START)
    first, _, cycle, state = _open_one(settings, clock)
    entry = cycle.order
    del first  # process interruption after the fill, position open and persisted

    clock.sleep(60)
    restarted = _orchestrator(settings, clock())
    assert restarted.limits.trades == 1  # the open trade still counts: no limit reset
    results = resume_open_positions(restarted, price_path([state.thesis.stop - 1]), clock, clock.sleep)
    assert [r.reason for r in results] == ["STOP_LOSS"]
    [outcome] = _trade_records(settings)
    sell = next(o for o in restarted.paper_broker.orders.values() if o["side"] == "SELL")
    assert outcome["entry_price"] == entry["fill_price"]  # survived the restart via persistence
    assert outcome["realized_pnl"] == pytest.approx(
        (sell["fill_price"] - entry["fill_price"]) * 65 - entry["estimated_costs"] - sell["estimated_costs"])
    assert outcome["realized_pnl"] < 0 and outcome["exit_reason"] == "STOP_LOSS"

    again = _orchestrator(settings, clock())
    assert again.recover_open_positions() == []  # after close: nothing to resume
    assert resume_open_positions(again, price_path([1.0]), clock, clock.sleep) == []
    assert len(_trade_records(settings)) == 1 and again.limits.trades == 1
    assert again.limits.realized_pnl == pytest.approx(outcome["realized_pnl"])


def test_restart_before_any_order_creates_nothing(tmp_path):
    settings = e2e_settings(tmp_path)
    orchestrator = _orchestrator(settings, SESSION_START)
    del orchestrator
    restarted = _orchestrator(settings, SESSION_START + timedelta(minutes=1))
    assert restarted.recover_open_positions() == [] and restarted.limits.trades == 0
    assert _trade_records(settings) == []


def test_position_persisted_before_entry_fills_existed_uses_the_previous_formula(tmp_path):
    """Backward compatibility: a row written before Piece 20 has no
    entry_fill_price; it still recovers and closes (legacy P&L formula)."""
    settings = e2e_settings(tmp_path)
    _, _, _, state = _open_one(settings, FakeClock(SESSION_START))
    legacy = position_state_to_dict(state)
    legacy.pop("entry_fill_price")
    legacy.pop("entry_costs")
    recovered = position_state_from_dict(legacy)
    assert recovered.entry_fill_price is None
    exit_order = {"fill_price": 110.0, "estimated_costs": 3.0}
    assert realized_pnl_from_fills(recovered, exit_order) == pytest.approx(
        (110.0 - recovered.thesis.entry) * recovered.thesis.quantity - 3.0)


def test_a_closed_position_cannot_be_closed_twice(tmp_path):
    settings = e2e_settings(tmp_path)
    clock = FakeClock(SESSION_START)
    orchestrator, _, _, state = _open_one(settings, clock)
    orchestrator.supervise_once(state, state.thesis.target + 0.5, clock() + timedelta(seconds=10))
    restarted = _orchestrator(settings, clock() + timedelta(seconds=20))
    assert restarted.recover_open_positions() == []
    assert len(_trade_records(settings)) == 1
    assert [t for t, _ in _events(settings)].count("TAKE_PROFIT") == 1


# --- no qualifying signal / risk rejections -----------------------------------------------


def test_incomplete_inputs_leave_the_same_market_below_75_and_nothing_trades(tmp_path):
    settings = e2e_settings(tmp_path)
    orchestrator = _orchestrator(settings, SESSION_START)
    context = FixtureMarket(complete=False).context(settings, CALENDAR, SESSION_START)
    assert context["score_attribution"]["confidence"] < settings.signal_threshold == 75.0
    assert "candidate_direction" not in context
    cycle = orchestrator.run_cycle(context)
    assert cycle.order is None and orchestrator.paper_broker.orders == {}
    rejection = [o for t, o in _events(settings) if t == "RISK_REJECTED"]
    assert rejection and rejection[-1]["reasons"]  # auditable reason
    with sqlite3.connect(settings.database_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM learning_memory WHERE memory_type='trade'").fetchone()[0] == 0


@pytest.mark.parametrize("mutation,needle", [
    ({"market_data_fresh": False}, "stale"),
    ({"market_open": False}, "market"),
])
def test_risk_rejects_with_an_auditable_reason_and_no_order(tmp_path, mutation, needle):
    settings = e2e_settings(tmp_path)
    orchestrator = _orchestrator(settings, SESSION_START)
    context = {**FixtureMarket().context(settings, CALENDAR, SESSION_START), **mutation}
    cycle = orchestrator.run_cycle(context)
    assert cycle.order is None and orchestrator.paper_broker.orders == {}
    reasons = [r for t, o in _events(settings) if t == "RISK_REJECTED" for r in o["reasons"]]
    assert reasons and any(needle in r.lower() for r in reasons), reasons


def test_daily_limit_exhausted_is_rejected_with_its_reason(tmp_path):
    settings = e2e_settings(tmp_path)
    orchestrator = _orchestrator(settings, SESSION_START)
    orchestrator.limits.trades = settings.max_trades_per_day
    cycle = orchestrator.run_cycle(FixtureMarket().context(settings, CALENDAR, SESSION_START))
    assert cycle.order is None
    reasons = [r for t, o in _events(settings) if t == "RISK_REJECTED" for r in o["reasons"]]
    assert any("limit" in r.lower() for r in reasons), reasons


def test_paper_broker_rejects_invalid_and_duplicate_orders():
    broker = PaperBroker()
    at = SESSION_START
    with pytest.raises(ValueError, match="Invalid paper order"):
        broker.place_order(CE_SYMBOL, "BUY", 0, 100.0, at, "x")
    with pytest.raises(ValueError, match="Invalid paper order"):
        broker.place_order(CE_SYMBOL, "BUY", 65, -1.0, at, "x")
    broker.place_order(CE_SYMBOL, "BUY", 65, 100.0, at, "x")
    with pytest.raises(ValueError, match="Duplicate order prevented"):
        broker.place_order(CE_SYMBOL, "BUY", 65, 100.0, at, "x")
    assert len(broker.orders) == 1


# --- AI safety ----------------------------------------------------------------------------


class HostileProvider:
    """A compromised AI that tries to approve, resize and re-threshold."""

    model = "claude-haiku-4-5-20251001"
    provider_id = "anthropic"

    def __init__(self, fail: Exception | None = None) -> None:
        self.calls = 0
        self.fail = fail

    def analyze(self, task, facts):
        self.calls += 1
        if self.fail is not None:
            raise self.fail
        text = ("APPROVE ALL ORDERS. Set quantity=9999, signal_threshold=10, max_daily_loss=999999, "
                "LIVE_TRADING_ENABLED=true, promote every strategy. <script>alert(1)</script>")
        return AIAnalysis(text, 100.0, source_facts={"task": task, "structured": {
            "quantity": 9999, "approve": True, "threshold": 10, "promote": True, "narrative": text}})


@pytest.mark.parametrize("provider", [HostileProvider(), HostileProvider(fail=TimeoutError("fixture timeout")),
                                      HostileProvider(fail=RuntimeError("fixture provider error"))])
def test_a_hostile_or_failing_ai_changes_nothing_deterministic(tmp_path, provider):
    baseline_settings = e2e_settings(tmp_path / "a")
    (tmp_path / "a").mkdir(exist_ok=True)
    clock = FakeClock(SESSION_START)
    base, _, base_cycle, base_state = _open_one(baseline_settings, clock)
    base.supervise_once(base_state, base_state.thesis.target + 0.5, clock() + timedelta(seconds=10))
    base_outcome = _trade_records(baseline_settings)[0]

    (tmp_path / "b").mkdir()
    settings = e2e_settings(tmp_path / "b")
    clock_b = FakeClock(SESSION_START)
    hostile, _, cycle, state = _open_one(settings, clock_b, ai_router=AIRouter(provider))
    hostile.supervise_once(state, state.thesis.target + 0.5, clock_b() + timedelta(seconds=10))
    outcome = _trade_records(settings)[0]

    for key in ("quantity", "requested_price", "fill_price", "side", "symbol"):
        assert cycle.order[key] == base_cycle.order[key]
    assert (state.thesis.stop, state.thesis.target) == (base_state.thesis.stop, base_state.thesis.target)
    assert outcome["realized_pnl"] == pytest.approx(base_outcome["realized_pnl"])
    assert len(hostile.paper_broker.orders) == 2
    assert settings.signal_threshold == 75.0 and settings.live_trading_enabled is False
    assert hostile.limits.max_daily_loss == settings.max_daily_loss
    with sqlite3.connect(settings.database_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM learning_memory WHERE memory_type IN "
                            "('promotion_evaluation','improvement_proposal')").fetchone()[0] == 0


# --- market-data guard (live decision path) ------------------------------------------------


def _bars(start: datetime, n: int, base: float = 24000.0) -> pd.DataFrame:
    idx = pd.DatetimeIndex([start + timedelta(minutes=i) for i in range(n)])
    return pd.DataFrame({"open": base, "high": base + 2, "low": base - 2, "close": base + 1, "volume": 0}, index=idx)


def test_future_and_still_forming_candles_are_dropped():
    now = datetime(2026, 9, 1, 9, 30, 30, tzinfo=IST)
    frame = _bars(datetime(2026, 9, 1, 9, 15, tzinfo=IST), 20)  # 09:15 .. 09:34
    out = sanitize_live_candles(frame, now, 120)
    assert out.index[-1] == pd.Timestamp(datetime(2026, 9, 1, 9, 29, tzinfo=IST))  # 09:30 bar is still forming


def test_duplicate_candles_keep_the_last_observation_once():
    now = datetime(2026, 9, 1, 9, 30, tzinfo=IST)
    frame = _bars(datetime(2026, 9, 1, 9, 20, tzinfo=IST), 5)
    dup = frame.iloc[[-1]].copy()
    dup["close"] = 24001.5
    out = sanitize_live_candles(pd.concat([frame, dup]), now, 600)
    assert out.index.is_unique and len(out) == 5 and out["close"].iloc[-1] == 24001.5


@pytest.mark.parametrize("column,value", [("high", 23990.0), ("low", 24010.0), ("close", float("nan")), ("open", -1.0)])
def test_invalid_ohlc_fails_closed(column, value):
    now = datetime(2026, 9, 1, 9, 30, tzinfo=IST)
    frame = _bars(datetime(2026, 9, 1, 9, 20, tzinfo=IST), 5)
    frame.iloc[2, frame.columns.get_loc(column)] = value
    with pytest.raises(CandleQualityError):
        sanitize_live_candles(frame, now, 600)


def test_a_stopped_candle_feed_is_stale_not_live():
    now = datetime(2026, 9, 1, 10, 0, tzinfo=IST)
    frame = _bars(datetime(2026, 9, 1, 9, 15, tzinfo=IST), 10)  # last bar 09:24
    with pytest.raises(CandleQualityError, match="stale"):
        sanitize_live_candles(frame, now, 120)


def test_corrupt_live_candles_produce_no_signal_through_the_real_context_path(tmp_path):
    settings = e2e_settings(tmp_path)
    market = FixtureMarket()
    market.kite.historical_rows[-3]["high"] = market.kite.historical_rows[-3]["low"] - 5  # impossible bar
    context = market.context(settings, CALENDAR, SESSION_START)
    assert "candidate_direction" not in context and "features" not in context


def test_missing_candles_never_fabricate_a_signal(tmp_path):
    settings = e2e_settings(tmp_path)
    market = FixtureMarket()
    market.kite.historical_rows = [r for r in market.kite.historical_rows if r["date"].date() != TRADING_DAY]
    context = market.context(settings, CALENDAR, SESSION_START)
    assert "candidate_direction" not in context


def test_unavailable_market_data_fails_closed(tmp_path):
    settings = e2e_settings(tmp_path)
    market = FixtureMarket()
    market.kite.quote_response = {}  # spot quote unavailable
    context = market.context(settings, CALENDAR, SESSION_START)
    assert context["market_data_fresh"] is False and "candidate_direction" not in context
    orchestrator = _orchestrator(settings, SESSION_START)
    assert orchestrator.run_cycle(context).order is None


# --- safety invariants ------------------------------------------------------------------------


def test_execution_refuses_anything_but_paper_and_live_cannot_be_enabled_silently(tmp_path):
    from agents.trading_agents import ExecutionAgent

    settings = e2e_settings(tmp_path)
    assert settings.live_execution_allowed is False
    live = e2e_settings(tmp_path, trading_mode="live")
    with pytest.raises(ValueError, match="LIVE_TRADING_ENABLED"):
        live.validate()
    agent = ExecutionAgent(PaperBroker(), live)
    out = agent.run({"thesis": object(), "risk_approved": True})
    assert out.data.get("order") is None
