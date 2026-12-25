# Working on this repo

A single-user assistant that talks to its own Android app: one Python 3.12
service and Postgres 16 in Docker Compose. See [README.md](README.md) for what
it does and [docs/web-server.md](docs/web-server.md) for the calls it answers.

## Pull requests

- **No stacked PRs.** PRs are squash-merged, so a branch built on another
  unmerged branch conflicts after every merge. Branch each PR from `main`, keep
  it independent, and open the next one only after the previous one is merged.
  If two changes depend on each other, put them in one PR or land them in order.
- **Never push to `main`.** Work on a branch and open a PR. Only the owner merges.
- **Keep PRs small enough to actually read**: one concern per PR, ideally a few
  hundred lines including tests. Split anything bigger.
- To update a branch after `main` moves, merge `main` into it. Don't rebase or
  force-push a branch that already has a PR.
- PR descriptions say what changed and why, list the tests added, and give the
  coverage before and after.

## Testing and security come first

- Every change comes with tests. CI fails if total coverage goes down compared
  with the base branch (`scripts/coverage_gate.py`), so add tests rather than
  trimming them. Never skip or weaken a test to get green.
- **Write tests that try to break the code**, not tests that restate what it
  does. For each change, ask how it could fail and test that: bad or hostile
  input (forged answers, odd numbers, huge or empty text, a wrong key),
  boundaries (midnight, quiet hours that wrap, DST changes, the cap's last
  slot), failures (Asana 429/5xx/timeouts, Google refusing a push, a crash
  mid-transaction), concurrency (two syncs, a tap while the loop runs) and
  restarts (overdue events, duplicate deliveries). A test that can't fail when
  the behavior is wrong isn't worth keeping.
- **Unit and integration tests both.** Unit tests cover one function. Integration
  tests drive the real app end to end: real Postgres, the real handlers,
  scheduler, rules and sync wired as in `main.py`. Only the edges are stubbed:
  Asana, Google and Open-Meteo HTTP (`httpx.MockTransport`, `tests/stubs.py`).
  A new feature gets at least one integration test of its user-visible flow.
  Tests never call real services.
- Run tests against a real Postgres: `TEST_DATABASE_URL=... coverage run --branch --source=assistant -m pytest -q`.
- Secrets live only in `.env`, which is never committed. `.env.example` holds
  placeholders only. Keep secrets out of logs, error messages and reprs (see
  `config.py` and `errors.py`).
- Every call needs a key, which opens only its own program's calls
  (`web/server.py`). The only ones without a key are health and the Firefox
  add-on's updates. Every field is checked before use (`web/fields.py`).
- Writes to Asana are only what the user does in the app or Obsidian, which
  includes adding a task in the app (`adding.py`), and the start of the day once
  it's turned on (`new_day.py`).
  Don't add other Asana writes without asking.

## Code conventions

- The app's calls live in `assistant/web/`, one file per program or subject, and
  each lists its routes at the end.
- Schema changes go in a new numbered SQL file in `assistant/migrations/`;
  never edit a migration that has been merged. Store data normalized (no lists
  in columns); the `task_list` view is for reading.
- Prefer set-based SQL over per-row loops. Times are `timestamptz`, shown in `TZ`.
- Plain text only: no emojis in code, messages or docs.
- Clear variable names over short ones; explain non-obvious lines with a comment.
- Functional and lean over clever. Don't add services, containers or
  dependencies without a reason.
