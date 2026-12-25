-- Tasks added in the app, saved before Asana hears of them. The id is made by the phone, so
-- sending one twice adds it once.
CREATE TABLE added_tasks (
    id           uuid PRIMARY KEY,
    name         text NOT NULL,          -- as Asana gets it: "Dishes (15)"
    received_at  timestamptz NOT NULL,
    -- waiting: saved, to be sent. sent: Asana has it. failed: Asana refused it.
    state        text NOT NULL DEFAULT 'waiting' CHECK (state IN ('waiting', 'sent', 'failed')),
    tries        integer NOT NULL DEFAULT 0,
    next_try_at  timestamptz NOT NULL,
    asked_at     timestamptz,            -- when Asana was last asked to make it. From then on it may have it.
    due_on       date,                   -- the date it was asked for with
    sent_at      timestamptz,
    task_gid     text UNIQUE,            -- the task it became
    CHECK (num_nulls(asked_at, due_on) IN (0, 2)),
    CHECK (num_nulls(sent_at, task_gid) = CASE WHEN state = 'sent' THEN 0 ELSE 2 END)
);
CREATE INDEX added_tasks_waiting ON added_tasks (next_try_at) WHERE state = 'waiting';
