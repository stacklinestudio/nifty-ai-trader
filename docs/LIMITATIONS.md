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
- NSE holidays: the calendar lists only **2026-12-25** (`data/calendar.py`, verified through 2026-12-31; the
  official circular could not be fetched on 2026-12-15, so the date rests on secondary sources). Earlier 2026 holidays
  are not listed; that matters only for replays. From 2027-01-01 every weekday counts as a trading day until the 2027
  list is added; the health gate and dashboard warn loudly but do not block. **Yearly task:** add the next year's
  dates from the NSE circular before 1 January (runbook section 12).
- Session provenance (Piece 22): a scheduled session is stamped REAL_PRODUCTION only when it is paper mode, not a
  dry run, on an NSE trading day, with a configured access token and a genuine `kiteconnect.KiteConnect` client.
  This is an honesty guard against accidents, not cryptographic proof. A deliberate caller with the real client
  class on a trading day could still obtain the stamp.
- The kill switch has been proven only on fixture data. It is unexercised on live data until a ≥ 75 candidate
  genuinely occurs. The threshold is never lowered to exercise it.
- No log file by default: logs go to the console (stderr). The runbook's start command redirects them to `logs\`.
- `OptionSelector` filters option expiries against the real wall clock; ExecutionAgent order timestamps and canonical
  outcome record timestamps use the wall clock.
