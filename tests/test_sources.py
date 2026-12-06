import datetime as dt

import httpx
import psycopg
import pytest

from agent import db
from agent.clock import SimClock, at_et
from agent.inbox.http import HttpClient, RateLimiter, RetryableHTTPError, SourceError, redact_url
from agent.inbox.sources import IngestStats, Payload, ingest, job_name, last_watermark
from agent.jobs import JobContext

D = dt.date
T0 = at_et(D(2026, 3, 2), 18)


class FakeSource:
    name = "fake"

    def __init__(self, items, fail_after=None):
        self.items = items  # list of (external_id, watermark)
        self.fail_after = fail_after
        self.seen_since = []
        self.normalized = []

    def fetch(self, since, clock):
        self.seen_since.append(since)
        for i, (ext, wm) in enumerate(self.items):
            if self.fail_after is not None and i == self.fail_after:
                raise SourceError("fake: HTTP 500 from https://example.invalid/data")
            if since is None or wm > since:
                yield Payload("fake", ext, T0, {"id": ext, "v": wm}, watermark=wm)

    def normalize(self, conn, raw_id, payload):
        self.normalized.append(raw_id)


@pytest.fixture
def ctx(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("DELETE FROM agent.job_runs WHERE job_name LIKE 'source:%'")
        c.execute("ALTER TABLE raw.documents DISABLE TRIGGER documents_immutable")
        c.execute("DELETE FROM raw.documents WHERE source = 'fake'")
        c.execute("ALTER TABLE raw.documents ENABLE TRIGGER documents_immutable")
        c.commit()
        yield JobContext(c, SimClock(T0), "simulated")


def _raw_count(conn):
    return conn.execute("SELECT count(*) FROM raw.documents WHERE source='fake'").fetchone()[0]


@pytest.mark.db
def test_dedupe_and_watermark(ctx):
    src = FakeSource([("a", "2026-03-01"), ("b", "2026-03-02")])
    stats = IngestStats()
    assert ingest(src, ctx, stats).status == "success"
    assert (stats.stored, stats.duplicates) == (2, 0)
    assert last_watermark(ctx.conn, job_name(src)) == "2026-03-02"

    # Same data again with a reset watermark view: dedupe by content hash.
    src2 = FakeSource([("a", "2026-03-01"), ("b", "2026-03-02")])
    ctx.conn.execute("UPDATE agent.job_runs SET watermark=NULL WHERE job_name='source:fake'")
    ctx.conn.commit()
    stats2 = IngestStats()
    ingest(src2, ctx, stats2)
    assert (stats2.stored, stats2.duplicates) == (0, 2)
    assert _raw_count(ctx.conn) == 2


@pytest.mark.db
def test_incremental_fetch_uses_last_watermark(ctx):
    src = FakeSource([("a", "2026-03-01")])
    ingest(src, ctx)
    src.items.append(("c", "2026-03-03"))
    ingest(src, ctx)
    assert src.seen_since == [None, "2026-03-01"]
    assert last_watermark(ctx.conn, "source:fake") == "2026-03-03"


@pytest.mark.db
def test_failed_run_rolls_back_and_keeps_watermark(ctx):
    ok = FakeSource([("a", "2026-03-01")])
    ingest(ok, ctx)
    before = _raw_count(ctx.conn)
    bad = FakeSource([("a", "2026-03-01"), ("x", "2026-03-05"), ("y", "2026-03-06")], fail_after=2)
    result = ingest(bad, ctx)
    assert result.status == "failed"
    assert "example.invalid" in result.error
    assert _raw_count(ctx.conn) == before  # "x" was rolled back
    assert last_watermark(ctx.conn, "source:fake") == "2026-03-01"


@pytest.mark.db
def test_second_concurrent_run_exits(ctx, migrated_dsn):
    with (
        psycopg.connect(migrated_dsn) as other,
        db.try_advisory_lock(other, "job:source:fake") as got,
    ):
        assert got
        result = ingest(FakeSource([("a", "2026-03-01")]), ctx)
    assert result.status == "skipped"


def test_payload_requires_aware_available_at():
    with pytest.raises(ValueError, match="available_at"):
        Payload("fake", "a", dt.datetime(2026, 3, 2), {})  # noqa: DTZ001


def test_content_hash_stable_and_sensitive():
    a = Payload("s", "1", T0, {"x": 1, "y": 2})
    b = Payload("s", "1", T0 + dt.timedelta(hours=1), {"y": 2, "x": 1})
    c = Payload("s", "1", T0, {"x": 1, "y": 3})
    assert a.content_hash == b.content_hash  # key order / fetch time don't matter
    assert a.content_hash != c.content_hash


# ---------- HTTP client: retries, Retry-After, redaction, malformed JSON ----------


def _client(handler, clock=None, **kw):
    return HttpClient(
        "test",
        transport=httpx.MockTransport(handler),
        clock=clock or SimClock(T0),
        base_backoff=0.01,
        **kw,
    )


def test_retries_429_then_succeeds_honouring_retry_after():
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) < 3:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(200, json={"ok": True})

    clock = SimClock(T0)
    assert _client(handler, clock).get_json("https://api.example.test/x?api_key=SEKRIT") == {
        "ok": True
    }
    assert len(calls) == 3
    assert clock.now() - T0 >= dt.timedelta(seconds=14)  # waited 7s twice (simulated)


def test_gives_up_after_max_attempts_without_leaking_key():
    def handler(request):
        return httpx.Response(503)

    with pytest.raises(RetryableHTTPError) as exc:
        _client(handler, max_attempts=3).get(
            "https://api.example.test/x", params={"api_key": "SEKRIT"}
        )
    assert "SEKRIT" not in str(exc.value)
    assert exc.value.status == 503


def test_timeouts_are_retried():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json=[1])

    assert _client(handler).get_json("https://api.example.test/x") == [1]


def test_client_errors_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(403, json={"error": "no access"})

    with pytest.raises(SourceError) as exc:
        _client(handler).get("https://api.example.test/x?token=SEKRIT")
    assert len(calls) == 1 and exc.value.status == 403 and "SEKRIT" not in str(exc.value)


def test_malformed_json():
    def handler(request):
        return httpx.Response(200, content=b"{not json")

    with pytest.raises(SourceError, match="malformed JSON"):
        _client(handler).get_json("https://api.example.test/x?apikey=SEKRIT")


def test_redact_url_drops_query():
    assert redact_url("https://h.test/a/b?api_key=1&x=2") == "https://h.test/a/b"


def test_rate_limiter_uses_clock():
    clock = SimClock(T0)
    limiter = RateLimiter(3, 1.0, clock)
    for _ in range(3):
        limiter.wait()
    assert clock.now() == T0
    limiter.wait()
    assert clock.now() - T0 >= dt.timedelta(seconds=1)
