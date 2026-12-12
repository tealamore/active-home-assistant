"""The Telegram handlers, driven with fake updates against the real test database."""
from zoneinfo import ZoneInfo

from assistant import bot, commands, scheduler
from assistant.commands import laundry, start, sync, timer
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
