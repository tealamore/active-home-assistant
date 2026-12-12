-- Every task name we have seen with a Category:, keyed by the name without its
-- estimate and ignoring case. Kept separately from tasks, so the history
-- outlives the Asana rows (which are dropped 30 days after completion).
CREATE TABLE category_log (
    name_key  text PRIMARY KEY,
    category  text NOT NULL,
    seen_at   timestamptz NOT NULL
);

-- An uncategorized task gets a guess from the log the first time sync sees it,
-- and keeps it. Its own Category: always wins and clears the guess.
ALTER TABLE tasks ADD COLUMN guessed_category text;

-- The view's t.* was fixed when it was created, so recreate it to pick up the
-- new column. Same definition as in 002.
DROP VIEW task_list;
CREATE VIEW task_list AS
SELECT t.*,
       ARRAY(SELECT p.name FROM task_projects tp JOIN projects p ON p.id = tp.project_id
             WHERE tp.task_id = t.id ORDER BY p.name) AS projects,
       COALESCE((SELECT jsonb_agg(jsonb_build_object('text', s.text, 'minutes', s.minutes,
                                                     'done', s.done, 'blocked', s.blocked)
                                  ORDER BY s.position)
                 FROM subtasks s WHERE s.task_id = t.id), '[]'::jsonb) AS subtasks,
       ARRAY(SELECT o.option FROM task_pick_options o WHERE o.task_id = t.id ORDER BY o.position)
           AS pick_options
FROM tasks t;
