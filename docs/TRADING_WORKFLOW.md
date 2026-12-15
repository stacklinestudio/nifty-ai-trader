# Trading Workflow

`python main.py start-day`: dashboard, System Health Gate (a failed Kite connection stops the day; any other BLOCKED
reason is reported and the day continues), instrument archive, option tick capture, then the scheduler. From 09:15 the
scheduler re-scans for a candidate; a candidate needs confidence >= 75 from all available inputs, independent
validation, and deterministic `RiskAgent` approval (fresh data, market open, daily trade/loss limits, risk budget,
kill switch off) before a PaperBroker fill. While a position is open, scanning pauses and supervision handles
target, (trailed) stop, thesis invalidation and the 15:15 forced exit. At most `MAX_TRADES_PER_DAY` (3) entries per
day and `MAX_DAILY_LOSS` (1,200) realized loss. Lack of fresh data, a conflicting thesis, validation rejection, or a
risk veto means **NO TRADE**. After the session: day report, `daily-reconcile`, `backup` (see the runbook).
