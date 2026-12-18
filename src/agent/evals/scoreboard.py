"""P7.5: monthly calibration and scoreboard (project plan 11.6, 11.7).

* Calibration: per report run with both Layer 2 scores and an owner 👍/👎, does the verifier's
  overall verdict (every dimension passed) agree with the owner? Persistent disagreement means
  the rubric needs fixing, and only the owner edits the rubric: the report just says so.
* Scoreboard over a month of posts, at the 1-month (and later) checkpoint, excess return vs SPY:
  1. all LLM recommendations, 2. the rules-only control arm, 3. the owner's actual buys,
  4. SPY itself (absolute return). Sample sizes are always shown.
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass

import psycopg

from agent.clock import ET
from agent.evals.outcomes import add_months, total_return
from agent.generate.ledger import ON_DEMAND_BUY_JOB
from agent.ratings import report_ratings

DISAGREE_ALERT = 0.70  # agreement below this, with enough labels, flags the rubric
MIN_LABELS = 10


@dataclass
class Calibration:
    n: int
    agree: int
    verifier_pass_owner_down: int
    verifier_fail_owner_up: int

    @property
    def agreement(self) -> float | None:
        return self.agree / self.n if self.n else None

    @property
    def needs_rubric_review(self) -> bool:
        return self.n >= MIN_LABELS and (self.agreement or 0) < DISAGREE_ALERT


def calibration(conn: psycopg.Connection, start: dt.datetime, end: dt.datetime) -> Calibration:
    l2 = dict(
        conn.execute(
            "SELECT run_id, bool_and(passed) FROM agent.verifier_scores WHERE layer = 2"
            " GROUP BY run_id"
        ).fetchall()
    )
    # one rating per report: the newest thumb still standing on any of its parts
    rated = report_ratings(conn, start, end)
    rows = [(l2[run], reaction) for run, reaction in rated.items() if run in l2]
    c = Calibration(len(rows), 0, 0, 0)
    for ok, reaction in rows:
        if ok == (reaction == "up"):
            c.agree += 1
        elif ok:
            c.verifier_pass_owner_down += 1
        else:
            c.verifier_fail_owner_up += 1
    return c


@dataclass
class Arm:
    name: str
    excess: list[float]

    @property
    def n(self) -> int:
        return len(self.excess)

    @property
    def mean(self) -> float | None:
        return sum(self.excess) / self.n if self.n else None

    @property
    def ci95(self) -> float | None:
        if self.n < 2:
            return None
        m = self.mean
        sd = math.sqrt(sum((x - m) ** 2 for x in self.excess) / (self.n - 1))
        return 1.96 * sd / math.sqrt(self.n)


def _rec_excess(conn, kinds: tuple[str, ...], start, end, horizon: str) -> list[float]:
    return [
        float(x)
        for (x,) in conn.execute(
            """SELECT o.excess FROM agent.outcomes o JOIN agent.recommendations r USING (rec_id)
           JOIN agent.runs u ON u.run_id = r.run_id
           WHERE o.benchmark = 'SPY' AND o.horizon = %s AND r.kind = ANY(%s)
             AND r.posted_at >= %s AND r.posted_at < %s AND u.job_name <> %s""",
            (horizon, list(kinds), start, end, ON_DEMAND_BUY_JOB),
        ).fetchall()
    ]


def _owner_excess(conn, alias: str, start, end, months: int, now) -> list[float]:
    out = []
    for ticker, day in conn.execute(
        """SELECT ticker, trade_date FROM core.broker_txns WHERE account_alias = %s
           AND action = 'BUY' AND ticker IS NOT NULL AND ticker <> '$CASH'
           AND trade_date >= %s AND trade_date < %s""",
        (alias, start.astimezone(ET).date(), end.astimezone(ET).date()),
    ).fetchall():
        target = add_months(day, months)
        if target > now.astimezone(ET).date():
            continue
        tr, br = (total_return(conn, t, day, target, now) for t in (ticker, "SPY"))
        if tr is not None and br is not None:
            out.append(tr - br)
    return out


def scoreboard(
    conn: psycopg.Connection,
    alias: str,
    start: dt.datetime,
    end: dt.datetime,
    now: dt.datetime,
    horizon: str = "1m",
) -> tuple[list[Arm], float | None]:
    months = int(horizon.rstrip("m"))
    arms = [
        Arm("LLM recommendations", _rec_excess(conn, ("pick", "watch"), start, end, horizon)),
        Arm("Rules-only control", _rec_excess(conn, ("control",), start, end, horizon)),
        Arm("Your actual buys", _owner_excess(conn, alias, start, end, months, now)),
    ]
    d0 = conn.execute(
        "SELECT max(date) FROM core.prices_daily WHERE ticker = 'SPY' AND date < %s"
        " AND available_at <= %s",
        (start.astimezone(ET).date(), now),
    ).fetchone()[0]
    d1 = conn.execute(
        "SELECT max(date) FROM core.prices_daily WHERE ticker = 'SPY' AND date < %s"
        " AND available_at <= %s",
        (end.astimezone(ET).date(), now),
    ).fetchone()[0]
    spy = total_return(conn, "SPY", d0, d1, now) if d0 and d1 and d1 > d0 else None
    return arms, spy


@dataclass
class SlotStats:
    """Pick slots vs picks made in scheduled live reports (owner request 2026-12-08)."""

    reports: int = 0
    closed: int = 0  # contribution window closed: no picks allowed
    open: int = 0  # reports with at least one slot
    slots: int = 0
    picks: int = 0
    none: int = 0  # slots open, no picks
    partly: int = 0  # slots open, some but not all filled
    eligible_short: int = 0  # of none/partly: fewer eligible candidates than slots


def pick_slot_stats(conn: psycopg.Connection, start: dt.datetime, end: dt.datetime) -> SlotStats:
    s = SlotStats()
    for slots, eligible, made in conn.execute(
        """SELECT pick_slots, pick_eligible, picks_made FROM agent.runs
           WHERE mode = 'live' AND job_name IN ('report', 'buy-candidates')
             AND pick_slots IS NOT NULL AND created_at >= %s AND created_at < %s""",
        (start, end),
    ).fetchall():
        s.reports += 1
        if slots == 0:
            s.closed += 1
            continue
        s.open += 1
        s.slots += slots
        s.picks += min(made, slots)
        if made < slots:
            s.none += made == 0
            s.partly += made > 0
            s.eligible_short += (eligible or 0) < slots
    return s


def render_slots(month: str, s: SlotStats) -> list[str]:
    lines = [f"**Pick slots: reports in {month}**"]
    if not s.reports:
        return [*lines, "- no scheduled reports recorded"]
    if s.open:
        lines.append(
            f"- {s.picks} of {s.slots} slots filled ({s.picks / s.slots:.0%}) across {s.open} "
            f"report{'s' if s.open != 1 else ''} with slots open"
        )
        short = (
            f" ({s.eligible_short} because too few candidates had two independent sources)"
            if s.eligible_short
            else ""
        )
        lines.append(f"- {s.none} with no picks, {s.partly} partly filled{short}")
    if s.closed:
        lines.append(f"- {s.closed} with the contribution window closed (no picks allowed)")
    return lines


def render(
    month: str,
    cal: Calibration,
    arms: list[Arm],
    spy: float | None,
    horizon: str,
    slots: tuple[str, SlotStats] | None = None,
    shadow: list[str] | None = None,
) -> str:
    """``slots``: (month, stats) for pick slots, the month just ended (no outcome lag).
    ``shadow``: lines comparing screen rules tried in shadow (agent.evals.shadow_scores)."""
    lines = [f"**Monthly scoreboard: posts in {month}** (excess return vs SPY at {horizon})"]
    for a in arms:
        if a.n == 0:
            lines.append(f"- {a.name}: no resolved checkpoints yet")
            continue
        ci = f" ±{a.ci95:.1%}" if a.ci95 is not None else ""
        lines.append(f"- {a.name}: {a.mean:+.2%}{ci} (n={a.n})")
    lines.append(
        f"- SPY itself over the month: {spy:+.2%}"
        if spy is not None
        else "- SPY itself: not enough prices"
    )
    lines.append("Small samples are noise; signal weights don't change below 30 resolved picks.")
    lines.append("")
    lines.append("**Verifier calibration** (Layer 2 verdict vs your 👍/👎)")
    if cal.n == 0:
        lines.append("- no runs with both a Layer 2 score and your label this month")
    else:
        lines.append(
            f"- agreement {cal.agreement:.0%} over {cal.n} labelled runs "
            f"({cal.verifier_pass_owner_down} passed but you 👎, "
            f"{cal.verifier_fail_owner_up} failed but you 👍)"
        )
        if cal.needs_rubric_review:
            lines.append(
                "- ⚠️ Persistent disagreement: the rubric likely needs fixing. Only you "
                "edit `prompts/verifier_rubric.md`."
            )
    if slots:
        lines += ["", *render_slots(*slots)]
    if shadow:
        lines += ["", *shadow]
    return "\n".join(lines)
