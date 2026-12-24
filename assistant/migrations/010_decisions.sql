-- Chores that run by themselves once started, so they come before ones that need you.
CREATE TABLE self_running (
    name     text PRIMARY KEY,        -- lower case, without an estimate
    whole    boolean NOT NULL,        -- true: this exact name (one you marked). false: any name with this word in it
    machine  text NOT NULL            -- what it runs on. If a workflow has this name, that follows it.
);
INSERT INTO self_running VALUES
    ('laundry', false, 'laundry'), ('wash', false, 'laundry'),
    ('dishes', false, 'dishwasher'), ('dishwasher', false, 'dishwasher');

-- Chores that come after starting it: "Switch laundry" makes sense only once the washer is done.
-- One is offered only while its machine is in one of these states: a workflow's, or 'idle'.
CREATE TABLE machine_steps (
    machine  text NOT NULL,
    word     text NOT NULL,
    state    text NOT NULL,
    starts   boolean NOT NULL,        -- it sets something else going, like the dryer
    PRIMARY KEY (machine, word, state)
);
INSERT INTO machine_steps
SELECT 'laundry', word, 'wash_done', true FROM unnest(ARRAY['switch', 'move', 'transfer', 'dryer', 'dry']) word
UNION ALL SELECT 'laundry', 'hang', 'wash_done', false
UNION ALL SELECT 'laundry', 'sort', 'idle', false
UNION ALL SELECT 'laundry', word, state, false FROM unnest(ARRAY['fold', 'away', 'iron']) word,
                                             unnest(ARRAY['dry_done', 'put_away', 'put_away_due']) state
UNION ALL SELECT 'dishwasher', word, 'idle', false FROM unnest(ARRAY['unload', 'empty', 'away', 'dry']) word;

-- A machine without a workflow that you said is running, and until when we take that to be so.
CREATE TABLE running_machines (
    machine     text PRIMARY KEY,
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
