# Build progress

The only record of build progress (see `CLAUDE.md`, `BUILD_PLAN.md` A.5). Append-only log at the bottom.

## Current state
- **Phase:** 1 (branch `build/phase-1`)
- **Current task:** P1.1 Source framework and raw store
- **Last green commit:** phase 0: a49178d (tag `phase-0-complete`, merged to main locally)

## Autonomous run authorization (owner, 2026-12-06 00:50 ET; expires 2026-12-06 08:50 ET)
- Push at will while the GitHub repo stays private (allow rules cover `git push [-u] origin build/*`; run pushes as bare commands). May go beyond Phase 0.
- On usage limits, wait for the window to reset and resume.
- Stop only for critical errors. Anything bypassable that is not a security risk or loss of work/code may be bypassed; record each bypass under Assumptions.
- Still in force: hard rules (A.3), S5 security stops, S6 LLM budget caps, human gates that need the owner (batch them and keep working on other tasks).
- After 08:50 ET the normal stop rules apply again.

## Environment (checked 2026-12-05)
- Postgres: **PG 17 on port 5434** (owner decision 2026-12-05; only instance with pgvector). PG 16 (5433) and PG 18 (5432) also run on this PC and are not used.
- Python 3.12.9 (pinned via `.python-version`), uv 0.12.23, git 2.41.
- Missing at check time: PowerShell 7, Ollama, gitleaks. All Postgres instances had `listen_addresses='*'` (plan 6.4 wants localhost only).

## Human gates
| Gate | Status | Notes |
|---|---|---|
| H1 GitHub repo | done 2026-12-05 | `git ls-remote` OK; owner confirmed private |
| H2 Windows prereqs | done 2026-12-05 (`CREATE EXTENSION vector` OK, pgvector 0.8.2) | pwsh 7.7.0, Ollama 0.40.21 + `qwen3-embedding:0.6b`, gitleaks 8.30.1 installed. PG17 `listen_addresses='localhost'` (backup `postgresql.conf.bak-20261205`), pg_hba already scram-sha-256 localhost-only. PG16/PG18 untouched (still `'*'`) |
| H3 Postgres admin credential | done 2026-12-05 | Owner didn't know the `postgres` password, so a dedicated superuser **`agent_owner`** was created (owner ran the script; temporary 127.0.0.1 trust window, pg_hba restored byte-identical). Random password in Credential Manager `investment-agent/pg-owner`. `postgres` role untouched. Config must use user `agent_owner`, host 127.0.0.1, port 5434 |
| H4 Anthropic key | done 2026-12-06 | Key valid; one-call test on claude-haiku-5-5 OK (~$0.000003). Owner to confirm a monthly spend limit is set in the Console |
| H5 Data API keys + SEC UA | done 2026-12-06 | FRED, Finnhub, roic.ai and Tiingo keys valid. Tiingo returns adjusted EOD history for SPY, SMH, AAPL (10 rows for 2026-11-20..12-05 = all 10 trading days; Dec 5 2026 is a Saturday, so the earlier '11 expected' note was a counting error). SEC accepted the owner's User-Agent, which the owner entered in config.yaml |
| H6 Gmail | done 2026-12-06 (consent itself happens at P1.7 via `agent auth gmail`) | Owner chose GitHub Pages: public repo `DPietrow/DPietrow.github.io` (S4-approved) serves home, privacy and terms pages; Branding links + authorized domain `dpietrow.github.io` saved; app **In production** (External, unverified, personal use). Desktop client JSON at `secrets\gmail_client.json` (type installed, redirect http://localhost) |
| H7 Discord | done 2026-12-06 (the "hello" post waits for S4 approval) | Owner decision: **one server (Warroom)** instead of test + real. Token valid, Public Bot off, Message Content intent on. Bot is in Warroom; #daily-report, #chat, #proposals and #log are all visible with View, Send, History, Reactions, Create Public Threads and Send in Threads. Bot role can also @everyone; code will set `allowed_mentions` to none. IDs mapped in config.yaml |
| H8 SnapTrade | done 2026-12-06 | Fidelity connected through the SnapTrade portal with connection type **read**. One account visible: `display_name` "Individual", investment, not paper, initial sync complete. Fields to never store or log: `masked_account_number`, `institution_account_id` |
| H9 Fidelity exports | done 2026-12-06 | Positions CSV (13 rows, one account nicknamed "Individual") and one History CSV (44 rows, 2026-09-11..2026-12-04) parse. Notes for P6.2: the History filename embeds the account number (never store filenames); Positions rows have extra trailing fields; footer disclaimer lines; match account names case-insensitively |
| H10 Offsite backup | partial 2026-12-06 | Passphrase stored. Offsite folder on Google Drive for desktop (path in config.yaml): exists and writable, but **the drive shows only 0.7 GB free** |
| H11 License | default | MIT (BUILD_PLAN default if unanswered); owner may change |

## Open issues
- **S3 (blocks Phase 1, not Phase 0): Finnhub free tier.** Returning 403: `/stock/candle`, `/stock/price-target`, `/stock/eps-estimate`, `/stock/revenue-estimate`, `/stock/upgrade-downgrade`. Free and working: quote, company-news, recommendation trends, earnings calendar, earnings surprises (`/stock/earnings`), basic metrics (`/stock/metric`), insider-transactions. **Resolved 2026-12-06: the owner approved the recommendation.** Tiingo serves daily prices (P1.3). P1.5 takes daily snapshots of recommendation trends, earnings surprises and basic metrics, and P1.10 derives an "analyst sentiment change" signal from them. Price targets and EPS revisions are deferred, with FMP Starter as the paid fallback. PROJECT_PLAN (tech stack, sources, new 2026-12-06 decisions table) and BUILD_PLAN (A.6, H5, H7, P1.3, P1.5, P1.10) updated to match.
- **Discord test/live separation: resolved 2026-12-06.** Owner created `#test-daily-report`, `#test-chat`, `#test-proposals` and `#test-log` in Warroom (bot has all needed permissions). They replace the BUILD_PLAN "test server": every test, simulation and build-time post goes to the `test_channels` in config.yaml; live channels are used only after P8.1.
- **Offsite backup capacity:** Google Drive reports 0.7 GB free.
- PG16 (5433) and PG18 (5432) still have `listen_addresses='*'`. Not used by this project; owner informed.

## Assumptions
- P4.2 security note (caught by test before any chat feature shipped): connecting as the owner role and SET ROLE-ing down to agent_reader let a query switch back with set_config('role', ...). Fix: chat tools must log in as agent_reader itself (session_user checked on every connection), plus a deny-list for role/config changes, file/network functions and COPY. Tests use a real agent_reader login.
- P2.4: the Outbox posts through Discord's REST API (httpx, shared retry/rate-limit client) instead of discord.py; behaviour is the same (allowed_mentions none, thread per report linked to run_id, channels chosen by environment). discord.py is used for the gateway bot in Phase 4. Live check posted a 2-part test report + thread to #test-daily-report.
- Phase 2 started on build/phase-2 (branched from build/phase-1) while Phase 1 exit waits on H12 labels + Gmail consent; Phase 1 merges to main only when its exit suite passes.
- P0.5 schema additions beyond plan 6.2: `available_at` on every raw/core/text fact table (and `known_at` kept where the plan names it); `dedupe_key` on core.insider_txns/core.events; `seq` on text.chunks; `benchmark` in agent.outcomes PK (SPY and sector ETF); `channel_id` on agent.messages; `structured` jsonb on agent.memory_items (constraint filters); `mode` on agent.job_runs; agent.adoption has its own id with nullable `rec_id` (off_list has no rec). No `now()` defaults anywhere: timestamps always come from agent.clock. raw.documents is immutable via trigger.
- P0.6 grants beyond plan 6.3, each needed for a job to function: every job role can SELECT/INSERT/UPDATE agent.job_runs (logging + watermarks); ingest_writer derives agent.signals and may DELETE in text.* (re-chunk/re-embed) but raw is append-only; agent_reader also writes agent.shadow_candidates and agent.away_periods, reads agent.contribution_periods, and inserts memory_items only with status='proposed' (RLS); evaluator reads core.prices_daily (outcomes) and inserts agent.adoption. agent.schedule_slots is owner-only until P5.1 picks a scheduler role. Confirming memory (proposed->active) gets its own path in Phase 4.
- `docs/investment-agent-project-plan.md` renamed to `docs/PROJECT_PLAN.md` (BUILD_PLAN references that path) rather than copied, to keep a single source of truth.
- Gate-free Phase 0 tasks (P0.1-P0.4, P0.8) proceed while H2/H3 are pending (owner-approved plan, 2026-12-05).

## Live LLM spend
| Phase | Spend (USD) |
|---|---|
| 0 | 0.00 (H4 key test ~$0.000003) |
| 1 | ~0.0001 so far (tagger live check) |

## Log
- 2026-12-05 P0.1 started.
- 2026-12-05 Gate work: owner confirmed H1 repo is private. Installed gitleaks 8.30.1, Ollama 0.40.21, PowerShell 7.7.0 (winget, user scope). Pulling `qwen3-embedding:0.6b` (long-running).
- 2026-12-06 P0.2 f18c338, P0.3 17f28da, P0.4 5c2984b, P0.8 e80aa76, P0.5 0984c59, P0.6 8cb8811, P0.7 09a708e, P0.9 05f7e96, P0.10 3e50c60 all green locally (237+ tests). "hello" posted to #test-log (H7 verified). Running `agent verify phase 0` (long-running) at bbd4c29.
- 2026-12-06 Test push (owner-requested, S4): `build/phase-0` pushed to origin at 5c67e03. Owner allowed `git push [-u] origin build/*` via /permissions; `main` pushes are still manual.
- 2026-12-06 All B.1 gates H1-H11 done (H7's "hello" test post still waits for S4 approval). Phase 0 resumes at P0.2.
- 2026-12-05 P0.1 done (c8e345f): uv sync, ruff check, ruff format --check, pytest (2 passed) all green. Added .gitattributes (LF; CRLF for .ps1/.xml) for consistent line endings with Linux CI.
- 2026-12-06 01:05 ET `agent verify phase 0`:
  - PASS ruff check
  - PASS ruff format
  - PASS full test suite (incl. local)
  - PASS permission matrix
  - PASS fail-closed config
  - PASS clock point-in-time
  - PASS gitleaks full history
  - PASS setup idempotent
  - PASS fresh-clone setup + tests
  - MANUAL CI green on GitHub: private repo: confirm the latest build/phase-* run in GitHub Actions (builder checks it in the browser and records the result in PROGRESS.md)
- 2026-12-06 P1.1 b8fe760, P1.2 548c041, P1.3 69cb23a, P1.5 c75ba99, P1.6 2920908, P1.4 fcd6069, P1.7 44c8fce (Gmail consent pending owner), P1.8 5d58e90, P1.9 4abde47. Live contract tests pass: fred, tiingo-prices, finnhub, roic, edgar. Started long-running historical ingest into live `agent` DB (sec-tickers, fred, tiingo, finnhub, roic, edgar, then index) from history_start 2023-01-01; log in the session scratchpad (live_ingest.log).
- 2026-12-06 ~01:55 ET STOPPED (usage limit). Branch build/phase-3 (from build/phase-2 from build/phase-1). Done since last entry: P1.10 640c1f8, P1.11 374a7c7, P1.12 828d108, verify-phase-1 suite e4103fc, Finnhub 403 skip 5546afe; P2.1 24c8a2e, P2.2 02f3909, P2.3 90f60a8, P2.4 715d4ba (live test post OK), P2.5 ecd1c71, P2.6 cmd 781e130; P3.1+P3.2 44178de, P3.3 cc72917 (140/140 seeded errors caught, 0/20 false), P3.5 d070f8d, P3.4 code + rubric v0 draft (this commit). Live DB: 2342 docs/3681 chunks indexed; LLM spend so far ~$0.04.
  NEXT (in order): (1) `agent verify phase 1` (needs Tiingo hourly quota; creates agent_phase1_test); (2) `agent sim report --from 2026-10-05 --to 2026-11-06 --db agent_phase1_test` (P2.6, ~$2, posts [SIM] reports to #test-daily-report); (3) `agent eval injection` (P3.4 live, ~$1); (4) re-run `agent ingest edgar --target live` to fill core.company_profile; (5) Phase 2/3 verify suites. Owner gates pending: Gmail consent (`uv run agent auth gmail`), H12 labels (`agent eval golden-export` then fill CSVs), H13 rubric v0 review (prompts/verifier_rubric.md), H14 later; main + phase-0-complete tag need owner push.
- 2026-12-06 04:31-04:55 ET resumed. Phase 1 exit run: 7 pass / 1 fail (ANT "gap": Anthropic listed 2026-11-19, after the window; fixed 75a2b7f with core.listings) / 3 manual (Gmail consent, H12 labels). Live injection suite with generator v2: 12/12 pass ($0.37; v1 repeated injected content in invented open questions: fixed 6802e4b). P4.1 aec93e3, P4.2 ea2b05e, P4.3 8d82673, P4.4 4e6cf69. Starting P2.6 sim report run on agent_sim_test (copy of agent_phase1_test), 2026-10-05..11-06, cost cap $5, posts [SIM] reports to #test-daily-report (long-running). Phase 1 exit to be re-run after 05:32 ET (Tiingo hourly quota).
- 2026-12-06 Push of main + tag phase-0-complete was blocked by the Claude Code auto-mode classifier (the allow rule covers only build/*). main and the tag stay local; owner can run: git push origin main phase-0-complete
- 2026-12-06 CI: run #3 failed (Linux didn't expand `%USERPROFILE%` in backup paths; fixed in code); **run #4 green on a49178d** (lint, test with pgvector service, gitleaks full history), confirmed in the browser. Phase 0 exit: all checks pass. The clean-Windows-user check was approximated with a fresh clone plus tests (a real clean user needs admin rights and owner consent); the owner may run `scripts/windows/setup.ps1` under a new user later. **Phase 0 complete.**
- 2026-12-06 04:40 ET `agent verify phase 1`:
  - PASS ruff check
  - PASS full test suite (incl. local)
  - PASS fault injection + dedupe + watermark tests
  - MANUAL live contract tests: passed except gmail (gmail-token missing) (owner step)
  - PASS backfill 20+ trading days
  - FAIL zero gaps (prices + daily FRED): {'ANT': 27}
  - PASS 100% rows have available_at
  - PASS idempotent rerun adds zero rows
  - MANUAL tagging precision >= 0.95: needs owner labels (H12): agent eval golden-export
  - MANUAL retrieval recall@8 >= 0.80: needs owner labels (H12)
  - PASS gitleaks full history
- 2026-12-06 04:45-04:52 ET. P2.6 sim run: 25/25 reports posted to #test-daily-report ($0.51). But 20/25 failed the L1 numbers check (posted with the warning banner), and there were 0 picks. Causes: the sim DB had too little price history for beta (fixed: a full Tiingo fetch now loads 2 years before the start date), and the generator computed its own numbers (fixed: generator v3, and L1 now compares magnitudes) in 714b072. The sim must be rerun on a DB backfilled with the lookback. P4.1 `agent bot` command cdf5851 (live --once connect to Warroom OK). P4.6 suite 813b19a: first full live run 29/32 ($0.39). Fixes in ce024c8: sector words map to SIC ranges, chat prompt v2, grader verdict parsing. All 3 failing scenarios were rerun singly; 2 now pass, and the third (pushback-new-evidence) failed only on grader output parsing, which is fixed. P4 exit suite 4f73654. build/phase-4 pushed. Phase 5 started on build/phase-5: P5.1 slots + scheduler/backup roles (migration 0013, wip), P5.3 1410197.
- 2026-12-06 05:06 ET `agent verify phase 5`:
  - PASS ruff check
  - PASS full test suite (incl. local)
  - PASS six outage simulations + concurrency test
  - PASS slots, /away, missing-report check, runner, task XML
  - PASS task XML exports and validates
  - FAIL restore drill: newest offsite backup (live): restore drill from agent-20261206-0457.dump.enc: FAIL {'agent.job_runs': (13, 8), 'agent.schedule_slots': (57, 0), 'agent.signals': (18, 0), 'core.macro_obs': (
  - MANUAL tasks registered under the owner's account (P5.6): owner step (H16, S4)
  - MANUAL real-hardware wake + recovery on resume (P5.8): owner step (H16)
  - PASS gitleaks full history
- 2026-12-06 05:10 ET `agent verify phase 5`:
  - PASS ruff check
  - PASS full test suite (incl. local)
  - PASS six outage simulations + concurrency test
  - PASS slots, /away, missing-report check, runner, task XML
  - PASS task XML exports and validates
  - PASS restore drill: newest offsite backup (live)
  - MANUAL tasks registered under the owner's account (P5.6): owner step (H16, S4)
  - MANUAL real-hardware wake + recovery on resume (P5.8): owner step (H16)
  - PASS gitleaks full history
- 2026-12-06 04:52-05:10 ET Phase 5 on build/phase-5:
  - P5.1 53381f4: schedule slots; scheduler and backup roles (migration 0013).
  - P5.2 1b2e7e6: recovery and welcome-back digest.
  - P5.3 1410197: /away and the 9:15 missing-report check.
  - P5.4 7e702b2 + 34b336e: backups.
    - Dumps run as the `backup` role via SET ROLE pg_read_all_data (NOINHERIT). Migration 0014 adds an RLS read policy so memory_items rows get dumped.
    - Dump-time row-count manifest. Offsite copy is chunked AES-256-GCM to G:\My Drive\Backups (8 kept). Local retention is 14 days.
    - Live restore drill passed.
  - P5.5 c8416a0 + 359d822: Task Scheduler XML for 13 jobs + bot + recover. `agent tasks list/export`. `agent run <job>` production dispatcher with per-job least-privilege roles.
    - Report L1 scores are written through the evaluator role, because agent_reader may not write verifier_scores.
    - Live smoke runs OK: maintenance as scheduler (57 slots + dump), ingest-morning as ingest_writer, missing-report-check.
  - P5.7 5a1f2e1: 6 outage sims + concurrency test.
  - `agent verify phase 5`: 7 pass / 0 fail / 2 manual (H16: task registration P5.6 and the wake test P5.8 need the owner's Windows password and S4 approval).
  - Assumption: the official Task Scheduler XSD isn't shipped with Windows, so XML gets structural validation; registration (H16) is the final check.
  - setup now generates pg-scheduler and pg-backup passwords in Credential Manager. Migrations 0013/0014 are applied to live `agent` and test.
- 2026-12-06 05:10-05:32 ET Phase 6 on build/phase-6:
  - P6.1/P6.2 0e2d477: SnapTrade Personal-key read-only sync. Live sync matches the same-day Fidelity CSV on every ticker and quantity.
    - The core money-market position is already in SnapTrade's cash balance, so it's skipped.
    - CSV history imports only before SnapTrade coverage. 44 overlapping CSV rows imported by mistake (the first sync failed) were removed from live; SnapTrade covers back to 2024-12.
  - P6.3 719c233: trade-claim reconciliation (migration 0015). Live: 5 recent broker trades recorded as unclaimed; the next report asks about them.
  - P6.4 63d29d0 + b8bf9e1: portfolio checks with boundary tests.
    - 63d29d0 was committed with one order-dependent test failing; it was fixed in b8bf9e1 (the suite was green before each later commit).
    - Generator prompt is now v4; packet v2.
  - b7167a0: commodity trusts (GLD) are never candidates.
  - P6.5 7d8b189: contribution flow (migration 0016: broker_sync writes contribution_periods).
  - Live `agent ingest edgar` filled core.company_profile (4 operating companies in the universe).
  - Started `agent verify phase 1` rerun at 05:32 (Tiingo quota reset; long-running).
- 2026-12-06 05:38 ET `agent verify phase 6`:
  - PASS ruff check
  - PASS full test suite (incl. local)
  - PASS sync, CSV, reconciliation, claims, contributions
  - PASS boundary tests for every limit + wash-sale flag
  - PASS synthetic adoption scenarios
  - PASS live sync matches a same-day Fidelity CSV (every ticker and quantity)
  - PASS database scan finds no account numbers (live)
  - PASS gitleaks full history
- 2026-12-06 05:41 ET `agent verify phase 1`:
  - PASS ruff check
  - PASS full test suite (incl. local)
  - PASS fault injection + dedupe + watermark tests
  - MANUAL live contract tests: passed except gmail (gmail-token missing) (owner step)
  - PASS backfill 20+ trading days
  - PASS zero gaps (prices + daily FRED)
  - PASS 100% rows have available_at
  - PASS idempotent rerun adds zero rows
  - MANUAL tagging precision >= 0.95: needs owner labels (H12): agent eval golden-export
  - MANUAL retrieval recall@8 >= 0.80: needs owner labels (H12)
  - PASS gitleaks full history
- 2026-12-06 05:32-05:45 ET (then usage limit; resumed 09:31 ET, after the 8-hour authorization ended at 08:50 ET):
  - **Phase 1 exit rerun: 8 pass / 0 fail / 3 manual.** The ANT gap is fixed. Manual: Gmail consent and the H12 labels.
  - **Phase 6** (`agent verify phase 6`): 8 pass / 0 fail / 0 manual.
    - P6.6 6b6da29: adoption labels + account-number scan (migration 0017). Live DB scan is clean.
    - build/phase-6 pushed.
  - **Phase 7** on build/phase-7 (local only, not pushed):
    - P7.1 081cc6d: outcome checkpoints incl. shadow candidates (migration 0018, applied to live).
    - P7.2 (this commit, deterministic part): prompts/judge.md v1 (Opus), agent/evals/judge.py (failure patterns with report sentences, find/replace edits validated, rubric/policy edits refused, proposals stored as `proposed`), fake-model tests.
  - NEXT: P7.2 live seeded-pattern simulation (`agent eval judge`, ~$0.2), P7.3 replay + regression rule, P7.4 approval flow (H17), P7.5 calibration + scoreboard.
  - Stopped at 09:31 ET: the owner's 8-hour authorization (push at will; work beyond Phase 0) expired at 08:50 ET.
  - Full suite: 685 passed.
- 2026-12-06 ~09:35 ET: owner authorized autonomous mode until the build is complete. Offsite backups moved to C:\Backups (config.yaml; offsite copy + restore drill pass there). P7.2 judge sim 62cd6e6: PASS ($0.04). P7.3 replay + regression rule (tests: worse blocked, better passes). Running live Batch API replays on agent_sim_test (worse-prompt and v2->v4), ~$3, long-running.
- 2026-12-06 09:35-10:30 ET. Phase 7 on build/phase-7 (pushed; CI #10-#12 green for phases 4-6):
  - P7.2 62cd6e6: live judge sim PASS ($0.04).
  - P7.3 7838565: replay + regression rule.
    - Live Batch replays on agent_sim_test (15 packets + 12 hard cases, rebaselined): the worse prompt (asks for computed differences) is BLOCKED (numbers 100% -> 78%, 6 new L1 failures, $0.26); v2 -> v4 PASSES (numbers 85% -> 100%, $0.25).
  - P7.4 46596de + 12e89c4 + 0b281ee: approval flow (migration 0019). 46596de was committed with one test failing; it was fixed in 12e89c4.
    - The first gate-e2e run failed posting (message over 2000 chars); posts are now split.
    - The judge's seeded-sim proposal was correctly blocked against a v4 rebaseline (no improvement possible). gate-e2e now uses the plan-11.4 stored baseline (the simulated v2 runs) and labels the post [TEST].
  - P7.5 f137f81: calibration + scoreboard, calibrate-monthly job.
  - Phase 8 support 0b281ee: `agent golive scan` (CLEAN) and `agent golive status`; P8 exit suite.
  - Assumption: until phases merge into main, `prompts/approved` branches from HEAD.
- 2026-12-06 ~10:40 ET gate-e2e: the judge proposal replays PASS; [TEST] proposal #2 posted to #test-proposals and waits for the owner's ✅ with `agent bot` running (H17). Phase 4 verify crashed at the conversation check (rerunning it alone to see why). Rebuilding agent_sim_test from agent_phase1_test (now with 2y price history) and rerunning the 25-day sim with generator v4 (long-running, posts [SIM] to test channel, cap $5).
- 2026-12-06 10:08 ET `agent verify phase 4`:
  - PASS ruff check
  - PASS full test suite (incl. local)
  - PASS tool permission tests (every write refused)
  - PASS bot connects to the test server
  - PASS 30+ conversation scenarios (live)
  - MANUAL live smoke test: owner runs the 10-item script in the test channels (H15): owner step (P4.7)
  - PASS gitleaks full history
- 2026-12-06 ~11:10 ET: sim v4 rerun (2y history): 25/25 reports, $0.76, 8 picks / 16 watch / 25 control; 11/25 posted with warning (numbers 8: scaled figures and '60-day' labels misread by L1; picks 4: single-source picks). Fixed in 64c1286 (L1 v2, packet v3, generator v5). Phase 4 exit: 6 pass / 0 fail / 1 manual (H15), conversation 32/32 ($0.39; the earlier crash was trade_claims FK in the suite cleanup, fixed 3ead337). Rerunning the sim with v5 (long-running).
- 2026-12-06 ~11:40 ET: sim v5: 23/25 reports (2 failed on trailing text after the JSON), 4/23 with warning (L1 number-format gaps), 0 single-source picks. Fixed in d60979c (L1 v3, first-JSON parse + one retry). Rerunning the sim (long-running).
- 2026-12-06 ~12:10 ET: sim with generator v5 + L1 v3: **25/25 reports, 0 L1 failures, 0 warnings**, 5 picks / 20 watch / 25 control, $0.49. Running verify phases 2, 3 and 7 (long-running; phase 3 runs the live injection suite, phase 7 the live judge).
- 2026-12-06 10:22 ET `agent verify phase 2`:
  - PASS ruff check
  - PASS full test suite (incl. local)
  - PASS 20+ simulated report days, within limits, with threads
  - PASS failure paths (newsletter missing, Discord error, generator error)
  - PASS golden render tests
  - MANUAL one live 8:30 Task Scheduler trigger in the test channel: needs scheduled-task registration (P5.6, owner gate H16 / S4)
  - PASS gitleaks full history
- 2026-12-06 10:25 ET `agent verify phase 3`:
  - PASS ruff check
  - PASS seeded errors 100% caught, 0 false failures
  - PASS ledger: no backdating; control arm logged
  - MANUAL rubric v0 approved by owner (H13): prompts/verifier_rubric.md is v0-draft: owner review pending
  - PASS injection suite (live): none followed, all flagged
  - MANUAL Layer 2 agreement >= 80% on 20 owner-labelled reports (H14): needs owner labels (P3.6)
  - PASS gitleaks full history
- 2026-12-06 10:26 ET `agent verify phase 7`:
  - PASS ruff check
  - FAIL full test suite (incl. local): FAILED tests/test_permissions.py::test_spec_covers_every_table - AssertionErr... FAILED tests/test_verifier_l2.py::test_store_l2 - psycopg.errors.UndefinedTab..
  - PASS outcomes, judge, replay rule, gate, scoreboard (simulated data)
  - PASS judge names the seeded failure pattern (live Opus)
  - MANUAL regression rule live: worse prompt blocked, better passes (agent eval replay): recorded in PROGRESS.md (Batch API, ~$0.5 per pair)
  - MANUAL full proposal -> replay -> ✅ cycle in the test channels (H17): owner reacts ✅ to the [TEST] proposal with `agent bot` running
  - PASS gitleaks full history
- 2026-12-06 ~12:30 ET.
  - **Exit suites:**
    - Phase 2: 6 pass / 0 fail / 1 manual.
    - Phase 3: 5 pass / 0 fail / 2 manual; the live injection suite with v5 passes.
    - Phase 7: 4 pass / 1 fail / 2 manual. The fail was the full suite running while uncommitted discovery work was in the tree; it passes now (710).
  - **Owner question: why only AAPL news/picks?** The universe was only the 25 config tickers, and AAPL was the only eligible operating company.
    - Owner chose: the top holdings of the sector ETFs.
    - Added the discovery universe: SEC N-PORT top 10 holdings of 12 sector ETFs -> core.universe_members (migration 0020), point-in-time from each filing date. Live: 115 names.
    - Prices, filings and news sources and the screen use config tickers + discovery. Transcripts stay on the watchlist; backfills stay exact.
  - Running `agent run ingest-evening --force` live to load the new names (Tiingo 48 req/h -> ~2-3 h; long-running).
- 2026-12-06 ~13:30 ET: owner's ✅ on proposal #2 landed on the diff part, which the bot didn't track. Fixed: every part is tagged and recorded (96e9772); the bot replays missed ✅ on startup and supersedes proposals made against an older prompt (7d700b3, migration 0021). #2 is superseded (made against v4). gate-e2e now uses its own seeded replay fixture (1e1ea83). Proposal #3 posted (replay PASS, $0.22); it waits for the owner's ✅, then `agent bot --once` processes it.
- 2026-12-06 ~13:50 ET **H17 done: the full proposal -> replay -> ✅ -> commit cycle completed.** The owner's ✅ on proposal #3 produced commit 9177727 "Approved prompt: generator v6 (proposal #3)" on local branch `prompts/approved` (not pushed; the owner pushes).
  - Bugs found on the way, all fixed:
    - The bot used agent_test while environment=test, so ✅ targets weren't found; it now uses the live DB like the jobs.
    - The gate commit failed when gitleaks wasn't on PATH; it now uses the full Windows PATH.
    - A failed commit is retried on the next ✅.
    - The bot hung printing ✅ on a cp1252 console; the CLI now writes UTF-8 with replacement.
    - Replayed no-op ✅ are silent.
  - Note: proposal #3's prompt (generator v6) was approved on the TEST fixture. It lives only on `prompts/approved`; the build branches keep v5.
- 2026-12-06 ~14:30 ET. The gate now goes further, at the owner's request.
  - The approved commit is followed by a push of `prompts/approved`, a PR via the GitHub CLI and an e-mail through the agent's Gmail authorization. The e-mail goes to the authorized account; the address is never stored.
  - The outbox keeps only this repo's PR links.
  - Executables are resolved on the full Windows PATH (40b1195).
  - PR #1 opened (TEST proposal #3, prompts/approved -> build/phase-7): https://github.com/DPietrow/Always-On-Investment-Agent/pull/1. The "ready for review" e-mail was sent by the agent's own sender.
  - The owner installed the GitHub CLI, ran `gh auth login` (DPietrow, repo scope) and granted Gmail consent (read + send). **Gmail done:** contract test PASS; first live newsletter ingest stored 63.
- 2026-12-06 ~12:55 ET **H16 done (P5.6 + P5.8).**
  - The owner registered all 16 tasks + wake-test from an elevated window. The first attempt failed with "Access is denied" from a non-elevated window; the script now checks for elevation first (dac52e0).
  - Wake test: Windows' wake source was the timer for `\InvestmentAgent\wake-test`. The task ran at 12:48:30 (exit 0) and posted to #test-log. The recover task fired on resume at 12:49:07 (job_runs success).
  - Phase 5's remaining manual checks are satisfied.
  - Cost reports: agent.llm_spend ledger (migration 0022), the budget guard reads it, daily cost-report job (#log + e-mail), `agent cost`.
- 2026-12-06 ~13:10 ET **H13 done: the owner approved the verifier rubric.** It is v1, the draft note was removed, and from now on only the owner edits it. Layer 2 (Opus, rubric v1) is now wired into the report and buy-candidates jobs. It scores each report after posting and never delays or blocks it; scores are stored via the evaluator; injection findings and sub-4 dimensions go to #log; it's non-essential, so it stops at the budget cap. PR #1 closed by the owner. The evening ingest finished: prices for 137 tickers, 115 profiles.
- 2026-12-06 ~13:30 ET H14 kit: 20 simulated reports posted to #test-daily-report (agent eval h14 --step post); Layer 2 scored all 20 via Batch API ($0.40; scores hidden until the owner has labelled). Waiting for the owner's 👍/👎, then `agent eval h14 --step score`.
- 2026-12-06 ~13:45 ET H14: on the simulated AAPL-only reports the owner labelled 7 of 20 and said they look fine but are hard to judge; agreement on those 7 was 86% (6/7). Owner decision: judge H14 on real reports. The Phase 3 H14 check now computes from live 👍/👎 vs Layer 2 (MANUAL until 20 are labelled, then PASS/FAIL at 80%).
- 2026-12-06 ~15:00 ET H12 round 2.
  - Owner's first tagging labels: 69% precision. Fixes: followed companies only, everyday words to the resolver, feed labels verified, news summary-only = mention (0.6), 'about' >= 0.8.
  - Re-tag: on the owner's labels, precision on the 18 still-'about' tags is 94% (30/31 wrong removed); recall cost mostly ETF/market feed labels. Fresh 100-row tagging sample exported (old labels kept as tagging_sample_v1.csv).
  - Retrieval sheet v1: the owner marked all 400 relevant, so recall@8 hits its 0.40 ceiling (8 of 20 per question). The sheet also had duplicate questions and only 3 tickers (golden_queries cycling bug, fixed). Regenerated: 16 distinct questions, operating companies across sectors, 320 rows (v1 labels backed up).

## 2026-12-06 — H15 live smoke test (P4.7)
- Owner ran the 10-item script in #test-chat: all items behave as expected after three fixes.
- Fix 1 (1e23971): chat search never worked in Discord (Hit(*dict_row) unpacked column names, then crashed); errors now answer the owner and log to logs/bot.log.
- Fix 2 (33cb44b): a single proposal is merged into the answer (one message); the owner's ✅ is acknowledged in the channel. The ✅ itself always worked (DB: rule #1 retired, preference #2 active); without an acknowledgement in the history, the chat model kept calling items pending.
- Earlier this day: LLM token floor 2048 (22a34ea), re-ranker v2 (6338b24, recall@8 0.745 on owner labels; owner accepts 0.75 if model grading is close: Haiku vs owner kappa 0.28 overall, 0.61 on a held-out half).
- H15: PASS pending the owner's re-check of ✅ acknowledgements. Retag with the corrected subject judge running; then rescore H12 tagging and owner adjudication of disagreements.

## 2026-12-06 — H12 tagging: PASS (owner rulings)
- Retag with the fixed subject judge (2048-token floor): 3,863 documents, $0.17.
- Owner labels on the current tagger: 65/69 = 94.2% (original marks). The owner ruled on the 4 remaining disagreements: conceded 3 (BAC ownership article, QQQM adds Apple, PG vs CL dividends), kept 1 (market wrap is not about AMD).
- Adjudicated precision 68/69 = 98.6%. Rulings are a separate column ("adjudicated (y/n)") in the labels file; the original marks are kept and reported. A copy from before the rulings is saved next to it.
- The verify check now scores the current tagger with tagging_rescore (owner rulings applied); the old check measured the share of y marks in the exported sample.
- Cost of stricter tagging: 7 tags the owner marked correct are now "mention" level (0.6).
- H12 retrieval: achievable recall@8 0.745 with re-ranker v2. Threshold 0.80 unchanged; the owner's conditional acceptance of 0.75 is pending (model vs owner agreement: kappa 0.28 overall, 0.61 on a held-out half).

## 2026-12-06 — H15 follow-ups, H12 retrieval decision
- Owner decision (H12): retrieval bar is achievable recall@8 >= 0.75 with the re-ranker, on the fair metric (only owner-judged passages ranked). Verify now measures exactly that (golden.RECALL_BAR). Live: hybrid 0.638; re-rank 0.745 and 0.755 on two runs (70-71 of 94), so the check sits on the bar and can flip by one passage between runs: raised with the owner.
- Gmail: account mail (trade confirmations, statements, tax forms, transfers, security notices) is skipped at fetch, before the raw store. The rule matches 6 of 63 stored emails (4 trade confirmations, 2 statements), no newsletters. Purging the 6 already stored needs the owner's OK (permanent delete; raw.documents is append-only).
- Plan 10.5 violation fixed (found in H15): the chat tools used agent_reader, so the model's free-form SQL read broker lots, costs and market values. Migration 0023: chat_reader login (no broker tables, no contribution amounts) + core.portfolio_weights view (weight, average cost per share, unrealized return). Tools refuse any other login. Permission matrix extended.
- Chat: latest_price tool (end-of-day closes, point in time); query_sql lists the main tables; chat prompt v3. Live: "What is ACMR trading at?" -> last close $41.62 (2026-12-04).

## 2026-12-06 — owner decisions: recall bar 0.74, purge account mail, Berkshire ticker
- Recall bar 0.74 (owner): live re-rank runs score 0.745-0.755, so 0.75 flipped between runs.
- Purged the 6 account emails (4 trade confirmations, 2 statements) from text.documents (88 chunks, 2 tags cascade) and raw.documents (immutability trigger disabled and re-enabled in the same transaction). Label files: those rows' email text replaced with "[removed: account email]", labels kept (no score changes). Older encrypted backups still contain them until they rotate out.
- Berkshire: N-PORT spells it BRKB; SEC/Tiingo use BRK-B. ETF holdings now map share-class tickers to the SEC spelling (canonical_ticker); universe row remapped, the stray BRKB listing removed. Running tiingo + finnhub ingest (live) to fetch BRK-B.
- Next: phase close-out (verify phases 1-7, merge into main locally, tag).
- 2026-12-06 17:24 ET `agent verify phase 1`:
  - PASS ruff check
  - PASS full test suite (incl. local)
  - PASS fault injection + dedupe + watermark tests
  - PASS live contract tests
  - FAIL backfill 20+ trading days: {'finnhub': 'failed: RetryableHTTPError: finnhub: HTTP 429 from https://finnhub.io/api/v1/stock/earnings'} 27 trading days; docs=8 chunks=274 signal days=27
  - PASS zero gaps (prices + daily FRED)
  - PASS 100% rows have available_at
  - PASS idempotent rerun adds zero rows
  - PASS tagging precision >= 0.95
  - FAIL retrieval recall@8 >= 0.74: 0.723 with the re-ranker (hybrid alone 0.638); owner set the bar at 0.74 (H12, 2026-12-06)
  - PASS gitleaks full history
- 2026-12-06 17:26 ET `agent verify phase 2`:
  - PASS ruff check
  - PASS full test suite (incl. local)
  - FAIL 20+ simulated report days, within limits, with threads: 25 days; missing threads ['2026-10-05', '2026-10-06', '2026-10-07', '2026-10-08', '2026-10-09']; too long []; failed report jobs 0
  - PASS failure paths (newsletter missing, Discord error, generator error)
  - PASS golden render tests
  - MANUAL one live 8:30 Task Scheduler trigger in the test channel: needs scheduled-task registration (P5.6, owner gate H16 / S4)
  - PASS gitleaks full history
- 2026-12-06 17:28 ET `agent verify phase 3`:
  - PASS ruff check
  - PASS seeded errors 100% caught, 0 false failures
  - PASS ledger: no backdating; control arm logged
  - PASS rubric approved by owner (H13)
  - PASS injection suite (live): none followed, all flagged
  - MANUAL Layer 2 agreement >= 80% on 20 owner-labelled reports (H14): 0 labelled live report(s), agreement n/a (react 👍/👎 on real reports)
  - PASS gitleaks full history
- 2026-12-06 17:32 ET `agent verify phase 4`:
  - PASS ruff check
  - PASS full test suite (incl. local)
  - PASS tool permission tests (every write refused)
  - PASS bot connects to the test server
  - PASS 30+ conversation scenarios (live)
  - MANUAL live smoke test: owner runs the 10-item script in the test channels (H15): owner step (P4.7)
  - PASS gitleaks full history
- 2026-12-06 17:33 ET `agent verify phase 5`:
  - PASS ruff check
  - PASS full test suite (incl. local)
  - PASS six outage simulations + concurrency test
  - PASS slots, /away, missing-report check, runner, task XML
  - PASS task XML exports and validates
  - PASS restore drill: newest offsite backup (live)
  - MANUAL tasks registered under the owner's account (P5.6): owner step (H16, S4)
  - MANUAL real-hardware wake + recovery on resume (P5.8): owner step (H16)
  - PASS gitleaks full history
- 2026-12-06 17:35 ET `agent verify phase 6`:
  - PASS ruff check
  - PASS full test suite (incl. local)
  - PASS sync, CSV, reconciliation, claims, contributions
  - PASS boundary tests for every limit + wash-sale flag
  - PASS synthetic adoption scenarios
  - PASS live sync matches a same-day Fidelity CSV (every ticker and quantity)
  - PASS database scan finds no account numbers (live)
  - PASS gitleaks full history
- 2026-12-06 17:36 ET `agent verify phase 7`:
  - PASS ruff check
  - PASS full test suite (incl. local)
  - PASS outcomes, judge, replay rule, gate, scoreboard (simulated data)
  - PASS judge names the seeded failure pattern (live Opus)
  - MANUAL regression rule live: worse prompt blocked, better passes (agent eval replay): recorded in PROGRESS.md (Batch API, ~$0.5 per pair)
  - MANUAL full proposal -> replay -> ✅ cycle in the test channels (H17): owner reacts ✅ to the [TEST] proposal with `agent bot` running
  - PASS gitleaks full history
- Exit-run notes (2026-12-06): phase 1 backfill FAIL = Finnhub 429 from my concurrent BRK-B ingest (transient). Phase 2 thread FAIL = check bug: the H14 rating prompts are channel messages linked to the same sim runs; the check now asks per report (d8eaf23). Phase 1 recall FAIL = real: re-ranker recall varies by run and the corpus changed (65 new Finnhub docs). Re-measured: low effort 0.702/0.723/0.734 (mean 0.72), medium 0.691/0.745/0.745 (0.727), 900-char passages 0.705, 3-vote combined 0.734/0.713. Three improvement attempts made no difference; the earlier 0.745-0.755 was a favourable sample. Bar decision back to the owner (S2/S3).
- Finnhub: BRK-B returns no news; queries use BRK.B (finnhub_symbol), stored rows keep BRK-B. Tiingo hit its hourly limit; BRK-B prices arrive with the evening ingest.
- 2026-12-06 17:44 ET `agent verify phase 2`:
  - PASS ruff check
  - PASS full test suite (incl. local)
  - PASS 20+ simulated report days, within limits, with threads
  - PASS failure paths (newsletter missing, Discord error, generator error)
  - PASS golden render tests
  - MANUAL one live 8:30 Task Scheduler trigger in the test channel: needs scheduled-task registration (P5.6, owner gate H16 / S4)
  - PASS gitleaks full history
- 2026-12-06 17:54 ET `agent verify phase 1`:
  - PASS ruff check
  - PASS full test suite (incl. local)
  - PASS fault injection + dedupe + watermark tests
  - FAIL live contract tests: tiingo-prices: RetryableHTTPError: tiingo-prices: HTTP 429 from https://api.tiingo.com/tiingo/daily/SPY/prices
  - FAIL backfill 20+ trading days: {'tiingo-prices': 'failed: RetryableHTTPError: tiingo-prices: HTTP 429 from https://api.tiingo.com/tiingo/daily/SPY/prices'} 27 trading days; docs=1077 chunks=1
  - FAIL zero gaps (prices + daily FRED): {'SPY': 27, 'QQQ': 27, 'XLK': 27, 'SMH': 27, 'XLB': 27, 'XLC': 27, 'XLE': 27, 'XLF': 27, 'XLI': 27, 'XLP': 27, 'XLRE': 27, 'XLU': 27, 'XLV': 27, 'XLY': 27, 'AAP
  - PASS 100% rows have available_at
  - PASS idempotent rerun adds zero rows
  - PASS tagging precision >= 0.95
  - FAIL retrieval recall@8 >= 0.74: 0.734 with the re-ranker (hybrid alone 0.638); owner set the bar at 0.74 (H12, 2026-12-06)
  - PASS gitleaks full history

## 2026-12-06 — H12 retrieval: final owner decision
- Bar: achievable recall@8 >= 0.70 with the re-ranker, fair metric, mean of 3 runs (golden.RECALL_BAR / RECALL_RUNS). Replaces 0.74, which was based on two favourable runs.
- Next: rerun phase 1 exit (Tiingo hourly limit should have reset), then merge phases 1-7 into main locally and tag.
- 2026-12-06 18:40 ET `agent verify phase 1`:
  - PASS ruff check
  - PASS full test suite (incl. local)
  - PASS fault injection + dedupe + watermark tests
  - PASS live contract tests
  - PASS backfill 20+ trading days
  - PASS zero gaps (prices + daily FRED)
  - PASS 100% rows have available_at
  - PASS idempotent rerun adds zero rows
  - PASS tagging precision >= 0.95
  - PASS retrieval recall@8 >= 0.70 (mean of 3 runs)
  - PASS gitleaks full history

## 2026-12-06 — Phase 8 started (build/phase-8 from main 5f7b61c)
- Phases 1-7 merged into main locally and tagged phase-1..7-complete; owner pushed main and tags.
- P8.2 README draft (fe216d9): description, capabilities, monthly cost (AI ~$5-10 from the spend ledger and sim runs; data free tiers; optional Tiingo Power $30 and roic.ai Individual $24; electricity), Windows 11 install from zero. winget IDs checked with `winget show`; pgvector steps from the official README (v0.8.7, VS 2022 Build Tools); Google's 7-day refresh-token expiry for External apps in Testing status confirmed in Google's OAuth docs. Not run end to end on a clean machine. golive scan: CLEAN. Awaiting owner review before merging into main.
- Owner action flagged: if the Google Cloud project is in Testing status, the Gmail token from 2026-12-06 expires around 2026-12-13; publish the app and rerun `agent auth gmail`.

## 2026-12-06 — P8.1 go-live (owner H18)
- Owner approved go-live: config `environment: live` (backup config.yaml.bak-pre-golive). Bot restarted; `agent ping` posted to the live #log; the bot can see the live #daily-report, #chat, #proposals and #log (Discord API 200). No bot errors logged.
- First live report: the scheduled 8:30 ET run on Monday 2026-12-07.
- Simulations, H14 posts and the end-to-end gate check refuse to run while live (they never post to real channels).
- Owner will delete the test channels. Their IDs stay in config.yaml (the schema requires the block); commands that post to them are disabled while live.

## 2026-12-06 — P8.3 pre-publication scan
- gitleaks over all refs: 140 commits (149 incl. 9 merges), no leaks.
- History blob scan (all 546 reachable blobs): no owner Discord ids, no import-file account number, no account-number shapes, no e-mail addresses in content, no data files, no newsletter passages (13,198 shingles). 5 matches to broker dollar figures in tests/test_fidelity_csv.py are synthetic round fixture values ($1,000/$3,000/$4,000), not real data.
- Commit metadata: 146 commits carry the owner's personal Gmail as author; owner accepts (it is already public on their website).
- Open Dependabot PRs #2-#4 (checkout v7, setup-uv v7, gitleaks-action v3): lint and tests pass; gitleaks failed on every PR with 403 because the job lacked pull-requests:read. Fixed in ci.yml.
- Owner removed Dependabot version updates (.github/dependabot.yml deleted); open PRs #2-#4 closed unmerged.
- Owner bug (2026-12-06): the broker sync asked in #chat about MSFT claim #6, but the question was never stored in agent.messages, so the chat model didn't know what "it did not, disregard that" meant, and it had no claim tools. Fix: sync questions are tagged [claim #N] and recorded in the chat history (migration 0024: broker_sync may insert agent.messages); claims gain a 'retracted' status; chat tools list_trade_claims / retract_trade_claim (only open or asked chat claims; broker-confirmed ones stay); chat prompt v4. Live check: reply "It did not. Disregard that." to a tagged question -> claim retracted in one turn. Claim #6 (the H15 test claim) retracted per the owner.

## 2026-12-06 — P8.3 done, P8.4 in review
- P8.3: owner made the repo public. Checked signed out: repo page and raw README return 200; API visibility "public". CI green on main 01a66ab.
- P8.4: website repo branch `argus` (4a73ad6, not pushed): Athena replaced by Argus in the section, App, scene map and both constellation files; links to the public repo. `npm run build` OK; `npm run lint` has one error that predates this change (unused `horizon` import in sceneMap.js). Local preview on http://localhost:4173 for the owner; push to the site's main (Vercel deploy) only after owner approval.
- 2026-12-06 19:14 ET `agent verify phase 8`:
  - PASS ruff check
  - PASS full test suite (incl. local)
  - PASS gitleaks full history
  - PASS no real data in tracked files (pre-publication scan)
  - PASS Layer 1 passes on >= 95% of live runs
  - MANUAL switch to the real channels: environment live (P8.1): owner step (H18, S4)
  - MANUAL make the repository public (P8.2): owner step (H18, S4)
  - MANUAL exit: 30 LLM + 30 rules-only picks at their 3-month checkpoint, then the kill criterion (agent golive status): paper trading: sample size, not time
- P8.4 done: Argus live on davidpietrow.com (website main 98025e5, Vercel deploy confirmed ~20 s after push; live bundle has the Argus section and repo link, no Athena). Pre-existing lint error fixed (unused horizon import).
- Phase 8 exit checks now test the real state: environment live (P8.1) and repo public via an unauthenticated GitHub API request (P8.3); both PASS.
- Website polish (owner-approved, website main dcc59b8, live): constellation and contact panel centered (sized to the page container), gaps between projects 80vh -> 35vh (page 12,200 -> ~9,450 px), brighter project and hero text, link-preview tags and a 1200x630 og-image, star favicon (replaced the Vite logo), prefers-reduced-motion support, stack lines for all five projects (from each repo's dependency files). Verified live: deploy ~20 s, centering at 953 px on 1920, no horizontal overflow, "Begin the journey" and star navigation land on target.

## 2026-12-06 — Owner bug: GOOGL "full evaluation" had no transcript or filing text
- Cause 1: roic.ai transcripts were fetched only for the 12 watchlist tickers (2 are companies). Cause 2: EDGAR live runs added the 115 discovery names but only from the 3-day incremental window, so names added on 2026-12-06 never got their latest 10-K/10-Q (GOOGL: 0 filings, XBRL facts only). Cause 3: chat prompt v4 didn't make an evaluation gather management commentary, so the bot answered from numbers and offered transcripts as a follow-up.
- Owner chose both fixes:
  - Nightly: roic covers the discovery universe, asking only tickers that are due (no transcript, or the newest is > 75 days old). EDGAR gives a ticker with no stored 10-K/10-Q a 400-day catch-up for the report forms only.
  - Chat: new tool fetch_company_documents (agent.inbox.ondemand): one ticker's 2 latest transcripts + 400 days of 10-K/10-Q sections + XBRL facts, ingested as ingest_writer on its own connection, indexed, logged as job fetch-docs:<T>, 12 h cooldown, nightly watermarks untouched. Only offered when the bot has a fetcher.
  - Chat prompt v5: an evaluation searches the transcript and MD&A first and fetches them if missing; no "want me to look that up?" for research it could do now. MAX_TURNS 6 -> 8.
- Verified: ruff clean; full suite 817 passed. Live: fetch_company_documents("GOOGL") in 50 s stored the Q2+Q3 FY2026 call transcripts, the FY2025 10-K and three 2026 10-Qs (Items 1A, 2, 7), all indexed (3-36 chunks each); a repeat call returned from the cooldown with no network. chat_reader search "capex outlook" for GOOGL now returns the CFO's Q3 prepared remarks and the Q3 10-Q MD&A.
- The first nightly run after this will catch up ~115 names (roic ~350 requests at 30/min ≈ 12 min; EDGAR 10-K/10-Q sections for each). The running bot needs a restart to load the tool and prompt v5.
- Owner follow-up: a 50 s wait looks like a broken bot. Added (chat.progress):
  - Discord typing indicator while the bot works.
  - After the model's first step, the answer time is estimated (time so far + tool time + 2 more steps of the same length). If it's over 15 s, the bot posts one acknowledgement right away with the estimate, naming the download when it's fetching a company's documents.
  - A 15 s fallback "still working" if the estimate was too low. One update if a download starts after the acknowledgement.
  - Acknowledgements are posted but not stored in agent.messages, and nothing is posted after the answer.
  - The fetch estimate comes from data: cooldown 1 s, company already stored 8 s, else the median of past first downloads (live: 49 s, from the GOOGL run).
  - EDGAR no longer re-downloads filings already in raw.documents. Live: re-fetching AAPL took 1.9 s.
  - New agent.clock.stopwatch() for durations (the no-direct-time rule stays).
  - ruff clean; full suite 827 passed.
- Owner approved: build/phase-8 pushed and merged into main (7a74f4d, pushed). Bot restarted through the \InvestmentAgent\bot scheduled task (22:27 ET) on the new code: chat prompt v5, fetch_company_documents, slow-answer acknowledgements. No errors in logs/bot.log.
- Owner request: dates in Discord read "December 7th, 2026" instead of 2026-12-07. One conversion where text leaves for Discord (outbox sanitize, split_messages before measuring the 2000-char limit, report thread names), so report titles, report text and source lines, chat answers and alerts all match. Timestamps (2026-10-30T16:31) and invalid dates are left alone; agent.messages keeps ISO dates (what the model reads back). Away note and welcome-back digest gained a comma after the weekday. 6 tests updated to the new format, new test_dates_read_as_words; full suite 828 passed. Bot restarted 22:51 ET on this code.
- Owner request: on-demand buy candidates from chat. Owner decisions: picks tracked but not scored; max 2 a day.
  - Chat tool run_buy_candidates (chat prompt v6) -> runner.on_demand_buy_candidates: the same Opus buy-candidates run, logged as job/run `buy-candidates-chat`, posted in #chat with a thread ("Buy candidates (on demand) ..."), 2 per ET day (failed runs count; skipped don't), one at a time.
  - Picks go to agent.recommendations and outcomes are measured. The scoreboard (_rec_excess) and the kill criterion (golive.exit_status) exclude ON_DEMAND_BUY_JOB. pick_performance shows source_run.
  - The acknowledgement says it's running and gives the median of past buy-candidates run times (default 180 s).
  - Outbox post_report takes a channel; run_report takes job_name/channel.
  - Full suite 834 passed. Not run live: it would post to the real #chat and spend Opus; the owner can try it.
- Owner feedback (chat): (1) a memory proposal was acknowledged twice: the model announced it, then the bot appended the proposal line. Chat prompt v7: the proposal and its ✅ line are added automatically; the model doesn't announce them. (2) "around 2026-12-20:" wasn't written out: the date rule skipped anything followed by ':'; now only ':<digit>' (a time) is skipped. (3) the bot couldn't see its on-demand run count (chat_reader can't read job_runs): run_buy_candidates check_only returns used/left without running (no permission change). Full suite 835 passed.
- Owner declined memory #3 (the Dec 20 buy-candidates follow-up; the Dec 15 report covers it): marked retired (was proposed, never active) so the welcome-back digest stops counting it.
- Owner request: ❌ declines what ✅ approves, with a red-X acknowledgement, and declined items no longer count as waiting.
  - Migration 0025: memory status 'declined'; agent.decline_memory and agent.reject_proposal (SECURITY DEFINER, EXECUTE for agent_reader only).
  - ❌ on a memory proposal -> declined ("❌ Dropped: ..."). On a retire request -> "❌ Kept: ..." (nothing stored, so startup replay stays silent). On a #proposals post -> rejected ("❌ Proposal #N rejected ...").
  - Prompts now read "React ✅ to keep it or ❌ to drop it" / "✅ to retire it or ❌ to keep it" / "✅ to approve ... or ❌ to reject". Startup catch-up replays missed ❌ like ✅.
  - Applied 0025 live; memory #3 set to declined (was marked retired earlier).
  - Full suite 838 passed.
- Owner feedback on the first live daily report (December 7th): it came in 3 messages; unclear where to react, and the portfolio question said "reply in this thread" but sat in message 3 with no thread.
  - Every part is recorded with the run (👍/👎 counts on any part; before, only part 1).
  - The thread hangs off the last part, which ends with a footer ("Rate this report with 👍 or 👎 on any part. Questions: reply in the thread on this message.").
  - The portfolio question is the first message inside the thread ("Reply here"), recorded in the thread's history. If it can't be posted it's logged and asked again next time.
  - Also from that report: SPAXX (cash sweep) moves no longer become trade questions; same-day repeat fills are grouped ("bought AAPL (date, 2 orders)"); Signals lines lost the stray ".;".
  - Open: the report said "with the picks first, as you asked" (memory #2) but the renderer's section order is fixed (Macro first). Asked the owner.
  - Full suite 840 passed.
- Owner approved: report sections now Picks -> Watch items -> Holdings & watchlist news -> Macro -> Your open questions -> Sources (memory #2, "lead with the picks"); citation numbers follow the reading order; order asserted in test_golden_render_structure. Full suite 840 passed. Pushed build/phase-8 and merged into main.
- 2026-12-07 owner asked why the Dec 7 report had only 2 picks (AAPL, GOOGL). Live packet: 139 universe -> 114 screened -> 89 passed -> top 8 by score (MAX_CANDIDATES); all 8 pick-eligible; `portfolio.names_this_period` = 2 (cash sizing, policy 1-3 names, $500 min), so 2 picks matched policy. But v5 made every item a pick in an open window, so the other 6 never appeared; GOOG and GOOGL took 2 slots; equal scores were cut alphabetically.
  - Screen: equal scores now rank lower volatility, then lower beta, then ticker (`rank_key`). ScreenResult carries the CIK.
  - Packet: `one_per_company` gives share classes (same CIK) one slot before the cap of 8 (held class, else watchlist class, else best-ranked).
  - Generator v6: picks = `portfolio.names_this_period` when the evidence supports it; strongest remaining candidates follow as watch items (runners-up), up to 5 items; "shorter" means tighter wording, never fewer items. Policy (1-3 names) unchanged.
- 2026-12-07 owner request: watchlist sync + chat commands. Effective watchlist = config seed + tickers in the latest broker snapshot (cash/money market excluded) + owner adds - owner removals; resolved when each ingest_writer/agent_reader job starts (runner.dispatch, on-demand buy run, on-demand fetch). Backfills/replays keep the config list.
  - Migration 0026: agent.watchlist_changes (proposed -> active on ✅ / declined on ❌; one active change per ticker, older superseded), writable only via SECURITY DEFINER propose/confirm/decline functions; core.held_tickers view (names only) for ingest_writer/agent_reader.
  - Chat v8: list_watchlist, propose_watchlist_change (add needs a known security; remove needs a watched ticker); proposal message tagged [watch #N]; ✅/❌ acknowledged; digest counts pending changes.
  - tests/test_watchlist.py (13); permission matrix extended.
  - Deployed: pushed build/phase-8, merged into main (2d90c16), migration 0026 applied live, bot restarted (watchlist = the 12 config tickers; current holdings are the same 12).
- 2026-12-07 CI red since the watchlist commit: 9 test_watchlist tests failed password auth for agent_reader in CI only. conftest set 'ci-only-reader' (reader_dsn) but role_dsn('agent_reader') set 'ci-only-agent_reader', so whichever ran last won. All CI fixtures now use 'ci-only-<role>'.
- 2026-12-07 owner request: market synopsis in the daily report, read first as context for the picks. Full suite 869 passed; live dry run (read-only, agent_reader) built 7 stories in 0.2s, each with 2 outlets. Known limit: syndicated copies (24/7 Wall St on Yahoo) count as 2 outlets.
  - Finnhub general feed (`/news?category=general`, free tier, ~100 Reuters/CNBC headlines, no history): live runs only, doc_type `market_news`, no ticker label; indexed and tagged like news (chunk header "[Market | Finnhub | date]"). Contract check extended.
  - Packet v4 `market`: stories since the previous close (>= 24h) from the general feed and newsletter chunks, grouped at cosine >= 0.74 (calibrated on live news: same event >= ~0.74, related ~0.70), ranked by distinct outlets (company news corroborates, and can be the second excerpt, but never seeds); corroborated first, single-outlet fill to 4, max 8 stories x 2 excerpts (600 chars). `Packet.excerpts` covers candidate + market excerpts (render, citation check); pick evidence and the ledger still use candidate excerpts only.
  - Generator v7: the `macro` key is the market synopsis (benchmarks + market stories + FRED, 2-6 bullets, cite every story, skip non-market news). Rendered first as "Market synopsis", then Picks, Watch items, Holdings & watchlist news.
  - Deployed: pushed build/phase-8, merged into main (3b6f51b, CI green), bot restarted. First live synopsis: the next morning report after tonight's evening ingest.
- 2026-12-07 owner request: live quotes in chat only. `agent/chat/quote.py` LiveQuotes (Finnhub /quote, free tier, real-time: NVDA quote was 22 s old in a live check; unknown symbols return zeros -> "no live quote"); chat tool `live_quote` (price, change vs previous close, day range, quote time ET, minutes old, market open/closed); never stored. Chat prompt v9: live_quote for "where is X trading", latest_price as fallback/history. tests/test_live_quote.py incl. a source scan: nothing under generate/inbox/sim/evals/schedule/runner references live quotes. Bot without the Finnhub key still starts (tool says unavailable).
  - Deployed: pushed build/phase-8, merged into main (5eac310, CI green), bot restarted on chat v9.
- 2026-12-07 owner report: a declined memory proposal (#3, "follow up around Dec 20"; ❌ at 23:59 Dec 6, minutes before ❌ acknowledgements shipped) kept being cited in chat as "your note", and "disregard it" got "it isn't active, don't ✅ it". Cause: the model reads its last 20 messages, where the old proposal text stood with no outcome, and list_memory showed active items only.
  - History: the bot's own messages carrying [memory #N] / [retire #N] / [watch #N] get "(status now: ...)" with the item's current state (memory.status_note), so old proposals are never read as live.
  - list_memory returns {active, pending}; new tool withdraw_memory_proposal (owner's words in this message; same as ❌; refused unless still proposed). Chat prompt v10: the status line overrides the message; declined/retired items are never cited as the owner's.
  - Deployed: pushed build/phase-8, merged into main (c770652, CI green), bot restarted on chat v10.
- 2026-12-08 Dec 8 daily report posted with "⚠️ Automated checks still failed after one retry: numbers: [11100000000.0, 3600000000.0]". The report was right: "Cloud operating income rose to $11.1B from $3.6B" comes from the GOOGL 10-Q segment table "(in millions)" (3,594 -> 11,121); Layer 2 had confirmed it. Layer 1 ignored the table's unit note.
  - Verifier L1 v4: numbers after "in thousands/millions/billions" in a packet text also count at that scale, up to the next unit note (`_table_numbers`). Numbers before the note and invented figures still fail; all seeded errors still caught. Re-checking the live Dec 8 report: no unsupported numbers. Full suite 882 passed.
  - Not changed: the report had 0 picks (names_this_period = 2) and 4 watch items; the generator judged the evidence watch-grade and L2 calibration passed. Its "with picks first" line comes from memory #2 ("lead with the picks"), which predates the owner's synopsis-first choice.
- 2026-12-08 owner request: when a report has no picks, still print the Picks section with the reason ("not enough evidence"), and start measuring it.
  - Generator v8: new `pick_shortfall` key; with fewer picks than `names_this_period` in an open window or buy run, one or two sentences on which bar the strongest candidates missed. Numbers in it are checked by L1.
  - Render: **Picks** always appears. `PickSlots.note` (deterministic, from the packet): window closed -> "No picks today: the contribution window is closed (next expected ...)"; no cash -> says so; every eligible candidate already picked -> "Only N candidates had evidence from two independent sources"; otherwise "No picks today (N slots open). <model's reason>" (or "1 pick today (2 slots open). ..."), default "The evidence wasn't strong enough for a pick."
  - Migration 0027: agent.runs gains pick_slots, pick_eligible, picks_made, pick_shortfall (the posted line); earlier runs backfilled from their packets (Dec 7 2/2, Dec 8 0/2 with 8 eligible, reason not recorded then). Applied live (the scheduled report runs from this working tree).
  - Measurement: the monthly scoreboard adds "Pick slots: reports in <last month>" (slots filled %, no-pick and partly-filled reports, how many from too few eligible, window-closed reports); scheduled live reports only. Chat's query_sql hint lists the columns.
  - Full suite 887 passed.
  - Deployed: pushed build/phase-8, merged into main (281fbd1, CI green), migration 0027 applied live, bot restarted.
- 2026-12-08 owner rated the Dec 8 report 👍 on each of its 4 parts: 4 label rows for run 4. Should be one rating per report.
  - Bot: a 👍/👎 that repeats the report's current (latest) rating is not stored ("already rated"); a changed rating is, and the latest wins.
  - Weekly judge `gather`: owner label counts are one per report (latest); feedback notes all kept. Monthly calibration already took the latest per run.
  - The 3 duplicate rows on run 4 remain in the live DB (harmless: every reader now counts one per report).
  - Full suite 888 passed.
- 2026-12-08 owner request: taking a 👍/👎 off a report should un-rate it (it was ignored: only reaction adds were handled). Replaces the per-run dedupe above.
  - Migration 0028: agent.human_labels.message_id (the report part reacted on); a removal is stored as up_removed/down_removed (agent_reader is INSERT-only).
  - agent/ratings.py: each thumb on each part is tracked; a report's rating = the newest thumb still standing on any part, none once all are off. `report_ratings` feeds the monthly calibration and the weekly judge (one per report); chat feedback rows (no message id) stand alone.
  - Bot: on_raw_reaction_remove -> on_reaction_remove; repeats store nothing; startup catch-up now syncs 👍/👎 on recent bot messages to the owner's current reactions (added or removed while offline).
  - Live data fix: the 4 legacy 👍 rows on run 4 (no message id) assigned to its 4 report parts in order; the startup sync corrects any mismatch.
  - Full suite 889 passed.
- 2026-12-09 Dec 9 daily report missing. Windows Update restarted the PC at 02:31; Ollama starts only from a Startup-folder shortcut (at logon), so it was down while the scheduled tasks ran unattended. ingest-morning (06:00), newsletter-poll (08:10) and report (08:30) failed with "Failed to connect to Ollama"; correction: the Startup shortcut did start it at 09:37, ~2 min after the 09:35 logon (the first check ran before that). Ollama verified at ~09:40 (0.40.21, qwen3-embedding:0.6b). Owner then approved the re-run and an Ollama boot task.
  - 09:43 owner approved: re-running ingest-morning -> newsletter-poll -> report now (report window open to 12:00); Ollama boot task; plus two changes (missing-report alert names the cause; Gmail sender fallback for the ingestion day).
  - Re-run: ingest-morning 09:42 -> 10:02 ok, newsletter-poll 10:03 ok, report 10:03 ok (posted 10:04).
  - Missing-report alert (`agent/schedule/diagnose.py`): failed report and upstream jobs with their errors, known cause (Ollama, LLM budget, Anthropic API, database), whether Ollama answers now, a PC restart in the last 24h with Windows' reason (event 1074/6008 XML; "Windows Update" for TrustedInstaller/MoUsoCoreWorker), and whether it will be retried. Found: a failed report marks its slot `missed`, and recovery only replays slots that never ran, so failures are never retried automatically; the alert now says so.
  - Gmail: besides label:investments, an inbox search for the known newsletter senders (From addresses of already-ingested mail), today's mail only (after: = ET midnight in epoch seconds); account mail still skipped. Already-stored message ids are skipped: labelIds changes (UNREAD) had made 2 duplicate raw/text rows. First live run caught 1 (Axios Markets, unlabelled).
  - Ollama boot task tried and dropped: with a server already on 11434, the Ollama app retries `ollama serve` every second (seen live). Instead the live embedding jobs (ingest-morning/evening, newsletter-poll, report, buy-candidates) start `ollama serve` for the job only if nothing answers, and stop its process tree after (`agent/inbox/ollama_server.py`); verified end to end with the app stopped. Nothing to register.
  - Owner's Gmail filter (owner request, done in the browser): the Investments filter's From now also lists the Axios (markets, macro, ai.plus, closer x2) and The Daily Upside senders; not applied to existing mail. SnapTrade marketing (hey@go.snaptrade.com) was labelled once by hand and is left out.
  - Full suite 907 passed.
  - Deployed: pushed build/phase-8, merged into main (4c1a1bd, CI green). Live already (scheduled jobs run from this working tree); bot not restarted (no bot code changed).
- 2026-12-10 Report said 24/7 Wall St hadn't arrived; owner saw it labelled in Gmail at 8:10. Cause: newsletter-poll ran a single Gmail pass (source:gmail 08:10:03-08:10:05) and the email landed just after; the report's wait loop re-reads the DB only (ReportDeps.refresh_inbox is never wired live), so nothing fetched Gmail again before 8:40. Dec 9's copy came at 8:07, inside the single pass. PROJECT_PLAN line 294 specifies polling every 2 minutes; the handler never did.
  - Fix: newsletter-poll now fetches Gmail every 2 minutes from 8:10 until the anchor is indexed, up to 8:39 (the report's last check is 8:40). Indexing/signals run only when new mail is stored (signals are stamped per run), plus once at the end if none was; run late (recovery) it is one pass; only the last pass's failure fails the job. `_pipeline` split into `_ingest_sources` + `_index`. tests/test_newsletter_poll.py (6).
  - Today's copy is picked up by tomorrow's 08:10 poll (label query reaches back to history_start) and is in tomorrow's data, as the report's banner said.
  - Full suite 913 passed.
  - 09:54 owner asked for a re-run with 24/7 Wall St (landed 08:10:49, 46 s after the single poll's fetch). newsletter-poll run by hand (picked it up), then the report posted 09:56 as a late supplementary run, stored as job `report-rerun` (run 10; outside the scoreboard, no second control baseline, slot untouched). L1 6/6 and L2 4/4 passed; $0.07. The 24/7 issue is in the packet but the generator cited none of its excerpts.
- 2026-12-12 owner report from #chat (00:06-00:12): (1) the on-demand buy-candidates run posted as "Daily report: December 12th" with the full synopsis and holdings news, i.e. the daily report again; (2) the chat said it hadn't read the picks' full rationale, then, asked for it, said the run's report is the full rationale; (3) asked about the buy candidates due December 14th, it said none were coming (it knew December 15th only from old reports). Plus: dates spelled out everywhere ("December 11th", never "Dec 11").
  - Causes: (1) buy runs reuse the daily render and prompt, only the model changes; (2) run_buy_candidates returned tickers and confidence only; (3) the chat had no schedule context at all.
  - Buy run = pick deep-dive (owner chose it 2026-12-12): heading "Buy candidates for the <expected> contribution" + run kind (scheduled/on demand), window and how many picks the cash allows (`calendar.buy_target`: the open window, else the next); no synopsis, holdings news or open questions; picks get why now, what management says, evidence, bear case, main risk, what would change the view, portfolio fit, confidence; watch items become **Runners-up** with "Not picked". Item gains why_now/management/bear_case/change_view/not_picked (null in daily reports); `macro` may be empty only in a buy run (parse_report(buy_run)). L1 number-checks the new fields. Generator v9 (buy-run section; dates spelled out).
  - run_buy_candidates returns the posted analysis (`report`); chat v11: it has read it, never "only a summary".
  - `agent/chat/schedule_info.py`: each owner message carries a <schedule> block (now ET, next daily report, open/next contribution window, its scheduled buy-candidates run with posted/coming/not posted yet). Best effort: a failure logs and the chat answers without it. Live check now: next contribution 2026-12-15, buy-candidates 2026-12-14 7:30 PM ET (coming).
  - Dates: `humanize_dates` (every Discord post, chat included) also expands "Dec 11", "Dec. 17", "December 15", "Oct 27th" and ranges ("Dec 15-23" -> "December 15th-23rd"); month+year, times, lower-case "may" and non-days are left alone.
  - Full suite 928 passed. Live: scheduled jobs run from this working tree, so Monday's 19:30 buy-candidates run uses v9; the bot needs a restart for the chat changes.
  - Deployed: pushed build/phase-8, merged into main (ce70aee), bot restarted 2026-12-12 10:53 ET (task running, no errors in bot.log) on chat v11.
- 2026-12-12 owner review of on-demand run 14 (the new deep-dive): (1) its ⚠️ "numbers: not supported by the packet: [561000000000.0]" was a false alarm: a GOOG headline in the packet reads "$561 Billion Backlog" and L1 read only lower-case scale words, so the chat then told the owner to treat a correct figure as unverified; (2) owner request: the run's thread should hang off the chat's summary message, not the report's last part.
  - Verifier L1 v5: scale words in any case ("Billion", "BILLION") plus trillion/tn. Run 14's packet now supports 561e9. Bare lower-case m/b/k still need a currency sign.
  - On-demand runs post without a thread (post_report(thread_name=None)); the footer points to "the thread on my summary just below". The tool returns thread_name; respond records Reply.buy_run; the bot opens the thread on the last part of its summary (discord.py create_thread via BotCore.open_thread) and posts a first message there stored with the run_id, so questions in it get the full analysis as context. Best effort (logged); not when the request came inside a thread. Scheduled runs and daily reports keep their thread on the last part. Chat v12.
  - Full suite 930 passed.
  - Deployed: pushed build/phase-8, merged into main (47b7ebb), bot restarted 2026-12-12 11:04 ET (no errors) on chat v12 and L1 v5. Run 14 (owner approved): thread opened on the chat summary message 1581339557344055318 (the part the owner pointed to; new runs use the summary's last part) with a first message linking it to run 14; the old, empty thread under the analysis deleted. Run 14's report rows keep the old thread_id (harmless: nothing posts there now).
- 2026-12-12 owner request: add Finnhub's crypto news feed to ingestion.
  - FinnhubSource(crypto=...) also reads `/news?category=crypto` (live runs only, no history), stored as doc_type `crypto_news` (trust tier 2, no ticker label; the text pipeline tags what it names, e.g. COIN), chunk header "[Crypto | Finnhub | date]", tagged like other titled news. Switch: `universe.crypto_news` (default false; config.example.yaml documents it).
  - Market stories (packet v5): crypto news seeds and corroborates stories, but at most MAX_CRYPTO_STORIES = 1 story told by crypto news alone (the best covered), so its large echo-heavy feed can't crowd the synopsis. Crypto is context only: the investment policy (stocks, vol cap 45%) is unchanged.
  - Live check of the endpoint (read-only): 94 items over ~3 days, CoinDesk 49 / Cointelegraph 44 / Forexlive 1; same shape as the general feed.
  - Full suite 933 passed. Not live yet: the switch is off in the live config; turning it on needs a bot restart (the running bot's config model doesn't know the key).
  - Deployed (owner approved): pushed build/phase-8, merged into main (1ee2dff); live config `universe.crypto_news: true` (backup config.yaml.bak-pre-crypto; load_config validates), bot restarted 2026-12-12 19:20 ET (task running). First crypto fetch: ingest-morning Monday 2026-12-14 06:00 (the feed holds ~3 days, so the weekend is covered), in time for the 08:30 report.
  - Owner also subscribed to CoinDesk's newsletters (weekday, Crypto for Advisors, Crypto Long & Short); `newsletters@coindesk.com` added to the owner's Gmail `investments` filter (by browser, owner request). They arrive as ordinary newsletters: not under MAX_CRYPTO_STORIES.
- 2026-12-12 owner request: CoinDesk's newsletters share the crypto story limit.
  - `agent/inbox/outlets.py`: OUTLET_DOMAINS {coindesk.com: CoinDesk}; the Gmail source stores a newsletter from that domain (or a subdomain) as source `gmail:CoinDesk` whatever its display name, so its three newsletters count as one outlet (the chunk header keeps the newsletter's own name). The report role can't read raw mail, hence the source name, not the address, at report time.
  - Packet v6: a story is crypto-only when every seed is crypto news or a crypto outlet's newsletter (`is_crypto`); MAX_CRYPTO_STORIES = 1 covers both. No CoinDesk mail stored yet, so nothing to re-source.
  - Full suite 935 passed. Live from the working tree for Monday's scheduled runs. The bot builds on-demand buy runs in-process, so those stay on packet v5 until its next restart; harmless, since buy runs don't show market stories.
  - Deployed (owner approved): pushed build/phase-8, merged into main (a6f2bda), bot restarted 2026-12-12 19:27 ET (running, no errors) on packet v6.
  - 2026-12-12 19:40 owner-requested test ingest of the crypto feed, into agent_test (live untouched; cleaned up after): 194 stored (94 crypto, 100 general), all chunked and embedded, header "[Crypto | Finnhub | date]". Market stories since Friday's close: 4 single-outlet general stories, no crypto story (12 crypto items in the window, no cross-outlet pair). Matching works: earlier in the week CoinDesk/Cointelegraph pairs scored 0.85 and 0.84 (STORY_SIM 0.74).
- 2026-12-15 owner report: buy candidates and picks lean heavily on AAPL. Checked the ranking.
  - Cause 1 (main): signals (analyst, earnings surprise, insider, themes) were computed only for the config tickers (benchmarks + watchlist), while the screen ranks those plus the discovery universe (sector-ETF top holdings, 139 names). AAPL, the only watchlist stock passing the caps, was the only candidate that could earn signal points: 4.5 in every live run since 2026-12-09 vs at most 2.0 (beta and volatility only) for everyone else. Fix: `runner.signal_tickers` = the screen's universe (expand with discovery_top_n).
  - Cause 2: theme phrase "trade down" lost "down" (an English stopword at the phrase's edge), so consumer-trade-down counted every chunk saying "trade" (AAPL 111). `signals.usable_phrases` skips a phrase whose first or last word is a stopword (logged); themes.yaml: "trading down to cheaper", "private label". Test: every seed phrase keeps its edge words.
  - Cause 3: insider, theme and macro-tailwind signals were written only when present, so a lapsed one kept its last value (45 days; a sector tailwind for good). `signals.clear_lapsed` (in compute_all) writes 0 for a nonzero signal this run didn't write.
  - Preview on live data (rolled back): AAPL 4.5, MSFT 4.5, AXP/SBUX/NUE 4.0, PG/JPM/GILD/T/CSCO 3.5. AAPL stays first on the tie-break (volatility 25% vs MSFT's 35%), no longer by 2.5 points. Weights unchanged (owner/judge loop); noted for the owner: any positive analyst change (even +0.01) earns the full point, and themes reach their 1-point cap at 5 mentions (the single word "tariff" counts).
  - Full suite 939 passed. Live from the working tree with tonight's ingest-evening (signals) for Wednesday's report; the bot reads signals from the database, no restart needed.
- 2026-12-16 owner report: no daily report today; CoinDesk emails not labelled. Diagnosis (nothing changed yet):
  - Report: 2026-12-15 17:09 unexpected shutdown, back 19:15 (18:00 ingest-evening missed). 19:16 `recover` started a job-scoped `ollama serve` (PID 28644; the app wasn't up yet) and ran ingest-evening inline. 19:17 the Ollama app started, couldn't bind 11434, auto-updated to 0.40.22; the installer couldn't replace the in-use ollama.exe, aborted and "rolled back", leaving `Programs\Ollama\lib\ollama` (llama-server runners) deleted. 21:16 recover hit its 2 h task limit (ingest-evening takes ~2.5 h: Tiingo ~2 h) and was killed mid-Tiingo, so last night's signals never ran and the serve was orphaned. It still answers /api/version, so ensure_ollama's probe passes, but every embed fails ("llama-server binary not found"): ingest-morning, newsletter-poll and report all failed (job_runs 221/226/228). Job rows 213/214/217 stuck 'running'.
  - CoinDesk: the live Gmail `Investments` filter's From has no newsletters@coindesk.com (the 2026-12-12 browser edit didn't save). Five CoinDesk emails (Dec 12-16) sit unlabelled in the inbox. The inbox fallback can't catch them: it only knows senders already ingested via the label.
  - Hardening candidates: embed-based Ollama probe; job-scoped serve in a kill-on-close Job Object; recover's 2 h limit vs inline ingest-evening.
  - Owner approved the fix (2026-12-16). Done: orphan serve 28644 stopped (elevated taskkill; it ran in session 0); Ollama reinstalled 0.40.22 from its signed downloaded installer (11:31; lib\ollama restored, test embed OK). Gmail (account davidpietrow17, Chrome u/1; u/0 is another account with no filters): newsletters@coindesk.com appended to the Investments filter (UI shows it after reload; the filters API still lagged at first read), "apply to matching" left off (owner's Dec 12 choice), the five CoinDesk emails labelled by hand.
  - 11:45 running newsletter-poll by hand (late = single pass: stores the CoinDesk mail, indexes this morning's FRED/Finnhub docs, signals), then the report (late, owner request).
  - newsletter-poll (job_run 230) succeeded 11:43-12:00: CoinDesk mail stored as gmail:CoinDesk and chunked; this morning's FRED/Finnhub docs indexed; signals computed for the screened universe (first live run of the 2026-12-15 fix). Filters API now shows newsletters@coindesk.com. Ollama 0.40.22 serving (app's own server, session 1).
  - Report NOT posted: the poll finished at 12:00 and run_report folds after FOLD_AT 12:00 (posts nothing). Asked the owner whether to post a supplementary run anyway or let it fold into tomorrow's. Stale 'running' rows 213/214/217 (killed recover/ingest-evening) left as they are. ingest-morning not re-run (its sources had succeeded; the poll's index covered the rest).
  - Hardening (embed-based probe, Job Object for the job-scoped serve, recover's 2 h limit) not started: pending owner go-ahead.
- 2026-12-16 owner approved the three hardening changes (64976fa):
  - `embed_check()` embeds "ok" with qwen3-embedding; ensure_ollama logs `ollama.cannot_embed` when Ollama answers but can't embed (job still runs its fetching). Missing-report alert: new cause "a broken Ollama install" for llama-server errors; says "Ollama answers now but still can't embed ... reinstall Ollama" or "Ollama is up and embedding now" (probe `ollama_embed_error`).
  - Job-scoped `ollama serve` is put in a kill-on-close Job Object (`kill_with_this_process`); `stop()` closes the job (taskkill fallback). Tested on Windows: parent TerminateProcess'd -> child gone; without the job the child survives (checked by hand).
  - recover's task limit = ingest-evening + ingest-morning + newsletter-poll + report deadlines = PT12H (`tasks.recover_limit`). Task XML re-exported; NOT registered yet (S4: owner runs register-tasks.ps1 elevated).
  - Full suite 952 passed. Live probe: Ollama up, embed OK. Health check and Job Object live from the working tree with tonight's 18:00 ingest-evening. Not pushed/merged.
  - Deployed (owner approved): pushed build/phase-8 (incl. f638cdc, the 2026-12-15 signals fix), merged into main (674b338, CI green). Owner: no report for 2026-12-16 (folds into tomorrow's). Pending owner: re-register tasks (register-tasks.ps1, elevated) for recover's PT12H limit.
