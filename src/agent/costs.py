"""LLM cost reports from the spend ledger (``agent.llm_spend``).

* ``summary``: spend in a window by job and by model, month-to-date vs the monthly budget, and a
  straight-line projection for the month.
* Budget alerts at 50%, 80% and 100% of the monthly budget, each sent once per month.
"""

from __future__ import annotations

import calendar
import datetime as dt
from dataclasses import dataclass

import psycopg

from agent.clock import ET

THRESHOLDS = (0.5, 0.8, 1.0)


@dataclass
class Summary:
    start: dt.datetime
    end: dt.datetime
    total: float
    calls: int
    by_job: list[tuple[str, float, int]]
    by_model: list[tuple[str, float, int]]
    month_to_date: float
    budget: float
    projected_month: float


def _month_start(now: dt.datetime) -> dt.datetime:
    n = now.astimezone(ET)
    return n.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def month_to_date(conn: psycopg.Connection, now: dt.datetime) -> float:
    return float(
        conn.execute(
            "SELECT coalesce(sum(cost_usd), 0) FROM agent.llm_spend WHERE at >= %s AND at <= %s",
            (_month_start(now), now),
        ).fetchone()[0]
    )


def summary(
    conn: psycopg.Connection, start: dt.datetime, end: dt.datetime, budget: float
) -> Summary:
    def grouped(col: str) -> list[tuple[str, float, int]]:
        return [
            (k, float(c), n)
            for k, c, n in conn.execute(
                f"SELECT {col}, sum(cost_usd), count(*) FROM agent.llm_spend"  # noqa: S608 - fixed
                " WHERE at >= %s AND at < %s GROUP BY 1 ORDER BY 2 DESC",
                (start, end),
            ).fetchall()
        ]

    by_job, by_model = grouped("job_name"), grouped("model")
    mtd = month_to_date(conn, end)
    e = end.astimezone(ET)
    days = calendar.monthrange(e.year, e.month)[1]
    elapsed = max((e - _month_start(end)).total_seconds() / 86400, 1.0)
    return Summary(
        start,
        end,
        sum(c for _, c, _ in by_job),
        sum(n for _, _, n in by_job),
        by_job,
        by_model,
        mtd,
        budget,
        mtd / elapsed * days,
    )


def render(s: Summary, title: str = "Weekly LLM cost") -> str:
    lines = [
        f"**{title}** ({s.start.astimezone(ET):%b %d} to {s.end.astimezone(ET):%b %d}): "
        f"${s.total:.2f} over {s.calls} call(s)",
    ]
    if s.by_job:
        lines.append("By job: " + ", ".join(f"{j} ${c:.2f}" for j, c, _ in s.by_job[:8]))
    if s.by_model:
        lines.append(
            "By model: "
            + ", ".join(f"{m.replace('claude-', '')} ${c:.2f}" for m, c, _ in s.by_model)
        )
    pct = s.month_to_date / s.budget if s.budget else 0
    lines.append(
        f"Month to date: ${s.month_to_date:.2f} of ${s.budget:.0f} ({pct:.0%}); "
        f"on pace for ${s.projected_month:.2f} this month."
    )
    return "\n".join(lines)


def crossed(mtd: float, budget: float, already: set[float]) -> list[float]:
    """Thresholds newly crossed this month (each alerted once)."""
    return [t for t in THRESHOLDS if budget and mtd >= t * budget and t not in already]


def alert_text(mtd: float, budget: float, t: float) -> str:
    what = (
        "Non-essential jobs (judge, buy candidates, evaluations) now stop; the daily report "
        "continues."
        if t >= 1.0
        else "No action needed yet."
    )
    return (
        f"⚠️ LLM spend this month is ${mtd:.2f}, {mtd / budget:.0%} of the ${budget:.0f} budget "
        f"(passed the {t:.0%} mark). {what}"
    )


def parse_alerted(watermark: str | None, now: dt.datetime) -> set[float]:
    """Watermark format ``YYYY-MM:0.5,0.8``; thresholds alerted earlier this month."""
    if not watermark or ":" not in watermark:
        return set()
    month, values = watermark.split(":", 1)
    if month != f"{now.astimezone(ET):%Y-%m}":
        return set()
    return {float(v) for v in values.split(",") if v}


def watermark(now: dt.datetime, alerted: set[float]) -> str:
    return f"{now.astimezone(ET):%Y-%m}:" + ",".join(str(t) for t in sorted(alerted))
