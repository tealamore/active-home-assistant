"""The Telegram handlers, driven with fake updates against the real test database."""
from zoneinfo import ZoneInfo

from assistant import bot, commands, scheduler
from assistant.commands import free, laundry, quiet, rest, start, status, sync, timer, today
from tests.fakes import FakePool, make_context, make_update, replies

CHI = ZoneInfo("America/Chicago")


def ctx(conn, **extra):
    return make_context({"pool": FakePool(conn), "tz": CHI, **extra})


async def test_start_replies():
    u = make_update()
    await start.cmd_start(u, make_context({}))
    assert "connected" in replies(u)[0]


async def test_timer_command_with_and_without_args(conn):
    c = ctx(conn)
    u = make_update()
    c.args = ["10m", "tea"]
    await timer.cmd_timer(u, c)
    assert replies(u)[0].startswith("Timer set: tea, in 10m")

    u = make_update()
    c.args = []
    await timer.cmd_timer(u, c)
    assert replies(u) == [timer.TIMER_PROMPT] and c.chat_data["awaiting"] == "timer"


async def test_timers_and_cancel_callback(conn):
    c = ctx(conn)
    eid = await scheduler.schedule(conn, "timer", __import__("datetime").datetime.now(CHI), {"label": "x"})
    u = make_update()
    await timer.cmd_timers(u, c)
    assert "x" in replies(u)[0]
    u = make_update(data=f"tcancel:{eid}")
    await bot.on_callback(u, c)
    assert u.callback_query.answered and u.callback_query.edits[0][0] == "Timer cancelled."


async def test_unknown_callback_is_ignored(conn):
    u = make_update(data="nope:1")
    await bot.on_callback(u, ctx(conn))
    assert u.callback_query.answered and u.callback_query.edits == []
    u = make_update(data="garbage")
    await bot.on_callback(u, ctx(conn))
    assert u.callback_query.edits == []


async def test_sync_command_uses_service():
    async def sync_now():
        return "Synced 3 tasks from Asana."

    u = make_update()
    await sync.cmd_sync(u, make_context({"sync_now": sync_now}))
    assert replies(u) == ["Synced 3 tasks from Asana."]


async def test_text_routing(conn):
    app = bot.build_app("123:abc", 42, commands.all_commands(), {"pool": FakePool(conn), "tz": CHI})
    on_text = [h for h in app.handlers[0] if h.__class__.__name__ == "MessageHandler"][0].callback

    c = make_context(app.bot_data)
    c.chat_data["awaiting"] = "timer"
    u = make_update("5m eggs")
    await on_text(u, c)
    assert replies(u)[0].startswith("Timer set: eggs") and "awaiting" not in c.chat_data

    u = make_update("Timers")  # keyboard button
    await on_text(u, c)
    assert "eggs" in replies(u)[0]

    u = make_update("hello there")
    await on_text(u, c)
    assert "buttons and commands" in replies(u)[0]


async def test_laundry_command_and_button(conn):
    from assistant.workflows import Engine
    from tests.fakes import FakeNotifier

    n = FakeNotifier()
    c = ctx(conn, workflows=Engine(n, CHI, {"wash_minutes": 1}))
    u = make_update()
    await laundry.cmd_laundry(u, c)
    assert replies(u)[0].startswith("Started. Laundry: Washing")
    (wf,) = await c.bot_data["workflows"].open_all(conn)
    u = make_update(data=f"wf:{wf['id']}:0:0")  # stale seq
    await bot.on_callback(u, c)
    assert u.callback_query.edits[0][0] == "That button is out of date."


async def test_today_confirm_and_cancel_flow(conn):
    import httpx
    from assistant.asana.client import AsanaClient
    from assistant.workflows import Engine
    from tests.helpers import add_task
    from datetime import datetime

    day = datetime.now(CHI).date().isoformat()
    tid = await add_task(conn, "Mow (20)", due=day, gid="77")
    seen = []
    asana = AsanaClient("tok", transport=httpx.MockTransport(
        lambda r: seen.append(r) or httpx.Response(200, json={"data": {}})))
    refreshed = []

    async def refresh():
        refreshed.append(1)
        return True

    c = ctx(conn, asana=asana, refresh=refresh)

    u = make_update()
    await today.cmd_today(u, c)
    assert "Mow (20)" in replies(u)[0] and refreshed == [1]  # synced with Asana first

    u = make_update(data=f"tdone:{tid}")  # tapping a task only asks
    await bot.on_callback(u, c)
    assert replies(u) == ['Complete "Mow (20)" in Asana?'] and seen == []

    u = make_update(data=f"tno:{tid}")
    await bot.on_callback(u, c)
    assert u.callback_query.edits[0][0] == "OK, left it open." and seen == []

    u = make_update(data=f"tconf:{tid}")
    await bot.on_callback(u, c)
    assert u.callback_query.edits[0][0] == "Completed in Asana: Mow (20)" and len(seen) == 1

    u = make_update(data="tconf:999999")
    await bot.on_callback(u, c)
    assert u.callback_query.edits[0][0] == "That task is gone."


async def test_rest_back_quiet_status_handlers(conn):
    from types import SimpleNamespace
    from assistant.workflows import Engine
    from tests.fakes import FakeNotifier

    monitor = SimpleNamespace(last_success=None, failures=0)
    c = ctx(conn, service=SimpleNamespace(copy=SimpleNamespace(monitor=monitor, asana=object()), weather=None), workflows=Engine(FakeNotifier(), CHI))

    u = make_update()
    await rest.cmd_rest(u, c)
    assert replies(u) == ["Rest for how long?"]
    u = make_update(data="rest:60")
    await bot.on_callback(u, c)
    assert u.callback_query.edits[0][0].startswith("Resting until")
    u = make_update()
    c.args = ["tonight"]
    await rest.cmd_rest(u, c)
    assert replies(u)[0].startswith("Resting until")
    u = make_update()
    await rest.cmd_back(u, c)
    assert replies(u)[0].startswith("Welcome back")

    u = make_update()
    c.args = []
    await quiet.cmd_quiet(u, c)
    assert replies(u) == [quiet.QUIET_PROMPT] and c.chat_data["awaiting"] == "quiet"
    u = make_update()
    c.args = ["23:00-08:00"]
    await quiet.cmd_quiet(u, c)
    assert replies(u)[0].startswith("Quiet hours set to 23:00–08:00")

    u = make_update()
    await status.cmd_status(u, c)
    assert replies(u)[0].startswith("Rest: off\nQuiet hours: 23:00–08:00")


async def test_free_and_nudge_buttons(conn):
    from datetime import datetime
    from tests.fakes import FakeNotifier
    from tests.helpers import add_task

    await add_task(conn, "Only (5)", due=datetime.now(CHI).date().isoformat())
    n = FakeNotifier()
    c = ctx(conn, notifier=n)
    u = make_update()
    await free.cmd_free(u, c)
    assert replies(u) == [] and n.sent[-1][0] == "Got a few minutes? Only (5)"
    b = n.last_buttons()

    u = make_update(data=b["Snooze 1h"])
    await bot.on_callback(u, c)
    assert u.callback_query.edits[0][0].startswith("Snoozed until")
    u = make_update(data=b["Pick another"])
    await bot.on_callback(u, c)
    assert u.callback_query.edits[0][0].endswith("Enjoy the free time!")
    u = make_update()
    await free.cmd_free(u, c)
    assert replies(u) == ["Nothing to suggest right now. Enjoy the free time!"]
    for label in ("Done", "Dismiss"):
        u = make_update(data=b[label])
        await bot.on_callback(u, c)
        assert u.callback_query.edits


async def test_today_says_when_asana_sync_failed(conn):
    from datetime import datetime
    from tests.helpers import add_task

    await add_task(conn, "Mow (20)", due=datetime.now(CHI).date().isoformat())

    async def refresh():
        return False

    u = make_update()
    await today.cmd_today(u, ctx(conn, asana=object(), refresh=refresh))
    text = replies(u)[0]
    assert text.startswith(today.STALE_NOTE) and "Mow (20)" in text


async def test_today_with_asana_off_skips_sync_and_complete_buttons(conn):
    from datetime import datetime
    from tests.helpers import add_task

    await add_task(conn, "Mow (20)", due=datetime.now(CHI).date().isoformat())

    async def refresh():
        raise AssertionError("must not call Asana when it is off")

    u = make_update()
    await today.cmd_today(u, ctx(conn, asana=None, refresh=refresh))
    assert "Mow (20)" in replies(u)[0] and "Tap a task" not in replies(u)[0]


async def test_today_shows_open_laundry(conn):
    from assistant.workflows import Engine
    from tests.fakes import FakeNotifier

    c = ctx(conn, workflows=Engine(FakeNotifier(), CHI, {"wash_minutes": 1}), asana=None)
    await laundry.cmd_laundry(make_update(), c)
    u = make_update()
    await today.cmd_today(u, c)
    assert "In progress\n- Laundry: Washing" in replies(u)[0]
