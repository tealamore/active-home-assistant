"""/nudges: which engine picks suggestions. Rules, rules with the models learning
in the background (the default), or the learned models live. See docs/bandit.md."""
from __future__ import annotations

from .. import settings
from ..bandit import shadow
from ..bot import command, reply

CHOICES = {
    "rules": ("rules", "Suggestions follow the fixed rules, and nothing is learned."),
    "shadow": ("shadow", "Suggestions follow the fixed rules, and the models learn from your answers."),
    "learned": ("bandit", "The learned models pick suggestions and their timing. Quiet hours, rest, "
                          "the daily cap and spacing still apply. /nudges rules switches back."),
}
NAMES = {engine: name for name, (engine, _) in CHOICES.items()}
USAGE = "Use /nudges rules, /nudges shadow or /nudges learned."


async def nudges(conn, arg: str | None) -> str:
    if not arg:
        current = NAMES.get(await shadow.engine(conn), "rules")
        return f"Suggestions: {current}. {CHOICES[current][1]}\n{USAGE}"
    choice = CHOICES.get(arg.strip().lower())
    if choice is None:
        return USAGE
    engine, text = choice
    await settings.put(conn, "nudge_engine", engine)
    return text


@command("nudges", "How suggestions are picked: rules, shadow or learned", order=65)
async def cmd_nudges(update, context):
    async with context.bot_data["pool"].connection() as conn:
        text = await nudges(conn, " ".join(context.args)[:20] if context.args else None)
    await reply(update, context, text)
