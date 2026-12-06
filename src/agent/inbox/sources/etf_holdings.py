"""Discovery universe source: the largest holdings of each tracked sector ETF, from the fund's
latest SEC N-PORT filing (via edgartools; same SEC identity and pacing as the EDGAR source).

One payload per (ETF, reporting period); a new quarterly filing is a new payload, so the
universe changes only when a filing appears. ``available_at`` is the filing date's 18:00 ET
(filings are public by then), which keeps simulations point-in-time.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass

import psycopg

from agent.clock import Clock, at_et
from agent.inbox.http import SourceError
from agent.inbox.sources import Payload

TICKER = re.compile(r"^[A-Z]{1,5}(\.[A-Z])?$")


@dataclass(frozen=True)
class Holdings:
    reporting_period: dt.date
    filed: dt.date
    rows: list[tuple[str, float]]  # (ticker, weight %) sorted by weight, largest first


Loader = Callable[[str], Holdings]


def edgar_loader(user_agent: str) -> Loader:
    def load(etf: str) -> Holdings:
        from edgar import Fund, set_identity

        set_identity(user_agent)
        rep = Fund(etf).get_latest_report()
        df = rep.investment_data()
        out = []
        for ticker, pct, cat in zip(
            df["ticker"], df["pct_value"], df["asset_category"], strict=True
        ):
            t = str(ticker).strip().upper() if isinstance(ticker, str) else ""
            if TICKER.match(t) and str(cat).upper() in ("EC", "EP", "NAN", "NONE", ""):
                out.append((t, float(pct)))
        out.sort(key=lambda r: -r[1])
        period = rep.reporting_period
        period = period if isinstance(period, dt.date) else dt.date.fromisoformat(str(period))
        filed = rep.filing.filing_date
        filed = filed if isinstance(filed, dt.date) else dt.date.fromisoformat(str(filed))
        return Holdings(period, filed, out)

    return load


def canonical_ticker(ticker: str, known: set[str]) -> str:
    """Fund filings spell share classes without a separator (BRKB) or with a dot (BRK.B); SEC
    and Tiingo use a hyphen (BRK-B). Use the SEC spelling when it exists, else keep the input."""
    t = ticker.strip().upper()
    if t in known or not known:
        return t
    candidates = [t.replace(".", "-"), t.replace("/", "-")]
    if len(t) >= 3 and t[-1] in "ABCDK" and t[:-1].isalpha():
        candidates.append(f"{t[:-1]}-{t[-1]}")
    return next((c for c in candidates if c in known), t)


class EtfHoldings:
    name = "etf-holdings"

    def __init__(self, etfs: list[str], top_n: int, loader: Loader) -> None:
        self.etfs, self.top_n, self.loader = list(etfs), top_n, loader

    def fetch(self, since: str | None, clock: Clock) -> Iterator[Payload]:
        failed = []
        for etf in self.etfs:
            try:
                h = self.loader(etf)
            except Exception as e:
                failed.append(f"{etf}: {type(e).__name__}")
                continue
            rows = [{"ticker": t, "weight": w} for t, w in h.rows[: self.top_n]]
            if not rows:
                continue
            yield Payload(
                self.name,
                f"{etf}:{h.reporting_period}",
                at_et(h.filed, 18),
                {"etf": etf, "reporting_period": h.reporting_period.isoformat(), "rows": rows},
                watermark=clock.today().isoformat(),
            )
        if failed and len(failed) == len(self.etfs):
            raise SourceError("etf-holdings: every fund failed: " + "; ".join(failed))

    def normalize(self, conn: psycopg.Connection, raw_id: int, payload: Payload) -> None:
        b = payload.body
        known = {t for (t,) in conn.execute("SELECT ticker FROM core.securities")}
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO core.universe_members (etf, ticker, weight, rank, reporting_period,"
                " available_at) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                [
                    (
                        b["etf"],
                        canonical_ticker(r["ticker"], known),
                        r["weight"],
                        i + 1,
                        b["reporting_period"],
                        payload.available_at,
                    )
                    for i, r in enumerate(b["rows"])
                ],
            )
