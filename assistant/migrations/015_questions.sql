-- What the app shows and asks. One row is one question; an answer usually leads to the next one.
CREATE TABLE questions (
    id             uuid PRIMARY KEY,
    kind           text NOT NULL CHECK (kind IN ('nudge', 'blocked_by', 'after_blocker', 'tiny_task', 'in_progress')),
    status         text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'answered', 'replaced', 'expired')),
    session_id     uuid,                      -- the game or video it's part of, if any
    alert          text NOT NULL CHECK (alert IN ('ring', 'normal', 'silent')),
    text           text NOT NULL,
    created_at     timestamptz NOT NULL,
    show_at        timestamptz NOT NULL,      -- later than created_at after a snooze, or for a reminder
    expires_at     timestamptz,
    snoozes_left   integer NOT NULL DEFAULT 0 CHECK (snoozes_left >= 0),
    -- You already said what's blocking you, so refusing this one isn't asked about again.
    asked_already  boolean NOT NULL DEFAULT false,
    -- "The dishwasher should be done": it doesn't mean you're busy with it.
    reminder       boolean NOT NULL DEFAULT false,
    suggestion_id  bigint REFERENCES suggestions(id) ON DELETE SET NULL,   -- the nudge that started it
    -- The chore it's about. One you typed yourself has no gid.
    gid            text,
    name           text NOT NULL,
    subtask        text,
    block_minutes  integer,
    -- The chore that comes back after this one: laundry, while you shower first.
    then_gid       text,
    then_name      text,
    then_subtask   text,
    then_block     integer
);
CREATE INDEX questions_open ON questions (show_at) WHERE status = 'open';

-- "Why this one?": the strongest first.
CREATE TABLE question_reasons (
    question_id  uuid NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    position     integer NOT NULL,
    text         text NOT NULL,
    PRIMARY KEY (question_id, position)
);

-- Every answer, kept so that your order can be learned from it later. `reply` is what was sent
-- back, word for word, because the same answer sent again gets the same reply.
CREATE TABLE answers (
    id            uuid PRIMARY KEY,           -- made by the app
    question_id   uuid NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    option        text NOT NULL,
    gid           text,                       -- the chore you named, for "other"
    name          text,
    answered_at   timestamptz NOT NULL,       -- when you tapped, which can be before it reached us
    received_at   timestamptz NOT NULL,
    accepted      boolean NOT NULL,
    reply         jsonb NOT NULL
);
CREATE INDEX answers_question ON answers (question_id);

-- The due date a task had before the start of the day moved it. Null if it was never moved.
ALTER TABLE tasks ADD COLUMN first_due_on date;

-- Same definition as in 007: t.* was fixed when the view was made.
DROP VIEW task_list;
CREATE VIEW task_list AS
SELECT t.*,
       ARRAY(SELECT p.name FROM task_projects tp JOIN projects p ON p.id = tp.project_id
             WHERE tp.task_id = t.id ORDER BY p.name) AS projects,
       COALESCE((SELECT jsonb_agg(jsonb_build_object('text', s.text, 'minutes', s.minutes, 'repeats', s.repeats,
                                                     'done', s.done, 'blocked', s.blocked)
                                  ORDER BY s.position)
                 FROM subtasks s WHERE s.task_id = t.id), '[]'::jsonb) AS subtasks,
       ARRAY(SELECT o.option FROM task_pick_options o WHERE o.task_id = t.id ORDER BY o.position)
           AS pick_options
FROM tasks t;
