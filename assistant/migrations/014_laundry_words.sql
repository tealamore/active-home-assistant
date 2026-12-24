-- "Wash car" isn't laundry. A name of several words matches a task that has all of them.
DELETE FROM self_running WHERE name = 'wash' AND machine = 'laundry';
INSERT INTO self_running
SELECT 'wash', true, 'laundry'     -- a task or subtask called just that
UNION ALL SELECT 'wash ' || thing, false, 'laundry'
          FROM unnest(ARRAY['clothes', 'sheets', 'bedding', 'blankets', 'towels']) thing;
