"""/sync: pull from Asana now instead of waiting for the 10-minute sync."""
from ..bot import Command, reply


async def cmd_sync(update, context):
    await reply(update, context, await context.bot_data["sync_now"]())


COMMAND = Command("sync", "Sync Asana now", cmd_sync)
