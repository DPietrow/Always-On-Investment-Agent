"""Memory items (P4.4): extraction into ``proposed``, owner ✅ -> ``active``, supersede and
retire with history kept. Constraints with a structured form become hard filters in the
screen on the next run (P4.5); unparseable ones stay notes listed in the report.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass

import psycopg
from psycopg.types.json import Jsonb

from agent.llm import LLMClient, load_prompt

KINDS = {"constraint", "preference", "thesis", "open_question"}
STRUCTURED_TYPES = {"exclude_ticker", "exclude_sector", "beta_cap", "vol_cap"}


@dataclass(frozen=True)
class Proposal:
    kind: str
    content: str
    structured: dict | None
    supersedes: int | None


def wrap_pasted(text: str) -> str:
    """Quoted (> ...) and fenced (```) blocks are pasted material: fence them as untrusted."""
    text = re.sub(r"```.*?```", lambda m: f"<pasted>{m[0]}</pasted>", text, flags=re.S)
    lines, out, buf = text.splitlines(), [], []
    for line in lines:
        if line.lstrip().startswith(">"):
            buf.append(line.lstrip()[1:].lstrip())
            continue
        if buf:
            out.append("<pasted>" + "\n".join(buf) + "</pasted>")
            buf = []
        out.append(line)
    if buf:
        out.append("<pasted>" + "\n".join(buf) + "</pasted>")
    return "\n".join(out)


def _valid_structured(s) -> dict | None:
    if not isinstance(s, dict) or s.get("type") not in STRUCTURED_TYPES or "value" not in s:
        return None
    if s["type"] in ("beta_cap", "vol_cap"):
        try:
            return {"type": s["type"], "value": float(s["value"])}
        except (TypeError, ValueError):
            return None
    return {"type": s["type"], "value": str(s["value"]).strip()}


def parse_proposals(text: str, active_ids: set[int]) -> list[Proposal]:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return []
    try:
        items = json.loads(m[0]).get("items", [])
    except (ValueError, AttributeError):
        return []
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict) or it.get("kind") not in KINDS:
            continue
        content = str(it.get("content", "")).strip()
        if not content:
            continue
        sup = it.get("supersedes")
        sup = sup if isinstance(sup, int) and sup in active_ids else None
        structured = _valid_structured(it.get("structured")) if it["kind"] == "constraint" else None
        out.append(Proposal(it["kind"], content[:300], structured, sup))
    return out


def active_items(conn) -> list[dict]:
    return [
        {"item_id": i, "kind": k, "content": c}
        for i, k, c in conn.execute(
            "SELECT item_id, kind, content FROM agent.memory_items WHERE status = 'active'"
            " ORDER BY item_id"
        )
    ]


def pending_items(conn) -> list[dict]:
    """Proposals still waiting for the owner's ✅ (or ❌)."""
    return [
        {"item_id": i, "kind": k, "content": c}
        for i, k, c in conn.execute(
            "SELECT item_id, kind, content FROM agent.memory_items WHERE status = 'proposed'"
            " ORDER BY item_id"
        )
    ]


MEMORY_STATUS = {
    "proposed": "waiting for the owner's ✅",
    "active": "active",
    "declined": "declined by the owner; never active",
    "retired": "retired; no longer active",
}
WATCH_STATUS = {
    "proposed": "waiting for the owner's ✅",
    "active": "done",
    "declined": "cancelled by the owner; never applied",
    "superseded": "applied, later replaced by a newer change",
}


def status_note(conn, text: str) -> str | None:
    """The current state of every proposal a stored bot message carries ([memory #N],
    [retire #N], [watch #N]), so the chat model reading its history never takes an old
    proposal for a live one (owner report 2026-12-07: a declined "Dec 20" follow-up kept being
    called "your note")."""
    from agent.watchlist import WATCH_TAG

    notes = []
    items = {int(x) for tag in (MEMORY_TAG, RETIRE_TAG) for x in tag.findall(text or "")}
    for n in sorted(items):
        row = conn.execute(
            "SELECT status FROM agent.memory_items WHERE item_id = %s", (n,)
        ).fetchone()
        if row:
            notes.append(f"memory #{n}: {MEMORY_STATUS.get(row[0], row[0])}")

    for n in sorted({int(x) for x in WATCH_TAG.findall(text or "")}):
        row = conn.execute(
            "SELECT status FROM agent.watchlist_changes WHERE change_id = %s", (n,)
        ).fetchone()
        if row:
            notes.append(f"watch #{n}: {WATCH_STATUS.get(row[0], row[0])}")
    return f"(status now: {'; '.join(notes)})" if notes else None


def extract(client: LLMClient, conn, messages: list[tuple[int, str]]) -> list[Proposal]:
    """messages: (msg_id, owner text). Returns proposals (not yet stored)."""
    if not messages:
        return []
    active = active_items(conn)
    user = (
        "Existing active items:\n"
        + json.dumps(active)
        + "\n\nOwner messages:\n"
        + "\n".join(f"[{mid}] {wrap_pasted(t)}" for mid, t in messages)
    )
    out = client.complete(load_prompt("memory_extract"), user, max_tokens=1500)
    return [] if out.refused else parse_proposals(out.text, {a["item_id"] for a in active})


def store_proposal(conn, p: Proposal, source_msg_id: int | None, at: dt.datetime) -> int:
    if p.supersedes:
        return conn.execute(
            "SELECT agent.propose_superseding(%s, %s, %s, %s, %s, %s)",
            (
                p.supersedes,
                p.kind,
                p.content,
                Jsonb(p.structured) if p.structured else None,
                source_msg_id,
                at,
            ),
        ).fetchone()[0]
    return conn.execute(
        "INSERT INTO agent.memory_items (kind, content, structured, source_msg_id, status,"
        " created_at) VALUES (%s, %s, %s, %s, 'proposed', %s) RETURNING item_id",
        (p.kind, p.content, Jsonb(p.structured) if p.structured else None, source_msg_id, at),
    ).fetchone()[0]


def confirm(conn, item_id: int, at: dt.datetime) -> bool:
    return bool(conn.execute("SELECT agent.confirm_memory(%s, %s)", (item_id, at)).fetchone()[0])


def retire(conn, item_id: int, at: dt.datetime) -> bool:
    return bool(conn.execute("SELECT agent.retire_memory(%s, %s)", (item_id, at)).fetchone()[0])


def decline(conn, item_id: int, at: dt.datetime) -> bool:
    """The owner's ❌ on a proposal: it is never kept and no longer counts as waiting."""
    return bool(conn.execute("SELECT agent.decline_memory(%s, %s)", (item_id, at)).fetchone()[0])


def proposal_message(item_id: int, p: Proposal) -> str:
    verb = {
        "constraint": "apply this as a rule",
        "preference": "remember this preference",
        "thesis": "track this as your thesis",
        "open_question": "follow up on this",
    }[p.kind]
    extra = " (replaces an earlier item)" if p.supersedes else ""
    return (
        f'Got it: I\'ll {verb}: "{p.content}"{extra}. React ✅ to keep it or ❌ to drop it. '
        f"[memory #{item_id}]"
    )


MEMORY_TAG = re.compile(r"\[memory #(\d+)\]")
RETIRE_TAG = re.compile(r"\[retire #(\d+)\]")


def item_from_message(text: str) -> int | None:
    m = MEMORY_TAG.search(text or "")
    return int(m[1]) if m else None


def retire_from_message(text: str) -> int | None:
    m = RETIRE_TAG.search(text or "")
    return int(m[1]) if m else None


def retire_message(item_id: int, content: str) -> str:
    return (
        f'Retire this rule: "{content}"? It stays in the history. '
        "React ✅ to retire it or ❌ to keep it. "
        f"[retire #{item_id}]"
    )


def _session_check(conn: psycopg.Connection) -> None:  # pragma: no cover - documentation
    """The bot's writable connection logs in as agent_reader (RLS: proposals only)."""
