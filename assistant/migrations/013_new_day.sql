-- The start of each day: finish what was mostly done, move the rest of yesterday's to today.
-- One row per day, so that each part happens once however often it's tried.
CREATE TABLE new_days (
    day          date PRIMARY KEY,
    finished_at  timestamptz,           -- when it was done finishing tasks
    bumped_at    timestamptz,           -- when it was done moving tasks, or left it to you
    too_many     boolean NOT NULL DEFAULT false,  -- more would move than `bump_without_asking`, so it asks first
    allowed      boolean NOT NULL DEFAULT false   -- and you said yes
);

-- What it changed in Asana, each with an Undo. Saved before Asana is told.
CREATE TABLE day_changes (
    id        uuid PRIMARY KEY,
    day       date NOT NULL REFERENCES new_days(day) ON DELETE CASCADE,
    kind      text NOT NULL CHECK (kind IN ('finished', 'bumped')),
    task_gid  text NOT NULL,
    name      text NOT NULL,
    from_on   date NOT NULL,            -- its due date before
    from_at   timestamptz,              -- and its time of day, if it had one
    to_on     date,                     -- null for a finished task
    state     text NOT NULL DEFAULT 'planned' CHECK (state IN ('planned', 'done', 'skipped', 'undone')),
    CHECK ((kind = 'finished') = (to_on IS NULL)),
    UNIQUE (day, task_gid, kind)
);
CREATE INDEX day_changes_task ON day_changes (task_gid);

-- "Bump: no" in a description keeps a task on its date.
ALTER TABLE tasks ADD COLUMN bump_ok boolean NOT NULL DEFAULT true;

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
