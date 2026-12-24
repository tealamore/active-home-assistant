# The web server

How the app, the PC watcher and the Obsidian plugin reach the assistant. The code
is in [`assistant/web/`](../assistant/web/), and the keys are in
[`assistant/keys.py`](../assistant/keys.py). Every call is added with
`server.route(method, path, part, handler)`, which names the one program that may
make it.

## What it protects

Your Asana account (the assistant can write to it), your tasks and habits in the
database, and your attention: a stranger who can send answers could make the
phone ring.

## Threats, and what stops each one

| Threat | What stops it |
| --- | --- |
| Someone on your Wi-Fi or the internet connects | Docker publishes the port on `127.0.0.1` only, from a container that holds no keys or settings. The phone and other computers come in through Tailscale. The database isn't published at all. |
| A website open in your browser calls `127.0.0.1` | It has no key. It's also refused for its `Origin` header, for `Sec-Fetch-Site` where a browser sends no `Origin` (an image, say), or for its own domain in the `Host` header (DNS rebinding). No CORS headers are ever sent. |
| Another program on the PC calls it | It needs a key. |
| Obsidian's key is used to reach the rest of your Asana | Only the plugin's own calls are answered, with only the fields it sends, for tasks on your list. Nothing from the request's path or query is passed on. |
| A program's key leaks | Each key opens only its own program's calls. Every device has its own, so `revoke watcher laptop` stops a lost laptop's watcher at once and nothing else. Revoke each program on that device. |
| Someone guesses a key | Keys are 256 random bits. After 20 wrong ones in a minute, wrong keys get a 429. The right key keeps working, so guessing can't lock you out. |
| Google reads the pushes | They hold only a random id. The app fetches the rest from here. |
| Someone copies the database or a backup | It holds only SHA-256 hashes of the keys. The backup still has your tasks and habits, so keep it private. |
| Huge, endless or slow requests | 256 KB a body, 10 seconds to send it, 600 calls a minute for each key. 50 connections at once, and one that makes no call for 10 seconds is closed. |
| Odd input | Bodies with text or numbers that can't be stored are refused. Handlers check each field. Database values are always passed as parameters. |
| Errors or logs give something away | Errors sent back never include details, and Telegram gets only the error's type. Keys, bodies and full paths are never logged. The traceback of an unexpected error does go to the container's log, and it can quote data. |
| A hole in the server itself | The container has no root user, no Linux capabilities, a read-only filesystem and no way to gain rights. |

**Not covered:** malware running as you on the PC can read `.env`, the browser and
the Docker volume, so no key helps. Such a program could also keep the server
busy on purpose, by calling `/v1/health` over and over. A page served from port
80 of this PC passes the `Origin` check, because Obsidian on Android uses the
same origin, but it still needs a key. The port speaks plain HTTP, because it never
leaves the PC. Anything beyond it needs HTTPS, which Tailscale provides.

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
| `GET /v1/current` | `{"session": null, "question": question or null}`: the loudest question that's due, then the newest |
| `GET /v1/questions/{id}` | One question, whatever became of it |
| `POST /v1/questions/{id}/answer` | `{"status", "session", "question"}`, with the next question if there is one |

| `GET /v1/tasks` | `{"day", "tasks"}`: what's due today, once for each part you can pick, chores that run by themselves first |
| `POST /v1/completions` | Completes a task, one `subtask` or one block. `{"status": "completed", "undo_until"}`, or `already_completed` |
| `DELETE /v1/completions/{id}` | Undoes it: 200, or 409 `too_late` once the 30 seconds are over |
| `PUT /v1/device` | Where to wake the phone: `push_token`, `app_version` and `kinds`, the question kinds this version can show. The last phone to call it gets the pushes. |
| `GET /v1/questions?status=open` | `{"questions"}`: the open ones, newest first. With `status=recent`, the last 50. |
| `POST /v1/workflows` | `{"kind": "laundry"}` starts a load: `{"started", "workflow"}`, or `false` with the one that's going |
| `GET /v1/activity` | `{"workflows", "timers"}`: what's running now |
| `POST /v1/timers` | `{"id", "minutes", "label"}` starts one. The same id never starts a second. |
| `DELETE /v1/timers/{id}` | Cancels it: 204, or 409 `too_late` once it went off |
| `POST /v1/free` | `{"question"}`: something to do now, with the extra option `another`, or null |
| `PUT /v1/rest` | `{"minutes"}` or `{"tonight": true}` starts a rest, 0 ends it: `{"rest_until"}` |
| `GET /v1/status`, `PUT /v1/settings` | Rest, quiet hours, nudges, Asana and weather. The settings are `quiet_hours` and `nudge_engine`. |
| `POST /v1/sync` | Copies Asana now: `{"status": "ok" or "failed", "last_sync"}` |

- The same `answer_id` always gets the same reply, so send an answer again until
  a reply comes. An answer to an old question gets `ignored`, and only
  `completed` still counts then.
- `answered_at` is when you tapped. Snoozes and waits count from it, so answers
  sent late still come out right. A time in the future counts as now.
- A chore that comes back (after a snooze, eating or a shower) is a new `nudge`
  question. It waits for quiet hours and rest to end.
- A 400 means the answer can't be given to that question. Drop it.
- A pushed question is one the app hasn't seen: a reply that carries a question,
  or reading it, takes the place of the push. Each push holds only
  `{"type": "question", "id"}`.
- A `morning` question stays open after `move`, `bump` or `undo`: the reply holds
  its new version under a new id. A 503 `asana_down` means part of it may be done
  already. Send the same answer again, and it carries on.
- A reminder of a kind the app didn't name in `kinds` goes to Telegram instead.
  Each one arrives in one place.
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

Anything else is a 400 or 404, and never reaches Asana.

## Trying a program against it

[`scripts/dev_server.py`](../scripts/dev_server.py) runs the real server with a
fake Asana and a fake Telegram, a clock you can move forward, and a fresh key for
each program. Its header says how.
