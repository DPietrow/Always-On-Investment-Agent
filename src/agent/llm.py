"""Minimal Claude client used from P1.8 on; P2.2 extends it (routing, budget guard, batch,
recorded mode). Every call returns text plus usage so callers can log tokens and cost.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"

# USD per million tokens (input, output), project plan 13 / Claude pricing as of 2026-12.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}


@dataclass(frozen=True)
class Prompt:
    name: str
    version: str
    model: str
    text: str


def load_prompt(name: str) -> Prompt:
    raw = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", raw, re.S)
    if not m:
        raise ValueError(f"prompt {name} has no front matter")
    meta = dict(line.split(":", 1) for line in m[1].splitlines() if ":" in line)
    meta = {k.strip(): v.strip() for k, v in meta.items()}
    return Prompt(meta["name"], meta["version"], meta["model"], m[2].strip())


@dataclass(frozen=True)
class Completion:
    text: str
    model: str
    tokens_in: int
    tokens_out: int

    @property
    def cost_usd(self) -> float:
        pin, pout = PRICES.get(self.model, (0.0, 0.0))
        return (self.tokens_in * pin + self.tokens_out * pout) / 1_000_000


class LLM(Protocol):
    def complete(self, prompt: Prompt, user: str, max_tokens: int = 1024) -> Completion: ...


class AnthropicLLM:
    def __init__(self, api_key: str | None = None, client=None) -> None:
        if client is None:
            import anthropic

            from agent.secrets import get_secret

            client = anthropic.Anthropic(api_key=api_key or get_secret("anthropic"), max_retries=2)
        self._client = client

    def complete(self, prompt: Prompt, user: str, max_tokens: int = 1024) -> Completion:
        resp = self._client.messages.create(
            model=prompt.model,
            max_tokens=max_tokens,
            system=prompt.text,
            output_config={"effort": "low"},
            messages=[{"role": "user", "content": user}],
        )
        if resp.stop_reason == "refusal":
            text = ""
        else:
            text = "".join(b.text for b in resp.content if b.type == "text")
        return Completion(text, prompt.model, resp.usage.input_tokens, resp.usage.output_tokens)
