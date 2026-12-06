"""P5.4: encryption round trip, retention, and a real dump -> restore drill as the backup role."""

import datetime as dt
import os

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from agent import backup, db
from agent.clock import ET, SimClock, at_et


def test_encrypt_round_trip_and_tamper(tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "CHUNK", 1000)  # several chunks
    src, enc, out = tmp_path / "a.dump", tmp_path / "a.enc", tmp_path / "b.dump"
    data = os.urandom(4321)
    src.write_bytes(data)
    backup.encrypt_file(src, enc, "pass phrase")
    assert data not in enc.read_bytes()
    backup.decrypt_file(enc, out, "pass phrase")
    assert out.read_bytes() == data
    with pytest.raises(backup.BackupError, match="authentication"):
        backup.decrypt_file(enc, out, "wrong")
    raw = enc.read_bytes()
    (tmp_path / "t.enc").write_bytes(raw[:-1200])  # drop the final chunk
    with pytest.raises(backup.BackupError):
        backup.decrypt_file(tmp_path / "t.enc", out, "pass phrase")
    flipped = bytearray(raw)
    flipped[100] ^= 1
    (tmp_path / "f.enc").write_bytes(bytes(flipped))
    with pytest.raises(backup.BackupError):
        backup.decrypt_file(tmp_path / "f.enc", out, "pass phrase")


def test_retention(tmp_path):
    now = dt.datetime(2026, 3, 20, 2, 0, tzinfo=ET)
    for days in (1, 13, 15, 30):
        (tmp_path / f"agent-{now - dt.timedelta(days=days):%Y%m%d-%H%M}.dump").write_bytes(b"x")
    (tmp_path / "notes.txt").write_text("keep me")
    removed = backup.prune_local(tmp_path, now)
    assert len(removed) == 2 and (tmp_path / "notes.txt").exists()
    assert len(list(tmp_path.glob("*.dump"))) == 2


def test_offsite_keeps_eight(tmp_path):
    local, off = tmp_path / "l", tmp_path / "o"
    local.mkdir()
    off.mkdir()
    for i in range(10):
        (off / f"agent-202601{i + 10:02d}-0200.dump.enc").write_bytes(b"old")
    (local / "agent-20260320-0200.dump").write_bytes(b"dump")
    dst = backup.offsite(local, off, "pw")
    assert dst.name == "agent-20260320-0200.dump.enc"
    assert len(list(off.glob("*.enc"))) == backup.OFFSITE_KEEP


@pytest.mark.db
@pytest.mark.local
def test_dump_as_backup_role_and_restore_drill(tmp_path, migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.memory_items CASCADE")
        c.execute(
            "INSERT INTO agent.memory_items (kind, content, status, created_at) VALUES"
            " ('preference', 'drill row', 'active', now())"
        )
        c.commit()
    backup_dsn = make_conninfo(db.role_dsn("backup", "test"), dbname=db.dbname_of(migrated_dsn))
    dump = backup.nightly(backup_dsn, tmp_path, SimClock(at_et(dt.date(2026, 3, 20), 2)))
    assert dump.name == "agent-20260320-0200.dump"
    enc = backup.offsite(tmp_path, tmp_path / "off", "drill pass")
    assert backup.restore_drill(enc, migrated_dsn, passphrase="drill pass") == {}
    scratch = make_conninfo(migrated_dsn, dbname="agent_restore_drill_test")
    assert backup.row_counts(scratch)["agent.memory_items"] == 1  # RLS rows were dumped


@pytest.mark.db
@pytest.mark.local
def test_drill_uses_dump_time_counts_while_source_keeps_changing(tmp_path, migrated_dsn):
    backup_dsn = make_conninfo(db.role_dsn("backup", "test"), dbname=db.dbname_of(migrated_dsn))
    dump = backup.nightly(backup_dsn, tmp_path, SimClock(at_et(dt.date(2026, 3, 21), 2)))
    assert backup.manifest(dump).exists()
    with psycopg.connect(migrated_dsn) as c:  # the live database moves on after the dump
        c.execute(
            "INSERT INTO agent.memory_items (kind, content, status, created_at) VALUES"
            " ('preference', 'after dump', 'proposed', now())"
        )
        c.commit()
    enc = backup.offsite(tmp_path, tmp_path / "off", "pw")
    assert backup.manifest(enc).exists()
    assert backup.restore_drill(enc, migrated_dsn, passphrase="pw") == {}
