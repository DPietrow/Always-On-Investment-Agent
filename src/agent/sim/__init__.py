"""Simulation harness: drive a SimClock through the real job schedule against agent_test."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

import psycopg

from agent.clock import SimClock, at_et
from agent.jobs import REGISTRY, Handler, JobContext, JobResult, run_job
from agent.schedule.jobs import Due, due_between


@dataclass(frozen=True)
class Scenario:
    """A named simulation setup. ``offline`` windows model the PC being off/asleep: due jobs
    inside them do not run (recovery behaviour arrives in Phase 5)."""

    name: str
    offline: tuple[tuple[dt.datetime, dt.datetime], ...] = field(default=())

    def is_offline(self, when: dt.datetime) -> bool:
        return any(start <= when < end for start, end in self.offline)


SCENARIOS: dict[str, Scenario] = {"baseline": Scenario("baseline")}


@dataclass(frozen=True)
class Executed:
    due: Due
    result: JobResult | None  # None when the machine was offline


def run_simulation(
    conn: psycopg.Connection,
    start: dt.date,
    end: dt.date,
    scenario: str | Scenario = "baseline",
    registry: dict[str, Handler] | None = None,
) -> list[Executed]:
    import agent.jobs.stubs  # noqa: F401 - ensure every scheduled job has a handler

    sc = SCENARIOS[scenario] if isinstance(scenario, str) else scenario
    clock = SimClock(at_et(start, 0))
    ctx = JobContext(conn=conn, clock=clock, mode="simulated", scenario=sc.name)
    executed: list[Executed] = []
    for due in due_between(start, end):
        clock.set(due.at)
        if sc.is_offline(due.at):
            executed.append(Executed(due, None))
            continue
        executed.append(Executed(due, run_job(due.name, ctx, registry or REGISTRY)))
    return executed
