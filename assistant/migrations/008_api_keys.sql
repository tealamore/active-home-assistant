-- Who may call the web server. Each program has its own key, so one can be
-- cancelled without touching the others. Only a hash is kept: the key itself is
-- shown once, when it's made (assistant/keys.py).
CREATE TABLE api_keys (
    part        text PRIMARY KEY CHECK (part IN ('app', 'watcher', 'plugin')),
    key_hash    bytea NOT NULL UNIQUE,
    created_at  timestamptz NOT NULL DEFAULT now()
);
