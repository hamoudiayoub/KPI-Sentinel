"""Unit tests of the live stream helpers (no database)."""

from datetime import date

import pytest

from sentinel_gen.calendar import load_calendar
from sentinel_gen.live import intraday_share, parse_duration


@pytest.mark.parametrize(
    ("text", "seconds"), [("90s", 90), ("30m", 1800), ("2h", 7200), ("1d", 86400)]
)
def test_durations_are_parsed(text, seconds):
    assert parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "2", "h", "2x", "-1h"])
def test_invalid_durations_are_rejected(text):
    with pytest.raises(ValueError, match="invalid duration"):
        parse_duration(text)


@pytest.mark.parametrize("day", [date(2026, 6, 3), date(2026, 3, 1)])  # normal day, Ramadan
def test_intraday_shares_cover_the_whole_day(day):
    calendar = load_calendar()
    hourly = [intraday_share(calendar, day, h, h + 1) for h in range(24)]
    assert sum(hourly) == pytest.approx(1.0)
    assert all(share >= 0 for share in hourly)


def test_orders_move_to_the_evening_during_ramadan():
    calendar = load_calendar()
    evening = (21, 23)
    assert intraday_share(calendar, date(2026, 3, 1), *evening) > 0.3
    assert intraday_share(calendar, date(2026, 6, 3), *evening) == 0
