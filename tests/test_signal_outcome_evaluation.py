"""Phase 2 Piece 16: archive "underlying direction hit" evaluation --
pinned rules (fixed before any evaluation was run), no look-ahead, and
read-only streaming. FIXTURE capture files in tmp_path only."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, time, timedelta
from pathlib import Path

from config import IST
from learning import signal_outcome_evaluation as soe
from learning.evidence_provenance import HISTORICAL_ARCHIVE_EVIDENCE
from tests._network_guard import block_real_network  # noqa: F401 - autouse guard

DAY = "2026-09-08"
SIGNAL_AT = datetime(2026, 9, 8, 11, 0, 0, 500000, tzinfo=IST)


def test_the_rules_are_pinned_exactly_as_decided_before_any_evaluation():
    assert soe.EVALUATION_VERSION == "underlying_direction_hit_v1"
    assert soe.METRIC_NAME == "underlying direction hit"
    assert soe.NIFTY_INDEX_TOKEN == 256265
    assert soe.HORIZON == timedelta(minutes=15)
    assert soe.ENTRY_MAX_LOOKBACK == timedelta(seconds=60)
    assert soe.EXIT_MAX_DELAY == timedelta(seconds=60)
    assert soe.SESSION_CLOSE_IST == time(15, 30)
    assert (soe.CORRECT, soe.INCORRECT, soe.UNRESOLVED) == ("CORRECT", "INCORRECT", "UNRESOLVED")
    for forbidden in ("profit", "win"):
        assert forbidden not in soe.METRIC_NAME.lower()


def _tick(exchange: datetime, price: float, received_delay_s: float = 0.2, token: int = 256265) -> str:
    return json.dumps({
        "received_at": (exchange + timedelta(seconds=received_delay_s)).isoformat(),
        "tick": {"instrument_token": token, "last_price": price, "tradable": False,
                 "exchange_timestamp": exchange.strftime("%Y-%m-%d %H:%M:%S")},
    })


def _capture(tmp_path: Path, lines: list[str]) -> Path:
    directory = tmp_path / "capture"
    directory.mkdir(exist_ok=True)
    (directory / f"nifty_option_ticks_{DAY}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return directory


def _signal(direction="CALL", at=SIGNAL_AT, confidence=60.0) -> dict:
    return {"timestamp": at.isoformat(), "direction": direction, "confidence": confidence,
            "setup_type": "TREND_CONTINUATION", "regime": "TREND_UP"}


def _standard_ticks(entry_price=24000.0, exit_price=24010.0) -> list[str]:
    base = SIGNAL_AT.replace(microsecond=0)
    return [
        _tick(base - timedelta(seconds=30), entry_price - 5),
        _tick(base - timedelta(seconds=2), entry_price),
        _tick(base + timedelta(minutes=15, seconds=3), exit_price),
        _tick(base + timedelta(minutes=16), exit_price + 50),
        _tick(base, 99999.0, token=10913538),  # an option tick -- never used
    ]


def test_call_up_move_is_correct_and_put_is_incorrect(tmp_path):
    capture = _capture(tmp_path, _standard_ticks(24000.0, 24010.0))
    call, put = soe.evaluate_signals([_signal("CALL"), _signal("PUT", at=SIGNAL_AT + timedelta(microseconds=1))],
                                     capture)
    assert call["classification"] == "CORRECT" and call["move_points"] == 10.0
    assert put["classification"] == "INCORRECT" and put["move_points"] == -10.0
    assert call["entry_price"] == 24000.0 and call["exit_price"] == 24010.0
    assert call["evidence_class"] == HISTORICAL_ARCHIVE_EVIDENCE and call["metric"] == "underlying direction hit"


def test_a_flat_move_is_incorrect_never_a_confirmation(tmp_path):
    capture = _capture(tmp_path, _standard_ticks(24000.0, 24000.0))
    [result] = soe.evaluate_signals([_signal("CALL")], capture)
    assert result["move_points"] == 0.0 and result["classification"] == "INCORRECT"


def test_entry_never_uses_a_tick_received_after_the_signal(tmp_path):
    base = SIGNAL_AT.replace(microsecond=0)
    lines = [
        _tick(base - timedelta(seconds=10), 24000.0),
        # same exchange second as the signal but RECEIVED after it -> must not be the entry
        _tick(base, 25000.0, received_delay_s=0.9),
        _tick(base + timedelta(minutes=15, seconds=1), 24005.0),
    ]
    [result] = soe.evaluate_signals([_signal("CALL")], _capture(tmp_path, lines))
    assert result["entry_price"] == 24000.0 and result["classification"] == "CORRECT"


def test_missing_entry_or_exit_tick_is_unresolved(tmp_path):
    base = SIGNAL_AT.replace(microsecond=0)
    stale_entry = [_tick(base - timedelta(seconds=90), 24000.0), _tick(base + timedelta(minutes=15), 24010.0)]
    [r1] = soe.evaluate_signals([_signal()], _capture(tmp_path, stale_entry))
    assert r1["classification"] == "UNRESOLVED" and r1["unresolved_reason"] == soe.UNRESOLVED_NO_ENTRY_TICK
    late_exit = [_tick(base - timedelta(seconds=5), 24000.0), _tick(base + timedelta(minutes=16, seconds=1), 24010.0)]
    [r2] = soe.evaluate_signals([_signal()], _capture(tmp_path, late_exit))
    assert r2["classification"] == "UNRESOLVED" and r2["unresolved_reason"] == soe.UNRESOLVED_NO_EXIT_TICK


def test_horizon_after_session_close_missing_capture_and_non_directional_are_unresolved(tmp_path):
    late = datetime(2026, 9, 8, 15, 15, 1, tzinfo=IST)
    capture = _capture(tmp_path, _standard_ticks())
    results = soe.evaluate_signals([
        _signal(at=late),
        _signal(at=datetime(2026, 9, 9, 11, 0, tzinfo=IST)),
        _signal("NO_TRADE", at=SIGNAL_AT + timedelta(seconds=1)),
        {"timestamp": "not-a-time", "direction": "CALL"},
    ], capture)
    assert [r["unresolved_reason"] for r in results] == [
        soe.UNRESOLVED_AFTER_CLOSE, soe.UNRESOLVED_NO_CAPTURE, soe.UNRESOLVED_NOT_DIRECTIONAL,
        soe.UNRESOLVED_BAD_TIMESTAMP,
    ]
    assert all(r["classification"] == "UNRESOLVED" for r in results)
    exactly_at_close = datetime(2026, 9, 8, 15, 15, 0, tzinfo=IST)
    [ok] = soe.evaluate_signals([_signal(at=exactly_at_close)], capture)
    assert ok["unresolved_reason"] != soe.UNRESOLVED_AFTER_CLOSE


def test_streaming_is_read_only_once_per_day_and_deduplicated(tmp_path, monkeypatch):
    capture = _capture(tmp_path, _standard_ticks())
    path = capture / f"nifty_option_ticks_{DAY}.jsonl"
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    calls = []
    real_extract = soe.extract_ticks_for_instrument

    def _spy(p, token):
        calls.append((p, token))
        return real_extract(p, token)

    monkeypatch.setattr(soe, "extract_ticks_for_instrument", _spy)
    results = soe.evaluate_signals([_signal(), _signal(), _signal("PUT")], capture)
    assert len(calls) == 1 and calls[0][1] == 256265
    assert len(results) == 2  # the duplicate (same timestamp + direction) is evaluated once
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_evaluation_ids_are_deterministic():
    assert soe.evaluation_id_for("2026-09-08T11:00:00+05:30", "CALL") == soe.evaluation_id_for(
        "2026-09-08T11:00:00+05:30", "CALL")
    assert soe.evaluation_id_for("2026-09-08T11:00:00+05:30", "CALL") != soe.evaluation_id_for(
        "2026-09-08T11:00:00+05:30", "PUT")
