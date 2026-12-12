-- Tasks from any source. In the MVP only Asana fills it; local tasks can be
-- added later with source = 'local' without reshaping anything.
-- Task descriptions are parsed on sync and not stored.
CREATE TABLE tasks (
    id            bigserial PRIMARY KEY,
    source        text NOT NULL,
    external_id   text NOT NULL,
    name          text NOT NULL,
    due_on        date,
    due_at        timestamptz,
    completed_at  timestamptz,
    url           text,
    synced_at     timestamptz NOT NULL DEFAULT now(),
    -- parsed from the name and description, as the Obsidian plugin does
    minutes       integer,
    trackable     boolean NOT NULL DEFAULT false,
    category      text,
    subtasks      jsonb NOT NULL DEFAULT '[]',
    pick_options  text[] NOT NULL DEFAULT '{}',
    blocked       boolean NOT NULL DEFAULT false,
    early_ok      boolean NOT NULL DEFAULT true,
    gap_days      integer,
    UNIQUE (source, external_id)
);
CREATE INDEX tasks_open_due ON tasks (due_on) WHERE completed_at IS NULL;

-- Projects (e.g. Asana's "Static Day") and which tasks are in them.
CREATE TABLE projects (
    id           bigserial PRIMARY KEY,
    source       text NOT NULL,
    external_id  text NOT NULL,
    name         text NOT NULL,
    UNIQUE (source, external_id)
);

CREATE TABLE task_projects (
    task_id     bigint NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    project_id  bigint NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, project_id)
);
CREATE INDEX task_projects_project ON task_projects (project_id);

-- Tasks with their project names attached, for reading.
CREATE VIEW task_list AS
SELECT t.*,
       ARRAY(SELECT p.name FROM task_projects tp JOIN projects p ON p.id = tp.project_id
             WHERE tp.task_id = t.id ORDER BY p.name) AS projects
FROM tasks t;

CREATE TABLE workflows (
    id          bigserial PRIMARY KEY,
    kind        text NOT NULL,
    state       text NOT NULL,
    data        jsonb NOT NULL DEFAULT '{}',
    started_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    closed_at   timestamptz
);
-- Only one open workflow of each kind (for example, one laundry load).
CREATE UNIQUE INDEX workflows_one_open ON workflows (kind) WHERE closed_at IS NULL;

CREATE TABLE scheduled_events (
    id           bigserial PRIMARY KEY,
    kind         text NOT NULL,
    due_at       timestamptz NOT NULL,
    payload      jsonb NOT NULL DEFAULT '{}',
    workflow_id  bigint REFERENCES workflows(id),
    status       text NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'done', 'cancelled', 'failed')),
    attempts     integer NOT NULL DEFAULT 0,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX scheduled_events_pending ON scheduled_events (due_at) WHERE status = 'pending';

CREATE TABLE suggestions (
    id             bigserial PRIMARY KEY,
    rule           text NOT NULL,
    subject_key    text NOT NULL,
    critical       boolean NOT NULL DEFAULT false,
    sent_at        timestamptz NOT NULL DEFAULT now(),
    tg_message_id  bigint,
    response       text NOT NULL DEFAULT 'none'
                   CHECK (response IN ('none', 'done', 'snoozed', 'dismissed')),
    snooze_until   timestamptz,
    responded_at   timestamptz
);
CREATE INDEX suggestions_subject ON suggestions (subject_key);
CREATE INDEX suggestions_sent ON suggestions (sent_at);

CREATE TABLE settings (
    key    text PRIMARY KEY,
    value  jsonb NOT NULL
);
INSERT INTO settings (key, value) VALUES
    ('quiet_hours', '{"start": "22:30", "end": "08:30"}'),
    ('daily_cap', '6'),
    ('rest_until', 'null'),
    ('wash_minutes', '45'),
    ('dry_minutes', '60');
