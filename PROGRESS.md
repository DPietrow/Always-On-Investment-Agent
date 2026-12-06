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
| H4 Anthropic key | pending | |
| H5 Data API keys + SEC UA | pending | |
| H6 Gmail | pending | |
| H7 Discord | pending | |
| H8 SnapTrade | pending | |
| H9 Fidelity exports | pending | |
| H10 Offsite backup | pending | |
| H11 License | default | MIT (BUILD_PLAN default if unanswered); owner may change |

## Open issues
- (none)

## Assumptions
- `docs/investment-agent-project-plan.md` renamed to `docs/PROJECT_PLAN.md` (BUILD_PLAN references that path) rather than copied, to keep a single source of truth.
- Gate-free Phase 0 tasks (P0.1-P0.4, P0.8) proceed while H2/H3 are pending (owner-approved plan, 2026-12-05).

## Live LLM spend
| Phase | Spend (USD) |
|---|---|
| 0 | 0.00 |

## Log
- 2026-12-05 P0.1 started.
- 2026-12-05 Gate work: owner confirmed H1 repo is private. Installed gitleaks 8.30.1, Ollama 0.40.21, PowerShell 7.7.0 (winget, user scope). Pulling `qwen3-embedding:0.6b` (long-running).
- 2026-12-05 P0.1 done (c8e345f): uv sync, ruff check, ruff format --check, pytest (2 passed) all green. Added .gitattributes (LF; CRLF for .ps1/.xml) for consistent line endings with Linux CI.
