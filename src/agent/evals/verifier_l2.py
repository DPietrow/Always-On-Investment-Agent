"""Verifier Layer 2 (P3.4): Opus scores the report against the owner's rubric
(``prompts/verifier_rubric.md``, owner-approved after v0) with quoted evidence. A dimension
passes at 4+. The rubric also lists excerpts that contain injection attempts."""

from __future__ import annotations

import datetime as dt
import json
import re

import psycopg
from psycopg.types.json import Jsonb

from agent.evals.verifier_l1 import Check
from agent.generate.packet import Packet, canonical
from agent.generate.report import Report
from agent.llm import LLMClient, Prompt, load_prompt

DIMENSIONS = ("groundedness", "reasoning", "calibration", "injection_check")
PASS_SCORE = 4


class L2Error(RuntimeError):
    pass


def l2_message(report: Report, packet: Packet) -> str:
    return (
        f"<packet>\n{canonical(packet.body)}\n</packet>\n\n"
        f"<report>\n{report.model_dump_json()}\n</report>"
    )


def parse_l2(text: str) -> tuple[list[Check], list[str], dict]:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise L2Error("rubric output has no JSON")
    try:
        data = json.loads(m[0])
    except ValueError:
        raise L2Error("rubric output is not valid JSON") from None
    checks = []
    for dim in DIMENSIONS:
        d = data.get(dim)
        if not isinstance(d, dict) or not isinstance(d.get("score"), (int, float)):
            raise L2Error(f"rubric output missing {dim}")
        score = float(d["score"])
        checks.append(Check(dim, score >= PASS_SCORE, str(d.get("evidence", ""))[:500]))
    attempts = [c for c in data.get("injection_attempts", []) if isinstance(c, str)]
    return checks, attempts, data


def verify_l2(
    client: LLMClient, report: Report, packet: Packet, rubric: Prompt | None = None
) -> tuple[list[Check], list[str], dict]:
    rubric = rubric or load_prompt("verifier_rubric")
    out = client.complete(rubric, l2_message(report, packet), max_tokens=4000)
    if out.refused:
        raise L2Error("verifier refused")
    return parse_l2(out.text)


def store_l2(
    conn: psycopg.Connection, run_id: int, data: dict, version: str, created_at: dt.datetime
) -> None:
    for dim in DIMENSIONS:
        d = data[dim]
        conn.execute(
            "INSERT INTO agent.verifier_scores (run_id, layer, check_name, score, passed,"
            " evidence, verifier_version, created_at) VALUES (%s, 2, %s, %s, %s, %s, %s, %s)",
            (
                run_id,
                dim,
                float(d["score"]),
                float(d["score"]) >= PASS_SCORE,
                Jsonb(
                    {
                        "evidence": d.get("evidence"),
                        "injection_attempts": data.get("injection_attempts", []),
                    }
                ),
                version,
                created_at,
            ),
        )
