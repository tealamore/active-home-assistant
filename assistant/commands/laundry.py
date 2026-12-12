"""/laundry: start the laundry workflow (or see where it's at), and its buttons."""
from ..bot import CALLBACKS, Command, now_utc, reply


async def cmd_laundry(update, context):
    async with context.bot_data["pool"].connection() as conn:
        async with conn.transaction():
            text, buttons = await context.bot_data["workflows"].start(conn, "laundry", now_utc())
    await reply(update, context, text, buttons)


async def _cb_workflow(update, context, workflow_id: int, seq: int = -1, index: int = -1):
    async with context.bot_data["pool"].connection() as conn:
        async with conn.transaction():
            text = await context.bot_data["workflows"].press(conn, workflow_id, seq, index, now_utc())
    await update.callback_query.edit_message_text(text)


CALLBACKS["wf"] = _cb_workflow

COMMAND = Command("laundry", "Start laundry, or see where it's at", cmd_laundry, button="Laundry")
