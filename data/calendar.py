"""Conservative NSE trading-calendar abstraction.

Weekends and listed exchange holidays always fail closed.

Phase 2 Piece 22: the default calendar is holiday-aware. NSE_TRADING_HOLIDAYS
is a maintained constant -- add each year's dates from the official NSE
trading-holiday circular BEFORE the year starts and move
HOLIDAY_LIST_VERIFIED_THROUGH forward. Never guess a date. Past
HOLIDAY_LIST_VERIFIED_THROUGH every weekday counts as a trading day again, so
the health gate and the dashboard show a loud (non-blocking) warning.

Shipped for RC2: 2026-12-25 (Christmas) only -- the only NSE weekday holiday
left in 2026 when this was written (2026-12-15). Earlier 2026 holidays are not
listed; that only matters for replaying a past 2026 holiday, and none of the
recorded days (2026-09-07, 2026-09-08) is one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time

from config import IST

NSE_TRADING_HOLIDAYS: dict[date, str] = {
    date(2026, 12, 25): "Christmas",
}
HOLIDAY_LIST_VERIFIED_THROUGH = date(2026, 12, 31)


def holiday_list_coverage_warning(today: date) -> str | None:
    """None while the holiday list is maintained for `today`, else a loud
    warning (never a block): the calendar would treat holidays as trading days."""
    if today <= HOLIDAY_LIST_VERIFIED_THROUGH:
        return None
    return (
        f"NSE holiday list only verified through {HOLIDAY_LIST_VERIFIED_THROUGH.isoformat()}: "
        f"exchange holidays on or after that date are NOT known and would be treated as trading days -- "
        f"add {today.year}'s dates from the official NSE circular (data/calendar.py)"
    )


@dataclass(frozen=True)
class NseCalendar:
    holidays: set[date] = field(default_factory=lambda: set(NSE_TRADING_HOLIDAYS))
    open_time: time = time(9, 15)
    close_time: time = time(15, 30)

    def is_trading_day(self, value: date) -> bool:
        return value.weekday() < 5 and value not in self.holidays

    def is_market_open(self, value: datetime) -> bool:
        local = value.astimezone(IST)
        current = local.timetz().replace(tzinfo=None)
        return self.is_trading_day(local.date()) and self.open_time <= current < self.close_time
