"""Approved proposal -> push + pull request (gh) -> e-mail to the owner (fakes only)."""

import base64
import email

import pytest

from agent import notify
from agent.evals import gate


class FakeGmail:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def users(self):
        return self

    def getProfile(self, userId):
        return _Exec({"emailAddress": "owner@example.test"})

    def messages(self):
        return self

    def send(self, userId, body):
        if self.fail:
            raise RuntimeError("insufficient scope")
        self.sent.append(email.message_from_bytes(base64.urlsafe_b64decode(body["raw"])))
        return _Exec({"id": "m1"})


class _Exec:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return self.value


def test_email_goes_to_the_authorized_account_by_default():
    svc = FakeGmail()
    assert notify.send_email("PR ready", "link", service=svc) == "m1"
    msg = svc.sent[0]
    assert msg["To"] == msg["From"] == "owner@example.test" and msg["Subject"] == "PR ready"
    with pytest.raises(notify.NotifyError, match="insufficient scope"):
        notify.send_email("x", "y", service=FakeGmail(fail=True))


def test_open_pr_creates_or_reuses(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(gate, "_git", lambda repo, *a: calls.append(("git", *a)) or "build/x")
    monkeypatch.setattr(
        gate, "_gh", lambda repo, *a: calls.append(("gh", *a)) or "https://github.com/o/r/pull/7\n"
    )
    url = gate.open_pr(tmp_path, 3, "v6", "abc123", "diag")
    assert url == "https://github.com/o/r/pull/7"
    assert ("git", "push", "origin", gate.BRANCH) in calls
    create = next(c for c in calls if c[:3] == ("gh", "pr", "create"))
    assert create[create.index("--base") + 1] == "build/x"

    def exists(repo, *a):
        if a[1] == "create":
            raise gate.GateError("gh pr create failed: a pull request already exists")
        return "https://github.com/o/r/pull/7\n"

    monkeypatch.setattr(gate, "_gh", exists)
    assert gate.open_pr(tmp_path, 3, "v6", "abc123", "diag") == "https://github.com/o/r/pull/7"


def test_publisher_reports_each_step(monkeypatch, tmp_path):
    monkeypatch.setattr(gate, "open_pr", lambda *a, **k: "https://github.com/o/r/pull/7")
    mails = []
    pub = gate.publisher(tmp_path, lambda pid: "diag", lambda s, b: mails.append((s, b)))
    out = pub(3, "v6", "abc123")
    assert out == "PR ready for review: https://github.com/o/r/pull/7 (e-mailed you)"
    assert "pull/7" in mails[0][1] and "proposal #3" in mails[0][0]

    def bad_mail(s, b):
        raise notify.NotifyError("e-mail not sent: no token")

    assert "e-mail not sent" in gate.publisher(tmp_path, lambda p: "d", bad_mail)(3, "v6", "c")

    def no_gh(*a, **k):
        raise gate.GateError("GitHub CLI (gh) is not installed")

    monkeypatch.setattr(gate, "open_pr", no_gh)
    out = gate.publisher(tmp_path, lambda p: "d", lambda s, b: None)(3, "v6", "c")
    assert out.startswith("PR not opened (GitHub CLI (gh) is not installed)")
