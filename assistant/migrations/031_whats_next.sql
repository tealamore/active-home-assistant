-- What's next: offered as soon as you finish something, and asked again while you don't answer (assistant/whats_next.py).
ALTER TABLE questions
    ADD COLUMN is_next      boolean NOT NULL DEFAULT false,   -- it says "Next:", with Start and Something else
    ADD COLUMN finished_id  bigint,                           -- what you'd finished, in crossed_off. Undo that, and it goes
    ADD COLUMN asked_again  integer NOT NULL DEFAULT 0;       -- how many times before this one you didn't answer
