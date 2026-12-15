"""Phase 2 Piece 18: the strategy research engine -- fidelity to the live
detectors (golden tests), no look-ahead, walk-forward/holdout mechanics,
costs, reproducibility, CLI. SYNTHETIC FIXTURE data only (proves engine
behaviour, never trading performance); network hard-blocked."""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import timedelta

import pandas as pd
import pytest

import main
from backtest.simulator import Simulator
from config import Settings
from execution.live_context import (
    _support_resistance_reaction_setup,
    _technical_features,
    _trend_continuation_setup,
)
from learning.evidence_provenance import HISTORICAL_ARCHIVE_EVIDENCE, TEST_FIXTURE_EVIDENCE
from learning.memory import MemoryStore
from research import robustness as rb
from research import strategy_research as sr
from tests._network_guard import block_real_network  # noqa: F401 - autouse guard
from tests._research_fixtures import fixture_snapshot, make_candles

WINDOWS = {"train": 20, "test": 10, "step": 10}


@pytest.fixture(scope="module")
def small():
    return fixture_snapshot(make_candles(60, 30, seed=11), "small")


@pytest.fixture(scope="module")
def ctx(small):
    return sr._Context(small)


@pytest.fixture(scope="module")
def report(small):
    return sr.run_strategy_research(small, live_gate=False, window_config=WINDOWS)


def _window(ctx, pos):
    now = ctx.index[pos]
    window = ctx.candles.iloc[: pos + 1]
    return window[window.index >= now - timedelta(days=10)]


# --- pinned methodology constants (fixed before any evaluation) ---


def test_methodology_constants_are_pinned():
    assert (sr.WARMUP_DAYS, sr.FINAL_HOLDOUT_DAYS, sr.TRAIN_DAYS, sr.TEST_DAYS, sr.STEP_DAYS) == (10, 20, 60, 20, 20)
    assert (sr.STOP_ATR_MULTIPLE, sr.CANONICAL_TARGET_ATR) == (1.0, 1.5)
    assert sr.COST_SCENARIOS == {"BASE_CASE": (1, 1.0), "MODERATE_SLIPPAGE": (3, 1.0), "HIGH_SLIPPAGE": (6, 1.0),
                                 "STRESS_CASE": (10, 2.0)}
    assert sr.DETECTOR_GRIDS == {"OPENING_RANGE_BREAKOUT": {"opening_range_minutes": (3, 4, 5, 6, 7)},
                                 "TREND_CONTINUATION": {"lookback": (6, 7, 8, 9, 10, 11, 12, 13, 14)}}
    assert all(len(v) <= sr.MAX_GRID_VALUES for g in sr.DETECTOR_GRIDS.values() for v in g.values())
    assert (sr.MAX_DAYS_PER_RUN, sr.MAX_STRATEGIES_PER_RUN, sr.MAX_WALK_FORWARD_WINDOWS) == (300, 6, 20)
    assert set(sr.NOT_SWEEPABLE) == {"MOMENTUM_CONTINUATION", "VWAP_BREAKOUT", "VWAP_REJECTION",
                                     "SUPPORT_RESISTANCE_REACTION"}


# --- golden fidelity to the live detectors / simulator ---


def test_precomputed_causal_features_equal_the_live_per_window_features(ctx):
    for pos in range(400, len(ctx.candles), 97):
        live = _technical_features(_window(ctx, pos))
        mine = ctx.features(pos)
        for key, value in live.items():
            assert mine[key] == pytest.approx(value, rel=1e-6, abs=1e-6), (pos, key)


def test_trend_rule_matches_live_trend_continuation_setup(ctx):
    checked = 0
    for pos in range(400, len(ctx.candles), 13):
        for lookback in (6, 10, 14):
            live = _trend_continuation_setup(_window(ctx, pos), lookback)[0]
            assert sr._trend_rule(ctx, pos, lookback) == live, (pos, lookback)
            checked += 1
    assert checked > 200


def test_support_resistance_rule_matches_the_live_function(ctx):
    for pos in range(400, len(ctx.candles), 11):
        features = ctx.features(pos)
        live = _support_resistance_reaction_setup(_window(ctx, pos), ctx.dates[pos], features)[0]
        assert sr._sr_rule(ctx, pos, features["atr"]) == live, pos


def test_vectorised_exit_equals_the_simulator_for_call_and_mirrored_put(ctx):
    sim = Simulator()
    for d in ctx.days[12:40]:
        start, end = ctx.day_positions[d]
        entry_pos = start + 3
        entry = float(ctx.candles.open.iloc[entry_pos])
        atr = float(ctx.feats.atr.iloc[entry_pos - 1])
        frame = ctx.candles.iloc[entry_pos:end]
        price, reason, when = sim.exit_price(frame, entry - atr, entry + 1.5 * atr)
        assert sr._exit(ctx, entry_pos, end, "CALL", entry - atr, entry + 1.5 * atr) == (price, reason, when)
        mirrored = pd.DataFrame({"high": -frame.low, "low": -frame.high, "close": -frame.close}, index=frame.index)
        m_price, m_reason, m_when = sim.exit_price(mirrored, -(entry + atr), -(entry - 1.5 * atr))
        got = sr._exit(ctx, entry_pos, end, "PUT", entry + atr, entry - 1.5 * atr)
        assert (got[0], got[1], got[2]) == (-m_price, m_reason, m_when)


# --- no look-ahead ---


def test_entries_are_strictly_after_their_trigger_and_one_trade_per_day(ctx):
    for sid in sr.STRATEGY_IDS:
        params = sr.CANONICAL_DETECTOR_PARAMS.get(sid, {})
        trades = sr.simulate_trades(ctx, sid, sr.find_triggers(ctx, sid, params), 1.5)
        assert len({t["date"] for t in trades}) == len(trades)
        assert all(t["trigger_time"] < t["entry_time"] <= t["exit_time"] for t in trades)
        assert all(t["entry_time"][:10] == t["date"] == t["exit_time"][:10] for t in trades)


def test_future_bars_never_change_past_triggers_features_or_regimes(small):
    truncated = fixture_snapshot(small.candles.iloc[: len(small.candles) // 2], "truncated")
    full_ctx, cut_ctx = sr._Context(small), sr._Context(truncated)
    last = len(truncated.candles) - 1
    for pos in range(0, last, 37):
        assert cut_ctx.features(pos) == pytest.approx(full_ctx.features(pos))
        assert cut_ctx.regime(pos) == full_ctx.regime(pos)
    for sid in sr.STRATEGY_IDS:
        params = sr.CANONICAL_DETECTOR_PARAMS.get(sid, {})
        cut = sr.find_triggers(cut_ctx, sid, params)
        full = [t for t in sr.find_triggers(full_ctx, sid, params) if t["pos"] < last - 1]
        assert [t["trigger_time"] for t in cut if t["pos"] < last - 1] == [t["trigger_time"] for t in full]


def test_early_bars_are_unclassified_and_never_reassigned(ctx):
    assert ctx.regime(0) == sr.UNCLASSIFIED and ctx.regime(28) == sr.UNCLASSIFIED
    assert ctx.regime(200) in sr.PRODUCED_REGIMES


# --- walk-forward / holdout / warm-up ---


def test_walk_forward_windows_are_chronological_and_non_overlapping():
    days = [f"d{i:03d}" for i in range(100)]
    rolling = sr.walk_forward_windows(days, train=20, test=10, step=10)
    assert len(rolling) == 8
    assert rb.check_window_separation(rolling)["status"] == rb.PASS
    anchored = sr.walk_forward_windows(days, anchored=True, train=20, test=10, step=10)
    assert all(w["train_days"][0] == "d000" for w in anchored)
    assert rb.check_window_separation(anchored)["status"] == rb.PASS


def test_warmup_and_holdout_are_respected(report, small):
    days = [str(d) for d in small.days]
    holdout = report["strategies"][0]["holdout"]
    assert (holdout["first"], holdout["last"], holdout["days"]) == (days[-20], days[-1], 20)
    for s in report["strategies"]:
        for w in s["walk_forward"]["windows"]:
            assert w["train_start"] >= days[sr.WARMUP_DAYS] and w["test_end"] < holdout["first"]
        assert s["checks"]["holdout_separation"]["status"] == rb.PASS


def test_holdout_selection_never_uses_holdout_days(small):
    """Make the holdout favour lookback=6 extremely; selection must not see it."""
    frame = small.candles.copy()
    base = sr.run_strategy_research(small, ("TREND_CONTINUATION",), live_gate=False, window_config=WINDOWS)
    holdout_first = pd.Timestamp(base["strategies"][0]["holdout"]["first"]).date()
    mask = frame.index.date >= holdout_first
    frame.loc[mask, ["open", "high", "low", "close"]] *= 1.5  # wildly different holdout prices
    changed = sr.run_strategy_research(fixture_snapshot(frame, "holdout-shift"), ("TREND_CONTINUATION",),
                                       live_gate=False, window_config=WINDOWS)
    assert (changed["strategies"][0]["holdout"]["selected_params"]
            == base["strategies"][0]["holdout"]["selected_params"])
    assert changed["strategies"][0]["walk_forward"]["windows"] == base["strategies"][0]["walk_forward"]["windows"]


# --- costs, statistics, regimes ---


def test_cost_scenarios_are_assumed_and_monotonically_harsher(small):
    ctx = sr._Context(small)
    trades = sr.simulate_trades(ctx, "VWAP_BREAKOUT", sr.find_triggers(ctx, "VWAP_BREAKOUT", {}), 1.5)
    means = [sr._mean_net(trades, n) for n in sr.COST_SCENARIOS]
    assert means == sorted(means, reverse=True)
    gross = sum(t["gross_points"] for t in trades) / len(trades)
    assert gross > means[0]
    described = sr.describe_costs()
    assert all(described[n]["label"] == "ASSUMED" for n in sr.COST_SCENARIOS)
    assert Simulator().cost_rate == 0.0005 and Simulator().slippage_ticks == 1  # defaults untouched


def test_small_samples_show_counts_and_insufficient_data_never_a_rate(report):
    for s in report["strategies"]:
        assert s["classification"]["classification"] in (rb.INSUFFICIENT_DATA, rb.RESEARCH_ONLY)
        oos = s["out_of_sample"]
        if not oos["sufficient_for_rates"]:
            assert oos["gross_mean_points"] is None
            assert all(oos[n]["status"] == rb.INSUFFICIENT_DATA and "mean_points" not in oos[n]
                       for n in sr.COST_SCENARIOS)
        for row in s["regimes"]["by_regime"].values():
            if row.get("trade_days", 0) < rb.MIN_DAYS_FOR_ANY_RATE and "BASE_CASE" in row:
                assert "mean_points" not in row["BASE_CASE"]


def test_unsupported_regime_views_are_labelled_not_invented(report):
    regimes = report["strategies"][0]["regimes"]
    assert set(regimes["unsupported"]) == {"RANGE", "LOW_VOLATILITY", "REGIME_TRANSITIONS", "LOW_REGIME_CONFIDENCE"}
    assert set(regimes["by_regime"]) == {*sr.PRODUCED_REGIMES, sr.UNCLASSIFIED}


# --- reproducibility, provenance, banners ---


def test_identical_inputs_give_byte_identical_reports(small, report):
    again = sr.run_strategy_research(fixture_snapshot(small.candles.copy(), "small"), live_gate=False,
                                     window_config=WINDOWS)
    assert again["report_id"] == report["report_id"]
    assert json.dumps(again, sort_keys=True, default=str) == json.dumps(report, sort_keys=True, default=str)


def test_report_carries_provenance_banner_and_trials(report, small):
    assert report["underlying_proxy"] is True and "not option P&L" in report["underlying_proxy_note"]
    assert report["evidence_class"] == TEST_FIXTURE_EVIDENCE
    assert report["data"]["snapshot_id"] == small.snapshot_id
    assert report["trials_evaluated"] == sum(s["trials_evaluated"] for s in report["strategies"]) > 0
    assert "inflates apparent performance" in report["trials_note"]


def test_csv_snapshot_is_streamed_read_only_and_content_hashed(tmp_path):
    frame = make_candles(30, 20, seed=5)
    path = tmp_path / "candles.csv"
    frame.to_csv(path)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    snap = sr.load_csv_snapshot(path)
    again = sr.load_csv_snapshot(path)
    narrowed = sr.load_csv_snapshot(path, start=frame.index[0].date() + timedelta(days=7))
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert snap.snapshot_id == again.snapshot_id != narrowed.snapshot_id
    assert snap.evidence_class == HISTORICAL_ARCHIVE_EVIDENCE and snap.rows == len(frame)


def test_run_caps_and_unknown_inputs_are_refused(small):
    with pytest.raises(ValueError):
        sr.run_strategy_research(small, ("NOT_A_SETUP",), live_gate=False)
    with pytest.raises(ValueError):
        sr.run_strategy_research(small, sr.STRATEGY_IDS + ("TREND_CONTINUATION",), live_gate=False)
    with pytest.raises(ValueError):
        sr.run_strategy_research(small, ("VWAP_BREAKOUT",), detector_overrides={"VWAP_BREAKOUT": {"x": 1}},
                                 live_gate=False)
    with pytest.raises(ValueError):
        fixture_snapshot(make_candles(sr.MAX_DAYS_PER_RUN + 1, 2, seed=1), "too-big")


def test_live_gate_reports_the_unchanged_threshold(small):
    rep = sr.run_strategy_research(small, ("OPENING_RANGE_BREAKOUT",), sensitivity=False, window_config=WINDOWS)
    gate = rep["strategies"][0]["live_confidence_gate"]
    assert gate["evaluated"] and gate["threshold"] == Settings().signal_threshold == 75.0
    assert gate["threshold_changed"] is False and gate["triggers"] >= gate["live_candidate_formed"]
    assert gate["passed_threshold"] <= gate["live_candidate_formed"]


# --- CLI ---


def _args(**kw):
    defaults = {"data": None, "start": None, "end": None, "strategy": ["VWAP_BREAKOUT"], "param": None,
                "anchored": False, "no_sensitivity": True, "no_live_gate": True, "ai": False, "record": False,
                "output": None}
    return argparse.Namespace(**{**defaults, **kw})


def test_cli_is_read_only_by_default_and_refuses_to_overwrite(tmp_path):
    path = tmp_path / "candles.csv"
    make_candles(40, 20, seed=9).to_csv(path)
    settings = Settings(database_path=tmp_path / "absent.db")
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    result = main.run_strategy_research_command(settings, _args(data=str(path)))
    assert result["recorded"] == {"enabled": False}
    assert not (tmp_path / "absent.db").exists()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    summary = main.strategy_research_summary(result)
    assert summary["underlying_proxy"] is True and summary["evidence_class"] == HISTORICAL_ARCHIVE_EVIDENCE
    out = tmp_path / "out" / "report.json"
    main.run_strategy_research_command(settings, _args(data=str(path), output=str(out)))
    assert json.loads(out.read_text(encoding="utf-8"))["report"]["underlying_proxy"] is True
    with pytest.raises(SystemExit):
        main.run_strategy_research_command(settings, _args(data=str(path), output=str(out)))


def test_cli_record_is_append_only_and_a_second_look_burns_the_holdout(tmp_path):
    path = tmp_path / "candles.csv"
    make_candles(60, 20, seed=9).to_csv(path)
    settings = Settings(database_path=tmp_path / "research.db")
    first = main.run_strategy_research_command(settings, _args(data=str(path), record=True))
    second = main.run_strategy_research_command(settings, _args(data=str(path), record=True))
    assert first["report"]["strategies"][0]["holdout"]["burned"] is False
    assert second["report"]["strategies"][0]["holdout"]["burned"] is True
    assert second["report"]["report_id"] != first["report"]["report_id"]
    memory = MemoryStore(settings.database_path)
    assert len(memory.recent(memory_type=sr.REPORT_MEMORY_TYPE, limit=10)) == 2
    types = {r["memory_type"] for r in memory.recent(limit=1000)}
    assert types == {sr.REPORT_MEMORY_TYPE, sr.HOLDOUT_ACCESS_MEMORY_TYPE}


def test_cli_human_params_are_parsed_and_validated():
    assert main._parse_research_params(["TREND_CONTINUATION:lookback=12"]) == {"TREND_CONTINUATION": {"lookback": 12}}
    with pytest.raises(ValueError):
        main._parse_research_params(["TREND_CONTINUATION-lookback"])


def test_fixture_class_snapshot_from_paths_is_labelled(tmp_path):
    snap = fixture_snapshot(make_candles(15, 10, seed=2))
    assert snap.evidence_class == TEST_FIXTURE_EVIDENCE
    unknown = sr.snapshot_from_frame(make_candles(15, 10, seed=2), "MADE_UP", "x")
    assert unknown.evidence_class == "INSUFFICIENT_EVIDENCE"


# --- Phase 2 Piece 21: sealed forward holdout + burned archive holdout ---


def test_burned_holdout_days_can_never_be_used_for_training_or_selection():
    pre = ["2026-08-05", "2026-08-06", "2026-08-07", "2026-08-10"]  # 08-10 is a burned day
    with pytest.raises(sr.SealedPeriodError, match="burned holdout"):
        sr.check_research_periods(pre, ["2026-08-11"], None)


def test_a_holdout_overlapping_the_burned_period_is_reported_burned_not_hidden():
    pre = ["2026-08-05", "2026-08-06", "2026-08-07"]
    overlaps = sr.check_research_periods(pre, ["2026-08-10", "2026-08-11"], None)
    assert overlaps and overlaps[0]["holdout_days_overlapping"] == 2


def test_the_sealed_forward_holdout_refuses_any_research_on_or_after_its_start():
    with pytest.raises(sr.SealedPeriodError, match="sealed forward holdout"):
        sr.check_research_periods(["2027-01-04"], [], "2027-01-04")
    assert sr.check_research_periods(["2027-01-01"], ["2027-01-02"], "2027-01-04") == []


def test_burned_period_matches_the_recorded_piece_18_holdout_dates():
    assert sr.BURNED_HOLDOUT_PERIODS[0][:2] == ("2026-08-10", "2026-09-04")


def test_the_guard_runs_inside_every_research_run(small, monkeypatch):
    days = [str(d) for d in sr._Context(small).days]
    with pytest.raises(sr.SealedPeriodError):
        sr.run_strategy_research(small, ("TREND_CONTINUATION",), live_gate=False, sensitivity=False,
                                 window_config=WINDOWS, sealed_from=days[-5])
    monkeypatch.setattr(sr, "BURNED_HOLDOUT_PERIODS", ((days[-3], days[-1], "fixture burned"),))
    report = sr.run_strategy_research(small, ("TREND_CONTINUATION",), live_gate=False, sensitivity=False,
                                      window_config=WINDOWS)
    assert report["strategies"][0]["holdout"]["burned"] is True
    assert report["methodology"]["burned_holdout_overlap"][0]["reason"] == "fixture burned"
