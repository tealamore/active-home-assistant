-- More ways to write laundry. Each of these is the whole name, because "wash" alone also means a car.
-- "It's running" on such a chore may have put it here already.
INSERT INTO self_running
SELECT name, true, 'laundry' FROM unnest(ARRAY['do the wash', 'do wash', 'washing', 'do the washing']) name
ON CONFLICT (name) DO UPDATE SET whole = EXCLUDED.whole, machine = EXCLUDED.machine;
INSERT INTO self_running
SELECT 'wash ' || thing, false, 'laundry' FROM unnest(ARRAY['whites', 'darks', 'colors', 'linens']) thing
ON CONFLICT (name) DO UPDATE SET whole = EXCLUDED.whole, machine = EXCLUDED.machine;
