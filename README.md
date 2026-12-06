# Always-On-Investment-Agent
This system is a personal research assistant. It recommends; it never trades. Nothing it produces is financial advice, and every purchase decision stays with the owner. It is meant to be both a case study on autonomous agents and a reliable investment tool I use.

- Design: [`docs/PROJECT_PLAN.md`](docs/PROJECT_PLAN.md)
- Build plan and task order: [`BUILD_PLAN.md`](BUILD_PLAN.md)
- Progress: [`PROGRESS.md`](PROGRESS.md)

## Development

Requires Windows 11, Python 3.12 and [`uv`](https://docs.astral.sh/uv/).

```powershell
uv sync
uv run ruff check .
uv run pytest
```

Personal configuration, data and secrets live outside the repo in `%USERPROFILE%\.investment-agent\` and Windows Credential Manager. Nothing personal is ever committed.

## Operating

| Task | Command |
|---|---|
| First-time setup (idempotent) | `uv run agent setup` |
| Store a secret in Credential Manager | `uv run agent secrets set <name>` |
| Gmail consent (once) | `uv run agent auth gmail` |
| Run one scheduled job now | `uv run agent run <job> [--force]` (`report`, `ingest-evening`, `sync-portfolio`, `recover`, ...) |
| Discord bot (owner-only) | `uv run agent bot` |
| Task Scheduler definitions | `uv run agent tasks list` / `uv run agent tasks export` |
| Backups | `uv run agent backup nightly` / `offsite` / `restore-drill` |
| Portfolio | `uv run agent portfolio reconcile` / `import-csv` / `adoption` / `scan` |
| Evaluations | `uv run agent eval injection` / `conversation` / `judge` / `replay` |
| Phase exit checks | `uv run agent verify phase <N>` |
| Go-live checks | `uv run agent golive scan` / `status` |

While `environment: test` is set in `config.yaml`, every Discord post goes to the test channels.
