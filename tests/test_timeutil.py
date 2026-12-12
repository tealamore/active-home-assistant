from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from assistant.timeutil import fmt_duration, is_quiet, parse_duration, parse_range, quiet_end

CHI = ZoneInfo("America/Chicago")


@pytest.mark.parametrize("text,minutes,label", [
    ("20m flip the chicken", 20, "flip the chicken"),
    ("1h30m", 90, ""),
    ("1h 30m tea", 90, "tea"),
    ("2 h laundry", 120, "laundry"),
    ("90", 90, ""),
    ("5 eggs", 5, "eggs"),
    ("45min", 45, ""),
    ("20 minutes go", 20, "go"),
    ("3m test", 3, "test"),
])
def test_parse_duration(text, minutes, label):
    assert parse_duration(text) == (timedelta(minutes=minutes), label)


@pytest.mark.parametrize("text", ["", "abc", "0m", "8d", "200h", "soon 5m", "99999m"])
def test_parse_duration_rejects(text):
    assert parse_duration(text) is None


def test_parse_range():
    assert parse_range("23:00-08:00") == (time(23), time(8))
    assert parse_range(" 9:15 - 17:00 ") == (time(9, 15), time(17))
    for bad in ["23:00", "25:00-08:00", "10:00-10:00", "a-b", "1:2:3-4"]:
        assert parse_range(bad) is None


def at(h, m=0, day=12):
    return datetime(2026, 12, day, h, m, tzinfo=CHI)


def test_quiet_wrapping_midnight():
    s, e = time(22, 30), time(8, 30)
    assert is_quiet(at(23), s, e, CHI) and is_quiet(at(3), s, e, CHI)
    assert not is_quiet(at(8, 30), s, e, CHI) and not is_quiet(at(12), s, e, CHI)
    assert quiet_end(at(23), s, e, CHI) == at(8, 30, day=13)
    assert quiet_end(at(3), s, e, CHI) == at(8, 30)


def test_quiet_same_day_and_utc_input():
    s, e = time(13), time(14)
    assert is_quiet(at(13, 30).astimezone(timezone.utc), s, e, CHI)
    assert not is_quiet(at(14), s, e, CHI)


def test_fmt_duration():
    assert fmt_duration(timedelta(minutes=90)) == "1h 30m"
    assert fmt_duration(timedelta(hours=2)) == "2h"
    assert fmt_duration(timedelta(minutes=5)) == "5m"
