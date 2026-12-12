-- Every task name we have seen with a Category:, keyed by the name without its
-- estimate and ignoring case. Used to guess a category for repeats of a task
-- that were made without one. Kept separately from tasks, so the history
-- outlives the Asana rows (which are dropped 30 days after completion).
CREATE TABLE category_log (
    name_key  text PRIMARY KEY,
    category  text NOT NULL,
    seen_at   timestamptz NOT NULL
);
