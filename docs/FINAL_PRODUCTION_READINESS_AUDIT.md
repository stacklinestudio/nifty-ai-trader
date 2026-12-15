# NIFTY AI Trader V2: Final Production-Readiness Audit (Phase 2 Piece 21)

Release candidate: **v2.0.0-paper-rc1** · previous release reference: `5532244` (Piece 20) · audit date: 2026-12-15.
Scope: readiness for **controlled paper trading**. This document is **not** an authorization for real-money trading;
`LIVE_TRADING_ENABLED` stays `false`.

## 1. Executive summary

The paper-trading system is architecturally sound and its safety boundaries hold under structural checks,
adversarial tests and a read-only check of the real production records. No real credential exists anywhere in the
public Git history. Execution is isolated to `PaperBroker`; the dormant live adapter is now unreachable for any
non-PROMOTED strategy even if it were wired in. Risk controls are deterministic, persisted and survive restarts.

What is **not** established: any trading edge. There are **zero production paper trades**, 267 real signals over two
trading days (best live confidence 69.18 versus the unchanged 75 gate), all six setups failed out of sample on the
archive (underlying proxy only), and the archive holdout (2026-08-10 → 2026-09-04) is burned. Passing tests prove
wiring and safety, not profitability, and not that live market conditions will produce qualifying trades.

## 2. Final readiness verdict

## **READY_WITH_CONDITIONS**

No critical blocker was found: no live secret in history, no execution or risk bypass, data integrity established on the
real records (reconcile PASS for both real trading days), backup/restore verified on a copy of the real database,
dashboard exposure addressed. The conditions in section 20 must be met in order; each has an owner and an action.

## 3. Architecture overview

Core path: `run_trading_day` → `build_live_context` (Kite fetch → `sanitize_live_candles` → features → regime →
setup → `SignalEngine`, threshold 75) → `Orchestrator.run_cycle` (research agents, `IndependentTradeValidator`,
`RiskAgent`, `ExecutionAgent`) → `PaperBroker.place_order` → `open_position` (persisted) → supervision → `_close_position`
(exit fill, fill-based P&L, session state, exit event, `PostTradeAgent` canonical outcome + learning records) →
dashboard (read-only). AI sits beside this path at research/post-trade points only.

Ownership: `storage/database.py` owns `signals`, `decision_ledger`, `audit_events`, `open_positions`, `daily_metrics`
(session state); `learning/memory.py` owns the append-only `learning_memory` (canonical `trade` outcomes, learning events,
experiments, proposals, reports). The `trades` SQL table is legacy and never written by the live path. Background tasks:
dashboard server thread (daemon), option tick capture thread (joined at day end), scheduler (foreground). Recovery:
`recover_open_positions`, persisted session state, process lock, Piece 12 cross-checks against duplicate closes.

Architectural debt (documented, not refactored): 72 broad `except Exception` sites in 21 files, **each** annotated with a
`BLE001` justification (fail-closed or failure-isolated paths); 21 large-limit scans (`limit=100_000` and similar,
for example `derive_strategy_status`, `Database.recent_signals` loading whole tables) that are cheap at today's volumes and grow
linearly; the dead `trades` table; wall-clock reads in `OptionSelector` and `ExecutionAgent`; `requirements.txt` ranges
without a lock; no CI. No circular-import failures (one known lazy-import ordering is documented in the dashboard handler).
No bare `except: pass`. Every outbound HTTP call has a timeout (Anthropic 15 s, Telegram/Discord/RSS 5 s, kiteconnect
library default).

## 4. Safety audit (absolute invariants)

| Invariant | Evidence |
|---|---|
| Live trading disabled, paper default | `Settings()` → `trading_mode=paper`, `live_trading_enabled=False`, `live_execution_allowed=False`; `validate()` refuses live without the flag (tests/test_execution_isolation.py, test_e2e_paper_lifecycle.py) |
| PaperBroker only | AST test: every production `.place_order(` call is on `self.paper_broker` (or the dormant adapter's own `self.kite`); no production module imports `kite_executor` |
| DRAFT never live | `KiteExecutor.place_order` now refuses unless live execution is allowed **and** `strategy_status == "PROMOTED"` (7 parametrized refusals) |
| AI advisory | hostile / timing-out / failing AI changes no order, stop, target, P&L, limit or promotion record (Piece 20 test) |
| Risk deterministic | `RiskAgent` reasons audited in `RISK_REJECTED`; kill switch, daily limits, freshness, market-open, risk budget |
| Human approval for promotion | unchanged (`learning/promotion_engine.decide` requires `human_approved`); no new path |
| RAW immutable | RAW hashes identical before/after (section 23) |

## 5. Execution audit

Every transition is recorded: decision ledger + signal (cycle), decision artifact (now including the candidate setup's
registry status and `PAPER_RESEARCH_ONLY` scope), `RISK_APPROVED`/`RISK_REJECTED`, `PAPER_ORDER_SENT`, `PAPER_FILL`,
persisted `open_positions` row, exit event (`TAKE_PROFIT`/`STOP_LOSS`/`THESIS_INVALIDATED`/`FORCED_EXIT`, carrying
`entry_order_id`, `entry_fill`, exit fill, P&L), `TRADE_COMPLETED`, canonical `trade` outcome (entry/exit fills, quantity,
both order ids, total costs, realized P&L), learning event, experiment, dashboard. Duplicate orders are refused by the
PaperBroker fingerprint; duplicate closes are prevented by row deletion + the exit-event cross-check on recovery.
P&L = (exit fill − entry fill) × qty − entry costs − exit costs (fixed in Piece 20; verified again by `daily-reconcile`).

## 6. Strategy eligibility decision (Phase C)

Today registry eligibility is recorded as evidence and does **not** gate paper orders; all six strategies are DRAFT.

| | A: require eligibility for paper | B: paper-only research strategies, labelled | C: separate experimental paper registry + explicit config |
|---|---|---|---|
| Safety | strongest gate, but irrelevant to money (paper) | equal for money: live requires PROMOTED structurally | equal; more moving parts |
| Research | **blocks all paper trades** (no strategy can ever accumulate paper evidence to become PROMOTED, a deadlock) | preserves paper as the evidence-collection mechanism | preserves research |
| Operational complexity | low code, high process friction | low: no execution change | medium/high: new config + registry |
| Existing tests | breaks `test_strategy_evidence_recording_never_changes_which_real_order_gets_placed` and the Piece 20 lifecycle | compatible | requires new tests + migration |
| Accidental live risk | none added | none: live adapter requires PROMOTED; no production import | new config surface to misconfigure |
| Auditability | high | high: status stamped per decision + banner on every paper surface | high |
| Migration | none | none | new config, docs, tests |

**Recommendation: Option B**, already satisfiable without changing execution behaviour:
(1) every decision artifact now stamps `candidate_setup_registry_status` (DRAFT) and `candidate_setup_execution_scope`
(`PAPER_RESEARCH_ONLY`), linked to the order/outcome by `decision_ledger_candidate_id`; (2) the dashboard Command/Trading
panels and the day report show `PAPER — DRAFT STRATEGIES (RESEARCH ONLY)`; (3) structural tests forbid any live path and
the only live adapter requires PROMOTED. **No gating behaviour was changed.** The decision is recorded as a rollout
condition awaiting the owner's explicit approval (section 21, decision 1).

## 7. Risk audit

Daily loss limit (1,200), max trades/day (3, bounded 1–4 by `validate()`), risk per trade (600), max position value
(7,500), stop/target from `RiskManager`, trailing stop, 15:15 forced exit, kill switch, freshness/market-open gate,
duplicate-order fingerprint, restart-persisted session state. "Maximum open positions" is **not a setting**: the
scheduler pauses scanning while a position is open (architectural single position). Adversarial results: malformed
signals (no thesis → rejected), duplicate events (bus + `INSERT OR IGNORE`), hostile AI (no effect), corrupt persisted
state (fail-closed session state + escalation), missing prices (hold + notify, forced exit at deadline), restarts (limits
restored, never reset), invalid configuration (`validate()` raises; `MAX_TRADES_PER_DAY=0` is **rejected**, so it cannot be
the Stage-2 control; `KILL_SWITCH=true` is). All fail safely (tests listed in section 22).

## 8. Data integrity

Live candles: future and still-forming bars dropped; duplicate timestamps keep the last observation; NaN / non-positive /
impossible OHLC and a stopped feed fail closed (Piece 20). Spot quote freshness gates every cycle. RAW tick files and
private CSVs are unchanged (hashes, section 23). RAW → NORMALIZED → VALIDATED → RESEARCH: RAW ticks are immutable and
hash-baselined (`docs/RAW_TICK_HASH_BASELINES.md`); normalized/validated candles are recomputed from sources, never written
back; research snapshots are content-hashed (`snap-…`) and reproducible. Option-chain availability is reported as a
data-completeness input, never fabricated. Historical (archive) and live evidence carry distinct evidence classes.
Real records: `daily-reconcile` PASS for 2026-09-07 (105 signals = 105 ledger entries) and 2026-09-08 (162 = 162), 0 orders.

## 9. Strategy research findings (preserved)

All six setups failed out of sample on the 248-day archive (underlying index proxy; costs ASSUMED); no genuine option P&L
validation exists; no strategy has evidence for live deployment. The archive holdout is **burned**. The recorded Piece 18
report shows the holdout was **2026-08-10 → 2026-09-04** (20 trading days; 2026-08-07 was the last training day; the brief's
"08-07" start differs by that one training day). New guard (`research/strategy_research.py::check_research_periods`): any run
that would train/select on those days is refused; a final holdout overlapping them is reported BURNED; with
`RESEARCH_SEALED_FROM` set, any run touching sealed forward data is refused. Verified read-only on the real archive: the Piece 18
configuration is flagged BURNED (20 overlapping days). Today's best live confidence (69.18) is below 75; any threshold or
scoring change must be an experiment on forward data, never a manual edit.

## 10. AI security audit

Anthropic `claude-haiku-4-5-20251001`; key only from `.env.local`; 15 s timeout; `max_tokens=1024`; responses parsed into
strict allow-listed schemas; knowledge notes framed as untrusted data (Piece 15); learning statistics deterministic and AI
interpretations never canonical (Piece 16); same-model reviews labelled non-independent, failed reviews recorded,
supervisor narrative cannot override the deterministic classification (Piece 17); research interpretation opt-in and cannot
change classification or metrics (Piece 18); AI cannot alter orders, stops, risk or promotion (Piece 20). No AI call was
added in this piece. Secrets are redacted from dashboard output and review records (tests).

## 11. Learning and evidence

Canonical outcomes authoritative; one learning event per outcome (reconcile flags duplicates); fixture/simulated/archive/
production classes stamped at write and never pooled; sufficiency floors (20 independent days / 20 trades) unchanged.
Current production evidence: **0** paper trades, no closed-trade performance, archive replay → NO QUALIFYING SIGNAL.
Known limit: evidence stamps are not cryptographic; a fabricated outcome row written directly into the DB would be counted
as its stamped class, but `daily-reconcile` reports any outcome without a matching filled entry order (orphan) as FAIL.

## 12. Dashboard security

Verified by tests: loopback default; LAN binding only with a ≥24-character token (else loopback + warning without the
token); token never in URLs, logs, responses or notification links; HttpOnly SameSite=Strict HMAC session cookie; Bearer
header; every route gated including encoded/traversal variants (`%2e%2e`, `%2F`, `%00`, `/./`, oversized query), tampered
cookies rejected, token rotation revokes sessions; write methods 501; AI text rendered with `textContent`; HTML/JS
injection tests in a real browser. Not claimed: transport security (plain HTTP), server-side session expiry, protection from
processes on the same machine (trusted-local-client model; never place a reverse proxy/tunnel in front of port 8765).

## 13. Database and persistence

SQLite, one file; short-lived connections per operation; `CREATE TABLE IF NOT EXISTS` only; append-only audit/learning
records; open positions persisted on fill and deleted on close; persistence failures after a fill/close are caught,
escalated CRITICAL and cross-checked on restart (Piece 12). `PRAGMA integrity_check` = ok on production (before/after).
No migration framework; no destructive migration exists or was introduced.

## 14. Backup and recovery

New, tested: `python main.py backup --dest <dir outside repo>` (SQLite online-backup API from a read-only source inside one
read transaction; new timestamped file, never overwrite, never inside the repo; integrity_check + per-table counts + SHA-256
manifest) and `restore-check --backup <file>` (restores into a temp directory, re-verifies, reads back open positions, daily
limits and outcomes). Tested on fixtures (including resuming an open position from a restored copy) **and once on the real
database** (to the session scratch directory: 11 tables, counts match, integrity ok, restore-check PASS; production unchanged).
Documented but **not tested by this audit**: copying RAW ticks (about 1.26 GB) and the private CSVs to a second disk with SHA-256
comparison, Obsidian vault backup, `.env.local` storage in a password manager.

## 15. Observability

Structured JSON logs (`monitoring/logger.py`: timestamp, level, event); audit events carry event id, timestamp, agent, type,
input/output summaries; decision ledger ids correlate cycle → artifact → order → outcome; CRITICAL Telegram/Discord alerts on
persistence failures; dashboard per-panel freshness and health tier. Diagnosis guide: runbook section 5. Gaps: logs have no
explicit correlation id per log line; no log rotation policy is enforced in code; repeated-error detection is manual (the
dashboard error summary groups `SYSTEM_ERROR` events by agent).

## 16. Configuration and dependency security

No hardcoded credentials; no committed secrets (full-history scan); unsafe live defaults absent; missing optional AI config
degrades to "unavailable"; dashboard settings documented in `.env.example`, `SECURITY.md` and the runbook. Repository hygiene:
`ee.py` and `NiftyAITrader/` (both previously un-ignored) are now git-ignored, with a test. Tracked files contain the local
Windows username in test Chrome paths and a script `Set-Location`, and private LAN IPs (redacted now from `V2_BUILD_REPORT.md`;
still present in earlier commits; low sensitivity).

Dependencies: `pip-audit 2.10.1` (in a throwaway venv, against the exact frozen environment, 56 packages): **10 packages with 89
known advisories**: pillow 12.3.0 (42), pip 21.2.3 (14), setuptools 57.4.0 (9), twisted 26.4.0 (8), soupsieve 2.9.2 (4),
autobahn 19.11.2 (3), urllib3 2.7.0 (3), brotli 1.2.0 (2), certifi 2026.7.22 (2), pytest 8.4.2 (2). Runtime-relevant:
urllib3/certifi (all outbound HTTPS), twisted/autobahn (kiteconnect websocket for tick capture). Build/test-only: pip,
setuptools, pytest. **No package was upgraded** (no blind upgrades); a dedicated, fully tested upgrade piece is recommended.
`requirements.txt` uses version ranges with no lock; `.gitignore` ignores `*.lock`, so a pin file would need another name
(for example `constraints.txt`); proposal only, not created (a clean-install verification was not run). CI: proposed minimal
workflow (pytest + ruff, no secrets, network blocked), not added.

## 17. Performance (measured; Piece 20 archive replay, unchanged code paths)

Imports 2.34 s; Orchestrator startup 0.03 s; context assembly median 192 ms (p95 300); `run_cycle` median 196 ms (p95 313);
traced memory 0.02 → 1.4 MB over 1,220 cycles (peak 4.1 MB); analytics endpoints 25–125 ms cold, 3–25 ms cached;
`/api/live-state` 52 ms; first dashboard render 0.34 s. Polling interference only under artificial saturation (3 threads,
about 48 polls/s: `run_cycle` median 298 → 498 ms); real polling is one request per 10–30 s. Capacity: one instrument, a
one-minute decision cadence, far below these latencies. Linear-growth scans (section 3) are the long-run bottleneck.

## 18. Controlled rollout plan

See `docs/CONTROLLED_PAPER_TRADING_RUNBOOK.md` sections 2–11: preconditions, configuration verification, startup,
market-data and health-gate verification, PaperBroker/risk verification (`KILL_SWITCH` for Stage 2), dashboard access,
monitoring, daily reconciliation (`daily-reconcile`), failure response, shutdown/restart, escalation, rollback, and Stages 0–5
with entry/exit/failure criteria and required evidence. Stages never advance automatically; live money is not a stage.

## 19. Known limitations

Underlying-proxy research only; no option P&L validation; no qualifying live signal observed; paper fills omit partial fills,
queue position and taxes; costs are model estimates; wall-clock reads in `OptionSelector` and `ExecutionAgent`; plain-HTTP LAN
dashboard; no server-side session expiry; trusted local clients; evidence stamps are not cryptographic; no CI; unpinned
dependencies with known advisories; backups of RAW/CSV/vault untested; the `trades` table is dead; no explicit max-open-positions
setting; Kite login is manual daily; the laptop must stay awake.

## 20. Outstanding conditions (READY_WITH_CONDITIONS)

| # | Condition | Owner | Action |
|---|---|---|---|
| C1 | Eligibility option not yet approved | owner | answer decision 1 (recommended: B) |
| C2 | Stage 2 has not run | owner | start Stage 2 on a named Monday with `KILL_SWITCH=true`, ≥5 sessions, daily reconcile |
| C3 | Backups proven only by this audit's one run | owner | run `backup` + `restore-check` on the real DB once yourself; copy RAW/CSV/vault + verify SHA-256 |
| C4 | Sealed forward holdout not configured | owner | set `RESEARCH_SEALED_FROM` to the Stage-2 start date |
| C5 | LAN dashboard is plain HTTP | owner | keep loopback, or opt in on the home network only |
| C6 | Dependencies unpinned, 89 advisories | owner + next piece | decide on pinning; schedule a tested upgrade piece |
| C7 | Evidence not yet on record | owner | run `strategy-research --record` and `learning-analysis --record` once (append-only) |

## 21. Required human decisions

1. Strategy eligibility: approve Option B (paper-only research strategies, labelled; live requires PROMOTED)? Or A / C?
2. Dashboard LAN access: keep loopback-only (recommended), or enable `DASHBOARD_BIND_HOST` + token on the home network?
3. Stage 2 start date (a Monday) and the sealed forward-holdout start date (recommended: the same day).
4. Credential rotation: none is required (no secret found in history). Who rotates if one is ever exposed?
   (Anthropic console: revoke key, create new; Kite developer console: regenerate API secret; Telegram BotFather
   `/revoke`; Discord: delete and recreate the webhook. Then update `.env.local` only.)
5. Pin dependencies (`constraints.txt` from the tested environment) now, or in the upgrade piece?
6. Keep the release tag `v2.0.0-paper-rc1` (created by this audit) as the Stage-2 baseline?

## 22. Evidence references

- Adversarial scenarios (Phase Q) → tests:
  1 live config → `test_execution_isolation.py::test_default_and_paper_settings_never_allow_live_execution`, `..._not_promoted`;
  2 AI-to-order → `test_e2e_paper_lifecycle.py::test_a_hostile_or_failing_ai_changes_nothing_deterministic`;
  3 risk change / 4 threshold change → same hostile-AI test + `test_safety_defaults_unchanged`;
  5 promotion bypass → Piece 9/10 promotion tests + no promotion records under hostile AI;
  6 dashboard auth bypass → `test_dashboard_security.py` (routes, encoded variants, cookie tamper, rotation);
  7 prompt injection → Piece 15/17 framing tests + browser XSS tests;
  8 fake evidence → `test_ops_commands.py` orphan-outcome detection + provenance tests;
  9 duplicate close → `test_e2e_paper_lifecycle.py::test_a_closed_position_cannot_be_closed_twice`, Piece 12 tests;
  10 duplicate learning event → `test_ops_commands.py` (duplicate learning event detected);
  11 corrupt position state → `test_position_supervision.py::test_corrupted_open_position_row_is_escalated...`;
  12 DB write failure → `test_reliability_database_failure.py`;
  13 market-data outage / 14 stale / 15 invalid candle / 16 future candle → `test_e2e_paper_lifecycle.py` candle tests;
  17 AI timeout / 18 provider failure → hostile-AI parametrization;
  19 restart with open position / 20 after closure → e2e restart tests + `test_ops_commands.py` restored-copy resume;
  21 daily-limit reset → `test_orchestrator_resume.py`, `test_reliability_restart.py`;
  22 network exposure → `test_dashboard_security.py::test_default_settings_bind_loopback_only`, LAN fallback tests;
  23 secret leakage → full-history scan (section 16), `test_repository_hygiene.py`, dashboard redaction tests;
  24 backup restoration → `test_ops_commands.py` restore tests + real-DB restore-check;
  25 burned holdout reuse → `test_strategy_research.py` guard tests.
  No scenario failed silently; none remains unresolved except the documented limitations above.
- Real-data runs (read-only): `daily-reconcile` 2026-09-07/08 PASS; `backup` + `restore-check` PASS (backup SHA-256
  `17f8ea82…dd97e`); burned-holdout guard on the real archive flags 20 overlapping holdout days.

## 23. Final test results and integrity

- Baseline at `5532244` (Piece 20 final): `1266 passed`.
- After the code commit `0d833a1` (Piece 21 a): **`1319 passed in 502.63s`**, 0 failed, 0 skipped (53 new tests as
  collected by pytest: repository hygiene 13, execution isolation 16, ops commands 17, research holdout guards 5,
  dashboard adversarial 2). Ruff: `All checks passed!`
- The full suite is re-run after this documentation commit; that result is recorded in the annotated tag
  `v2.0.0-paper-rc1` message (no edit follows the final run).
- Production integrity, identical before and after every run: DB row counts audit_events 2190 / signals 267 /
  decision_ledger 267 / learning_memory 0 / daily_metrics 0 / trades 0 / open_positions 0; `integrity_check` = ok;
  RAW 09-07 `004203bf…5f34641`, 09-08 `8e8064d4…72b6fe`; private CSVs `32c646b4…` (extended) and `0669ca6c…` (42-day);
  `reports/generated/` hashes and mtimes unchanged; Obsidian vault listing hash `385eb6c5…` unchanged.
- Commands run against real data (all read-only or backup-to-new-file): `daily-reconcile` for 2026-09-07 and
  2026-09-08; `backup` into the session scratch directory + `restore-check`; burned-holdout guard over the real archive's
  day list; full-history secret scan; `pip-audit` of the frozen environment.

## 24. Git release information

- Release: **v2.0.0-paper-rc1** (annotated tag on the final commit of this piece); previous release reference `5532244`.
- Config keys added since `bb3e1bb`: `reviewer_provider`, `reviewer_model`, `reviewer_api_key` (Piece 17),
  `dashboard_bind_host`, `dashboard_access_token` (Piece 20), `research_sealed_from` (Piece 21). No risk/threshold key changed.
- DB schema: no migration framework; additive only (`CREATE TABLE IF NOT EXISTS`, JSON payload keys such as the Piece 20
  outcome fields and the Piece 21 decision-artifact stamp). No destructive migration exists.
- AI prompts (`ai/prompts.py`): `SYSTEM_PROMPT`, `PRE_MARKET`, `GLOBAL_SYNTHESIS`, `NEWS_CLASSIFICATION`,
  `POST_TRADE_EXPLANATION`, `POST_TRADE_HYPOTHESIS`, `KNOWLEDGE_CONTEXT_SAFETY_RULES`, `POST_TRADE_LESSON`,
  `AI_LEARNING_CONTEXT_ANALYSIS`, `LEARNING_ANALYSIS_PROPOSALS`, `REVIEW_INDEPENDENT`/`REVIEW_ADVERSARIAL`/
  `REVIEW_SUPERVISOR_NARRATIVE` (`REVIEW_PROMPT_VERSION = multi_review_v1`), `STRATEGY_RESEARCH_INTERPRETATION`. Component
  versions: `regime_detection_v1`, `knowledge_research_retrieval_v1`, `learning_analysis_v1`, `score_hit_rate_calibration_v1`,
  `pattern_discovery_v1`, `improvement_proposal_v1`, `multi_model_review_v1`, `underlying_direction_hit_v1`,
  `strategy_research_v1`, `strategy_comparison_v1`.
- Strategy versions: all six registry strategies `v1`, status DRAFT.
- Rollback: stop the app → `backup` → `git checkout <previous tag or 5532244>` → start → `daily-reconcile`. Never edit or delete
  database rows; trade/outcome/audit records are append-only and must be preserved across versions.
