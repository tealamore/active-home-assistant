-- More ways to write laundry. Each of these is the whole name, because "wash" alone also means a car.
INSERT INTO self_running
SELECT name, true, 'laundry' FROM unnest(ARRAY['do the wash', 'do wash', 'washing', 'do the washing']) name;
INSERT INTO self_running
SELECT 'wash ' || thing, false, 'laundry' FROM unnest(ARRAY['whites', 'darks', 'colors', 'linens']) thing;
