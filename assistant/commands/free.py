"""/free ("I'm free"): suggest one task now, plus the buttons on every nudge."""
from .. import rules
from ..bot import callback, command, now_utc, reply


@command("free", "I have time now: suggest something", button="I'm free", order=30)
async def cmd_free(update, context):
    async with context.bot_data["pool"].connection() as conn:
        text = await rules.free(conn, context.bot_data["notifier"], now_utc(), context.bot_data["tz"],
                                bandit=context.bot_data.get("bandit"))
    if text:
        await reply(update, context, text)


def _nudge_response(action):
    async def handle(update, context, sid: int):
        async with context.bot_data["pool"].connection() as conn:
            async with conn.transaction():
                text = await rules.respond(conn, sid, action, now_utc(), context.bot_data["tz"],
                                           bandit=context.bot_data.get("bandit"))
        await update.callback_query.edit_message_text(text)
    return handle


@callback("another")
async def _cb_pick_another(update, context, sid: int):
    async with context.bot_data["pool"].connection() as conn:
        text = await rules.pick_another(conn, context.bot_data["notifier"], sid, now_utc(),
                                        context.bot_data["tz"], bandit=context.bot_data.get("bandit"))
    await update.callback_query.edit_message_text(text)


@callback("srun")
async def _cb_running(update, context, sid: int):
    async with context.bot_data["pool"].connection() as conn:
        async with conn.transaction():
            text = await rules.running(conn, context.bot_data["workflows"], sid, now_utc(), context.bot_data["tz"],
                                       bandit=context.bot_data.get("bandit"))
    await update.callback_query.edit_message_text(text)


callback("sdone")(_nudge_response("done"))
callback("ssnz")(_nudge_response("snooze"))
callback("sdis")(_nudge_response("dismiss"))
