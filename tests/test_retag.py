"""agent index --retag: rule tags recomputed, feed labels verified, feed-only links kept."""

import datetime as dt

import psycopg
import pytest
from psycopg.types.json import Jsonb

from agent.clock import at_et
from agent.inbox.index import IndexStats, retag_documents
from agent.inbox.tagging import FEED_ONLY, Universe

pytestmark = pytest.mark.db
NOW = at_et(dt.date(2026, 12, 1), 9)


def _news(c, headline, summary, feed_ticker, extra_tags=()):
    raw = c.execute(
        "INSERT INTO raw.documents (source, fetched_at, available_at, content_hash, payload)"
        " VALUES ('finnhub', %s, %s, %s, %s) RETURNING raw_id",
        (NOW, NOW, f"h-{headline}", Jsonb({"item": {"headline": headline, "summary": summary}})),
    ).fetchone()[0]
    doc = c.execute(
        "INSERT INTO text.documents (raw_id, source, doc_type, published_at, available_at,"
        " known_at, title, trust_tier) VALUES (%s, 'finnhub:Yahoo', 'news', %s, %s, %s, %s, 2)"
        " RETURNING doc_id",
        (raw, NOW, NOW, NOW, headline),
    ).fetchone()[0]
    for t, rel in [(feed_ticker, 1.0), *extra_tags]:
        c.execute("INSERT INTO text.doc_tickers VALUES (%s, %s, %s)", (doc, t, rel))
    return doc


def test_retag(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE raw.documents, text.documents CASCADE")
        c.execute("TRUNCATE core.securities CASCADE")
        for t, n in (
            ("AMZN", "AMAZON COM INC"),
            ("SYBT", "Stock Yards Bancorp, Inc."),
            ("UPS", "United Parcel Service"),
        ):
            c.execute("INSERT INTO core.securities VALUES (%s, 1, %s, %s)", (t, n, NOW))
        ups = _news(
            c,
            "UPS Is Up 21% in a Year",
            "One shipping giant hands income seekers",
            "AMZN",
            extra_tags=[("SYBT", 0.9)],
        )  # old first-word "Stock" tag
        amzn = _news(c, "Amazon raises prices", "Amazon said on Monday...", "AMZN")
        c.commit()
        uni = Universe.from_db(c, prior=["AMZN", "SYBT", "UPS"])
        retag_documents(c, uni, None, IndexStats())
        tags = {
            (d, t): round(float(r), 1)
            for d, t, r in c.execute("SELECT doc_id, ticker, relevance FROM text.doc_tickers")
        }
    assert tags[(ups, "AMZN")] == FEED_ONLY  # feed label kept as a weak link, not deleted
    assert (ups, "SYBT") not in tags  # stale first-word tag removed
    assert tags[(amzn, "AMZN")] == 1.0
