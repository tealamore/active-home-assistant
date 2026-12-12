"""/free ("I'm free"): suggest one task now, plus the buttons on every nudge."""
from .. import rules
from ..bot import CALLBACKS, Command, now_utc, reply


async def cmd_free(update, context):
    async with context.bot_data["pool"].connection() as conn:
        text = await rules.free(conn, context.bot_data["notifier"], now_utc(), context.bot_data["tz"])
    if text:
        await reply(update, context, text)


def _nudge_response(action):
    async def handle(update, context, sid: int):
        async with context.bot_data["pool"].connection() as conn:
            async with conn.transaction():
                text = await rules.respond(conn, sid, action, now_utc(), context.bot_data["tz"])
        await update.callback_query.edit_message_text(text)
    return handle


async def _cb_pick_another(update, context, sid: int):
    async with context.bot_data["pool"].connection() as conn:
        text = await rules.pick_another(conn, context.bot_data["notifier"], sid, now_utc(),
                                        context.bot_data["tz"])
    await update.callback_query.edit_message_text(text)


CALLBACKS.update(sdone=_nudge_response("done"), ssnz=_nudge_response("snooze"),
                 sdis=_nudge_response("dismiss"), another=_cb_pick_another)

COMMAND = Command("free", "I have time now: suggest something", cmd_free, button="I'm free")
