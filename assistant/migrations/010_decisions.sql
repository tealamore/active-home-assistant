-- Chores that run by themselves once started, so they come before ones that need you.
CREATE TABLE self_running (
    name      text PRIMARY KEY,           -- lower case, without an estimate
    whole     boolean NOT NULL,           -- true: this exact name (one you marked). false: any name with this word in it
    workflow  text                        -- the workflow that is open while it runs, if there is one
);
INSERT INTO self_running (name, whole, workflow) VALUES
    ('laundry', false, 'laundry'), ('wash', false, 'laundry'),
    ('dishes', false, NULL), ('dishwasher', false, NULL);

-- One you started that has no workflow of its own: not suggested again until it's done.
CREATE TABLE running_chores (
    name        text PRIMARY KEY,
    started_at  timestamptz NOT NULL,
    until       timestamptz NOT NULL
);

-- What each decision could have picked, and how likely each was. Task ids and numbers only,
-- as in bandit_context. A decision to wait has them too.
CREATE TABLE bandit_options (
    decision_id   bigint NOT NULL REFERENCES bandit_decisions(id) ON DELETE CASCADE,
    position      integer NOT NULL,
    task_id       bigint,
    chance        real NOT NULL CHECK (chance BETWEEN 0 AND 1),
    minutes       integer,
    category      text,
    self_running  boolean NOT NULL,
    trackable     boolean NOT NULL,
    has_subtasks  boolean NOT NULL,
    PRIMARY KEY (decision_id, position)
);

-- Every decision to nudge or wait, and how much got crossed off in the 45 minutes after it
-- (`outcome_minutes` in settings). Comparing the two says what a nudge adds.
CREATE VIEW nudge_log AS
SELECT d.id, d.made_at, d.mode, d.action, d.propensity AS chance, d.task_id, d.outcome,
       (SELECT count(*) FROM crossed_off c WHERE c.crossed_at > d.made_at AND c.crossed_at <= d.made_at + w.length)
           AS crossed_off_after
FROM bandit_decisions d
CROSS JOIN (SELECT make_interval(mins => COALESCE(
                (SELECT (value #>> '{}')::int FROM settings WHERE key = 'outcome_minutes'), 45)) AS length) w
WHERE d.model = 'timing';
