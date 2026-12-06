import datetime as dt

import pytest

from agent.clock import ET, Clock, SimClock, SystemClock, at_et


def test_system_clock_is_aware_eastern():
    now = SystemClock().now()
    assert now.tzinfo is not None
    assert now.utcoffset() in (dt.timedelta(hours=-5), dt.timedelta(hours=-4))
    assert isinstance(SystemClock(), Clock)


def test_sim_clock_set_and_advance():
    c = SimClock(at_et(dt.date(2026, 3, 6), 18))
    assert c.today() == dt.date(2026, 3, 6)
    c.advance(dt.timedelta(hours=7))
    assert c.now() == at_et(dt.date(2026, 3, 7), 1)
    c.set(at_et(dt.date(2026, 3, 9), 8, 30))
    assert c.now().hour == 8 and c.now().minute == 30
    assert isinstance(c, Clock)


def test_sim_clock_never_moves_backwards():
    c = SimClock(at_et(dt.date(2026, 3, 6), 18))
    with pytest.raises(ValueError, match="backwards"):
        c.set(at_et(dt.date(2026, 3, 6), 17))
    with pytest.raises(ValueError):
        c.advance(dt.timedelta(seconds=-1))


def test_naive_datetimes_rejected():
    with pytest.raises(ValueError, match="naive"):
        SimClock(dt.datetime(2026, 1, 1, 9))  # noqa: DTZ001


def test_sim_clock_normalises_to_eastern():
    c = SimClock(dt.datetime(2026, 7, 1, 12, tzinfo=dt.UTC))
    assert c.now().tzinfo == ET
    assert c.now().hour == 8  # EDT = UTC-4


def test_at_et_handles_dst():
    winter = at_et(dt.date(2026, 1, 15), 8, 30)
    summer = at_et(dt.date(2026, 7, 15), 8, 30)
    assert winter.utcoffset() == dt.timedelta(hours=-5)
    assert summer.utcoffset() == dt.timedelta(hours=-4)
