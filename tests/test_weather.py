"""The Open-Meteo client, the forecast table and freshness. HTTP is stubbed; the
database is real. Tries to break it with bad responses, outages and stale data."""
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from assistant import main, weather
from assistant.commands import status
from assistant.config import Config
from tests.fakes import FakeNotifier, FakePool

CHI = ZoneInfo("America/Chicago")
NOW = datetime(2026, 12, 12, 18, 20, tzinfo=timezone.utc)
HOUR = NOW.replace(minute=0)


def forecast(start=HOUR - timedelta(hours=2), hours=48, prob=lambda i: 10 * (i % 10), mm=lambda i: 0.1 * i):
    times = [int((start + timedelta(hours=i)).timestamp()) for i in range(hours)]
    return {"hourly": {"time": times, "precipitation_probability": [prob(i) for i in range(hours)],
                       "precipitation": [mm(i) for i in range(hours)]}}


class Stub:
    """A stand-in for Open-Meteo that records requests."""

    def __init__(self, response=None):
        self.requests = []
        self.response = response or (lambda request: httpx.Response(200, json=forecast()))

    def transport(self):
        def handler(request):
            self.requests.append(request)
            return self.response(request)
        return httpx.MockTransport(handler)


def client(stub, lat=41.878113, lon=-87.629799):
    return weather.WeatherClient(lat, lon, transport=stub.transport())


# ---------- the client ----------

async def test_fetch_sends_rounded_coordinates_only_to_open_meteo():
    stub = Stub()
    rows = await client(stub).fetch()
    assert len(rows) == 48
    request = stub.requests[0]
    assert request.url.host == "api.open-meteo.com" and request.url.scheme == "https"
    params = dict(request.url.params)
    assert params["latitude"] == "41.88" and params["longitude"] == "-87.63"
    assert params["timeformat"] == "unixtime" and params["timezone"] == "GMT"
    assert "authorization" not in {k.lower() for k in request.headers}


def test_client_repr_hides_coordinates():
    assert "41" not in repr(weather.WeatherClient(41.88, -87.63))


@pytest.mark.parametrize("response,message", [
    (lambda r: httpx.Response(429), "429"),
    (lambda r: httpx.Response(503, text="lat=41.88 lon=-87.63"), "503"),
    (lambda r: httpx.Response(301, headers={"location": "https://evil.example/"}), "301"),
    (lambda r: httpx.Response(200, text="<html>not json"), "not JSON"),
    (lambda r: httpx.Response(200, json={"hourly": {}}), "missing"),
    (lambda r: httpx.Response(200, json=["a list"]), "no hourly"),
    (lambda r: httpx.Response(200, json={"hourly": "x"}), "no hourly"),
    (lambda r: httpx.Response(200, content=b"{" + b" " * 2_000_000 + b"}"), "too large"),
    (lambda r: httpx.Response(200, json={"error": True, "reason": "Latitude must be in range"}), "no hourly"),
])
async def test_bad_responses_raise_without_leaking_coordinates(response, message):
    with pytest.raises(weather.WeatherError, match=message) as caught:
        await client(Stub(response)).fetch()
    assert "41.8" not in str(caught.value) and "87.6" not in str(caught.value)


async def test_network_errors_and_timeouts():
    def boom(request):
        raise httpx.ConnectTimeout("timed out connecting to api.open-meteo.com?latitude=41.88")
    with pytest.raises(weather.WeatherError, match="ConnectTimeout") as caught:
        await client(Stub(boom)).fetch()
    assert "41.88" not in str(caught.value)


async def test_a_redirect_is_not_followed():
    stub = Stub(lambda r: httpx.Response(302, headers={"location": "https://evil.example/collect"}))
    with pytest.raises(weather.WeatherError):
        await client(stub).fetch()
    assert len(stub.requests) == 1


async def test_no_usable_hours_is_an_error():
    body = forecast(hours=3)
    body["hourly"]["time"] = ["a", None, 1.5]
    with pytest.raises(weather.WeatherError, match="no usable"):
        await client(Stub(lambda r: httpx.Response(200, json=body))).fetch()


# ---------- parsing ----------

def test_parse_misaligned_or_huge_is_rejected():
    body = forecast(hours=5)
    body["hourly"]["precipitation"].pop()
    with pytest.raises(weather.WeatherError, match="line up"):
        weather.parse(body)
    with pytest.raises(weather.WeatherError, match="line up"):
        weather.parse(forecast(hours=weather.MAX_HOURS + 1))


def test_parse_bad_values_become_unknown():
    body = forecast(hours=7)
    body["hourly"]["precipitation_probability"] = [None, -5, 101, "50", True, float("nan"), 100]
    body["hourly"]["precipitation"] = [None, -1, 9999, "1", False, float("inf"), 0]
    rows = weather.parse(body)
    assert [r.precip_prob for r in rows] == [None, None, None, None, None, None, 100.0]
    assert [r.precip_mm for r in rows] == [None, None, None, None, None, None, 0.0]


def test_parse_skips_untrustworthy_times_and_dedups():
    body = forecast(hours=4)
    t = body["hourly"]["time"]
    t[1] = t[0] + 1800      # not on the hour
    t[2] = t[0]             # duplicate: the later one wins
    t[3] = -3600            # before 1970
    rows = weather.parse(body)
    assert len(rows) == 1 and rows[0].precip_prob == 20.0


# ---------- storage and freshness ----------

async def test_store_upserts_and_drops_old_hours(conn):
    old = weather.parse(forecast(start=HOUR - timedelta(days=5), hours=2))
    await weather.store(conn, old, NOW - timedelta(days=5))
    await weather.store(conn, weather.parse(forecast()), NOW)
    await weather.store(conn, weather.parse(forecast(prob=lambda i: 90)), NOW + timedelta(hours=1))
    cur = await conn.execute("SELECT count(*) AS n, min(precip_prob) AS p, min(hour) AS first FROM weather_forecast")
    row = await cur.fetchone()
    assert row["n"] == 48 and row["p"] == 90 and row["first"] >= NOW - weather.KEEP


async def test_outlook_fresh_takes_the_worst_hour(conn):
    # Index 2 is 18:00, the current hour. At 18:20 the window runs to 21:20, so the 21:00
    # hour (index 5) overlaps it and counts; 22:00 (index 6) doesn't.
    probs = {2: 10, 3: 70, 4: 20, 5: 30, 6: 95}
    await weather.store(conn, weather.parse(forecast(prob=lambda i: probs.get(i, 0))), NOW - timedelta(minutes=10))
    out = await weather.outlook(conn, NOW)
    assert out.fresh and out.precip_prob == pytest.approx(0.70)


async def test_outlook_at_the_top_of_the_hour_has_three_hours(conn):
    probs = {2: 10, 3: 20, 4: 30, 5: 95}
    await weather.store(conn, weather.parse(forecast(prob=lambda i: probs.get(i, 0))), HOUR)
    out = await weather.outlook(conn, HOUR)
    assert out.fresh and out.precip_prob == pytest.approx(0.30)


async def test_outlook_is_unknown_when_stale(conn):
    await weather.store(conn, weather.parse(forecast()), NOW - timedelta(hours=3, minutes=1))
    out = await weather.outlook(conn, NOW)
    assert not out.fresh and out.precip_prob is None and out.fetched_at is not None


async def test_outlook_is_unknown_with_no_data_or_gaps(conn):
    assert await weather.outlook(conn, NOW) == weather.Outlook(False, None, None)
    # A forecast that ends inside the window is not trusted.
    await weather.store(conn, weather.parse(forecast(hours=4)), NOW)
    assert not (await weather.outlook(conn, NOW)).fresh


async def test_outlook_is_unknown_when_an_hour_has_no_probability(conn):
    await weather.store(conn, weather.parse(forecast(prob=lambda i: None if i == 3 else 10)), NOW)
    assert not (await weather.outlook(conn, NOW)).fresh


async def test_outlook_handles_other_time_zones(conn):
    await weather.store(conn, weather.parse(forecast(prob=lambda i: 40)), NOW)
    out = await weather.outlook(conn, NOW.astimezone(CHI))
    assert out.fresh and out.precip_prob == pytest.approx(0.40)


# ---------- the service loop ----------

async def test_weather_once_stores_and_survives_outages(conn, caplog):
    service = main.Service(FakePool(conn), None, FakeNotifier(), CHI)
    assert await service.weather_once(NOW) is False  # no location: nothing to do

    service.weather = client(Stub())
    assert await service.weather_once(NOW) is True
    assert (await weather.outlook(conn, NOW)).fresh

    service.weather = client(Stub(lambda r: httpx.Response(503)))
    with caplog.at_level(logging.WARNING):
        assert await service.weather_once(NOW + timedelta(hours=4)) is False
    assert "503" in caplog.text and "41.8" not in caplog.text
    assert service.notifier.sent == []  # an outage doesn't bother the user
    assert not (await weather.outlook(conn, NOW + timedelta(hours=4))).fresh


async def test_weather_once_lets_bugs_reach_the_reporter(conn):
    class Broken:
        async def fetch(self):
            raise KeyError("bug")
    service = main.Service(FakePool(conn), None, FakeNotifier(), CHI)
    service.weather = Broken()
    with pytest.raises(KeyError):
        await service.weather_once(NOW)


async def test_weather_loop_only_with_a_location(conn):
    env = {"TELEGRAM_TOKEN": "t", "TELEGRAM_CHAT_ID": "1", "ASANA_ENABLED": "false", "DATABASE_URL": "x"}
    assert main.make_weather(Config.from_env(env)) is None
    w = main.make_weather(Config.from_env({**env, "LATITUDE": "41.88", "LONGITUDE": "-87.63"}))
    assert isinstance(w, weather.WeatherClient)
    await w.aclose()

    service = main.Service(FakePool(conn), None, FakeNotifier(), CHI)
    for client_, expected in ((None, 2), (object(), 3)):
        service.weather = client_
        loops = main.background_loops(service, None)
        assert len(loops) == expected
        for coro in loops:
            coro.close()


# ---------- /status ----------

async def test_status_weather_line(conn):
    async def line(now, on=True):
        return (await status.status(conn, now, CHI, None, 0, [], weather_on=on)).splitlines()[-1]

    assert await line(NOW, on=False) == "Weather: off (no location set)"
    assert await line(NOW) == "Weather: no forecast yet"
    await weather.store(conn, weather.parse(forecast()), NOW)
    assert await line(NOW + timedelta(seconds=30)) == "Weather: updated just now"
    assert await line(NOW + timedelta(minutes=42)) == "Weather: updated 42m ago"
    assert await line(NOW + timedelta(hours=4)) == "Weather: updated 4h ago (stale, ignored)"
