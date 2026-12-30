# active-home-assistant

A self-hosted, proactive personal assistant that talks to you in its own Android
app. It reads tasks from Asana, runs durable timers and household workflows, and
nudges you when something is worth doing. The app is the only way it can reach you,
so [connect it](#connect-the-app-the-watcher-and-obsidian) right after the first start.

## Run it

On Windows, in PowerShell:

1. **Install** [Docker Desktop](https://docs.docker.com/desktop/setup/install/windows-install/)
   and [Git](https://git-scm.com/downloads/win), and start Docker Desktop. In its
   **Settings > General**, turn on **Start Docker Desktop when you sign in to your
   computer**, so that the assistant is back after a restart.
2. **Get the code:**

   ```powershell
   git clone https://github.com/tealamore/active-home-assistant.git
   cd active-home-assistant
   cp .env.example .env
   notepad .env
   ```

3. **Fill in `.env`** and save it:
   - `ASANA_PAT`: a token from [Asana's developer page](https://app.asana.com/0/my-apps).
   - `POSTGRES_PASSWORD`: what `[guid]::NewGuid().ToString("N")` prints. Use only letters and
     digits. Don't change it later, because the database keeps the one from its first start.
   - `TZ`: your time zone. Quiet hours, the start of the day and every time you see go by it.
4. **Start it:**

   ```powershell
   docker compose up -d --build
   docker compose logs -f assistant
   ```

   The log says `started` when it runs, and what's wrong if it doesn't. **Ctrl + C** closes
   the log, not the assistant. <http://127.0.0.1:8420/v1/health> then shows `"ok":true`.
5. **Take `NEW_DATABASE=true` out of `.env`** and run `docker compose up -d`. It lets the
   assistant start on an empty database. If it ever stops with "The database is empty" later,
   your data is under another Docker project name, and the message says how to get back to it.

On Linux or a Mac it's the same, with your own editor and `openssl rand -hex 24` for the password.

**After you change `.env`**, run `docker compose up -d`. Once you have the
[updater](docs/updater.md), run `python -m updater restart` instead: the other one
would start the version in this folder, which can be an old one.

The stack is three containers: `assistant` (Python 3.12), `db` (Postgres 16,
named volume `pgdata`) and `web`, which only passes port 8420 through to the
assistant, on this PC only (`127.0.0.1`). The database port is not published.

**If port 8420 is taken** by another program, `docker compose up` says "address
already in use" and only `web` stays off: the assistant still runs
your timers, but the app, the watcher and Obsidian can't reach it. Docker
doesn't try again by itself. Close the other program, or set another `API_PORT`
in `.env` (and in each program that calls it).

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
Bumps and description edits go straight on to Asana. What you start in Obsidian
shows as in progress in the app, and the other way round, one task at a time
([docs/web-server.md](docs/web-server.md#the-obsidian-plugins-calls)). It takes up to
half a minute to reach your phone. The list doesn't load while the assistant is off. To go back, restore the two old settings.

**Your phone:** to be woken for a nudge, it needs a free Firebase project. In
the Firebase console, open **Project settings**, then **Service accounts**, and
generate a new private key. Copy `project_id`, `client_email` and `private_key`
from the file it gives you into `.env`, each without the comma after it, and delete the
file. The app needs a file from the same project, and [its own
guide](https://github.com/tealamore/nudge-android#pushes) says how. Without this, nothing
nudges you, and you only see your reminders when you open the app. If one of the three
is wrong, it's the same, and the app says so when you open it. `docker compose logs
assistant` says so too.

A program on another device, like your phone or laptop, can't use `127.0.0.1`. It
reaches this PC through Tailscale: run `tailscale serve --bg 8420` here, and add this PC's
Tailscale name to `API_HOSTS` in `.env`. [The app's
guide](https://github.com/tealamore/nudge-android#connect-it-to-your-assistant) has every step.

## Updates by themselves

A small program on this PC can bring in what you merge: the assistant itself, and
new versions of the watcher, the Firefox add-on and the app for it to hand out. It
backs up the database first, and goes back if a new version doesn't answer.
[docs/updater.md](docs/updater.md) has the setup.

## The start of each day

At 12:01 AM the assistant can finish yesterday's tasks that got two thirds of their
estimate or more, and move the other open ones to today. Anything older is ignored, also
if the PC was off for a few days. **It's off until you turn it on**, because it changes
Asana by itself:

```sh
docker compose exec assistant python -m assistant.new_day       # what it would do now
docker compose exec assistant python -m assistant.new_day on    # or off
```

At 11 AM, if today's tasks add up to more than 10 hours, the app asks once which
to move to tomorrow. That works with or without the above. It also lists what was
finished and moved, each with an Undo.

It only touches tasks assigned to you. `Bump: no` in a description keeps a task on
its date. If more than 10 would move at once, it asks you at 11 AM, or as soon as it can
later that day, until quiet hours begin. Without an answer they stay on their date.
The minutes come from what you crossed off, never from ticked boxes.

Before you turn it on, check how Asana treats one repeating task: move its date,
complete it, then reopen it, and look at the next copy each time.

## Use it

Everything is in the app: today's tasks, laundry, timers, **I'm free**, rest, quiet
hours and the status. [docs/web-server.md](docs/web-server.md#the-apps-calls) lists what
it can ask for.

These come by themselves. They wait in the app until you've answered them, except that a
deadline's reminder goes away after a day, the brief after 16 hours and the evening's at midnight:

- **The morning brief**, when quiet hours end: today's tasks, and how many are left from yesterday.
- **What's left**, once at 6 PM: "4 tasks are left today (95 minutes). 1 has no estimate."
  Blocked tasks don't count. Static Day tasks do, and don't need an estimate.
- **Deadlines**, only for a task with a set time: a day, 3 hours and an hour before.
- **Laundry and timers**, when they're done, or once you're home if you went out.
- **Problems**, like Asana not answering for half an hour.

**Dismiss** is on every question. It closes it without an answer, so nothing counts as done, moved or
turned down, and nothing else is asked in its place. The task stays on your list and isn't suggested for
90 minutes (`not_today_minutes`), and no other nudge comes for 45 (`nudge_gap_minutes`). Laundry isn't forgotten: it stays where it was, and reminds you once more
2 hours later. In a game, the next break is 90 minutes away.

**A new load** can go in as soon as the washer is free, also while the last one is in the dryer or waits to be put
away. Each has its own reminders, which then say when you started that load. You don't have to wait for a reminder to
say what you did: tap **Update** beside the load. Your list says it too, wherever you complete it. "Switch laundry",
or `switch` under Laundry, moves the load that's in the washer to the dryer, and `hang` hangs it to dry. `put away`
puts away every load that's done in the dryer or waits for that, never one that's washing or drying. Completing Laundry
itself only clears loads that wait to be put away. Undo it within half an hour, and the load is back where it was. If
it can't tell which load you mean, it asks: you tapped **Moved to dryer** for the last load, say, and tick `switch` while
the next one is washing. The name has to be about just that, so "Buy laundry detergent" or "Clean laundry room" does nothing.

Say that you want to shower first, or that you're hungry, tired or out, and nothing else asks for
your attention until that's over: no nudge, no evening reminder and no game's ring. The same goes
while you're doing a chore: after **Doing it**, or when you start one yourself with **Start** beside it
in the app. Only a machine that's done, your own timers, the morning brief and the last hour
before a set time get through.

**If a task takes longer than it should**, it asks "Still on Litter?", with **Done**, **Still going**
and **Stop for now**. That's half the estimate late and at least 5 minutes, so after 10 minutes for a
5-minute task and after 90 for an hour. Without an estimate it's after 30 minutes, and it's never
later than 4 hours. Still going starts the same wait again. If you don't answer, it asks once more
15 minutes later, and 15 minutes after that it lets go of it and nudges can come again. In quiet
hours or a rest it asks once, without a sound.

**To see why it asked, or why it didn't**, run `docker compose logs --since 3h assistant`. It has
a line for each question, what you answered and until when that holds the others off, and never
a task's name.

**As soon as you finish something, it tells you what's next**: "Next: Litter for 5 minutes?", with
**Start**, **Something else**, **Not this** and **Snooze**.

- **Finished in the app:** the next one is there at once. In Obsidian it takes half a minute, and in
  Asana itself up to 10 minutes, because that's how often it's copied.
- **You don't answer:** it asks about the same one again every 15 minutes (`nudge_again_minutes`), in place
  of the last, so there's never more than one. If it wouldn't suggest that one any more, because you've
  moved it to another day, blocked it or gone out, say, it picks another.
- **Something else:** another one each time. With today's all passed over, it offers what's due in the
  next 7 days, and then says that's everything. After 15 minutes it goes through them again, today's first.
- **Stop for now:** it offers something 15 minutes later.
- **Snooze:** that one comes back at its own time, also if you finish something else meanwhile.
- **Undo:** what it offered goes away again.

Nothing comes in quiet hours, a rest, a game or a chore you're doing, or for a while after you say you're
hungry, tired, out or not today. It also keeps 5 minutes away from other reminders, unless you've just
finished something.

That's once you're going. At the start of the day, or after a break, the app nudges you when
nothing's been crossed off for 90 minutes. There's no daily limit. Every number is
in `NUMBERS` in [`assistant/settings.py`](assistant/settings.py), and a row in the
`settings` table with the same key changes it. For example, `nudges` set
to 0 turns all of these nudges off. [docs/bandit.md](docs/bandit.md) says how it can learn
which nudges work.

When the PC watcher sees a game, or you've watched a video for 15 minutes, the app
asks how long instead. When that time is up it rings, and asks you to pause for one
chore and come back. A video in the background while you work doesn't count
([docs/web-server.md](docs/web-server.md#the-watchers-calls)).

The assistant reads Asana task names and descriptions the same way as the Obsidian
plugin (`(20)`, `(t 120)`, `(30x2)` on a subtask, `Category:`, `Subtasks:`, `(blocked)`,
`Pick one:`, the Static Day project), plus some markers of its own:

- `Early: no`: never suggest it before the due date.
- `Gap: 3d`: don't suggest it if a same-named task was done in the last 3 days.
- `At home: yes`: only suggest it while you're home. More below.

Put them under `Category:` and `Blocked:`, because the plugin reads those two only at the
very top of a description.

It writes to Asana only when you ask: completing or adding a task in the app, and passing on
what you do in Obsidian (above). If Asana is down, what you completed or added is kept and
tried until it gets there. The start of each day writes there
too, once you turn it on, and so does moving tasks to tomorrow when you ask for it.

A task you add in the app is assigned to you, and due on the day it gets to Asana. The minutes
go in its name, like `Vacuum (15)`. Without them it's on your list but never suggested. With
`ASANA_PROJECT_GIDS` set it goes into the first of those projects, so anyone who can see that
project can see it too.

It copies Asana every 10 minutes, right before a nudge, and when you ask for it in the
app. Setting `ASANA_ENABLED=false` turns the whole Asana integration off: no client is
created and nothing calls Asana.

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
with **It's running** or the laundry button. The words are in the `machine_steps` table.

A task with no `Category:` gets the category last seen on a task with the same
name (ignoring case and the estimate). The guess is only used for learning and for
what's done at home, and is never written to Asana.

### While you're out

If you tell the app where home is, it works out whether you're there, and tells the
assistant only "home" or "out". Where home is and where you are stay on your phone. The database
keeps only the last word, since when, and when you last came home. A task that was offered because you
came home is kept with that reason, like every suggestion, and the log on this PC can say that you were
out or came home. While you're out, at-home tasks aren't suggested: not in nudges, **I'm free** or a
game's chores. They stay on your list, and set times are still reminded of. The
evening reminder is then about what you can do there, like "1 task is left today (10 minutes).
3 more are for when you're home."

Which tasks are at-home ones:

1. `At home: yes` or `At home: no` in the description always counts.
2. Without it, everything in the categories `home` and `outside` is one, because outside is your
   own yard. So is what runs by itself, like laundry and dishes.
3. Anything else can be done anywhere.

The phone says it again every few hours. If it hasn't for 12 hours, or can't tell, everything is
suggested as if you were home.

**When you come home** after an hour or more, it waits 10 minutes and then offers the shortest at-home
task that's due today, if it takes 15 minutes or less: "Welcome home. Litter for 5 minutes?" Quiet
hours, a rest and everything else that holds nudges back hold this one back too, and the next nudge
comes as long after it as after any other. One you haven't answered for 15 minutes makes way for it.

**Timers and laundry wait for you.** If you start one at home and go out, it doesn't go off while
you're out. It does within half a minute of the phone saying that you're home, before anything else
is offered: "Washer's done. It finished at 3:10 PM." The laundry's reminders wait too. A timer you
set while you're out, or in the 30 minutes before the phone noticed that you left, goes off as usual,
because it may be for a parking meter. So does everything when nobody knows where you are. If the
phone says nothing for 12 hours, what waited goes off then, or at the end of quiet hours.

### In the car

If you turn this on in the app, your phone says when you're in a moving car, and the assistant keeps
quiet until you've stopped: no nudges, reminders, morning questions, timers or laundry. It only hears
"riding" or not, and since when. A phone can't tell driving from riding along, so a bus or a train
counts too. The app has a button for when you want to hear from it anyway.

Once you've stopped:

1. Timers and laundry that finished meanwhile come within half a minute, and say when that was. One
   of them makes a sound, and the rest only show. What you started at home still waits until you're there.
2. A deadline whose last reminder came up in the car is said once, also when it has passed: "Was due
   at Sat 17:00: Call the bank". If quiet hours have begun, you hear it once they end. Other reminders
   come one at a time, 5 minutes apart, as usual.
3. Nudges wait 10 more minutes (`after_ride_minutes`), so a short stop brings none.

If the phone never says that you've stopped, it's over after 4 hours (`ride_longest_minutes`).

Everything you cross off is recorded in the `crossed_off` table: completed
tasks, ticked subtasks, each pomodoro taken off a repeated subtask
(`study (30x2)` becoming `study (30)`), and laundry steps. What you cross off
in Asana or Obsidian is noticed by comparing each sync with the one before it.
What's next comes after each one, and the start of the day counts the
minutes from it.

### Outside chores

A task in the category `outside` isn't suggested when it's dark, or would be before it's done, or
when there's rain, snow or a storm by then. A chance of rain counts from 50% (`rain_percent`). This
goes for everything above too: nudges, **I'm free**, a game's chores and the evening reminder,
which then says "1 more is outside, and it's dark." The task stays on your list, so you can still
start it yourself.

It needs `LATITUDE` and `LONGITUDE` in `.env` (two decimals is enough). With them it works out
sunrise and sunset by itself, and fetches an hourly forecast from Open-Meteo once an hour, which the
learned suggestions in [docs/bandit.md](docs/bandit.md) use as well. The coordinates go only to
Open-Meteo. The status has when the forecast was last updated. A forecast more than 3 hours old
counts as unknown, and then it's suggested. Leave both empty to turn weather and daylight off.

## Back up

The [updater](docs/updater.md) backs up the database before each update, which isn't
every day. Do one test restore of whichever kind you use. A backup has your tasks and
habits in it, so keep it private.

**On Windows**, make one yourself in PowerShell, in the assistant's folder:

```powershell
$backup = "$HOME\assistant-$(Get-Date -Format yyyy-MM-dd).dump"
docker compose exec db pg_dump -U assistant -d assistant -Fc -f /tmp/backup.dump
docker compose exec db pg_restore -f /dev/null /tmp/backup.dump
docker compose cp db:/tmp/backup.dump $backup
docker compose exec db rm /tmp/backup.dump
docker compose exec db psql -U assistant -d assistant -c "SELECT count(*) FROM tasks"
```

If any line shows an error, the backup isn't good. The second one reads it through, to
see that it's whole. The last one counts your tasks: with 0, it's the wrong database.
[Go back to a backup](docs/updater.md#go-back-to-a-backup) says how to put it back. Without the updater, the last step there is
`docker compose up -d`.

**On Linux or a Mac**, `scripts/backup.sh` writes to `backups/` and keeps 14 days. Its
first lines have what to add to cron. It fails if the dump did, or if the database
doesn't have the assistant's tables. To put one back:

```sh
docker compose stop assistant
docker compose exec db psql -U assistant -d postgres -c "ALTER DATABASE assistant RENAME TO before_restore"
docker compose exec db createdb -U assistant assistant
gunzip -c backups/assistant-2026-12-24.sql.gz | docker compose exec -T db psql -q -v ON_ERROR_STOP=1 -U assistant assistant
docker compose up -d   # or, with the updater: python -m updater restart
```

Today's database stays, as `before_restore`. Once all is well, remove it with
`docker compose exec db dropdb -U assistant before_restore`.

## Develop

```sh
python -m venv venv && . venv/bin/activate
pip install -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://postgres:test@localhost:5432/test pytest
```

`tests/test_integration.py` runs the app end to end, wired exactly as in
production (`main.assemble`), against Postgres. Only the HTTP of
Asana, Google and Open-Meteo is replaced, by the stubs in `tests/stubs.py`.

Tests that need Postgres are skipped when `TEST_DATABASE_URL` is unset. CI
runs everything against a Postgres 16 service container, with `scripts/test.sh`,
which is faster than plain `pytest`.

Schema changes go in a new numbered file in `assistant/migrations/`; they are
applied in order at startup.

## Security notes

- `.env` holds every secret and is git- and docker-ignored. Config objects
  never print secrets in `repr()`, and httpx request logging is turned down.
- The web server is published on `127.0.0.1` only. Every call except
  `/v1/health` needs a key, and a key only opens its own program's calls.
- The app's containers run as a non-root user with a read-only filesystem, no
  Linux capabilities and `no-new-privileges`. The one with the open port gets
  none of the settings in `.env`.
- CI runs with a read-only token and does not persist git credentials.
