-- Learned nudges (docs/bandit.md). The decision log is the source of truth;
-- bandit_models is a cache that can always be rebuilt from it.

-- One row per decision: a timing decision for a slot, or a choice of task.
CREATE TABLE bandit_decisions (
    id               bigserial PRIMARY KEY,
    model            text NOT NULL CHECK (model IN ('timing', 'choice')),
    slot_start       timestamptz,          -- timing only; one decision per slot
    made_at          timestamptz NOT NULL,
    encoder_version  integer NOT NULL,     -- informational: replays re-encode the raw context
    mode             text NOT NULL CHECK (mode IN ('shadow', 'live')),
    action           text NOT NULL,        -- 'send' / 'wait', or the chosen subject_key
    task_id          bigint,
    suggestion_id    bigint REFERENCES suggestions(id),
    propensity       real CHECK (propensity BETWEEN 0 AND 1),
    sampled_score    real,
    mean_score       real,
    outcome          text CHECK (outcome IN ('done', 'completed', 'rerolled', 'snoozed',
                                             'dismissed', 'ignored', 'void')),
    reward           real CHECK (reward BETWEEN -1 AND 1),  -- what the update used; null for no update
    resolved_at      timestamptz,
    CHECK ((outcome IS NULL) = (resolved_at IS NULL)),
    CHECK (model = 'timing' OR slot_start IS NULL)
);
CREATE UNIQUE INDEX bandit_decisions_slot ON bandit_decisions (slot_start) WHERE model = 'timing';
CREATE INDEX bandit_decisions_open ON bandit_decisions (made_at) WHERE resolved_at IS NULL;
CREATE INDEX bandit_decisions_replay ON bandit_decisions (model, resolved_at, id) WHERE resolved_at IS NOT NULL;
CREATE INDEX bandit_decisions_suggestion ON bandit_decisions (suggestion_id);

-- The raw context of each decision, one row per value. An absent name means
-- "unknown"; a row with both values null means an explicit None.
CREATE TABLE bandit_context (
    decision_id  bigint NOT NULL REFERENCES bandit_decisions(id) ON DELETE CASCADE,
    name         text NOT NULL,
    value_num    double precision,
    value_text   text,
    PRIMARY KEY (decision_id, name),
    CHECK (value_num IS NULL OR value_text IS NULL)
);

-- Cached model state, per model.
CREATE TABLE bandit_models (
    model                text PRIMARY KEY CHECK (model IN ('timing', 'choice')),
    encoder_fingerprint  text NOT NULL,
    dim                  integer NOT NULL,
    precision_matrix     bytea NOT NULL,   -- float64, little-endian, row-major, d x d
    b_vector             bytea NOT NULL,   -- float64, little-endian, d
    n_updates            integer NOT NULL,
    forgotten_through    date NOT NULL,    -- last UTC day forgetting was applied for
    updated_at           timestamptz NOT NULL
);
