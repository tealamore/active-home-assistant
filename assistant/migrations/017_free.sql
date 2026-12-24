-- A nudge you asked for with I'm free can be swapped for another.
ALTER TABLE questions ADD COLUMN asked_for boolean NOT NULL DEFAULT false;
