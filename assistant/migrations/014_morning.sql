-- The 11 AM question: how the day adds up, and what the start of the day changed.
ALTER TABLE questions DROP CONSTRAINT questions_kind_check;
ALTER TABLE questions ADD CONSTRAINT questions_kind_check
    CHECK (kind IN ('nudge', 'blocked_by', 'after_blocker', 'tiny_task', 'in_progress', 'morning'));

-- The tasks it asks about.
CREATE TABLE question_tasks (
    question_id  uuid NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    position     integer NOT NULL,
    gid          text NOT NULL,
    PRIMARY KEY (question_id, position)
);

ALTER TABLE new_days ADD COLUMN added_up_at timestamptz;   -- when the day was added up, whether or not it asked
