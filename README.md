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
