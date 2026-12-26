-- "At home: yes" or "At home: no" in a description. Null without one: then the category says it.
ALTER TABLE tasks ADD COLUMN at_home boolean;

-- Whether you're home, as your phone last said. One row, so there's no record of your days, and the
-- phone never says where home or you are.
CREATE TABLE whereabouts (
    only_one  boolean PRIMARY KEY DEFAULT true CHECK (only_one),
    at_home   boolean,                  -- null: the phone can't tell
    since     timestamptz NOT NULL,
    heard_at  timestamptz NOT NULL      -- the phone says it again now and then, also when nothing changed
);

-- Same definition as in 017: t.* was fixed when the view was made.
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
