"""Chunking per source (project plan 5.3). Every chunk gets a context header.

* transcript: one chunk per speaker turn (prepared remarks vs Q&A; long turns split),
  header ``[NVDA | Q3 FY27 call | Jane Doe | Q&A]``
* 10-K / 10-Q: per item section, then ~600-800 tokens, header ``[ETN | 10-K 2026 | Item 1A]``
* newsletter: one article/section each (headline-led blocks),
  header ``[24/7 Wall St | 2026-12-02 | "Subject"]``
* news: whole item, header ``[VST | Finnhub | 2026-12-01]``
"""

from __future__ import annotations

import re
from dataclasses import dataclass

TARGET_TOKENS = 700
MAX_TOKENS = 850
MIN_TURN_CHARS = 40  # operator boilerplate like "Next question, please." is dropped


@dataclass(frozen=True)
class Chunk:
    seq: int
    header: str
    body: str
    section: str | None = None
    speaker: str | None = None


def approx_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def split_long(text: str, target: int = TARGET_TOKENS, hard_max: int = MAX_TOKENS) -> list[str]:
    """Split on paragraphs (then sentences) into pieces of about ``target`` tokens."""
    paras = [p.strip() for p in re.split(r"\n\s*\n|\n", text) if p.strip()]
    pieces: list[str] = []
    buf: list[str] = []
    size = 0
    for p in paras:
        parts = [p] if approx_tokens(p) <= hard_max else _sentences(p, hard_max)
        for part in parts:
            n = approx_tokens(part)
            if buf and size + n > target:
                pieces.append("\n\n".join(buf))
                buf, size = [], 0
            buf.append(part)
            size += n
    if buf:
        pieces.append("\n\n".join(buf))
    return pieces


def _sentences(text: str, hard_max: int) -> list[str]:
    out, buf = [], ""
    for s in re.split(r"(?<=[.!?])\s+", text):
        if buf and approx_tokens(buf + " " + s) > hard_max:
            out.append(buf)
            buf = s
        else:
            buf = f"{buf} {s}".strip()
    if buf:
        out.append(buf)
    # A single sentence longer than hard_max is cut by characters as a last resort.
    final = []
    for piece in out:
        while approx_tokens(piece) > hard_max:
            final.append(piece[: hard_max * 4])
            piece = piece[hard_max * 4 :]
        final.append(piece)
    return final


def chunk_transcript(ticker: str, call_label: str, turns) -> list[Chunk]:
    chunks: list[Chunk] = []
    for turn in turns:
        if turn.role == "operator" or len(turn.text) < MIN_TURN_CHARS:
            continue
        section = "Prepared remarks" if turn.section == "prepared" else "Q&A"
        header = f"[{ticker} | {call_label} | {turn.speaker} | {section}]"
        for piece in split_long(turn.text):
            chunks.append(Chunk(len(chunks), header, piece, section, turn.speaker))
    return chunks


def chunk_filing_section(ticker: str, form_label: str, item: str, text: str) -> list[Chunk]:
    header = f"[{ticker} | {form_label} | {item}]"
    return [Chunk(i, header, p, item) for i, p in enumerate(split_long(text))]


def chunk_news(ticker: str, date: str, headline: str, summary: str) -> list[Chunk]:
    body = headline.strip() + ("\n\n" + summary.strip() if summary and summary.strip() else "")
    return [Chunk(0, f"[{ticker} | Finnhub | {date}]", body, "news")]


HEADLINE = re.compile(r"^[A-Z0-9][^\n]{3,120}$")


def chunk_newsletter(sender: str, date: str, subject: str, text: str) -> list[Chunk]:
    """Split a newsletter into article-sized blocks: a short headline-like line starts a new
    block; blocks larger than the target are split further."""
    header = f'[{sender} | {date} | "{subject}"]'
    blocks: list[list[str]] = [[]]
    for para in [p.strip() for p in text.split("\n\n") if p.strip()]:
        is_headline = (
            len(para) <= 120
            and "\n" not in para
            and HEADLINE.match(para)
            and not para.endswith((".", ",", ";"))
        )
        if is_headline and blocks[-1]:
            blocks.append([])
        blocks[-1].append(para)
    chunks: list[Chunk] = []
    for block in blocks:
        if not block:
            continue
        section = block[0][:120] if len(block) > 1 else None
        for piece in split_long("\n\n".join(block)):
            chunks.append(Chunk(len(chunks), header, piece, section))
    return chunks
