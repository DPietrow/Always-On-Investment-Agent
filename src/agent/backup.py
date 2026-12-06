"""Backups (P5.4, project plan 6.4).

* ``nightly``: ``pg_dump -Fc`` as the least-privilege ``backup`` role (``--role
  pg_read_all_data --enable-row-security``) into the local backup folder; 14-day retention.
* ``offsite``: the newest dump, encrypted (AES-256-GCM, key from the ``backup-key`` passphrase
  via scrypt), copied to the offsite folder (a cloud-synced drive); 8 copies kept.
* ``restore_drill``: decrypt/restore a dump into a scratch ``*_test`` database and compare
  exact row counts of every table with the source.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import struct
import subprocess
from pathlib import Path

import psycopg
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from agent import db
from agent.clock import ET, Clock

LOCAL_KEEP_DAYS = 14
OFFSITE_KEEP = 8
DUMP_RE = re.compile(r"^agent-(\d{8})-(\d{4})\.dump$")
ENC_RE = re.compile(r"^agent-(\d{8})-(\d{4})\.dump\.enc$")
MAGIC = b"IAB1"
CHUNK = 4 * 1024 * 1024
PG_BIN = Path(r"C:\Program Files\PostgreSQL\17\bin")


class BackupError(RuntimeError):
    pass


def _tool(name: str) -> str:
    exe = PG_BIN / f"{name}.exe"
    if exe.exists():
        return str(exe)
    found = shutil.which(name)
    if not found:
        raise BackupError(f"{name} not found (PostgreSQL 17 client tools)")
    return found


def _pg_env(dsn: str) -> tuple[list[str], dict[str, str]]:
    """Connection args for pg tools; the password goes through the environment, never argv."""
    d = conninfo_to_dict(dsn)
    env = {**os.environ, "PGPASSWORD": str(d.get("password", ""))}
    args = [
        "-h",
        str(d.get("host", "localhost")),
        "-p",
        str(d.get("port", 5432)),
        "-U",
        str(d["user"]),
    ]
    return args, env


def _run(cmd: list[str], env: dict[str, str]) -> None:
    res = subprocess.run(  # noqa: S603 - fixed argument lists, no shell
        cmd, env=env, capture_output=True, text=True, timeout=3600, check=False
    )
    if res.returncode != 0:
        # stderr from pg tools carries no password (it is only in the environment)
        raise BackupError(f"{Path(cmd[0]).name} failed: {res.stderr.strip()[-400:]}")


# ------------------------------------------------------------------------------- nightly


def nightly(dsn: str, out_dir: Path, clock: Clock) -> Path:
    """Dump ``dsn``'s database (connect as ``backup``) and apply local retention."""
    out_dir.mkdir(parents=True, exist_ok=True)
    now = clock.now().astimezone(ET)
    target = out_dir / f"agent-{now:%Y%m%d-%H%M}.dump"
    tmp = target.with_suffix(".dump.partial")
    args, env = _pg_env(dsn)
    # Row counts taken in the very snapshot pg_dump uses, so the restore drill can compare
    # exactly even though the live database keeps changing.
    with psycopg.connect(dsn) as snap:
        snap.execute("SET ROLE pg_read_all_data")
        snap.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        snapshot = snap.execute("SELECT pg_export_snapshot()").fetchone()[0]
        counts = _counts(snap)
        _run(
            [
                _tool("pg_dump"),
                *args,
                "-d",
                db.dbname_of(dsn),
                "-Fc",
                "--no-owner",
                "--role",
                "pg_read_all_data",
                "--enable-row-security",
                "--snapshot",
                snapshot,
                "-f",
                str(tmp),
            ],
            env,
        )
        snap.rollback()
    tmp.replace(target)  # only complete dumps get the final name
    manifest(target).write_text(json.dumps(counts, indent=1, sort_keys=True), encoding="utf-8")
    prune_local(out_dir, now)
    return target


def manifest(dump: Path) -> Path:
    """Row counts at dump time (table names and counts only: no row data)."""
    name = dump.name[:-4] if dump.name.endswith(".enc") else dump.name
    return dump.with_name(name + ".counts.json")


def _stamp(name: str, pattern: re.Pattern) -> dt.datetime | None:
    m = pattern.match(name)
    if not m:
        return None
    return dt.datetime.strptime(m[1] + m[2], "%Y%m%d%H%M").replace(tzinfo=ET)


def prune_local(out_dir: Path, now: dt.datetime, keep_days: int = LOCAL_KEEP_DAYS) -> list[Path]:
    removed = []
    for f in out_dir.iterdir():
        stamp = _stamp(f.name, DUMP_RE)
        if stamp is not None and now - stamp > dt.timedelta(days=keep_days):
            f.unlink()
            manifest(f).unlink(missing_ok=True)
            removed.append(f)
    return removed


def latest_dump(out_dir: Path) -> Path | None:
    dumps = sorted(
        (f for f in out_dir.glob("agent-*.dump") if DUMP_RE.match(f.name)), key=lambda f: f.name
    )
    return dumps[-1] if dumps else None


# ------------------------------------------------------------------------------ encryption


def _key(passphrase: str, salt: bytes) -> bytes:
    return Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(passphrase.encode())


def encrypt_file(src: Path, dst: Path, passphrase: str) -> None:
    """Chunked AES-GCM; each chunk's AAD binds its index and whether it is the last one, so
    truncation, reordering and tampering are all detected on decrypt."""
    salt, prefix = os.urandom(16), os.urandom(8)
    aes = AESGCM(_key(passphrase, salt))
    tmp = dst.with_suffix(dst.suffix + ".partial")
    with src.open("rb") as fin, tmp.open("wb") as fout:
        fout.write(MAGIC + salt + prefix)
        i, chunk = 0, fin.read(CHUNK)
        while True:
            nxt = fin.read(CHUNK)
            last = not nxt
            nonce = prefix + struct.pack(">I", i)
            ct = aes.encrypt(nonce, chunk, struct.pack(">I?", i, last))
            fout.write(struct.pack(">I", len(ct)) + ct)
            if last:
                break
            i, chunk = i + 1, nxt
    tmp.replace(dst)


def decrypt_file(src: Path, dst: Path, passphrase: str) -> None:
    with src.open("rb") as fin, dst.open("wb") as fout:
        head = fin.read(28)
        if head[:4] != MAGIC:
            raise BackupError("not an agent backup file")
        aes = AESGCM(_key(passphrase, head[4:20]))
        prefix, i, done = head[20:28], 0, False
        while not done:
            raw = fin.read(4)
            if len(raw) < 4:
                raise BackupError("backup file is truncated")
            ct = fin.read(struct.unpack(">I", raw)[0])
            nonce = prefix + struct.pack(">I", i)
            for last in (False, True):
                try:
                    fout.write(aes.decrypt(nonce, ct, struct.pack(">I?", i, last)))
                    done = last
                    break
                except InvalidTag:
                    continue
            else:
                raise BackupError("backup file failed authentication (wrong key or tampered)")
            i += 1
        if fin.read(1):
            raise BackupError("unexpected data after the last chunk")


def offsite(local_dir: Path, offsite_dir: Path, passphrase: str) -> Path:
    src = latest_dump(local_dir)
    if src is None:
        raise BackupError(f"no dump in {local_dir}")
    offsite_dir.mkdir(parents=True, exist_ok=True)
    dst = offsite_dir / (src.name + ".enc")
    encrypt_file(src, dst, passphrase)
    if manifest(src).exists():
        shutil.copyfile(manifest(src), manifest(dst))
    copies = sorted(f for f in offsite_dir.iterdir() if ENC_RE.match(f.name))
    for old in copies[:-OFFSITE_KEEP]:
        old.unlink()
        manifest(old).unlink(missing_ok=True)
    return dst


# ---------------------------------------------------------------------------- restore drill


def row_counts(dsn: str) -> dict[str, int]:
    with psycopg.connect(dsn) as conn:
        return _counts(conn)


def _counts(conn: psycopg.Connection) -> dict[str, int]:
    tables = conn.execute(
        "SELECT schemaname, tablename FROM pg_tables WHERE schemaname NOT IN"
        " ('pg_catalog', 'information_schema') ORDER BY 1, 2"
    ).fetchall()
    return {
        f"{s}.{t}": conn.execute(
            sql.SQL("SELECT count(*) FROM {}.{}").format(sql.Identifier(s), sql.Identifier(t))
        ).fetchone()[0]
        for s, t in tables
    }


def restore_drill(
    dump: Path,
    source_owner_dsn: str,
    scratch_db: str = "agent_restore_drill_test",
    passphrase: str | None = None,
) -> dict[str, tuple[int, int]]:
    """Restore ``dump`` (``.enc`` needs ``passphrase``) into ``scratch_db``; returns mismatches
    ``{table: (expected, restored)}`` (empty = pass). Expected counts come from the dump's
    manifest (same snapshot as the dump); without one, from the source database now."""
    scratch = make_conninfo(source_owner_dsn, dbname=scratch_db)
    db.recreate_test_database(scratch)  # refuses anything not named *_test
    plain = dump
    if dump.name.endswith(".enc"):
        if passphrase is None:
            raise BackupError("encrypted dump needs the backup passphrase")
        plain = dump.with_name(dump.name[:-4] + ".drill")
        decrypt_file(dump, plain, passphrase)
    try:
        args, env = _pg_env(scratch)
        _run(
            [
                _tool("pg_restore"),
                *args,
                "-d",
                scratch_db,
                "--no-owner",
                "--exit-on-error",
                str(plain),
            ],
            env,
        )
    finally:
        if plain != dump:
            plain.unlink(missing_ok=True)
    m = manifest(dump)
    src = json.loads(m.read_text(encoding="utf-8")) if m.exists() else row_counts(source_owner_dsn)
    dst = row_counts(scratch)
    return {t: (n, dst.get(t, -1)) for t, n in src.items() if dst.get(t, -1) != n}
