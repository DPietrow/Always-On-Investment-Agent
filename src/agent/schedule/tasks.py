"""Windows Task Scheduler definitions (P5.5).

One task per scheduled job (from ``JOBS``), plus the bot (at startup and logon, restarted on
failure, no time limit), recovery (startup with a delay, resume from sleep, logon) and the
Ollama server at startup (the Ollama app only starts at logon, so after an unattended restart,
e.g. Windows Update at night, the morning jobs had no embeddings: Dec 9 2026). Every
action runs ``agent run <job>``, which re-checks the job's day rule (trading days, contribution
windows), so triggers can be simple calendar triggers. Morning jobs get ``WakeToRun``.

Registration (P5.6, H16) fills in the owner's account; nothing here touches the system.
"""

from __future__ import annotations

import datetime as dt
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

from defusedxml import ElementTree

from agent.schedule import jobs as J

NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
FOLDER = "\\InvestmentAgent\\"
WAKE_HOURS = range(5, 10)  # 05:00-09:59: wake the PC for the morning pipeline
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
ANCHOR = dt.date(2026, 1, 1)
RESUME_QUERY = (
    "<QueryList><Query Id='0' Path='System'><Select Path='System'>*[System[Provider"
    "[@Name='Microsoft-Windows-Power-Troubleshooter'] and EventID=1]]</Select></Query>"
    "</QueryList>"
)


@dataclass(frozen=True)
class TaskDef:
    name: str
    description: str
    triggers: str
    command: str
    arguments: str
    workdir: str
    wake: bool = False
    time_limit: str = "PT4H"
    restart_on_failure: bool = False

    def xml(self) -> str:
        restart = (
            "<RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure>"
            if self.restart_on_failure
            else ""
        )
        return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="{NS}">
  <RegistrationInfo>
    <Author>investment-agent</Author>
    <Description>{escape(self.description)}</Description>
    <URI>{escape(FOLDER + self.name)}</URI>
  </RegistrationInfo>
  <Triggers>
{self.triggers}
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>__OWNER__</UserId>
      <LogonType>Password</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>{str(self.wake).lower()}</WakeToRun>
    <ExecutionTimeLimit>{self.time_limit}</ExecutionTimeLimit>
    <Priority>7</Priority>
    {restart}
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(self.command)}</Command>
      <Arguments>{escape(self.arguments)}</Arguments>
      <WorkingDirectory>{escape(self.workdir)}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _start(hour: int, minute: int) -> str:
    return f"{ANCHOR}T{hour:02d}:{minute:02d}:00"


def _weekly(days: str) -> str:
    return (
        "<ScheduleByWeek><WeeksInterval>1</WeeksInterval>"
        f"<DaysOfWeek>{days}</DaysOfWeek></ScheduleByWeek>"
    )


def _calendar_trigger(spec: J.JobSpec) -> str:
    start = (
        f"<StartBoundary>{_start(spec.hour, spec.minute)}</StartBoundary><Enabled>true</Enabled>"
    )
    rule = spec.runs_on
    if rule in (J.weekdays, J.trading_days):
        days = "".join(f"<{d} />" for d in DAYS[:5])
        sched = _weekly(days)
    elif rule is J.sundays:
        sched = _weekly("<Sunday />")
    elif rule is J.first_of_month:
        months = "".join(
            f"<{m} />"
            for m in (
                "January",
                "February",
                "March",
                "April",
                "May",
                "June",
                "July",
                "August",
                "September",
                "October",
                "November",
                "December",
            )
        )
        sched = (
            f"<ScheduleByMonth><DaysOfMonth><Day>1</Day></DaysOfMonth><Months>{months}"
            "</Months></ScheduleByMonth>"
        )
    else:  # every_day and the computed rules (contribution windows): `agent run` re-checks
        sched = "<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>"
    return f"    <CalendarTrigger>{start}{sched}</CalendarTrigger>"


def _iso_duration(td: dt.timedelta) -> str:
    minutes = int(td.total_seconds() // 60)
    h, m = divmod(minutes, 60)
    return "PT" + (f"{h}H" if h else "") + (f"{m}M" if m or not h else "")


def find_ollama() -> str:
    """ollama.exe for the boot task: on PATH, else the per-user install location, else that
    location unexpanded (Task Scheduler expands %VARS% in the command)."""
    found = shutil.which("ollama")
    if found:
        return found
    local = os.environ.get("LOCALAPPDATA")
    if local and (Path(local) / "Programs" / "Ollama" / "ollama.exe").exists():
        return str(Path(local) / "Programs" / "Ollama" / "ollama.exe")
    return r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe"


def task_defs(
    repo: Path, jobs: tuple[J.JobSpec, ...] = J.JOBS, ollama: str | None = None
) -> list[TaskDef]:
    exe = str(repo / ".venv" / "Scripts" / "agent.exe")
    out: list[TaskDef] = []
    seen: set[str] = set()
    for spec in jobs:
        trig = _calendar_trigger(spec)
        if spec.name in seen:  # a job with two times (e.g. sync-portfolio) -> one task
            prev = next(t for t in out if t.name == spec.name)
            out[out.index(prev)] = TaskDef(
                **{
                    **prev.__dict__,
                    "triggers": prev.triggers + "\n" + trig,
                    "wake": prev.wake or spec.hour in WAKE_HOURS,
                }
            )
            continue
        seen.add(spec.name)
        out.append(
            TaskDef(
                name=spec.name,
                description=f"{spec.name} ({spec.role}): {spec.note}"[:250],
                triggers=trig,
                command=exe,
                arguments=f"run {spec.name}",
                workdir=str(repo),
                wake=spec.hour in WAKE_HOURS,
                time_limit=_iso_duration(spec.deadline),
            )
        )
    out.append(
        TaskDef(
            name="bot",
            description="Discord bot (owner-only); restarted on failure",
            triggers="    <BootTrigger><Enabled>true</Enabled></BootTrigger>\n"
            "    <LogonTrigger><Enabled>true</Enabled></LogonTrigger>",
            command=exe,
            arguments="bot",
            workdir=str(repo),
            time_limit="PT0S",
            restart_on_failure=True,
        )
    )
    out.append(
        TaskDef(
            name="recover",
            description="Recovery after the PC was off or asleep (project plan 7.4)",
            triggers="    <BootTrigger><Enabled>true</Enabled><Delay>PT2M</Delay></BootTrigger>\n"
            "    <LogonTrigger><Enabled>true</Enabled><Delay>PT1M</Delay></LogonTrigger>\n"
            "    <EventTrigger><Enabled>true</Enabled><Delay>PT1M</Delay>"
            f"<Subscription>{escape(RESUME_QUERY)}</Subscription></EventTrigger>",
            command=exe,
            arguments="run recover",
            workdir=str(repo),
            time_limit="PT2H",
        )
    )
    out.append(
        TaskDef(
            name="ollama",
            description="Ollama server (local embeddings) from startup, before anyone logs on;"
            " restarted on failure. The Ollama app at logon finds it running.",
            triggers="    <BootTrigger><Enabled>true</Enabled></BootTrigger>",
            command=ollama or find_ollama(),
            arguments="serve",
            workdir=str(repo),
            time_limit="PT0S",
            restart_on_failure=True,
        )
    )
    return out


REQUIRED = (
    "RegistrationInfo/URI",
    "Triggers",
    "Principals/Principal/LogonType",
    "Settings/ExecutionTimeLimit",
    "Settings/WakeToRun",
    "Actions/Exec/Command",
)


def validate(xml: str) -> list[str]:
    """Structural checks (the official XSD is not shipped with Windows): well-formed, right
    namespace, required elements, at least one trigger, Password logon, no stray elevation."""
    try:
        root = ElementTree.fromstring(xml.replace('encoding="UTF-16"', ""))
    except ElementTree.ParseError as e:
        return [f"not well-formed: {e}"]
    errs = []
    if root.tag != f"{{{NS}}}Task":
        errs.append(f"root is {root.tag}")
    q = {"t": NS}
    for path in REQUIRED:
        if root.find("t:" + path.replace("/", "/t:"), q) is None:
            errs.append(f"missing {path}")
    trig = root.find("t:Triggers", q)
    if trig is not None and len(trig) == 0:
        errs.append("no triggers")
    if root.findtext("t:Principals/t:Principal/t:RunLevel", namespaces=q) != "LeastPrivilege":
        errs.append("RunLevel must be LeastPrivilege")
    return errs


def export(repo: Path, out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for t in task_defs(repo):
        p = out_dir / f"{t.name}.xml"
        p.write_text(t.xml(), encoding="utf-16")
        paths.append(p)
    return paths


def listing(repo: Path) -> list[str]:
    rows = []
    for t in task_defs(repo):
        kinds = [
            k
            for k in ("CalendarTrigger", "BootTrigger", "LogonTrigger", "EventTrigger")
            if k in t.triggers
        ]
        prog = "agent" if t.command.endswith("agent.exe") else Path(t.command).stem.lower()
        rows.append(
            f"{FOLDER}{t.name:<22} wake={'Y' if t.wake else 'n'} limit={t.time_limit:<7}"
            f" {'+'.join(kinds)}  -> {prog} {t.arguments}"
        )
    return rows
