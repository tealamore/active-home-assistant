-- How the learned nudges are doing (docs/bandit.md, "Evaluation"). Read-only.
-- Run: docker compose exec -T db psql -U assistant assistant < scripts/bandit_report.sql
-- Each query is one table; compare 'shadow' weeks (the rules deciding) with 'live' weeks.

\echo 'Tasks completed per week (the real goal)'
SELECT date_trunc('week', completed_at)::date AS week, count(*) AS completed
FROM tasks WHERE completed_at IS NOT NULL
GROUP BY 1 ORDER BY 1 DESC LIMIT 12;

\echo 'Suggestion outcomes per week and mode (choice decisions, one per suggestion sent)'
SELECT date_trunc('week', made_at)::date AS week, mode, count(*) AS suggestions,
       round(avg((outcome IN ('done', 'completed'))::int) FILTER (WHERE outcome IS NOT NULL), 2) AS led_to_completion,
       round(avg((outcome = 'dismissed')::int) FILTER (WHERE outcome IS NOT NULL), 2) AS dismissed,
       round(avg((outcome = 'rerolled')::int) FILTER (WHERE outcome IS NOT NULL), 2) AS rerolled,
       round(avg((outcome = 'snoozed')::int) FILTER (WHERE outcome IS NOT NULL), 2) AS snoozed,
       round(avg((outcome = 'ignored')::int) FILTER (WHERE outcome IS NOT NULL), 2) AS ignored,
       count(*) FILTER (WHERE outcome IS NULL) AS still_open
FROM bandit_decisions WHERE model = 'choice'
GROUP BY 1, 2 ORDER BY 1 DESC, 2;

\echo 'Non-critical nudges per day'
SELECT (sent_at AT TIME ZONE current_setting('TimeZone'))::date AS day, count(*) AS nudges
FROM suggestions WHERE NOT critical AND split_part(rule, ':', 1) IN ('nudge', 'r1', 'r4', 'r5')
GROUP BY 1 ORDER BY 1 DESC LIMIT 14;

\echo 'Timing by local hour: how often a slot sent, and how those nudges were answered'
SELECT floor(c.value_num)::int AS local_hour, d.mode,
       count(*) FILTER (WHERE d.action = 'send') AS sent,
       count(*) FILTER (WHERE d.action = 'wait') AS waited,
       round(avg(d.reward) FILTER (WHERE d.action = 'send' AND d.reward IS NOT NULL)::numeric, 2) AS avg_reward
FROM bandit_decisions d JOIN bandit_context c ON c.decision_id = d.id AND c.name = 'local_hour'
WHERE d.model = 'timing'
GROUP BY 1, 2 ORDER BY 2, 1;

\echo 'Choice by category and weather: is rain an issue for some categories?'
SELECT COALESCE(cat.value_text, '(none)') AS category,
       CASE WHEN rain.value_num >= 0.5 THEN 'rain likely' WHEN rain.value_num IS NULL THEN 'unknown' ELSE 'dry' END
           AS weather,
       count(*) AS picks,
       round(avg(d.reward)::numeric, 2) AS avg_reward
FROM bandit_decisions d
LEFT JOIN bandit_context cat ON cat.decision_id = d.id AND cat.name = 'category'
LEFT JOIN bandit_context rain ON rain.decision_id = d.id AND rain.name = 'precip_prob_3h'
WHERE d.model = 'choice' AND d.reward IS NOT NULL
GROUP BY 1, 2 ORDER BY 1, 2;

\echo 'Models: how much each has learned'
SELECT model, n_updates, forgotten_through, updated_at FROM bandit_models ORDER BY model;

\echo 'Exploration: average probability of the action taken (near 1 = settled, lower = exploring)'
SELECT date_trunc('week', made_at)::date AS week, model, mode, round(avg(propensity)::numeric, 2) AS avg_propensity
FROM bandit_decisions WHERE propensity IS NOT NULL
GROUP BY 1, 2, 3 ORDER BY 1 DESC, 2, 3;
