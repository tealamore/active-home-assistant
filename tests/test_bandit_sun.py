"""Sunrise, sunset and darkness, checked against published times and the edges
where the math breaks: poles, polar day and night, DST days, the date line."""
import math
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from assistant.bandit.sun import check_coordinates, daylight, sun_day

LONDON = (51.5074, -0.1278)
NEW_YORK = (40.7128, -74.0060)
AUCKLAND = (-36.8485, 174.7633)
HONOLULU = (21.3069, -157.8583)
TROMSO = (69.65, 18.96)
TOLERANCE = timedelta(minutes=4)


def local(dt, tz):
    return dt.astimezone(ZoneInfo(tz))


@pytest.mark.parametrize("place,day,tz,rise,set_", [
    (LONDON, date(2024, 6, 21), "Europe/London", (4, 43), (21, 21)),       # longest day, BST
    (NEW_YORK, date(2024, 12, 21), "America/New_York", (7, 16), (16, 32)),  # shortest day, EST
    (AUCKLAND, date(2024, 12, 21), "Pacific/Auckland", (5, 58), (20, 41)),  # east of UTC, southern summer
    (HONOLULU, date(2024, 6, 21), "Pacific/Honolulu", (5, 50), (19, 16)),   # far west of UTC
])
def test_matches_published_times(place, day, tz, rise, set_):
    sd = sun_day(day, *place)
    zone = ZoneInfo(tz)
    expected_rise = datetime(day.year, day.month, day.day, *rise, tzinfo=zone)
    expected_set = datetime(day.year, day.month, day.day, *set_, tzinfo=zone)
    assert abs(sd.sunrise - expected_rise) <= TOLERANCE
    assert abs(sd.sunset - expected_set) <= TOLERANCE
    # The times belong to the requested local day, not the UTC day next to it.
    assert local(sd.sunrise, tz).date() == day and local(sd.sunset, tz).date() == day


def test_dst_change_day_has_a_normal_length():
    # US clocks jump forward on 2024-03-10. Day length must not jump by an hour.
    before = sun_day(date(2024, 3, 9), *NEW_YORK)
    after = sun_day(date(2024, 3, 10), *NEW_YORK)
    length_before = before.sunset - before.sunrise
    length_after = after.sunset - after.sunrise
    assert abs(length_after - length_before) < timedelta(minutes=4)
    # But on the local clock, sunset moves about an hour later.
    shift = (local(after.sunset, "America/New_York").hour * 60 + local(after.sunset, "America/New_York").minute) \
        - (local(before.sunset, "America/New_York").hour * 60 + local(before.sunset, "America/New_York").minute)
    assert 55 <= shift <= 65


def test_polar_night_and_polar_day():
    winter = sun_day(date(2024, 12, 21), *TROMSO)
    assert winter.always_down and winter.sunrise is None and winter.sunset is None
    summer = sun_day(date(2024, 6, 21), *TROMSO)
    assert summer.always_up and summer.sunrise is None

    noon_winter = datetime(2024, 12, 21, 11, 0, tzinfo=timezone.utc)
    assert daylight(noon_winter, *TROMSO).dark
    midnight_summer = datetime(2024, 6, 21, 23, 0, tzinfo=timezone.utc)
    d = daylight(midnight_summer, *TROMSO)
    assert not d.dark and d.minutes_to_sunset is None


@pytest.mark.parametrize("latitude", [90, -90])
def test_exact_poles_do_not_divide_by_zero(latitude):
    june = sun_day(date(2024, 6, 21), latitude, 0)
    assert june.always_up == (latitude > 0)
    assert june.always_down == (latitude < 0)


def test_daylight_midday_and_night():
    zone = ZoneInfo("America/New_York")
    noon = datetime(2024, 12, 21, 12, 0, tzinfo=zone)
    d = daylight(noon, *NEW_YORK)
    assert not d.dark
    assert 268 <= d.minutes_to_sunset <= 276  # sunset about 16:32
    for hour in (3, 18, 23):
        assert daylight(datetime(2024, 12, 21, hour, 0, tzinfo=zone), *NEW_YORK).dark


def test_daylight_across_the_utc_date_line():
    # Noon in Auckland is still the previous day in UTC.
    noon = datetime(2024, 12, 21, 12, 0, tzinfo=ZoneInfo("Pacific/Auckland"))
    assert noon.astimezone(timezone.utc).date() == date(2024, 12, 20)
    d = daylight(noon, *AUCKLAND)
    assert not d.dark and 500 < d.minutes_to_sunset < 540
    # Evening in Honolulu is already the next day in UTC.
    evening = datetime(2024, 6, 21, 18, 0, tzinfo=ZoneInfo("Pacific/Honolulu"))
    assert evening.astimezone(timezone.utc).date() == date(2024, 6, 22)
    d = daylight(evening, *HONOLULU)
    assert not d.dark and 60 < d.minutes_to_sunset < 90


def test_sunset_instant_counts_as_dark_and_sunrise_as_light():
    sd = sun_day(date(2024, 12, 21), *NEW_YORK)
    assert daylight(sd.sunset, *NEW_YORK).dark
    assert daylight(sd.sunset - timedelta(seconds=1), *NEW_YORK).minutes_to_sunset < 0.1
    assert not daylight(sd.sunrise, *NEW_YORK).dark


def test_naive_time_is_rejected():
    with pytest.raises(ValueError):
        daylight(datetime(2024, 12, 21, 12, 0), *NEW_YORK)


@pytest.mark.parametrize("latitude,longitude", [
    (91, 0), (-90.01, 0), (0, 180.5), (0, -181), (math.nan, 0), (0, math.inf),
    (True, 0), ("51.5", 0), (None, 0),
])
def test_bad_coordinates_are_rejected(latitude, longitude):
    with pytest.raises(ValueError):
        check_coordinates(latitude, longitude)
    with pytest.raises(ValueError):
        sun_day(date(2024, 1, 1), latitude, longitude)


def test_error_message_does_not_echo_coordinates():
    # Coordinates are personal data: they must not end up in logs via an exception.
    with pytest.raises(ValueError) as caught:
        check_coordinates(123.456789, 0)
    assert "123.45" not in str(caught.value)
