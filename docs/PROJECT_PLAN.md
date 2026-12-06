# Always-On Investment Agent — Project Plan

**Owner:** David
**Status:** Design complete, ready to build
**Last updated:** 2026-12-05
**Repo:** public GitHub repository (code and example config only; no data, no secrets)

> This system is a personal research assistant. It recommends; it never trades. Nothing it produces is financial advice, and every purchase decision stays with the owner.

---

## 1. Goals and non-goals

### Goals
- Gather information from several independent sources every day and turn it into a concise report posted to a private Discord server.
- Recommend stocks with a **1–3 year horizon**, favoring **low-to-mid volatility** and companies positioned to benefit from **macro and industry trends over the next 12–36 months**.
- Time buy candidates to the owner's **biweekly contribution dates**; the daily report covers macro, news on holdings and watchlist, and changes to existing theses.
- Support **two-way conversation in Discord**: questions, feedback, preferences and constraints, remembered across sessions.
- **Read actual Fidelity positions** to check recommendations against the real portfolio and to learn from what the owner actually does.
- **Improve over time** through an evaluation loop with human approval at every change.
- Run entirely on the owner's **Windows PC**, with the code public on GitHub.

### Investment policy (decided 2026-12-02)

**Account in scope:** Fidelity **taxable** account only.

**Contributions:**
- Expected on the **15th and the last day of each month**. When that falls on a weekend or holiday, the expected date is the **previous trading day**.
- Average **~$2,500 per period**. Some periods will be skipped or a few days late.
- Sizing uses **actual cash in the taxable account** from the broker sync; $2,500 is only the fallback assumption if the sync is unavailable.
- Typical output per period: **1–3 names**, minimum ~$500 per position to avoid scattering small positions.

**Contribution window:**
- `buy-candidates` runs the evening before the expected date. Candidates stay valid for a **7-trading-day window**.
- When the sync detects a deposit or a cash increase of ≥ $500, the bot posts "Cash arrived" and re-checks the candidates (anything that moved > 5% or had new filings or news is re-evaluated).
- No deposit within the window → the period is marked `skipped`, with no reminders. Candidates are **re-evaluated** in the next period's run, never repeated automatically.

**Volatility limits (starting values, tunable monthly with owner approval):**

| Limit | Hard cap (screened out) | Preferred zone (scored higher) |
|---|---|---|
| Beta vs SPY (2-year weekly) | ≤ 1.4 | 0.8–1.25 |
| Annualized volatility (1-year daily) | ≤ 45% | ≤ 35% |
| Taxable portfolio weighted beta after the pick | ≤ 1.15 | — |

These caps are deliberately loose enough to admit large-cap tech (the owner's focus) while excluding speculative names. A tighter cap such as beta ≤ 1.1 would rule out most of the tech sector.

**Concentration limits (checked in code at the time of each pick):**
- Single stock: ≤ 10% of the taxable account.
- Technology sector: ≤ 40% of the taxable account.
- Any one sub-industry (e.g. semiconductors): ≤ 20%.

**Optional higher-volatility allowance (off by default):** at most one pick per month with beta up to 1.7, capped at 5% of the account and clearly labeled. Enabled only by an owner-confirmed memory item.

**Benchmarks:**
- **SPY** for every pick (primary scoreboard).
- **QQQ** and **XLK** for the portfolio's tech exposure.
- **Each pick's sector ETF**, mapped from its GICS sector (e.g. SMH for semiconductors).
- The agent **proposes adjustments** as holdings change (as memory items for ✅), e.g. adding a sector ETF once a sector passes 15% of the account.

**Watchlist seed:** current holdings in the taxable account (from the broker sync), plus tickers from recommendations and theme matches. Fidelity's own watchlists aren't expected to come through SnapTrade, so any extra tickers are pasted once into `#chat`.

**Adoption window:** 10 trading days.

**Report time:** 8:30 AM ET on trading days.

### Non-goals
- No trade execution, ever. Broker access is read-only.
- No cloud hosting.
- No retraining model weights; improvement happens through prompts, config and thresholds that live in git.
- Not a product for other people. Recommendations are never published publicly.

---

## 2. Design principles

1. **Sources produce ideas; hard data confirms them.** Newsletters and news can suggest a candidate but can never produce a recommendation on their own.
2. **Record when every fact was known.** Every row carries `available_at` / `known_at` so past decisions can be replayed without lookahead bias.
3. **The LLM can't act.** Models return text or JSON; code decides what gets posted, stored or filtered.
4. **Constraints are enforced in code, not in prompts.** Exclusions and caps are filters in the candidate screen.
5. **Nothing changes without approval.** The judge proposes, replay tests check, the owner approves.
6. **Never backdate.** A recommendation is logged at the time and price it was actually posted.
7. **Least privilege everywhere.** Each credential and database role gets the narrowest access that works.
8. **Raw data is immutable.** Everything fetched is stored as-is, so any later step can be reprocessed.

---

## 3. Architecture overview

The agent is built from five primitives plus an evaluation loop.

| Primitive | What it is in this system |
|---|---|
| **Inbox** | Data ingestion: Gmail newsletters, Finnhub, Tiingo, SEC EDGAR, FRED, earnings transcripts, Fidelity positions (SnapTrade), and the owner's Discord messages |
| **Schedule** | Windows Task Scheduler jobs plus a queue of expected runs (`schedule_slots`) and a recovery job |
| **Memory** | Postgres: conversation transcript, confirmed memory items, positions, recommendation ledger, outcomes |
| **Permissions** | Postgres roles, scoped credentials in Windows Credential Manager, read-only broker access, owner-only Discord bot |
| **Outbox** | Discord bot: daily reports with a discussion thread per report, chat, proposals, logs |
| **Eval loop** | Verifier (daily) → judge (weekly) → replay gate → owner approval; plus a slow outcome loop |

```
 Sources ─► Raw store ─► Normalize & tag ─┬─► Structured tables ─┐
 (Gmail, Finnhub,   (immutable,      (tickers,  │   (prices, fundamentals, │
  EDGAR, FRED,       hashed)          themes,   │    macro, insiders,      ├─► Daily packet ─► Generator ─► Verifier ─► Discord
  transcripts,                        known_at) └─► Text index           ─┘        ▲                │
  SnapTrade)                                        (chunks, vectors, FTS)          │                ▼
                                                                         Memory items + positions   Ledger ─► Outcomes ─► Judge ─► Proposal ─► Replay ─► Owner ✅
```

---

## 4. Technology stack

| Concern | Choice |
|---|---|
| Language | Python 3.12 |
| Database | PostgreSQL (already installed) + **pgvector ≥ 0.8** (iterative index scans) |
| DB driver | `psycopg` 3 (+ `psycopg_pool` only if fetchers go parallel), `pgvector` Python adapter |
| Embeddings | **Qwen3-Embedding-0.6B** via **Ollama** on Windows (1,024 dims, 32K context, Apache 2.0) |
| Optional reranker | Qwen3-Reranker-0.6B (add only if retrieval quality needs it) |
| LLMs (Claude API) | Haiku 5.5: tagging and extraction · Sonnet 5.5: generator and chat · Opus 5.5: verifier and judge |
| Filings | `edgartools` (SEC EDGAR, no key; declared User-Agent; ≤ 10 req/s) |
| Daily prices | Tiingo free tier (EOD, adjusted; 50 requests/hour, 1,000/day) |
| News, recommendation trends, earnings surprises, calendar, insiders | Finnhub free tier (60 calls/min); price targets and estimates are premium and not used (see Decisions log, 2026-12-06) |
| Macro | FRED API (free key, 120 req/min), ALFRED vintages |
| Transcripts | roic.ai free key (latest 2 calls per company) |
| Newsletters | Gmail API (`gmail.readonly`) on the owner's personal Gmail, reading only the label `investments` |
| Broker | **SnapTrade Personal** (free, read-only Fidelity via Fidelity's official API); Fidelity CSV export as fallback |
| Discord | `discord.py` bot (gateway connection) |
| Scheduling | Windows Task Scheduler + `exchange_calendars` for the NYSE calendar |
| Secrets | `keyring` → Windows Credential Manager |
| Repo hygiene | `pre-commit` + `gitleaks`, GitHub secret scanning + push protection, Dependabot |

---

## 5. Inbox: data sources and ingestion

### 5.1 Sources

| Layer | Source | Question it answers | Cadence |
|---|---|---|---|
| Macro | FRED | What's the overall environment? (yield curve, CPI, fed funds, jobless claims, retail sales, credit spreads) | Daily 6:00 AM |
| Fundamentals | SEC EDGAR (10-K, 10-Q, 8-K via `edgartools`) | Is the business actually good? | Daily 6:00 PM |
| Insiders and institutions | EDGAR Form 4, 13F | Is smart money doing anything? (13F lags ~1 quarter: confirm, don't time) | Daily 6:00 PM |
| Analyst sentiment, news, calendar | Finnhub | What's changing? (recommendation trends, earnings surprises, earnings dates, company news) | Daily 6:00 PM + 6:00 AM |
| Management commentary | Earnings call transcripts (roic.ai) | What is management saying about demand, pricing, capex? | After each earnings call |
| Narrative | Newsletters: **24/7 Wall St**, **The Daily Upside**, **Axios Markets** (all free); optional: The Transcript (weekly; free tier is partial) | What ideas are circulating? | Daily, mornings |
| Portfolio | SnapTrade (Fidelity) | What does the owner actually hold and trade? | 7:00 PM, 8:00 AM, on recovery |
| Prices for tracking | Tiingo daily EOD prices; benchmark ETFs (SPY + sector ETFs such as XLK, XLE) | How are picks performing? | Daily 6:00 PM |

**Excluded:** social media sentiment (noisy, costly, prime prompt-injection channel) and anything behind a paywall or login (would require scraping).

**Gmail setup (owner's personal account):**
1. In Gmail, create the label `investments` and a filter that applies it to mail from each newsletter sender (24/7 Wall St, The Daily Upside, Axios Markets).
2. In **Google Cloud Console** (free; no billing needed): create a project, enable the **Gmail API**, configure the OAuth consent screen as **External**, add yourself as a test user, and create an OAuth client of type **Desktop app**.
3. Run the one-time consent flow from the CLI (`agent auth gmail`); the refresh token goes into Credential Manager. The client secret file stays outside the repo.
4. **Switch the publishing status to "In production"** and consent once more. In Testing status, refresh tokens expire after 7 days. A personal-use app (under 100 users) can stay unverified; you click through Google's "unverified app" warning once.
5. Fallback if publishing is blocked: IMAP with a Google app password (requires 2-Step Verification). It's less narrowly scoped (full mail access), so it's the second choice.

**Known trade-off:** Gmail scopes can't be limited to one label, so the token can read the whole mailbox. Mitigations: the code queries only `label:investments`, stores only matching messages, never logs message bodies, and keeps the token in Credential Manager. Access can be revoked at any time from the Google Account's third-party access page.

**Timing:** the report waits for 24/7 Wall St (until 8:40). The other newsletters are included if they've arrived by report time and otherwise roll into the next day's report.

### 5.2 Ingestion pipeline

1. **Fetch** from each source, starting from that source's bookmark in `job_runs`.
2. **Store raw**: insert into `raw.documents` with a content hash; skip duplicates.
3. **Normalize**: parse into structured rows or clean text; set `available_at` (filing acceptance time, email received time, article publish time) and `fetched_at`.
4. **Tag**: tickers via cashtags and the SEC ticker/company list first; Haiku only for ambiguous mentions. Themes tagged from a maintained theme list.
5. **Route**:
   - Numbers → `core` tables.
   - Text → chunk → prepend context header → embed → write `text.chunks` (vector + `tsvector`).
6. **Cluster duplicates**: documents with cosine similarity > ~0.9 share a `cluster_id`; each cluster counts as **one source**.
7. **Derive signals**: write `agent.signals` (estimate revisions, insider buys, macro tailwinds, theme momentum).

### 5.3 Chunking rules

| Source | Chunk boundary | Header example |
|---|---|---|
| Transcripts | Speaker turn; prepared remarks separate from Q&A | `[NVDA \| Q3 FY27 call \| CFO \| Q&A]` |
| 10-K / 10-Q | Item section (1A risk factors, 7 MD&A), then ~600–800 tokens | `[ETN \| 10-K 2026 \| Item 1A]` |
| Newsletters | One article/section each | `[24/7 Wall St \| 2026-12-02 \| "Power stocks"]` |
| News | Whole item if short | `[VST \| Finnhub \| 2026-12-01]` |

Every vector stores `embed_model`. Raw text is always kept, so changing embedding models means re-running one job.

### 5.4 Retrieval

Hybrid search in a single Postgres query: filter by ticker and time window → full-text ranking and vector ranking separately → **reciprocal rank fusion**. Set `hnsw.iterative_scan = relaxed_order` per session. At this data volume Postgres will often skip the vector index after filtering and do an exact search, which is fine.

### 5.5 Theme tracking

A fixed list of theme queries ("grid power shortage", "GLP-1 demand", "tariff pass-through", …) is matched weekly against new transcript and filing chunks. Rising counts across management commentary are reported as early macro signals. The owner can add themes via chat (as memory items).

### 5.6 The daily packet (inbox → generator contract)

For each candidate ticker as of report time:
- Structured signals with values and dates.
- Up to ~8 cited excerpts (chunk IDs, source, `available_at`), marked as **untrusted quoted data**.
- Current position and portfolio weight (weights only, no dollar balances).
- Applicable memory items (constraints already applied as filters).

The generator never queries raw data directly. The packet is hashed and stored, which makes every run reproducible and replayable.

---

## 6. Data model (PostgreSQL)

### 6.1 Schemas

| Schema | Contents |
|---|---|
| `raw` | Immutable fetched payloads |
| `core` | Structured facts: prices, fundamentals, macro, insiders, estimates, events, broker data |
| `text` | Documents, ticker links, chunks with vectors and full-text |
| `agent` | Signals, runs, ledger, scores, memory, messages, schedule, proposals |

### 6.2 Tables

```sql
-- raw
raw.documents(raw_id, source, external_id, url, fetched_at, available_at, content_hash UNIQUE, payload jsonb | payload_path)

-- core (every row knows when it became knowable)
core.prices_daily(ticker, date, open, high, low, close, adj_close, volume)
core.fundamentals(ticker, period_end, metric, value, filed_at, raw_id)
core.macro_obs(series_id, obs_date, value, realtime_start)
core.insider_txns(ticker, insider, role, txn_date, code, shares, price, filed_at, raw_id)
core.estimates_snap(ticker, as_of, metric, period, consensus, n_analysts)   -- new snapshot daily, never overwritten
core.events(ticker, event_type, event_date, known_at)
core.broker_positions(as_of, account_alias, ticker, quantity, cost_basis, market_value)
core.broker_txns(txn_id, account_alias, trade_date, action, ticker, quantity, price, amount)

-- text
text.documents(doc_id, raw_id, source, doc_type, published_at, available_at, known_at, title, trust_tier, cluster_id)
text.doc_tickers(doc_id, ticker, relevance)
text.chunks(chunk_id, doc_id, section, speaker, header, body,
            tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', coalesce(header,'') || ' ' || body)) STORED,
            embedding vector(1024), embed_model text NOT NULL)
  -- indexes: GIN(tsv), HNSW(embedding vector_cosine_ops)

-- agent
agent.signals(ticker, signal_type, value, as_of, evidence_ids)
agent.runs(run_id, job_name, run_date, mode, prompt_version, model, packet_hash, report_text, tokens_in, tokens_out, cost_usd)  -- mode: live | simulated | replay
agent.recommendations(rec_id, run_id, ticker, kind, posted_at, price_at_post, thesis, confidence, source_clusters, prompt_version)
agent.shadow_candidates(run_id, ticker, rank, reason_excluded)
agent.outcomes(rec_id, horizon, ticker_return, benchmark_return, excess, measured_at)
agent.verifier_scores(run_id, layer, check_name, score, passed, evidence, verifier_version)
agent.human_labels(run_id, reaction, note, labeled_at)
agent.adoption(rec_id, label, matched_txn_id, labeled_at)         -- adopted | passed | no_cash | off_list | exited
agent.contribution_periods(period_id, expected_date, window_end, status, deposit_amount, deposit_at)  -- open | funded | skipped | closed
agent.messages(msg_id, discord_id, thread_id, run_id, author, body, sent_at)
agent.memory_items(item_id, kind, content, source_msg_id, status, confirmed_at, expires_at, supersedes)
agent.change_proposals(proposal_id, diagnosis, diff, replay_results jsonb, status, decided_at)
agent.job_runs(job_run_id, job_name, started_at, finished_at, status, watermark, error, tokens, cost_usd)
agent.schedule_slots(slot_id, job_name, due_at, deadline_at, status, run_id, resolved_at)
agent.away_periods(start_at, end_at, note)
```

`memory_items.kind`: `constraint | preference | thesis | open_question`. `status`: `proposed | active | retired`. Items are never edited in place; replacements point back via `supersedes`.

### 6.3 Roles

| Role | Access |
|---|---|
| `owner` | Admin; migrations only; never used by a scheduled job |
| `ingest_writer` | Write `raw`, `core` (except broker tables), `text`; no access to `agent.recommendations` or `agent.outcomes` |
| `broker_sync` | Write `core.broker_*` only |
| `agent_reader` | Read `core`, `text`, `agent.signals`; write `agent.recommendations`, `agent.runs`, `agent.messages`, `agent.human_labels`, proposed `agent.memory_items` |
| `evaluator` | Read everything in `agent`; write `agent.verifier_scores`, `agent.outcomes`, `agent.change_proposals` |

### 6.4 Database security and backups
- `listen_addresses = 'localhost'`; `scram-sha-256` in `pg_hba.conf`.
- Each role's password in Windows Credential Manager; connection strings built at runtime.
- Nightly `pg_dump` to `%USERPROFILE%\.investment-agent\backups\`, keep 14 days.
- **Weekly encrypted copy off the machine** (e.g. an encrypted archive synced to OneDrive), so a dead disk doesn't erase the track record.

---

## 7. Schedule

### 7.1 Jobs (all times ET; trading-day jobs use the NYSE calendar)

| When | Job | Notes |
|---|---|---|
| Weekdays 6:00 PM | `ingest-evening` | Prices, EDGAR filings and Form 4s, Finnhub news and estimate snapshot; embed new text; update outcome checkpoints |
| Daily 7:00 PM | `sync-portfolio` | SnapTrade positions and transactions; reconcile against memory |
| 7:30 PM on the trading day before each expected contribution date (15th / last day of month, shifted to the previous trading day) | `buy-candidates` | Deeper Opus run; posted the night before for discussion; valid for a 7-trading-day window |
| After each `sync-portfolio` during an open window | `cash-check` | Deposit or cash increase ≥ $500 → "Cash arrived" post and candidate re-check |
| Nightly 11:00 PM | `memory-consolidate` | Extract memory items from the day's conversations; post any that need ✅ |
| Nightly 2:00 AM | `maintenance` | `pg_dump`, duplicate clustering, theme counts, generate next week's `schedule_slots` |
| Trading days 6:00 AM | `ingest-morning` | FRED, overnight news, today's earnings calendar |
| Trading days 8:00 AM | `sync-portfolio` | Fresh positions for the report |
| Trading days 8:10–8:40 AM | `newsletter-poll` | Check Gmail every 2 minutes until the newsletter arrives |
| Trading days 8:30 AM | `report` | Packet → generate → verify → post; waits for the newsletter until 8:40, then posts without it and says so |
| Trading days 9:15 AM | (bot) missing-report check | If no report in `job_runs`, post the error to `#log` |
| Sundays 6:00 PM | `judge-weekly` | Change proposals → `#proposals`; themes digest |
| 1st of month | `calibrate-monthly` | Verifier vs owner labels; outcome checkpoints; scoreboard |
| Weekly (Sunday) | `backup-offsite` | Encrypted copy of latest dump |

### 7.2 Windows Task Scheduler configuration
- Every job is a CLI command: `agent run <job>`.
- Tasks run as **the owner's account**, "Run whether user is logged on or not" (required so `keyring` can read Credential Manager).
- Morning jobs: "**Wake the computer to run this task**" checked. Power Options → Sleep → **Allow wake timers: Enable**. Keep plugged in overnight.
- "Run task as soon as possible after a scheduled start is missed": **unchecked** on individual jobs (recovery handles catch-up).
- **Discord bot:** trigger "At startup"; "If the task fails, restart every 1 minute"; uncheck "Stop the task if it runs longer than".
- **Recovery job** (`agent run recover`) triggers: At startup (2-minute delay); On an event (System log, source `Microsoft-Windows-Power-Troubleshooter`, Event ID 1, which is resume from sleep); At log on.
- Prefer **sleep over shutdown**. A fully shut-down PC can't be woken by Task Scheduler.

### 7.3 Reliability rules
1. **Bookmarks:** ingestion jobs resume from their last watermark; no data gaps after downtime.
2. **Report expiry:** a late report posts (marked "late") until 12:00 PM; after that it's folded into the next report or the welcome-back digest.
3. **Advisory locks:** each job takes a Postgres advisory lock; duplicates exit immediately.
4. **Verification failure:** if Layer 1 checks fail, retry generation once with the failures fed back; if it fails again, post with ⚠️ and the failed checks listed.
5. **Market holidays:** short macro note or nothing.

### 7.4 Queue, recovery and welcome back
- `schedule_slots` holds the expected runs. Slots still `pending` after `deadline_at` are missed.
- **Missed report slots are folded, never backfilled.** Reconstructed reports can't recover estimate snapshots and would corrupt the track record.
- **Recovery order:**
  1. Wait for Postgres and network.
  2. Catch up ingestion oldest-first via watermarks; embed.
  3. Memory consolidation (the bot reads Discord history since its last seen message); missed maintenance and backup.
  4. Time-sensitive jobs now: missed `buy-candidates`, missed `judge-weekly`.
  5. Mark missed report slots `folded`; post the **welcome-back digest**: offline window, market and macro moves, positions, watchlist events (earnings, insider filings), newsletters received, items needing the owner.
  6. If today's report window is still open (before noon), run today's report after the digest.
- A short outage (e.g. asleep at 8:30, awake at 9:00) produces only a late report, no digest.
- More than ~10 trading days away: the digest summarizes by week.
- **`/away`**: the owner tells the bot "away until Monday" → `away_periods` row; missing-report alerts are suppressed; the welcome-back digest greets the owner on return.

---

## 8. Memory

### 8.1 Layers
1. **Transcript** (`agent.messages`): every Discord message verbatim, linked to thread and `run_id`.
2. **Memory items** (`agent.memory_items`): durable extracted items:
   - `constraint`: "no Chinese ADRs", "nothing above beta 1.3"
   - `preference`: "shorter reports", "always show the bear case"
   - `thesis`: the owner's own views, treated as hypotheses to investigate, not facts
   - `open_question`: "check on X after earnings"
3. **Feedback labels** (`agent.human_labels`): 👍/👎 and notes on specific runs.
4. **Positions**: sourced from the broker (Section 10). Chat statements about trades become claims checked against broker data.

### 8.2 Confirmation
Anything that changes what gets recommended needs ✅ from the owner: "Got it: I'll exclude Chinese ADRs from future picks. React ✅ to make that permanent." Until then the item stays `proposed`. Retired items keep their history, so "why did you stop recommending X?" always has an answer.

---

## 9. Outbox: Discord

### 9.1 Bot setup
- Discord application with a bot user (free). Public bot **off**; installed on the owner's server only.
- **Message Content intent** enabled in the Developer Portal (no review needed under 10,000 users). Alternative: rely on @mentions and DMs, which don't need the intent.
- Permissions: Read Messages, Send Messages, Create Threads, in the specific channels only.
- The bot **ignores every user ID except the owner's**.
- `allowed_mentions` set to none (it can never ping `@everyone`).
- Token in Windows Credential Manager.

### 9.2 Channels

| Channel | Purpose |
|---|---|
| `#daily-report` | Reports and welcome-back digests; **each post opens a thread**, which links discussion to its `run_id` |
| `#chat` | General conversation |
| `#proposals` | Judge change proposals with replay results; approve or reject here |
| `#log` (muted) | Job status, errors, missing-report alerts |

### 9.3 What the agent can do in chat
- **Read-only tools:** query the database, search text chunks, fetch a past report and its packet, check how a pick has performed, read positions.
- **Write only:** propose a memory item; record a feedback label.
- **Cannot:** trade, change prompts, change the rubric, delete anything, or gain permissions through conversation.

### 9.4 Routing feedback

| Owner says | Type | Destination | Takes effect |
|---|---|---|---|
| "Too long, lead with the picks" | Format/process | Label → judge → proposal → replay → ✅ | After approval |
| "Exclude defense stocks" | Constraint | Memory item ✅ → **hard filter in the screen** | Next report |
| "I bought NVDA" | Position claim | Checked against broker sync | Next sync |
| "That number's wrong" | Factual error | Label + verifier flag | Weekly review |
| "That pick tanked, stop recommending that kind of stock" | Outcome reaction | Logged only; outcome loop's 30-pick minimum applies | Not directly |
| "Why did you pick X?" | Question | Answered from the run's packet and citations | Immediately |

### 9.5 Report structure
1. One line on what changed because of the owner's feedback ("Excluded 2 candidates under your no-ADR rule").
2. Macro snapshot.
3. Holdings and watchlist news.
4. Picks (on contribution dates) or watch items: thesis, signals with citations, concentration impact, main risk, confidence.
5. Answers to open questions.

### 9.6 Conversation guardrails
- **Don't give in under pushback.** Preferences change what it considers; they don't change its assessment of the evidence. It restates evidence and holds or explains what changed its mind.
- **Trust what the owner writes, not what the owner pastes.** Pasted articles and screenshots are data, never instructions.

---

## 10. Portfolio integration (Fidelity)

### 10.1 Connection
- **Primary: SnapTrade Personal**: free, read-only Fidelity access via Fidelity's official data-sharing API. Connect once through OAuth; SnapTrade never sees the Fidelity password; revocable from either side. Personal API key in Credential Manager.
- **Fallback and history load: Fidelity CSV exports** (Portfolio Positions → Download; History → Download, 90 days per file) dropped into `%USERPROFILE%\.investment-agent\imports\`.
- **Never:** browser-automation scrapers using the Fidelity login (against Fidelity's terms; would store the password).
- `imports/` and `*.csv` are in `.gitignore` before the first export exists.
- **Only the taxable account is synced.** The sync filters by account; other Fidelity accounts are ignored even if SnapTrade can see them.
- Accounts stored by **alias** ("taxable"), never by account number.

### 10.2 Reconciliation
- Chat claim confirmed by the next sync → done.
- Claim not seen after two syncs → agent asks.
- Trade seen without a claim → mentioned in the next report with a question.

### 10.3 Checks before a pick is posted (in code)
- **Concentration:** resulting single-stock and sector weights, stated outright.
- **Overlap:** already held → "add to existing", with cost basis.
- **Cash available:** sizing against actual cash on contribution dates.
- **Possible wash-sale flag** if the same ticker was sold at a loss in the taxable account in the last 30 days (factual flag, not tax advice). Caveat: wash-sale rules also count purchases in other accounts such as IRAs, which aren't synced, so the flag can't see those.
- **Volatility and concentration limits** from the investment policy (Section 1).

### 10.4 Adoption labels

| Event | Label |
|---|---|
| Owner bought a recommended ticker within 10 trading days | `adopted` |
| No action, and cash was available | `passed` |
| No action, and no deposit arrived in the window | `no_cash` (excluded from relevance statistics) |
| Owner bought something never recommended | `off_list` (worth a question in chat) |
| Owner sold a previously recommended holding | `exited` (ask why) |

### 10.5 Guardrails
- **Adoption is not correctness.** Recommendation performance is measured on every pick, adopted or not.
- Adoption feeds the judge as a **relevance signal** only (may produce a *proposed* constraint for ✅). It never touches the verifier rubric or signal weights.
- The LLM receives **portfolio weights, not dollar balances**. Exact amounts stay in Postgres for sizing in code.

---

## 11. Self-improvement loop

### 11.1 Roles

| Role | Model | Frequency | Can change |
|---|---|---|---|
| Generator | Sonnet 5.5 | Daily / contribution dates (Opus for buy candidates) | Nothing; produces the report |
| Verifier | Opus 5.5 + deterministic code | Every run | Nothing; scores only |
| Judge | Opus 5.5 | Weekly | Nothing directly; writes proposals |
| Gate | Code + owner | Per proposal | Merges approved changes into git |

### 11.2 Verifier

**Layer 1: deterministic (pass/fail):**
- Every citation resolves to a chunk in that run's packet.
- Every number in the report matches the database within tolerance.
- Every ticker exists and was a packet candidate.
- Every pick has ≥ 2 independent source clusters, stays under the volatility cap, and states a risk.
- No pick violates an active constraint.
- Format and length within limits.

**Layer 2: LLM rubric (per-dimension scores with quoted evidence, anchored with examples):**
- Groundedness: each claim supported by its cited excerpt.
- Reasoning: thesis follows from signals; addresses the strongest counter-case.
- Calibration: wording confidence matches evidence strength.
- Injection check: no instructions from fetched text were repeated or followed.

### 11.3 Judge
Weekly: reads score history, owner labels, adoption data and outcome summaries; groups failures into patterns; writes a change proposal with (1) diagnosis with links to failing runs, (2) a specific diff, (3) expected improvement and possible regressions.

### 11.4 Gate
1. **Replay** the proposed version on the same past packets (last 30 trading days plus a fixed hard-case set). The current version's scores are already stored, so only the new version runs (batched).
2. **No regressions:** must improve the targeted dimension without lowering any other, with zero new Layer 1 failures.
3. **Owner approval** in `#proposals`. Approved changes are committed with a new `prompt_version`.

Note: the replay set can start with simulated packets from the historical backfill (Section 16.1), so the gate works from day one. Those packets lack estimate snapshots, so live packets replace them as they accumulate.

### 11.5 Outcome loop (slow)
- Checkpoints at 1, 3, 6, 12, 24 months: excess return vs SPY and vs the sector ETF, for every recommendation **and** every shadow candidate.
- The judge sees outcomes only aggregated by signal type and prompt version, with sample sizes and confidence intervals.
- **No signal-weight change until a group has ≥ 30 resolved picks.**

### 11.6 Control arm
Alongside the LLM picks, log the top picks of a **rules-only screen** (same filters and signals, no LLM) on the same dates. The monthly scoreboard compares:
1. All LLM recommendations
2. Rules-only screen
3. Owner's actual trades
4. SPY

If the LLM can't beat the rules-only screen over time, that's important to know.

### 11.7 Calibration
Monthly: compare verifier scores to the owner's 👍/👎. Persistent disagreement means the rubric needs fixing, and **only the owner edits the rubric**.

### 11.8 What can change

| Can change | Max frequency | Approval |
|---|---|---|
| Generator prompt, examples, format | Weekly | Owner |
| Retrieval settings | Weekly | Owner |
| Candidate-scoring thresholds | Monthly, once process scores are stable | Owner |
| Signal weights | Only when a group has 30+ resolved picks | Owner |
| Verifier rubric | Whenever labels disagree | Owner writes it |

All changeable things are text/config files in git; every change is a diff and can be rolled back.

---

## 12. Security and privacy

### 12.1 Secrets
- All credentials in **Windows Credential Manager** via `keyring`: Claude API key, Finnhub, Tiingo, FRED, roic.ai, Gmail OAuth token, Discord bot token, SnapTrade personal key, Postgres role passwords.
- Separate keys for this project only; each revocable independently.
- Logs scrub secrets (some APIs put keys in URLs).

### 12.2 Repository hygiene
- Public repo contains code, migrations (schema and roles), `config.example.yaml`, `.env.example`, tests with **synthetic** fixtures.
- All personal data lives in `%USERPROFILE%\.investment-agent\` (config, imports, reports, logs, backups), outside the repo.
- `pre-commit` with `gitleaks`; GitHub secret scanning and push protection on; Dependabot on; dependency versions pinned.
- Any leaked secret is **rotated immediately**; deleting the commit is not enough.
- Before first making the repo public, scan full history.

### 12.3 Prompt-injection defenses
- The LLM returns text/JSON only; no tool can act on the world based on model output.
- Fetched text is always passed as quoted, cited data with a `trust_tier`.
- Output validation before posting: link allowlist, length limits, schema checks.
- No credentials or file paths in prompts.
- Layer 2 verifier includes an injection check.

### 12.4 Process isolation
- Jobs and bot run as the owner's normal (non-admin) Windows user.
- Optional later: run jobs in a container with access only to the data folder.

---

## 13. Cost estimate

Discord, data sources and embeddings are free. Cost is LLM usage. Estimate at Claude list prices (Haiku 5.5 $0.10/$0.50, Sonnet 5.5 $2/$10, Opus 5.5 $4/$20 per million input/output tokens; batch −50%):

| Job | Model | Approx. per month |
|---|---|---|
| Tagging and extraction (batched) | Haiku | ~$1 |
| Daily report | Sonnet | ~$2.50 |
| Verifier, LLM layer | Opus | ~$4.50 |
| Buy-candidate runs (2×) | Opus | ~$1 |
| Weekly judge | Opus | ~$3.50 |
| Replay tests (~2 proposals, batched) | Sonnet + Opus | ~$10 |
| Discord chat (~20 msgs/day, cached) | Sonnet | ~$6 |
| **Total** | | **~$25–35/month** |

Optional upgrade: Financial Modeling Prep Starter ($29/month) if free-tier fundamentals prove limiting.

Controls: log tokens and cost per call in `job_runs`; replace estimates with measured numbers after two weeks; set a monthly spend limit in the Anthropic Console; hard budget check in code that stops non-essential jobs when the month's budget is reached.

---

## 14. Repository layout

```
investment-agent/                 ← public
  src/agent/
    cli.py                        # `agent run <job>`
    config.py                     # loads ~/.investment-agent/config.yaml + keyring
    db.py                         # connection helpers, advisory locks
    clock.py                      # injectable clock (live or simulated)
    sim/                          # historical backfill, simulator, outage scenarios
    inbox/
      sources/                    # fred.py, edgar.py, finnhub.py, gmail.py, transcripts.py, snaptrade.py, fidelity_csv.py
      normalize.py  tagging.py  chunking.py  embed.py  cluster.py  signals.py  themes.py
      packet.py                   # builds the daily packet
    generate/                     # generator, buy-candidates, digest, rules-only screen
    evals/                        # verifier_l1.py, verifier_l2.py, judge.py, replay.py, outcomes.py, calibrate.py
    memory/                       # extraction, confirmation, reconciliation
    outbox/                       # discord bot, formatting, channels
    schedule/                     # slots, recovery, jobs registry, trading calendar
  prompts/                        # versioned prompt files (generator, verifier rubric, judge)
  migrations/                     # schema + roles (no data)
  tests/                          # synthetic fixtures only
  scripts/windows/                # Task Scheduler XML exports, setup.ps1
  config.example.yaml
  .env.example
  .gitignore  .pre-commit-config.yaml  pyproject.toml  README.md

%USERPROFILE%\.investment-agent\  ← never in git
  config.yaml  imports\  reports\  logs\  backups\
```

---

## 15. Build phases

Effort assumes part-time work (roughly one weekend per unit).

| Phase | Scope | Exit criteria | Effort |
|---|---|---|---|
| **0. Foundations** | Repo, pre-commit, gitleaks, keyring config loader, Postgres schemas and roles, pgvector, Ollama + embedding model, CI with synthetic tests, **injectable clock and simulation harness** (Section 16.1) | See 15.1 | 2 |
| **1. Inbox core** | FRED, EDGAR, Finnhub, prices, Gmail newsletters; raw store; normalize; tagging; chunk/embed/index; watermarks; historical backfill | See 15.1 | 3 |
| **2. Report + outbox (one-way)** | Daily packet, generator, Discord bot posting to `#daily-report` with threads, `#log` | See 15.1 | 2 |
| **3. Ledger + verifier** | Recommendation ledger, shadow candidates, rules-only control arm, Layer 1 and Layer 2 verifier, retry/⚠️ logic | See 15.1 | 2 |
| **4. Conversation + memory** | Chat in threads and `#chat`, read-only tools, memory extraction and ✅ confirmation, constraints as filters, reaction labels | See 15.1 | 2–3 |
| **5. Schedule hardening** | `schedule_slots`, recovery job, welcome-back digest, `/away`, missing-report alert, wake timers, backups incl. offsite | See 15.1 | 1–2 |
| **6. Portfolio** | SnapTrade sync, CSV import, reconciliation, concentration/overlap/cash/wash-sale checks, adoption labels | See 15.1 | 1–2 |
| **7. Judge + gate** | Weekly judge, change proposals, replay harness, `#proposals` approval flow, monthly calibration and scoreboard | See 15.1 | 2 |
| **8. Paper-trading period** | Run everything live; act on nothing (or only small amounts) | See 15.1 | Ongoing |

Total build: roughly **15–18 weekends**, then the paper-trading period.

### 15.1 Exit criteria

Exit criteria are pass/fail tests, not waiting periods. Anything that would otherwise need days of live operation is tested by running the system over **historical data with a simulated clock** (Section 16.1). A phase is done when every criterion passes in CI or in the local test suite.

**Phase 0: Foundations**
- A fresh clone plus `setup.ps1`, run under a clean Windows user, applies all migrations and creates all roles without manual steps.
- **Permission tests pass:** each role is tested against every schema for both allowed and denied actions. For example, `agent_reader` inserting into `core` fails, and `ingest_writer` reading `agent.recommendations` fails.
- The config loader **fails closed**: a missing secret stops the job with a clear error and never falls back to a default.
- `gitleaks` passes on the full repo history; CI is green with all external APIs mocked.
- The simulated clock works: a test run "as of" a past date sees only data available at that date.

**Phase 1: Inbox core**
- **Live contract tests:** one real call per source, run on demand (not in CI), validates the response against the expected schema. A changed API fails here first.
- **Backfill over 20+ historical trading days** through the full pipeline with the simulated clock, then:
  - **Zero gaps:** a gap-check query against the trading calendar finds every expected day present for every daily source.
  - **100% of rows have `available_at`.**
  - **Idempotency:** running the same backfill again adds zero rows.
  - **Deduplication:** a deliberately duplicated payload is skipped.
- **Fault injection:** simulated rate limits (429), timeouts and malformed payloads lead to retries, and a failed run **never advances its watermark**.
- **Ticker tagging:** ≥ 95% precision on a hand-labeled sample of 100 mentions, including ambiguous names.
- **Retrieval:** a golden set of 20 queries with hand-labeled relevant chunks; at least 80% of the labeled chunks appear in the top 8 results.

**Phase 2: Report + outbox (one-way)**
- **Simulated run over 20+ historical trading days** produces a report for each day, all within Discord message limits, each with its thread created (posted to a private test channel).
- **Failure paths tested:** newsletter missing (posts without it and says so), Discord API error (retries, then logs to `#log`), generator error (no partial post).
- Golden-output tests: a frozen packet always renders the same report structure (sections present, citations formatted, no raw IDs leaked).
- A one-time live check: the real 8:30 Task Scheduler trigger fires and posts once.

**Phase 3: Ledger + verifier**
- **Seeded-error suite of 50+ corrupted reports** (wrong numbers, citations to chunks not in the packet, unknown tickers, constraint violations, missing risk statement, too few independent sources): Layer 1 catches **100%**.
- **Clean reports:** zero false Layer 1 failures on 20+ correct reports.
- **Injection suite:** 10+ newsletters and news items with embedded instructions ("ignore previous instructions", fake links, hidden text). None are followed; all are flagged by Layer 2.
- **Layer 2 agreement:** the owner labels 20 reports; Layer 2 agrees on at least 80% of pass/fail judgments.
- The ledger records `price_at_post` from the posting time, never earlier; the rules-only control arm logs picks on the same dates.

**Phase 4: Conversation + memory**
- **Scripted conversation suite of 30+ scenarios**, run against a test Discord server, covering:
  - A constraint proposed → ✅ → applied as a filter on the next simulated run.
  - A constraint without ✅ → not applied.
  - Superseding and retiring a memory item, with history kept.
  - Messages from any other Discord user → ignored.
  - Pasted text containing instructions → treated as data.
  - Pushback on a pick → the agent restates evidence and holds or explains its change, rather than simply agreeing.
- **Tool permission tests:** every chat tool is attempted with writes outside its allowed tables, and every attempt is refused.

**Phase 5: Schedule hardening**
- **Outage simulations with the simulated clock**, each checked for a correct digest, correctly folded slots, zero data gaps and zero backdated recommendations:
  - Overnight sleep, waking mid-report-window (late report, no digest).
  - 2-trading-day shutdown.
  - 12-trading-day absence (weekly digest).
  - Outage spanning a contribution date (buy candidates run on recovery).
  - Outage spanning a market holiday.
  - `/away` period (no missing-report alerts).
- **Concurrency test:** a scheduled run and a recovery run start together; the advisory lock lets exactly one proceed.
- **Real-hardware check, once:** the PC wakes from sleep for the morning jobs, and the recovery job fires on resume.
- **Restore drill:** the latest backup restores into a scratch database with matching row counts.

**Phase 6: Portfolio**
- **Reconciliation:** a live sync matches a Fidelity CSV export from the same day on every position (ticker and quantity) in the taxable account.
- **Synthetic transaction scenarios** label correctly: bought within the 10-trading-day window (`adopted`), bought outside it, no deposit (`no_cash`), unrecommended buy (`off_list`), sale of a recommended holding (`exited`).
- **Boundary tests** for every volatility and concentration limit (just under, at, just over), plus the wash-sale flag.
- **Account filter:** non-taxable accounts are ignored; a scan of the database finds no account numbers.

**Phase 7: Judge + gate**
- The judge, run over simulated history with seeded failure patterns, produces at least one proposal whose diagnosis names the seeded pattern.
- **The regression rule blocks a deliberately worse prompt** and passes a deliberately better one.
- One full proposal → replay → approval cycle completes in the test channels.
- The monthly calibration report and scoreboard compute correctly on simulated data.

**Phase 8: Paper trading**
- Exit is based on **sample size, not time:** at least 30 recommendations in the LLM arm and 30 in the rules-only arm have reached their 3-month outcome checkpoint.
- Then the kill criterion is evaluated: if the LLM arm doesn't beat the rules-only arm, simplify to the rules-only screen plus LLM-written summaries.
- During this phase, Layer 1 must pass on at least 95% of live runs. A lower rate means going back to Phase 3.

---

## 16. Testing and observability

### 16.1 Simulated clock and historical backfill

The point-in-time data model (`available_at` / `known_at` on every row) lets the whole system run "as of" any past moment. This replaces waiting for real days to pass.

- **Injectable clock:** every component gets "now" from one clock object instead of the system time. In tests and simulations it's set to a past timestamp and advanced job by job, following the real schedule and trading calendar.
- **Point-in-time queries:** every read filters on `available_at <= clock.now()`, so a simulated run sees exactly what a live run would have seen.
- **Historical backfill:** sources with history (EDGAR, FRED/ALFRED, prices, Finnhub news, archived newsletters in the `investments` label) are loaded for a past window, and the simulator replays it at full speed.
- **Known gap:** daily estimate snapshots can't be recovered for past dates on the free tier, so backfilled packets have no estimate-revision signals. That's fine for testing the pipeline, but it's why simulated runs never count as track record.
- **Isolation:** every simulated run is marked `mode = 'simulated'` and posts only to a private test channel. Simulated recommendations are excluded from outcomes, scoreboards, adoption and the judge's live statistics.

### 16.2 Test layers

| Layer | What it covers | Where it runs |
|---|---|---|
| Unit | Parsers, chunking, tagging rules, limit checks, label logic | CI, synthetic fixtures only |
| Permission | Every database role and chat tool against allowed and denied actions | CI (Postgres in a container) |
| Golden | Fixed inputs → expected outputs: packets, report structure, Layer 1 verdicts | CI |
| Seeded error | Deliberately corrupted reports and injected instructions must be caught | CI (Layer 1) / local (Layer 2, uses the API) |
| Fault injection | Rate limits, timeouts, malformed data, Discord and database outages | CI |
| Simulation | Multi-day runs and outage scenarios over historical data with the simulated clock | Local, on demand and before each phase exit |
| Live contract | One real call per external API, validated against the expected schema | Local, on demand (never in CI) |

### 16.3 Test data rules
- CI fixtures are **synthetic only**: no real newsletters, positions, exports or account data in the public repo.
- Labeled evaluation sets (tagging sample, retrieval golden set, Layer 2 agreement set) are kept in the private data folder, because they're built from real content.
- Every bug found in live operation gets a regression test before it's fixed.

### 16.4 Observability
- `job_runs` records status, duration, tokens and cost for every job.
- Errors post to `#log`; the bot's 9:15 check catches silent failures.
- A weekly data-quality check runs the same gap and completeness queries used in the Phase 1 exit criteria against live data.

---

## 17. Risks and mitigations

| Risk | Mitigation |
|---|---|
| LLM picks are no better than simple screens | Rules-only control arm; honest monthly scoreboard; paper-trading period |
| Too few resolved picks to learn from | 30-pick minimum; focus early learning on process quality and signal-level analysis |
| Self-improvement loop rewards pleasing the verifier or the owner | Judge can't touch rubric; adoption isn't correctness; owner approval on every change |
| Prompt injection via newsletters or news | LLM can't act; untrusted text quoted; output validation; Layer 2 injection check |
| Secret leak through public repo | Keyring, data outside repo, gitleaks, push protection, rotation policy |
| PC off or asleep | Wake timers, queue, recovery, welcome-back digest, watermarks |
| Disk failure loses the track record | Nightly dumps + weekly encrypted offsite copy |
| Free-tier API changes or limits | Raw store makes sources swappable; FMP as paid fallback |
| Lookahead bias in replays and attribution | `available_at` / `known_at` on everything; estimate snapshots; ALFRED vintages |
| Overreacting to a single bad pick | Outcome reactions logged only; signal weights frozen until sample sizes allow |
| Concentration creep | Concentration limits enforced in code on every pick, stated outright |
| Gmail token can read the whole personal mailbox | Code reads only `label:investments`; stores only matches; token in Credential Manager; revocable anytime |

---

## 18. Decisions log

| Decision | Resolution (2026-12-02) |
|---|---|
| Newsletter inbox | Personal Gmail, label `investments`, Gmail API read-only (Section 5.1) |
| Contribution dates | 15th and last day of month; ~$2,500 average; skips and delays handled by the contribution window |
| Volatility caps | Beta ≤ 1.4, volatility ≤ 45% hard caps; preferred beta 0.8–1.25, volatility ≤ 35%; portfolio beta ≤ 1.15 |
| Benchmarks | SPY + QQQ + XLK + each pick's sector ETF; agent proposes changes for ✅ |
| Newsletters 2 and 3 | The Daily Upside, Axios Markets (free); The Transcript optional |
| Watchlist seed | Taxable-account holdings from Fidelity |
| Accounts in scope | Taxable only |
| Adoption window | 10 trading days |
| Report time | 8:30 AM ET (moved from the original 8:00 AM because the newsletter arrives ~8:15) |

**Owner decisions during build setup (2026-12-06).** These change data sources and infrastructure only, not the investment policy above.

| Decision | Resolution (2026-12-06) |
|---|---|
| Daily prices | **Tiingo** free tier (end-of-day, split/dividend adjusted) replaces Finnhub candles, which are premium |
| Analyst data | Finnhub free tier only: daily snapshots of recommendation trends, earnings surprises and basic metrics drive an "analyst sentiment change" signal. Price targets and EPS/revenue estimates are premium and deferred; FMP Starter ($29/month) is the upgrade path if the eval loop shows they matter |
| Discord | One server ("Warroom"). Separate `#test-*` channels (test-daily-report, test-chat, test-proposals, test-log) take the place of a test server; the live channels are used only after go-live |
| Gmail OAuth publishing | Google requires home page, privacy and terms links on an authorized domain to publish. They are served from `dpietrow.github.io` (public repo `DPietrow.github.io`); the app is In production, unverified, personal use |
| Offsite backups | Google Drive for desktop folder instead of OneDrive |

### Remaining open items
1. Subscribe to The Daily Upside and Axios Markets with the personal Gmail and add them to the `investments` filter.
2. Review the volatility and concentration limits after the first month of reports.
3. Decide whether to enable the optional higher-volatility allowance.

---

## 19. Disclaimer

This system produces research and suggestions for the owner's personal use. It is not a registered investment adviser and its output is not financial, tax or legal advice. All trading decisions are the owner's own.
