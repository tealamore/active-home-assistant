-- Who may call the web server. Each program has its own key on each device (the
-- watcher runs on a PC and a laptop, say), so one can be cancelled without
-- touching the others. Only a hash is kept: the key itself is shown once, when
-- it's made (assistant/keys.py).
CREATE TABLE api_keys (
    part        text NOT NULL CHECK (part IN ('app', 'watcher', 'plugin')),
    device      text NOT NULL,          -- your name for it, like 'laptop'
    key_hash    bytea NOT NULL UNIQUE,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (part, device)
);
