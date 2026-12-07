# Argus: Always-On Investment Agent

A personal investment research agent that runs on one Windows PC. Every trading morning it reads
the market, the news, company filings and the owner's newsletters, checks the owner's actual
portfolio, and posts a short research report to a private Discord server. The owner can chat
with it about any of it.

It **recommends; it never trades**. It has no way to place orders, nothing it produces is
financial advice, and every purchase decision stays with the owner. It is both a reliable tool
the owner uses and a case study in building an autonomous agent that improves itself under
human control.

- Design: [`docs/PROJECT_PLAN.md`](docs/PROJECT_PLAN.md)
- Build plan and task order: [`BUILD_PLAN.md`](BUILD_PLAN.md)
- Progress log: [`PROGRESS.md`](PROGRESS.md)

## What it does

**Collects and organizes research, on a schedule**
- Daily prices (Tiingo), company news, analyst estimates and earnings dates (Finnhub),
  economic data (FRED), SEC filings and fund holdings (EDGAR), earnings-call transcripts
  (roic.ai), and investment newsletters from a Gmail label.
- Tags every article with the companies it is actually *about* (not just mentions), splits text
  into passages and indexes them for hybrid keyword and semantic search with local embeddings
  (Ollama). A small model re-ranks search results.
- Everything is stored point-in-time: each fact records when it became knowable, so
  simulations and evaluations never see the future.

**Writes a daily report** (8:30 ET, trading days)
- Screens a universe of benchmarks, the owner's holdings and the largest holdings of the sector
  ETFs against the owner's investment policy (beta and volatility caps, concentration limits),
  then builds an evidence packet and has Claude write the report from it.
- Two layers of checks before and after posting: code checks every number, ticker and link
  against the packet, and a second model reviews the report against a written rubric. Failed
  reports are retried, or posted with a warning.
- Runs a rules-only "control arm" alongside, so the AI's picks are always measured against a
  simple baseline.

**Knows the portfolio, read-only**
- Syncs the taxable brokerage account through SnapTrade (read-only connection) and imports
  Fidelity CSV history. Reconciles trades, tracks contributions and checks concentration,
  portfolio beta, cash and wash-sale timing.
- The AI only ever sees portfolio **weights**, average cost and returns, never dollar balances,
  share counts or account numbers.

**Chats in Discord**
- Answers questions with read-only research tools (search, prices, past reports, positions),
  holds its view under pushback, and treats pasted text as data, never as instructions.
- Remembers rules and preferences ("never recommend tobacco") only after the owner confirms
  with a ✅ reaction. Only the owner's messages are read.

**Improves itself, with the owner in charge**
- Measures every recommendation's outcome against its benchmark.
- A weekly judge looks for failure patterns and proposes prompt edits. Each edit is replayed
  over past days and must not make results worse. The owner approves it with a ✅ in Discord,
  which commits the change and opens a pull request.

**Runs unattended**
- Windows Task Scheduler jobs wake the PC, catch up on anything missed while it was off, post
  a "welcome back" digest, and alert if a report is missing.
- Nightly database backups, a weekly encrypted offsite copy, and restore drills.
- A ledger records the cost of every model call, with a daily cost report, alerts at budget
  thresholds and a hard monthly cap.

## Estimated monthly cost

Measured from the project's own spend ledger and test runs (December 2026 prices). Running it
locally needs no servers and no cloud database.

| Item | Per month |
|---|---|
| Daily report: writing (Sonnet) + second review (Opus), ~21 trading days at ~$0.045 | ~$1 |
| Tagging new articles and re-ranking search (Haiku) | ~$0.50 |
| Weekly judge (Opus) + replay of proposed edits (Batch API) | ~$1–2.50 |
| Deeper buy-candidate run (Opus) before each expected contribution, and nightly memory extraction | ~$0.50 |
| Chat (Sonnet, about 1–2¢ per message; 100 messages shown) | ~$1.50 |
| **AI total** | **about $5–10** |
| Data: Tiingo, Finnhub, FRED, SEC EDGAR, roic.ai and SnapTrade free tiers | $0 |
| Optional: Tiingo Power (no hourly request limit) | $30 |
| Optional: roic.ai Individual (higher rate limit, more history; billed annually) | $24 |
| Electricity: a desktop left on at ~60 W is about 43 kWh, roughly $7 at $0.17/kWh; much less if it sleeps between scheduled jobs | ~$1–8 |
| **Estimated total (free data tiers)** | **about $6–18** |
| **Estimated total (with both optional paid tiers)** | **about $60–72** |

`config.yaml` sets a hard monthly AI budget (`llm.monthly_budget_usd`, default $45). Past it,
everything except the daily report stops. `uv run agent cost` shows spending at any time.

## Install on Windows 11 (starting from nothing)

Plan for about two hours, most of it creating accounts. Steps marked **(admin)** need a
PowerShell window opened with **Run as administrator**.

### 1. Install the software (admin)

```powershell
winget install --id Git.Git -e
winget install --id astral-sh.uv -e
winget install --id Microsoft.PowerShell -e
winget install --id Ollama.Ollama -e
winget install --id Gitleaks.Gitleaks -e
winget install --id PostgreSQL.PostgreSQL.17 -e --interactive
winget install --id Microsoft.VisualStudio.2022.BuildTools -e --override "--wait --passive --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"
```

- **PostgreSQL installer:** choose a strong password for the `postgres` superuser and keep the
  default port 5432 (pick another if a PostgreSQL is already installed). StackBuilder isn't
  needed.
- The Build Tools are only needed to compile pgvector in step 2.
- Close the window afterwards; new windows pick up the updated PATH.
- Python 3.12 is installed by `uv` automatically in step 5.

### 2. Set up PostgreSQL and pgvector (admin)

**Local connections only.** Open
`C:\Program Files\PostgreSQL\17\data\postgresql.conf` in a text editor (as administrator), set
`listen_addresses = 'localhost'`, then restart the service:

```powershell
Restart-Service postgresql-x64-17
```

**pgvector** (vector search). Open **x64 Native Tools Command Prompt for VS 2022** from the
Start menu as administrator and run:

```bat
set "PGROOT=C:\Program Files\PostgreSQL\17"
cd %TEMP%
git clone --branch v0.8.7 https://github.com/pgvector/pgvector.git
cd pgvector
nmake /F Makefile.win
nmake /F Makefile.win install
```

If `nmake` reports `Access is denied`, the prompt isn't running as administrator. If it can't
find `postgres.h`, check the `PGROOT` path.

**The agent's admin role.** Connect with the `postgres` password from step 1:

```powershell
& "C:\Program Files\PostgreSQL\17\bin\psql.exe" -h 127.0.0.1 -U postgres
```

Then, at the `postgres=#` prompt:

```sql
CREATE ROLE agent_owner LOGIN SUPERUSER;
\password agent_owner
\q
```

`\password` asks for the new password without showing it. Keep it for step 5.

### 3. Create the accounts and keys

Each key is stored in Windows Credential Manager in step 5, never in a file.

| Secret name | Where to get it |
|---|---|
| `anthropic` | [console.anthropic.com](https://console.anthropic.com): API keys. Also set a monthly spend limit there. |
| `tiingo` | [tiingo.com](https://www.tiingo.com): free account, API token |
| `finnhub` | [finnhub.io](https://finnhub.io): free API key |
| `fred` | [fred.stlouisfed.org](https://fred.stlouisfed.org/docs/api/api_key.html): free API key |
| `roic` | [roic.ai](https://www.roic.ai): free account, API key |
| `snaptrade-client-id`, `snaptrade-consumer-key` | [SnapTrade](https://snaptrade.com) developer dashboard: personal keys. Connect your brokerage through SnapTrade's portal with a **read-only** connection. |
| `discord` | Discord bot token (see below) |
| `backup-key` | A long passphrase you make up for the encrypted backups. Keep a copy offline: without it the backups can't be restored. |

SEC EDGAR needs no key, only your name and email as a contact string (in `config.yaml`).

**Discord**
1. Create a server with these channels: `#daily-report`, `#chat`, `#proposals`, `#log`, plus
   test copies (`#test-daily-report`, `#test-chat`, `#test-proposals`, `#test-log`). Everything
   posts to the test channels until you go live.
2. In the [Developer Portal](https://discord.com/developers/applications), create an
   application, then under **Bot**: reset and copy the token, and turn on **Message Content
   Intent**.
3. Under **OAuth2 → URL Generator**, select the `bot` scope and the permissions View Channels,
   Send Messages, Create Public Threads, Send Messages in Threads, Read Message History and Add
   Reactions. Open the generated URL to add the bot to your server.
4. In Discord, turn on **Settings → Advanced → Developer Mode**. You can then right-click the
   server, the channels and yourself to **Copy ID** for `config.yaml`.

**Gmail** (newsletters, read-only, plus sending notifications to yourself)
1. In Gmail, create a label named `investments` and filters that apply it to your newsletters.
   Never label account statements or trade confirmations (the agent skips them anyway).
2. In the [Google Cloud console](https://console.cloud.google.com), create a project and enable
   the **Gmail API**.
3. Configure the OAuth consent screen (Google Auth Platform) as **External** and add yourself as
   a test user. Then **publish the app** (Audience → Publish app). In "Testing" status, Google
   expires the sign-in after 7 days and newsletter collection stops. Publishing an app only
   you use needs no verification; you'll see an "unverified app" warning once when you sign in.
4. Create an OAuth client ID of type **Desktop app** and download its JSON file. You'll save it
   in step 5.

### 4. Get the code

In **PowerShell 7** (`pwsh`, not as administrator from here on):

```powershell
git clone https://github.com/DPietrow/Always-On-Investment-Agent.git C:\repos\Always-On-Investment-Agent
cd C:\repos\Always-On-Investment-Agent
uv python install 3.12
```

### 5. Configure and run setup

```powershell
uv sync
uv run agent secrets set pg-owner      # the agent_owner password from step 2
pwsh -File scripts\windows\setup.ps1
```

The first run creates `%USERPROFILE%\.investment-agent\` and copies `config.example.yaml` to
`config.yaml` there, then stops. Edit that file:

- `database.port`: your PostgreSQL port (5432 by default).
- `sec.user_agent`: your name and email.
- `discord`: the server, owner and channel IDs from step 3.
- `broker.taxable_account_name`: the account's nickname at the broker (never its number).
- `backup.offsite_dir`: a folder on another drive or a cloud-synced folder.
- `universe.watchlist` and the `policy` limits: your own tickers and investment rules.

Store the keys from step 3 (each command prompts with hidden input), then run setup again:

```powershell
uv run agent secrets set anthropic     # repeat for: tiingo, finnhub, fred, roic, discord,
                                       # snaptrade-client-id, snaptrade-consumer-key, backup-key
uv run agent secrets status            # shows which are stored, never the values
pwsh -File scripts\windows\setup.ps1
```

The second run creates the databases, applies the migrations, generates passwords for the
agent's least-privilege database roles (also in Credential Manager) and downloads the local
embedding model. Running it again changes nothing.

Save the Gmail JSON file from step 3 as
`%USERPROFILE%\.investment-agent\secrets\gmail_client.json`, then sign in once:

```powershell
uv run agent auth gmail
```

### 6. Check it works

```powershell
uv run pytest                                  # the test suite, against agent_test
uv run agent run ingest-evening --force        # first data load (long; see below)
uv run agent run ingest-morning --force
uv run agent run newsletter-poll --force
uv run agent run report --force                # posts a report to #test-daily-report
uv run agent bot                               # chat in #test-chat; Ctrl+C to stop
```

The first data load fetches history back to `universe.history_start`. On Tiingo's free tier
(50 requests an hour) it can take several runs an hour apart. Later runs only fetch what's new.

### 7. Schedule it (admin)

In **Power Options → Change plan settings → Change advanced power settings → Sleep**, set
**Allow wake timers** to Enable. Then, in an administrator PowerShell 7 window in the repo
folder:

```powershell
pwsh -File scripts\windows\register-tasks.ps1 -WhatIf     # list the tasks, change nothing
pwsh -File scripts\windows\register-tasks.ps1             # asks for your Windows password once
pwsh -File scripts\windows\register-tasks.ps1 -WakeTest 5 # then sleep the PC; check #log
```

The Windows password lets tasks run while you're signed out. It goes straight to Task Scheduler
and is never stored by the agent.

### 8. Go live

Watch a week or two of test reports. When you're happy with them, set `environment: live` in
`config.yaml`. Reports and chat then move to the real channels.

## Operating

| Task | Command |
|---|---|
| First-time setup (idempotent) | `uv run agent setup` |
| Store a secret in Credential Manager | `uv run agent secrets set <name>` |
| Gmail consent (once) | `uv run agent auth gmail` |
| Run one scheduled job now | `uv run agent run <job> [--force]` (`report`, `ingest-evening`, `sync-portfolio`, `recover`, ...) |
| Discord bot (owner-only) | `uv run agent bot` |
| AI spending | `uv run agent cost [--days N] [--send]` |
| Task Scheduler definitions | `uv run agent tasks list` / `uv run agent tasks export` |
| Backups | `uv run agent backup nightly` / `offsite` / `restore-drill` |
| Portfolio | `uv run agent portfolio reconcile` / `import-csv` / `adoption` / `scan` |
| Evaluations | `uv run agent eval injection` / `conversation` / `judge` / `replay` |
| Phase exit checks | `uv run agent verify phase <N>` |
| Go-live checks | `uv run agent golive scan` / `status` |

While `environment: test` is set in `config.yaml`, every Discord post goes to the test channels.

## Development

```powershell
uv sync
uv run ruff check .
uv run pytest
```

Personal configuration, data and secrets live outside the repo in
`%USERPROFILE%\.investment-agent\` and Windows Credential Manager. Nothing personal is ever
committed: a pre-commit hook and CI run gitleaks over every change.

## License

MIT. See [`LICENSE`](LICENSE).
