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
    def __init__(self, messages):
        self.messages = {m["id"]: m for m in messages}
        self.queries = []

    def list_ids(self, query):
        self.queries.append(query)
        return list(self.messages)

    def get(self, message_id):
        return self.messages[message_id]


def test_query_always_has_label():
    assert build_query(D(2026, 3, 1)) == "label:investments after:2026/03/01"
    src = inspect.getsource(gmail)
    # every q= passed to the Gmail API comes from build_query
    assert re.findall(r"\bq=([a-z_]+)", src) == ["query"]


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
        assert fake.queries == ["label:investments after:2026/03/01"]
        rows = conn.execute(
            "SELECT source, title, available_at, trust_tier FROM text.documents ORDER BY 3"
        ).fetchall()
        assert rows[0] == ("gmail:24/7 Wall St", "Morning brief", sent.astimezone(ET), 3)
        assert rows[1][0] == "gmail:Axios Markets"
        wm = last_watermark(conn, "source:gmail")
        ingest(GmailNewsletters(fake, D(2026, 3, 1)), ctx)
        assert fake.queries[-1] == "label:investments after:2026/03/01"  # since-1 day, floor
        assert wm.startswith("2026-03-02T08:20")
        assert conn.execute("SELECT count(*) FROM text.documents").fetchone()[0] == 2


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
