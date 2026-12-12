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

The stack is two containers: `assistant` (Python 3.12) and `db` (Postgres 16,
named volume `pgdata`). The database port is not published, and the bot uses
Telegram long polling, so nothing listens on the host.

## Develop

```sh
python -m venv venv && . venv/bin/activate
pip install -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://postgres:test@localhost:5432/test pytest
```

Tests that need Postgres are skipped when `TEST_DATABASE_URL` is unset. CI
runs everything against a Postgres 16 service container.

Schema changes go in a new numbered file in `assistant/migrations/`; they are
applied in order at startup.

## Security notes

- `.env` holds every secret and is git- and docker-ignored. Config objects
  never print secrets in `repr()`, and httpx request logging is turned down
  because Telegram URLs contain the bot token.
- The app container runs as a non-root user with a read-only filesystem, no
  Linux capabilities and `no-new-privileges`.
- CI runs with a read-only token and does not persist git credentials.
