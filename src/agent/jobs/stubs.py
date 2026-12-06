"""Stub handlers for every scheduled job (P0.9). Real implementations replace them by
registering the same name later; a stub only records that it ran (via ``run_job``)."""

from __future__ import annotations

from agent.jobs import REGISTRY, JobContext
from agent.schedule.jobs import JOBS


def _stub(ctx: JobContext) -> None:
    return None


def register_stubs() -> None:
    for spec in JOBS:
        REGISTRY.setdefault(spec.name, _stub)


register_stubs()
