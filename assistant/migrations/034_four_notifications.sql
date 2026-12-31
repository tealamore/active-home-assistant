-- Only four things come by themselves now: a game or video that has gone on for a while, laundry and timers, problems, and
-- "Still on it?". What the others had open or planned goes away with them. A nudge that you snoozed still comes back.
-- The columns that only they used stay, so that the version before this one still runs on this database.
UPDATE questions SET status = 'expired' WHERE status = 'open'
    AND (kind IN ('how_long', 'pick_chore', 'time_up', 'morning', 'deadline', 'brief') OR (kind = 'nudge' AND NOT asked_for AND show_at <= created_at));
UPDATE scheduled_events SET status = 'cancelled' WHERE status = 'pending' AND kind = 'nudge_again';
DELETE FROM settings WHERE key IN ('next_at', 'next_after', 'nudge_decided', 'working_since');

ALTER TABLE sessions ADD COLUMN IF NOT EXISTS mixed boolean NOT NULL DEFAULT false;       -- both a game and a video
ALTER TABLE questions ADD COLUMN IF NOT EXISTS from_home boolean NOT NULL DEFAULT false;  -- it waits while you're out
