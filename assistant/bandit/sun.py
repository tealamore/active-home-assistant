"""Sunrise and sunset from coordinates, computed locally (no network).

Uses the standard sunrise equation (as on Wikipedia's "Sunrise equation" page,
derived from NOAA's): accurate to a couple of minutes at ordinary latitudes,
which is plenty for "is it dark" and "how long until sunset".
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

_UNIX_EPOCH_JD = 2440587.5   # Julian date of 1970-01-01 00:00 UTC
_J2000 = 2451545.0           # Julian date of 2000-01-01 12:00
_HORIZON = -0.833            # degrees: refraction plus the sun's radius
_TILT = 23.4397              # Earth's axial tilt, degrees


@dataclass(frozen=True)
class SunDay:
    """The sun on one day. sunrise/sunset are None in polar day or polar night."""
    sunrise: datetime | None
    sunset: datetime | None
    always_up: bool = False
    always_down: bool = False


@dataclass(frozen=True)
class Daylight:
    dark: bool
    minutes_to_sunset: float | None  # None when dark, or when the sun doesn't set (polar day)


def check_coordinates(latitude: float, longitude: float) -> None:
    for name, value, limit in (("latitude", latitude, 90), ("longitude", longitude, 180)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
                or abs(value) > limit:
            raise ValueError(f"{name} must be a number between -{limit} and {limit}")


def _from_jd(jd: float) -> datetime:
    return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(days=jd - _UNIX_EPOCH_JD)


def sun_day(day: date, latitude: float, longitude: float) -> SunDay:
    """Sunrise and sunset (UTC) around local solar noon of `day` at the given place."""
    check_coordinates(latitude, longitude)
    sin, cos, rad, deg = math.sin, math.cos, math.radians, math.degrees
    midnight_jd = _UNIX_EPOCH_JD + (day - date(1970, 1, 1)).days
    n = math.ceil(midnight_jd - _J2000 + 0.0008)
    mean_noon = n - longitude / 360                      # east is positive, so noon comes earlier in UTC
    anomaly = (357.5291 + 0.98560028 * mean_noon) % 360
    m = rad(anomaly)
    center = 1.9148 * sin(m) + 0.0200 * sin(2 * m) + 0.0003 * sin(3 * m)
    ecliptic = rad((anomaly + center + 180 + 102.9372) % 360)
    transit = _J2000 + mean_noon + 0.0053 * sin(m) - 0.0069 * sin(2 * ecliptic)
    declination = math.asin(sin(ecliptic) * sin(rad(_TILT)))
    phi = rad(latitude)
    denominator = cos(phi) * cos(declination)
    if abs(denominator) < 1e-12:  # exactly at a pole
        up = (latitude > 0) == (declination > 0)
        return SunDay(None, None, always_up=up, always_down=not up)
    cos_hour = (sin(rad(_HORIZON)) - sin(phi) * sin(declination)) / denominator
    if cos_hour > 1:
        return SunDay(None, None, always_down=True)
    if cos_hour < -1:
        return SunDay(None, None, always_up=True)
    half_day = deg(math.acos(cos_hour)) / 360
    return SunDay(_from_jd(transit - half_day), _from_jd(transit + half_day))


def daylight(now: datetime, latitude: float, longitude: float) -> Daylight:
    """Is it dark at `now`, and if not, how many minutes until sunset."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    utc_day = now.astimezone(timezone.utc).date()
    # The solar day that contains `now` may be indexed by the UTC day before or after.
    for offset in (0, -1, 1):
        sd = sun_day(utc_day + timedelta(days=offset), latitude, longitude)
        if sd.sunrise is not None and sd.sunrise <= now < sd.sunset:
            return Daylight(False, (sd.sunset - now).total_seconds() / 60)
    today = sun_day(utc_day, latitude, longitude)
    if today.always_up:
        return Daylight(False, None)
    return Daylight(True, None)
