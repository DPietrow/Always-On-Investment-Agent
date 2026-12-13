"""P1.7: Gmail newsletters with a fake client (synthetic messages, never real mail)."""

import base64
import datetime as dt
import inspect
import re

import psycopg
import pytest

from agent.clock import ET, SimClock, at_et
from agent.inbox.sources import gmail
from agent.inbox.sources.gmail import GmailNewsletters, build_query, clean_text, message_html
from agent.jobs import JobContext

D = dt.date


def _b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


HTML = """<html><head><style>p{color:red}</style><script>track()</script></head><body>
<h1>Power stocks</h1><p>Utilities face a&nbsp;grid power shortage.</p>
<div><p>Second story: chip demand.</p></div><img src="x.png"><p>Unsubscribe</p></body></html>"""


def _msg(mid: str, when: dt.datetime, subject="Morning brief", sender="24/7 Wall St"):
    return {
        "id": mid,
        "threadId": mid,
        "internalDate": str(int(when.timestamp() * 1000)),
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": [
                {"name": "From", "value": f"{sender} <news@example.test>"},
                {"name": "Subject", "value": subject},
            ],
            "parts": [
                {"mimeType": "text/plain", "body": {"data": _b64("plain version")}},
                {"mimeType": "text/html", "body": {"data": _b64(HTML)}},
            ],
        },
    }


class FakeGmail:
    """Label queries return the labelled messages; inbox queries return ``inbox`` ones."""

    def __init__(self, messages, inbox=()):
        self.messages = {m["id"]: m for m in [*messages, *inbox]}
        self.labelled = [m["id"] for m in messages]
        self.inbox = [m["id"] for m in inbox]
        self.queries = []

    def list_ids(self, query):
        self.queries.append(query)
        return list(self.inbox if query.startswith("in:inbox ") else self.labelled)

    def get(self, message_id):
        return self.messages[message_id]


def test_query_always_has_label():
    assert build_query(D(2026, 3, 1)) == "label:investments after:2026/03/01"
    src = inspect.getsource(gmail)
    # every q= passed to the Gmail API comes from build_query
    assert re.findall(r"\bq=([a-z_]+)", src) == ["query"]


def test_fallback_query_is_senders_and_today_only():
    start = at_et(D(2026, 3, 2), 0)
    q = gmail.build_fallback_query(["a@news.test", "b@mail.example.test"], start)
    assert q == f"in:inbox from:(a@news.test OR b@mail.example.test) after:{int(start.timestamp())}"
    for bad in ([], ["a@news.test) OR (label:anything"], ["Name <a@news.test>"], ["nobody"]):
        with pytest.raises(gmail.SourceError):
            gmail.build_fallback_query(bad, start)


def test_inbox_fallback_finds_what_the_label_missed():
    day = D(2026, 3, 2)
    sent = at_et(day, 8, 5)
    labelled = _msg("m1", sent)
    missed = _msg("m2", sent, "Markets", "Axios Markets")
    account = _msg("m3", sent, "Your trade confirmation is available", "Broker")
    fake = FakeGmail([labelled], inbox=[labelled, missed, account])
    src = GmailNewsletters(fake, D(2026, 3, 1))
    src.senders = ["news@example.test"]
    payloads = list(src.fetch(None, SimClock(at_et(day, 8, 10))))
    assert [p.external_id for p in payloads] == ["msg:m1", "msg:m2"]  # m1 once
    assert src.fallback_hits == 1 and src.skipped_account_mail == 1
    assert fake.queries == [
        "label:investments after:2026/03/01",
        f"in:inbox from:(news@example.test) after:{int(at_et(day, 0).timestamp())}",
    ]


def test_no_fallback_without_known_senders_or_when_off():
    fake = FakeGmail([_msg("m1", at_et(D(2026, 3, 2), 8))])
    clock = SimClock(at_et(D(2026, 3, 2), 8, 10))
    list(GmailNewsletters(fake, D(2026, 3, 1)).fetch(None, clock))  # no senders known yet
    off = GmailNewsletters(fake, D(2026, 3, 1), fallback=False)
    off.senders = ["news@example.test"]
    list(off.fetch(None, clock))
    assert all(q.startswith("label:investments ") for q in fake.queries)


def test_clean_text_drops_noise_and_keeps_paragraphs():
    text = clean_text(HTML)
    assert "Power stocks" in text and "grid power shortage" in text and "chip demand" in text
    assert "track()" not in text and "color:red" not in text
    assert "\n\n" in text


def test_html_preferred_plain_fallback():
    m = _msg("a", at_et(D(2026, 3, 2), 8, 15))
    assert "Power stocks" in message_html(m)
    m["payload"]["parts"] = [m["payload"]["parts"][0]]
    assert "plain version" in clean_text(message_html(m))


@pytest.mark.db
def test_ingest_newsletters(migrated_dsn):
    sent = at_et(D(2026, 3, 2), 8, 15)
    fake = FakeGmail(
        [_msg("m1", sent), _msg("m2", sent + dt.timedelta(minutes=5), "Markets", "Axios Markets")]
    )
    with psycopg.connect(migrated_dsn) as conn:
        conn.execute("TRUNCATE text.documents CASCADE")
        conn.execute("DELETE FROM agent.job_runs WHERE job_name = 'source:gmail'")
        conn.execute("ALTER TABLE raw.documents DISABLE TRIGGER documents_immutable")
        conn.execute("DELETE FROM raw.documents WHERE source = 'gmail'")
        conn.execute("ALTER TABLE raw.documents ENABLE TRIGGER documents_immutable")
        conn.commit()
        ctx = JobContext(conn, SimClock(at_et(D(2026, 3, 2), 8, 40)), "simulated")
        from agent.inbox.sources import ingest, last_watermark

        assert ingest(GmailNewsletters(fake, D(2026, 3, 1)), ctx).status == "success"
        assert fake.queries == ["label:investments after:2026/03/01"]  # no senders known yet
        rows = conn.execute(
            "SELECT source, title, available_at, trust_tier FROM text.documents ORDER BY 3"
        ).fetchall()
        assert rows[0] == ("gmail:24/7 Wall St", "Morning brief", sent.astimezone(ET), 3)
        assert rows[1][0] == "gmail:Axios Markets"
        wm = last_watermark(conn, "source:gmail")
        fake.messages["m1"]["labelIds"] = ["Label_1"]  # read since: Gmail dropped UNREAD
        fake.inbox = ["m3"]  # today's issue the label filter missed
        fake.messages["m3"] = _msg("m3", sent + dt.timedelta(minutes=9), "Late", "24/7 Wall St")
        src = GmailNewsletters(fake, D(2026, 3, 1))
        ingest(src, ctx)
        assert fake.queries[1] == "label:investments after:2026/03/01"  # since-1 day, floor
        assert fake.queries[2].startswith("in:inbox from:(news@example.test) after:")
        assert wm.startswith("2026-03-02T08:20")
        assert src.fallback_hits == 1
        # m1/m2 not stored again (changed labelIds), m3 added from the inbox
        assert conn.execute("SELECT count(*) FROM text.documents").fetchone()[0] == 3


@pytest.mark.parametrize(
    "subject",
    [
        "Your trade confirmation is available",
        "New account statements and disclosures available",
        "Your monthly statement is ready",
        "Your 2026 Form 1099 is available",
        "Deposit received",
        "Security alert: new sign-in",
        "Your order was filled",
    ],
)
def test_account_mail_is_recognised(subject):
    assert gmail.is_account_mail(subject)


@pytest.mark.parametrize(
    "subject",
    [
        "Morning brief",
        "3 Dividend Stocks to Buy in December",
        "Nvidia earnings: what the statement from the Fed means for chips",
        "Why this utility raised its dividend",
        "Markets: the trade war's next phase",
    ],
)
def test_newsletters_are_not_account_mail(subject):
    assert not gmail.is_account_mail(subject)


def test_account_mail_is_skipped_before_the_raw_store():
    sent = at_et(D(2026, 3, 2), 8, 15)
    fake = FakeGmail(
        [_msg("m1", sent), _msg("m2", sent, "Your trade confirmation is available", "Broker")]
    )
    src = GmailNewsletters(fake, D(2026, 3, 1))
    payloads = list(src.fetch(None, SimClock(at_et(D(2026, 3, 2), 8, 40))))
    assert [p.external_id for p in payloads] == ["msg:m1"]
    assert src.skipped_account_mail == 1


def test_an_outlets_newsletters_share_one_source():
    from agent.inbox.outlets import is_crypto, outlet_for
    from agent.inbox.sources.gmail import sender_name, source_name

    def msg(sender):
        return {"payload": {"headers": [{"name": "From", "value": sender}]}}

    advisors = msg("Crypto for Advisors <newsletters@coindesk.com>")
    assert source_name(advisors) == "CoinDesk"  # one outlet, whatever the newsletter's name
    assert sender_name(advisors) == "Crypto for Advisors"  # the chunk header keeps it
    assert source_name(msg("CoinDesk <news@email.coindesk.com>")) == "CoinDesk"
    assert source_name(msg("Axios Markets <markets@axios.com>")) == "Axios Markets"
    assert outlet_for("x@notcoindesk.com") is None
    assert is_crypto("newsletter", "gmail:CoinDesk")
    assert is_crypto("crypto_news", "finnhub:Cointelegraph")
    assert not is_crypto("newsletter", "gmail:Axios Markets")
    assert not is_crypto("market_news", "finnhub:CoinDesk")  # the general feed stays general
