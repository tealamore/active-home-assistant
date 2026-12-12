-- Subtasks and `Pick one:` options get their own tables instead of list columns.
CREATE TABLE subtasks (
    task_id   bigint NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    position  integer NOT NULL,
    text      text NOT NULL,
    minutes   integer,
    done      boolean NOT NULL DEFAULT false,
    blocked   boolean NOT NULL DEFAULT false,
    PRIMARY KEY (task_id, position)
);

CREATE TABLE task_pick_options (
    task_id   bigint NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    position  integer NOT NULL,
    option    text NOT NULL,
    PRIMARY KEY (task_id, position)
);

-- Carry over anything already stored in the old columns.
INSERT INTO subtasks (task_id, position, text, minutes, done, blocked)
SELECT t.id, e.ord - 1, e.item->>'text', (e.item->>'minutes')::int,
       COALESCE((e.item->>'done')::boolean, false), COALESCE((e.item->>'blocked')::boolean, false)
FROM tasks t, jsonb_array_elements(t.subtasks) WITH ORDINALITY AS e(item, ord);

INSERT INTO task_pick_options (task_id, position, option)
SELECT t.id, o.ord - 1, o.option
FROM tasks t, unnest(t.pick_options) WITH ORDINALITY AS o(option, ord);

DROP VIEW task_list;
ALTER TABLE tasks DROP COLUMN subtasks, DROP COLUMN pick_options;

-- Read-only convenience: a task with its projects, subtasks and pick options
-- attached, so code that reads tasks gets everything in one row. Storage stays
-- in the tables.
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
