# active-home-assistant

A self-hosted, proactive personal assistant that talks to you on Telegram.
It reads tasks from Asana, runs durable timers and household workflows, and
nudges you when something is worth doing. The spec lives in the project's
"Proactive assistant MVP spec" doc.

## Run it

```sh
cp .env.example .env   # fill in tokens, chat id and a database password
docker compose up -d --build
docker compose logs -f assistant
```

On an empty database it only starts with `NEW_DATABASE=true` in `.env`, which the
example has. Take that out after the first start: if the assistant ever stops with
"The database is empty" later, your data is under another Docker project name, and
the message says how to get back to it.

The stack is three containers: `assistant` (Python 3.12), `db` (Postgres 16,
named volume `pgdata`) and `web`, which only passes port 8420 through to the
assistant, on this PC only (`127.0.0.1`). The database port is not published.

**If port 8420 is taken** by another program, `docker compose up` says "address
already in use" and only `web` stays off: the assistant still runs Telegram and
your timers, but the app, the watcher and Obsidian can't reach it. Docker
doesn't try again by itself. Close the other program, or set another `API_PORT`
in `.env` (and in each program that calls it), then run `docker compose up -d`.

## Connect the app, the watcher and Obsidian

Each program that calls the web server needs its own key on each device it runs
on. Make one with:

```sh
docker compose exec assistant python -m assistant.keys new app phone
docker compose exec assistant python -m assistant.keys new watcher pc
docker compose exec assistant python -m assistant.keys new watcher laptop
docker compose exec assistant python -m assistant.keys new plugin laptop
docker compose exec assistant python -m assistant.keys new updater pc
```

The device can be any short name. The key is shown once and only a hash of it is
stored. Making a new one for the same program and device, or `revoke watcher
laptop`, stops the old one at once and leaves the others alone. `list` shows
which exist. [docs/web-server.md](docs/web-server.md) says what the server
protects against.

**Obsidian:** in the Asana Today plugin's settings, set **API base URL** to
`http://127.0.0.1:8420/asana` and put the plugin's key where the Asana token
was. Completing a task is saved here first, so it counts even while Asana is down,
and goes to Asana after 30 seconds (`undo_seconds` in the settings table). The
plugin has no undo itself: reopen the task in Asana.
Bumps and description edits go straight on to Asana. The list doesn't load
while the assistant is off. To go back, restore the two old settings.

**Your phone:** to be woken for a nudge, it needs a free Firebase project. In
the Firebase console, open **Project settings**, then **Service accounts**, and
generate a new private key. Copy `project_id`, `client_email` and `private_key`
from the file it gives you into `.env`, run `docker compose up -d`, and delete the
file. Without this, your reminders and suggestions stay in Telegram. The app can
still show your tasks, complete them and suggest something when you're free. If one of the
three is wrong, you hear so in Telegram, and reminders keep coming there.

A program on another device, like your phone or laptop, can't use `127.0.0.1`. It
reaches this PC through Tailscale: add this PC's Tailscale name to `API_HOSTS` in
`.env`.

## Updates by themselves

A small program on this PC can bring in what you merge: the assistant itself, and
new versions of the watcher, the Firefox add-on and the app for it to hand out. It
backs up the database first, and goes back if a new version doesn't answer.
[docs/updater.md](docs/updater.md) has the setup.

## The start of each day

At 12:01 AM the assistant can finish tasks from earlier days that got two thirds
of their estimate or more, and move the other open ones to today. **It's off
until you turn it on**, because it changes Asana by itself:

```sh
docker compose exec assistant python -m assistant.new_day       # what it would do now
docker compose exec assistant python -m assistant.new_day on    # or off
```

At 11 AM, if today's tasks add up to more than 10 hours, the app asks once which
to move to tomorrow. That works with or without the above. It also lists what was
finished and moved, each with an Undo.

It only touches tasks assigned to you. `Bump: no` in a description keeps a task on
its date. If more than 10 would move at once, it leaves them for you to decide.
The minutes come from what you crossed off, never from ticked boxes.

Before you turn it on, check how Asana treats one repeating task: move its date,
complete it, then reopen it, and look at the next copy each time.

## Use it

Everything is on the button keyboard (**Today · Laundry · I'm free · Rest ·
Timers · Status**) and in the command menu next to the text box.

| Command | Does |
|---|---|
| `/today` | Overdue and due-today tasks, laid out like the Asana Today plugin. Tap one to complete it in Asana (asks first). |
| `/laundry` | Starts the laundry workflow, or shows where it's at |
| `/free` | Suggests one task now (weighted toward short ones) |
| `/timer 20m water the plants`, `/timers` | Persistent timers |
| `/rest 2h`, `/rest tonight`, `/back` | Only urgent deadlines get through while resting |
| `/quiet 23:00-08:00` | Quiet hours: no nudges, but your own timers still go off |
| `/status` | Rest, quiet hours, nudges today, what you last crossed off, what's next, last Asana sync, weather, nudge engine |
| `/nudges rules`, `/nudges shadow`, `/nudges learned` | How suggestions are picked: fixed rules, rules while the models learn (default), or the learned models ([docs/bandit.md](docs/bandit.md)) |
| `/sync` | Sync Asana now (it also syncs every 10 minutes) |

Once your phone is connected, "Got a few minutes?" no longer comes in Telegram.
The app nudges you instead, when nothing's been crossed off for 90 minutes: one
task, at most 6 times a day, never in quiet hours, a rest or a chore you're
doing, or for a while after you say you're hungry, tired or out. Every number is
in `NUMBERS` in [`assistant/settings.py`](assistant/settings.py), and a row in the
`settings` table with the same key changes it. For example, `nudges_a_day` set
to 0 turns these nudges off.

When the PC watcher sees a game, the app asks how long you'll play instead. When
that time is up it rings, and asks you to pause for one chore and come back.

Nudge buttons: **Done** only records it here and never changes Asana.
**Snooze 1h** brings it back in an hour, **Dismiss** stops it for that due date.

The bot reads Asana task names and descriptions the same way as the Obsidian
plugin (`(20)`, `(t 120)`, `(30x2)` on a subtask, `Category:`, `Subtasks:`, `(blocked)`,
`Pick one:`, the Static Day project), plus two markers for getting ahead:
`Early: no` (never suggest before the due date) and `Gap: 3d` (don't suggest
if a same-named task was done in the last 3 days).

It writes to Asana only when you ask: completing a task you confirmed in
`/today`, and passing on what you do in Obsidian (below). If Asana is down, a
completion is kept and tried until it gets there. The start of each day writes there
too, once you turn it on, and so does moving tasks to tomorrow when you ask for it.

`/today` syncs with Asana before it answers, since Asana is the source of
truth. If Asana can't be reached it shows the last sync and says so. Setting
`ASANA_ENABLED=false` turns the whole Asana integration off: no client is
created, nothing calls Asana, and `/today` shows local tasks without Complete
buttons.

A task with open subtasks is never suggested itself, only its subtasks that
have an estimate, as in the plugin. `study (30x2)` is a 30-minute subtask to
do twice, so it also comes up twice as often. A task that others are filed
under (Research, when something has `Category: research`) isn't suggested
itself either.

Chores that run by themselves come first: laundry (or washing clothes, sheets,
bedding, blankets or towels), dishes and dishwasher.
Tap **It's running** once you've started one, and it isn't suggested again while
it runs: the laundry gets its usual reminders, and the dishwasher is left alone for
two hours (`running_minutes`). The words are in the `self_running` table.

The steps after that are only suggested when it's time for them: "Switch laundry"
once the washer is done, "Fold laundry" once it's dry, and "Unload dishwasher" once
it isn't running. A load the assistant doesn't know about has no steps, so start it
with **It's running** or `/laundry`. The words are in the `machine_steps` table.

A task with no `Category:` gets the category last seen on a task with the same
name (ignoring case and the estimate) and is marked "(category guessed)" in
`/today`. The guess is only used for grouping here and is never written to Asana.

Everything you cross off is recorded in the `crossed_off` table: completed
tasks, ticked subtasks, each pomodoro taken off a repeated subtask
(`study (30x2)` becoming `study (30)`), and laundry steps. What you cross off
in Asana or Obsidian is noticed by comparing each sync with the one before it.
Nothing uses the record yet except `/status`.

With `LATITUDE` and `LONGITUDE` set in `.env` (two decimals is enough), the bot
fetches an hourly rain forecast from Open-Meteo once an hour, for the learned
suggestions in [docs/bandit.md](docs/bandit.md). The coordinates go only to
Open-Meteo. `/status` shows when the forecast was last updated. A forecast more
than 3 hours old counts as unknown, never as dry. Leave both empty to turn
weather off.

## Back up

`scripts/backup.sh` dumps the database to `backups/` and keeps 14 days. Add it
to cron (the script header has the line), and do one test restore. The
[updater](docs/updater.md) makes a backup of its own before each update.

## Develop

```sh
python -m venv venv && . venv/bin/activate
pip install -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://postgres:test@localhost:5432/test pytest
```

`tests/test_integration.py` runs the app end to end, wired exactly as in
production (`main.assemble`), against Postgres. Only Telegram's and Asana's HTTP
are replaced, by the stubs in `tests/stubs.py`. Those tests follow the spec's
acceptance demo and also try to break it.

Tests that need Postgres are skipped when `TEST_DATABASE_URL` is unset. CI
runs everything against a Postgres 16 service container, with `scripts/test.sh`,
which is faster than plain `pytest`.

Schema changes go in a new numbered file in `assistant/migrations/`; they are
applied in order at startup.

## Security notes

- `.env` holds every secret and is git- and docker-ignored. Config objects
  never print secrets in `repr()`, and httpx request logging is turned down
  because Telegram URLs contain the bot token.
- The web server is published on `127.0.0.1` only. Every call except
  `/v1/health` needs a key, and a key only opens its own program's calls.
- The app's containers run as a non-root user with a read-only filesystem, no
  Linux capabilities and `no-new-privileges`. The one with the open port gets
  none of the settings in `.env`.
- CI runs with a read-only token and does not persist git credentials.
