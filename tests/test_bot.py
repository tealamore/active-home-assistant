from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from telegram.error import NetworkError
from telegram.ext import ApplicationHandlerStop

from assistant import bot, commands, scheduler
from assistant.commands import start, sync, timer
from assistant.notify import Notifier, SendError

CHI = ZoneInfo("America/Chicago")
NOW = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)


async def test_gate_blocks_other_chats():
    ctx = SimpleNamespace(bot_data={"chat_id": 42})
    await bot.gate(SimpleNamespace(effective_chat=SimpleNamespace(id=42)), ctx)
    for update in [SimpleNamespace(effective_chat=SimpleNamespace(id=7)), SimpleNamespace(effective_chat=None)]:
        with pytest.raises(ApplicationHandlerStop):
            await bot.gate(update, ctx)


async def test_timer_set_list_cancel(conn):
    reply = await timer.start_timer(conn, "20m water the plants", NOW, CHI)
    assert reply == "Timer set: water the plants, in 20m (at 12:20)."
    text, buttons = await timer.list_timers(conn, CHI)
    assert "water the plants" in text
    (label, data), = buttons[0]
    assert data.startswith("tcancel:")
    eid = int(data.split(":")[1])
    assert await timer.cancel_timer(conn, eid) == "Timer cancelled."
    assert await timer.cancel_timer(conn, eid) == "That timer already finished."
    assert (await timer.list_timers(conn, CHI))[0] == "No timers running."


async def test_bad_timer_and_long_label(conn):
    assert "couldn't read" in await timer.start_timer(conn, "later please", NOW, CHI)
    await timer.start_timer(conn, "5m " + "x" * 1000, NOW, CHI)
    (ev,) = await scheduler.pending(conn)
    assert len(ev["payload"]["label"]) == timer.MAX_LABEL


async def test_timer_cancel_cannot_touch_other_event_kinds(conn):
    eid = await scheduler.schedule(conn, "laundry", NOW)
    assert await timer.cancel_timer(conn, eid) == "That timer already finished."


@pytest.mark.parametrize("data,ok", [
    ("tcancel:12", True), ("tcancel:", False), ("tcancel:1;drop", False),
    ("TCANCEL:1", False), ("x" * 100 + ":1", False), ("tcancel:-1", False),
])
def test_callback_format(data, ok):
    assert bool(bot._CALLBACK.match(data)) == ok


async def test_timer_message_and_late_prefix():
    sent = []
    notifier = SimpleNamespace(send=lambda text, buttons=None: _rec(sent, text))
    h = timer.timer_handler(notifier)
    await h(None, {"payload": {"label": "tea"}}, False, NOW)
    await h(None, {"payload": {"label": "tea"}}, True, NOW)
    assert sent == ["Timer: tea", "(late, server was down) Timer: tea"]


async def _rec(sent, text):
    sent.append(text)
    return 1


async def test_notifier_turns_telegram_errors_into_retries():
    class FakeBot:
        async def send_message(self, *a, **k):
            raise NetworkError("boom with secret url")

    with pytest.raises(SendError) as e:
        await Notifier(FakeBot(), 42).send("hi")
    assert isinstance(e.value, scheduler.Retry)
    assert "secret" not in str(e.value)


async def test_notifier_sends_plain_text_to_configured_chat():
    calls = []

    class FakeBot:
        async def send_message(self, chat_id, text, reply_markup=None, **kw):
            calls.append((chat_id, text, kw))
            return SimpleNamespace(message_id=5)

    assert await Notifier(FakeBot(), 42).send("*hi*", [[("Done", "done:1")]]) == 5
    assert calls == [(42, "*hi*", {})]  # no parse_mode


def test_keyboard_has_buttons_and_commands_have_descriptions():
    cmds = commands.all_commands()
    assert all(c.description for c in cmds)
    kb = bot.reply_keyboard(cmds)
    assert kb.is_persistent and [b.text for row in kb.keyboard for b in row] == ["Today", "Laundry", "I'm free", "Rest", "Timers", "Status"]


def test_build_app_registers_gate_first():
    app = bot.build_app("123:abc", 42, commands.all_commands(), {"pool": None, "tz": CHI})
    assert app.bot_data["chat_id"] == 42
    gate_handlers = app.handlers[-1]
    assert len(gate_handlers) == 1 and gate_handlers[0].callback is bot.gate


def test_commands_register_themselves_in_order():
    cmds = commands.all_commands()
    names = [c.name for c in cmds]
    assert names[0] == "start" and len(names) == len(set(names))
    assert [c.order for c in cmds] == sorted(c.order for c in cmds)
    assert commands.all_commands() == cmds  # importing again doesn't duplicate


def test_registering_twice_is_an_error():
    import pytest as _pytest
    with _pytest.raises(ValueError):
        bot.command("start", "dup")(lambda u, c: None)
    with _pytest.raises(ValueError):
        bot.callback("tcancel")(lambda u, c, n: None)
