-- Whether you're in a moving car, bus or train, as your phone last said. One row, so there's no record of your trips.
CREATE TABLE ride (
    only_one  boolean PRIMARY KEY DEFAULT true CHECK (only_one),
    riding    boolean NOT NULL,
    since     timestamptz NOT NULL,
    holding   boolean NOT NULL DEFAULT false    -- nothing is pushed until the first pass after it
);

-- Deadlines whose last reminder came up in one, by the subject_key it would have had. Each goes once you've had it.
CREATE TABLE held_deadlines (
    subject_key  text PRIMARY KEY
);
