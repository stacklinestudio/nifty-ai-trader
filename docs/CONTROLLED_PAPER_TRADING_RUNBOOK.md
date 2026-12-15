# Controlled Paper-Trading Runbook (Windows laptop)

Audience: the operator running NIFTY AI Trader V2 on a Windows laptop. No programming needed.
Scope: **paper trading only**. Live-money trading is not part of any stage in this runbook and must
not be enabled. `LIVE_TRADING_ENABLED` stays `false`; `TRADING_MODE` stays `paper`.

Every stage below ends with a **written human approval**. Nothing advances automatically.
The stage criteria are proposals for the owner to approve before Stage 2 starts; once approved,
change them only by writing down the new rule *before* the next observation.

---

## 1. Machine prerequisites (check before every session)

| Item | Why | How to check |
|---|---|---|
| Laptop plugged in to power | a dead battery kills the session mid-trade | charger connected, battery icon shows charging |
| Sleep / hibernate **disabled 09:00–15:45 IST** | the app stops while the laptop sleeps; open positions go unsupervised | Settings → System → Power → "When plugged in, put my device to sleep after" = **Never** (for the session) |
| Stable home network | market data and Kite need it | open any website |
| **System clock synced** | every decision, freshness check and 15:15 forced exit uses timestamps | Settings → Time & language → Date & time → "Set time automatically" ON → **Sync now** |
| Disk space ≥ 5 GB free | tick capture files are large (about 0.6 GB per day) | File Explorer → This PC |
| No other copy of the app running | a process lock refuses a second copy | Task Manager → no second `python` running `main.py` |

## 2. Daily start (PowerShell)

Open **PowerShell** (not as administrator) and run, one line at a time:

```powershell
cd $HOME\Desktop\nifty-ai-trader
.\.venv\Scripts\Activate.ps1
python main.py health
```

### Kite login (once per trading day, before 09:00)

Kite access tokens expire every day. Use your own local token-exchange step (the private script
you keep outside Git) so that it writes the new `KITE_ACCESS_TOKEN` into `.env.local`.

- Log in to Kite in **your own browser** only.
- **Never** paste an API key, API secret, request token or access token into chat, email, a
  document, a screenshot, a Git commit, or any cloud-synced plain-text file.
- `.env.local` is git-ignored; keep it that way. Keep a copy of the *non-expiring* values (API key
  and secret) in a password manager, not in the repository.

### Pre-flight

```powershell
python main.py health-gate
```

Read the verdict:
- `READY`: continue.
- `BLOCKED` because of `kite_connection`: the Kite login did not work. Redo the login step. `start-day` will
  stop by itself if Kite is not connected; do not try to work around it.
- `BLOCKED` for another reason (for example option tick capture not yet started, or notifications not configured):
  note it in the day log. `start-day` continues; the reason is shown on the dashboard.

### Start the session

Stage 2 (observation, **no orders**). The Stage 2 baseline release is **`v2.0.0-paper-rc2`**. Check it out once
before the rehearsal (the working tree must be clean). `.env.local` must contain `KILL_SWITCH=true` and
`RESEARCH_SEALED_FROM=2026-12-21`, typed exactly. A malformed sealed date now stops startup with one
`configuration error:` line.

```powershell
git fetch --tags
git checkout v2.0.0-paper-rc2
```

Every Stage 2 morning:

```powershell
$env:KILL_SWITCH = "true"
$env:PYTHONUNBUFFERED = "1"
New-Item -ItemType Directory -Force logs | Out-Null
$log = "logs\stage2_$(Get-Date -Format yyyy-MM-dd).log"
cmd /c "python main.py start-day > `"$log`" 2>&1"
```

To watch the session, open a second window and run `Get-Content "logs\stage2_$(Get-Date -Format yyyy-MM-dd).log" -Wait -Tail 30`.

**Precedence (not a bug, do not rely on the file alone).** `main.py` loads `.env.local` *without* overriding
variables already set in the PowerShell window. `$env:KILL_SWITCH = "true"` is a harmless second layer, but a
stray `$env:KILL_SWITCH = "false"` left in a window silently wins over the file. **Mandatory check before
09:15:** the dashboard Command Center → *Application* block shows **`Kill switch: ON`**. If it shows OFF, stop the
session (Ctrl+C) and do not restart until it shows ON.

Stage 3 (controlled paper trading, normal limits):

```powershell
Remove-Item Env:KILL_SWITCH -ErrorAction SilentlyContinue
python main.py start-day
```

`start-day` starts the dashboard first, runs the health gate, archives instruments, starts option tick
capture, runs the trading scheduler until the session ends, and writes the day report into
`reports\generated\` (git-ignored). Leave the PowerShell window open all day.

**Rehearsal.** There is no `--dry` flag. The rehearsal before a first real session is one
Stage-2 session (`KILL_SWITCH=true`): the full live path runs, every order is refused with the audited
reason `emergency kill switch enabled`, and no paper order is placed.

## 3. What a healthy morning looks like

Open `http://127.0.0.1:8765/dashboard` on the laptop.

- Top bar: `PAPER TRADING`, market session `MARKET OPEN` after 09:15, connection badge hidden (LIVE).
- Command Center panel: the banner **`PAPER — DRAFT STRATEGIES (RESEARCH ONLY)`** (all six strategies are
  DRAFT; paper results are research evidence only). The System Health Gate row shows the verdict you saw at
  pre-flight. "Latest signal" and "Latest decision-ledger entry" timestamps advance during the session.
- Every analytics panel shows its own badge: `LIVE` is good; `STALE` means that panel's data has not
  refreshed; `DISCONNECTED` means the browser cannot reach the app; `NO_DATA` means nothing has been recorded
  yet (normal for Research/Review).
- Command Center → *Application* block: `Kill switch: ON` in Stage 2 (this is the **only** place the kill switch
  is shown); `Research sealed from: 2026-12-21`; `NSE holiday list: verified through 2026-12-31` (shown in red as
  `EXPIRED` once the date is past the maintained year; see section 12).
- Risk & Execution: daily loss limit 1,200, max 3 trades/day.

The confidence gate is **75**. The best confidence ever recorded live is **69.18**, so most days will show
signals and **no trade**. That is the correct behaviour, not a fault. Never lower the threshold to force a trade.

## 4. Dashboard access from a phone (optional)

By default the dashboard listens on **127.0.0.1 only** (this laptop), and links in Telegram/Discord
point to `127.0.0.1`, which opens only on the laptop itself.

Local-network access is an explicit opt-in. Add to `.env.local`:

```
DASHBOARD_BIND_HOST=0.0.0.0
DASHBOARD_ACCESS_TOKEN=<a random string of at least 24 characters>
```

Open `http://<laptop-LAN-IP>:8765/dashboard?token=<token>` once on the phone; the token is exchanged for a
cookie and removed from the address bar. Without a valid token of 24+ characters the app refuses LAN
binding and stays on 127.0.0.1.

Honest limits: traffic is **plain HTTP**, so anyone on the same Wi-Fi who can capture traffic could read the
token. Use it on your **home network only**, never on shared/public Wi-Fi, and never forward the port beyond
the router. Anything running on the laptop itself (including a local reverse proxy) is trusted without a token,
so never point a reverse proxy or tunnel at port 8765.

## 5. Failure responses

| Symptom | What to do |
|---|---|
| Kite login fails / `kite_connection` FAIL | Redo the Kite login. If it still fails, do not start the day; write "no session: Kite login" in the day log. |
| Dashboard shows `STALE` on market data, or "newest complete candle is stale" in the log | The feed stopped. The app already refuses to trade on stale data (it fails closed). Check Wi-Fi. If it persists past 10 minutes, stop the session (section 6) and note it. |
| Health gate `BLOCKED` (not Kite) | Note the reason. Stage 2/3 may continue; the gate is reported, not overridden. |
| AI provider down / timeout | Nothing to do. AI is advisory; trading decisions do not depend on it. |
| Laptop slept / Wi-Fi dropped mid-session | Wake it, reconnect, then restart (section 7). An open paper position is recovered from the database and supervised again; it is never closed twice. |
| Dashboard unreachable | Check the PowerShell window is still running. The dashboard failing never stops trading. Reload `http://127.0.0.1:8765/dashboard`. |
| "database is locked" in the log | Another program has the database open (for example a DB viewer). Close it. Never delete the `.lock` file while the app runs. |
| A second `start-day` refuses to start | A copy is already running. Use the existing window. |

## 6. Safe shutdown (including with an open position)

1. In the PowerShell window press **Ctrl+C** once and wait for the prompt.
2. An open paper position stays recorded in the database (`open_positions`) and is **not** closed by stopping.
3. The 15:15 IST forced exit only happens while the app runs. If you stop before 15:15 with an open position,
   restart before 15:15 so it is supervised and force-exited on time.

## 7. Restart

```powershell
cd $HOME\Desktop\nifty-ai-trader
.\.venv\Scripts\Activate.ps1
python main.py start-day
```

On restart the app resumes any open position first, restores today's trade count and realized P&L (the daily
limits are never reset by a restart), then continues scanning.

## 8. End-of-day checklist (after 15:45 IST)

```powershell
python main.py daily-reconcile                      # today; every line must say PASS; exit code 0
python main.py backup --dest D:\nifty-backups      # a folder OUTSIDE the project folder
python main.py restore-check --backup D:\nifty-backups\<backup file printed above>
```

- `daily-reconcile` is read-only. Any `FAIL` line: stop. Do not start the next session until the
  inconsistency is understood. Save the full output in the day log.
- `backup` writes a **new** timestamped file and a `.manifest.json` (SHA-256 + row counts) and never
  overwrites. `restore-check` restores into a temporary folder and verifies it; it never touches the live database.
- Copy the backup folder to a second disk. Also back up, outside Git: `data\private\` (RAW ticks, about 1.3 GB, then
  compare SHA-256 values with `docs\RAW_TICK_HASH_BASELINES.md`), the private candle CSVs, the Obsidian vault folder,
  and `.env.local` (in a password manager or encrypted location only, never in cloud-synced plain text).
- Record in the day log: health-gate verdict, signals count, max confidence, orders/fills/exits, reconcile
  result, backup SHA-256, anything unusual.

## 9. Rollout stages (proposed; the owner approves each transition in writing)

Live-money execution is out of scope at every stage and is not a stage.

| Stage | Entry criteria | Checklist / evidence | Exit criteria | Failure conditions |
|---|---|---|---|---|
| **0: Offline fixture validation** | this release | full pytest + ruff + adversarial tests green (see the audit report) | owner signs off the audit | any test or ruff failure |
| **1: Read-only historical replay** | Stage 0 approved | archive replay / `daily-backtest` run without errors; `daily-reconcile` PASS on replayed days | no unhandled exception; reconcile PASS | any error, any reconcile FAIL |
| **2: Market-data-only observation** | Stage 1 approved; named start Monday; sealed-holdout start date set | ≥ **5 consecutive sessions** with `KILL_SWITCH=true`; daily: health-gate verdict, tick-capture file + size, dashboard LIVE/STALE observed, `daily-reconcile` output, backup SHA-256 | no unhandled exception; health gate recorded each day; stale-feed events visible and correct; capture files present; reconcile PASS daily; **zero orders** | any order placed; any reconcile FAIL; missing day log |
| **3: Controlled paper trading** | Stage 2 approved | ≥ **10 sessions**, normal limits; daily reconcile; one kill/restart drill **with an open paper position** | reconcile PASS every day; every trade traceable signal → order → fill → exit → outcome → dashboard; no restart duplication; fills/costs consistent | duplicate order/close, reconcile FAIL, untraceable trade |
| **4: Extended paper soak** | Stage 3 approved | continue daily; count only real sessions | **20 independent real trading days** of recorded signals/sessions (the learning floor) | as Stage 3 |
| **5: Operational review** | Stage 4 complete | owner reviews the evidence | any scoring/threshold/strategy change goes through experiment → backtest → walk-forward → promotion **on forward data only** | — |

Zero trades in Stage 3 is a valid outcome. Report it honestly; do not lower thresholds.

## 10. Sealed forward holdout

The 2026-08-10 → 2026-09-04 archive holdout is **burned** (looked at once, read-only, unrecorded). From the
Stage-2 start date onward, all new data is genuinely unseen. Set `RESEARCH_SEALED_FROM=<Stage-2 start date>`
in `.env.local`, exactly `YYYY-MM-DD`, for example `2026-12-21`. Any other form (`21-12-2026`, `20261221`,
spaces, a trailing comment) stops every command at startup with one `configuration error:` line. The research
guard also refuses it on its own. `strategy-research` refuses any run that would use a day on or after the
sealed date, and any run that trains or selects on the burned days. Each refusal prints one
`strategy-research refused: …` line and exits 1. Unsealing is a human decision written down in advance.

## 12. Yearly maintenance: NSE holiday list

The calendar knows only the holidays listed in `data/calendar.py` (`NSE_TRADING_HOLIDAYS`), verified through
`HOLIDAY_LIST_VERIFIED_THROUGH` (today **2026-12-31**, with 2026-12-25 the only listed date). From **2027-01-01**,
an unlisted exchange holiday would be treated as a trading day. Republic Day 2027-01-26 is the first such risk.
The health gate prints a `WARNING: NSE holiday list only verified through …` line and the dashboard shows
`EXPIRED` in red. Neither blocks anything. Before each new year:
- add that year's dates from the official NSE trading-holiday circular, cross-checked with a second source;
- move `HOLIDAY_LIST_VERIFIED_THROUGH` forward;
- run the full test suite and tag a release.

Never guess dates. Until it is done, do not run on a known exchange holiday.

## 11. Incident escalation and rollback

- **Escalate** (stop the session and write it down) on: any reconcile FAIL, any duplicate order/close, a position
  that is open in the database but not on the dashboard (or the reverse), a CRITICAL Telegram/Discord message
  ("Failed to persist…"), or anything that looks like a live order.
- **Rollback a release:** stop the app; run `backup`; `git checkout <previous tag>`; start the app; run
  `daily-reconcile`. Never delete or edit database rows; trade, outcome and audit records are append-only and
  must be preserved across versions.
