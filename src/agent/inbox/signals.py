"""Derived signals (P1.10). Every computation is point-in-time: it reads only rows with
``available_at <= as_of`` and writes ``agent.signals`` with ``available_at = as_of``.

Signals
* ``insider_net_buying``  - net open-market insider purchases (P minus S, USD) over 90 days.
* ``analyst_sentiment_change`` - change in a net-bullish recommendation score
  ((2*strongBuy + buy - sell - 2*strongSell) / analysts) vs the snapshot ~30+ days earlier
  (replaces estimate revisions, owner revision 2026-12-06).
* ``earnings_surprise`` - latest EPS surprise %.
* ``macro_tailwind`` - per sector ETF, +1/0/-1 from a fixed rule table on macro series.
* ``theme:<slug>`` - mentions of a theme in transcript/filing chunks of a ticker (90 days).
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import psycopg
import structlog
import yaml

log = structlog.get_logger()
THEMES_FILE = Path(__file__).resolve().parents[3] / "themes.yaml"
INSIDER_DAYS = 90
THEME_DAYS = 90
SENTIMENT_LAG_DAYS = 28

# Macro rules: (series, condition on recent change or level) -> sector ETF effects.
# Kept deliberately simple and transparent; the judge may propose changes (owner approves).
MACRO_RULES = (
    # yield curve steepening helps banks
    ("T10Y2Y", "rising", {"XLF": +1}),
    # widening credit spreads: risk-off, cyclicals suffer
    ("BAMLH0A0HYM2", "rising", {"XLY": -1, "XLI": -1, "XLF": -1}),
    ("BAMLH0A0HYM2", "falling", {"XLY": +1, "XLI": +1}),
    # falling policy rate helps rate-sensitive sectors
    ("FEDFUNDS", "falling", {"XLU": +1, "XLRE": +1}),
    ("FEDFUNDS", "rising", {"XLU": -1, "XLRE": -1}),
    # rising jobless claims hurt consumer discretionary
    ("ICSA", "rising", {"XLY": -1}),
)


def _upsert(conn, ticker, signal_type, value, as_of, evidence=()):
    conn.execute(
        "INSERT INTO agent.signals (ticker, signal_type, value, as_of, available_at, evidence_ids)"
        " VALUES (%s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (ticker, signal_type, as_of) DO UPDATE SET value = EXCLUDED.value,"
        " evidence_ids = EXCLUDED.evidence_ids",
        (ticker, signal_type, value, as_of, as_of, list(evidence)),
    )


def insider_net_buying(conn, tickers, as_of: dt.datetime) -> int:
    n = 0
    for t in tickers:
        rows = conn.execute(
            """
            SELECT txn_id, code, shares, price FROM core.insider_txns
            WHERE ticker = %s AND available_at <= %s AND code IN ('P', 'S')
              AND txn_date > (%s::timestamptz - make_interval(days => %s))::date
            """,
            (t, as_of, as_of, INSIDER_DAYS),
        ).fetchall()
        if not rows:
            continue
        net = sum(
            abs(float(s or 0)) * float(p or 0) * (1 if c == "P" else -1) for _, c, s, p in rows
        )
        _upsert(conn, t, "insider_net_buying", round(net, 2), as_of, [r[0] for r in rows])
        n += 1
    return n


def _rec_score(conn, ticker, at: dt.datetime) -> float | None:
    rows = dict(
        conn.execute(
            """
        SELECT DISTINCT ON (metric) metric, consensus FROM core.estimates_snap
        WHERE ticker = %s AND metric LIKE 'rec\\_%%' AND available_at <= %s
        ORDER BY metric, as_of DESC, period DESC
        """,
            (ticker, at),
        ).fetchall()
    )
    if not rows:
        return None
    sb, b, h, s, ss = (
        float(rows.get(f"rec_{k}") or 0) for k in ("strongBuy", "buy", "hold", "sell", "strongSell")
    )
    n = sb + b + h + s + ss
    return (2 * sb + b - s - 2 * ss) / n if n else None


def analyst_sentiment(conn, tickers, as_of: dt.datetime) -> int:
    n = 0
    for t in tickers:
        now_score = _rec_score(conn, t, as_of)
        then_score = _rec_score(conn, t, as_of - dt.timedelta(days=SENTIMENT_LAG_DAYS))
        if now_score is not None and then_score is not None:
            _upsert(conn, t, "analyst_sentiment_change", round(now_score - then_score, 4), as_of)
            n += 1
        surprise = conn.execute(
            "SELECT consensus FROM core.estimates_snap WHERE ticker=%s AND metric="
            "'eps_surprise_pct' AND available_at <= %s ORDER BY as_of DESC LIMIT 1",
            (t, as_of),
        ).fetchone()
        if surprise:
            _upsert(conn, t, "earnings_surprise", float(surprise[0]), as_of)
            n += 1
    return n


def _series_direction(conn, series_id, as_of: dt.datetime) -> str | None:
    """'rising' / 'falling' / None comparing the latest visible value with ~90 days earlier."""
    rows = conn.execute(
        """
        SELECT DISTINCT ON (obs_date) obs_date, value FROM core.macro_obs
        WHERE series_id = %s AND available_at <= %s
          AND obs_date > (%s::timestamptz - interval '200 days')::date
        ORDER BY obs_date, realtime_start DESC
        """,
        (series_id, as_of, as_of),
    ).fetchall()
    if len(rows) < 2:
        return None
    latest_date, latest = rows[-1]
    past = [v for d, v in rows if d <= latest_date - dt.timedelta(days=90)]
    if not past:
        return None
    base = float(past[-1])
    change = float(latest) - base
    tolerance = max(abs(base) * 0.02, 1e-9)
    if change > tolerance:
        return "rising"
    if change < -tolerance:
        return "falling"
    return None


def macro_tailwinds(conn, as_of: dt.datetime) -> int:
    effects: dict[str, int] = {}
    for series, cond, impact in MACRO_RULES:
        if _series_direction(conn, series, as_of) == cond:
            for etf, delta in impact.items():
                effects[etf] = effects.get(etf, 0) + delta
    for etf, total in effects.items():
        _upsert(conn, etf, "macro_tailwind", max(-1, min(1, total)), as_of)
    return len(effects)


def load_themes(path: Path = THEMES_FILE) -> dict[str, list[str]]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["themes"]


def usable_phrases(conn, phrases) -> list[str]:
    """Phrases whose first and last words survive English stopword removal. Postgres drops a
    stopword at a phrase's edge, so "trade down" became plain "trade" and matched every filing
    that mentions trade (2026-12-15); a stopword inside a phrase keeps its gap and is fine."""
    out = []
    for p in phrases:
        words = _lexemes(p)
        if not words:
            continue
        edges = conn.execute(
            "SELECT to_tsvector('english', %s) <> '', to_tsvector('english', %s) <> ''",
            (words[0], words[-1]),
        ).fetchone()
        if all(edges):
            out.append(p)
        else:
            log.warning("signals.theme_phrase_skipped", phrase=p)
    return out


def theme_counts(
    conn, tickers, as_of: dt.datetime, themes: dict[str, list[str]] | None = None
) -> int:
    themes = themes or load_themes()
    n = 0
    for slug, phrases in themes.items():
        phrases = usable_phrases(conn, phrases)
        if not phrases:
            continue
        query = " | ".join(f"({' <-> '.join(_lexemes(p))})" for p in phrases)
        rows = conn.execute(
            """
            SELECT t.ticker, count(*), array_agg(c.chunk_id)
            FROM text.chunks c
            JOIN text.documents d USING (doc_id)
            JOIN text.doc_tickers t USING (doc_id)
            WHERE d.doc_type IN ('transcript', '10-K', '10-Q')
              AND d.available_at <= %s
              AND d.available_at > %s - make_interval(days => %s)
              AND t.ticker = ANY(%s) AND t.relevance >= 0.5
              AND c.tsv @@ to_tsquery('english', %s)
            GROUP BY t.ticker
            """,
            (as_of, as_of, THEME_DAYS, list(tickers), query),
        ).fetchall()
        for ticker, count, chunk_ids in rows:
            _upsert(conn, ticker, f"theme:{slug}", count, as_of, chunk_ids)
            n += 1
    return n


def _lexemes(phrase: str) -> list[str]:
    import re

    return [w for w in re.findall(r"[a-z0-9]+", phrase.lower()) if w]


# Signals written only when present: when one lapses (no insider trade left in the window, no
# theme mention, no macro rule firing) nothing new is written, and readers kept the last value
# (themes and insiders for 45 days, a sector tailwind for good). clear_lapsed writes the zero.
CLEAR_LAPSED = """
WITH latest AS (
    SELECT DISTINCT ON (ticker, signal_type) ticker, signal_type, value, as_of
    FROM agent.signals
    WHERE (signal_type IN ('insider_net_buying', 'macro_tailwind') OR signal_type LIKE 'theme:%%')
      AND available_at <= %(as_of)s
      AND (ticker = ANY(%(tickers)s) OR signal_type = 'macro_tailwind')
    ORDER BY ticker, signal_type, as_of DESC)
INSERT INTO agent.signals (ticker, signal_type, value, as_of, available_at, evidence_ids)
SELECT ticker, signal_type, 0, %(as_of)s, %(as_of)s, '{}' FROM latest
WHERE as_of < %(as_of)s AND value <> 0
ON CONFLICT (ticker, signal_type, as_of) DO NOTHING
"""


def clear_lapsed(conn, tickers, as_of: dt.datetime) -> int:
    """Write 0 at ``as_of`` for every lapsing signal whose latest earlier value is nonzero and
    that this run did not write (the given tickers, plus every sector ETF for macro)."""
    return conn.execute(CLEAR_LAPSED, {"as_of": as_of, "tickers": list(tickers)}).rowcount


def compute_all(conn: psycopg.Connection, tickers, as_of: dt.datetime) -> dict[str, int]:
    return {
        "insider_net_buying": insider_net_buying(conn, tickers, as_of),
        "analyst": analyst_sentiment(conn, tickers, as_of),
        "macro_tailwind": macro_tailwinds(conn, as_of),
        "themes": theme_counts(conn, tickers, as_of),
        "lapsed": clear_lapsed(conn, tickers, as_of),
    }
