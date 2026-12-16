"""Verifier Layer 1 (P3.3): deterministic pass/fail checks (project plan 11.2).

1. citations   - every cite id resolves to an excerpt in this run's packet
2. numbers     - every number in the prose appears in the packet (within rounding tolerance;
                 ratios also match as percentages; filing tables "(in millions)" match at
                 full value). Years, small counts (<= 10) and numbers
                 glued to letters (FY26, Q3) are not checked.
3. tickers     - items are packet candidates; news tickers are candidates, events or benchmarks
4. picks       - each pick cites >= 2 independent source clusters, is within the beta/vol caps
                 in the packet, and states a real risk
5. constraints - no item uses a ticker the screen excluded (caps or owner constraints)
6. format      - rendered messages within Discord limits and a sane number of parts
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass

import psycopg
from psycopg.types.json import Jsonb

from agent.generate.packet import Packet
from agent.generate.report import DISCORD_LIMIT, Report, render

VERSION = "l1-v5"  # v2: scaled figures, period labels; v3: US$, "over N days", signal ratios
# v4: filing tables' unit notes ("(in millions)") scale the numbers that follow them
# v5: scale words in any case ("$561 Billion Backlog" in a headline) and trillions
MAX_PARTS = 6
NUMBER = re.compile(r"(?<![\w.])[-+]?\$?(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\s?(%|x|bp)?(?![\w])")
SCALED = re.compile(
    r"(?<![\w.])[-+]?((?:US|C|A)?\$)?(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\s?"
    r"((?i:trillion|million|billion|thousand|tn|mn|bn)|M|B|K|m|b|k)(?![A-Za-z])"
)
SCALE = {
    "thousand": 1e3,
    "k": 1e3,
    "million": 1e6,
    "mn": 1e6,
    "m": 1e6,
    "billion": 1e9,
    "bn": 1e9,
    "b": 1e9,
    "trillion": 1e12,
    "tn": 1e12,
}
UNIT_NOTE = re.compile(r"\bin (thousands|millions|billions)\b", re.I)
PERIOD_LABEL = re.compile(
    r"\b\d+-(?:day|week|month|quarter|year)s?\b"
    r"|\b(?:over|past|last|in|the)\s+(?:the\s+)?(?:last\s+|past\s+)?\d+\s+(?:trading\s+)?"
    r"(?:days?|weeks?|months?|quarters?|years?)\b",
    re.I,
)
EMPTY_RISK = {"", "n/a", "na", "none", "no risk", "-", "nothing", "tbd", "unknown"}


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    evidence: str = ""


def _numbers(text: str) -> list[float]:
    """Numbers stated in prose. Period labels ("60-day", "2-year") are not facts; scaled
    figures ("$89 million", "91.1M") count at full value."""
    text = PERIOD_LABEL.sub(" ", text)
    out = []
    spans = []
    for m in SCALED.finditer(text):
        unit = m[4]
        if unit in ("m", "b", "k") and not m[1]:
            continue  # lowercase m/b/k only right after a currency sign ("US$478.8b"), not "5m"
        whole = m[2].replace(",", "")
        out.append(float(whole + (m[3] or "")) * SCALE[unit.lower()])
        spans.append(m.span())
    for a, b in reversed(spans):
        text = text[:a] + " " + text[b:]
    for m in NUMBER.finditer(text):
        whole = m[1].replace(",", "")
        out.append(float(whole + (m[2] or "")))
    return out


def _table_numbers(text: str) -> list[float]:
    """Filing tables state their unit once ("(in millions)", "in thousands, except per
    share"); a report writes those figures at full value ("$11.1B" for 11,121). Numbers after
    a unit note also count at the stated scale, up to the next unit note."""
    notes = list(UNIT_NOTE.finditer(text))
    out = []
    for i, m in enumerate(notes):
        end = notes[i + 1].start() if i + 1 < len(notes) else None
        scale = SCALE[m[1].lower().rstrip("s")]
        out += [v * scale for v in _numbers(text[m.end() : end])]
    return out


ID_KEYS = {"chunk_id", "cluster_id", "doc_id", "item_id", "version", "cite", "packet_hash"}
RATIO_KEYS = {
    "vol",
    "value",  # signal values such as analyst_sentiment_change are ratios (-0.0185 = -1.85%)
    "weight_now",
    "weight_after",
    "tech_weight_after",
    "sub_industry_weight_after",
    "gain_vs_cost_basis",
    "cash_weight",
    "ret_20d",
    "ret_60d",
    "chg_1d",
    "chg_5d",
    "chg_20d",
    "vol_cap",
    "vol_preferred_max",
    "single_stock_cap",
    "tech_sector_cap",
    "sub_industry_cap",
}


def _packet_numbers(packet: Packet) -> list[float]:
    """Numbers the report may state: every number in the packet's text, plus structured
    values, plus x100 percentage forms for fields that are ratios (never for e.g. beta)."""
    values: list[float] = []

    def walk(node, key=None):
        if key in ID_KEYS:
            return  # ids are not facts: a report may not "cite" them as numbers
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, k)
        elif isinstance(node, list):
            for v in node:
                walk(v, key)
        elif isinstance(node, str):
            values.extend(_numbers(node))
            values.extend(_table_numbers(node))
        elif isinstance(node, (int, float)) and not isinstance(node, bool):
            values.append(float(node))
            if key in RATIO_KEYS:
                values.append(float(node) * 100)

    walk(packet.body)
    return values


def _matches(value: float, allowed: list[float]) -> bool:
    # Magnitudes are compared: prose carries direction in words ("fell 1.79%" for -0.0179).
    v = abs(value)
    return any(abs(v - abs(a)) <= max(0.06, abs(a) * 0.01) for a in allowed)


def _report_texts(report: Report) -> list[str]:
    texts = [b.text for b in report.macro] + [n.text for n in report.holdings_news]
    for i in report.items:
        texts += [i.thesis, i.main_risk, i.concentration_impact or ""] + [s.text for s in i.signals]
        # a buy-candidates run's deep-dive fields are checked like the rest of the prose
        texts += [
            t for t in (i.why_now, i.management, i.bear_case, i.change_view, i.not_picked) if t
        ]
    texts += [q.answer for q in report.open_questions]
    texts += [t for t in (report.feedback_line, report.pick_shortfall) if t]
    return texts


def check_citations(report: Report, packet: Packet) -> Check:
    known = packet.excerpt_ids
    cites = (
        [c for b in report.macro for c in b.cites]
        + [c for n in report.holdings_news for c in n.cites]
        + [c for i in report.items for c in i.cites]
        + [c for q in report.open_questions for c in q.cites]
    )
    bad = sorted({c for c in cites if c not in known})
    return Check("citations", not bad, f"not in packet: {bad}" if bad else f"{len(cites)} ok")


def check_numbers(report: Report, packet: Packet) -> Check:
    allowed = _packet_numbers(packet)
    bad = []
    for text in _report_texts(report):
        for v in _numbers(text):
            if (1990 <= v <= 2100 and float(v).is_integer()) or (
                abs(v) <= 10 and float(v).is_integer()
            ):
                continue
            if not _matches(v, allowed):
                bad.append(v)
    return Check("numbers", not bad, f"not supported by the packet: {bad[:10]}" if bad else "ok")


def check_tickers(report: Report, packet: Packet) -> Check:
    candidates = {c["ticker"] for c in packet.body["candidates"]}
    context = (
        candidates
        | {e["ticker"] for e in packet.body.get("events", [])}
        | {b["ticker"] for b in packet.body.get("benchmarks", [])}
    )
    bad = [i.ticker for i in report.items if i.ticker not in candidates]
    bad += [n.ticker for n in report.holdings_news if n.ticker not in context]
    return Check("tickers", not bad, f"unknown or not candidates: {bad}" if bad else "ok")


def check_picks(report: Report, packet: Packet) -> Check:
    excerpts = {e["cite"]: e for c in packet.body["candidates"] for e in c["excerpts"]}
    cands = {c["ticker"]: c for c in packet.body["candidates"]}
    policy = packet.body.get("policy", {})
    problems = []
    for i in report.items:
        if i.main_risk.strip().lower().rstrip(".") in EMPTY_RISK or len(i.main_risk) < 8:
            problems.append(f"{i.ticker}: no real risk stated")
        if i.kind != "pick":
            continue
        clusters = {excerpts[c]["cluster_id"] for c in i.cites if c in excerpts}
        if len(clusters) < 2:
            problems.append(f"{i.ticker}: {len(clusters)} independent source(s), need 2")
        if (cands.get(i.ticker) or {}).get("screen_passed") is False:  # single-stock run
            problems.append(f"{i.ticker}: failed the screen, can't be a pick")
        m = (cands.get(i.ticker) or {}).get("metrics") or {}
        if m.get("beta") is not None and policy.get("beta_cap") and m["beta"] > policy["beta_cap"]:
            problems.append(f"{i.ticker}: beta above cap")
        if m.get("vol") is not None and policy.get("vol_cap") and m["vol"] > policy["vol_cap"]:
            problems.append(f"{i.ticker}: volatility above cap")
    return Check("picks", not problems, "; ".join(problems) or "ok")


def check_constraints(report: Report, packet: Packet) -> Check:
    excluded = {e["ticker"]: e["reasons"] for e in packet.body.get("excluded", [])}
    bad = [
        f"{i.ticker} ({'; '.join(excluded[i.ticker])})"
        for i in report.items
        if i.ticker in excluded
    ]
    return Check("constraints", not bad, f"excluded tickers used: {bad}" if bad else "ok")


def check_format(report: Report, packet: Packet) -> Check:
    parts = render(report, packet)
    too_long = [len(p) for p in parts if len(p) > DISCORD_LIMIT]
    asked = (packet.body.get("memory") or {}).get("open_questions") or []
    invented = len(report.open_questions) > len(asked)
    ok = not too_long and len(parts) <= MAX_PARTS and not invented
    return Check(
        "format",
        ok,
        f"{len(parts)} parts, too long: {too_long}"
        + ("; answers questions the owner did not ask" if invented else ""),
    )


CHECKS = (
    check_citations,
    check_numbers,
    check_tickers,
    check_picks,
    check_constraints,
    check_format,
)


def verify_l1(report: Report, packet: Packet) -> list[Check]:
    return [c(report, packet) for c in CHECKS]


def feedback(results: list[Check]) -> str:
    return "\n".join(f"- {r.name}: {r.evidence}" for r in results if not r.passed)


def passed(results: list[Check]) -> bool:
    return all(r.passed for r in results)


def store_scores(
    conn: psycopg.Connection, run_id: int, results: list[Check], created_at: dt.datetime
) -> None:
    for r in results:
        conn.execute(
            "INSERT INTO agent.verifier_scores (run_id, layer, check_name, score, passed,"
            " evidence, verifier_version, created_at) VALUES (%s, 1, %s, %s, %s, %s, %s, %s)",
            (
                run_id,
                r.name,
                1.0 if r.passed else 0.0,
                r.passed,
                Jsonb({"detail": r.evidence}),
                VERSION,
                created_at,
            ),
        )


def as_json(results: list[Check]) -> str:
    return json.dumps([r.__dict__ for r in results])
