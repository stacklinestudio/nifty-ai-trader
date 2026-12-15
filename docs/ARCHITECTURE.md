# V2 Architecture

V2 extends V1 rather than replacing it. Market-data and execution calculations remain deterministic. The `agents/`
package produces immutable structured opinions; `events/` records the workflow in append-only SQLite audit events.
`Orchestrator` detects directional conflict, runs adversarial validation, and sends every thesis to deterministic
`RiskAgent` veto before `PaperBroker` execution.

Trading path: `execution/scheduler.run_trading_day` -> `execution/live_context.build_live_context` (Kite fetch,
`data/historical.sanitize_live_candles`, features, regime, setup, `SignalEngine` threshold 75) -> `Orchestrator.run_cycle`
(agents, `IndependentTradeValidator`, `RiskAgent`, `ExecutionAgent`) -> `PaperBroker.place_order` -> `open_position`
(persisted in `open_positions`) -> `run_supervised` / `supervise_once` -> `_close_position` (exit fill, fill-based P&L,
session state, exit event, `PostTradeAgent` canonical `trade` outcome + learning records) -> dashboard analytics.

AI is optional and limited to structured, fact-grounded analysis through `ai/`. It cannot emit or execute orders.
`learning/` records hypotheses and requires historical, walk-forward, out-of-sample validation plus human approval
before promotion. `research/` is research-only (underlying proxy) and refuses runs that would tune on burned or
sealed holdout days. `ops/` holds read-only operator commands (`backup`, `restore-check`, `daily-reconcile`).
`monitoring/` serves the read-only dashboard (loopback by default).

The canonical closed-trade record is the MemoryStore `trade` record (`learning/trade_outcome.py`). The legacy `trades`
SQL table is never written by the live path. There is no migration framework; schema changes are additive
(`CREATE TABLE IF NOT EXISTS`, JSON payload keys) and no destructive migration exists.
