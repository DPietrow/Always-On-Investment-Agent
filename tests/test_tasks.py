"""P5.5: Task Scheduler XML for every job, the bot and recovery."""

import datetime as dt
import subprocess
import sys
from pathlib import Path

import pytest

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
    assert "<ExecutionTimeLimit>PT12H</ExecutionTimeLimit>" in rec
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


@pytest.mark.local
@pytest.mark.skipif(sys.platform != "win32", reason="Task Scheduler is Windows-only")
def test_task_scheduler_accepts_every_definition(tmp_path):
    """Task Scheduler itself parses each XML (ITaskDefinition.XmlText) without registering."""
    paths = tasks.export(REPO, tmp_path)
    script = (
        "$s = New-Object -ComObject Schedule.Service; $s.Connect(); "
        "foreach ($f in Get-ChildItem '" + str(tmp_path) + "' -Filter *.xml) { "
        "$x = (Get-Content $f.FullName -Raw -Encoding Unicode).Replace('__OWNER__', "
        r"'WORKGROUP\owner'); $d = $s.NewTask(0); $d.XmlText = $x; "
        "Write-Output ($f.BaseName + ' ' + $d.Principal.LogonType) }"
    )
    out = subprocess.run(  # noqa: S603 - fixed command
        ["powershell", "-NoProfile", "-Command", script],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert len(out) == 2 * len(paths)
    assert all(v == "1" for v in out[1::2])  # password logon: runs while logged off


def test_recover_outlasts_the_chain_it_runs_inline():
    """Dec 15 2026: a 2 h limit killed recovery inside ingest-evening (~2.5 h). Its limit
    covers every deadline on the way to the day's report, so a job can't be cut off by it."""
    deadline = {s.name: s.deadline for s in J.JOBS}
    assert tasks.recover_limit() == sum(
        (deadline[n] for n in ("ingest-evening", "ingest-morning", "newsletter-poll", "report")),
        dt.timedelta(),
    )
    assert tasks.recover_limit() >= deadline["ingest-evening"] + deadline["report"]
