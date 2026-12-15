"""Phase 2 Piece 20: a FIXTURE market for end-to-end paper-trading tests.

The fake Kite object is the existing one from tests/test_live_context.py
(real response shapes), extended with a real-shaped previous option-chain
snapshot, aligned global context and news, so ALL SEVEN SignalEngine inputs
are present and the unchanged formula legitimately clears the unchanged
threshold of 75 (81.25). Nothing here lowers a threshold, raises a limit or
bypasses risk; the option premium is set so one lot (65 x 100 = 6,500) fits
the configured max_position_value of 7,500.

FIXTURE data proves wiring only -- never trading performance.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from config import IST, Settings
from data.global_market import ContextValue
from data.instruments import OptionInstrument
from data.news import NewsItem
from data.option_chain import OptionQuote
from tests._knowledge_fixtures import isolated_settings
from tests.test_live_context import _clear_breakout_fixture

TRADING_DAY = date(2026, 9, 1)
SESSION_START = datetime(2026, 9, 1, 9, 30, tzinfo=IST)
CE_SYMBOL = "NIFTY2690124200CE"


def fixture_expiry() -> date:
    """OptionSelector filters expiries against the REAL wall clock (a
    documented Piece 20 finding), so fixture contracts expire after today."""
    return datetime.now(IST).date() + timedelta(days=7)


class FixtureMarket:
    def __init__(self, now: datetime = SESSION_START, complete: bool = True) -> None:
        self.kite = _clear_breakout_fixture(now)
        self.kite.option_quote_response[f"NFO:{CE_SYMBOL}"].update(
            last_price=100.0, depth={"buy": [{"price": 99.9}], "sell": [{"price": 100.1}]})
        expiry = fixture_expiry()
        for row in self.kite.instrument_rows:
            row["expiry"] = expiry.isoformat()
        prev_t = now - timedelta(days=1)
        self.previous_option_quotes = [
            OptionQuote(OptionInstrument(sym, strike, expiry, kind, 65), ltp, prev_t, ltp - 0.5, ltp + 0.5, vol, oi)
            for sym, strike, kind, ltp, vol, oi in (
                (CE_SYMBOL, 24200.0, "CE", 90.0, 2000, 20000),
                ("NIFTY2690124000CE", 24000.0, "CE", 190.0, 2000, 15000),
                ("NIFTY2690124200PE", 24200.0, "PE", 85.0, 2000, 19000),
            )
        ] if complete else []
        self.global_context = [
            ContextValue("SGX_NIFTY", 40.0, now.replace(hour=8), "sgx", True),
            ContextValue("SP500", 20.0, now.replace(hour=8), "sp500", True),
        ] if complete else []
        self.news_items = [
            NewsItem(now.replace(hour=8), "Strong GDP print", "reuters", 1.0, "POSITIVE", 35.0)
        ] if complete else []

    def context(self, settings: Settings, calendar: Any, now: datetime) -> dict[str, Any]:
        from execution.live_context import build_live_context

        return build_live_context(settings, self.kite, calendar, now=now,
                                  previous_option_quotes=self.previous_option_quotes,
                                  global_context=self.global_context, news_items=self.news_items)


def e2e_settings(tmp_path: Path, **overrides: Any) -> Settings:
    """Credentials blanked, AI unavailable, every limit/threshold at its
    configured default."""
    return isolated_settings(tmp_path, **overrides)


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


def price_path(prices: list[float | None], on_tick=None):
    """Quote source factory: returns each price in turn, then repeats the last."""
    calls = {"n": 0}

    def factory(symbol: str):
        def source() -> float | None:
            i = min(calls["n"], len(prices) - 1)
            calls["n"] += 1
            if on_tick is not None:
                on_tick(symbol, calls["n"])
            return prices[i]
        return source

    return factory
