-- Everything crossed off, one row each: what "nothing's getting done" is measured
-- against. Kept apart from tasks, so it outlives the Asana rows (which are dropped
-- 30 days after completion).
CREATE TABLE crossed_off (
    id           bigserial PRIMARY KEY,
    -- task: a whole task. subtask: one ticked off. pomodoro: one repeat taken off
    -- "study (30x2)". block: 30 minutes of a task like "Research (t 120)".
    -- step: a workflow started or moved along, like the laundry.
    kind         text NOT NULL CHECK (kind IN ('task', 'subtask', 'pomodoro', 'block', 'step')),
    source       text NOT NULL,          -- the task's source, or 'workflow'
    external_id  text NOT NULL,          -- the task's id there (for a subtask, its task's), or the workflow's
    name         text NOT NULL,          -- the task's name, or the subtask as written
    minutes      integer,                -- its estimate; one repeat's for a pomodoro
    crossed_at   timestamptz NOT NULL,   -- when it happened, as closely as we can tell
    noticed_at   timestamptz NOT NULL    -- when we found out
);
CREATE INDEX crossed_off_when ON crossed_off (crossed_at);
CREATE INDEX crossed_off_item ON crossed_off (source, external_id);
-- A task counts once, however many ways we hear about it.
CREATE UNIQUE INDEX crossed_off_task_once ON crossed_off (source, external_id) WHERE kind = 'task';

INSERT INTO crossed_off (kind, source, external_id, name, minutes, crossed_at, noticed_at)
SELECT 'task', source, external_id, name, minutes, completed_at, synced_at
FROM tasks WHERE completed_at IS NOT NULL;

-- "study (30x2)" is a 30-minute subtask to do twice: below, m[1] is "30" and m[2] is "2".
ALTER TABLE subtasks ADD COLUMN repeats integer NOT NULL DEFAULT 1 CHECK (repeats >= 1);
UPDATE subtasks s SET minutes = NULLIF(r.m[1]::int, 0), repeats = GREATEST(r.m[2]::int, 1)
FROM (SELECT task_id, position, regexp_match(text, '\((\d{1,6})x(\d{1,3})\)', 'i') AS m
      FROM subtasks) r
WHERE r.task_id = s.task_id AND r.position = s.position AND r.m IS NOT NULL;

-- Same definition as in 004, with each subtask's repeats.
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
