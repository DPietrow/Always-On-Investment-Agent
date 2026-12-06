# Build progress

The only record of build progress (see `CLAUDE.md`, `BUILD_PLAN.md` A.5). Append-only log at the bottom.

## Current state
- **Phase:** 0 (branch `build/phase-0`)
- **Current task:** P0.2 Secret hygiene and CI (next)
- **Last green commit:** phase 0: c8e345f (P0.1)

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
| H5 Data API keys + SEC UA | partial 2026-12-06 | FRED, Finnhub, roic.ai keys valid; SEC accepted the owner's User-Agent (one call). Owner to put the UA string into config.yaml `sec.user_agent` (privacy guard: builder doesn't write the email). Finnhub free-tier gaps: see Open issues |
| H6 Gmail | blocked 2026-12-06 | Google Cloud won't switch to "In production": asks for an authorized domain. See Open issues |
| H7 Discord | done 2026-12-06 (the "hello" post waits for S4 approval) | Owner decision: **one server (Warroom)** instead of test + real. Token valid, Public Bot off, Message Content intent on. Bot is in Warroom; #daily-report, #chat, #proposals and #log are all visible with View, Send, History, Reactions, Create Public Threads and Send in Threads. Bot role can also @everyone; code will set `allowed_mentions` to none. IDs mapped in config.yaml |
| H8 SnapTrade | partial 2026-12-06 | Personal keys valid; 0 accounts (Fidelity not connected yet). Taxable account nickname recorded in config.yaml. Builder generates a Connection Portal link on request (expires in 5 min) |
| H9 Fidelity exports | done 2026-12-06 | Positions CSV (13 rows, one account nicknamed "Individual") and one History CSV (44 rows, 2026-09-11..2026-12-04) parse. Notes for P6.2: the History filename embeds the account number (never store filenames); Positions rows have extra trailing fields; footer disclaimer lines; match account names case-insensitively |
| H10 Offsite backup | partial 2026-12-06 | Passphrase stored. Offsite folder on Google Drive for desktop (path in config.yaml): exists and writable, but **the drive shows only 0.7 GB free** |
| H11 License | default | MIT (BUILD_PLAN default if unanswered); owner may change |

## Open issues
- **S3 (blocks Phase 1, not Phase 0): Finnhub free tier.** Checked 2026-12-06: `/stock/candle` (P1.3 daily prices), `/stock/price-target` and `/stock/eps-estimate` (P1.5 estimates and the estimate-revision signal) return 403. Free and working: quote, company-news, recommendation, earnings calendar, insider-transactions. Needs an owner decision on a replacement price/estimates source before P1.3/P1.5.
- **S3 (blocks P1.7): Gmail publishing status.** Checked in the console 2026-12-06: Branding has no links or logo, but "Publish app" stays disabled ("complete your configuration on the Branding page"). Google now requires home page, privacy policy and terms links on an authorized domain for every External production app, including personal use. Options are with the owner.
- **Discord test/live separation (needed by Phase 2):** with one server, the "test server" in BUILD_PLAN A.6/P2.4/P2.6 needs a replacement (e.g. separate test channels in Warroom). Owner to decide.
- **Offsite backup capacity:** Google Drive reports 0.7 GB free.
- PG16 (5433) and PG18 (5432) still have `listen_addresses='*'`. Not used by this project; owner informed.

## Assumptions
- `docs/investment-agent-project-plan.md` renamed to `docs/PROJECT_PLAN.md` (BUILD_PLAN references that path) rather than copied, to keep a single source of truth.
- Gate-free Phase 0 tasks (P0.1-P0.4, P0.8) proceed while H2/H3 are pending (owner-approved plan, 2026-12-05).

## Live LLM spend
| Phase | Spend (USD) |
|---|---|
| 0 | 0.00 (H4 key test ~$0.000003) |

## Log
- 2026-12-05 P0.1 started.
- 2026-12-05 Gate work: owner confirmed H1 repo is private. Installed gitleaks 8.30.1, Ollama 0.40.21, PowerShell 7.7.0 (winget, user scope). Pulling `qwen3-embedding:0.6b` (long-running).
- 2026-12-05 P0.1 done (c8e345f): uv sync, ruff check, ruff format --check, pytest (2 passed) all green. Added .gitattributes (LF; CRLF for .ps1/.xml) for consistent line endings with Linux CI.
