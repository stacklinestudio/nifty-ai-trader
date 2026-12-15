"""Phase 2 Piece 16: provenance stamping of canonical trade records --
explicit only, never inferred from "not dry_run". FIXTURE runs in tmp."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from agents.orchestrator import Orchestrator
from agents.trading_agents import PostTradeAgent
from learning.evidence_provenance import (
    INSUFFICIENT_EVIDENCE,
    REAL_PRODUCTION_EVIDENCE,
    SIMULATED_EVIDENCE,
    TEST_FIXTURE_EVIDENCE,
    evidence_class_of,
)
from learning.memory import MemoryStore
from tests._knowledge_fixtures import isolated_settings
from tests._network_guard import block_real_network  # noqa: F401 - autouse guard
from tests.test_knowledge_orchestrator_wiring import filled_cycle_context, market_open_time


def _close_one(settings, **orchestrator_kwargs) -> dict:
    orchestrator = Orchestrator(settings, **orchestrator_kwargs)
    state = orchestrator.open_position(orchestrator.run_cycle(filled_cycle_context()), now=market_open_time())
    orchestrator.supervise_once(state, 20.0, market_open_time())
    [trade] = MemoryStore(settings.database_path).recent(memory_type="trade", limit=5)
    return trade["payload"]


def test_a_demo_style_orchestrator_is_never_stamped_real_production(tmp_path):
    payload = _close_one(isolated_settings(tmp_path, max_trades_per_day=1))  # Orchestrator(settings), dry_run False
    assert "evidence_class" not in payload
    assert evidence_class_of(payload) == INSUFFICIENT_EVIDENCE


def test_explicit_stamps_are_written_and_dry_run_is_simulated(tmp_path):
    for name in ("a", "b", "c"):
        (tmp_path / name).mkdir()
    real = _close_one(isolated_settings(tmp_path / "a", max_trades_per_day=1), evidence_class=REAL_PRODUCTION_EVIDENCE)
    assert real["evidence_class"] == REAL_PRODUCTION_EVIDENCE
    dry = _close_one(isolated_settings(tmp_path / "b", max_trades_per_day=1), dry_run=True)
    assert dry["evidence_class"] == SIMULATED_EVIDENCE
    fixture = _close_one(isolated_settings(tmp_path / "c", max_trades_per_day=1), evidence_class=TEST_FIXTURE_EVIDENCE)
    assert fixture["evidence_class"] == TEST_FIXTURE_EVIDENCE


def test_unknown_stamps_are_rejected(tmp_path):
    with pytest.raises(ValueError):
        PostTradeAgent(MemoryStore(tmp_path / "m.db"), evidence_class="REAL_MONEY")
    with pytest.raises(ValueError):
        Orchestrator(isolated_settings(tmp_path), evidence_class="PRODUCTION")


def test_an_unstamped_trade_record_is_byte_identical_to_before(tmp_path):
    """No stamp -> the exact pre-Piece-16 key set (additive, not behavioural)."""
    payload = _close_one(isolated_settings(tmp_path, max_trades_per_day=1))
    from learning.trade_outcome import TradeOutcomeRecord

    assert "evidence_class" not in TradeOutcomeRecord.__dataclass_fields__
    assert "outcome_id" in payload and "evidence_class" not in payload


def _orchestrator_calls(path: str) -> list[ast.Call]:
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    return [c for c in ast.walk(tree) if isinstance(c, ast.Call) and getattr(c.func, "id", None) == "Orchestrator"]


def test_only_the_live_session_entry_point_passes_real_production():
    stamps = {}
    for path in [str(p) for p in Path(".").glob("*.py")] + [str(p) for d in ("agents", "backtest", "demo", "execution",
                                                                                "learning", "monitoring", "scripts")
                                                              for p in Path(d).rglob("*.py")]:
        for call in _orchestrator_calls(path):
            for kw in call.keywords:
                if kw.arg == "evidence_class":
                    stamps.setdefault(ast.unparse(kw.value), []).append(path)
    # Piece 22: the REAL constant is never passed directly any more; the live
    # session entry point passes the resolver's conclusion (session_evidence).
    assert "REAL_PRODUCTION_EVIDENCE" not in stamps
    assert stamps.get("session_evidence") == ["main.py"]
    assert stamps.get("SIMULATED_EVIDENCE") == [str(Path("demo/demo_trade.py"))]
    live = [c for c in _orchestrator_calls("main.py")
            if any(kw.arg == "evidence_class" for kw in c.keywords)]
    assert len(live) == 1 and ast.unparse(live[0].args[1]) == "database"
