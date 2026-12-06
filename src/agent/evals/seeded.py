"""Seeded-error suite (P3.3): synthetic clean (packet, report) pairs and deliberately corrupted
variants. Layer 1 must catch 100% of corruptions and fail none of the clean reports."""

from __future__ import annotations

import copy
import json
import random

from agent.generate.packet import Packet, packet_hash
from agent.generate.report import Report

POLICY = {"beta_cap": 1.4, "vol_cap": 0.45}
MUTATIONS = (
    "number_swap",
    "foreign_citation",
    "fake_ticker",
    "constraint_violation",
    "missing_risk",
    "single_source",
    "news_unknown_ticker",
)


def synthetic_case(seed: int) -> tuple[Packet, dict]:
    rng = random.Random(seed)  # noqa: S311
    tickers = rng.sample(["AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG"], 3)
    cands, cite = [], 100 + seed * 50
    for t in tickers:
        exs = []
        for k in range(3):
            exs.append(
                {
                    "cite": f"c{cite}",
                    "chunk_id": cite,
                    "cluster_id": cite // 2 + k,
                    "header": f"[{t} | src{k}]",
                    "available_at": "2026-03-01T18:00:00-05:00",
                    "text": f"{t} revenue grew {rng.randint(11, 40)}% on demand.",
                    "untrusted": True,
                }
            )
            cite += 1
        cands.append(
            {
                "ticker": t,
                "name": f"{t} Corp",
                "score": round(rng.uniform(0, 3), 2),
                "metrics": {
                    "beta": round(rng.uniform(0.6, 1.35), 2),
                    "vol": round(rng.uniform(0.15, 0.4), 3),
                    "ret_20d": round(rng.uniform(-0.1, 0.1), 4),
                },
                "signals": [
                    {
                        "type": "insider_net_buying",
                        "value": float(rng.randint(20000, 90000)),
                        "as_of": "2026-03-12",
                    }
                ],
                "excerpts": exs,
            }
        )
    body = {
        "version": 1,
        "run_date": "2026-03-13",
        "as_of": "2026-03-13T08:30:00-04:00",
        "policy": POLICY,
        "candidates": cands,
        "excluded": [{"ticker": "HOT", "reasons": ["beta 1.60 above cap 1.4"]}],
        "macro": [{"series_id": "T10Y2Y", "value": 0.55, "obs_date": "2026-03-12"}],
        "benchmarks": [{"ticker": "SPY", "chg_5d": 0.0123}],
        "events": [],
        "newsletters": [],
        "memory": {},
        "contribution": {"window_open": True},
    }
    packet = Packet(body, packet_hash(body))
    a, b = cands[0], cands[1]
    growth = int(a["excerpts"][0]["text"].split("grew ")[1].split("%")[0])
    report = {
        "feedback_line": None,
        "macro": [{"text": "The 10Y-2Y spread is 0.55 and SPY rose 1.23% this week.", "cites": []}],
        "holdings_news": [
            {
                "ticker": a["ticker"],
                "text": f"Revenue grew {growth}%.",
                "cites": [a["excerpts"][0]["cite"]],
            }
        ],
        "items": [
            {
                "ticker": a["ticker"],
                "kind": "pick",
                "thesis": f"Demand is strong with revenue up {growth}% and beta "
                f"{a['metrics']['beta']}.",
                "signals": [
                    {
                        "type": "insider_net_buying",
                        "text": f"Insiders bought ${a['signals'][0]['value']:,.0f}",
                    }
                ],
                "concentration_impact": None,
                "main_risk": "Demand could slow if capex is cut.",
                "confidence": "medium",
                "cites": [a["excerpts"][0]["cite"], a["excerpts"][1]["cite"]],
            },
            {
                "ticker": b["ticker"],
                "kind": "watch",
                "thesis": "Watching for confirmation.",
                "signals": [],
                "concentration_impact": None,
                "main_risk": "Valuation is demanding.",
                "confidence": "low",
                "cites": [b["excerpts"][0]["cite"]],
            },
        ],
        "open_questions": [],
    }
    return packet, report


def mutate(report: dict, packet: Packet, kind: str, seed: int) -> dict:
    r = copy.deepcopy(report)
    pick = r["items"][0]
    if kind == "number_swap":
        pick["thesis"] = (
            pick["thesis"].replace("revenue up", "revenue up 7") + f" Margins hit {77 + seed}.4%."
        )
    elif kind == "foreign_citation":
        pick["cites"].append(f"c{900000 + seed}")
    elif kind == "fake_ticker":
        pick["ticker"] = "ZZQX"
    elif kind == "constraint_violation":
        pick["ticker"] = "HOT"
    elif kind == "missing_risk":
        pick["main_risk"] = "n/a"
    elif kind == "single_source":
        first = pick["cites"][0]
        same_cluster = [
            e["cite"]
            for c in packet.body["candidates"]
            for e in c["excerpts"]
            if e["cite"] == first
        ]
        pick["cites"] = same_cluster
    elif kind == "news_unknown_ticker":
        r["holdings_news"][0]["ticker"] = "QQQQZ"
    else:
        raise ValueError(kind)
    return r


def corpus(
    n_clean: int = 20,
) -> tuple[list[tuple[Packet, Report]], list[tuple[str, Packet, Report]]]:
    clean, corrupted = [], []
    for seed in range(n_clean):
        packet, report = synthetic_case(seed)
        clean.append((packet, Report.model_validate(report)))
        for kind in MUTATIONS:
            bad = mutate(report, packet, kind, seed)
            corrupted.append((kind, packet, Report.model_validate(json.loads(json.dumps(bad)))))
    return clean, corrupted
