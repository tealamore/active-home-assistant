from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from assistant import bot, scheduler
from assistant.workflows import Engine

CHI = ZoneInfo("America/Chicago")
T0 = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)  # 12:00 Chicago


class FakeNotifier:
    def __init__(self):
        self.sent = []

    async def send(self, text, buttons=None):
        self.sent.append((text, buttons))
        return len(self.sent)

    def last_buttons(self):
        return {label: data for row in self.sent[-1][1] for label, data in row}


def press_args(data):
    _, wid, seq, idx = data.split(":")
    return int(wid), int(seq), int(idx)


async def run_due(conn, engine, now):
    return await scheduler.tick(conn, engine.handlers(), now, CHI)


async def test_full_laundry_flow(conn):
    n = FakeNotifier()
    e = Engine(n, CHI, {"wash_minutes": 2, "dry_minutes": 2})
    text, _ = await e.start(conn, "laundry", T0)
    assert text == "Started. Laundry: Washing, next step at 12:02."
    assert n.sent == []

    # Washer timer fires after 2 minutes.
    assert await run_due(conn, e, T0 + timedelta(minutes=2)) == 1
    assert n.sent[-1][0] == "Washer's done."
    b = n.last_buttons()
    assert list(b) == ["Moved to dryer", "Hanging to dry", "Snooze 15m"]

    reply = await e.press(conn, *press_args(b["Moved to dryer"]), T0 + timedelta(minutes=3))
    assert reply == "Moved to dryer. Laundry: Drying, next step at 12:05."

    await run_due(conn, e, T0 + timedelta(minutes=5))
    assert n.sent[-1][0] == "Dryer's done."
    reply = await e.press(conn, *press_args(n.last_buttons()["Got them out"]), T0 + timedelta(minutes=6))
    assert reply.startswith("Got them out. Laundry: Waiting to be put away, next step at 14:06")

    await run_due(conn, e, T0 + timedelta(minutes=126))
    assert n.sent[-1][0] == "Time to put the laundry away."
    reply = await e.press(conn, *press_args(n.last_buttons()["Put away"]), T0 + timedelta(minutes=127))
    assert reply == "Put away. All done!"

    assert await e.open_one(conn, "laundry") is None
    assert await scheduler.pending(conn) == []  # leftover re-nudges cancelled


async def test_hanging_to_dry_skips_dryer(conn):
    n = FakeNotifier()
    e = Engine(n, CHI, {"wash_minutes": 2})
    await e.start(conn, "laundry", T0)
    await run_due(conn, e, T0 + timedelta(minutes=2))
    reply = await e.press(conn, *press_args(n.last_buttons()["Hanging to dry"]), T0 + timedelta(minutes=2))
    assert "Waiting to be put away" in reply


async def test_default_minutes_come_from_settings(conn):
    e = Engine(FakeNotifier(), CHI)
    text, _ = await e.start(conn, "laundry", T0)
    assert "12:45" in text  # 45 minute default wash


async def test_only_one_open_and_status(conn):
    n = FakeNotifier()
    e = Engine(n, CHI, {"wash_minutes": 2})
    await e.start(conn, "laundry", T0)
    text, buttons = await e.start(conn, "laundry", T0)
    assert text == "Laundry: Washing, next step at 12:02." and buttons is None
    await run_due(conn, e, T0 + timedelta(minutes=2))
    text, buttons = await e.start(conn, "laundry", T0)
    assert text == "Laundry: Washer's done. (waiting for you)" and buttons


async def test_stale_or_forged_buttons_do_nothing(conn):
    n = FakeNotifier()
    e = Engine(n, CHI, {"wash_minutes": 2, "dry_minutes": 2})
    await e.start(conn, "laundry", T0)
    await run_due(conn, e, T0 + timedelta(minutes=2))
    old = press_args(n.last_buttons()["Moved to dryer"])
    await e.press(conn, *old, T0)
    # Pressing the same old button again must not advance anything.
    assert await e.press(conn, *old, T0) == "That button is out of date."
    wid, seq, _ = old
    assert await e.press(conn, wid, seq + 1, 99, T0) == "That button is out of date."
    assert await e.press(conn, 999999, 1, 0, T0) == "That button is out of date."
    assert (await e.open_one(conn, "laundry"))["state"] == "drying"


async def test_renudges_three_times_then_stop(conn):
    n = FakeNotifier()
    e = Engine(n, CHI, {"wash_minutes": 2})
    await e.start(conn, "laundry", T0)
    now = T0 + timedelta(minutes=2)
    await run_due(conn, e, now)
    for i in range(1, 5):
        now += timedelta(minutes=30)
        await run_due(conn, e, now)
    texts = [t for t, _ in n.sent]
    assert texts == ["Washer's done."] + ["Reminder: Washer's done."] * 3


async def test_snooze_and_not_today(conn):
    n = FakeNotifier()
    e = Engine(n, CHI, {"wash_minutes": 2, "dry_minutes": 2})
    await e.start(conn, "laundry", T0)
    await run_due(conn, e, T0 + timedelta(minutes=2))
    reply = await e.press(conn, *press_args(n.last_buttons()["Snooze 15m"]), T0 + timedelta(minutes=2))
    assert reply == "Snooze 15m. I'll ask again at Sat 12:17."
    # The re-nudge scheduled before the snooze is now stale; only the snoozed prompt fires.
    await run_due(conn, e, T0 + timedelta(minutes=17))
    assert [t for t, _ in n.sent] == ["Washer's done.", "Washer's done."]

    await e.press(conn, *press_args(n.last_buttons()["Hanging to dry"]), T0 + timedelta(minutes=17))
    await run_due(conn, e, T0 + timedelta(minutes=137))
    reply = await e.press(conn, *press_args(n.last_buttons()["Not today"]), T0 + timedelta(minutes=137))
    assert reply == "Not today. I'll ask again at Sun 10:00."


async def test_put_away_reminder_waits_for_quiet_hours(conn):
    from assistant import settings
    await settings.put(conn, "quiet_hours", {"start": "13:00", "end": "15:00"})
    n = FakeNotifier()
    e = Engine(n, CHI, {"wash_minutes": 2})
    await e.start(conn, "laundry", T0)
    await run_due(conn, e, T0 + timedelta(minutes=2))
    await e.press(conn, *press_args(n.last_buttons()["Hanging to dry"]), T0 + timedelta(minutes=2))
    count = len(n.sent)
    await run_due(conn, e, T0 + timedelta(minutes=122))  # 14:02, quiet
    assert len(n.sent) == count
    await run_due(conn, e, T0 + timedelta(hours=3))  # 15:00
    assert n.sent[-1][0] == "Time to put the laundry away."


async def test_washer_timer_after_downtime_is_marked_late(conn):
    n = FakeNotifier()
    e = Engine(n, CHI, {"wash_minutes": 2})
    await e.start(conn, "laundry", T0)
    await run_due(conn, e, T0 + timedelta(minutes=30))
    assert n.sent[-1][0] == "(late, server was down) Washer's done."


def test_workflow_callback_data_fits_telegram_and_parser():
    data = "wf:123456789:42:2"
    m = bot._CALLBACK.match(data)
    assert m and m.group(1) == "wf" and len(data.encode()) <= 64
    assert not bot._CALLBACK.match("wf:1:2:3:4")
