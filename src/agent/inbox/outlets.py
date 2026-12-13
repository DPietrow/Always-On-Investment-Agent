"""Newsletter outlets (owner request 2026-12-12).

An outlet that mails several newsletters under different display names ("Crypto for
Advisors", "Crypto Long & Short", ...) is one source: its sender domain names it, so the market
stories count it as one outlet. Crypto outlets also share the crypto feed's story limit
(``packet.MAX_CRYPTO_STORIES``). Ingestion reads the sender address; the report's role cannot
read raw mail, so the outlet travels in ``text.documents.source`` ("gmail:<outlet>").
"""

from __future__ import annotations

OUTLET_DOMAINS = {"coindesk.com": "CoinDesk"}
CRYPTO_OUTLETS = frozenset({"CoinDesk"})
CRYPTO_NEWSLETTER_SOURCES = frozenset(f"gmail:{o}" for o in CRYPTO_OUTLETS)


def outlet_for(address: str) -> str | None:
    """The outlet a sender address belongs to (its domain or a subdomain), else None."""
    domain = address.rpartition("@")[2].strip().lower()
    for d, outlet in OUTLET_DOMAINS.items():
        if domain == d or domain.endswith("." + d):
            return outlet
    return None


def is_crypto(doc_type: str, source: str) -> bool:
    """Crypto news: the Finnhub crypto feed or a crypto outlet's newsletter."""
    return doc_type == "crypto_news" or (
        doc_type == "newsletter" and source in CRYPTO_NEWSLETTER_SOURCES
    )
