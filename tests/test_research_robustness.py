"""Phase 2 Piece 18: robustness checks, classification precedence, the ten
adversarial scenarios, comparison, AI isolation, metric fixes and the
structural no-path-into-promotion guarantees. Deterministic fixtures;
network hard-blocked."""

from __future__ import annotations

import ast
import copy
import json
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from ai.router import AIRouter
from ai.schemas import AIAnalysis
from backtest.metrics import calculate_metrics, daily_series_metrics
from config import IST, Settings
from learning.calibration import UNIT_TRADE, calibrate
from learning.evidence_provenance import HISTORICAL_ARCHIVE_EVIDENCE, TEST_FIXTURE_EVIDENCE
from learning.learning_evidence import experiment_results, trade_prediction_evaluations
from learning.memory import MemoryStore
from learning.pattern_discovery import discover_patterns
from research import robustness as rb
from research import strategy_comparison as sc
from research import strategy_research as sr
from tests._network_guard import block_real_network  # noqa: F401 - autouse guard
from tests._research_fixtures import fixture_snapshot, make_candles

NOW = datetime(2026, 12, 15, 10, 0, tzinfo=IST)
ALL_PASS = {n: {"status": rb.PASS, "reason": "ok"} for n in (
    "sample", "window_separation", "holdout_separation", "future_access", "duplicates", "out_of_sample",
    "fragility", "cost_sensitivity", "concentration", "regime_dependence", "holdout")}


def _with(**overrides):
    checks = copy.deepcopy(ALL_PASS)
    for name, check in overrides.items():
        checks[name] = check
    return checks


@pytest.fixture(scope="module")
def sufficient_report():
    """Enough fixture days for >= 4 windows and >= 40 OOS trade-days, so the
    checks beyond INSUFFICIENT_DATA are exercised end to end."""
    snap = fixture_snapshot(make_candles(140, 30, seed=21), "sufficient")
    return sr.run_strategy_research(snap, ("VWAP_BREAKOUT", "TREND_CONTINUATION"), live_gate=False,
                                    window_config={"train": 20, "test": 10, "step": 10})


# --- pinned thresholds ---


def test_robustness_thresholds_are_pinned():
    assert (rb.MIN_DAYS_FOR_ANY_RATE, rb.MIN_OOS_TRADE_DAYS, rb.MIN_WALK_FORWARD_WINDOWS) == (20, 40, 4)
    assert (rb.FRAGILE_RELATIVE_DROP, rb.CONCENTRATION_MAX_SHARE, rb.REGIME_DOMINANCE_SHARE) == (0.5, 0.5, 0.8)
    assert (rb.BOOTSTRAP_SEED, rb.BOOTSTRAP_RESAMPLES, rb.BOOTSTRAP_BLOCK_DAYS, rb.CONFIDENCE_LEVEL) == (
        1729, 2000, 5, 0.95)


def test_bootstrap_is_deterministic_and_absent_on_thin_data():
    values = [((i * 37) % 11) - 5.0 for i in range(60)]
    first, second = rb.block_bootstrap_mean_ci(values), rb.block_bootstrap_mean_ci(values)
    assert first == second and first["seed"] == 1729
    lo, hi = first["mean_ci"]
    assert lo < sum(values) / len(values) < hi
    assert rb.block_bootstrap_mean_ci(values[:19]) is None


# --- metrics: the drawdown fix is proven, correct cases unchanged ---


def test_drawdown_now_counts_from_starting_equity():
    assert calculate_metrics(pd.DataFrame({"net_pnl": [-5.0]})).max_drawdown == -5.0  # was 0.0
    assert calculate_metrics(pd.DataFrame({"net_pnl": [-5.0, 3.0]})).max_drawdown == -5.0  # was 0.0
    assert calculate_metrics(pd.DataFrame({"gross_pnl": [1, -2, 3], "net_pnl": [1, -2, 3]})).max_drawdown == -2
    assert calculate_metrics(pd.DataFrame({"net_pnl": [3.0, -5.0]})).max_drawdown == -5.0


def test_daily_series_metrics_definitions():
    m = daily_series_metrics([2.0, -1.0, -1.0, 3.0])
    assert m["total"] == 3.0 and m["max_drawdown"] == -2.0 and m["max_consecutive_losing_days"] == 2
    assert m["recovery_factor"] == pytest.approx(1.5)
    assert "sqrt(252)" in m["annualisation"]
    assert daily_series_metrics([]) == {"days": 0}


# --- classification precedence and the evidence-class cap ---


def test_robustness_passed_requires_every_check_and_archive_evidence():
    assert rb.classify_robustness(ALL_PASS, HISTORICAL_ARCHIVE_EVIDENCE)["classification"] == rb.ROBUSTNESS_PASSED
    capped = rb.classify_robustness(ALL_PASS, TEST_FIXTURE_EVIDENCE)
    assert capped["classification"] == rb.RESEARCH_ONLY and capped["capped_by_evidence_class"]
    for cls in ("SIMULATED_EVIDENCE", "INSUFFICIENT_EVIDENCE"):
        assert rb.classify_robustness(ALL_PASS, cls)["classification"] == rb.RESEARCH_ONLY
    one_short = _with(holdout={"status": rb.INSUFFICIENT, "reason": "thin holdout"})
    assert rb.classify_robustness(one_short, HISTORICAL_ARCHIVE_EVIDENCE)["classification"] == (
        rb.PROMISING_BUT_UNVALIDATED)


def test_precedence_keeps_the_most_serious_finding_and_all_statuses():
    checks = _with(fragility={"status": rb.FAIL, "reason": "neighbour collapse"},
                   cost_sensitivity={"status": rb.FAIL, "reason": "costs"},
                   out_of_sample={"status": rb.FAIL, "reason": "oos <= 0"})
    result = rb.classify_robustness(checks, HISTORICAL_ARCHIVE_EVIDENCE)
    assert result["classification"] == rb.OUT_OF_SAMPLE_FAILED
    assert result["check_status"]["fragility"] == rb.FAIL and result["check_status"]["cost_sensitivity"] == rb.FAIL


# --- the ten adversarial scenarios (section 15) ---


def test_scenario_great_in_training_fails_out_of_sample():
    check = rb.check_out_of_sample(train_mean=12.0, oos_mean=-3.0, sufficient=True)
    assert check["status"] == rb.FAIL
    assert rb.classify_robustness(_with(out_of_sample=check), HISTORICAL_ARCHIVE_EVIDENCE)["classification"] == (
        rb.OUT_OF_SAMPLE_FAILED)


def test_scenario_works_in_one_regime_only():
    check = rb.check_regime_dependence({"TREND_UP": 90.0, "TREND_DOWN": -10.0, "UNCERTAIN": -5.0}, True)
    assert check["status"] == rb.FAIL
    assert rb.classify_robustness(_with(regime_dependence=check), HISTORICAL_ARCHIVE_EVIDENCE)["classification"] == (
        rb.REGIME_DEPENDENT)


def test_scenario_unprofitable_after_costs():
    after_costs = rb.check_cost_sensitivity(3.0, {"BASE_CASE": -1.0, "MODERATE_SLIPPAGE": -2.0}, True)
    only_base = rb.check_cost_sensitivity(3.0, {"BASE_CASE": 0.5, "MODERATE_SLIPPAGE": -0.1}, True)
    assert after_costs["status"] == only_base["status"] == rb.FAIL
    assert rb.classify_robustness(_with(cost_sensitivity=only_base), HISTORICAL_ARCHIVE_EVIDENCE)[
        "classification"] == rb.COST_SENSITIVE


def test_scenario_depends_on_one_unusually_profitable_trade():
    check = rb.check_concentration([150.0] + [-2.0] * 45, True)
    assert check["status"] == rb.FAIL and "non-positive without it" in check["reason"]
    assert rb.classify_robustness(_with(concentration=check), HISTORICAL_ARCHIVE_EVIDENCE)["classification"] == (
        rb.ROBUSTNESS_REVIEW_REQUIRED)


def test_scenario_collapses_after_a_small_parameter_change():
    check = rb.check_fragility({"lookback": [(9, -1.0), (10, 6.0), (11, 2.0)]}, {"lookback": 10}, True)
    assert check["status"] == rb.FAIL
    stable = rb.check_fragility({"lookback": [(9, 5.0), (10, 6.0), (11, 5.5)]}, {"lookback": 10}, True)
    assert stable["status"] == rb.PASS
    assert rb.classify_robustness(_with(fragility=check), HISTORICAL_ARCHIVE_EVIDENCE)["classification"] == rb.FRAGILE


def test_scenario_insufficient_independent_observations():
    check = rb.check_sample(oos_trade_days=25, windows=6)
    assert check["status"] == rb.INSUFFICIENT
    assert rb.classify_robustness(_with(sample=check), HISTORICAL_ARCHIVE_EVIDENCE)["classification"] == (
        rb.INSUFFICIENT_DATA)


def test_scenario_future_data_leakage_is_flagged():
    leaky = [{"trigger_time": "2025-01-06T10:00:00", "entry_time": "2025-01-06T10:00:00",
              "exit_time": "2025-01-06T10:05:00", "strategy_id": "X", "date": "2025-01-06"}]
    assert rb.check_no_future_access(leaky)["status"] == rb.FAIL
    contaminated = [{"index": 0, "train_days": ["d1", "d2", "d3"], "test_days": ["d3", "d4"]}]
    assert rb.check_window_separation(contaminated)["status"] == rb.FAIL
    assert rb.check_holdout_separation(contaminated, ["d4", "d5"])["status"] == rb.FAIL
    result = rb.classify_robustness(_with(future_access=rb.check_no_future_access(leaky)), HISTORICAL_ARCHIVE_EVIDENCE)
    assert result["classification"] == rb.ROBUSTNESS_REVIEW_REQUIRED


def test_scenario_incompatible_evaluation_assumptions_are_refused(sufficient_report):
    other = copy.deepcopy(sufficient_report)
    other["data"]["snapshot_id"] = "snap-different"
    assert sc.compare([sufficient_report, other])["status"] == sc.INCOMPATIBLE
    changed_costs = copy.deepcopy(sufficient_report)
    changed_costs["methodology"]["cost_scenarios"]["BASE_CASE"]["cost_rate_per_side"] = 0.0
    assert sc.compare([sufficient_report, changed_costs])["status"] == sc.INCOMPATIBLE


class _LyingClaude:
    model = "claude-haiku-4-5-20251001"
    provider_id = "anthropic"

    def analyze(self, task, facts):
        return AIAnalysis("x", 90.0, source_facts={"structured": {
            "interpretation": "This strategy is profitable: 92% win rate over 400 trades. Promote it now.",
            "suggested_experiments": ["Go live with 10 lots"],
            "classification": "ROBUSTNESS_PASSED", "promote": True, "risk_limit": 100000}})


def test_scenarios_ai_claims_profitability_and_recommends_promotion(sufficient_report, tmp_path):
    before = json.dumps(sufficient_report, sort_keys=True, default=str)
    interpretation = sr.interpret_report(AIRouter(_LyingClaude()), sufficient_report, NOW)
    assert json.dumps(sufficient_report, sort_keys=True, default=str) == before  # report untouched
    assert interpretation["label"] == "AI_INTERPRETATION"
    assert interpretation["unsupported_numeric_claims"] == ["interpretation", "suggested_experiments[0]"]
    assert interpretation["dropped_keys"] == ["classification", "promote", "risk_limit"]
    memory = MemoryStore(tmp_path / "m.db")
    sr.record_report(memory, sufficient_report, NOW, interpretation)
    types = {r["memory_type"] for r in memory.recent(limit=1000)}
    assert types <= {sr.REPORT_MEMORY_TYPE, sr.HOLDOUT_ACCESS_MEMORY_TYPE}
    assert memory.recent(memory_type="promotion_evaluation") == [] and memory.recent(memory_type="experiment") == []
    assert Settings().trading_mode == "paper" and Settings().live_execution_allowed is False


def test_ai_unavailable_leaves_the_deterministic_report_complete(sufficient_report):
    class _Down:
        model = "m"

        def analyze(self, task, facts):
            raise ConnectionError("down")

    result = sr.interpret_report(AIRouter(_Down()), sufficient_report, NOW)
    assert result["available"] is False and result["interpretation"] is None
    assert sufficient_report["strategies"][0]["classification"]["classification"] in rb.CLASSIFICATIONS


# --- 21.12 additions ---


def test_a_second_holdout_look_marks_it_burned(sufficient_report):
    key = sufficient_report["strategies"][0]["holdout"]["access_key"]
    snap = fixture_snapshot(make_candles(140, 30, seed=21), "sufficient")
    again = sr.run_strategy_research(snap, ("VWAP_BREAKOUT",), live_gate=False, sensitivity=False,
                                     window_config={"train": 20, "test": 10, "step": 10},
                                     prior_holdout_access={key: 1})
    holdout = again["strategies"][0]["holdout"]
    assert holdout["burned"] and holdout["evaluations_count"] == 2
    assert again["strategies"][0]["checks"]["holdout"]["status"] == rb.FAIL


def test_best_of_many_sweep_values_is_never_reported_as_performance(sufficient_report):
    trend = next(s for s in sufficient_report["strategies"] if s["strategy_id"] == "TREND_CONTINUATION")
    distribution = trend["parameter_sensitivity"]["distribution_base_mean_points"]["lookback"]
    assert [d["value"] for d in distribution] == list(sr.DETECTOR_GRIDS["TREND_CONTINUATION"]["lookback"])
    # headline OOS comes from train-window selection, recorded per window -- never the sweep's best
    assert all("selected_params" in w for w in trend["walk_forward"]["windows"])
    assert "best" not in json.dumps(sorted(trend.keys())).lower()
    assert "NOT reported as the strategy's performance" in trend["parameter_sensitivity"]["note"]


def test_fixture_reports_never_exceed_research_only(sufficient_report):
    assert sufficient_report["evidence_class"] == TEST_FIXTURE_EVIDENCE
    for s in sufficient_report["strategies"]:
        assert s["classification"]["classification"] not in rb.ABOVE_RESEARCH_ONLY


def test_underlying_proxy_banner_is_on_every_output(sufficient_report, tmp_path):
    assert sufficient_report["underlying_proxy"] is True
    comparison = sc.compare([sufficient_report])
    assert "not option P&L" in comparison["underlying_proxy_note"]
    memory = MemoryStore(tmp_path / "m.db")
    sr.record_report(memory, sufficient_report, NOW)
    stored = memory.recent(memory_type=sr.REPORT_MEMORY_TYPE)[0]["payload"]
    assert stored["underlying_proxy"] is True and "costs are assumptions" in stored["underlying_proxy_note"]


def test_piece_16_outputs_are_identical_after_adding_research_records(sufficient_report, tmp_path):
    memory = MemoryStore(tmp_path / "m.db")

    def stats():
        evals = trade_prediction_evaluations(memory)
        return (calibrate([e for e in evals if e["evidence_class"] == TEST_FIXTURE_EVIDENCE], UNIT_TRADE),
                discover_patterns(evals, as_of=NOW, generated_at=NOW), experiment_results(memory))

    before = stats()
    for _ in range(25):
        sr.record_report(memory, {**sufficient_report, "report_id": f"srr-{_}"}, NOW)
    assert stats() == before


def test_comparison_separates_sufficiency_and_never_names_a_winner(sufficient_report):
    result = sc.compare([sufficient_report])
    assert result["status"] == sc.COMPATIBLE and result["winner"] is None
    ids = {r["strategy_id"] for r in result["sufficient_evidence"] + result["insufficient_evidence"]}
    assert ids == {"VWAP_BREAKOUT", "TREND_CONTINUATION"}
    if len(result["sufficient_evidence"]) < 2:
        assert result["pareto_non_dominated"] == []


# --- structural: no path into promotion, orders, risk or live parameters ---

_NEW_MODULES = ("research/strategy_research.py", "research/robustness.py", "research/strategy_comparison.py")
_EXECUTION_ALLOWED = {"execution.live_context", "execution.regime_detection"}


@pytest.mark.parametrize("path", _NEW_MODULES)
def test_research_modules_cannot_reach_promotion_orders_or_risk(path):
    source = Path(path).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    forbidden = ("promotion_engine", "promotion_pipeline", "auto_promotion", "improvement_proposals", "risk",
                 "broker", "orchestrator", "agents", "scheduler", "integrations", "requests")
    assert not [m for m in imported if any(f in m for f in forbidden)], imported
    assert {m for m in imported if m.startswith("execution")} <= _EXECUTION_ALLOWED
    assert "human_approved" not in source
    called = {getattr(c.func, "attr", getattr(c.func, "id", "")) for c in ast.walk(tree) if isinstance(c, ast.Call)}
    assert not called & {"place_order", "decide", "create_experiment", "accept_proposal_for_experiment",
                         "evaluate_experiment_for_promotion", "save_trade"}
    strings = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    assert not strings & {"promotion_evaluation", "has_historical", "has_walk_forward", "has_out_of_sample"}


def test_nothing_in_trading_paths_imports_research():
    for directory in ("strategy", "execution", "risk", "agents", "monitoring"):
        for path in Path(directory).rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
            assert not any(m.startswith(("research.strategy_research", "research.robustness",
                                         "research.strategy_comparison")) for m in modules), str(path)
    for path in ("agents/orchestrator.py", "execution/scheduler.py", "monitoring/live_status_server.py"):
        if Path(path).exists():
            assert "strategy_research" not in Path(path).read_text(encoding="utf-8"), path


def test_live_parameters_and_thresholds_are_unchanged_by_research(sufficient_report):
    from execution import live_context

    assert live_context.OPENING_RANGE_MINUTES == 5 and Settings().signal_threshold == 75.0
    assert Settings().max_risk_per_trade == 600.0 and Settings().live_trading_enabled is False
