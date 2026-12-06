"""P4.5: a confirmed constraint removes a candidate in the next (simulated) run; an
unconfirmed one does not; an unparseable one is listed in the report as a note."""

import json

import psycopg
import pytest

from agent.chat import memory
from agent.chat.memory import Proposal
from agent.generate import screen as scr
from agent.generate.packet import Packet, packet_hash
from agent.generate.packet import memory as packet_memory
from agent.generate.report import parse_report, render
from tests import test_screen_packet
from tests.test_screen_packet import AS_OF, POLICY

universe = test_screen_packet.conn_with_universe  # shared DB fixture under a local name

pytestmark = pytest.mark.db


def _passes(conn):
    return {r.ticker: r.passed for r in scr.screen(conn, ["EXM"], AS_OF, POLICY)}["EXM"]


def test_confirmed_constraint_filters_next_run(universe, reader_dsn):
    owner = universe
    owner.commit()  # make the fixture's universe visible to the reader connection
    assert _passes(owner)
    with psycopg.connect(reader_dsn) as r:
        item = memory.store_proposal(
            r,
            Proposal(
                "constraint", "No semiconductors", {"type": "exclude_sector", "value": "SMH"}, None
            ),
            None,
            AS_OF,
        )
        r.commit()
        assert _passes(owner), "a proposed (unconfirmed) constraint must not filter"
        assert memory.confirm(r, item, AS_OF)
        r.commit()
    assert not _passes(owner)


def test_unparseable_constraint_is_listed_not_enforced(universe, reader_dsn):
    owner = universe
    owner.commit()
    with psycopg.connect(reader_dsn) as r:
        item = memory.store_proposal(
            r, Proposal("constraint", "Avoid companies I find boring", None, None), None, AS_OF
        )
        memory.confirm(r, item, AS_OF)
        r.commit()
    assert _passes(owner)  # can't be a filter
    mem = packet_memory(owner)
    assert mem["unenforced"] == [{"item_id": item, "content": "Avoid companies I find boring"}]
    body = {"run_date": "2026-03-13", "candidates": [], "memory": mem}
    report = parse_report(json.dumps({"macro": [{"text": "Calm.", "cites": []}]}))
    text = "\n".join(render(report, Packet(body, packet_hash(body))))
    assert "can't enforce automatically" in text and "boring" in text
