-- Videos: what's playing on each computer, and a session for when you're watching.
ALTER TABLE watchers
    ADD COLUMN video           text,          -- the site: youtube.com
    ADD COLUMN video_in_front  boolean,       -- it's the tab you're in. If not, it may be on your other screen.
    ADD COLUMN video_since     timestamptz,
    ADD COLUMN idle_seconds    integer,       -- since you last typed or clicked
    ADD CHECK (num_nulls(video, video_in_front, video_since) IN (0, 3));

ALTER TABLE sessions DROP CONSTRAINT sessions_kind_check;
ALTER TABLE sessions ADD CONSTRAINT sessions_kind_check CHECK (kind IN ('game', 'video'));
ALTER TABLE sessions
    ADD COLUMN watched     interval NOT NULL DEFAULT '0',      -- how much of it you were watching
    ADD COLUMN background  boolean NOT NULL DEFAULT false;     -- you said "I'm working"

ALTER TABLE questions ADD COLUMN about_video boolean NOT NULL DEFAULT false;   -- "How long?" offers "I'm working"
