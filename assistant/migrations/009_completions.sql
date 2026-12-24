-- Everything you marked completed here, saved before Asana hears of it. The id is
-- made by whoever sent it, so sending it twice does nothing the second time.
CREATE TABLE completions (
    id              uuid PRIMARY KEY,
    via             text NOT NULL CHECK (via IN ('app', 'plugin', 'telegram', 'assistant')),
    task_gid        text NOT NULL,           -- the Asana task, or the one the subtask or block is part of
    name            text NOT NULL,           -- its name then, for telling you if something goes wrong
    subtask         text,                    -- the subtask as written, if it was one
    block_minutes   integer,                 -- minutes of a task like "Research (t 120)"; the task stays open
    completed_at    timestamptz NOT NULL,    -- when you tapped, which can be before it reached us
    received_at     timestamptz NOT NULL,
    undo_until      timestamptz,             -- null when it can't be undone here
    -- waiting: saved, to be sent. sent: Asana has it. local: nothing to send (a block).
    -- undone: taken back in time. failed: Asana refused it, or couldn't be reached for a day.
    state           text NOT NULL CHECK (state IN ('waiting', 'sent', 'local', 'undone', 'failed')),
    sent_at         timestamptz,
    crossed_off_id  bigint REFERENCES crossed_off(id) ON DELETE SET NULL,
    CHECK (subtask IS NULL OR block_minutes IS NULL),
    CHECK ((state = 'sent') = (sent_at IS NOT NULL))
);
CREATE INDEX completions_waiting ON completions (task_gid) WHERE state = 'waiting';
CREATE INDEX completions_sent ON completions (sent_at) WHERE state = 'sent';
