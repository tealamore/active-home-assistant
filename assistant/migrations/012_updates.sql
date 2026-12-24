-- The updater's own key: it asks when a restart is all right, and says how an update went.
ALTER TABLE api_keys DROP CONSTRAINT api_keys_part_check;
ALTER TABLE api_keys ADD CONSTRAINT api_keys_part_check CHECK (part IN ('app', 'watcher', 'plugin', 'updater'));

-- The version each program last said it has.
CREATE TABLE versions (
    part     text NOT NULL,
    device   text NOT NULL,            -- the name of its key (api_keys)
    version  integer NOT NULL,
    seen_at  timestamptz NOT NULL,
    PRIMARY KEY (part, device)
);

-- How each update went. The same news twice is one row, so you hear of it once.
CREATE TABLE update_results (
    part         text NOT NULL,
    version      integer NOT NULL,
    status       text NOT NULL CHECK (status IN ('updated', 'rolled_back', 'failed')),
    received_at  timestamptz NOT NULL,
    PRIMARY KEY (part, version, status)
);
