"""Phase 2 Piece 12, Scenarios A & B: market-data disconnect and gap
handling.

Confirmed by this piece's own audit: the reconnect/gap mechanism itself
(data/option_tick_capture.py, Phase 4A-2) is already extensively built
and tested -- tests/test_option_tick_capture.py already directly proves
RAW byte-immutability across a real disconnect
(test_disconnect_mid_session_starts_a_new_segment_leaving_the_first_
byte_for_byte_unchanged), a real new segment per reconnect, real gap
records with real before/after timestamps, and bounded reconnection
with a real alert on exhaustion. Not duplicated here.

What this piece's audit found still needed a direct, cited answer: does
a market-data problem actually reach the real trading DECISION path,
and if so, how? Two structurally SEPARATE real mechanisms exist:

1. Background option-tick capture health (data/option_tick_capture.py)
   feeds only the System Health Gate's own `option_tick_capture` check
   -- confirmed OBSERVABILITY-ONLY (see tests/test_reliability_health_
   gate.py's own structural proof); a capture-layer disconnect does
   NOT, by itself, block a new trading decision.
2. Real intraday candle/quote freshness (`market_data_fresh`, fed by
   data/market_data.py::validate_quote's real staleness check against
   settings.stale_data_seconds) IS consumed directly by RiskAgent
   (agents/trading_agents.py:163) and IndependentTradeValidator
   (agents/orchestrator.py:610) -- THIS is the real, load-bearing gate
   against stale/gapped market data reaching a trade decision.
"""

from __future__ import annotations

from agents.orchestrator import Orchestrator
from config import Settings
from tests.test_multi_trade_sizing import filled_cycle_context


def test_stale_market_data_blocks_a_new_trade_decision(tmp_path):
    """The real, load-bearing gate: market_data_fresh=False (a real gap/
    stale-quote condition) must prevent a new order, via RiskAgent and
    the independent validator both reading it directly."""
    settings = Settings(database_path=tmp_path / "paper.db")
    orchestrator = Orchestrator(settings, dry_run=True)
    context = {**filled_cycle_context(), "market_data_fresh": False}

    cycle = orchestrator.run_cycle(context)

    assert cycle.order is None
    assert cycle.risk_approved is False


def test_fresh_market_data_allows_a_normal_trade_decision_unaffected(tmp_path):
    """The control case -- confirms the block above is genuinely caused
    by staleness, not some other unrelated difference."""
    settings = Settings(database_path=tmp_path / "paper.db")
    orchestrator = Orchestrator(settings, dry_run=True)
    context = {**filled_cycle_context(), "market_data_fresh": True}

    cycle = orchestrator.run_cycle(context)

    assert cycle.order is not None


def test_a_missing_market_data_fresh_key_defaults_to_the_safe_unfresh_state(tmp_path):
    """Requirement B: 'no decision is made from fabricated or incomplete
    data' -- when the key is absent entirely (e.g. a genuinely broken
    upstream context-assembly step), the real default is False (both
    real call sites use context.get('market_data_fresh', False)), never
    an assumed-fresh True."""
    settings = Settings(database_path=tmp_path / "paper.db")
    orchestrator = Orchestrator(settings, dry_run=True)
    context = {k: v for k, v in filled_cycle_context().items() if k != "market_data_fresh"}

    cycle = orchestrator.run_cycle(context)

    assert cycle.order is None


def test_option_tick_capture_health_is_structurally_independent_of_the_trading_decision_path():
    """Cross-referenced structural proof (same technique and same real
    finding as tests/test_reliability_health_gate.py): the background
    capture module is never imported by the live trading decision path,
    so a real capture-layer disconnect cannot, by itself, silently
    block or alter a trade decision -- the ONLY real gate that does is
    market_data_fresh, tested directly above."""
    import ast

    with open("agents/orchestrator.py", encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    assert not any("option_tick_capture" in name for name in imported)
