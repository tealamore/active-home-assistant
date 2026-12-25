-- Laundry and deadline reminders in the app.
ALTER TABLE questions DROP CONSTRAINT questions_kind_check;
ALTER TABLE questions ADD CONSTRAINT questions_kind_check CHECK (kind IN (
    'nudge', 'blocked_by', 'after_blocker', 'tiny_task', 'in_progress', 'morning', 'workflow', 'deadline'));

-- The step of a workflow it asks about. Once the workflow has moved on, seq no longer matches.
ALTER TABLE questions
    ADD COLUMN workflow_id    bigint REFERENCES workflows(id) ON DELETE CASCADE,
    ADD COLUMN workflow_seq   integer,
    ADD COLUMN workflow_state text,
    ADD CHECK ((kind = 'workflow') = (workflow_id IS NOT NULL));

-- The kinds of question this version of the app can show. Any other kind stays in Telegram, so
-- each reminder arrives in one place.
CREATE TABLE phone_kinds (
    kind  text PRIMARY KEY
);
INSERT INTO phone_kinds (kind) SELECT k FROM unnest(ARRAY[
    'how_long', 'pick_chore', 'time_up', 'nudge', 'blocked_by', 'after_blocker', 'tiny_task', 'in_progress', 'morning']) k
WHERE EXISTS (SELECT 1 FROM phone);
