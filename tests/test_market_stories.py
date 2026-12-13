"""Market synopsis stories (owner request 2026-12-07): general news + newsletters since the last
close, grouped by story and ranked by how many outlets cover them."""

import datetime as dt

import psycopg
import pytest

from agent.clock import at_et
from agent.generate.packet import MAX_CRYPTO_STORIES, MIN_STORIES, market_since, market_stories
from agent.inbox.embed import EMBED_DIMS

pytestmark = pytest.mark.db
D = dt.date
AS_OF = at_et(D(2026, 3, 13), 8, 40)  # Friday morning report
SINCE = market_since(D(2026, 3, 13), AS_OF)
LONG = " More detail follows so the chunk reads like an article, not a section label." * 2


def _vec(axis: int, wobble: float = 0.0) -> str:
    v = [0.0] * EMBED_DIMS
    v[axis] = 1.0
    v[axis + 1] = wobble  # same story, slightly different wording
    return str(v)


@pytest.fixture
def conn(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE text.documents CASCADE")
        c.commit()
        yield c


def _doc(c, doc_type, source, at, text, vec):
    doc_id = c.execute(
        "INSERT INTO text.documents (source, doc_type, published_at, available_at, known_at,"
        " title, trust_tier) VALUES (%s, %s, %s, %s, %s, %s, 2) RETURNING doc_id",
        (source, doc_type, at, at, at, text[:40]),
    ).fetchone()[0]
    chunk_id = c.execute(
        "INSERT INTO text.chunks (doc_id, seq, header, body, embedding, embed_model)"
        " VALUES (%s, 0, %s, %s, %s::vector, 'test') RETURNING chunk_id",
        (doc_id, f"[{source}]", text, vec),
    ).fetchone()[0]
    return f"c{chunk_id}"


def _seed(c):
    h = lambda hour: at_et(D(2026, 3, 12), hour)  # noqa: E731
    ids = {
        "fed_reuters": _doc(
            c, "market_news", "finnhub:Reuters", h(14), "Fed holds." + LONG, _vec(0)
        ),
        "fed_axios": _doc(
            c, "newsletter", "gmail:Axios Markets", h(20), "The Fed paused." + LONG, _vec(0, 0.2)
        ),
        # company news only corroborates: it never starts a story of its own
        "fed_yahoo": _doc(c, "news", "finnhub:Yahoo", h(15), "Fed and banks." + LONG, _vec(0, 0.1)),
        "oil_cnbc": _doc(c, "market_news", "finnhub:CNBC", h(16), "Oil falls." + LONG, _vec(10)),
        "oil_reuters": _doc(
            c, "market_news", "finnhub:Reuters", h(17), "Crude drops." + LONG, _vec(10, 0.2)
        ),
        # a newsletter story whose only other outlet is company news: that article is the
        # story's second excerpt
        "bank_letter": _doc(
            c, "newsletter", "gmail:24/7 Wall Street", h(13), "Bank dividend." + LONG, _vec(60)
        ),
        "bank_benzinga": _doc(
            c, "news", "finnhub:Benzinga", h(12), "Bank raises dividend." + LONG, _vec(60, 0.1)
        ),
        "lone": _doc(c, "market_news", "finnhub:Reuters", h(18), "Court case." + LONG, _vec(20)),
        "nvda_only": _doc(c, "news", "finnhub:Yahoo", h(19), "NVDA story." + LONG, _vec(30)),
        "label": _doc(c, "newsletter", "gmail:Axios Markets", h(21), "TOP STORY", _vec(40)),
        "old": _doc(
            c, "market_news", "finnhub:CNBC", at_et(D(2026, 3, 11), 9), "Old." + LONG, _vec(0)
        ),
        "future": _doc(
            c, "market_news", "finnhub:CNBC", at_et(D(2026, 3, 13), 9), "Later." + LONG, _vec(0)
        ),
    }
    c.commit()
    return ids


def test_window_runs_from_the_previous_close_at_least_a_day():
    assert AS_OF - dt.timedelta(hours=24) == SINCE  # Thursday's close is later than that
    monday = at_et(D(2026, 3, 16), 8, 40)
    assert market_since(D(2026, 3, 16), monday) == at_et(D(2026, 3, 13), 16)  # Friday's close


def test_stories_are_ranked_by_outlets_and_point_in_time(conn, reader_dsn):
    ids = _seed(conn)
    with psycopg.connect(reader_dsn) as r:  # the report's role can build them
        stories = market_stories(r, AS_OF, SINCE)
    cites = [[e["cite"] for e in s["excerpts"]] for s in stories]
    assert [s["outlets"] for s in stories] == [3, 2, 2, 1]
    # newest best-covered seed leads; one excerpt per outlet
    assert cites[0] == [ids["fed_axios"], ids["fed_reuters"]]
    assert cites[1] == [ids["oil_reuters"], ids["oil_cnbc"]]
    assert cites[2] == [ids["bank_letter"], ids["bank_benzinga"]]
    assert cites[3] == [ids["lone"]]
    flat = {c for cs in cites for c in cs}
    for absent in ("fed_yahoo", "nvda_only", "label", "old", "future"):
        assert ids[absent] not in flat
    e = stories[0]["excerpts"][0]
    assert e["untrusted"] is True and e["doc_type"] == "newsletter"
    assert len(e["text"]) <= 600


def test_single_outlet_stories_only_fill_up_to_the_minimum(conn):
    h = lambda hour: at_et(D(2026, 3, 12), hour)  # noqa: E731
    for n in range(MIN_STORIES + 3):
        _doc(conn, "market_news", "finnhub:Reuters", h(10 + n), f"S{n}." + LONG, _vec(50 + 3 * n))
    conn.commit()
    stories = market_stories(conn, AS_OF, SINCE)
    assert len(stories) == MIN_STORIES
    assert stories[0]["excerpts"][0]["text"].startswith(f"S{MIN_STORIES + 2}.")  # newest first


def test_crypto_news_corroborates_but_leads_at_most_one_story(conn):
    h = lambda hour: at_et(D(2026, 3, 12), hour)  # noqa: E731
    fed = _doc(conn, "market_news", "finnhub:Reuters", h(10), "Fed holds." + LONG, _vec(0))
    fed_coin = _doc(
        conn, "crypto_news", "finnhub:CoinDesk", h(11), "Fed and bitcoin." + LONG, _vec(0, 0.1)
    )
    # two crypto-only stories, each told by two crypto outlets: only the newer one gets a slot
    btc = [
        _doc(conn, "crypto_news", f"finnhub:{s}", h(12 + i), "BTC falls." + LONG, _vec(30, i / 10))
        for i, s in enumerate(("CoinDesk", "Cointelegraph"))
    ]
    eth = [
        _doc(conn, "crypto_news", f"finnhub:{s}", h(8 + i), "ETH upgrade." + LONG, _vec(40, i / 10))
        for i, s in enumerate(("CoinDesk", "Decrypt"))
    ]
    oil = _doc(conn, "market_news", "finnhub:CNBC", h(9), "Oil falls." + LONG, _vec(10))
    conn.commit()
    stories = market_stories(conn, AS_OF, SINCE)
    cites = [[e["cite"] for e in s["excerpts"]] for s in stories]
    assert MAX_CRYPTO_STORIES == 1
    by_lead = {s["excerpts"][0]["cite"]: s for s in stories}
    # crypto news counts as an outlet for a general story
    fed_story = next(s for s in stories if fed in [e["cite"] for e in s["excerpts"]])
    assert fed_story["outlets"] == 2
    assert {e["cite"] for e in fed_story["excerpts"]} == {fed, fed_coin}
    assert sorted(btc) in [sorted(cs) for cs in cites]
    assert len(by_lead) == len(stories) == 3
    flat = {c for cs in cites for c in cs}
    assert not flat & set(eth)  # the second crypto-only story is left out
    assert [oil] in cites  # single-outlet general news still fills


def test_coindesk_newsletters_share_the_crypto_limit(conn):
    h = lambda hour: at_et(D(2026, 3, 12), hour)  # noqa: E731
    feed = [
        _doc(conn, "crypto_news", f"finnhub:{s}", h(12 + i), "BTC falls." + LONG, _vec(30, i / 10))
        for i, s in enumerate(("CoinDesk", "Cointelegraph"))
    ]
    letter = [
        _doc(conn, "newsletter", "gmail:CoinDesk", h(8 + i), "ETF flows." + LONG, _vec(40, i / 10))
        for i in range(2)
    ]
    fed = _doc(conn, "newsletter", "gmail:Axios Markets", h(9), "Fed holds." + LONG, _vec(0))
    conn.commit()
    cites = [[e["cite"] for e in s["excerpts"]] for s in market_stories(conn, AS_OF, SINCE)]
    flat = {c for cs in cites for c in cs}
    assert set(feed) <= flat  # the best covered crypto-only story keeps its slot
    assert not flat & set(letter)  # a second one, from CoinDesk's newsletters, does not
    assert [fed] in cites
