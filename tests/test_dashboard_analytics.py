"""Phase 2 Piece 19: the read-only analytics slow tier (backend + API).

FIXTURE data only, tmp databases only, network hard-blocked (the real
dashboard server is reached on loopback only). Proves: exact honest empty
states, evidence-class provenance, query whitelisting and bounds, secret
redaction, read-only DB access, separation from the fast tier and the
health gate, and that no dashboard path reaches execution, risk,
promotion, AI providers or the research/learning/review runners.
"""

from __future__ import annotations

import ast
import hashlib
import json
import sqlite3
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

import monitoring.dashboard_analytics as da
from config import Settings
from learning.evidence_provenance import (
    HISTORICAL_ARCHIVE_EVIDENCE,
    INSUFFICIENT_EVIDENCE,
    REAL_PRODUCTION_EVIDENCE,
    TEST_FIXTURE_EVIDENCE,
)
from learning.memory import MemoryStore
from tests._dashboard_fixtures import (
    DAY1,
    DAY2,
    FAKE_ANTHROPIC_KEY,
    FAKE_KITE_SECRET,
    FAKE_TELEGRAM_TOKEN,
    MALICIOUS,
    NOW,
    append_memory,
    dashboard_settings,
    fetch,
    fixture_gate,
    fixture_world,
    record_fixture_research,
    seed_canonical_trade,
    seed_closed_trade,
    seed_event,
    serve,
)
from tests._network_guard import block_real_network  # noqa: F401 - autouse guard

REPO = Path(__file__).resolve().parent.parent


def _ctx(settings: Settings, **kw) -> da.AnalyticsContext:
    base = {"settings": settings, "now": NOW, "health_view": None, "positions_provider": list,
            "market_session": "MARKET CLOSED", "secrets": da.configured_secrets(settings)}
    base.update(kw)
    return da.AnalyticsContext(**base)


def _panel(settings: Settings, panel: str, params: dict | None = None, **kw) -> dict:
    return da.build_panel(panel, _ctx(settings, **kw), params or {})


def _texts(panel_out: dict) -> str:
    return json.dumps(panel_out, ensure_ascii=False)


def _kv(panel_out: dict, title_prefix: str) -> dict[str, str]:
    for block in panel_out["view"]["blocks"]:
        if block["type"] == "kv" and block["title"].startswith(title_prefix):
            return {i["label"]: i["value"] for i in block["items"]}
    raise AssertionError(f"no kv block {title_prefix!r}")


def _table(panel_out: dict, title_prefix: str) -> dict:
    for block in panel_out["view"]["blocks"]:
        if block["type"] == "table" and block["title"].startswith(title_prefix):
            return block
    raise AssertionError(f"no table {title_prefix!r}")


def _banners(panel_out: dict) -> list[str]:
    return [b["text"] for b in panel_out["view"]["banners"]]


# --- empty database: honest empty states, exact strings -------------------


def test_empty_database_shows_exact_honest_empty_states(tmp_path):
    settings = dashboard_settings(tmp_path)
    trading = _panel(settings, "trading")
    assert da.NO_CLOSED_TRADES in _banners(trading)
    assert _kv(trading, "Positions")["Closed-trade win rate"] == "NO CLOSED TRADES"
    assert _table(trading, "Closed trades (canonical")["empty"] == "NO CLOSED TRADES"
    assert trading["meta"]["status"] == "NO_DATA"

    research = _panel(settings, "research")
    assert research["meta"]["status"] == "NO_DATA"
    assert _banners(research) == ["NO_RESEARCH_DATA", "UNDERLYING INDEX PROXY — NOT OPTION P&L"]

    review = _panel(settings, "review")
    assert review["meta"]["status"] == "NO_DATA" and _banners(review) == ["NO_REVIEW_DATA"]

    learning = _panel(settings, "learning")
    assert learning["meta"]["status"] == "INSUFFICIENT_DATA"
    assert "INSUFFICIENT_DATA" in _banners(learning)
    kv = _kv(learning, "Learning evidence")
    assert kv["Distinct trading days with signals"] == "0 of 20 required"
    assert kv["Closed trades (REAL_PRODUCTION)"] == "0 of 20 required"

    for panel in da.PANELS:  # never a crash, never a fabricated number
        out = _panel(settings, panel)
        assert out["meta"]["status"] in {"OK", "NO_DATA", "INSUFFICIENT_DATA", "UNKNOWN"}


def test_zero_closed_trades_never_produces_a_win_rate_and_signals_are_never_trades(tmp_path):
    settings = fixture_world(tmp_path)
    out = _panel(settings, "trading")
    text = _texts(out)
    assert "NO CLOSED TRADES" in text
    assert "win rate" not in text.lower().replace("closed-trade win rate", "").replace("no win rate", "")
    signals = _table(out, "Signal history")
    assert "signals, not trades" in signals["title"]
    assert all(row[5] == "below threshold — no trade" for row in signals["rows"])
    lifecycle = {r[0]: r[1] for r in _table(out, "Lifecycle")["rows"]}
    assert lifecycle["Order filled / position opened (paper)"] == "0"
    assert lifecycle["Rejected by risk/validation (event)"] == "1"


def test_unavailable_is_never_rendered_as_zero(tmp_path):
    settings = fixture_world(tmp_path)
    command = _panel(settings, "command", positions_provider=None)
    today = _kv(command, "Today")
    assert today["Open positions"].startswith("UNAVAILABLE")
    assert today["Realised P&L today (session state)"].startswith("UNAVAILABLE")
    risk = _panel(settings, "risk")
    assert _kv(risk, "Today")["Trades used"] == "UNAVAILABLE"
    assert _kv(risk, "Broker & gate")["System Health Gate"].startswith("UNKNOWN")
    assert da._fmt(None) == "UNAVAILABLE" and da._fmt(0) == "0"


def test_closed_trades_come_from_canonical_outcome_records_not_the_dead_trades_table(tmp_path):
    settings = fixture_world(tmp_path)
    seed_closed_trade(settings, pnl_points=10.0)  # legacy `trades` table row only -- never written live
    out = _panel(settings, "trading")
    assert da.NO_CLOSED_TRADES in _banners(out)
    payload = seed_canonical_trade(settings)
    out = _panel(settings, "trading")
    assert da.NO_CLOSED_TRADES not in _banners(out)
    row = _table(out, "Closed trades (canonical")["rows"][0]
    assert row[3:7] == ["100.05", "109.95", "75", f"{payload['realized_pnl']:+,.2f}"]
    assert row[7] == "7.50" and row[9] == "TEST_FIXTURE"
    kv = _kv(out, "Positions")
    assert kv["Closed trades — TEST_FIXTURE"] == "1"
    assert kv["Realised net P&L — TEST_FIXTURE"] == f"{payload['realized_pnl']:+,.2f}"
    assert kv["Closed-trade win rate"] == "not shown — see learning panel"


# --- provenance -------------------------------------------------------------


def test_unstamped_records_are_insufficient_evidence_never_production(tmp_path):
    settings = fixture_world(tmp_path)
    out = _panel(settings, "trading")
    assert out["meta"]["evidence_class"] == INSUFFICIENT_EVIDENCE
    assert "PROVENANCE MISSING" in out["meta"]["evidence_label"]
    assert REAL_PRODUCTION_EVIDENCE not in out["meta"]["evidence_label"]
    append_memory(settings, "trade", {"pnl": 1.0})  # unstamped
    append_memory(settings, "trade", {"pnl": 2.0, "evidence_class": TEST_FIXTURE_EVIDENCE})
    classes = _kv(_panel(settings, "trading"), "Positions")
    assert classes["Closed trades — TEST_FIXTURE"] == "1"
    assert classes["Closed trades — INSUFFICIENT_EVIDENCE — PROVENANCE MISSING"] == "1"
    assert "Closed trades — REAL_PRODUCTION (paper-executed on live data; not real money)" not in classes


def test_research_evidence_class_comes_from_the_record_stamp(tmp_path):
    settings = dashboard_settings(tmp_path)
    report = record_fixture_research(settings)
    out = _panel(settings, "research")
    assert out["meta"]["evidence_class"] == TEST_FIXTURE_EVIDENCE == report["evidence_class"]
    assert out["meta"]["source_id"] == report["report_id"]
    assert out["meta"]["snapshot_id"] == report["data"]["snapshot_id"]
    assert any("not historical archive research" in b for b in _banners(out))
    assert da.EVIDENCE_LABELS[HISTORICAL_ARCHIVE_EVIDENCE].startswith("HISTORICAL_RESEARCH")


# --- research panel -----------------------------------------------------------


def test_research_panel_shows_backend_classification_exactly_with_banner_and_assumed_costs(tmp_path):
    settings = dashboard_settings(tmp_path)
    report = record_fixture_research(settings)
    out = _panel(settings, "research")
    banners = _banners(out)
    assert banners[0] == "UNDERLYING INDEX PROXY — NOT OPTION P&L"
    assert any("ASSUMED" in b for b in banners)
    table = _table(out, "Robustness classification")
    expected = {s["strategy_id"]: s["classification"]["classification"] for s in report["strategies"]}
    assert {r[0]: r[2] for r in table["rows"]} == expected
    allowed = {"INSUFFICIENT_DATA", "RESEARCH_ONLY", "PROMISING_BUT_UNVALIDATED", "OUT_OF_SAMPLE_FAILED", "FRAGILE",
               "REGIME_DEPENDENT", "COST_SENSITIVE", "ROBUSTNESS_REVIEW_REQUIRED", "ROBUSTNESS_PASSED"}
    assert set(expected.values()) <= allowed
    for col in table["columns"]:
        if "net" in col or "drawdown" in col.lower():
            assert "ASSUMED" in col
    costs = _table(out, "Transaction-cost scenarios")
    assert "ASSUMED" in costs["title"] and {r[1] for r in costs["rows"]} == {"ASSUMED"}
    assert len(costs["rows"]) == 4
    assert out["meta"]["limitations"][0] == "UNDERLYING INDEX PROXY — NOT OPTION P&L"


def test_strategy_panel_keeps_registry_status_and_research_classification_separate(tmp_path):
    settings = fixture_world(tmp_path)
    record_fixture_research(settings)
    out = _panel(settings, "strategy")
    table = _table(out, "Registered strategies")
    rows = {r[0]: r for r in table["rows"]}
    assert len(rows) == 6
    orb = rows["OPENING_RANGE_BREAKOUT"]
    assert orb[5].startswith("INELIGIBLE")  # current regime TREND_DOWN, status DRAFT
    assert "DRAFT" in orb[6] and "TREND_DOWN: DRAFT" in orb[6]
    assert orb[7] in {"OUT_OF_SAMPLE_FAILED", "INSUFFICIENT_DATA", "FRAGILE", "COST_SENSITIVE", "REGIME_DEPENDENT",
                      "PROMISING_BUT_UNVALIDATED", "ROBUSTNESS_REVIEW_REQUIRED", "RESEARCH_ONLY"}
    assert rows["VWAP_REJECTION"][7] == "NO_RESEARCH_DATA"  # not in the fixture run
    assert "Research classification" in table["columns"][7] and "Promotion status" in table["columns"][6]


def test_strategy_status_matches_the_registry_functions_and_reports_unknown_beyond_the_bound(tmp_path, monkeypatch):
    from strategy.registry import derive_strategy_status

    settings = fixture_world(tmp_path)
    from tests._knowledge_fixtures import seed_promotion

    seed_promotion(MemoryStore(settings.database_path), DAY1, promote=False)
    out = _panel(settings, "strategy")
    row = {r[0]: r for r in _table(out, "Registered strategies")["rows"]}
    for sid in ("TREND_CONTINUATION", "OPENING_RANGE_BREAKOUT"):
        for regime in ("TREND_UP", "TREND_DOWN"):
            expected = derive_strategy_status(MemoryStore(settings.database_path), sid, regime, NOW)
            assert f"{regime}: {expected}" in row[sid][6]
    monkeypatch.setattr(da, "PROMOTION_SCAN_BOUND", 0)
    out = _panel(settings, "strategy")
    assert out["meta"]["status"] == "UNKNOWN"
    assert all(r[6].startswith("UNKNOWN") for r in _table(out, "Registered strategies")["rows"])


# --- regimes ---------------------------------------------------------------------


def test_regime_panel_uses_recorded_regimes_only_and_labels_unsupported(tmp_path):
    settings = fixture_world(tmp_path)
    out = _panel(settings, "regime")
    kv = _kv(out, "Detected regime")
    assert kv["Current regime"] == "TREND_DOWN"
    assert kv["Regime confidence"].startswith("NOT RECORDED")
    bars = next(b for b in out["view"]["blocks"] if b["type"] == "bars")
    assert {i["label"]: i["count"] for i in bars["items"]} == {"TREND_UP": 2, "TREND_DOWN": 1}
    compat = {r[0]: r[2] for r in _table(out, "Strategy compatibility")["rows"]}
    assert compat["RANGE"].startswith("UNSUPPORTED") and compat["LOW_VOLATILITY"].startswith("UNSUPPORTED")
    assert _table(out, "Recent regime changes")["rows"][0][1:] == ["TREND_UP", "TREND_DOWN"]

    (tmp_path / "empty").mkdir()
    empty = _panel(dashboard_settings(tmp_path / "empty"), "regime")
    assert empty["meta"]["status"] == "NO_DATA"
    assert _kv(empty, "Detected regime")["Current regime"] == "NO_DATA"


def test_regime_and_type_constants_are_pinned_to_their_authoritative_modules():
    from ai import disagreement_engine as de
    from learning import learning_analysis as la
    from learning import multi_model_review as mmr
    from learning.improvement_proposals import PROPOSAL_MEMORY_TYPE
    from learning.promotion_evidence_types import PROMOTION_EVALUATION_MEMORY_TYPE
    from research import strategy_research as sr

    assert da.PRODUCED_REGIMES == sr.PRODUCED_REGIMES
    assert set(da.UNSUPPORTED_REGIMES) <= set(sr.UNSUPPORTED_REGIME_VIEWS)
    assert (da.MT_RESEARCH_REPORT, da.MT_HOLDOUT_ACCESS) == (sr.REPORT_MEMORY_TYPE, sr.HOLDOUT_ACCESS_MEMORY_TYPE)
    assert da.MT_LEARNING_REPORT == la.ANALYSIS_REPORT_MEMORY_TYPE
    assert (da.MT_REVIEW_ASSESSMENT, da.MT_REVIEW_REPORT, da.MT_REVIEW_SUPERVISOR) == (
        mmr.ASSESSMENT_MEMORY_TYPE, mmr.DISAGREEMENT_MEMORY_TYPE, mmr.SUPERVISOR_MEMORY_TYPE)
    assert da.MT_PROPOSAL == PROPOSAL_MEMORY_TYPE and da.MT_PROMOTION_EVALUATION == PROMOTION_EVALUATION_MEMORY_TYPE
    assert (da.INDEPENDENT, da.ROLE_DIFFERENTIATED_SINGLE_MODEL_REVIEW, da.REVIEW_UNAVAILABLE) == (
        de.INDEPENDENT, de.ROLE_DIFFERENTIATED_SINGLE_MODEL_REVIEW, de.REVIEW_UNAVAILABLE)


# --- learning ----------------------------------------------------------------------


def test_learning_panel_reads_a_recorded_report_and_hides_rates_when_insufficient(tmp_path):
    from tests.test_multi_model_review import _proposal_world

    settings, _writer, _pid = _proposal_world(tmp_path)
    out = _panel(settings, "learning")
    assert out["meta"]["source_id"].startswith("lrep-")
    kv = _kv(out, "Learning evidence summary")
    assert kv["Distinct trading days evaluated"].endswith("of 20 required")
    bands = _table(out, "Confidence bands")
    assert "NOT probability calibration" in bands["title"]
    for row in bands["rows"]:
        if row[7] != "SUFFICIENT":
            assert row[8] == "INSUFFICIENT_DATA" and row[9] == "INSUFFICIENT_DATA"
    assert any("not option P&L" in b for b in _banners(out))
    proposals = _table(out, "Improvement proposals")
    assert proposals["rows"] and proposals["rows"][0][2] == "REVIEW_REQUIRED"


# --- multi-model review ----------------------------------------------------------------


def _recorded_review(tmp_path, answers=None, fail=None, **kw):
    from tests.test_multi_model_review import (
        REFUTES,
        SUPPORTS,
        RoleReviewer,
        _proposal_world,
        _review,
    )

    settings, writer, pid = _proposal_world(tmp_path)
    reviewer = RoleReviewer(answers or {"independent_reviewer": SUPPORTS, "adversarial_reviewer": REFUTES}, fail=fail)
    result = _review(writer, pid, reviewer, writer=writer, **kw)
    return settings, result


def test_single_model_review_is_labelled_not_independent_and_disagreement_is_shown(tmp_path):
    settings, result = _recorded_review(tmp_path)
    out = _panel(settings, "review")
    assert _banners(out)[0] == "SINGLE-MODEL REVIEW — NOT INDEPENDENT CORROBORATION"
    kv = _kv(out, "Review run")
    assert kv["Research run ID"] == result["run_id"]
    assert kv["Agreement classification"] == "MATERIAL_DISAGREEMENT"
    assert kv["Review mode"] == "ROLE_DIFFERENTIATED_SINGLE_MODEL_REVIEW"
    reviewers = _table(out, "Reviewers")
    assert {r[3] for r in reviewers["rows"]} == {"NON_INDEPENDENT_SAME_MODEL"}
    assert all("in 1000 / out 200" == r[7] for r in reviewers["rows"])
    assert out["data"]["non_independent"] is True


def test_failed_reviewer_shows_review_unavailable_and_nothing_invented(tmp_path):
    settings, _ = _recorded_review(tmp_path, fail={"independent_reviewer": TimeoutError("fixture timeout"),
                                                   "adversarial_reviewer": RuntimeError("fixture failure")})
    out = _panel(settings, "review")
    assert "REVIEW_UNAVAILABLE" in _banners(out)
    rows = _table(out, "Reviewers")["rows"]
    assert rows and all(r[5] == "REVIEW_UNAVAILABLE" and r[4].startswith("REVIEW_UNAVAILABLE") for r in rows)


# --- risk / health / command / history --------------------------------------------------


def test_risk_panel_reads_settings_and_recorded_reasons_without_editing(tmp_path):
    settings = fixture_world(tmp_path)
    out = _panel(settings, "risk")
    limits = _kv(out, "Configured limits")
    assert limits["Daily loss limit"] == f"{settings.max_daily_loss:,.2f}"
    assert limits["Max trades per day"] == str(settings.max_trades_per_day)
    assert limits["Live trading enabled"] == "NO — disabled"
    assert _table(out, "Rejected decisions")["rows"] == [["no candidate", "1"]]
    view_gate = _panel(settings, "risk", health_view={"gate": fixture_gate(), "computed_at": NOW.isoformat()})
    assert _kv(view_gate, "Broker & gate")["PaperBroker / RiskManager construction"].startswith("OK")


def test_health_panel_is_unknown_until_the_health_tier_computed_it(tmp_path):
    settings = fixture_world(tmp_path)
    out = _panel(settings, "health")
    assert out["meta"]["status"] == "UNKNOWN"
    assert _kv(out, "Components")["System Health Gate verdict"] == "UNKNOWN"
    cached = _panel(settings, "health", health_view={"gate": fixture_gate(), "computed_at": NOW.isoformat()})
    checks = {r[0]: r[1] for r in _table(cached, "System Health Gate checks")["rows"]}
    assert checks["kite_connection"] == "FAIL" and checks["risk_and_broker"] == "OK"
    assert _kv(cached, "Components")["System Health Gate verdict"] == "BLOCKED"


def test_command_panel_score_headroom_is_labelled_signals_not_trades(tmp_path):
    settings = fixture_world(tmp_path)
    out = _panel(settings, "command")
    headroom = _kv(out, "Score headroom")
    assert "signals, not trades" in next(b["title"] for b in out["view"]["blocks"] if b["title"].startswith("Score"))
    assert headroom["Highest recorded signal confidence"] == "57.00"
    assert headroom["Configured threshold"] == "75.00"
    assert headroom["Signals at or above threshold"] == "0"
    assert out["data"]["score_headroom"]["threshold"] == settings.signal_threshold == 75.0
    assert _kv(out, "Market & strategy")["Registry-selected strategy for this regime"].startswith("NO STRATEGY SELECTED")


def test_history_panel_keeps_evidence_classes_apart_and_filters_by_date(tmp_path):
    settings = fixture_world(tmp_path)
    out = _panel(settings, "history")
    daily = _table(out, "Daily activity")
    assert [r[0] for r in daily["rows"]] == ["2026-09-08", "2026-09-07"]
    assert all(r[5] == "NO CLOSED TRADES" for r in daily["rows"])
    assert _table(out, "Closed-trade equity")["empty"] == "NO CLOSED TRADES"
    one_day = _panel(settings, "history", {"start": date(2026, 9, 7), "end": date(2026, 9, 7)})
    assert [r[0] for r in _table(one_day, "Daily activity")["rows"]] == ["2026-09-07"]


def test_signal_pagination_and_date_filters(tmp_path):
    settings = fixture_world(tmp_path)  # 3 signals per day, 2 days
    first = _panel(settings, "trading", {"limit": 2, "offset": 0})
    table = _table(first, "Signal history")
    assert len(table["rows"]) == 2 and table["page"]["total"] == 6 and table["page"]["next_offset"] == 2
    last = _table(_panel(settings, "trading", {"limit": 2, "offset": 4}), "Signal history")
    assert last["page"]["next_offset"] is None and last["page"]["prev_offset"] == 2
    day1 = _table(_panel(settings, "trading", {"start": date(2026, 9, 7), "end": date(2026, 9, 7)}), "Signal history")
    assert day1["page"]["total"] == 3 and all(r[0].startswith("2026-09-07") for r in day1["rows"])


# --- query whitelist and bounds ---------------------------------------------------------


@pytest.mark.parametrize("panel,query,message", [
    ("trading", "limit=101", "limit must be between 1 and 100"),
    ("trading", "limit=0", "limit must be between 1 and 100"),
    ("trading", "limit=-1", "limit must be a non-negative integer"),
    ("trading", "offset=abc", "offset must be a non-negative integer"),
    ("trading", "limit=5&limit=6", "repeated query parameter"),
    ("trading", "evil=1", "unknown query parameter"),
    ("command", "limit=5", "unknown query parameter"),
    ("history", "start=2026-01-01&end=2026-12-31", "date range exceeds 93 days"),
    ("history", "start=2026-09-08&end=2026-09-07", "start must not be after end"),
    ("history", "start=2026-02-30", "start must be a valid date"),
    ("history", "start=20260901", "start must be YYYY-MM-DD"),
])
def test_query_parameters_are_whitelisted_and_bounded(panel, query, message):
    with pytest.raises(da.QueryError) as exc:
        da.parse_query(panel, query)
    assert str(exc.value) == message


def test_query_errors_never_echo_input():
    for query in ("<script>alert(1)</script>=1", "limit=<img src=x onerror=1>", "start=%3Cscript%3E"):
        with pytest.raises(da.QueryError) as exc:
            da.parse_query("trading", query)
        assert "<" not in str(exc.value) and "script" not in str(exc.value)


def test_valid_queries_parse_to_bounded_values():
    assert da.parse_query("trading", "limit=100&offset=5&start=2026-09-01&end=2026-09-30") == {
        "limit": 100, "offset": 5, "start": date(2026, 9, 1), "end": date(2026, 9, 30)}
    assert da.parse_query("command", "") == {}
    with pytest.raises(da.UnknownPanel):
        da.parse_query("orders", "")


# --- real server: routing, read-only, no gate, cache, isolation --------------------------


def test_endpoints_over_the_real_server_return_json_with_per_panel_meta(tmp_path, monkeypatch):
    settings = fixture_world(tmp_path)
    with serve(settings, monkeypatch) as port:
        for panel in da.PANELS:
            status, body, headers = fetch(port, f"/api/analytics/{panel}")
            assert status == 200, panel
            assert body["panel"] == panel
            assert set(body["meta"]) == {"status", "as_of", "data_as_of", "reason", "evidence_class", "evidence_label",
                                         "source_id", "snapshot_id", "limitations"}
            assert "no-store" in headers.get("Cache-Control", "")
        status, body, _ = fetch(port, "/api/analytics/trading?evil=%3Cscript%3E")
        assert status == 400 and body == {"error": "invalid_query", "detail": "unknown query parameter"}
        status, body, _ = fetch(port, "/api/analytics/orders")
        assert status == 404 and body["error"] == "unknown_panel"
        status, body, _ = fetch(port, "/api/analytics/trading?limit=500")
        assert status == 400


def test_no_write_methods_exist_on_any_analytics_route(tmp_path, monkeypatch):
    settings = fixture_world(tmp_path)
    with serve(settings, monkeypatch) as port:
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            status, _, _ = fetch(port, "/api/analytics/command", method=method)
            assert status == 501, method


def test_analytics_tier_never_runs_the_health_gate(tmp_path, monkeypatch):
    import monitoring.system_health_gate as shg

    settings = fixture_world(tmp_path)
    calls = []

    def _gate(*a, **k):
        calls.append(1)
        return fixture_gate()

    with serve(settings, monkeypatch) as port:
        monkeypatch.setattr(shg, "run_system_health_gate", _gate)
        for panel in da.PANELS:
            assert fetch(port, f"/api/analytics/{panel}")[0] == 200
        assert calls == []
        _, health, _ = fetch(port, "/api/analytics/health")
        assert health["meta"]["status"] == "UNKNOWN"


def test_analytics_reuses_the_cached_gate_once_the_health_tier_built_it(tmp_path, monkeypatch):
    settings = fixture_world(tmp_path)
    with serve(settings, monkeypatch) as port:
        assert fetch(port, "/api/live-state")[0] == 200  # health tier builds (stubbed gate)
        monkeypatch.setattr(da, "ANALYTICS_TTL_SECONDS", 0)
        _, health, _ = fetch(port, "/api/analytics/health")
    assert health["meta"]["status"] == "OK"
    assert _kv(health, "Components")["System Health Gate verdict"] == "BLOCKED"


def test_live_state_fast_tier_payload_is_unchanged(tmp_path, monkeypatch):
    settings = fixture_world(tmp_path)
    with serve(settings, monkeypatch) as port:
        _, state, _ = fetch(port, "/api/live-state")
    assert set(state) == {
        "health_computed_at", "fast_computed_at", "health_age_seconds", "health_status", "market_session", "regime",
        "decision_ledger_timestamp", "latest_signal_timestamp", "latest_experiment", "latest_promotion_evaluation",
        "gate_verdict", "nifty_ltp", "realized_pnl_today", "unrealized_pnl_today", "total_pnl_today",
        "position_open", "trades_today_count", "events"}


def test_cache_ttl_bounds_rebuilds():
    clock = [0.0]
    cache = da.AnalyticsCache(ttl_seconds=30, clock=lambda: clock[0])
    builds = []
    build = lambda: builds.append(1) or {"n": len(builds)}
    assert cache.get("command", {}, build) == {"n": 1}
    clock[0] = 29.0
    assert cache.get("command", {}, build) == {"n": 1}
    assert cache.get("trading", {"limit": 5}, build) == {"n": 2}  # separate key
    clock[0] = 31.0
    assert cache.get("command", {}, build) == {"n": 3}


def _db_fingerprint(path: Path) -> tuple[str, float]:
    return hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime


def test_building_every_panel_never_writes_the_database(tmp_path):
    settings = fixture_world(tmp_path)
    record_fixture_research(settings)
    before = _db_fingerprint(Path(settings.database_path))
    for panel in da.PANELS:
        _panel(settings, panel)
    assert _db_fingerprint(Path(settings.database_path)) == before

    bare = tmp_path / "bare.db"
    sqlite3.connect(bare).close()  # a DB with no tables at all
    (tmp_path / "x").mkdir()
    bare_settings = dashboard_settings(tmp_path / "x", database_path=bare)
    bare.unlink()
    sqlite3.connect(bare).close()
    for panel in da.PANELS:
        _panel(bare_settings, panel)
    with sqlite3.connect(bare) as conn:  # no table was created
        assert conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0


def test_missing_database_is_an_explicit_error_state_without_paths(tmp_path):
    import dataclasses

    settings = dataclasses.replace(dashboard_settings(tmp_path), database_path=tmp_path / "missing" / "nope.db")
    out = _panel(settings, "command")
    assert out["meta"]["status"] == "ERROR"
    assert out["meta"]["reason"] == "database file not found"
    assert str(tmp_path) not in _texts(out) and "nope.db" not in _texts(out)


# --- secrets ---------------------------------------------------------------------------------

_KEY_PATTERNS = ("sk-ant-", "FIXTUREKEY", FAKE_KITE_SECRET, FAKE_TELEGRAM_TOKEN, "discord.com/api/webhooks")


def test_every_endpoint_output_is_free_of_keys_and_tokens(tmp_path, monkeypatch):
    settings = fixture_world(tmp_path)
    leak = f"key={FAKE_ANTHROPIC_KEY} token {FAKE_TELEGRAM_TOKEN} https://discord.com/api/webhooks/1/abc {FAKE_KITE_SECRET}"
    seed_event(settings, "SYSTEM_ERROR", DAY2, {"error": leak})
    seed_event(settings, "RISK_REJECTED", DAY2 + timedelta(minutes=1), {"reasons": [leak]})
    append_memory(settings, "experiment", {"hypothesis": leak})
    append_memory(settings, "improvement_proposal", {"proposal_id": "prop-leak", "version": 1, "status": "REVIEW_REQUIRED",
                                                     "content": {"title": leak}})
    record_fixture_research(settings, ai_interpretation={"interpretation": leak})
    with serve(settings, monkeypatch) as port:
        fetch(port, "/api/live-state")  # let the health tier exist too
        monkeypatch.setattr(da, "ANALYTICS_TTL_SECONDS", 0)
        bodies = [json.dumps(fetch(port, f"/api/analytics/{p}")[1]) for p in da.PANELS]
    for body in bodies:
        for pattern in _KEY_PATTERNS:
            assert pattern not in body, pattern
    assert any("[REDACTED]" in b for b in bodies)


def test_configured_secrets_cover_every_credential_field(tmp_path):
    settings = dashboard_settings(tmp_path, discord_webhook_url="https://discord.com/api/webhooks/9/FIXTUREHOOK")
    secrets = da.configured_secrets(settings)
    for value in (FAKE_ANTHROPIC_KEY, FAKE_KITE_SECRET, FAKE_TELEGRAM_TOKEN,
                  "https://discord.com/api/webhooks/9/FIXTUREHOOK"):
        assert value in secrets
    assert da.redact_text(f"x {FAKE_KITE_SECRET} y", secrets) == "x [REDACTED] y"


# --- untrusted text survives as inert data ------------------------------------------------------


def test_malicious_strings_are_returned_as_plain_json_strings_only(tmp_path):
    settings = fixture_world(tmp_path)
    for i, payload in enumerate(MALICIOUS):
        append_memory(settings, "experiment", {"hypothesis": payload}, NOW + timedelta(seconds=i))
    out = _panel(settings, "learning")
    hypotheses = next(b for b in out["view"]["blocks"] if b["type"] == "list" and "hypotheses" in b["title"])
    assert set(hypotheses["items"]) == set(MALICIOUS)  # data, verbatim; escaping is the renderer's job


# --- structural isolation ------------------------------------------------------------------------

_FORBIDDEN_PREFIXES = (
    "ai", "execution", "risk", "research", "data.option_tick_capture", "data.option_price_reconstruction",
    "learning.learning_analysis", "learning.multi_model_review", "learning.signal_outcome_evaluation",
    "learning.promotion_engine", "learning.auto_promotion_pipeline", "learning.promotion_pipeline",
    "learning.improvement_proposals", "learning.experiment_manager", "monitoring.system_health_gate",
    "requests", "socket", "urllib.request", "http.client", "agents", "notifications",
)
_DASHBOARD_MODULES = ("monitoring/dashboard_analytics.py", "monitoring/dashboard_analytics_ui.py")


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.add(node.module)
    return out


def test_dashboard_modules_import_no_runner_provider_execution_risk_or_promotion_code():
    for rel in _DASHBOARD_MODULES:
        path = REPO / rel
        if not path.exists():
            continue
        for name in _imports(path):
            assert not any(name == p or name.startswith(p + ".") for p in _FORBIDDEN_PREFIXES), (rel, name)


def test_importing_the_analytics_tier_loads_no_forbidden_module_transitively():
    code = ("import sys, json; import monitoring.dashboard_analytics; "
            "print(json.dumps(sorted(sys.modules)))")
    out = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, timeout=120, check=True)
    loaded = set(json.loads(out.stdout.strip().splitlines()[-1]))
    forbidden = {"ai.router", "ai.provider", "learning.learning_analysis", "learning.multi_model_review",
                 "research.strategy_research", "learning.promotion_engine", "learning.auto_promotion_pipeline",
                 "learning.improvement_proposals", "execution.order_manager", "execution.kite_executor",
                 "execution.paper_broker", "risk.risk_manager", "monitoring.system_health_gate",
                 "data.option_tick_capture", "requests"}
    assert not (loaded & forbidden), sorted(loaded & forbidden)


def test_nothing_in_execution_risk_or_strategy_imports_the_dashboard():
    for package in ("execution", "risk", "strategy"):
        for path in (REPO / package).glob("*.py"):
            names = _imports(path)
            assert not any(n.startswith(("monitoring.dashboard", "monitoring.live_status_server")) for n in names), path


def test_dashboard_source_has_no_order_risk_or_promotion_calls():
    banned = ("place_order", "submit_order", "PaperBroker(", "RiskManager(", "promote(", "decide(", "transition(",
              "accept_proposal", "save_session_state", ".append(", "INSERT ", "UPDATE ", "DELETE ", "CREATE ")
    for rel in _DASHBOARD_MODULES:
        path = REPO / rel
        if not path.exists():
            continue
        source = path.read_text(encoding="utf-8")
        for token in banned:
            # '.append(' on plain Python lists is fine; MemoryStore.append is a write. The analytics
            # module never holds a MemoryStore, so assert the only appends are list appends.
            if token == ".append(":
                assert "MemoryStore(" not in source and "import MemoryStore" not in source
                continue
            assert token not in source, (rel, token)


def test_safety_defaults_unchanged():
    s = Settings()
    assert s.trading_mode == "paper" or not s.live_trading_enabled
    assert s.live_trading_enabled is False
    assert s.signal_threshold == 75.0
    assert s.ai_model == "claude-haiku-4-5-20251001"


def test_served_at_is_stamped_per_response_not_cached(monkeypatch):
    clock = [0.0]
    cache = da.AnalyticsCache(ttl_seconds=30, clock=lambda: clock[0])
    stamps = iter(["2026-12-14T12:00:00+05:30", "2026-12-14T12:00:20+05:30"])

    class _FakeDatetime:
        @staticmethod
        def now(tz=None):
            from datetime import datetime as real

            return real.fromisoformat(next(stamps))

    monkeypatch.setattr(da, "datetime", _FakeDatetime)
    monkeypatch.setattr(da, "build_panel", lambda panel, ctx, params: {"panel": panel, "meta": {"as_of": "x"}})
    _, first = da.handle_analytics_request("/api/analytics/command", "", lambda: None, cache)
    clock[0] = 20.0
    _, second = da.handle_analytics_request("/api/analytics/command", "", lambda: None, cache)
    assert first["meta"] is second["meta"] or first["meta"] == second["meta"]  # cached body
    assert (first["served_at"], second["served_at"]) == ("2026-12-14T12:00:00+05:30", "2026-12-14T12:00:20+05:30")
