"""/sync: pull from Asana now instead of waiting for the 10-minute sync."""
from ..bot import command, reply


@command("sync", "Sync Asana now", order=80)
async def cmd_sync(update, context):
    await reply(update, context, await context.bot_data["sync_now"]())
