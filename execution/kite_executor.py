"""Live order adapter is deliberately hard-gated and unused by default.

Phase 2 Piece 21: no production module imports this class (enforced by
tests/test_execution_isolation.py). Even if one is wired in later, an order
is refused unless BOTH live execution is explicitly allowed
(Settings.live_execution_allowed: live mode + LIVE_TRADING_ENABLED + no kill
switch) AND the caller states the strategy's registry status as PROMOTED
(strategy/registry.py) -- a DRAFT/VALIDATED/REJECTED/RETIRED strategy that
runs in paper mode can never reach a real broker through this adapter.
"""

from __future__ import annotations

from config import Settings
from strategy.registry import STATUS_PROMOTED


class KiteExecutor:
    def __init__(self, settings: Settings, kite: object) -> None:
        self.settings = settings
        self.kite = kite

    def place_order(self, *, strategy_status: str | None = None, **kwargs: object) -> object:
        if not self.settings.live_execution_allowed:
            raise PermissionError("Live execution disabled: use PAPER mode")
        if strategy_status != STATUS_PROMOTED:
            raise PermissionError(
                f"Live execution requires a PROMOTED strategy (got {strategy_status!r}); "
                "paper-mode research strategies can never place a live order"
            )
        return self.kite.place_order(**kwargs)
