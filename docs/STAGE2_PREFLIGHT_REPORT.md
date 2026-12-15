# Stage 2 Operational Preflight Report

Release under test: commit `b21ba08a816912acf929602b5410c3622c970440`, annotated tag `v2.0.0-paper-rc1`.
Preflight run: 2026-12-15. Scope: **controlled PAPER trading only**. Live trading stays disabled.
This is an operational preflight, not a development piece: **no production-path file was changed**
(section 11 proves it). Stage 2 has **not** been started; it waits for the owner's written approval.

**Preflight verdict: READY FOR STAGE 2, subject to the owner actions in section 7.** Two items need a
decision before Mon 21 Dec: the trading-calendar defect (section 6.4, B.1/B.3) and the counted-session
definition (section 9.3).

---

## 1. Repository and release

| Check | Result |
|---|---|
| Branch | `feature/multi-agent-intelligence` |
| HEAD | `b21ba08a816912acf929602b5410c3622c970440` |
| HEAD equals origin | yes (`origin/feature/multi-agent-intelligence` = `b21ba08…`) |
| `v2.0.0-paper-rc1` | annotated tag object (`git cat-file -t` → `tag`), peels to `b21ba08…`; not moved |
| Working tree | clean; only ignored local items: `ee.py`, `NiftyAITrader/` (`git check-ignore -v` → `.gitignore:25 **/ee.py`, `.gitignore:26 NiftyAITrader/`) |
| `TRADING_MODE` (effective, `.env.local` loaded) | `paper` |
| `LIVE_TRADING_ENABLED` (effective) | `False`; `live_execution_allowed` = `False` |
| `SIGNAL_THRESHOLD` (effective) | `75.0` |
| `MAX_TRADES_PER_DAY` (effective) | `3` |
| Production execution broker | `PaperBroker` only (Piece 21 AST tests in `tests/test_execution_isolation.py`, part of the passing suite) |
| Risk limits / promotion rules since `5532244` | `git diff 5532244..HEAD --stat -- config.py agents/risk_agent.py strategy/ execution/paper_broker.py` → only `config.py` (+4: `RESEARCH_SEALED_FROM` setting) and `strategy/registry.py` (+21: banner/`promoted_strategy_ids` helpers). No limit, threshold, sizing or promotion value changed. |

Effective values were read by loading `.env.local` exactly as `main.py` does and printing only the values
above; `.env.local` itself was never opened or printed.

## 2. Backup and restore

Order followed exactly as A.3: backup 1 → restore-check 1 → DB hash → dry runs → `--record` runs →
reconcile → backup 2 → restore-check 2. Destination (owner's choice): `E:\nifty-ai-trader-backups\preflight_2026-12-15\`.

> **Note:** C: and E: are two partitions of the **same physical SSD** (one INTEL 1 TB disk). E: protects
> against accidental deletion in the repo, not against disk failure. Copy the folder to a USB drive.

| | Backup 1 (before records) | Backup 2 (after records) |
|---|---|---|
| Command | `python main.py backup --dest E:\…\db_backup_1` | `python main.py backup --dest E:\…\db_backup_2` |
| File | `nifty_ai_trader_backup_20261215T165708.db` (+ `.manifest.json`) | `nifty_ai_trader_backup_20261215T170315.db` (+ `.manifest.json`) |
| Backup SHA-256 | `17f8ea82cab683deca8302244b4e3becd4d56ca0c04c080b32153261b63dd97e` | `060232fa256ff84ae502dc3dd64903f96dc40afaa2f8e2c2712c400720bcef1e` |
| `integrity_check` / counts match / verified | ok / true / true (exit 0) | ok / true / true (exit 0) |
| Row counts in backup | audit 2190, signals 267, ledger 267, learning_memory 0, snapshots 436, others 0 | same, learning_memory 275 |
| `restore-check --backup <file> --day 2026-09-08` | PASS: SHA-256 matches manifest, integrity ok, counts match; recovery state: 0 open positions, no session state, 0 outcomes (exit 0) | PASS, same recovery state (exit 0) |
| Restore location | a new temp folder under `%TEMP%\nifty_restore_check_*` | same |
| Production DB SHA-256 unchanged by backup + restore-check | yes (`355ca934…`) | yes (`ffb5e8cf…`) |

Backup 1 has the same SHA-256 as the Piece 21 audit backup, as expected: no DB change in between.
Both backup files are kept.

Minor finding (reported, not fixed): `restore-check` leaves its restored copy in `%TEMP%`. The three copies made by
this preflight and by Piece 21 (`restored.db` only) were deleted afterwards.

## 3. RAW ticks, private CSVs and vault: copy and verify

Procedure: `Copy-Item` (copy, never move) of `data\private\` (RAW tick capture, both private CSV archives,
instrument archives, old backtest DBs) and the vault `NiftyAITrader\` to
`E:\nifty-ai-trader-backups\preflight_2026-12-15\private_copy\`, then `Get-FileHash -Algorithm SHA256` on every
source and every copy. The reusable script is saved next to the backups as `Copy-AndVerify.ps1`
(`powershell -ExecutionPolicy Bypass -File E:\nifty-ai-trader-backups\preflight_2026-12-15\Copy-AndVerify.ps1 -Dest E:\nifty-ai-trader-backups\<new-folder>`,
run from the repo root; it refuses a destination inside the repo or one that already exists). The per-file
results are in `private_copy\copy_verification.csv`.

Result: **45 files, 2,036,683,019 bytes, 0 mismatches.**

| File | Bytes | SHA-256 (source = copy) | Baseline (`docs/RAW_TICK_HASH_BASELINES.md`) |
|---|---|---|---|
| `nifty_option_ticks_2026-09-06.jsonl` | 0 | `e3b0c442…7852b855` | matches (empty) |
| `nifty_option_ticks_2026-09-07.jsonl` | 733,900,054 | `004203bfd6231282733eef97645d7a2d684c80e01aa1e3e7ec57fef5c5f34641` | **matches**; historically verified |
| `nifty_option_ticks_2026-09-08.jsonl` | 1,257,951,788 | `8e8064d4864980dfb4d0a7a5abb6e91a153f40b20927382d83cc61aeaa72b6fe` | **matches**; prospective baseline only |
| `nifty_index_minute_2025-09-05_to_2026-09-04_extended.csv` | 5,839,582 | `32c646b486b20caba0ca8d02c6e4c1ffa830f89c2185e9c0d46aa6e7655a56b6` | n/a |
| `nifty_index_minute_2026-07-06_to_2026-09-01.csv` | 992,653 | `0669ca6c8071edf3109552319d2df5c4975d325397091d2db9098d24bb229dcb` | n/a |
| Vault `NiftyAITrader\` | 23 files | all 23 match | n/a |

Originals unchanged afterwards (section 10). Environment frozen next to the backups: `python_version.txt`
(`Python 3.10.0`) and `pip_freeze.txt` (54 packages, from the project `.venv`, which is the interpreter on PATH).
`.env.local` was **not** copied; the owner keeps the Kite API key/secret in a password manager.

## 4. Evidence recording (the only authorised production writes)

Each command was first run **without** `--record` (with `--output` to a new file under `E:\…\evidence\`),
its summary checked, and only then run with `--record`.

| Step | Command | DB effect |
|---|---|---|
| dry run | `python main.py strategy-research --data data/private/nifty_index_minute_2025-09-05_to_2026-09-04_extended.csv --output E:\…\evidence\strategy_research_dryrun.json` | none (SHA-256 identical) |
| record | same `--data` + `--record --output E:\…\strategy_research_recorded.json` | `learning_memory` +7 (6 `strategy_research_holdout_access`, 1 `strategy_research_report`) |
| dry run | `python main.py learning-analysis --output E:\…\evidence\learning_analysis_dryrun.json` | none (SHA-256 identical; RAW 09-08 hash identical) |
| record | `python main.py learning-analysis --record --output E:\…\learning_analysis_recorded.json` | `learning_memory` +268 (1 `learning_analysis_report`, 267 `prediction_evaluation`) |

Expected and observed deltas matched exactly. Neither run made an AI call (`--ai` not used) and no
proposal was created.

What the recorded evidence says (read back from the DB):
- **Research** `srr-76ffc6a1176941f910494155aa42c614`, evidence class `HISTORICAL_ARCHIVE_EVIDENCE`, 248 trading days
  2025-09-05 → 2026-09-04, 1,128 trials, 7 walk-forward windows.
  - `underlying_proxy: true`, note: *"UNDERLYING PROXY: simulated index-point trades -- not option P&L; costs are
    assumptions."*
  - `burned_holdout_overlap`: 2026-08-10 → 2026-09-04, 20 days, *"Piece 18 real-archive final holdout, evaluated once
    read-only on 2026-12-14 (unrecorded)"*. Holdout `burned: true` for all six strategies.
  - All six strategies `OUT_OF_SAMPLE_FAILED` (out-of-sample mean −23.1 to −27.5 index points). Live confidence
    gate: 0 passed 75 (max 53.75).
- **Learning** `lrep-d1ee45b23599b57dd38356a5`: real closed trades 0; REAL_PRODUCTION evidence `NO_DATA`;
  HISTORICAL_ARCHIVE `INSUFFICIENT_DATA` (267 archive evaluations over 2 days: 128 correct / 139 incorrect).
- Evidence classes present in `learning_memory`: only `HISTORICAL_ARCHIVE_EVIDENCE` (plus the class-less
  holdout-access and analysis-report bookkeeping rows). **No fixture or simulated record**, nothing labelled
  real production.
- No threshold, strategy, risk or promotion value was changed (`git status` clean; section 1).

After recording: `daily-reconcile --day 2026-09-07` **PASS 9/9** (signals 105 = ledger 105, 0 orders) and
`--day 2026-09-08` **PASS 9/9** (162 = 162, 0 orders).

## 5. Sealed research boundary (`RESEARCH_SEALED_FROM=2026-12-21`)

Guard: `research/strategy_research.py::check_research_periods` (Piece 21), called by every `strategy-research` run.

Direct proof (fixture day lists, no DB, 7/7 as required):

| Case | Result |
|---|---|
| training + holdout ending **2026-12-18**, sealed 2026-12-21 | allowed |
| holdout touching **2026-12-21** | REFUSED: "1 day(s) on/after the sealed forward holdout start 2026-12-21" |
| training window touching 2026-12-21 (through 2026-12-22) | REFUSED (4 days) |
| any selection reaching 2027-01-15 | REFUSED (20 days) |
| training on the burned holdout 2026-08-10 → 2026-09-04 | REFUSED (9 days fall in the burned holdout) |
| training on a single burned day 2026-09-04 | REFUSED (1 day) |
| training to 2026-08-07, final holdout over the burned days (the Piece 18 shape) | allowed, reported `BURNED` (20 overlapping days) |

End to end through the real CLI and `Settings` (no `--record`):
- `RESEARCH_SEALED_FROM=2026-09-01` on the archive (which ends 2026-09-04): refused, exit 1, `SealedPeriodError: 4 day(s) on/after …`.
- `RESEARCH_SEALED_FROM=2026-12-21`: allowed, report stamps `sealed_forward_holdout_from = 2026-12-21` and
  reports the 20 burned days.
- Repo tests: `tests/test_strategy_research.py` (`test_burned_holdout_days_can_never_be_used_for_training_or_selection`,
  `test_the_sealed_forward_holdout_refuses_any_research_on_or_after_its_start`,
  `test_burned_period_matches_the_recorded_piece_18_holdout_dates`, …) pass in the full suite.

Findings (reported, not fixed):
- The value is compared as text with **no format check**. A typo such as `21-12-2026` makes the guard
  silently ineffective. Use exactly `RESEARCH_SEALED_FROM=2026-12-21` and confirm it with the command in section 8.
- The refusal surfaces as a Python traceback instead of a one-line message. It is cosmetic; the exit code is 1.

## 6. Stage 2 configuration and behaviour

### 6.1 Lines the owner adds to `.env.local` (by hand)

```
KILL_SWITCH=true
RESEARCH_SEALED_FROM=2026-12-21
```

Leave `LIVE_TRADING_ENABLED` and `TRADING_MODE` as they are; today they resolve to `False` and `paper`.
`KILL_SWITCH=true` is parsed as on (`config.py::_bool` accepts `1/true/yes/on`). I verified this with
environment values; with these lines `Settings` gives `kill_switch=True`, `research_sealed_from=2026-12-21`,
paper, live disabled, threshold 75.

**Precedence warning.** `main.py` calls `load_dotenv(".env.local")` without override, so a PowerShell
variable already set in the window **wins over** `.env.local`. `$env:KILL_SWITCH="true"` is a harmless second
layer, but a stray `$env:KILL_SWITCH="false"` would silently switch it off. Never set it to anything but
`true` during Stage 2. The mandatory morning check in section 8 catches this.

### 6.2 What happens with the kill switch on (evidence)

- **Order placement is blocked** in `agents/trading_agents.py:188` (RiskAgent: `"emergency kill switch enabled"`).
  Fixture run of the real loop on a market that clears 75: 0 orders, refusals audited, signals = ledger,
  `PAPER_ORDER_SENT + PAPER_FILL = 0`. This is `test_kill_switch_runs_the_full_live_path_but_places_no_order_and_audits_why`,
  re-shown in the preflight fixture run below.
- **The System Health Gate ignores the kill switch.** Its checks are `kite_connection, ai_provider,
  option_tick_capture, instrument_archive, data_completeness, notifications, risk_and_broker`. Gate verdict and failing
  checks were identical with `kill_switch=True` and `False` (fixture). The phrase "emergency kill switch is
  enabled" comes from `monitoring/health.py::check_health`. That is used **only** by `python main.py health`, which
  will report `safe_for_new_trades=False` in Stage 2. This is expected and is not a blocker.
- **`start-day` does not stop on a BLOCKED gate** (`main.py:652`). Only a failed `kite_connection` stops it (`main.py:648`).
  Fixture run of `start_day` with `KILL_SWITCH=true` and a realistic morning gate (Kite OK, BLOCKED only by
  `option_tick_capture`): printed "start-day CONTINUING despite a BLOCKED health gate", then archive OK, capture
  STARTED, scheduler ran 5 scans; 2 signals = 2 ledger rows; `RISK_REJECTED` reasons `emergency kill switch enabled`
  and `no candidate`; **0 paper orders or fills**.
- **Expect BLOCKED every Stage 2 morning.** The gate checks today's tick-capture file, and that does not exist until
  `start-day` starts the capture. `BLOCKED` with only `option_tick_capture` failing is normal. `BLOCKED` with
  `kite_connection` failing stops `start-day`: redo the Kite login.

### 6.3 Kill-switch proof gap (B.4)

From the real DB (read-only), all 2,190 audit rows: 438 cycles each of `MARKET_PREP_STARTED`, `SYSTEM_STARTED`,
`MARKET_RESEARCH_COMPLETE`, `TRADE_VALIDATED` and `RISK_REJECTED`. All **438** `RISK_REJECTED` carry exactly one
reason, **`no candidate`**. There were **0** `SIGNAL_CREATED` and **0** `TRADE_PROPOSED`. The 267 real signals have
confidence min 42.80 / median 56.73 / max **69.18**; **0 ≥ 75** (bands: <50: 71, 50–59: 122, 60–69: 74). Every real
signal stopped at the 75 signal threshold, before a trade candidate existed, so the risk agent never saw a thesis.

**The kill switch is proven by the fixture test `test_kill_switch_runs_the_full_live_path_but_places_no_order_and_audits_why`
and is unexercised on live data.** Stage 2 acceptance must report separately:
- (a) zero orders because no candidate reached the gate (`no candidate`);
- (b) zero orders because the kill switch refused (`emergency kill switch enabled`, counted).

Neither is a failure. The threshold stays at 75; nothing is lowered to produce (b).

Informational: all 267 historical `decision_ledger` rows carry `spot = atr = vwap = 0.0`. Current code writes
real values (checked in the fixture DB: spot 24080.4, ATR 4.86). The daily report flags any zero-spot row in
Stage 2.

### 6.4 TRADING CALENDAR DEFECT (B.1), owner decision required

Production code builds `NseCalendar()` with an **empty holiday set**: `main.py:326` (`run_scheduled_day`),
`main.py:462`, `main.py:628` (`start_day`), and `data/instrument_archive.py:233, 245, 277, 382`. The module's own
docstring (`data/instrument_archive.py:208`) records that holidays are not loaded. Fixture evidence (temp
dirs/DB, network blocked):

| Check | Production calendar | Calendar with 2026-12-25 |
|---|---|---|
| `is_trading_day(2026-12-25)` (Christmas, Friday) | **True** | False (2026-12-28: True) |
| `run_trading_day` on 25 Dec, Kite quote still from 24 Dec | **runs**: 12 scans to cut-off, **60 audit rows stamped REAL_PRODUCTION** (12 × 5 event types, all `no candidate`), 0 signals, 0 orders | `not_a_trading_day`, 0 rows |
| `validate_archive` for a 25 Dec instrument archive | **valid** | invalid: "not a real NSE trading day" |
| Gap check on Mon 28 Dec (archives 18, 21–24 Dec) | **"missing archive for 2026-12-25"** | none |

Consequences:
- (a) If `start-day` were run on 25 Dec it would also:
  - start tick capture against a closed market;
  - write instrument archive and Obsidian daily notes for that day;
  - generate a day report for a non-trading day;
  - send the usual notifications.

  Signals are unlikely, because the stale quote fails closed. The audit rows and the day report would still
  pollute the per-day evidence.
- (b) On **Mon 28 Dec**, `start-day`'s archive step runs `check_and_notify_missing_archive` and sends a
  Discord/Telegram **WARNING "instrument archive missing for 2026-12-25"**. The day report shows
  `GAP: missing archive for 2026-12-25`. This is a **false alarm**. It does **not** block the health gate: the
  `instrument_archive` gate check validates only the newest archive file, which will be 24 Dec, and that file is
  valid. 28 Dec runs normally.

Operational workaround until B.3 is approved: **do not run anything on Fri 25 Dec**. On 28 Dec, expect and log the
false missing-archive warning. Counted sessions: Mon 21, Tue 22, Wed 23, Thu 24, Mon 28 Dec.

Related (not a holiday issue): the newest instrument archive on disk is **2026-09-08**. On Mon 21 Dec the gap check will
report "missing archive for 2026-12-18" and notify, **unless the rehearsal runs on Fri 18 Dec** and writes that
day's archive (fixture: with an 18 Dec archive the 21 Dec gap check is clean). This is one more reason to rehearse
on **Fri 18 Dec** rather than Thu 17.

B.3, which needs written approval: a separate, minimal, test-first "NSE holiday list" change. It would load the
official NSE 2026 holiday list, cross-checked against a second source, into the production calendar, with tests:
25 Dec is not a trading day, 28 Dec is, and a holiday is never reported as a missing archive. It would then be
tagged `v2.0.1-paper-rc2` after the full suite passes, and the affected preflight steps re-run. Not done.

## 7. Outstanding conditions

| # | Condition | Status after preflight | Owner action |
|---|---|---|---|
| C1 | Eligibility option | open | approve Option B (recommended) or choose A/C |
| C2 | Stage 2 not yet run | open | rehearsal Fri 18 Dec, then 5 counted sessions |
| C3 | Backups proven | **done**: 2 DB backup + restore-check runs; RAW/CSV/vault copied, 0 mismatches | copy `E:\nifty-ai-trader-backups\` to a USB drive (same-disk note) |
| C4 | Sealed holdout | guard proven (section 5) | add `RESEARCH_SEALED_FROM=2026-12-21` to `.env.local` |
| C5 | LAN dashboard plain HTTP | unchanged | keep loopback (default) |
| C6 | Dependencies (89 advisories) | **frozen** for Stage 2 (`pip_freeze.txt`); no install/upgrade | separate upgrade piece after Stage 2, before Stage 3, then 2 re-observation sessions |
| C7 | Evidence on record | **done** (section 4) | none |
| new | Calendar defect (B.1) | reported | approve or decline B.3; never run on 25 Dec |
| new | `KILL_SWITCH=true` | not yet in `.env.local` | add line; morning check |
| new | Logs only go to the console | no log file exists | use the capture command in section 8 |

## 8. Each Stage 2 day: exact PowerShell commands

Before 09:00, in a normal (non-admin) PowerShell window. Check the machine prerequisites in the runbook first: power,
sleep disabled, clock synced, ≥ 5 GB free.

```powershell
cd $HOME\Desktop\nifty-ai-trader
.\.venv\Scripts\Activate.ps1
# 1. Kite login with your private token-exchange step (writes KITE_ACCESS_TOKEN into .env.local).

# 2. Safety values (prints only these values; must show paper / False / True / 75.0 / 2026-12-21)
python -c "from dotenv import load_dotenv; load_dotenv('.env.local'); load_dotenv('.env'); from config import Settings; s=Settings(); s.validate(); print('TRADING_MODE', s.trading_mode, '| LIVE_TRADING_ENABLED', s.live_trading_enabled, '| KILL_SWITCH', s.kill_switch, '| SIGNAL_THRESHOLD', s.signal_threshold, '| RESEARCH_SEALED_FROM', s.research_sealed_from)"
#    If KILL_SWITCH is not True: STOP. Do not start the session.

# 3. Start the session, with a log file (logs\ is git-ignored)
$env:KILL_SWITCH = "true"
$env:PYTHONUNBUFFERED = "1"
New-Item -ItemType Directory -Force logs | Out-Null
$log = "logs\stage2_$(Get-Date -Format yyyy-MM-dd).log"
cmd /c "python main.py start-day > `"$log`" 2>&1"
```

Leave that window open until the session finishes, after 15:30. To watch the session, open a **second**
PowerShell window:

```powershell
cd $HOME\Desktop\nifty-ai-trader
Get-Content "logs\stage2_$(Get-Date -Format yyyy-MM-dd).log" -Wait -Tail 30
```

Then:
- **Mandatory before 09:15:** open `http://127.0.0.1:8765/` and confirm **"Kill switch: ON"**. The row is in the
  Command Center panel's *Application* block (`monitoring/dashboard_analytics.py:678`), not in a separate Risk &
  Execution row. If it shows OFF, close the first window (Ctrl+C) and do not restart until it shows ON.
- Health gate: the first lines of the log show `System Health Gate: …`. `BLOCKED` with only `option_tick_capture`
  failing is normal (section 6.2). If `kite_connection` fails, `start-day` stops: redo the login and start again.
- `cmd /c … 2>&1` keeps the JSON log clean. `Tee-Object` in Windows PowerShell 5.1 inserts
  `NativeCommandError` noise into the file; I tested both on this machine.
- **Never on Fri 25 Dec.** Mon 28 Dec: the "instrument archive missing for 2026-12-25" warning is the known
  false alarm.

## 9. Daily reconciliation and daily report

### 9.1 After 15:30, once the start-day window has finished

```powershell
cd $HOME\Desktop\nifty-ai-trader
.\.venv\Scripts\Activate.ps1
$day = Get-Date -Format yyyy-MM-dd
python main.py daily-reconcile --day $day          # item 1: must print PASS (0 failed); exit code 0
```

### 9.2 Items for the evening report, each mapped to an existing read-only source

| # | Item | Source |
|---|---|---|
| 1 | daily reconciliation | `python main.py daily-reconcile --day $day`, full output |
| 2 | dashboard summary | during the session: `http://127.0.0.1:8765/`, Command Center and Risk & Execution panels (screenshot), or `Invoke-RestMethod http://127.0.0.1:8765/api/analytics/command \| ConvertTo-Json -Depth 8`. The dashboard stops when `start-day` exits, so capture it before 15:30 or from the day report. |
| 2b | day report | `reports\generated\day_<YYYY-MM-DD>_live_session_report.md` |
| 3, 4, 5, 6 (partly), 8 | signal count; confidence min/median/max, bands and ≥75 count; `RISK_REJECTED` by reason, split into (a) `no candidate` and (b) `emergency kill switch enabled`; zero-spot ledger rows; tick capture file and size; capture gaps; `PAPER_ORDER_SENT + PAPER_FILL` | read-only snippet in 9.4 (opens the DB with `mode=ro`) |
| 6 | stale feed / data warnings | `Select-String -Path "logs\stage2_$day.log" -Pattern 'stale\|unavailable\|gap\|WARNING' \| Measure-Object` (count), and paste the distinct messages |
| 7 | exceptions and errors | `Select-String -Path "logs\stage2_$day.log" -Pattern '"level": "ERROR"\|Traceback\|Exception'` |

No new committed command is needed. A committed `stage2-daily-report` command would be a convenience only; it is
listed as an optional owner decision, not done.

### 9.3 Proposed definition of a COUNTED session (owner may edit before 21 Dec)

A session counts only when all of the following hold:
- Kite login succeeded before 09:00, and the health-gate verdict is recorded (log lines).
- The `start-day` window was running before 09:15, with no unexplained log gap longer than 5 minutes until 15:30.
- There is no unhandled exception (item 7 is empty, or each line is explained).
- The tick capture file exists with plausible size: 0.7–1.3 GB on the two recorded days.
- Signals = decision-ledger rows.
- `PAPER_ORDER_SENT + PAPER_FILL = 0`.
- `daily-reconcile` is 9/9 PASS.
- The dashboard was LIVE during the session and correct after close.
- The day report was generated.

A session lost to sleep, Wi-Fi or a failed Kite login is **INTERRUPTED**: not counted, and repeated. No code,
threshold, scoring or risk change is allowed between the first and last counted session. A forced production-path
change restarts the count on the new tag unless the owner approves otherwise in writing.

Rehearsal (not counted): **Fri 18 Dec** with `KILL_SWITCH=true`, the same commands. Its signals are real production
evidence and count toward the 20-day learning floor. It falls before the sealed date, so it is not sealed. Stage 3
gate (B.9) requires the owner's written approval after reviewing all of the following:
- five PASS reconciliations;
- data reliability;
- kill-switch behaviour, using the (a)/(b) split;
- dashboard accuracy;
- two backup + restore-check runs (this preflight, plus one during Stage 2);
- no unexpected behaviour.

Stage 3 never authorises live money.

### 9.4 Read-only daily snippet (copy-paste; set `$day`)

```powershell
$day = "2026-12-21"   # <-- the session date
@'
import collections, json, sqlite3, sys
from pathlib import Path
day = sys.argv[1]
c = sqlite3.connect("file:nifty_ai_trader.db?mode=ro", uri=True)   # READ-ONLY
like = day + "%"
conf = sorted(r[0] for r in c.execute("SELECT confidence FROM signals WHERE timestamp LIKE ?", (like,)))
ledger = c.execute("SELECT COUNT(*) FROM decision_ledger WHERE timestamp LIKE ?", (like,)).fetchone()[0]
print(f"[3] signals={len(conf)}  decision_ledger={ledger}")
if conf:
    bands = collections.Counter("<50" if x < 50 else "50-59" if x < 60 else "60-69" if x < 70 else "70-74" if x < 75 else ">=75" for x in conf)
    print(f"[4] confidence min={conf[0]:.2f} median={conf[len(conf)//2]:.2f} max={conf[-1]:.2f}  >=75: {sum(x >= 75 for x in conf)}")
    print("    bands:", dict(sorted(bands.items())))
types = dict(c.execute("SELECT event_type, COUNT(*) FROM audit_events WHERE timestamp LIKE ? GROUP BY 1", (like,)))
print("    audit events by type:", types)
reasons = collections.Counter()
for (o,) in c.execute("SELECT output_summary FROM audit_events WHERE event_type='RISK_REJECTED' AND timestamp LIKE ?", (like,)):
    try:
        reasons.update(json.loads(o).get("reasons", []))
    except (ValueError, AttributeError):
        reasons[o[:80]] += 1
ks = reasons.get("emergency kill switch enabled", 0)
nc = reasons.get("no candidate", 0)
print(f"[5] RISK_REJECTED reasons: {dict(reasons)}")
print(f"    (a) no candidate reached the gate: {nc}   (b) refused by kill switch: {ks}")
zero_spot = sum(1 for (p,) in c.execute("SELECT payload FROM decision_ledger WHERE timestamp LIKE ?", (like,)) if json.loads(p).get("spot") in (0, 0.0, None))
print(f"[6] ledger rows with spot=0/None: {zero_spot}")
cap = Path("data/private/option_tick_capture")
segs = sorted(cap.glob(f"nifty_option_ticks_{day}*.jsonl"))
print("    tick capture:", [(s.name, f"{s.stat().st_size/1e6:.1f} MB") for s in segs] or "MISSING")
gp = cap / f"capture_gaps_{day}.json"
print("    capture gaps:", len(json.loads(gp.read_text(encoding="utf-8"))) if gp.exists() else 0)
orders = sum(types.get(t, 0) for t in ("PAPER_ORDER_SENT", "PAPER_FILL"))
print(f"[8] PAPER_ORDER_SENT + PAPER_FILL = {orders}   {'OK (zero)' if orders == 0 else '*** NOT ZERO -- STOP AND REPORT ***'}")
'@ | python - $day
```

I tested the snippet on 2026-09-08 and the production DB SHA-256 was unchanged. It printed: signals 162 = ledger 162;
confidence 42.80 / 57.38 / 69.18, 0 ≥ 75; `RISK_REJECTED` `no candidate` 277, kill switch 0; tick capture 1258.0 MB;
gaps 0; orders 0.

During Stage 2 there is one more backup and restore-check (B.9), for example on Wed 23 Dec after 15:30:
`python main.py backup --dest E:\nifty-ai-trader-backups\stage2_db`, then
`python main.py restore-check --backup <file printed above> --day <that day>`.

## 10. Integrity before and after

DB tables are counted with `mode=ro`. "Pre-existing rows identical" means a SHA-256 over every row with
`rowid ≤ the before max rowid`, ordered by rowid, compared before and after.

| Item | Before (start of preflight) | After DB operations | After full suite (final) | Expected |
|---|---|---|---|---|
| `audit_events` | 2190 | 2190, rows identical | 2190, identical | unchanged |
| `signals` | 267 | 267, identical | 267, identical | unchanged |
| `decision_ledger` | 267 | 267, identical | 267, identical | unchanged |
| `learning_memory` | 0 | **275** (+7 research, +268 learning) | 275, identical | +275 only |
| `daily_metrics` / `trades` / `open_positions` | 0 / 0 / 0 | 0 / 0 / 0 | 0 / 0 / 0 | unchanged |
| `snapshots` / `counterfactual_records` / `strategy_runs` / `demo_live_position` | 436 / 0 / 0 / 0 | same, identical | same, identical | unchanged |
| DB `integrity_check` | ok | ok | ok | ok |
| DB file SHA-256 | `355ca934…10a7686` | `ffb5e8cf…46b2796e` (changed only by the two `--record` runs) | `ffb5e8cf…46b2796e` (unchanged by tests) | = after records |
| RAW 2026-09-07 | `004203bf…5f34641` | same | same | unchanged |
| RAW 2026-09-08 | `8e8064d4…aa72b6fe` | same | same | unchanged |
| CSV extended | `32c646b4…7655a56b6` | same | same | unchanged |
| CSV 07-06→09-01 | `0669ca6c…bb229dcb` | same | same | unchanged |
| `reports/generated/` (3 files: names, sizes, mtimes, hashes) | `ddd5b79a…` | same | same | unchanged |
| Vault `NiftyAITrader/` (23 files) | `b17f6ef7…` | same | same | unchanged |

Every delta matched the A.2 expectation table; there was no unexpected delta. `health-gate` was not run by me,
because it contacts Kite and the notification services.

## 11. Tests, lint and diff

- Full suite: **1319 passed in 761.92s, 0 failed, 0 skipped** (JUnit: tests=1319 failures=0 errors=0 skipped=0). A first attempt stopped at 70% with no pytest summary, because the tool run was cut off at its ~10-minute limit (the suite takes ~12.7 min); it was rerun in full. No test touched production data (section 10, final column).
- Ruff: `All checks passed!` (ruff 0.16.4).
- `git diff v2.0.0-paper-rc1..HEAD --stat`: only `docs/STAGE2_PREFLIGHT_REPORT.md` (this file); no production-path file changed
- Tag `v2.0.0-paper-rc1` unchanged; no rc2 (B.3 not approved).

## 12. Owner decisions before Stage 2

1. **Calendar (B.1/B.3):** approve the minimal "NSE holiday list" change (rc2, full suite, re-run the affected steps),
   **or** proceed on rc1 with the workaround: never run on 25 Dec, and log the false 28 Dec warning.
2. **Counted-session definition (9.3):** accept or edit it before Mon 21 Dec.
3. **Rehearsal date:** Fri 18 Dec (recommended; also clears the 21 Dec archive-gap warning) or Thu 17 Dec.
4. **Eligibility option (C1):** B recommended.
5. Optional: a committed read-only `stage2-daily-report` command (not needed; the 9.4 snippet covers it).
