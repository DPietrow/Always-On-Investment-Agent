"""SEC EDGAR (P1.4): company list, filings, 8-K items, Form 4 insider trades, XBRL facts and
10-K/10-Q sections. Declared User-Agent; at most 5 requests/second (half the SEC limit).

Point in time: a filing's facts are visible from its **acceptance time**. SEC's
``acceptanceDateTime`` carries a 'Z' suffix but its clock digits are read as US/Eastern, which
can only make a filing visible later than reality, never earlier.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Iterator, Sequence

import defusedxml.ElementTree as ET
import psycopg
import structlog
from psycopg.types.json import Jsonb

from agent.clock import ET as EASTERN
from agent.clock import Clock, at_et
from agent.inbox.http import HttpClient, SourceError
from agent.inbox.sources import Payload
from agent.inbox.sources.timing import end_of_day, parse_date

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}"
RATE = (5, 1.0)
FORMS = {"10-K", "10-Q", "8-K", "4"}
SECTIONS = {"10-K": ("Item 1A", "Item 7"), "10-Q": ("Item 2", "Item 1A")}
FACT_CONCEPTS = (
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "GrossProfit",
    "OperatingIncomeLoss",
    "NetIncomeLoss",
    "EarningsPerShareDiluted",
    "NetCashProvidedByUsedInOperatingActivities",
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "ResearchAndDevelopmentExpense",
    "LongTermDebt",
    "StockholdersEquity",
)
REFETCH = dt.timedelta(days=3)
# A ticker with no stored 10-K/10-Q (new to the discovery universe, or fetched on demand) gets
# its reports from this far back: the latest 10-K and the 10-Qs since. Only the report forms:
# Form 4 and 8-K history isn't worth hundreds of requests per name.
CATCH_UP = dt.timedelta(days=400)
REPORT_FORMS = frozenset(SECTIONS)
log = structlog.get_logger()

SectionsFetcher = Callable[[int, str, str], dict[str, str]]


def acceptance_time(text: str) -> dt.datetime:
    """'2026-10-30T16:31:12.000Z' -> 16:31:12 US/Eastern (see module docstring)."""
    naive = dt.datetime.fromisoformat(text.replace("Z", "").split(".")[0])
    return naive.replace(tzinfo=EASTERN)


def edgartools_sections(user_agent: str) -> SectionsFetcher:
    """Real section extraction via edgartools (network)."""

    def fetch(cik: int, accession: str, form: str) -> dict[str, str]:
        from edgar import Filing, set_identity

        set_identity(user_agent)
        filing = Filing(company="", cik=cik, form=form, filing_date="", accession_no=accession)
        report = filing.obj()
        out = {}
        for item in SECTIONS.get(form, ()):
            try:
                text = report[item]
            except Exception:
                text = None
            if text and str(text).strip():
                out[item] = str(text).strip()
        return out

    return fetch


class SecTickers:
    """company_tickers.json -> core.securities (ticker, CIK, company name)."""

    name = "sec-tickers"

    def __init__(self, http: HttpClient) -> None:
        self.http = http

    def fetch(self, since: str | None, clock: Clock) -> Iterator[Payload]:
        data = self.http.get_json(TICKERS_URL)
        if not isinstance(data, dict) or not data:
            raise SourceError("sec-tickers: unexpected response shape")
        rows = sorted(
            (
                {"ticker": v["ticker"].upper(), "cik": int(v["cik_str"]), "name": v["title"]}
                for v in data.values()
            ),
            key=lambda r: r["ticker"],
        )
        yield Payload(
            self.name,
            "company_tickers",
            clock.now(),
            {"rows": rows},
            watermark=clock.today().isoformat(),
        )

    def normalize(self, conn: psycopg.Connection, raw_id: int, payload: Payload) -> None:
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO core.securities (ticker, cik, name, available_at)"
                " VALUES (%s, %s, %s, %s)"
                " ON CONFLICT (ticker) DO UPDATE SET cik = EXCLUDED.cik, name = EXCLUDED.name"
                " WHERE (core.securities.cik, core.securities.name)"
                " IS DISTINCT FROM (EXCLUDED.cik, EXCLUDED.name)",
                [
                    (r["ticker"], r["cik"], r["name"], payload.available_at)
                    for r in payload.body["rows"]
                ],
            )


class EdgarFilings:
    name = "edgar"

    def __init__(
        self,
        tickers: Sequence[str],
        http: HttpClient,
        start: dt.date,
        end: dt.date | None = None,
        sections: SectionsFetcher | None = None,
        forms: frozenset[str] | None = None,
        expand: bool | None = None,
    ) -> None:
        """``forms``: limit to these forms (default all of FORMS). ``expand``: add the
        discovery universe (default: live runs, i.e. no explicit ``end``)."""
        self.tickers, self.http, self.start, self.end = list(tickers), http, start, end
        self.sections = sections
        self.forms = FORMS if forms is None else frozenset(forms) & FORMS
        self.expand = end is None if expand is None else expand
        self._ciks: dict[str, int] = {}
        self._with_reports: set[str] = set()
        self._stored: set[str] = set()
        self.skipped: list[str] = []

    def bind(self, conn: psycopg.Connection) -> None:
        if self.expand:  # live runs add the discovery universe; backfills are exact
            from agent.inbox.discovery import expand

            self.tickers = expand(conn, self.tickers)
        self._ciks = dict(
            conn.execute(
                "SELECT ticker, cik FROM core.securities WHERE ticker = ANY(%s)", (self.tickers,)
            )
        )
        stored = conn.execute(
            "SELECT external_id, payload->>'kind', payload->'filing'->>'ticker'"
            " FROM raw.documents WHERE source = %s AND payload->>'kind' IN ('report', 'form4')",
            (self.name,),
        ).fetchall()
        # filings already stored aren't downloaded again (sections and Form 4 XML are the slow,
        # request-heavy part: an on-demand fetch of a known company takes seconds, not a minute)
        self._stored = {ext for ext, _, _ in stored}
        self._with_reports = {t for _, kind, t in stored if kind == "report"}

    def fetch(self, since: str | None, clock: Clock) -> Iterator[Payload]:
        end = self.end or clock.today()
        incremental = since and self.end is None  # an explicit window (backfill) is exact
        begin = max(self.start, parse_date(since) - REFETCH) if incremental else self.start
        for t in self.tickers:
            cik = self._ciks.get(t)
            if cik is None:
                self.skipped.append(t)
                continue
            subs = self.http.get_json(SUBMISSIONS_URL.format(cik=cik))
            recent = (subs.get("filings") or {}).get("recent") if isinstance(subs, dict) else None
            if not recent or "accessionNumber" not in recent:
                raise SourceError(f"edgar: submissions for {t} have unexpected shape")
            if subs.get("sic"):
                # Static reference data: treated as known from the start of the window.
                yield Payload(
                    self.name,
                    f"profile:{t}",
                    at_et(self.start, 0),
                    {
                        "kind": "profile",
                        "ticker": t,
                        "sic": int(subs["sic"]),
                        "sic_description": subs.get("sicDescription"),
                    },
                    watermark=end.isoformat(),
                )
            # no reports stored for this ticker yet: reach back for its latest 10-K/10-Qs
            catch_up = (
                max(self.start, end - CATCH_UP)
                if incremental and t not in self._with_reports
                else None
            )
            accepted: dict[str, dt.datetime] = {}
            for i, acc in enumerate(recent["accessionNumber"]):
                form = recent["form"][i]
                filed = parse_date(recent["filingDate"][i])
                when = acceptance_time(recent["acceptanceDateTime"][i])
                accepted[acc] = when
                if form not in self.forms or filed > end:
                    continue
                in_window = filed >= begin or (
                    catch_up is not None and form in REPORT_FORMS and filed >= catch_up
                )
                if not in_window:
                    continue
                filing = {
                    "ticker": t,
                    "cik": cik,
                    "accession": acc,
                    "form": form,
                    "filed": filed.isoformat(),
                    "report_date": recent["reportDate"][i],
                    "items": recent.get("items", [""] * (i + 1))[i],
                    "primary_document": recent["primaryDocument"][i],
                }
                yield from self._filing_payloads(filing, when, end)
            yield from self._facts(t, cik, accepted, end)

    def _filing_payloads(self, f: dict, when: dt.datetime, end: dt.date) -> Iterator[Payload]:
        ext = f"{f['form']}:{f['accession']}"
        if ext in self._stored:
            return
        if f["form"] == "4":
            doc = f["primary_document"].split("/")[-1]
            xml = self.http.get(
                ARCHIVE_URL.format(cik=f["cik"], acc=f["accession"].replace("-", ""), doc=doc)
            ).text
            yield Payload(
                self.name,
                ext,
                when,
                {"kind": "form4", "filing": f, "xml": xml},
                watermark=end.isoformat(),
            )
        elif f["form"] in SECTIONS:
            sections = self.sections(f["cik"], f["accession"], f["form"]) if self.sections else {}
            yield Payload(
                self.name,
                ext,
                when,
                {"kind": "report", "filing": f, "sections": sections},
                watermark=end.isoformat(),
            )
        else:  # 8-K
            yield Payload(
                self.name, ext, when, {"kind": "8-K", "filing": f}, watermark=end.isoformat()
            )

    def _facts(
        self, t: str, cik: int, accepted: dict[str, dt.datetime], end: dt.date
    ) -> Iterator[Payload]:
        try:
            data = self.http.get_json(FACTS_URL.format(cik=cik))
        except SourceError as e:
            if e.status == 404:  # no XBRL (funds, trusts)
                return
            raise
        gaap = (data.get("facts") or {}).get("us-gaap") or {}
        facts = []
        for concept in FACT_CONCEPTS:
            for unit, values in ((gaap.get(concept) or {}).get("units") or {}).items():
                for v in values:
                    if v.get("form") in ("10-K", "10-Q") and "end" in v and "filed" in v:
                        acc = v.get("accn")
                        when = accepted.get(acc) or end_of_day(parse_date(v["filed"]))
                        facts.append(
                            {
                                "metric": concept,
                                "unit": unit,
                                "end": v["end"],
                                "val": v["val"],
                                "accn": acc,
                                "filed_at": when.isoformat(),
                            }
                        )
        if facts:
            newest = max(dt.datetime.fromisoformat(f["filed_at"]) for f in facts)
            yield Payload(
                self.name,
                f"facts:{t}",
                newest,
                {"kind": "facts", "ticker": t, "facts": facts},
                watermark=end.isoformat(),
            )

    # ---------------------------------------------------------------------------------------

    def normalize(self, conn: psycopg.Connection, raw_id: int, payload: Payload) -> None:
        kind = payload.body["kind"]
        if kind == "facts":
            self._norm_facts(conn, raw_id, payload)
            return
        if kind == "profile":
            from agent.inbox.sectors import sector_etf

            b = payload.body
            conn.execute(
                "INSERT INTO core.company_profile (ticker, sic, sic_description, sector_etf,"
                " available_at) VALUES (%s, %s, %s, %s, %s) ON CONFLICT (ticker) DO UPDATE"
                " SET sic = EXCLUDED.sic, sic_description = EXCLUDED.sic_description,"
                " sector_etf = EXCLUDED.sector_etf",
                (
                    b["ticker"],
                    b["sic"],
                    b["sic_description"],
                    sector_etf(b["sic"]),
                    payload.available_at,
                ),
            )
            return
        f = payload.body["filing"]
        when = payload.available_at
        if kind == "8-K":
            conn.execute(
                "INSERT INTO core.events (ticker, event_type, event_date, known_at, payload,"
                " dedupe_key, available_at) VALUES (%s, '8-K', %s, %s, %s, %s, %s)"
                " ON CONFLICT (dedupe_key) DO NOTHING",
                (
                    f["ticker"],
                    parse_date(f["filed"]),
                    when,
                    Jsonb({"items": f["items"], "accession": f["accession"]}),
                    f"8-K:{f['accession']}",
                    when,
                ),
            )
        elif kind == "form4":
            self._norm_form4(conn, raw_id, payload)
        elif kind == "report":
            for item, text in payload.body["sections"].items():
                doc_id = conn.execute(
                    "INSERT INTO text.documents (raw_id, source, doc_type, published_at,"
                    " available_at, known_at, title, trust_tier)"
                    " VALUES (%s, 'edgar', %s, %s, %s, %s, %s, 0) RETURNING doc_id",
                    (
                        raw_id,
                        f["form"],
                        when,
                        when,
                        when,
                        f"{f['ticker']} | {f['form']} {f['report_date']} | {item}",
                    ),
                ).fetchone()[0]
                conn.execute(
                    "INSERT INTO text.doc_tickers (doc_id, ticker, relevance) VALUES (%s,%s,1.0)",
                    (doc_id, f["ticker"]),
                )
                _ = text  # section text stays in the raw payload; P1.9 chunks it

    def _norm_facts(self, conn, raw_id, payload) -> None:
        t = payload.body["ticker"]
        rows = [
            (
                t,
                parse_date(x["end"]),
                x["metric"],
                x["val"],
                x["unit"],
                dt.datetime.fromisoformat(x["filed_at"]),
                raw_id,
                dt.datetime.fromisoformat(x["filed_at"]),
            )
            for x in payload.body["facts"]
        ]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO core.fundamentals (ticker, period_end, metric, value, unit, filed_at,"
                " raw_id, available_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT DO NOTHING",
                rows,
            )

    def _norm_form4(self, conn, raw_id, payload) -> None:
        f = payload.body["filing"]
        for i, tx in enumerate(parse_form4(payload.body["xml"])):
            conn.execute(
                "INSERT INTO core.insider_txns (ticker, insider, role, txn_date, code, shares,"
                " price, filed_at, raw_id, dedupe_key, available_at)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (dedupe_key) DO NOTHING",
                (
                    f["ticker"],
                    tx["insider"],
                    tx["role"],
                    tx["date"],
                    tx["code"],
                    tx["shares"],
                    tx["price"],
                    payload.available_at,
                    raw_id,
                    f"{f['accession']}:{i}",
                    payload.available_at,
                ),
            )


def _text(node, path: str) -> str | None:
    el = node.find(path)
    return el.text.strip() if el is not None and el.text else None


def parse_form4(xml: str) -> list[dict]:
    """Non-derivative transactions from a Form 4 XML. Shares are signed (disposals negative)."""
    root = ET.fromstring(xml.encode("utf-8"))
    owner = root.find("reportingOwner")
    name = _text(owner, "reportingOwnerId/rptOwnerName") if owner is not None else None
    rel = owner.find("reportingOwnerRelationship") if owner is not None else None
    role_parts = []
    if rel is not None:
        if _text(rel, "isDirector") in ("1", "true"):
            role_parts.append("director")
        if _text(rel, "isOfficer") in ("1", "true"):
            role_parts.append(_text(rel, "officerTitle") or "officer")
        if _text(rel, "isTenPercentOwner") in ("1", "true"):
            role_parts.append("10% owner")
    out = []
    for tx in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        shares = _text(tx, "transactionAmounts/transactionShares/value")
        price = _text(tx, "transactionAmounts/transactionPricePerShare/value")
        ad = _text(tx, "transactionAmounts/transactionAcquiredDisposedCode/value")
        qty = float(shares) if shares else None
        if qty is not None and ad == "D":
            qty = -qty
        out.append(
            {
                "insider": name or "unknown",
                "role": ", ".join(role_parts) or None,
                "date": parse_date(_text(tx, "transactionDate/value") or "1900-01-01"),
                "code": _text(tx, "transactionCoding/transactionCode") or "?",
                "shares": qty,
                "price": float(price) if price else None,
            }
        )
    return out
