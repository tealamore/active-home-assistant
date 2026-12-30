# The web server

How the app, the PC watcher and the Obsidian plugin reach the assistant. The code
is in [`assistant/web/`](../assistant/web/), and the keys are in
[`assistant/keys.py`](../assistant/keys.py). Every call is added with
`server.route(method, path, part, handler)`, which names the one program that may
make it.

## What it protects

Your Asana account (the assistant can add, complete and move your tasks), your tasks and habits in the
database, and your attention: a stranger who can send answers could make the
phone ring.

## Threats, and what stops each one

| Threat | What stops it |
| --- | --- |
| Someone on your Wi-Fi or the internet connects | Docker publishes the port on `127.0.0.1` only, from a container that holds no keys or settings. The phone and other computers come in through Tailscale. The database isn't published at all. |
| A website open in your browser calls `127.0.0.1` | It has no key. It's also refused for its `Origin` header, for `Sec-Fetch-Site` where a browser sends no `Origin` (an image, say), or for its own domain in the `Host` header (DNS rebinding). No CORS headers are ever sent. |
| Another program on the PC calls it | It needs a key. |
| Obsidian's key is used to reach the rest of your Asana | Only the plugin's own calls are answered, with only the fields it sends, for tasks on your list. It can start, stop and finish the task you're doing, and read or answer nothing else that the app asks. Nothing from the request's path or query is passed on. |
| A program's key leaks | Each key opens only its own program's calls. Every device has its own, so `revoke watcher laptop` stops a lost laptop's watcher at once and nothing else. Revoke each program on that device. |
| Someone guesses a key | Keys are 256 random bits. After 20 wrong ones in a minute, wrong keys get a 429. The right key keeps working, so guessing can't lock you out. |
| Google reads the pushes | They hold a random id at most. The app fetches the rest from here. |
| Someone copies the database or a backup | It holds only SHA-256 hashes of the keys. The backup still has your tasks and habits, so keep it private. |
| Huge, endless or slow requests | 256 KB a body, 10 seconds to send it, 600 calls a minute for each key. 50 connections at once, and one that makes no call for 10 seconds is closed. A download may take longer, as long as it moves. |
| Odd input | Bodies with text or numbers that can't be stored are refused. Handlers check each field. Database values are always passed as parameters. |
| Errors or logs give something away | Errors sent back never include details, and the app gets only the error's type. Keys, bodies and full paths are never logged. The traceback of an unexpected error does go to the container's log, and it can quote data. |
| A hole in the server itself | The container has no root user, no Linux capabilities, a read-only filesystem and no way to gain rights. |

**Not covered:** malware running as you on the PC can read `.env`, the browser and
the Docker volume, so no key helps. Such a program could also keep the server
busy on purpose, by calling `/v1/health` over and over. A page served from port
80 of this PC passes the `Origin` check, because Obsidian on Android uses the
same origin, but it still needs a key. The port speaks plain HTTP, because it never
leaves the PC. Anything beyond it needs HTTPS, which Tailscale provides.

## The watcher's calls

| Call | What it does |
| --- | --- |
| `POST /v1/state` | What's in front, on every change and every 30 seconds. Returns `{"ok": true, "settings_version"}`. |
| `GET /v1/watcher/settings` | What to look for. Fetch it at the start and when `settings_version` changes. |

Every computer runs its own watcher with its own key (`keys new watcher laptop`).
The key's device says which computer a report is about, so the report itself
doesn't have to, and one computer's reports never change another's. A report whose
`seq` isn't higher than the last one of the same `run_id` is ignored.

Only the newest report is kept, and only the name of a game or of a site in
`video_sites`. Anything else is just `browser`, `other`, `blocked` or `none`, and a
name sent with those is dropped. `idle_seconds` is how long ago you last typed or
clicked, never what.

A game in front for 20 seconds starts a session, on whichever computer
([`assistant/sessions.py`](../assistant/sessions.py)). The app then asks how long you'll
play, and rings when the time is up. A break of up to 10 minutes is still the same
session. A watcher that sends nothing for 90 seconds counts as gone.

A video is a session too, and it's asked about after 15 minutes of watching.
You're watching if it has sound and

- it's the tab you're in, and you're not typing on another computer, or
- you haven't typed or clicked anywhere for 5 minutes, whichever screen it's on.

With a video on while you type somewhere else, you're working: that never starts a
question, and nudges still come. Watching ends after 5 minutes of that, or 10
minutes without the video. A game wins over a video. In place of No plan, the
question offers `working` ("I'm working"), which keeps videos quiet for an hour.
Games still ask, and nudges come again after 30 minutes. A video that you fell
asleep with leaves the morning alone until you type or click. The times are in
[`assistant/settings.py`](../assistant/settings.py).

The lists of games, programs and sites are the same for every computer. See and
change them with:

```sh
docker compose exec assistant python -m assistant.watcher
docker compose exec assistant python -m assistant.watcher add game_programs emulator.exe
```

## Updates

The updater, a program on this PC, puts each new build in the `updates` folder, and
the assistant hands them out, so no other device has to reach GitHub.

| Call | Key | What it does |
| --- | --- | --- |
| `GET /v1/updates/{part}?have=41` | that part's | `{"version": 42, "sha256", "size"}`, or `{"version": null}` when there's nothing newer. The part is `app` or `watcher`. |
| `GET /v1/updates/{part}/{version}/file` | that part's | The build itself |
| `GET /updates/addon.json` | none | Mozilla's update list for the Firefox add-on |
| `GET /updates/addon/{version}.xpi` | none | The signed add-on |
| `GET /v1/restart-ok` | the updater's | `{"ok": true}`, or `{"ok": false, "after": time}` while something is due in the next 15 minutes, a game's ring included. `after` is null while updates are paused. |
| `POST /v1/updates/result` | the updater's | `{"part", "version", "status"}`. `rolled_back` and `failed` send you a message, once. So does `updated` with `"late": true`, for one that was cut off and finished later. |

- `GET /v1/health` has the assistant's own `version`, or 0 if you built it by hand.
- Versions are whole numbers that only go up. Each build has a `build.json` with
  its `version`, `commit` and `needs_contract`. One that needs a newer assistant than
  this isn't offered.
- `have` is 0 for a watcher that you installed by hand.
- `build.json` also has the file's `size` and `sha256`. The updater writes them, and
  a file that doesn't match is passed over.
- Check the SHA-256 before installing.
- The add-on's two calls need no key because Firefox can't send one. They show
  nothing of yours, and only what's on this PC or your Tailscale network can reach
  them.

## Rules for the programs that call it

- Send `Authorization: Bearer <key>`.
- Retry on a 5xx or no reply. On a 429, wait as long as `Retry-After` says.
  Never retry any other 4xx.
- Call it by `127.0.0.1`, `localhost`, or a name listed in `API_HOSTS`.

## The app's calls

[`assistant/web/app.py`](../assistant/web/app.py) answers them, and
[`assistant/questions.py`](../assistant/questions.py) decides what each answer does.

| Call | What happens |
| --- | --- |
| `GET /v1/current` | `{"session": session or null, "question": question or null}`: the game you're in, and the loudest question that's due, then the newest |
| `GET /v1/questions/{id}` | One question, whatever became of it |
| `POST /v1/questions/{id}/answer` | `{"status", "session", "question"}`, with the next question if there is one |

| `GET /v1/tasks` | `{"day", "tasks", "others"}`: what's due today, once for each part you can pick, chores that run by themselves first. Never one that's past due. `others` is what's never suggested, but can be completed as a whole: blocked, without an estimate, a heading whose parts are in `tasks`, or pinned. Their `pick` is null, and `blocked` says which are blocked. `adding` is what you added that Asana doesn't have yet, and `refused` what it wouldn't have in the last 30 days, each with its `id`, `name` and `minutes`. `can_start` is false for a blocked task and for a chore whose machine isn't free. `at_home` says whether it's only suggested while you're home. |
| `POST /v1/starts` | `{"id", "task_gid", "subtask", "block_minutes", "started_at"}` starts a task without being asked: `{"question"}`, the same `in_progress` one that follows `doing`, with your id. It takes the place of whatever you were doing. The same id never starts a second one. A 409 `not_started` means that it's not on the list any more, or that it started too long ago to still be going. |
| `POST /v1/tasks` | `{"id", "name", "minutes"}` adds a task to Asana, assigned to you and due on the day it gets there. `minutes` can be null. The same id never adds a second one. `{"status": "added"}`, or `saved` while Asana can't be reached: it's then tried until Asana has it, or it's in `refused`. A 409 `not_added` means that Asana refused it or is turned off, so keep it yourself. |
| `POST /v1/completions` | Completes a task, one `subtask` or one block. `{"status": "completed", "undo_until"}`, or `already_completed`. `not_found` means that the subtask was renamed or taken off the list, so nothing was completed. A step of the laundry, like `switch` or `put away`, also moves the load along. |
| `DELETE /v1/completions/{id}` | Undoes it: 200, or 409 `too_late` once the 30 seconds are over |
| `PUT /v1/device` | Where to wake the phone: `push_token`, `app_version` and `kinds`, the question kinds this version can show. The last phone to call it gets the pushes. |
| `PUT /v1/home` | `{"at_home", "since"}`: whether you're home, `null` if the phone can't tell, and since when. Send it when it changes, and again every few hours, since it stops counting after 12. Never a place: anything else in it is ignored. |
| `PUT /v1/ride` | `{"riding", "since"}`: whether you're in a moving car, bus or train, and since when it is or isn't so. Nothing is pushed while you are, and what's due waits. Send it when it changes. Without word that a ride is over, it counts as over after 4 hours. |
| `GET /v1/questions?status=open` | `{"questions"}`: the open ones, newest first. With `status=recent`, the last 50. |
| `POST /v1/workflows` | `{"kind": "laundry"}` starts a load: `{"started", "workflow"}`. An earlier one that's in the dryer or waits to be put away stays open beside it. `false` with the one that's in the washer: if that's from more than 5 minutes ago, its `question_id` asks what became of it. |
| `POST /v1/workflows/{id}/ask` | You want to say how far that load is, without waiting for its reminder: `{"question"}`, with what comes next as its options. Left alone for 10 minutes or dismissed, it changes nothing. A 404 means that it's put away. |
| `GET /v1/activity` | `{"workflows", "timers"}`: what's running now, the oldest load first. `can_ask` says that a load has the call above, and `waits_for_you` in each says that it's done and goes off once you're home. |
| `POST /v1/timers` | `{"id", "minutes", "label"}` starts one. The same id never starts a second. |
| `DELETE /v1/timers/{id}` | Cancels it: 204, or 409 `too_late` once it went off |
| `POST /v1/free` | `{"question"}`: something to do now, with the extra option `another`, or null |
| `PUT /v1/rest` | `{"minutes"}` or `{"tonight": true}` starts a rest, 0 ends it: `{"rest_until"}` |
| `GET /v1/status`, `PUT /v1/settings` | Rest, quiet hours, nudges (`nudge_cap` only means something to an older app: there's no limit), Asana, weather, `pushes` (`on`, `off` without Firebase settings, or `refused` from when Google turns one down until it takes one), `at_home` (`null` when nobody knows), and the `versions` that each program on each device has. The settings are `quiet_hours`, `nudge_engine` and `updates` (`on` or `paused`). |
| `POST /v1/sync` | Copies Asana now: `{"status": "ok" or "failed", "last_sync"}` |

- The same `answer_id` always gets the same reply, so send an answer again until
  a reply comes. An answer to an old question gets `ignored`. `completed` still counts
  then, and so does a step of the laundry until it moves on. So does an answer that you
  gave before the question ran out, up to an hour later, if you've said nothing else
  since. For a game's question, you also have to be still playing.
- `answered_at` is when you tapped. Snoozes and waits count from it, so answers
  sent late still come out right. A time in the future counts as now, and one from
  before the question was asked as the moment it was asked.
- A chore that comes back (after a snooze, eating or a shower) is a new `nudge`
  question. It waits for quiet hours and rest to end.
- Every question has an option labelled Dismiss: `dismiss`, or `ok` and `no` where that's all they do. It closes
  the question and says nothing about the chore, so nothing is completed, moved or turned down, and nothing is
  asked in its place. A chore isn't suggested again for 90 minutes. A step of the laundry stays where it is and
  is asked once more 2 hours later. In a game the next break is in 90 minutes, with the same chore, and after
  "Which chore" the first one on the list stays.
- `completed` is answered with what's next, a `nudge` with `doing`, `another`, `not_this` and `snooze`, in
  that order because a notification shows the first three. If something is to come first, or nothing may
  ask now, it isn't. After `POST /v1/completions`, it's in the next `GET /v1/current`.
- A `nudge` without an answer is asked again as a new question after 15 minutes, and the old one is
  `replaced`. An answer to the old one counts for the new one.
- `another` with nothing left to offer is answered with a silent `notice`.
- An `in_progress` question that takes long is followed by another one, "Still on Litter?", with the
  extra option `going`. An answer to the first one then counts for that one.
- A 400 means the answer can't be given to that question. Drop it.
- A pushed question is one the app hasn't seen: a reply that carries a question,
  or reading it, takes the place of the push. Each push holds only
  `{"type": "question", "id"}`.
- A `morning` question stays open after `move`, `bump` or `undo`: the reply holds
  its new version under a new id. A 503 `asana_down` means part of it may be done
  already. Send the same answer again, and it carries on.
- `kinds` decides whether the assistant nudges you or asks about a game. Reminders
  come either way, since they have nowhere else to go, so show the text of a kind you
  don't know.
- `subtask` is matched exactly as written. After finishing one of
  `study (30x2)`, the next is `study (30)`, so read `/v1/tasks` again.

## The Obsidian plugin's calls

What the plugin already sends to Asana (its `docs/API.md`), under `/asana`.
[`assistant/web/plugin.py`](../assistant/web/plugin.py) answers them.

| Call | What happens |
| --- | --- |
| `GET /asana/users/me` | You, with only the workspace the assistant uses |
| `GET /asana/tasks` | A page of your open tasks from Asana, without what's completed here but not sent yet |
| `PUT /asana/tasks/{gid}` with `completed: true` | Saved and answered at once, sent to Asana after 30 seconds |
| ... with `completed: false` | Undoes that, or 409 once it's too late |
| ... with `due_on` or `notes` | Passed on to Asana, whose refusal comes back as it was. 502 if Asana doesn't answer. |
| `GET /asana/doing` | The task you're doing, or null: `{"data": {"id", "gid", "subtask", "block_minutes", "started_at"}}` |
| `POST /asana/doing` with `{"data": {"id", "gid", "subtask", "started_at"}}` | Starts one, as `POST /v1/starts` does for the app, in place of any other. Of a task like `Research (t 120)` it's the next block. The same id never starts a second one. A 409 `not_started` means that it's not on the list any more, or that it started too long ago. |
| `PUT /asana/doing/{id}` with `{"data": {"answer_id", "option", "answered_at"}}` | `completed` or `stop`, as in the app: `completed` completes the task, subtask or block, and Asana hears of it after 30 seconds. The same `answer_id` counts once. A 409 `not_completed` means that it was renamed or taken off the list, so nothing was completed, and `not_doing` that the id isn't of something you were doing. |

Anything else is a 400 or 404, and never reaches Asana.

- The last three are the assistant's own and not Asana's: they're about the app's `in_progress` question, so
  there's only ever one, whichever program started it. All three answer with what you're doing then.
  An assistant from before them answers 404, and the plugin then keeps its own list.
- `id` changes when "Still on it?" is asked, and `started_at` doesn't. An older id still counts.
- A shower isn't shown, and neither is a machine that runs by itself.
- Completing, bumping or ticking what you're doing with the calls above it ends it too.
- The phone is woken for one that starts in Obsidian, and with the same `question` push when one that it
  shows ends there. It then asks for what's open.

## Trying a program against it

[`scripts/dev_server.py`](../scripts/dev_server.py) runs the real server with a
fake Asana and a fake Google, a clock you can move forward, and a fresh key for
each program. Its header says how.
