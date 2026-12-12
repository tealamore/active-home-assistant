"""/start: confirms the bot is talking to the configured chat."""
from ..bot import command, reply


@command("start", "Check the bot is connected", order=0)
async def cmd_start(update, context):
    await reply(update, context, "Hi! I'm connected to this chat. Use the buttons below or the menu.")
