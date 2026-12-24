-- The phone that gets the pushes. One row: connecting another replaces it.
CREATE TABLE phone (
    only_one     boolean PRIMARY KEY DEFAULT true CHECK (only_one),
    push_token   text NOT NULL,          -- where Google delivers to it; it opens nothing here
    app_version  text,
    seen_at      timestamptz NOT NULL    -- when the app last said it's there
);

-- When the app learned about a question: from a push, or from a reply to one of its calls.
ALTER TABLE questions ADD COLUMN told_at timestamptz;
UPDATE questions SET told_at = created_at;
