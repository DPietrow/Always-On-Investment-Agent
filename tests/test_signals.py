"""P1.10: duplicate clustering and point-in-time signals on synthetic data."""

import datetime as dt

import psycopg
import pytest
from psycopg.types.json import Jsonb

from agent.clock import at_et
from agent.inbox import signals
from agent.inbox.cluster import cluster_documents
from agent.inbox.embed import EMBED_DIMS

pytestmark = pytest.mark.db
D = dt.date


@pytest.fixture
def conn(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute(
            "TRUNCATE text.documents, agent.signals, core.insider_txns, core.estimates_snap,"
            " core.macro_obs CASCADE"
        )
        yield c
        c.rollback()


def _vec(direction: int, noise: float = 0.0) -> str:
    v = [0.0] * EMBED_DIMS
    v[direction] = 1.0
    v[(direction + 1) % EMBED_DIMS] = noise
    return str(v)


def _doc(conn, title, when, vec, doc_type="news", ticker=None, body="text"):
    raw = conn.execute(
        "INSERT INTO raw.documents (source, fetched_at, available_at, content_hash, payload)"
        " VALUES ('sig-test', %s, %s, %s, %s) RETURNING raw_id",
        (when, when, f"sig-{title}-{when}", Jsonb({})),
    ).fetchone()[0]
    doc = conn.execute(
        "INSERT INTO text.documents (raw_id, source, doc_type, published_at, available_at,"
        " known_at, title, trust_tier) VALUES (%s, 'test', %s, %s, %s, %s, %s, 2)"
        " RETURNING doc_id",
        (raw, doc_type, when, when, when, title),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO text.chunks (doc_id, seq, header, body, embedding, embed_model)"
        " VALUES (%s, 0, '[h]', %s, %s::vector, 'fake')",
        (doc, body, vec),
    )
    if ticker:
        conn.execute("INSERT INTO text.doc_tickers VALUES (%s, %s, 1.0)", (doc, ticker))
    return doc


def test_near_duplicates_share_a_cluster(conn):
    t = at_et(D(2026, 3, 2), 9)
    a = _doc(conn, "A", t, _vec(0))
    b = _doc(conn, "B (syndicated copy)", t + dt.timedelta(hours=2), _vec(0, 0.05))
    c = _doc(conn, "C different", t, _vec(5))
    late = _doc(conn, "A again much later", t + dt.timedelta(days=30), _vec(0))
    assert cluster_documents(conn) == 4
    cl = dict(conn.execute("SELECT doc_id, cluster_id FROM text.documents").fetchall())
    assert cl[a] == cl[b] == a
    assert cl[c] == c and cl[late] == late  # outside the 7-day window


def test_insider_net_buying_point_in_time(conn):
    as_of = at_et(D(2026, 3, 10), 18)
    rows = [
        ("P", 1000, 50, D(2026, 3, 2), as_of - dt.timedelta(days=5)),
        ("S", -200, 51, D(2026, 3, 3), as_of - dt.timedelta(days=4)),
        ("P", 5000, 50, D(2026, 3, 9), as_of + dt.timedelta(hours=1)),
    ]  # not yet visible
    for i, (code, shares, price, day, avail) in enumerate(rows):
        conn.execute(
            "INSERT INTO core.insider_txns (ticker, insider, txn_date, code, shares, price,"
            " filed_at, dedupe_key, available_at) VALUES ('EXM','x',%s,%s,%s,%s,%s,%s,%s)",
            (day, code, shares, price, avail, f"k{i}", avail),
        )
    assert signals.insider_net_buying(conn, ["EXM"], as_of) == 1
    value = conn.execute(
        "SELECT value FROM agent.signals WHERE signal_type='insider_net_buying'"
    ).fetchone()[0]
    assert float(value) == 1000 * 50 - 200 * 51


def _rec(conn, as_of_day, sb, b, h, s, ss, avail):
    for k, v in zip(
        ("strongBuy", "buy", "hold", "sell", "strongSell"), (sb, b, h, s, ss), strict=True
    ):
        conn.execute(
            "INSERT INTO core.estimates_snap (ticker, as_of, metric, period, consensus,"
            " n_analysts, available_at) VALUES ('EXM', %s, %s, %s, %s, 0, %s)",
            (as_of_day, f"rec_{k}", as_of_day.isoformat(), v, avail),
        )


def test_analyst_sentiment_change(conn):
    _rec(conn, D(2026, 2, 1), 5, 5, 10, 0, 0, at_et(D(2026, 2, 1), 18))
    _rec(conn, D(2026, 3, 9), 10, 5, 5, 0, 0, at_et(D(2026, 3, 9), 18))
    signals.analyst_sentiment(conn, ["EXM"], at_et(D(2026, 3, 10), 18))
    change = conn.execute(
        "SELECT value FROM agent.signals WHERE signal_type='analyst_sentiment_change'"
    ).fetchone()[0]
    assert float(change) == pytest.approx((25 / 20) - (15 / 20))


def test_macro_tailwind_from_falling_rates(conn):
    for day, val in [(D(2025, 11, 1), 4.5), (D(2026, 3, 1), 3.75)]:
        conn.execute(
            "INSERT INTO core.macro_obs VALUES ('FEDFUNDS', %s, %s, %s, %s)",
            (day, val, day, at_et(day, 18)),
        )
    signals.macro_tailwinds(conn, at_et(D(2026, 3, 10), 18))
    flags = dict(
        conn.execute(
            "SELECT ticker, value FROM agent.signals WHERE signal_type='macro_tailwind'"
        ).fetchall()
    )
    assert float(flags["XLU"]) == 1 and float(flags["XLRE"]) == 1


def test_theme_counts_only_visible_transcripts(conn):
    t = at_et(D(2026, 3, 2), 18)
    _doc(
        conn,
        "call",
        t,
        _vec(1),
        "transcript",
        "VST",
        "We see a power shortage as grid capacity is constrained.",
    )
    _doc(
        conn,
        "future call",
        t + dt.timedelta(days=20),
        _vec(2),
        "transcript",
        "VST",
        "The power shortage is getting worse.",
    )
    signals.theme_counts(
        conn,
        ["VST"],
        at_et(D(2026, 3, 10), 18),
        {"grid-power-shortage": ["power shortage", "grid capacity"]},
    )
    count = conn.execute(
        "SELECT value FROM agent.signals WHERE signal_type='theme:grid-power-shortage'"
    ).fetchone()[0]
    assert float(count) == 1


def test_themes_file_loads():
    themes = signals.load_themes()
    assert "grid-power-shortage" in themes and all(themes.values())


def test_a_phrase_that_loses_an_edge_word_is_skipped(conn):
    t = at_et(D(2026, 3, 2), 18)
    _doc(conn, "10-K", t, _vec(1), "10-K", "AAA", "Trade policy and trade receivables.")
    _doc(
        conn,
        "call",
        t,
        _vec(2),
        "transcript",
        "BBB",
        "Shoppers are trading down to cheaper brands.",
    )
    assert signals.usable_phrases(conn, ["trade down", "pass through costs"]) == [
        "pass through costs"  # a stopword inside keeps its gap
    ]
    signals.theme_counts(
        conn,
        ["AAA", "BBB"],
        at_et(D(2026, 3, 10), 18),
        {"consumer-trade-down": ["trade down", "trading down to cheaper"]},
    )
    rows = conn.execute(
        "SELECT ticker FROM agent.signals WHERE signal_type='theme:consumer-trade-down'"
    ).fetchall()
    assert rows == [("BBB",)]  # "trade" alone no longer counts


def test_theme_phrases_keep_their_edge_words(conn):
    for slug, phrases in signals.load_themes().items():
        assert signals.usable_phrases(conn, phrases) == phrases, slug


def test_a_lapsed_signal_is_written_as_zero(conn):
    t0, t1 = at_et(D(2026, 3, 2), 18), at_et(D(2026, 3, 3), 18)
    _doc(conn, "call", t0, _vec(1), "transcript", "AAA", "We see a power shortage.")
    themes = {"grid-power-shortage": ["power shortage"]}
    signals.theme_counts(conn, ["AAA"], t0, themes)
    signals._upsert(conn, "AAA", "insider_net_buying", 50000.0, t0)
    signals._upsert(conn, "XLU", "macro_tailwind", 1, t0)
    signals._upsert(conn, "AAA", "analyst_sentiment_change", 0.1, t0)
    conn.execute("TRUNCATE text.documents CASCADE")  # the mention leaves the window
    signals.theme_counts(conn, ["AAA"], t1, themes)
    assert signals.clear_lapsed(conn, ["AAA"], t1) == 3
    latest = dict(
        conn.execute(
            "SELECT DISTINCT ON (ticker, signal_type) ticker || ':' || signal_type, value"
            " FROM agent.signals ORDER BY ticker, signal_type, as_of DESC"
        ).fetchall()
    )
    assert float(latest["AAA:theme:grid-power-shortage"]) == 0
    assert float(latest["AAA:insider_net_buying"]) == 0
    assert float(latest["XLU:macro_tailwind"]) == 0
    assert float(latest["AAA:analyst_sentiment_change"]) == 0.1  # not a lapsing signal
    assert signals.clear_lapsed(conn, ["AAA"], t1) == 0  # zeros are not rewritten
