-- Keep what a nudge said so Snooze can send it again, and allow "rerolled"
-- (passed over with Pick another) as a response.
ALTER TABLE suggestions
    ADD COLUMN text     text NOT NULL DEFAULT '',
    ADD COLUMN task_id  bigint,
    ADD COLUMN url      text;
ALTER TABLE suggestions DROP CONSTRAINT suggestions_response_check;
ALTER TABLE suggestions ADD CONSTRAINT suggestions_response_check
    CHECK (response IN ('none', 'done', 'snoozed', 'dismissed', 'rerolled'));
