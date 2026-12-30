-- Whether you're in a moving car, bus or train, as your phone last said. One row, so there's no record of your trips.
CREATE TABLE ride (
    only_one  boolean PRIMARY KEY DEFAULT true CHECK (only_one),
    riding    boolean NOT NULL,
    since     timestamptz NOT NULL,
    began     timestamptz,                      -- once it's over: when that one began
    holding   boolean NOT NULL DEFAULT false    -- nothing is pushed until the first pass after it
);
