-- One load in the washer at a time, rather than one open load: the last one can be in the dryer, or wait to be put away.
DROP INDEX workflows_one_open;
CREATE UNIQUE INDEX workflows_one_in_the_machine ON workflows (kind)
    WHERE closed_at IS NULL AND state IN ('new', 'washing', 'wash_done');
