"""Hourly precipitation forecast from Open-Meteo (free, no API key).

The weather loop fetches at most hourly and stores rows in `weather_forecast`.
Everything else reads the table through `outlook()`, which says whether the
forecast is fresh. A stale or missing forecast means "unknown", never "dry".

Coordinates are personal data: they are rounded to 2 decimals, sent only to
Open-Meteo, and never put in an error message or log line (the request URL
contains them, which is why errors don't mention it).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx

API = "https://api.open-meteo.com/v1/forecast"
FORECAST_DAYS = 2
MAX_BYTES = 1_000_000          # a 2-day hourly forecast is a few kB
MAX_HOURS = 24 * 16            # Open-Meteo's longest forecast; anything more is malformed
MAX_PRECIP_MM = 500.0          # per hour; more is a bad value, not weather
KEEP = timedelta(days=2)       # past hours kept for analysis
STALE_AFTER = timedelta(hours=3)
OUTLOOK_HOURS = 3


class WeatherError(Exception):
    """The forecast couldn't be fetched or made no sense. Never contains the URL or coordinates."""


@dataclass(frozen=True)
class ForecastHour:
    hour: datetime
    precip_prob: float | None   # percent, 0-100
    precip_mm: float | None


@dataclass(frozen=True)
class Outlook:
    fresh: bool
    precip_prob: float | None   # 0-1, the most likely hour in the next OUTLOOK_HOURS
    fetched_at: datetime | None


def _value(raw, high: float) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = float(raw)
    return value if math.isfinite(value) and 0 <= value <= high else None


def parse(body) -> list[ForecastHour]:
    """Open-Meteo's JSON (timeformat=unixtime) to rows. Bad values become None; a bad shape raises."""
    hourly = body.get("hourly") if isinstance(body, dict) else None
    if not isinstance(hourly, dict):
        raise WeatherError("forecast has no hourly data")
    times = hourly.get("time")
    probs = hourly.get("precipitation_probability")
    amounts = hourly.get("precipitation")
    if not all(isinstance(v, list) for v in (times, probs, amounts)):
        raise WeatherError("forecast is missing fields")
    if not len(times) == len(probs) == len(amounts) or len(times) > MAX_HOURS:
        raise WeatherError("forecast fields don't line up")
    rows: dict[datetime, ForecastHour] = {}
    for t, p, mm in zip(times, probs, amounts):
        if isinstance(t, bool) or not isinstance(t, int) or t % 3600 or not 0 < t < 2**33:
            continue  # not a whole hour we can trust
        hour = datetime.fromtimestamp(t, tz=timezone.utc)
        rows[hour] = ForecastHour(hour, _value(p, 100.0), _value(mm, MAX_PRECIP_MM))
    return sorted(rows.values(), key=lambda r: r.hour)


class WeatherClient:
    def __init__(self, latitude: float, longitude: float, transport: httpx.AsyncBaseTransport | None = None):
        self._params = {
            "latitude": f"{latitude:.2f}", "longitude": f"{longitude:.2f}",
            "hourly": "precipitation_probability,precipitation",
            "timezone": "GMT", "timeformat": "unixtime", "forecast_days": FORECAST_DAYS,
        }
        self._http = httpx.AsyncClient(timeout=15, transport=transport, follow_redirects=False)

    def __repr__(self) -> str:
        return "WeatherClient()"  # no coordinates

    async def aclose(self) -> None:
        await self._http.aclose()

    async def fetch(self) -> list[ForecastHour]:
        try:
            r = await self._http.get(API, params=self._params)
        except httpx.HTTPError as e:
            raise WeatherError(f"network error: {type(e).__name__}") from None
        if r.status_code != 200:
            raise WeatherError(f"Open-Meteo returned {r.status_code}")
        if len(r.content) > MAX_BYTES:
            raise WeatherError("forecast response too large")
        try:
            body = r.json()
        except ValueError:
            raise WeatherError("forecast is not JSON") from None
        rows = parse(body)
        if not rows:
            raise WeatherError("forecast has no usable hours")
        return rows


async def store(conn, rows: list[ForecastHour], fetched_at: datetime) -> None:
    """Upsert the hours (set-based) and drop old ones, in one transaction."""
    async with conn.transaction():
        await conn.execute(
            "INSERT INTO weather_forecast (hour, precip_prob, precip_mm, fetched_at)"
            " SELECT h, p, mm, %s FROM unnest(%s::timestamptz[], %s::real[], %s::real[]) AS u(h, p, mm)"
            " ON CONFLICT (hour) DO UPDATE SET precip_prob = EXCLUDED.precip_prob,"
            " precip_mm = EXCLUDED.precip_mm, fetched_at = EXCLUDED.fetched_at",
            (fetched_at, [r.hour for r in rows], [r.precip_prob for r in rows], [r.precip_mm for r in rows]))
        await conn.execute("DELETE FROM weather_forecast WHERE hour < %s", (fetched_at - KEEP,))


async def outlook(conn, now: datetime, hours: int = OUTLOOK_HOURS) -> Outlook:
    """The chance of rain over the current hour and the next ones. Fresh only if every hour in
    the window is there, came from a fetch under STALE_AFTER old, and has a probability."""
    start = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    cur = await conn.execute(
        "SELECT count(*) AS n, count(precip_prob) AS known, max(precip_prob) AS prob, min(fetched_at) AS oldest"
        " FROM weather_forecast WHERE hour >= %s AND hour < %s", (start, now + timedelta(hours=hours)))
    row = await cur.fetchone()
    last = await last_fetch(conn)
    expected = len({start + timedelta(hours=i) for i in range(hours + 1)
                    if start + timedelta(hours=i) < now + timedelta(hours=hours)})
    fresh = (row["n"] == expected and row["known"] == row["n"] and row["oldest"] is not None
             and now - row["oldest"] <= STALE_AFTER)
    return Outlook(fresh, row["prob"] / 100 if fresh else None, last)


async def last_fetch(conn) -> datetime | None:
    cur = await conn.execute("SELECT max(fetched_at) AS t FROM weather_forecast")
    return (await cur.fetchone())["t"]
