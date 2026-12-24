-- Timers, the morning brief and plain messages in the app.
ALTER TABLE questions DROP CONSTRAINT questions_kind_check;
ALTER TABLE questions ADD CONSTRAINT questions_kind_check CHECK (kind IN (
    'nudge', 'blocked_by', 'after_blocker', 'tiny_task', 'in_progress', 'morning', 'workflow', 'deadline',
    'timer', 'brief', 'notice'));

-- The app makes a timer's id, so that sending it twice starts one. Ones from Telegram get one here.
UPDATE scheduled_events SET payload = payload || jsonb_build_object('id', gen_random_uuid())
WHERE kind = 'timer' AND NOT payload ? 'id';
CREATE UNIQUE INDEX scheduled_events_timer_id ON scheduled_events ((payload->>'id')) WHERE kind = 'timer';
