from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

from assistant.timeutil import is_quiet, quiet_end

CHI = ZoneInfo("America/Chicago")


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
