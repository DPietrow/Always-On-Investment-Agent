"""P1.4: EDGAR recorded-response tests (synthetic SEC-shaped fixtures)."""

import datetime as dt

import httpx
import psycopg
import pytest

from agent.clock import ET, SimClock, at_et
from agent.inbox.http import HttpClient
from agent.inbox.sources import ingest
from agent.inbox.sources.edgar import EdgarFilings, SecTickers, acceptance_time, parse_form4
from agent.jobs import JobContext

D = dt.date
UA = {"User-Agent": "Test Example test@example.com"}

FORM4 = """<?xml version="1.0"?>
<ownershipDocument>
  <reportingOwner>
    <reportingOwnerId><rptOwnerName>Doe Jane</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship><isDirector>0</isDirector><isOfficer>1</isOfficer>
      <officerTitle>CFO</officerTitle></reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-03-02</value></transactionDate>
      <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>1000</value></transactionShares>
        <transactionPricePerShare><value>50.25</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
    </nonDerivativeTransaction>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-03-03</value></transactionDate>
      <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>200</value></transactionShares>
        <transactionPricePerShare><value>51</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>"""

SUBMISSIONS = {
    "filings": {
        "recent": {
            "accessionNumber": [
                "0000000001-26-000003",
                "0000000001-26-000002",
                "0000000001-26-000001",
                "0000000001-25-000009",
            ],
            "filingDate": ["2026-03-04", "2026-03-02", "2026-02-20", "2025-11-01"],
            "reportDate": ["2026-03-02", "", "2025-12-31", "2025-09-30"],
            "acceptanceDateTime": [
                "2026-03-04T16:30:00.000Z",
                "2026-03-02T08:00:00.000Z",
                "2026-02-20T17:05:00.000Z",
                "2025-11-01T16:00:00.000Z",
            ],
            "form": ["4", "8-K", "10-K", "10-Q"],
            "primaryDocument": ["xslF345X05/form4.xml", "ex.htm", "exm-10k.htm", "exm-10q.htm"],
            "items": ["", "2.02,9.01", "", ""],
        }
    }
}

FACTS = {
    "facts": {
        "us-gaap": {
            "EarningsPerShareDiluted": {
                "units": {
                    "USD/shares": [
                        {
                            "end": "2025-12-31",
                            "val": 2.5,
                            "accn": "0000000001-26-000001",
                            "form": "10-K",
                            "filed": "2026-02-20",
                            "fy": 2025,
                            "fp": "FY",
                        },
                        {
                            "end": "2025-12-31",
                            "val": 2.5,
                            "accn": "0000000001-26-000001",
                            "form": "8-K",
                            "filed": "2026-02-20",
                        },  # not a 10-K/10-Q: ignored
                    ]
                }
            },
        }
    }
}


def test_acceptance_time_read_as_eastern():
    t = acceptance_time("2026-03-04T16:30:00.000Z")
    assert t == dt.datetime(2026, 3, 4, 16, 30, tzinfo=ET)


def test_parse_form4_signs_and_roles():
    txs = parse_form4(FORM4)
    assert [(t["code"], t["shares"], t["price"]) for t in txs] == [
        ("P", 1000.0, 50.25),
        ("S", -200.0, 51.0),
    ]
    assert txs[0]["insider"] == "Doe Jane" and txs[0]["role"] == "CFO"


def _handler(calls):
    def handler(request):
        calls.append(request.url.path)
        assert request.headers["User-Agent"] == UA["User-Agent"]
        p = request.url.path
        if p.endswith("company_tickers.json"):
            return httpx.Response(
                200,
                json={
                    "0": {"cik_str": 1, "ticker": "EXM", "title": "Example Corp"},
                    "1": {"cik_str": 2, "ticker": "OTHR", "title": "Other Inc"},
                },
            )
        if "submissions" in p:
            return httpx.Response(200, json=SUBMISSIONS)
        if "companyfacts" in p:
            return httpx.Response(200, json=FACTS)
        if p.endswith("form4.xml"):
            return httpx.Response(200, text=FORM4)
        return httpx.Response(404)

    return handler


@pytest.mark.db
def test_edgar_ingest(migrated_dsn):
    calls, section_calls = [], []

    def fake_sections(cik, accession, form):
        section_calls.append((cik, accession, form))
        return {"Item 1A": "Risks include supply constraints.", "Item 7": "Revenue grew."}

    with psycopg.connect(migrated_dsn) as conn:
        conn.execute(
            "TRUNCATE core.securities, core.events, core.insider_txns, "
            "core.fundamentals, text.documents CASCADE"
        )
        conn.execute(
            "DELETE FROM agent.job_runs WHERE job_name IN ('source:edgar', 'source:sec-tickers')"
        )
        conn.execute("ALTER TABLE raw.documents DISABLE TRIGGER documents_immutable")
        conn.execute("DELETE FROM raw.documents WHERE source IN ('edgar', 'sec-tickers')")
        conn.execute("ALTER TABLE raw.documents ENABLE TRIGGER documents_immutable")
        conn.commit()
        clock = SimClock(at_et(D(2026, 3, 5), 18))
        ctx = JobContext(conn, clock, "simulated")
        http = HttpClient(
            "edgar", headers=UA, transport=httpx.MockTransport(_handler(calls)), clock=clock
        )

        assert ingest(SecTickers(http), ctx).status == "success"
        assert conn.execute(
            "SELECT cik, name FROM core.securities WHERE ticker='EXM'"
        ).fetchone() == (1, "Example Corp")

        src = EdgarFilings(["EXM", "FUND"], http, D(2026, 1, 1), sections=fake_sections)
        assert ingest(src, ctx).status == "success"
        assert src.skipped == ["FUND"]  # no CIK: skipped, not fatal

        ev = conn.execute(
            "SELECT event_type, payload->>'items', available_at FROM core.events"
        ).fetchone()
        assert ev[0] == "8-K" and ev[1] == "2.02,9.01"
        assert ev[2] == dt.datetime(2026, 3, 2, 8, tzinfo=ET)

        txs = conn.execute(
            "SELECT code, shares, available_at FROM core.insider_txns ORDER BY txn_date"
        ).fetchall()
        assert [(c, float(s)) for c, s, _ in txs] == [("P", 1000.0), ("S", -200.0)]
        assert txs[0][2] == dt.datetime(2026, 3, 4, 16, 30, tzinfo=ET)

        # 10-K sections become documents visible at acceptance; the 2025 10-Q is out of range.
        docs = conn.execute(
            "SELECT doc_type, title, available_at FROM text.documents ORDER BY title"
        ).fetchall()
        assert [d[1] for d in docs] == [
            "EXM | 10-K 2025-12-31 | Item 1A",
            "EXM | 10-K 2025-12-31 | Item 7",
        ]
        assert section_calls == [(1, "0000000001-26-000001", "10-K")]

        # XBRL fact gets the filing's acceptance time, not just the filed date.
        fact = conn.execute("SELECT metric, value, available_at FROM core.fundamentals").fetchall()
        assert fact == [
            ("EarningsPerShareDiluted", 2.5, dt.datetime(2026, 2, 20, 17, 5, tzinfo=ET))
        ]
        assert all(
            "Archives" in c or "submissions" in c or "companyfacts" in c or "company_tickers" in c
            for c in calls
        )
