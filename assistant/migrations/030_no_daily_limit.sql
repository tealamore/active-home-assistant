-- Nudges and reminders have no daily limit any more. If yours was 0, which turned nudges off, they stay off.
INSERT INTO settings (key, value) SELECT 'nudges', '0' FROM settings WHERE key = 'nudges_a_day' AND value = '0'
ON CONFLICT (key) DO NOTHING;
DELETE FROM settings WHERE key IN ('nudges_a_day', 'daily_cap');
