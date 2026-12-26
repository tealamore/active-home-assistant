-- "Still on it?", once a task you're doing takes longer than its estimate.
ALTER TABLE questions
    ADD COLUMN check_at    timestamptz,                    -- when to ask that, or null for never
    ADD COLUMN checks      smallint NOT NULL DEFAULT 0,    -- 1 for the first time it's asked, 2 for the second
    ADD COLUMN doing_since timestamptz;                    -- when you started: the same from the first note to the last check
