-- What the watcher on each computer last saw. Only its newest report is kept.
CREATE TABLE watchers (
    device       text PRIMARY KEY,        -- the name of its key (api_keys), so computers never mix
    run_id       uuid NOT NULL,           -- new each time that watcher starts
    seq          bigint NOT NULL,         -- counts up within a run; an older report is ignored
    received_at  timestamptz NOT NULL,
    stopping     boolean NOT NULL,        -- it said it was closing
    front_kind   text NOT NULL CHECK (front_kind IN ('game', 'browser', 'other', 'blocked', 'none')),
    game         text,                    -- its name. Nothing else is ever named.
    game_since   timestamptz,
    CHECK (front_kind = 'game' OR game IS NULL),
    CHECK ((front_kind = 'game') = (game_since IS NOT NULL))
);

-- What the watchers should look for.
CREATE TABLE watcher_lists (
    list   text NOT NULL CHECK (list IN ('game_programs', 'ignored_programs', 'video_sites', 'blocked_sites',
                                         'blocked_programs', 'blocked_words')),
    entry  text NOT NULL,
    PRIMARY KEY (list, entry)
);
INSERT INTO watcher_lists VALUES ('video_sites', 'youtube.com');
