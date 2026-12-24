-- Games: what each PC's watcher last saw, and the game you're in.
CREATE TABLE watchers (
    device       text PRIMARY KEY,        -- the name of its key (api_keys)
    run_id       uuid NOT NULL,           -- new each time that watcher starts
    seq          bigint NOT NULL,         -- counts up within a run; an older report is ignored
    received_at  timestamptz NOT NULL,
    stopping     boolean NOT NULL,
    front_kind   text NOT NULL CHECK (front_kind IN ('game', 'browser', 'other', 'blocked', 'none')),
    game         text,                    -- its name, and only for a game
    game_since   timestamptz,
    CHECK ((front_kind = 'game') = (game_since IS NOT NULL))
);

-- One row is one time you sat down to play, with breaks of up to 10 minutes in it.
CREATE TABLE sessions (
    id                uuid PRIMARY KEY,
    kind              text NOT NULL CHECK (kind IN ('game')),
    name              text,
    started_at        timestamptz NOT NULL,
    seen_at           timestamptz NOT NULL,   -- when it was last in front
    checked_at        timestamptz NOT NULL,   -- when we last looked. Long ago means the assistant was off.
    away_since        timestamptz,            -- something else is in front
    closed            boolean NOT NULL DEFAULT false,   -- away long enough to say so. It may still come back.
    paused            boolean NOT NULL DEFAULT false,   -- you're doing the chore
    muted             boolean NOT NULL DEFAULT false,   -- you're tired: no more questions this time
    asked             boolean NOT NULL DEFAULT false,   -- "How long?", since the start or the last break
    planned           boolean NOT NULL DEFAULT false,   -- you said how long
    heads_up_at       timestamptz,
    ring_at           timestamptz,
    ring_question_id  uuid,
    ended_at          timestamptz,
    -- The chore for the next break.
    gid               text,
    chore             text,
    subtask           text,
    block_minutes     integer,
    -- Goes up when the phone's alarm has to change; told is the last one the phone knows of.
    version           integer NOT NULL DEFAULT 0,
    told              integer NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX sessions_one_at_a_time ON sessions ((true)) WHERE ended_at IS NULL;

ALTER TABLE questions DROP CONSTRAINT questions_kind_check;
ALTER TABLE questions ADD CONSTRAINT questions_kind_check CHECK (kind IN (
    'nudge', 'blocked_by', 'after_blocker', 'tiny_task', 'in_progress', 'morning', 'workflow', 'deadline',
    'timer', 'brief', 'notice', 'how_long', 'pick_chore', 'time_up'));
ALTER TABLE questions ADD FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE SET NULL;
CREATE INDEX questions_session ON questions (session_id) WHERE session_id IS NOT NULL;

-- What the watcher should look for. It asks for these when they change.
CREATE TABLE watcher_lists (
    list   text NOT NULL CHECK (list IN ('game_programs', 'ignored_programs', 'video_sites', 'blocked_sites',
                                         'blocked_programs', 'blocked_words')),
    entry  text NOT NULL,
    PRIMARY KEY (list, entry)
);
INSERT INTO watcher_lists VALUES ('video_sites', 'youtube.com');
