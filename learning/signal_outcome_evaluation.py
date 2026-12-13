"""Phase 2 Piece 16: archive-derived "underlying direction hit" evaluation
of recorded signals that never became trades.

THE RULES BELOW WERE FIXED BEFORE ANY EVALUATION WAS RUN (user decision,
Piece 16 Q1) and are pinned by tests/test_signal_outcome_evaluation.py.
One horizon only; never tuned to results.

- Price: NIFTY 50 index last_price from the RAW tick capture files
  (instrument_token 256265), streamed read-only with Piece 7's
  data/option_price_reconstruction.py::extract_ticks_for_instrument --
  never a whole-file load, never a write.
- Entry price: the LAST index tick at or before the signal timestamp,
  within 60 s before it. "At or before" is enforced on the tick's local
  `received_at` (when the system actually had it), so a tick that
  arrived after the signal can never be used for entry; its exchange
  timestamp must also fall within the 60 s window. Exchange timestamps
  have one-second resolution, so they alone cannot prove "before".
- Exit price: the FIRST index tick whose exchange timestamp is at or
  after signal + 15 min, within 60 s after.
- Move in the candidate's direction: CALL = exit - entry, PUT = entry - exit.
- CORRECT if move > 0; INCORRECT if move <= 0 (a flat move does not
  confirm a directional prediction).
- UNRESOLVED if either tick is missing, if signal + 15 min falls after the
  15:30 IST session close, if no capture file exists for the day, or if
  the candidate direction is not CALL/PUT. Unresolved is never counted as
  correct.

The metric is "underlying direction hit" -- an index move, NOT option P&L
and never a "profit" or "win". Output is HISTORICAL_ARCHIVE_EVIDENCE.
Overlapping 15-minute windows within one session are not independent:
consumers must count distinct trading days as the independent unit.
"""

from __future__ import annotations

import bisect
import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

from config import IST
from data.option_price_reconstruction import extract_ticks_for_instrument
from learning.evidence_provenance import HISTORICAL_ARCHIVE_EVIDENCE

EVALUATION_VERSION = "underlying_direction_hit_v1"
METRIC_NAME = "underlying direction hit"
NIFTY_INDEX_TOKEN = 256265
HORIZON = timedelta(minutes=15)
ENTRY_MAX_LOOKBACK = timedelta(seconds=60)
EXIT_MAX_DELAY = timedelta(seconds=60)
SESSION_CLOSE_IST = time(15, 30)
CAPTURE_FILE_PATTERN = "nifty_option_ticks_{day}.jsonl"

CORRECT = "CORRECT"
INCORRECT = "INCORRECT"
UNRESOLVED = "UNRESOLVED"

UNRESOLVED_NO_ENTRY_TICK = "NO_ENTRY_TICK_WITHIN_60S_BEFORE_SIGNAL"
UNRESOLVED_NO_EXIT_TICK = "NO_EXIT_TICK_WITHIN_60S_AFTER_HORIZON"
UNRESOLVED_AFTER_CLOSE = "HORIZON_AFTER_SESSION_CLOSE"
UNRESOLVED_NO_CAPTURE = "NO_CAPTURE_FILE_FOR_DAY"
UNRESOLVED_NOT_DIRECTIONAL = "CANDIDATE_NOT_CALL_OR_PUT"
UNRESOLVED_BAD_TIMESTAMP = "UNPARSEABLE_OR_NAIVE_SIGNAL_TIMESTAMP"


@dataclass(frozen=True)
class IndexTick:
    exchange_time: datetime
    received_at: datetime | None
    price: float


def load_index_ticks(capture_file: Path) -> list[IndexTick]:
    """Streams one capture file read-only via the Piece 7 extractor and
    keeps only well-formed index ticks, sorted by exchange time (stable)."""
    ticks = [
        IndexTick(t.exchange_timestamp, t.received_at, t.last_price)
        for t in extract_ticks_for_instrument(capture_file, NIFTY_INDEX_TOKEN)
        if t.exchange_timestamp is not None and t.last_price is not None
    ]
    ticks.sort(key=lambda t: t.exchange_time)
    return ticks


def _parse(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    return parsed if parsed.tzinfo is not None else None


def _entry_tick(ticks: list[IndexTick], times: list[datetime], signal_at: datetime) -> IndexTick | None:
    window_start = signal_at - ENTRY_MAX_LOOKBACK
    hi = bisect.bisect_right(times, signal_at)
    for tick in reversed(ticks[:hi]):
        if tick.exchange_time < window_start:
            return None
        if tick.received_at is not None and tick.received_at <= signal_at:
            return tick
    return None


def _exit_tick(ticks: list[IndexTick], times: list[datetime], horizon: datetime) -> IndexTick | None:
    lo = bisect.bisect_left(times, horizon)
    if lo < len(ticks) and ticks[lo].exchange_time <= horizon + EXIT_MAX_DELAY:
        return ticks[lo]
    return None


def evaluation_id_for(signal_timestamp: str, direction: str | None) -> str:
    material = f"{EVALUATION_VERSION}|{signal_timestamp}|{direction}"
    return "sigeval-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]


def evaluate_signal(signal: dict[str, Any], ticks: list[IndexTick] | None) -> dict[str, Any]:
    """One deterministic evaluation. `ticks` None means no capture file."""
    raw_ts = signal.get("timestamp")
    direction = signal.get("direction")
    signal_at = _parse(raw_ts)
    result: dict[str, Any] = {
        "evaluation_id": evaluation_id_for(str(raw_ts), direction),
        "evaluation_version": EVALUATION_VERSION,
        "metric": METRIC_NAME,
        "evidence_class": HISTORICAL_ARCHIVE_EVIDENCE,
        "source_record_ids": [f"signal:{raw_ts}"],
        "prediction_timestamp": str(raw_ts),
        "trading_day": signal_at.astimezone(IST).date().isoformat() if signal_at else None,
        "candidate_direction": direction,
        "confidence": signal.get("confidence"),
        "setup_type": signal.get("setup_type"),
        "regime": signal.get("regime"),
        "horizon_minutes": int(HORIZON.total_seconds() // 60),
        "entry_price": None, "entry_tick_time": None,
        "exit_price": None, "exit_tick_time": None,
        "outcome_timestamp": None,
        "move_points": None,
        "classification": UNRESOLVED,
        "unresolved_reason": None,
    }
    if signal_at is None:
        result["unresolved_reason"] = UNRESOLVED_BAD_TIMESTAMP
        return result
    if direction not in ("CALL", "PUT"):
        result["unresolved_reason"] = UNRESOLVED_NOT_DIRECTIONAL
        return result
    signal_ist = signal_at.astimezone(IST)
    horizon = signal_ist + HORIZON
    if horizon > datetime.combine(signal_ist.date(), SESSION_CLOSE_IST, tzinfo=IST):
        result["unresolved_reason"] = UNRESOLVED_AFTER_CLOSE
        return result
    if ticks is None:
        result["unresolved_reason"] = UNRESOLVED_NO_CAPTURE
        return result
    times = [t.exchange_time for t in ticks]
    entry = _entry_tick(ticks, times, signal_ist)
    if entry is None:
        result["unresolved_reason"] = UNRESOLVED_NO_ENTRY_TICK
        return result
    exit_ = _exit_tick(ticks, times, horizon)
    if exit_ is None:
        result["unresolved_reason"] = UNRESOLVED_NO_EXIT_TICK
        return result
    move = (exit_.price - entry.price) if direction == "CALL" else (entry.price - exit_.price)
    result.update(
        entry_price=entry.price, entry_tick_time=entry.exchange_time.isoformat(),
        exit_price=exit_.price, exit_tick_time=exit_.exchange_time.isoformat(),
        outcome_timestamp=exit_.exchange_time.isoformat(),
        move_points=round(move, 6),
        classification=CORRECT if move > 0 else INCORRECT,
    )
    return result


def evaluate_signals(
    signals: list[dict[str, Any]],
    capture_dir: Path | None,
    loader: Callable[[Path], list[IndexTick]] = load_index_ticks,
) -> list[dict[str, Any]]:
    """Evaluates every signal; each day's capture file is streamed at most
    once. Order follows the input; duplicate signals (same timestamp and
    direction) are evaluated once."""
    cache: dict[str, list[IndexTick] | None] = {}
    seen: set[str] = set()
    results = []
    for signal in signals:
        eid = evaluation_id_for(str(signal.get("timestamp")), signal.get("direction"))
        if eid in seen:
            continue
        seen.add(eid)
        signal_at = _parse(signal.get("timestamp"))
        ticks = None
        if signal_at is not None and capture_dir is not None:
            day = signal_at.astimezone(IST).date().isoformat()
            if day not in cache:
                path = capture_dir / CAPTURE_FILE_PATTERN.format(day=day)
                cache[day] = loader(path) if path.exists() else None
            ticks = cache[day]
        results.append(evaluate_signal(signal, ticks))
    return results
