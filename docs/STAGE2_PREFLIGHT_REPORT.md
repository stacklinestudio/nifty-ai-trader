# Stage 2 Operational Preflight Report

Release under test: commit `b21ba08a816912acf929602b5410c3622c970440`, annotated tag `v2.0.0-paper-rc1`.
Preflight run: 2026-12-15. Scope: **controlled PAPER trading only**. Live trading stays disabled.
This is an operational preflight, not a development piece: **no production-path file was changed**
(section 11 proves it). Stage 2 has **not** been started; it waits for the owner's written approval.

**Preflight verdict: READY FOR STAGE 2, subject to the owner actions in section 7.** Two items need a
decision before Mon 21 Dec: the trading-calendar defect (section 6.4, B.1/B.3) and the counted-session
definition (section 9.3).

> **Update, Phase 2 Piece 22 (RC2).** The owner approved the calendar correction (B.3), eligibility Option B,
> dashboard on this machine only, rehearsal **Fri 2026-12-18**, Stage 2 from **Mon 2026-12-21**, and
> `RESEARCH_SEALED_FROM=2026-12-21`. RC2 corrects four items found by this preflight (section 0). **The Stage 2
> baseline is now `v2.0.0-paper-rc2`**; RC1 (`b21ba08`) is unchanged and still tagged. Sections 1–12 below are the
> original RC1 preflight; where RC2 changes them, section 0 says so.

---

## 0. Piece 22: RC2 corrections

### 0.1 Fixture provenance: root cause and the 60 records

**Where the 60 records are.** Only in a scratch fixture DB created by the preflight's evidence script (a temp
folder outside the repo; `xmas_prod/paper.db`). The production DB never held them. Production counts and
hashes were identical before and after this piece (section 0.6), and the preflight's own integrity table showed
no audit-row change (2190 before and after). The temp DB is left as is.

**What they actually are (correction to section 6.4).** I read every row of that DB: **no row contains
`REAL_PRODUCTION`**. `audit_events` has no evidence-class column (`event_id, timestamp, agent, event_type,
input_summary, output_summary, confidence, source, strategy_version`). The evidence class is written in exactly
one place: the closed-trade outcome payload (`agents/trading_agents.py:564-565`, `PostTradeAgent`). No trade closed
on the simulated 25 Dec, so nothing was stamped. The preflight phrase "60 audit rows stamped REAL_PRODUCTION" was
inaccurate. The accurate version: the preflight script deliberately built its Orchestrator with the REAL class, to
show what `main.py` would do, and that Orchestrator would have stamped any trade it closed. No correction record
is needed (A.4), and no new `daily-reconcile` check was added, because nothing was written to production.

**Root cause (plain language).** In RC1, `main.py:325` (`run_scheduled_day`) built the session Orchestrator with
`evidence_class=REAL_PRODUCTION_EVIDENCE` as a **constant**. The stamp was a label on the entry point, not a
conclusion about the session. A stub market client, a holiday, or a test harness that reached that function would
all have been stamped "real". `validate_evidence_stamp` (`learning/evidence_provenance.py:40-46`) checks only that
the value is a legal class name, not that it is deserved. That is why a fixture "passed the provenance checks":
there was no check, only a spelling test. Confirmed on a clean RC1 worktree: `main.py` contains
`evidence_class=REAL_PRODUCTION_EVIDENCE`.

**Fix (RC2).** `main.py::resolve_session_evidence_class(settings, calendar, kite, now, *, dry_run=False)` returns
REAL_PRODUCTION only when **all** of these hold:
- paper mode;
- not a dry run;
- the wall-clock date is an NSE trading day per the holiday-aware calendar;
- a Kite access token is configured;
- `kite` is an instance of the real `kiteconnect.KiteConnect` class.

Otherwise it returns `None` (no stamp, i.e. INSUFFICIENT_EVIDENCE) and logs one
`session_evidence_not_real_production reasons=…` line naming every unmet condition. `run_scheduled_day` now passes
that conclusion. Explicit fixtures still pass TEST_FIXTURE or SIMULATED as before.

**What this does not prove.** It is an honesty guard against accidents, not cryptographic proof. A deliberate caller
with the real client class on a trading day could still obtain the stamp. A stamp also says nothing about whether
the market data that day was good; that is `daily-reconcile`'s and the daily report's job.

**Every Orchestrator / evidence path**

| Path | Stamp in RC1 | Stamp in RC2 | Test |
|---|---|---|---|
| `main.py::run_scheduled_day` (`start-day`, `run`) | **REAL_PRODUCTION, always** | REAL only if the resolver's five conditions hold, else none | `test_run_scheduled_day_with_a_stub_market_client_is_not_stamped_real`, `test_run_scheduled_day_passes_whatever_the_resolver_concludes`, resolver tests (genuine → REAL; stub client, no client, 25 Dec, Saturday, dry run, no token, live mode → none) |
| `main.py::paper_dry_run` (`paper`, `agents`) | none | none | AST table test |
| `backtest/daily_backtest.py` (`dry_run=True`) | SIMULATED | SIMULATED | AST table test |
| `demo/demo_trade.py` | SIMULATED | SIMULATED | AST table test, Piece 16 tests |
| Tests calling `run_scheduled_day` (`test_obsidian_wiring`, `test_live_status_server`; `test_process_lock` replaces it) | REAL (in their tmp DBs; none closes a trade) | resolver decides: none for any stub or missing client | full suite |
| Tests calling `run_trading_day` / `start_day` / `Orchestrator` directly (`test_scheduler`, `test_start_day`, `test_live_context`, `test_supervision_quote_symbol`, `test_e2e_paper_lifecycle`, …) | what they pass: SIMULATED for `dry_run=True` (most test call sites), TEST_FIXTURE where passed explicitly, none otherwise | unchanged | full suite |

`test_every_production_orchestrator_construction_has_its_expected_stamp` pins this table. It also requires that
the REAL constant appears in exactly one `main.py` function, the resolver.

**Downstream influence (A.5), from the code.**

| Consumer | Reads the stamp? | Could a wrongly stamped record have influenced it? |
|---|---|---|
| Learning analysis: trade evaluations, `real_closed_trades`, per-class data sufficiency (the 20-day / 20-trade floor) | yes (`learning/learning_evidence.py:69`, `learning/learning_analysis.py:203-209`) | **Yes in principle**: a wrongly stamped closed trade would have counted as real. In fact no production trade exists (0 outcomes), so nothing was influenced. Unstamped records count as INSUFFICIENT and are excluded (tested). |
| Calibration and pattern discovery | through the same per-class trade evaluations | same as above; actual influence none |
| Strategy research | no: its class comes from the data snapshot (`research/strategy_research.py:200-210`; the CSV is HISTORICAL_ARCHIVE) | no |
| Promotion evidence / registry | no: `promotion_evaluation` records from backtests; status needs a recorded `human_approved` decision regardless | no |
| Dashboard "real closed trades" | yes (`monitoring/dashboard_analytics.py:1043`) | in principle yes; actual 0 |

### 0.2 Christmas holiday calendar

Source: the official NSE circular (`nsearchives.nseindia.com`) **could not be fetched**; both attempts timed out.
Web search results quoting secondary sources (Dhan, Angel One, Kotak Neo) agree that Friday 2026-12-25 is an
NSE equity / F&O holiday and that trading resumes Monday 2026-12-28. One result (Outlook Business) misstated the
weekday, so it was not relied on. Following B.1, RC2 ships **2026-12-25 only**. No
other 2026 date is listed, and none was guessed.

- `data/calendar.py`: `NSE_TRADING_HOLIDAYS = {2026-12-25: "Christmas"}`, `HOLIDAY_LIST_VERIFIED_THROUGH =
  2026-12-31`. The default `NseCalendar()` is now holiday-aware, so every consumer inherits it: `main.py`
  (×3), `instrument_archive` (×4), `validate_archive`, `find_missing_previous_archive`, the scheduler and the
  health gate. An explicit `NseCalendar(holidays=…)` still overrides.
- Proven with tests:
  - 25 Dec is not a trading day; 24, 28, 21 Dec and the recorded 2026-09-07 and 2026-09-08 are.
  - On Mon 28 Dec the expected previous archive is **Thu 24 Dec** (`NO_GAP`), so the false "missing archive for
    2026-12-25" warning is gone.
  - A 25 Dec archive is rejected ("not a real NSE trading day").
  - `run_trading_day` on 25 Dec returns `not_a_trading_day` without a single context fetch or sleep, and writes
    0 signals, ledger rows or audit rows.
  - `start_day` on 25 Dec skips capture, so no day report is produced.

  Honest remainder: on a holiday `start-day` still starts the dashboard, runs the health gate, and attempts the
  instrument archive, which the validator then rejects as "not a real NSE trading day" with a failure
  notification. **Do not run anything on 25 Dec.**
- Year boundary (B.3): `holiday_list_coverage_warning()`. From 2027-01-01, `health-gate`/`start-day` print
  `WARNING: NSE holiday list only verified through 2026-12-31 …`, without changing the verdict (tested). The
  Command Center *Application* block shows `NSE holiday list: EXPIRED — …` in red. The yearly task is in
  `docs/LIMITATIONS.md` and runbook section 12. 2027 dates were not guessed; Republic Day 2027-01-26 is the first at
  risk.
- Left alone (B.4): the newest instrument archive is 2026-09-08, so Mon 21 Dec will warn "missing archive for
  2026-12-18" unless the **Fri 18 Dec rehearsal** writes that day's archive.

### 0.3 Kill switch at the execution boundary (fixture grade)

Real data cannot produce this test: the best real confidence is 69.18, below 75, and the threshold is untouched.
All boundary tests are fixture data stamped TEST_FIXTURE. **The kill switch remains unexercised on live data until a
≥ 75 candidate genuinely occurs.**

| C.2 item | Test | Result |
|---|---|---|
| (i) qualifying thesis, validation APPROVE, fresh data, market open, `KILL_SWITCH=true` | `test_risk_agent_refuses_a_fully_qualifying_trade_with_only_the_kill_switch_reason` | rejected with reasons **exactly** `["emergency kill switch enabled"]`; same context with the switch off → approved, no reasons |
| (ii) handler calls `PaperBroker.place_order` zero times | `test_kill_switch_blocks_a_qualifying_candidate_at_the_execution_boundary` (spy on the real method) | 0 calls, `result.order is None`, broker `orders == {}`, 0 `open_positions` rows, 0 `PAPER_ORDER_SENT`/`PAPER_FILL` |
| (iii) refusal audited; signal and ledger still written; TEST_FIXTURE | same test, plus `test_live_pipeline_boundary_signal_and_ledger_are_recorded_and_only_the_switch_decides[True]` (through the real `build_live_context`, confidence ≥ 75) | one `RISK_REJECTED` with only the kill-switch reason; `SIGNAL_CREATED` and `TRADE_PROPOSED` audited; **1 signal row and 1 decision-ledger row**; orchestrator stamp TEST_FIXTURE |
| (iv) mutation control | `test_mutation_control_…places_exactly_one_paper_order` and the `[False]` case | identical fixture with the switch off: exactly **one** `place_order("…", "BUY", …)` call and one paper order, so both tests can fail |
| (v) structure | Piece 21 `tests/test_execution_isolation.py` (reused), plus `isinstance(execution_agent.paper_broker, PaperBroker)` | `kite_executor` is imported by no production module; only `PaperBroker` receives order calls |
| (vi) switch set while a position is open | `test_setting_the_kill_switch_never_strands_an_open_position` | the supervisor still exits: orders BUY then SELL, 0 open rows, outcome stamped TEST_FIXTURE. From the code, `kill_switch` is read only by `RiskAgent` (`agents/trading_agents.py:188`) and display code, never by supervision. No defect. |

C.3: the kill switch is shown only in the Command Center *Application* block (`Kill switch: ON/OFF`, tested). The
runbook's old "Risk & Execution" wording was wrong and is corrected. Precedence is proven in a subprocess test:
with `.env.local` = `KILL_SWITCH=true` and no variable set, `Settings().kill_switch` is True; with
`KILL_SWITCH=false` set in the process it is **False**. Precedence was not changed. The mitigation is the
mandatory morning dashboard check (runbook section 2).

### 0.4 Sealed-date validation

- `config.py::validate_research_sealed_from`: exactly `\d{4}-\d{2}-\d{2}` (ASCII), then a real calendar date;
  empty means not set. `Settings.validate()` calls it, so a typo stops **every** command at startup. `main()` now
  turns any `validate()` error into one `configuration error: …` line on stderr and exits **2**, with no
  traceback.
- Defence in depth: `check_research_periods` re-validates, and a malformed value raises `SealedPeriodError` (fail
  closed). On RC1 the malformed `21-12-2026` **silently disabled the guard**: a run touching 2026-12-22 was not
  refused. Confirmed on a clean RC1 worktree.
- The CLI prints `strategy-research refused: …` as one line and exits 1 for sealed and burned refusals; the
  exception is kept for library callers.
- Tests:
  - rejected values: `20261221`, `2026-2-1`, `21-12-2026`, `2026-12-32`, `2026-13-01`, leading or trailing space,
    `2026-12-21 # stage 2`, `2026-12-2l`, `yyyy-mm-dd`, `2026/12/21`, `2026-12-21T00:00`, `true`;
  - accepted: `2026-12-21` and empty;
  - burned-holdout boundaries: 08-09 allowed, 08-10 and 09-04 refused, 09-05 allowed;
  - a run touching 2026-12-21 is refused, a run ending 2026-12-18 is allowed;
  - both CLI messages are checked to be one line with no traceback.
- The Command Center *Application* block shows `Research sealed from: 2026-12-21 / NOT SET`.

### 0.5 RC2 commits, tests and diff

- **Commit (a)** `bfb0b4315c10693140f6dd87d122b7595e7388c1`: code and tests. Tests were written first. On a clean RC1
  worktree the new test module fails at collection (the API does not exist), and direct probes on RC1 confirmed
  each defect: 25 Dec counted as a trading day; `21-12-2026` accepted and the guard disabled; the REAL constant in
  `main.py`.
- **Commit (b)**: this report, `docs/CONTROLLED_PAPER_TRADING_RUNBOOK.md` (RC2 checkout, log capture, precedence
  warning, kill-switch location corrected, sealed-date format, section 12 yearly holiday task) and
  `docs/LIMITATIONS.md`. Its hash is in `git log` and in the annotated tag `v2.0.0-paper-rc2`, which points at it.
- Full suite after commit (a): **1370 passed in 482.58 s, 0 failed, 0 skipped** (JUnit: tests=1370, failures=0,
  errors=0, skipped=0). That is 1319 + 51 new in `tests/test_rc2_corrections.py`, plus one updated assertion in
  `tests/test_evidence_provenance_stamping.py` (it now pins the resolver instead of the constant). The second full
  run, after commit (b), is recorded in the tag message.
- Ruff: `All checks passed!` (ruff 0.16.4).
- `git diff v2.0.0-paper-rc1..bfb0b43 --stat`, production code only: `config.py` +22/−1 (sealed-date validator
  only), `data/calendar.py` (holiday list + coverage warning), `main.py` (resolver, wiring, one-line errors),
  `monitoring/dashboard_analytics.py` +12 (two read-only rows), `monitoring/system_health_gate.py` (non-blocking
  warnings), `research/strategy_research.py` +6 (re-validation). **Empty diff** for `risk/`, `execution/`,
  `intelligence/`, `strategy/`, `agents/`, `learning/`, `backtest/`, `ops/`. No threshold, scoring, limit, sizing,
  promotion or eligibility change.
- Effective values (with `.env.local` loaded the way `main.py` loads it; only these printed): TRADING_MODE `paper`,
  LIVE_TRADING_ENABLED `False`, live_execution_allowed `False`, SIGNAL_THRESHOLD `75.0`, MAX_TRADES_PER_DAY `3`.
  **`KILL_SWITCH` is still `False` and `RESEARCH_SEALED_FROM` is still empty in `.env.local`.** The owner adds both
  lines before the rehearsal.

### 0.6 Production integrity (this piece made zero production writes)

Baseline is this piece's start state, not the old 2190/267/267/0 table: the preflight appended 275
`learning_memory` rows. Snapshot method as in section 10 (DB read with `mode=ro`, per-table row hashes).

| Item | Before Piece 22 | After Piece 22 |
|---|---|---|
| DB file SHA-256 | `ffb5e8cf77c93270…` | identical |
| `integrity_check` | ok | ok |
| audit_events / signals / decision_ledger / learning_memory | 2190 / 267 / 267 / 275 | identical; every table's full row hash identical |
| daily_metrics / trades / open_positions / snapshots / others | 0 / 0 / 0 / 436 / 0 | identical |
| RAW 2026-09-07 / 2026-09-08 | `004203bfd623…` / `8e8064d48649…` | identical |
| CSV extended / CSV 07-06→09-01 | `32c646b486b2…` / `0669ca6c8071…` | identical |
| `reports/generated/` (3 files) | `ddd5b79a…` | identical |
| Vault `NiftyAITrader/` (23 files) | `b17f6ef7…` | identical |

Repeatability check with RC2 code (E.4): `python main.py backup --dest E:\nifty-ai-trader-backups\rc2_2026-12-15\db_backup`
→ `nifty_ai_trader_backup_20261215T180034.db`, SHA-256 `060232fa256ff84ae502dc3dd64903f96dc40afaa2f8e2c2712c400720bcef1e`.
That is **byte-identical to the preflight's backup 2**. Integrity ok, counts match, verified. `restore-check --day
2026-09-08` PASS: manifest hash matches, 0 open positions, 0 outcomes. The production DB was unchanged and the temp
restore copy was removed. No `--record` was run; this piece made **zero writes** to the production DB.

### 0.7 Known limitations still open

- The kill switch is unexercised on live data, and stays so until a genuine ≥ 75 candidate occurs.
- There is no log file by default. The runbook's start command redirects output to `logs\`.
- Dependencies are unpatched (89 advisories in 10 packages) and frozen for Stage 2. They are for a separate piece
  between Stage 2 and Stage 3, followed by two re-observation sessions.
- The 2027 NSE holiday list is not yet maintained. The warning starts 2027-01-01.
- Only 2026-12-25 is listed for 2026, because the official circular was not reachable.
- On a holiday `start-day` still attempts the instrument archive, which is rejected with a notification. Do not
  run on holidays.
- Mon 21 Dec will warn about the missing 18 Dec archive unless the rehearsal runs on Fri 18 Dec.
- The evidence stamp is an accident guard, not cryptographic proof.
- `restore-check` leaves its copy in `%TEMP%`.
- C: and E: are one physical SSD: copy `E:\nifty-ai-trader-backups\` to a USB drive.

### 0.8 Decisions still needed from the owner

1. Approve RC2 (`v2.0.0-paper-rc2`) as the Stage 2 baseline, after reading 0.1–0.6.
2. Accept or edit the counted-session definition (section 9.3) before Mon 21 Dec.
3. Confirm the two `.env.local` lines are in place, typed exactly: `KILL_SWITCH=true`,
   `RESEARCH_SEALED_FROM=2026-12-21`.
4. Run the Fri 18 Dec rehearsal on RC2 and copy the E: backup folder to a USB drive.
5. Optional: retry the NSE circular later and, if it is reachable, approve adding the full verified 2026 and 2027
   lists in a separate small piece.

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
| `run_trading_day` on 25 Dec, Kite quote still from 24 Dec | **runs**: 12 scans to cut-off, 60 audit rows (12 × 5 event types, all `no candidate`), 0 signals, 0 orders, in a scratch fixture DB. *Corrected in Piece 22 (section 0.1): these rows carry no evidence stamp. The fixture Orchestrator was built with the REAL class on purpose, to mirror `main.py`, but no trade closed, so nothing was stamped.* | `not_a_trading_day`, 0 rows |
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
# 0. Once, before the Fri 18 Dec rehearsal: the Stage 2 baseline is RC2 (working tree must be clean)
git fetch --tags
git checkout v2.0.0-paper-rc2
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
