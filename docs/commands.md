# How bot commands work

Every Telegram command lives in its own file under
[`assistant/commands/`](../assistant/commands/). A file registers its command by
decorating a function. Nothing else needs editing: the Telegram menu, the
keyboard under the chat, and the routing are all built from what registered.

## The pieces

| File | What it holds |
| --- | --- |
| [`assistant/bot.py`](../assistant/bot.py) | The decorators (`@command`, `@callback`, `@follow_up`), the registries they fill (`COMMANDS`, `CALLBACKS`, `FOLLOW_UPS`), the chat lock (`gate`), the routing, and `build_app` |
| [`assistant/commands/__init__.py`](../assistant/commands/__init__.py) | `all_commands()`, which imports every module in the folder and returns the commands sorted by `order` |
| [`assistant/commands/*.py`](../assistant/commands/) | One file per command, for example [`start.py`](../assistant/commands/start.py) and [`timer.py`](../assistant/commands/timer.py) |
| [`assistant/main.py`](../assistant/main.py) | `run()` calls `all_commands()` and passes the result to `build_app` |
| [`assistant/errors.py`](../assistant/errors.py) | `ErrorReporter`, which gets anything a command raises |

## The three decorators

```python
@command("timers", "List timers, with Cancel buttons", button="Timers", order=51)
async def cmd_timers(update, context): ...
```

- **`@command(name, description, button=None, order=100)`** registers a `/name`
  command. `description` is shown in Telegram's command menu. `button` puts a
  label on the persistent keyboard, and tapping it runs the same handler.
  `order` sets the position in both the menu and the keyboard (lowest first).
- **`@callback(prefix)`** handles inline buttons whose data is a prefix plus
  one to three numbers, like `tcancel:7` or `wf:7:3:0`. The numbers are passed
  to the handler as arguments: `tcancel:7` calls it with `7` (the timer id),
  and `wf:7:3:0` with `7, 3, 0` (workflow 7, step 3, button 0). Data in any
  other shape is ignored, so a forged button can't pass arbitrary text.
- **`@follow_up(state)`** handles the text you type after the bot asks a
  question such as "How long?". The command sets
  `context.chat_data["awaiting"] = state` and sends the question; your next
  message goes to this handler instead of the normal routing.

Registering the same command name or callback prefix twice raises a
`ValueError` at startup, so a copy-paste mistake fails loudly instead of one
handler silently winning.

## At startup

Importing a module runs its decorators, so importing the folder is what fills
the registries.

```mermaid
sequenceDiagram
    participant main as main.run()
    participant init as commands/__init__.py
    participant mod as commands/*.py
    participant bot as bot.py
    participant tg as Telegram

    main->>init: all_commands()
    loop every module in the folder (pkgutil.iter_modules)
        init->>mod: import
        mod->>bot: @command / @callback / @follow_up
        bot->>bot: append to COMMANDS, CALLBACKS, FOLLOW_UPS
    end
    init-->>main: COMMANDS sorted by (order, name)
    main->>bot: build_app(token, chat_id, commands, ...)
    bot->>bot: keyboard from each command's button
    bot->>bot: one CommandHandler per command
    bot->>tg: set_my_commands (the menu)
```

## When a message arrives

```mermaid
flowchart TD
    U[Update from Telegram] --> G{gate: is it the configured chat?}
    G -- no --> X[Dropped silently, logged]
    G -- yes --> K{What kind?}
    K -- "/command" --> C[That command's handler]
    K -- inline button tap --> P{"data matches prefix:n[:n[:n]]<br/>and prefix is in CALLBACKS?"}
    P -- yes --> CB["CALLBACKS[prefix](update, context, *numbers)"]
    P -- no --> W[Logged as unknown, ignored]
    K -- plain text --> A{"chat_data['awaiting'] set?"}
    A -- yes --> F["FOLLOW_UPS[state](update, context, text)"]
    A -- no --> B{Text is a keyboard button label?}
    B -- yes --> C
    B -- no --> H[Reply with the help text]
    C & CB & F -. raises .-> E["error_handler: ErrorReporter.report()<br/>notifies you, replies 'Something went wrong'"]
```

The gate runs in handler group -1, before everything else, so strangers who
find the bot never get a reply. Any exception from a handler goes to
`error_handler` in [`bot.py`](../assistant/bot.py), which hands it to
[`ErrorReporter`](../assistant/errors.py). That logs the traceback and sends you
the error type right away (repeats of the same error are held back for 10
minutes).

## Adding a command

Create one file, for example `assistant/commands/water.py`:

```python
"""/water: log that the plants were watered."""
from ..bot import command, reply


@command("water", "Log that the plants were watered", button="Water", order=55)
async def cmd_water(update, context):
    async with context.bot_data["pool"].connection() as conn:
        ...
    await reply(update, context, "Logged.")
```

That's all. On the next start it appears in the menu and on the keyboard
between Timers (51) and Sync (80). Add a test next to the others in
[`tests/test_bot_handlers.py`](../tests/test_bot_handlers.py), and if the
command needs a button, register a `@callback` in the same file.
