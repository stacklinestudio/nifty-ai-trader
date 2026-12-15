# Limitations and safety boundaries

- Kite authentication follows its supported request-token flow. This project does not automate Zerodha credentials
  or browser login.
- Kite access, historical candles, option-chain fields, and live quotes require a valid Kite Connect subscription,
  permissions, and documented API use. No external market values are fabricated when unavailable.
- Public/free data may be delayed, incomplete, rate-limited, or unavailable. It is treated as optional context,
  never as guaranteed real-time data.
- Paper fills model one tick of adverse slippage and an estimated cost rate. They do not model queue position,
  rejected orders, partial fills, taxes or live liquidity. Realized P&L is computed from the PaperBroker's own entry
  and exit fills and both legs' estimated costs (Piece 20).
- Backtests and research are **underlying-index proxies**, not option P&L. All six setups failed out of sample on
  the archive (Piece 18). The archive holdout 2026-08-10 -> 2026-09-04 is **burned**. No strategy has evidence
  for live deployment.
- Evidence today: **zero production paper trades**, 267 real signals over 2 trading days (2026-09-07/08), best live
  confidence 69.18 versus the 75 threshold. The learning floor (20 independent trading days / 20 trades) is not met.
- All six registered strategies are DRAFT. Registry eligibility is recorded as evidence and does **not** gate paper
  orders; every paper surface is labelled `PAPER — DRAFT STRATEGIES (RESEARCH ONLY)`.
- The default mode is paper. The dormant live adapter refuses every order unless live execution is explicitly
  allowed (`TRADING_MODE=live`, `LIVE_TRADING_ENABLED=true`, no kill switch) **and** the strategy is PROMOTED; no
  production module imports it. Live trading is out of scope.
- The NSE calendar is conservative; maintain holiday data before unattended scheduling.
- `OptionSelector` filters option expiries against the real wall clock; ExecutionAgent order timestamps and canonical
  outcome record timestamps use the wall clock.
