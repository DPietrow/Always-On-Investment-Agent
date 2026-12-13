"""Newsletters from the owner's Gmail (P1.7), read-only, label ``investments`` only.

Every query this module builds starts with ``label:investments`` (enforced by
:func:`build_query` and a test). Messages are stored as fetched; bodies are never logged.
A newsletter becomes visible at Gmail's ``internalDate`` (when it was received).
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import re
from collections.abc import Iterator
from email.utils import parseaddr
from typing import Protocol

import psycopg
import structlog
from bs4 import BeautifulSoup

from agent.clock import Clock, at_et
from agent.inbox.http import SourceError
from agent.inbox.sources import Payload
from agent.inbox.sources.timing import from_unix

LABEL = "investments"
SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",  # newsletters (label:investments)
    "https://www.googleapis.com/auth/gmail.send",  # owner notifications (PR ready for review)
]
# Account mail (trade confirmations, statements, tax forms, transfers, security notices) is
# personal data, not research: it is skipped at fetch, so it never reaches the raw store, even
# if the owner's Gmail filter files it under the label (H15, 2026-12-06).
ACCOUNT_MAIL = re.compile(
    r"trade confirmation|confirmation of (your )?trade|order (has been |was )?(executed|filled)"
    r"|your (order|trade|transaction)s?\b|statements? (is |are )?(now )?(ready|available)"
    r"|\b(?:(?:account|brokerage|monthly|quarterly|annual)\s|e-?)statement"
    r"|tax (form|document)s?|\b1099\b|\b5498\b"
    r"|(deposit|withdrawal|transfer|contribution|distribution)s? (received|confirmation|complete"
    r"|completed|processed|scheduled)"
    r"|dividend (paid|received|was paid)|security alert|verify your|verification code"
    r"|sign-?in (attempt|alert)|password (reset|change)|login alert|new device",
    re.IGNORECASE,
)
TOKEN_SECRET = "gmail-token"  # noqa: S105 - Credential Manager entry name, not a secret
log = structlog.get_logger()


def is_account_mail(subject: str) -> bool:
    return bool(ACCOUNT_MAIL.search(subject or ""))


def build_query(after: dt.date) -> str:
    # Gmail's after: is a date; dedupe absorbs the overlap.
    return f"label:{LABEL} after:{after:%Y/%m/%d}"


ADDRESS = re.compile(r"^[a-z0-9._%+-]+@[a-z0-9-]+(\.[a-z0-9-]+)+$")


def build_fallback_query(senders: list[str], day_start: dt.datetime) -> str:
    """Inbox fallback for when the owner's label filter misses: only the newsletters' own
    sender addresses, only mail since the start of the ingestion day (epoch seconds, so the
    bound is exact in ET; Gmail reads a bare date in Pacific time)."""
    if not senders or not all(ADDRESS.match(s) for s in senders):
        raise SourceError("gmail: fallback needs plain sender addresses")
    return f"in:inbox from:({' OR '.join(senders)}) after:{int(day_start.timestamp())}"


def known_senders(conn: psycopg.Connection) -> list[str]:
    """Sender addresses of newsletters already ingested via the label (the 'sources')."""
    rows = conn.execute(
        "SELECT DISTINCT h->>'value' FROM raw.documents r,"
        " jsonb_array_elements(r.payload->'payload'->'headers') h"
        " WHERE r.source = 'gmail' AND lower(h->>'name') = 'from'"
    ).fetchall()
    found = {parseaddr(v or "")[1].strip().lower() for (v,) in rows}
    return sorted(a for a in found if ADDRESS.match(a))


class GmailClient(Protocol):
    def list_ids(self, query: str) -> list[str]: ...

    def get(self, message_id: str) -> dict: ...


def _b64(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")


def message_html(msg: dict) -> str:
    """The best text body of a Gmail API message: text/html preferred, else text/plain."""
    html, plain = [], []

    def walk(part: dict) -> None:
        mime = part.get("mimeType", "")
        data = (part.get("body") or {}).get("data")
        if data and mime == "text/html":
            html.append(_b64(data))
        elif data and mime == "text/plain":
            plain.append(_b64(data))
        for p in part.get("parts") or []:
            walk(p)

    walk(msg.get("payload") or {})
    if html:
        return "\n".join(html)
    return "\n".join(f"<p>{p}</p>" for p in plain)


def clean_text(html: str) -> str:
    """HTML -> readable text with paragraph breaks; scripts, styles and images dropped."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "head", "img", "svg", "noscript"]):
        tag.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    blocks = [
        b.get_text(" ", strip=True)
        for b in soup.find_all(["p", "h1", "h2", "h3", "h4", "li", "td", "div"])
        if not b.find(["p", "div", "td"])
    ]
    text = "\n\n".join(b for b in blocks if b)
    if not text.strip():
        text = soup.get_text("\n", strip=True)
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t\xa0]+", " ", text)).strip()


def header(msg: dict, name: str) -> str:
    for h in (msg.get("payload") or {}).get("headers") or []:
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def sender_name(msg: dict) -> str:
    name, addr = parseaddr(header(msg, "From"))
    return name or addr or "unknown"


def source_name(msg: dict) -> str:
    """The document's source: the sender's outlet when its domain names one (all of CoinDesk's
    newsletters are one outlet), else the sender's display name."""
    from agent.inbox.outlets import outlet_for

    return outlet_for(parseaddr(header(msg, "From"))[1]) or sender_name(msg)


class GmailNewsletters:
    name = "gmail"

    def __init__(self, client: GmailClient, start: dt.date, fallback: bool = True) -> None:
        self.client, self.start, self.fallback = client, start, fallback
        self.skipped_account_mail = 0
        self.fallback_hits = 0  # today's newsletters the label missed (found in the inbox)
        self.senders: list[str] = []
        self.stored_ids: set[str] = set()

    def bind(self, conn: psycopg.Connection) -> None:
        """Before fetching: message ids already stored (Gmail's labelIds change, e.g. UNREAD,
        so the raw content hash alone doesn't dedupe a re-fetched message) and the known
        newsletter senders for the inbox fallback."""
        self.stored_ids = {
            r[0]
            for r in conn.execute(
                "SELECT external_id FROM raw.documents WHERE source = 'gmail'"
                " AND external_id IS NOT NULL"
            )
        }
        if self.fallback:
            self.senders = known_senders(conn)

    def _queries(self, since: str | None, clock: Clock) -> list[tuple[str, str]]:
        after = self.start
        if since:
            after = max(self.start, dt.date.fromisoformat(since[:10]) - dt.timedelta(days=1))
        query = build_query(after)
        if not query.startswith(f"label:{LABEL} "):
            raise SourceError("gmail: refusing a query without the investments label")
        out = [("label", query)]
        if self.fallback and self.senders:
            day_start = at_et(clock.today(), 0)  # the ingestion day only, never older mail
            out.append(("inbox", build_fallback_query(self.senders, day_start)))
        return out

    def fetch(self, since: str | None, clock: Clock) -> Iterator[Payload]:
        fetched_at = clock.now()
        seen: set[str] = set()
        for kind, query in self._queries(since, clock):
            for mid in self.client.list_ids(query):
                if mid in seen:
                    continue
                seen.add(mid)
                if f"msg:{mid}" in self.stored_ids:
                    continue
                payload = self._payload(mid, fetched_at)
                if payload is None:
                    continue
                if kind == "inbox":
                    self.fallback_hits += 1
                yield payload
        if self.fallback_hits:
            log.warning("gmail.label_missed", count=self.fallback_hits)  # count only

    def _payload(self, mid: str, fetched_at: dt.datetime) -> Payload | None:
        msg = self.client.get(mid)
        if "internalDate" not in msg or "payload" not in msg:
            raise SourceError("gmail: message has unexpected shape")
        if is_account_mail(header(msg, "Subject")):
            self.skipped_account_mail += 1  # count only: never log personal mail
            return None
        received = from_unix(int(msg["internalDate"]) / 1000)
        return Payload(
            self.name,
            f"msg:{msg['id']}",
            received,
            msg,
            watermark=received.isoformat(),
            meta={"fetched_at": fetched_at.isoformat()},
        )

    def normalize(self, conn: psycopg.Connection, raw_id: int, payload: Payload) -> None:
        msg = payload.body
        fetched_at = dt.datetime.fromisoformat(payload.meta["fetched_at"])
        conn.execute(
            "INSERT INTO text.documents (raw_id, source, doc_type, published_at, available_at,"
            " known_at, title, trust_tier) VALUES (%s, %s, 'newsletter', %s, %s, %s, %s, 3)",
            (
                raw_id,
                f"gmail:{source_name(msg)}",
                payload.available_at,
                payload.available_at,
                max(fetched_at, payload.available_at),
                header(msg, "Subject") or "(no subject)",
            ),
        )


# ---------------------------------------------------------------- real Gmail API (network)


def load_credentials():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    from agent.secrets import get_secret, set_secret

    info = json.loads(get_secret(TOKEN_SECRET))
    creds = Credentials.from_authorized_user_info(info, SCOPES)
    if not creds.valid and creds.refresh_token:
        creds.refresh(Request())
        set_secret(TOKEN_SECRET, creds.to_json())
    return creds


class ApiGmailClient:
    def __init__(self, creds=None) -> None:
        from googleapiclient.discovery import build

        self._svc = build(
            "gmail", "v1", credentials=creds or load_credentials(), cache_discovery=False
        )

    def list_ids(self, query: str) -> list[str]:
        ids, token = [], None
        while True:
            resp = (
                self._svc.users()
                .messages()
                .list(userId="me", q=query, pageToken=token, maxResults=100)
                .execute()
            )
            ids.extend(m["id"] for m in resp.get("messages", []))
            token = resp.get("nextPageToken")
            if not token:
                return ids

    def get(self, message_id: str) -> dict:
        return self._svc.users().messages().get(userId="me", id=message_id, format="full").execute()


def authorize(client_secrets_path: str) -> None:
    """One-time desktop consent flow (``agent auth gmail``); stores the token securely."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    from agent.secrets import set_secret

    flow = InstalledAppFlow.from_client_secrets_file(client_secrets_path, SCOPES)
    creds = flow.run_local_server(port=0, open_browser=True)
    set_secret(TOKEN_SECRET, creds.to_json())
