"""P0.2: the pre-commit gitleaks hook blocks a planted fake key in a scratch repo.

The fake token is assembled at runtime so no secret-looking literal exists in this file.
"""

import secrets
import shutil
import string
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.local


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def scratch_repo(tmp_path: Path) -> Path:
    if shutil.which("gitleaks") is None:
        pytest.fail("gitleaks binary not on PATH (install: winget install Gitleaks.Gitleaks)")
    repo = tmp_path / "scratch"
    repo.mkdir()
    assert _git(repo, "init", "-q").returncode == 0
    _git(repo, "config", "user.email", "scratch@example.invalid")
    _git(repo, "config", "user.name", "scratch")
    shutil.copy(REPO_ROOT / ".pre-commit-config.yaml", repo / ".pre-commit-config.yaml")
    install = subprocess.run(  # noqa: S603
        ["uv", "run", "--project", str(REPO_ROOT), "pre-commit", "install"],  # noqa: S607
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert install.returncode == 0, install.stdout + install.stderr
    return repo


def _fake_github_token() -> str:
    alphabet = string.ascii_letters + string.digits
    return "gh" + "p_" + "".join(secrets.choice(alphabet) for _ in range(36))


def test_hook_blocks_planted_key(scratch_repo: Path):
    (scratch_repo / "config.py").write_text(f'TOKEN = "{_fake_github_token()}"\n')
    _git(scratch_repo, "add", "config.py")
    result = _git(scratch_repo, "commit", "-m", "plant fake key")
    assert result.returncode != 0, "commit with a planted key must be blocked"
    assert "gitleaks" in (result.stdout + result.stderr).lower()
    assert _git(scratch_repo, "rev-parse", "--verify", "HEAD").returncode != 0  # nothing committed


def test_hook_allows_clean_commit(scratch_repo: Path):
    (scratch_repo / "clean.txt").write_text("nothing secret here\n")
    _git(scratch_repo, "add", "clean.txt")
    result = _git(scratch_repo, "commit", "-m", "clean")
    assert result.returncode == 0, result.stdout + result.stderr
