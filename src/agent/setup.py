"""Idempotent machine setup (P0.10), called by ``scripts/windows/setup.ps1``.

Steps: data folder tree -> config.yaml (from the example if missing) -> validate config ->
databases ``agent`` and ``agent_test`` + migrations -> job-role passwords in Credential
Manager -> Ollama embedding model. A second run changes nothing.
"""

from __future__ import annotations

import secrets as pysecrets
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import psycopg
from psycopg import sql

from agent import db, migrate
from agent.config import agent_home, config_path, load_config
from agent.inbox.embed import EMBED_MODEL
from agent.secrets import get_secret, has_secret, set_secret

DATA_DIRS = ("secrets", "imports", "reports", "logs", "backups")
JOB_ROLES = (
    "ingest_writer",
    "broker_sync",
    "agent_reader",
    "evaluator",
    "scheduler",
    "backup",
    "chat_reader",
)
REPO_ROOT = Path(__file__).resolve().parents[2]


class SetupIncomplete(RuntimeError):
    """Setup needs the owner to do something (message says what) before it can continue."""


@dataclass
class SetupReport:
    changes: list[str] = field(default_factory=list)

    def changed(self, what: str) -> None:
        self.changes.append(what)


def ensure_folders(report: SetupReport, home: Path | None = None) -> Path:
    home = home or agent_home()
    for name in ("", *DATA_DIRS):
        path = home / name
        if not path.is_dir():
            path.mkdir(parents=True)
            report.changed(f"created folder {path}")
    return home


def ensure_config(report: SetupReport) -> None:
    path = config_path()
    if path.is_file():
        return
    shutil.copy(REPO_ROOT / "config.example.yaml", path)
    report.changed(f"created {path} from config.example.yaml")
    raise SetupIncomplete(f"Edit {path} (replace every example value), then run setup again.")


def ensure_databases(report: SetupReport) -> None:
    cfg = load_config()
    get_secret("pg-owner")  # fail closed with a clear message if missing
    for target in ("live", "test"):
        dsn = db.owner_dsn(target, cfg)
        if db.ensure_database(dsn):
            report.changed(f"created database {db.dbname_of(dsn)}")
        with psycopg.connect(dsn) as conn:
            applied = migrate.migrate(conn)
        if applied:
            report.changed(f"{db.dbname_of(dsn)}: applied {', '.join(applied)}")


def _set_role_password(owner_dsn: str, role: str, password: str) -> None:
    with psycopg.connect(owner_dsn, autocommit=True) as conn:
        verifier = conn.pgconn.encrypt_password(
            password.encode(), role.encode(), b"scram-sha-256"
        ).decode()
        conn.execute(
            sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(verifier)
            )
        )


def _role_can_login(role: str) -> bool:
    try:
        with psycopg.connect(db.role_dsn(role, "test"), connect_timeout=10) as conn:
            conn.execute("SELECT 1")
        return True
    except psycopg.OperationalError:
        return False


def ensure_role_passwords(report: SetupReport) -> None:
    owner = db.owner_dsn("test")
    for role in JOB_ROLES:
        name = f"pg-{role}"
        if not has_secret(name):
            set_secret(name, pysecrets.token_urlsafe(32))
            _set_role_password(owner, role, get_secret(name))
            report.changed(f"generated password for {role} (Credential Manager: {name})")
        elif not _role_can_login(role):
            _set_role_password(owner, role, get_secret(name))
            report.changed(f"re-applied stored password for {role}")


def ensure_embedding_model(report: SetupReport, model: str = EMBED_MODEL) -> None:
    import ollama

    client = ollama.Client()
    present = {m.model for m in client.list().models}
    if model not in present:
        client.pull(model)
        report.changed(f"pulled Ollama model {model}")


def run_setup() -> SetupReport:
    report = SetupReport()
    ensure_folders(report)
    ensure_config(report)
    ensure_databases(report)
    ensure_role_passwords(report)
    ensure_embedding_model(report)
    return report
