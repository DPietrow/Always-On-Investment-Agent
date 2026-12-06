import datetime as dt

import pytest

from agent.schedule import calendar as cal

D = dt.date


@pytest.mark.parametrize(
    "holiday",
    [
        D(2026, 1, 1),  # New Year's Day
        D(2026, 1, 19),  # MLK Day
        D(2026, 4, 3),  # Good Friday
        D(2026, 5, 25),  # Memorial Day
        D(2026, 7, 3),  # Independence Day observed (July 4 is a Saturday)
        D(2026, 11, 26),  # Thanksgiving
        D(2026, 12, 25),  # Christmas
    ],
)
def test_known_holidays_closed(holiday):
    assert not cal.is_trading_day(holiday)


def test_weekend_closed_weekday_open():
    assert not cal.is_trading_day(D(2026, 12, 5))  # Saturday
    assert cal.is_trading_day(D(2026, 12, 4))


def test_early_closes():
    assert cal.is_early_close(D(2026, 11, 27))  # day after Thanksgiving
    assert cal.is_early_close(D(2026, 12, 24))
    assert not cal.is_early_close(D(2026, 12, 23))
    assert cal.market_close(D(2026, 11, 27)).hour == 13
    assert cal.market_close(D(2026, 12, 23)).hour == 16


def test_previous_and_next_trading_day():
    assert cal.previous_trading_day(D(2026, 11, 27)) == D(2026, 11, 25)  # skips Thanksgiving
    assert cal.next_trading_day(D(2026, 12, 24)) == D(2026, 12, 28)  # skips Christmas + weekend
    assert cal.previous_trading_day(D(2026, 1, 5)) == D(2026, 1, 2)


def test_trading_days_inclusive_range():
    days = cal.trading_days(D(2026, 11, 23), D(2026, 11, 30))
    assert days == [
        D(2026, 11, 23),
        D(2026, 11, 24),
        D(2026, 11, 25),
        D(2026, 11, 27),
        D(2026, 11, 30),
    ]
    assert cal.trading_days(D(2026, 1, 2), D(2026, 1, 1)) == []


def test_fifteenth_on_saturday_shifts_back():
    # 2026-08-15 is a Saturday -> Friday 2026-08-14
    assert cal.expected_contribution_dates(2026, 8)[0] == D(2026, 8, 14)


def test_fifteenth_on_sunday_shifts_back():
    assert cal.expected_contribution_dates(2026, 11)[0] == D(2026, 11, 13)


def test_month_end_on_holiday_shifts_back():
    # 2027-05-31 is Memorial Day (a Monday) -> Friday 2027-05-28
    assert cal.expected_contribution_dates(2027, 5)[1] == D(2027, 5, 28)


def test_month_end_on_weekend_shifts_back():
    # 2026-05-31 is a Sunday -> Friday 2026-05-29
    assert cal.expected_contribution_dates(2026, 5)[1] == D(2026, 5, 29)


def test_window_plain():
    # 2026-12-15 (Tue): 15,16,17,18,21,22,23
    assert cal.contribution_window_end(D(2026, 12, 15)) == D(2026, 12, 23)


def test_window_spanning_holidays():
    # 2026-12-31 (Thu): 31, Jan 4,5,6,7,8,11 (Jan 1 closed, weekend skipped)
    assert cal.contribution_window_end(D(2026, 12, 31)) == D(2027, 1, 11)
    # Window over Christmas: 2026-12-22 -> 22,23,24,28,29,30,31
    assert cal.add_trading_days(D(2026, 12, 22), 6) == D(2026, 12, 31)


def test_buy_candidates_day():
    assert cal.buy_candidates_day(D(2026, 11, 13)) == D(2026, 11, 12)
    assert cal.buy_candidates_day(D(2026, 11, 27)) == D(2026, 11, 25)  # over Thanksgiving


def test_contribution_dates_between():
    dates = cal.contribution_dates_between(D(2026, 11, 1), D(2027, 1, 31))
    assert dates == [
        D(2026, 11, 13),
        D(2026, 11, 30),
        D(2026, 12, 15),
        D(2026, 12, 31),
        D(2027, 1, 15),
        D(2027, 1, 29),  # Jan 31 2027 is a Sunday
    ]


def test_add_trading_days_validates():
    with pytest.raises(ValueError):
        cal.add_trading_days(D(2026, 12, 25), 1)
    with pytest.raises(ValueError):
        cal.add_trading_days(D(2026, 12, 24), -1)
