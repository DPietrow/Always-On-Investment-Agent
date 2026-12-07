"""P7.4: replay verdict -> #proposals post -> owner ✅ -> local commit on prompts/approved."""

import datetime as dt
import hashlib
import subprocess

import psycopg
import pytest
from psycopg.types.json import Jsonb

from agent.chat.bot import BotCore, Reaction
from agent.clock import SimClock, at_et
from agent.evals import gate
from agent.evals.replay import Verdict
from agent.llm import LLMClient

NOW = at_et(dt.date(2026, 3, 22), 18)
OWNER, STRANGER = "100000000000000002", "100000000000000099"
BASE = "---\nname: generator\nversion: v4\nmodel: claude-sonnet-5-5\n---\nBe concise.\n"
NEW = BASE.replace("v4", "v5").replace("Be concise.", "Be concise. Quote numbers only.")
PASS = Verdict(True, "numbers", {"numbers": 0.6}, {"numbers": 1.0})
BLOCK = Verdict(
    False,
    "numbers",
    {"numbers": 0.6},
    {"numbers": 0.5},
    reasons=["target numbers did not improve (60% -> 50%)"],
)


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)  # noqa: S603,S607


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    (r / "prompts").mkdir(parents=True)
    _git(r, "init", "-q", "-b", "main")
    _git(r, "config", "user.email", "test@example.invalid")
    _git(r, "config", "user.name", "test")
    (r / "prompts" / "generator.md").write_text(BASE, encoding="utf-8", newline="\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "base")
    return r


def _proposal(conn, verdict):
    pid = conn.execute(
        "INSERT INTO agent.change_proposals (diagnosis, diff, replay_results, status, created_at)"
        " VALUES ('**computed numbers**', '-a\n+b', %s, 'proposed', %s) RETURNING proposal_id",
        (
            Jsonb(
                {
                    "new_text": NEW,
                    "new_version": "v5",
                    "base_sha256": hashlib.sha256(BASE.encode()).hexdigest(),
                }
            ),
            NOW,
        ),
    ).fetchone()[0]
    gate.record_verdict(conn, pid, verdict, NOW)
    return pid


def test_messages_fit_discord_and_tag_first():
    big_diff = "\n".join(f"+line {i} " + "x" * 80 for i in range(120))
    ok = gate.proposal_messages(7, "diag " * 400, big_diff, PASS)
    assert "[proposal #7]" in ok[0] and "React ✅" in ok[0] and "60% -> 100%" in ok[0]
    assert all(len(p) <= 1900 for p in ok) and len(ok) == 1 + gate.MAX_DIFF_PARTS
    assert all(p.startswith("[proposal #7] diff ") for p in ok[1:])  # ✅ counts on any part
    blocked = gate.proposal_messages(8, "diag", "+x", BLOCK)
    assert "[proposal #" not in blocked[0] and "blocked" in blocked[0]
    assert "did not improve" in blocked[0]


def test_commit_refuses_stale_base(repo, tmp_path):
    with pytest.raises(gate.GateError, match="changed since"):
        gate.commit_approved(repo, tmp_path / "wt", 1, NEW, "0" * 64, "v5")


@pytest.mark.db
def test_owner_check_commits_on_branch_never_main(migrated_dsn, reader_dsn, repo, tmp_path):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.change_proposals, agent.messages CASCADE")
        pid = _proposal(c, PASS)
        blocked = _proposal(c, BLOCK)
        assert (
            c.execute(
                "SELECT status FROM agent.change_proposals WHERE proposal_id = %s", (blocked,)
            ).fetchone()[0]
            == "rejected"
        )
        for mid, p in (("9101", pid), ("9102", blocked)):
            c.execute(
                "INSERT INTO agent.messages (discord_id, channel_id, author, body, sent_at)"
                " VALUES (%s, '100000000000000023', 'agent', %s, %s)",
                (mid, f"**Change proposal** [proposal #{p}]", NOW),
            )
        c.commit()
    sent = []
    bot = BotCore(
        OWNER,
        reader_dsn,
        LLMClient(None, "chat", True, 45.0),
        SimClock(NOW),
        lambda where, text: sent.append(text) or str(9200 + len(sent)),
        None,
        gate_repo=repo,
        gate_worktree=tmp_path / "wt",
    )
    assert bot.on_reaction(Reaction("9101", "✅", STRANGER)) is None  # owner only
    assert bot.on_reaction(Reaction("9102", "✅", OWNER)) == "not approved"  # failed replay
    assert bot.on_reaction(Reaction("9101", "✅", OWNER)) == "approved"
    assert "committed on `prompts/approved`" in sent[-1]
    assert bot.on_reaction(Reaction("9101", "✅", OWNER)) == "not approved"  # once only
    wt = tmp_path / "wt"
    assert (wt / "prompts" / "generator.md").read_text(encoding="utf-8") == NEW
    log = subprocess.run(
        ["git", "log", "--oneline", "prompts/approved"],  # noqa: S607
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert f"generator v5 (proposal #{pid})" in log
    assert (repo / "prompts" / "generator.md").read_text(encoding="utf-8") == BASE  # main as-is
    with psycopg.connect(migrated_dsn) as c:
        assert (
            c.execute(
                "SELECT status FROM agent.change_proposals WHERE proposal_id = %s", (pid,)
            ).fetchone()[0]
            == "approved"
        )
    with psycopg.connect(reader_dsn) as r, pytest.raises(psycopg.errors.InsufficientPrivilege):
        r.execute("SELECT * FROM agent.change_proposals")  # the bot can't read or edit directly


@pytest.mark.db
def test_stale_proposal_is_superseded_not_approved(migrated_dsn, reader_dsn, repo, tmp_path):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.change_proposals, agent.messages CASCADE")
        pid = c.execute(
            "INSERT INTO agent.change_proposals (diagnosis, diff, replay_results, status,"
            " created_at) VALUES ('d', '-a', %s, 'proposed', %s) RETURNING proposal_id",
            (
                Jsonb(
                    {
                        "new_text": NEW,
                        "new_version": "v5",
                        "base_sha256": hashlib.sha256(b"an older prompt").hexdigest(),
                    }
                ),
                NOW,
            ),
        ).fetchone()[0]
        gate.record_verdict(c, pid, PASS, NOW)
        c.execute(
            "INSERT INTO agent.messages (discord_id, channel_id, author, body, sent_at)"
            " VALUES ('9301', '100000000000000023', 'agent', %s, %s)",
            (f"[proposal #{pid}]", NOW),
        )
        c.commit()
    sent = []
    bot = BotCore(
        OWNER,
        reader_dsn,
        LLMClient(None, "chat", True, 45.0),
        SimClock(NOW),
        lambda where, text: sent.append(text) or "9302",
        None,
        gate_repo=repo,
        gate_worktree=tmp_path / "wt",
    )
    assert bot.on_reaction(Reaction("9301", "✅", OWNER)) == "not approved"
    assert "out of date" in sent[-1]
    with psycopg.connect(migrated_dsn) as c:
        assert (
            c.execute(
                "SELECT status FROM agent.change_proposals WHERE proposal_id = %s", (pid,)
            ).fetchone()[0]
            == "superseded"
        )
    assert not (tmp_path / "wt").exists()  # nothing committed


@pytest.mark.db
def test_post_proposal_records_every_part(migrated_dsn, reader_dsn):
    from agent.outbox import FakeDiscord

    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.messages CASCADE")
        c.commit()
    fake = FakeDiscord()
    diff = "\n".join(f"+line {i} " + "x" * 80 for i in range(40))
    gate.post_proposal(fake, reader_dsn, "100000000000000023", 9, "diag", diff, PASS, NOW)
    with psycopg.connect(migrated_dsn) as c:
        bodies = [b for (b,) in c.execute("SELECT body FROM agent.messages ORDER BY msg_id")]
    assert len(bodies) == len(fake.posts) >= 2
    assert all(gate.proposal_from_message(b) == 9 for b in bodies)


@pytest.mark.db
def test_failed_commit_is_retried_on_next_check(
    migrated_dsn, reader_dsn, repo, tmp_path, monkeypatch
):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.change_proposals, agent.messages CASCADE")
        pid = _proposal(c, PASS)
        c.execute(
            "INSERT INTO agent.messages (discord_id, channel_id, author, body, sent_at)"
            " VALUES ('9401', '100000000000000023', 'agent', %s, %s)",
            (f"[proposal #{pid}]", NOW),
        )
        c.commit()
    sent = []
    bot = BotCore(
        OWNER,
        reader_dsn,
        LLMClient(None, "chat", True, 45.0),
        SimClock(NOW),
        lambda where, text: sent.append(text) or str(9500 + len(sent)),
        None,
        gate_repo=repo,
        gate_worktree=tmp_path / "wt",
    )
    real_git, calls = gate._git, {"n": 0}

    def flaky(cwd, *args):
        if args[0] == "commit" and calls["n"] == 0:
            calls["n"] += 1
            raise gate.GateError("git commit failed: hook not found")
        return real_git(cwd, *args)

    monkeypatch.setattr(gate, "_git", flaky)
    bot.on_reaction(Reaction("9401", "✅", OWNER))
    assert "approved, but not committed" in sent[-1]
    assert bot.on_reaction(Reaction("9401", "✅", OWNER)) == "approved"  # retried
    assert "committed on" in sent[-1] and gate.committed(repo, pid)
    assert bot.on_reaction(Reaction("9401", "✅", OWNER)) == "not approved"  # done: no repeat


@pytest.mark.db
def test_replayed_check_on_decided_proposal_is_silent(migrated_dsn, reader_dsn, repo, tmp_path):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.change_proposals, agent.messages CASCADE")
        pid = _proposal(c, BLOCK)  # rejected by the replay
        c.execute(
            "INSERT INTO agent.messages (discord_id, channel_id, author, body, sent_at)"
            " VALUES ('9601', '100000000000000023', 'agent', %s, %s)",
            (f"[proposal #{pid}]", NOW),
        )
        c.commit()
    sent = []
    bot = BotCore(
        OWNER,
        reader_dsn,
        LLMClient(None, "chat", True, 45.0),
        SimClock(NOW),
        lambda where, text: sent.append(text) or "9602",
        None,
        gate_repo=repo,
        gate_worktree=tmp_path / "wt",
    )
    assert bot.on_reaction(Reaction("9601", "✅", OWNER), replay=True) == "not approved"
    assert sent == []  # startup catch-up doesn't repeat "can't be approved"
    bot.on_reaction(Reaction("9601", "✅", OWNER))
    assert "can't be approved" in sent[-1]  # a live ✅ still gets an answer


@pytest.mark.db
def test_check_commits_opens_pr_and_emails(migrated_dsn, reader_dsn, repo, tmp_path, monkeypatch):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.change_proposals, agent.messages CASCADE")
        pid = _proposal(c, PASS)
        c.execute(
            "INSERT INTO agent.messages (discord_id, channel_id, author, body, sent_at)"
            " VALUES ('9701', '100000000000000023', 'agent', %s, %s)",
            (f"**Change proposal** [proposal #{pid}] computed numbers", NOW),
        )
        c.commit()
    prs, mails, sent = [], [], []

    def fake_pr(repo_, p, version, commit, diagnosis, base=None):
        prs.append((p, version, diagnosis))
        return "https://github.com/DPietrow/Always-On-Investment-Agent/pull/9"

    monkeypatch.setattr(gate, "open_pr", fake_pr)
    bot = BotCore(
        OWNER,
        reader_dsn,
        LLMClient(None, "chat", True, 45.0),
        SimClock(NOW),
        lambda where, text: sent.append(text) or "9702",
        None,
        gate_repo=repo,
        gate_worktree=tmp_path / "wt",
        publish=True,
        notify=lambda s, b: mails.append((s, b)),
    )
    assert bot.on_reaction(Reaction("9701", "✅", OWNER)) == "approved"
    assert prs == [(pid, "v5", f"**Change proposal** [proposal #{pid}] computed numbers")]
    pr = "https://github.com/DPietrow/Always-On-Investment-Agent/pull/9"
    assert f"PR ready for review: {pr} (e-mailed you)" in sent[-1]
    assert "pull/9" in mails[0][1]


@pytest.mark.db
def test_owner_cross_rejects_an_open_proposal_once(migrated_dsn, reader_dsn, repo, tmp_path):
    """Owner request 2026-12-07: ❌ rejects (and it stops counting as waiting)."""
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.change_proposals, agent.messages CASCADE")
        pid = _proposal(c, PASS)
        c.execute(
            "INSERT INTO agent.messages (discord_id, channel_id, author, body, sent_at)"
            " VALUES ('9701', '100000000000000023', 'agent', %s, %s)",
            (f"**Change proposal** [proposal #{pid}]", NOW),
        )
        c.commit()
    sent = []
    bot = BotCore(
        OWNER,
        reader_dsn,
        LLMClient(None, "chat", True, 45.0),
        SimClock(NOW),
        lambda where, text: sent.append(text) or str(9800 + len(sent)),
        None,
        gate_repo=repo,
        gate_worktree=tmp_path / "wt",
    )
    assert bot.on_reaction(Reaction("9701", "❌", STRANGER)) is None
    assert bot.on_reaction(Reaction("9701", "❌", OWNER)) == "rejected"
    assert sent == [f"❌ Proposal #{pid} rejected: the generator prompt stays as it is."]
    assert bot.on_reaction(Reaction("9701", "❌", OWNER), replay=True) is None  # once only
    assert bot.on_reaction(Reaction("9701", "✅", OWNER)) == "not approved"  # decided
    with psycopg.connect(migrated_dsn) as c:
        assert c.execute(
            "SELECT status, decided_at IS NOT NULL FROM agent.change_proposals"
            " WHERE proposal_id = %s",
            (pid,),
        ).fetchone() == ("rejected", True)
