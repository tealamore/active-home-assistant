# Working on this repo

A single-user Telegram assistant: one Python 3.12 service and Postgres 16 in
Docker Compose. See [README.md](README.md) for what it does and
[docs/commands.md](docs/commands.md) for how commands are wired.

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
  input (forged button data, odd durations, huge or empty text, wrong chat),
  boundaries (midnight, quiet hours that wrap, DST changes, the cap's last
  slot), failures (Asana 429/5xx/timeouts, Telegram send errors, a crash
  mid-transaction), concurrency (two syncs, a tap while the loop runs) and
  restarts (overdue events, duplicate deliveries). A test that can't fail when
  the behavior is wrong isn't worth keeping.
- **Unit and integration tests both.** Unit tests cover one function. Integration
  tests drive the real app end to end: real Postgres, the real handlers,
  scheduler, rules and sync wired as in `main.py`. Only the edges are stubbed:
  Telegram and Asana HTTP (`httpx.MockTransport`, `tests/fakes.py`). A new
  feature gets at least one integration test of its user-visible flow. Tests
  never call real services.
- Run tests against a real Postgres: `TEST_DATABASE_URL=... coverage run --branch --source=assistant -m pytest -q`.
- Secrets live only in `.env`, which is never committed. `.env.example` holds
  placeholders only. Keep secrets out of logs, error messages and reprs (see
  `config.py` and `errors.py`).
- Only the configured Telegram chat is served (`bot.gate`). Inline button data
  is validated before use.
- The only write to Asana is completing a task the user confirmed in `/today`.
  Don't add other Asana writes without asking.

## Code conventions

- One file per Telegram command under `assistant/commands/`, registered with
  the `@command`, `@callback` and `@follow_up` decorators in `assistant/bot.py`.
- Schema changes go in a new numbered SQL file in `assistant/migrations/`;
  never edit a migration that has been merged. Store data normalized (no lists
  in columns); the `task_list` view is for reading.
- Prefer set-based SQL over per-row loops. Times are `timestamptz`, shown in `TZ`.
- Plain text only: no emojis in code, messages or docs.
- Clear variable names over short ones; explain non-obvious lines with a comment.
- Functional and lean over clever. Don't add services, containers or
  dependencies without a reason.
