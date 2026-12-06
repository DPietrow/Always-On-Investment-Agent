"""The single client for every model call (P2.2).

* Routing: each prompt file declares its model (Haiku for tagging/extraction, Sonnet for the
  generator and chat, Opus for buy candidates, verifier and judge) and a version.
* Accounting: tokens and USD cost accumulate in ``usage`` and are written to ``job_runs`` by
  ``run_job`` (via ``JobContext.extra["usage"]``).
* Budget guard: when this month's spend reaches ``llm.monthly_budget_usd`` every
  non-essential job's call is refused (:class:`BudgetExceeded`); essential jobs still run.
* Batch API (50% price) for replays; recorded mode for tests/CI (no network, no spend).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal, Protocol

PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
RECORDINGS_DIR = Path(__file__).resolve().parents[2] / "tests" / "recordings"

# USD per million tokens (input, output). Claude API list prices as of 2026-12.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}
ALLOWED_MODELS = set(PRICES)
BATCH_DISCOUNT = 0.5
FALLBACK_BETA = "server-side-fallback-2026-07-01"
FALLBACK_MODELS = {"claude-sonnet-5-5", "claude-opus-5-5"}


@dataclass(frozen=True)
class Prompt:
    name: str
    version: str
    model: str
    text: str
    effort: str = "medium"

    def __post_init__(self) -> None:
        if self.model not in ALLOWED_MODELS:
            raise ValueError(f"prompt {self.name}: model {self.model} not allowed")


def load_prompt(name: str, directory: Path | None = None) -> Prompt:
    raw = ((directory or PROMPTS_DIR) / f"{name}.md").read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", raw.replace("\r\n", "\n"), re.S)
    if not m:
        raise ValueError(f"prompt {name} has no front matter")
    meta = {
        k.strip(): v.strip()
        for k, v in (line.split(":", 1) for line in m[1].splitlines() if ":" in line)
    }
    return Prompt(
        meta["name"], meta["version"], meta["model"], m[2].strip(), meta.get("effort", "medium")
    )


@dataclass(frozen=True)
class Completion:
    text: str
    model: str
    tokens_in: int
    tokens_out: int
    refused: bool = False
    batch: bool = False
    truncated: bool = False  # stopped at max_tokens: the answer may be missing or cut off

    @property
    def cost_usd(self) -> float:
        pin, pout = PRICES.get(self.model, (0.0, 0.0))
        cost = (self.tokens_in * pin + self.tokens_out * pout) / 1_000_000
        return cost * (BATCH_DISCOUNT if self.batch else 1.0)


class LLM(Protocol):
    def complete(self, prompt: Prompt, user: str, max_tokens: int = 1024) -> Completion: ...


class BudgetExceeded(RuntimeError):
    pass


class RecordingMissing(RuntimeError):
    pass


def request_key(prompt: Prompt, user: str, max_tokens: int) -> str:
    blob = json.dumps(
        {
            "model": prompt.model,
            "version": prompt.version,
            "system": prompt.text,
            "user": user,
            "max_tokens": max_tokens,
        },
        sort_keys=True,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


# Current models reason before answering, inside max_tokens: a small cap (300) was used up by
# reasoning and returned no answer at all. Billing is per token used, so a floor costs nothing.
MIN_MAX_TOKENS = 2048


def _params(prompt: Prompt, user: str, max_tokens: int) -> dict:
    return {
        "model": prompt.model,
        "max_tokens": max(max_tokens, MIN_MAX_TOKENS),
        "system": prompt.text,
        "output_config": {"effort": prompt.effort},
        "messages": [{"role": "user", "content": user}],
    }


def _completion_from(resp, model: str, batch: bool = False) -> Completion:
    refused = resp.stop_reason == "refusal"
    text = "" if refused else "".join(b.text for b in resp.content if b.type == "text")
    return Completion(
        text,
        getattr(resp, "model", model) or model,
        resp.usage.input_tokens,
        resp.usage.output_tokens,
        refused,
        batch,
        resp.stop_reason == "max_tokens",
    )


def _ledger(c: Completion) -> None:
    """Record a real API response in the spend ledger (no-op unless enabled)."""
    from agent import spend

    spend.record(c.model, c.tokens_in, c.tokens_out, c.cost_usd, c.batch)


class AnthropicLLM:
    """Live Messages API calls (plus server-side refusal fallbacks on Sonnet/Opus)."""

    def __init__(self, api_key: str | None = None, client=None) -> None:
        if client is None:
            import anthropic

            from agent.secrets import get_secret

            client = anthropic.Anthropic(api_key=api_key or get_secret("anthropic"), max_retries=2)
        self._client = client

    def complete(self, prompt: Prompt, user: str, max_tokens: int = 1024) -> Completion:
        params = _params(prompt, user, max_tokens)
        if prompt.model in FALLBACK_MODELS:
            resp = self._client.beta.messages.create(
                betas=[FALLBACK_BETA], fallbacks="default", **params
            )
        else:
            resp = self._client.messages.create(**params)
        out = _completion_from(resp, prompt.model)
        _ledger(out)
        return out

    def converse(self, prompt: Prompt, messages: list, tools: list, max_tokens: int = 4000):
        """One tool-using turn. Returns the raw response (content blocks are passed back
        unchanged on the next request, which keeps thinking blocks valid)."""
        resp = self._client.beta.messages.create(
            betas=[FALLBACK_BETA],
            fallbacks="default",
            model=prompt.model,
            max_tokens=max(max_tokens, MIN_MAX_TOKENS),
            system=prompt.text,
            output_config={"effort": prompt.effort},
            tools=tools,
            messages=messages,
        )
        model = getattr(resp, "model", prompt.model) or prompt.model
        _ledger(Completion("", model, resp.usage.input_tokens, resp.usage.output_tokens))
        return resp

    def submit_batch(self, items: Sequence[tuple[str, Prompt, str, int]]) -> str:
        reqs = [{"custom_id": cid, "params": _params(p, u, mt)} for cid, p, u, mt in items]
        return self._client.messages.batches.create(requests=reqs).id

    def batch_status(self, batch_id: str) -> str:
        return self._client.messages.batches.retrieve(batch_id).processing_status

    def batch_results(self, batch_id: str) -> dict[str, Completion | None]:
        out: dict[str, Completion | None] = {}
        for r in self._client.messages.batches.results(batch_id):
            ok = r.result.type == "succeeded"
            out[r.custom_id] = (
                _completion_from(r.result.message, r.result.message.model, batch=True)
                if ok
                else None
            )
            if out[r.custom_id] is not None:
                _ledger(out[r.custom_id])
        return out


class RecordedLLM:
    """Replays recorded completions (tests/CI); ``record=True`` calls ``inner`` and saves."""

    def __init__(
        self, directory: Path = RECORDINGS_DIR, inner: LLM | None = None, record: bool = False
    ) -> None:
        self.directory, self.inner, self.record = directory, inner, record

    def complete(self, prompt: Prompt, user: str, max_tokens: int = 1024) -> Completion:
        path = self.directory / f"{prompt.name}-{request_key(prompt, user, max_tokens)}.json"
        if path.is_file():
            return Completion(**json.loads(path.read_text(encoding="utf-8")))
        if not self.record or self.inner is None:
            raise RecordingMissing(f"no recording {path.name}")
        result = self.inner.complete(prompt, user, max_tokens)
        self.directory.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(result), indent=2), encoding="utf-8")
        return result


@dataclass
class LLMClient:
    """Budget-guarded, accounted wrapper used by every job."""

    backend: LLM
    job_name: str
    essential: bool
    monthly_budget_usd: float
    month_spend: float | None = None  # spend already this month (None: read the ledger)
    usage: dict = field(default_factory=lambda: {"tokens": 0, "cost_usd": 0.0})
    mode: Literal["live", "recorded"] = "live"

    def _spent(self) -> float:
        if self.month_spend is None:
            from agent import spend

            self.month_spend = spend.month_to_date()
        return self.month_spend + self.usage["cost_usd"]

    def complete(self, prompt: Prompt, user: str, max_tokens: int = 1024) -> Completion:
        from agent import spend

        spent = self._spent()
        if spent >= self.monthly_budget_usd and not self.essential:
            raise BudgetExceeded(
                f"monthly LLM budget ${self.monthly_budget_usd:.2f} reached "
                f"(${spent:.2f}); {self.job_name} is not essential"
            )
        token = spend.CURRENT_JOB.set(self.job_name)
        try:
            out = self.backend.complete(prompt, user, max_tokens)
        finally:
            spend.CURRENT_JOB.reset(token)
        self.usage["tokens"] += out.tokens_in + out.tokens_out
        self.usage["cost_usd"] += out.cost_usd
        return out

    def converse(self, prompt: Prompt, messages: list, tools: list, max_tokens: int = 4000):
        from agent import spend

        spent = self._spent()
        if spent >= self.monthly_budget_usd and not self.essential:
            raise BudgetExceeded(f"monthly LLM budget reached; {self.job_name} is not essential")
        token = spend.CURRENT_JOB.set(self.job_name)
        try:
            resp = self.backend.converse(prompt, messages, tools, max_tokens)
        finally:
            spend.CURRENT_JOB.reset(token)
        c = Completion(
            "",
            getattr(resp, "model", prompt.model) or prompt.model,
            resp.usage.input_tokens,
            resp.usage.output_tokens,
        )
        self.usage["tokens"] += c.tokens_in + c.tokens_out
        self.usage["cost_usd"] += c.cost_usd
        return resp


def month_spend(conn, now: dt.datetime) -> float:
    """Spend recorded on scheduled job runs this month (per-job accounting). The budget guard
    uses the complete ledger instead (``agent.spend.month_to_date``)."""
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    row = conn.execute(
        "SELECT coalesce(sum(cost_usd), 0) FROM agent.job_runs"
        " WHERE started_at >= %s AND mode = 'live'",
        (start,),
    ).fetchone()
    return float(row[0])
