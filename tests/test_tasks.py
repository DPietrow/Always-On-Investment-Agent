"""P5.5: Task Scheduler XML for every job, the bot and recovery."""

from pathlib import Path

from agent.schedule import jobs as J
from agent.schedule import tasks

REPO = Path(r"C:\repos\Always-On-Investment-Agent")


def test_every_job_has_one_valid_task():
    defs = {t.name: t for t in tasks.task_defs(REPO)}
    assert {s.name for s in J.JOBS} | {"bot", "recover"} == set(defs)
    for t in defs.values():
        assert tasks.validate(t.xml()) == [], t.name


def test_wake_and_limits():
    defs = {t.name: t for t in tasks.task_defs(REPO)}
    assert defs["report"].wake and defs["ingest-morning"].wake
    assert not defs["ingest-evening"].wake and not defs["maintenance"].wake
    assert defs["report"].time_limit == "PT3H30M"
    bot = defs["bot"].xml()
    assert "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>" in bot and "<RestartOnFailure>" in bot
    rec = defs["recover"].xml()
    assert "BootTrigger" in rec and "Power-Troubleshooter" in rec and "LogonTrigger" in rec


def test_two_times_one_task():
    sync = next(t for t in tasks.task_defs(REPO) if t.name == "sync-portfolio")
    assert sync.triggers.count("<CalendarTrigger>") == 2


def test_trigger_shapes():
    defs = {t.name: t for t in tasks.task_defs(REPO)}
    assert "<Friday />" in defs["report"].triggers and "<Saturday />" not in defs["report"].triggers
    assert "<Sunday />" in defs["judge-weekly"].triggers
    assert "ScheduleByMonth" in defs["calibrate-monthly"].triggers
    assert "ScheduleByDay" in defs["buy-candidates"].triggers  # agent run re-checks the rule


def test_validate_catches_problems():
    good = tasks.task_defs(REPO)[0].xml()
    assert tasks.validate(good.replace("LeastPrivilege", "HighestAvailable"))
    assert tasks.validate(good.replace("<Command>", "<Cmd>").replace("</Command>", "</Cmd>"))
    assert tasks.validate("<Task>") != []


def test_export_writes_utf16(tmp_path):
    paths = tasks.export(REPO, tmp_path)
    assert len(paths) == len(tasks.task_defs(REPO))
    assert paths[0].read_bytes()[:2] in (b"\xff\xfe", b"\xfe\xff")
    assert len(tasks.listing(REPO)) == len(paths)


def test_iso_duration():
    import datetime as dt

    assert tasks._iso_duration(dt.timedelta(minutes=25)) == "PT25M"
    assert tasks._iso_duration(dt.timedelta(hours=4)) == "PT4H"
    assert tasks._iso_duration(dt.timedelta(hours=3, minutes=30)) == "PT3H30M"
