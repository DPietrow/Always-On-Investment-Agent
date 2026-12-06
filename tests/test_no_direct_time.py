"""BUILD_PLAN A.6: all "now" comes from agent.clock; nothing else in src/ reads system time."""

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
ALLOWED = {SRC / "agent" / "clock.py"}

FORBIDDEN = re.compile(
    r"""
      \bdatetime\s*\.\s*(now|utcnow|today)\s*\(     # datetime.now(), datetime.datetime.now() ...
    | \bdate\s*\.\s*today\s*\(                      # date.today()
    | \btime\s*\.\s*(time|time_ns|monotonic|localtime|gmtime|ctime)\s*\(  # time.time() & friends
    | \bTimestamp\s*\.\s*(now|today|utcnow)\s*\(    # pandas
    | \bpendulum\s*\.\s*now\s*\(
    | \bfrom\s+time\s+import\b                      # aliasing time functions
    """,
    re.VERBOSE,
)


def _violations() -> list[str]:
    found = []
    for path in sorted(SRC.rglob("*.py")):
        if path in ALLOWED:
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0]
            if FORBIDDEN.search(code):
                found.append(f"{path.relative_to(SRC)}:{lineno}: {line.strip()}")
    return found


def test_no_direct_time_outside_clock():
    assert _violations() == [], "Use agent.clock instead of reading system time:\n" + "\n".join(
        _violations()
    )


def test_pattern_catches_known_forms():
    for bad in [
        "x = datetime.now()",
        "x = datetime.datetime.now(tz=UTC)",
        "x = datetime.utcnow()",
        "d = date.today()",
        "t = time.time()",
        "t = time.monotonic()",
        "ts = pd.Timestamp.now()",
        "from time import time",
    ]:
        assert FORBIDDEN.search(bad), bad
    for ok in [
        "clock.now()",
        "self.clock.today()",
        "elapsed = timer()",
        "datetime.fromisoformat(s)",
    ]:
        assert not FORBIDDEN.search(ok), ok
