"""Historical candle interfaces; requires a configured broker/data source."""

from __future__ import annotations

from datetime import datetime

import pandas as pd

REQUIRED_COLUMNS = {"open", "high", "low", "close"}


def validate_candles(candles: pd.DataFrame) -> pd.DataFrame:
    if not REQUIRED_COLUMNS.issubset(candles.columns):
        raise ValueError(f"Candles require {REQUIRED_COLUMNS}")
    if not isinstance(candles.index, pd.DatetimeIndex) or candles.index.tz is None:
        raise ValueError("Historical candle index must be timezone-aware")
    return candles.sort_index().copy()


class CandleQualityError(ValueError):
    """Live candles that must not feed a trading decision."""


def sanitize_live_candles(candles: pd.DataFrame, now: datetime, max_staleness_seconds: int) -> pd.DataFrame:
    """Phase 2 Piece 20: the LIVE decision path's candle guard (archive and
    backtest readers are unchanged).

    - Future bars (timestamp after `now`) and the still-forming bar (a
      minute bar stamped t is complete only at t + 1 minute) are dropped --
      a decision never sees an incomplete or future observation.
    - Duplicate timestamps keep the LAST observation (a re-sent bar) and
      are never double-counted.
    - Any NaN, non-positive price, or impossible OHLC (high below open/
      close/low, low above open/close) raises CandleQualityError: the
      caller treats candles as unavailable (fail closed), so a corrupt bar
      can never manufacture a signal.
    - If the newest complete bar is older than `max_staleness_seconds`
      while TODAY's bars exist, the feed has stopped: CandleQualityError,
      so stale candles never silently look live.
    """
    if candles.empty:
        return candles
    frame = candles[~candles.index.duplicated(keep="last")].sort_index()
    complete_cutoff = pd.Timestamp(now) - pd.Timedelta(minutes=1)
    frame = frame[frame.index <= complete_cutoff]
    if frame.empty:
        return frame
    prices = frame[["open", "high", "low", "close"]]
    if prices.isna().any().any() or (prices <= 0).any().any():
        raise CandleQualityError("candle with missing or non-positive price")
    bad = (
        (frame["high"] < frame[["open", "close", "low"]].max(axis=1))
        | (frame["low"] > frame[["open", "close"]].min(axis=1))
    )
    if bad.any():
        raise CandleQualityError(f"{int(bad.sum())} candle(s) with impossible OHLC")
    last = frame.index[-1]
    todays = frame[frame.index.date == now.date()]
    if not todays.empty and (pd.Timestamp(now) - (last + pd.Timedelta(minutes=1))).total_seconds() > max_staleness_seconds:
        raise CandleQualityError("newest complete candle is stale")
    return frame


class KiteHistoricalData:
    def __init__(self, kite: object) -> None:
        self.kite = kite

    def candles(
        self, instrument_token: int, start: datetime, end: datetime, interval: str = "minute"
    ) -> pd.DataFrame:
        rows = self.kite.historical_data(instrument_token, start, end, interval)
        frame = pd.DataFrame(rows)
        if frame.empty:
            return frame
        frame["date"] = pd.to_datetime(frame["date"], utc=True).dt.tz_convert("Asia/Kolkata")
        return validate_candles(frame.set_index("date"))
