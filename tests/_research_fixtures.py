"""Phase 2 Piece 18: deterministic SYNTHETIC candle fixtures for strategy
research tests. Synthetic data proves engine behaviour only -- never
trading performance -- and is always stamped TEST_FIXTURE_EVIDENCE."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd

from config import IST
from learning.evidence_provenance import TEST_FIXTURE_EVIDENCE
from research.strategy_research import snapshot_from_frame


def trading_days(n: int, start: date = date(2025, 1, 6)) -> list[date]:
    days, d = [], start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def make_candles(n_days: int, bars_per_day: int = 45, seed: int = 7, drift: float = 0.0,
                 day_drifts: dict[int, float] | None = None, base: float = 24000.0) -> pd.DataFrame:
    """Seeded random-walk minute candles, 09:15 onward; `drift` (points per
    bar) and per-day overrides let tests build specific behaviours."""
    rng = np.random.RandomState(seed)
    rows, price = [], base
    for i, d in enumerate(trading_days(n_days)):
        mu = (day_drifts or {}).get(i, drift)
        start = datetime.combine(d, time(9, 15), tzinfo=IST)
        for b in range(bars_per_day):
            step = mu + rng.normal(0, 4.0)
            open_ = price
            close = price + step
            high = max(open_, close) + abs(rng.normal(0, 2.0))
            low = min(open_, close) - abs(rng.normal(0, 2.0))
            rows.append((start + timedelta(minutes=b), open_, high, low, close, 0.0))
            price = close
    frame = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"]).set_index("date")
    return frame


def fixture_snapshot(frame: pd.DataFrame, label: str = "fixture"):
    return snapshot_from_frame(frame, TEST_FIXTURE_EVIDENCE, f"fixture:{label}")
