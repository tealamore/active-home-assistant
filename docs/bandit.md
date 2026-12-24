# Learned nudges: the Thompson sampling design

Status: built (#31). It runs in shadow mode by default: the rules decide and
the models learn. `/nudges learned` puts the models in charge and
`/nudges rules` turns them off. This document is the reference for how it works.
It supersedes the hard weather and daylight rules proposed in issue #15.

## Why

Today's suggestion rule (R4 in [`assistant/rules.py`](../assistant/rules.py))
is a set of guesses written down as constants: only between 13:00 and 21:00,
only after 2 hours of silence, at most 2 a day, and pick a task at random
weighted by 60 / minutes. Issue #15 would add more guesses (no outdoor tasks
in rain or after dark). Each guess is reasonable, but none of them is learned
from what actually happens when a nudge arrives.

This design replaces those guesses with two small Bayesian models that learn
from how nudges are answered: Done, Snooze, Dismiss, Pick another, completing
the task soon after, or nothing at all. The current rules become the models'
starting beliefs, so on day one it behaves like today's engine and drifts as
evidence comes in.

## Scope

**Learned:**

- **Timing:** at a given moment, is it worth sending a suggestion at all?
  This replaces R4's 13:00-21:00 window, its 2-hour gap and its 2-a-day limit.
- **Choice:** which task to suggest, for R4 suggestions, `/free` and
  Pick another. This replaces the 60 / minutes weighted pick.

**Stays a hard rule** (a promise to the user, not a guess, so the models can
never explore past it):

| Constraint | Why it stays hard |
| --- | --- |
| Quiet hours | Nothing proactive is sent, ever. The models are not even asked. |
| Rest mode | Only critical deadline nudges get through. |
| Daily cap (`daily_cap`, default 6) | Bounds the worst case of a model that has learned something wrong. |
| Spacing floor, 45 minutes between non-critical nudges | Stops exploration from sending two in a row. Spacing above the floor is learned. |
| Dedup, snooze and dismiss history | Dismiss means "don't bring this up again"; Snooze means "not for an hour". |
| Pickability (`blocked`, `Early: no`, `Gap:`, pinned, due window) | These are the user's own markers on the task. |

**Not in scope, unchanged:** R1 deadlines, R2 overdue digest, R3 morning brief
and R5 stale workflows. They are commitments with fixed times, not
suggestions. Learning the timing of the 24-hour heads-up is a possible later
step once the suggestion models have proved themselves.

## The two decisions

Every 5 minutes the rules loop runs as now. The bandit takes part in two
places.

### 1. Choice: which task

Input: the pickable units from `pick.candidates()` (unchanged, so every
exclusion and marker still applies) and the current context.

For each unit, build a feature vector `x(context, unit)`, draw one sample of
the choice model's weights from its posterior, score every unit with that
same sample, and take the highest. That is Thompson sampling: a unit we are
unsure about sometimes scores high and gets tried, and a unit we know is
rejected rarely does.

Used by R4 suggestions, `/free` and Pick another.

### 2. Timing: send it now or wait

Input: the context plus the unit that the choice model just picked.

The timing model predicts the value of sending this nudge now, on a scale where
not sending is worth 0. Draw a sample of its weights and send when
`sample . x > interruption_cost` (a setting, default 0). So the question is
"would sending this beat silence?", and the threshold is a knob for "fewer,
better nudges" that needs no retraining.

The task is picked first so that the timing decision can see it: "an outdoor
task, and it is dark" is a reason to wait, not only a reason to pick something
else.

`/free` and Pick another skip the timing decision: the user asked.

### Decision slots

The 5-minute loop would give the timing model about 150 chances a day to say
yes, and fresh Thompson samples every 5 minutes add up to far more exploration
than intended. So the timing decision is made at most once per **30-minute
slot** (slot start = UTC time floored to 30 minutes). The first loop run in a
slot that passes the hard constraints decides, logs the decision (send or
wait) with a unique `(slot_start)` key, and later runs in that slot do nothing.
A restart mid-slot can't decide twice, because the insert conflicts.

Deadline and other rule nudges are not slotted and keep their own timing.
When a rule nudge goes out, the slot's timing decision still runs on the next
slot as usual, and the spacing floor keeps the two apart.

## Model choice

### One model per decision, shared across categories

Each decision has one Bayesian linear regression model (linear Thompson
sampling) whose features include the category, rather than one bandit per
category or per task:

- **Data is scarce.** At a few nudges a day, a per-category bandit for
  "outside" would see a handful of outcomes a month. A shared model learns
  "evenings are bad" from every category at once, and only needs category
  data for what is specific to the category.
- **Tasks come and go.** Asana tasks are recreated each time they repeat, so a
  per-task arm would start from nothing every week. Features (category,
  length, due today or ahead) carry over to a new task immediately.
- **Interactions are explicit features** (`category x dark`,
  `category x rain`), so the model can learn that "outside" plus "dark" goes
  badly without that being true of "admin" plus "dark".

### Two models, not one

A single model scoring "value of sending task T now" would have to blame both
the moment and the task for every outcome. The responses carry different
information:

- Pick another means the moment was fine and the task was wrong.
- Snooze means the task was fine and the moment was wrong.
- `/free` is a choice with no timing decision at all.

Splitting timing and choice gives each response to the right model (see
[Rewards](#rewards)), and lets `/free` train choice without skewing timing.
Both models share the same feature code, so this costs little extra.

### The math

For each model, with `d` features (42 with 3 categories, 69 with the full 12):

- Prior: weights `w ~ N(mu0, (sigma^2) A0^-1)`, with `A0` diagonal.
- State: precision `A = A0 + sum(x x^T)` and `b = A0 mu0 + sum(r x)`.
- Posterior mean `mu = A^-1 b`, covariance `(sigma^2) A^-1`.
- Thompson sample: `w~ = mu + v * sigma * L^-T z`, where `A = L L^T`
  (Cholesky), `z ~ N(0, I)`, and `v` is an exploration scale (default 1).
- Update after an outcome `(x, r)`: `A += x x^T`, `b += r x`.

`sigma^2` is fixed (0.25, since rewards are in [-1, 1]) rather than learned,
which keeps it conjugate and simple. Updates are sums, so they are
order-independent: rewards that arrive late or out of order, or are replayed
after a restart, give the same model. That property is what makes restart
safety easy.

Why linear-Gaussian rather than logistic: rewards are graded (Snooze is not
the same as Dismiss), the update is exact and closed-form, and there is no
iterative fitting that could fail to converge or be slow. A logistic model with a Laplace approximation is the upgrade path if the
linear one predicts badly, and the log makes it possible to compare them
offline.

**Dependency:** this adds `numpy` for the Cholesky and the sampling. Writing a
numerically careful Cholesky by hand to avoid a dependency is the kind of
cleverness `CLAUDE.md` warns against. A diagonal-only model needs no numpy
but can't represent correlated features, so it learns interactions badly.

### Forgetting

Habits change with the seasons (darker evenings, summer weekends). The model
forgets slowly toward its prior, not toward nothing:

```
A = A0 + gamma * (A - A0)
b = A0 mu0 + gamma * (b - A0 mu0)
```

applied once a day, with `gamma` set for a half-life of about 60 days
(setting `bandit_half_life_days`). Old evidence fades, uncertainty grows back
a little, and exploration resumes where the world might have changed. It can
never become less certain than the prior.

## Context features

The model sees a feature vector built by one pure function,
`features.encode(raw_context, unit) -> vector`. The raw context is logged (see
[Logging](#decision-log)), so the vector can be rebuilt with a newer encoder.

| Group | Raw value | Encoded as |
| --- | --- | --- |
| Bias | | constant 1 |
| Time of day | local time | one-hot buckets: 00-06 as one, then 2-hour buckets (06-08, ..., 22-24). A linear model can't learn a peak from a single hour number. |
| Day | weekday | weekend flag |
| Fatigue | minutes since last non-critical nudge today | one-hot buckets: under 45, 45-120, 120-240; none if longer or none today |
| Fatigue | non-critical nudges sent today | one-hot buckets: 1, 2, 3 or more; none at 0 |
| Mood | dismisses and ignores in the last 24 hours | count, clipped to 5, scaled to [0, 1] |
| Task | category | one-hot over a fixed vocabulary, plus `other` and `none` |
| Task | estimate in minutes | `log(minutes) / log(240)`, clipped |
| Task | trackable chunk, has subtasks, getting ahead, overdue | flags |
| Weather | precipitation probability, max over the next 3 hours | 0 to 1 |
| Weather | forecast available and fresh (under 3 hours old) | flag (1 = present); when 0, the weather values are 0 |
| Daylight | coordinates configured | flag (1 = present); when 0, the daylight values are 0 |
| Daylight | sun below the horizon | flag |
| Daylight | minutes until sunset | `min(minutes, 240) / 240`, 0 after sunset, 1 in polar day |
| Daylight | short of daylight: dark now, or the task's estimate runs past sunset | flag |
| Interactions | category x rain, category x short of daylight | products of the above |

Choice uses all groups. Timing uses all groups too, since it sees the chosen
unit. Choice also gets a `rerolled` flag for picks made by Pick another.

**Category vocabulary.** Categories are text typed in Asana, so they can't be
allowed to grow the model without limit. The vocabulary is the categories
seen at least 3 times, capped at 12, frozen per encoder version. Anything
else maps to `other`. A new category becomes its own feature only with a new
encoder version, which rebuilds the model from the log (see
[Adding features later](#adding-features-later)).

**Weather.** From Open-Meteo, exactly as issue #15 designed it: free, no API
key, `LATITUDE`/`LONGITUDE` in `.env` (2 decimals), fetched at most hourly by
a `weather` loop into a `weather_forecast` table, never called inline by the
rules. A stale or missing forecast sets the `forecast_fresh` flag to 0 rather
than blocking anything. Without coordinates, the feature is off and the flag
is always 0.

**Daylight** is computed locally with the standard NOAA sunrise equation (a
short pure function), from the same coordinates. It needs no network, so it is
deterministic and easy to test around DST and the solstices.

**Later features** slot in the same way: sensors from issue #27 ("home",
"basket full") become features with a fresh-data flag, like weather.

### Adding features later

Adding context never throws the model away. A new feature starts at its
prior, uncertain, so Thompson sampling explores it, and every existing
weight keeps its evidence. Two things make that work:

- **The log keeps the raw context, not the vector.** A new encoder version
  re-reads every logged decision on rebuild. Anything computable from what
  was logged (a new interaction, different hour buckets, a category that
  used to be `other` getting its own feature) is backfilled with real history
  and starts partly learned.
- **Missing data encodes to 0.** Availability flags read "data present = 1",
  never "missing = 1", and a value that is absent or malformed contributes 0.
  For truly new data, such as a sensor, old decisions have no value, so the
  new feature is 0 in all of them. In the update that leaves its row and
  column of `A` at the prior and its entry of `b` at the prior's, which is
  exactly padding the posterior with the prior for the new dimension: no
  evidence, full uncertainty. Rebuilding from the log and padding the cached
  matrix give the same model.

The encoder's tests enforce the second rule: an empty context encodes to the
bias alone, and dropping any single raw field never turns a feature on.

Weights of existing features can still move after a feature is added, when
the new one explains something the old ones were standing in for (for
example, the "evening" hour buckets losing some blame once "dark" exists).
That is the model getting more accurate, not losing what it learned.

The encoder fingerprint (version plus feature names, so it includes the
vocabulary) is stored with the cached model, and any mismatch triggers the
rebuild.

## Rewards

One outcome per sent nudge, final at the first of: a button press, the task
being completed, or the end of the reward window.

| Outcome | Timing reward | Choice reward |
| --- | --- | --- |
| Done button, or the task (or one of its subtasks) completed within the window | +1.0 | +1.0 |
| Pick another | +0.5 (the moment was fine) | -0.5 for the rejected task |
| Snooze | -0.25 (wrong moment) | +0.25 (right task) |
| Dismiss | -1.0 | -1.0 |
| Ignored: no button and no completion within the window | -0.25 | no update |
| Task deleted or excluded before the window ended | no update | no update |

Notes:

- **Ignored** is only weakly negative for timing, and no signal for choice:
  the user may simply not have looked at the phone, which says something
  about the moment and nothing about the task.
- **Completion** is detected from `tasks.completed_at`, which sync fills with
  Asana's own completion time, and from `/today` completions. A task done
  before the nudge doesn't count.
- **Window:** 3 hours (setting `bandit_reward_window`). Resolution runs at the
  window's end plus 15 minutes, so a completion that happened inside the
  window but reached us on a later 10-minute sync still counts.
- **Snoozed nudges** that come back after an hour are not new decisions. The
  outcome of the original stands.
- **`/free`** picks are scored with the choice column only.
- **Known bias:** a task that would have been done anyway (it is due today)
  earns credit for the nudge. It inflates both models' view of due-today
  tasks a little. The `overdue` and `getting ahead` features absorb part of
  it, and the log makes it measurable.

These numbers are starting values and live in one table in the code.
Changing them later only needs a model rebuild from the log.

## Cold start: priors from today's rules

The prior mean `mu0` writes the current rules down as beliefs, and the prior
precision says how strongly. Rule features have a prior worth 25
observations and the rest 20 (`priors.py`), firm enough that sampling noise
doesn't drown the rules on day one, and loose enough that a few weeks of
contrary evidence moves them.

**Timing:**

| Feature | Prior mean | Encodes |
| --- | --- | --- |
| Hour buckets 12-14 through 20-22 | +0.6 | R4's 13:00-21:00 window (12:00-22:00 at bucket resolution) |
| Other hour buckets | -0.6 | outside the window |
| Since last nudge: under 45 min, 45-120 min | -1.5, -1.2 | R4's 2-hour gap |
| Nudges today: 2, 3 or more | -1.2, -1.5 | R4's max 2 a day |
| category x rain, category x dark, for `outside` | -0.5 | issue #15's rules, as a lean rather than a ban |

**Choice:**

| Feature | Prior mean | Encodes |
| --- | --- | --- |
| Estimate in minutes | negative, matching 60 / minutes | the weighted pick favors short tasks |
| Getting ahead | -0.2 | due-today tasks first, as `pick.candidates` does |
| category x rain, category x dark, for `outside` | -0.5 | issue #15 |
| Everything else | 0 | no opinion |

A unit test (`tests/test_bandit_shadow.py`) checks that the prior alone
reproduces R4: with no data, timing says yes in over 90% of draws inside the
window, just past the 2-hour gap, and no in over 90% outside the window,
inside the gap, or after 2 nudges today. Choice favors short tasks and leans
away from outdoor tasks in rain.

## Persistence and restart safety

The decision log is the source of truth. The model's matrices are a cache
that can always be rebuilt from it.

Three tables, in [`006_bandit.sql`](../assistant/migrations/006_bandit.sql)
(`005_weather.sql` holds the forecast). The code is in
[`assistant/bandit/store.py`](../assistant/bandit/store.py).

- `bandit_decisions`: one row per decision, a timing decision for a slot (at
  most one per slot, by a unique index) or a choice. It records the action,
  propensity, sampled and mean scores, and once resolved, the outcome, the
  reward the update used, and when.
- `bandit_context`: the raw context of each decision, one row per value. An
  absent name means unknown; a row with both values null is an explicit
  None (the encoder treats them differently, for example polar day).
- `bandit_models`: the cached matrices per model, with the encoder
  fingerprint they were built with and the last day forgetting was applied.

Rebuilds re-derive rewards from the stored outcome with the current reward
table, so changing a reward only needs a rebuild.

The matrices are stored as opaque `bytea` on purpose: they are a cache, not
data anyone queries, and the normalized record is the decision log.

How each failure is handled:

- **Rewards survive restarts.** Sending a nudge schedules a `bandit_reward`
  event in `scheduled_events` at the window's end plus 15 minutes. The
  scheduler already runs overdue events after a restart.
- **No double counting.** Resolving a decision and updating the model happen in
  one transaction: lock the `bandit_models` row (`SELECT ... FOR UPDATE`),
  update the decision `WHERE resolved_at IS NULL`, and apply the update only if
  that changed a row. A button press and the window event racing each other,
  or the scheduler delivering an event twice, resolve once.
- **No double deciding.** The unique slot index (above).
- **A crash between send and log** can't happen: the decision row, the
  `suggestions` row and the reward event are written in the transaction that
  already wraps the Telegram send in `rules.send`. If Telegram fails, all of
  it rolls back, as today.
- **Encoder changes.** On startup, if `bandit_models.encoder_fingerprint`
  differs from the code's (a new version or a new vocabulary), rebuild: start from the prior, re-encode every resolved
  decision from `bandit_context`, re-apply the updates and the forgetting by
  day. At a few thousand decisions a year this takes well under a second.
- **A corrupt or non-positive-definite matrix** (Cholesky fails): rebuild from
  the log once; if that fails too, fall back to the rule engine and report it
  through `ErrorReporter`.
- **Forgetting** is applied lazily at the first use each day, using
  `forgotten_through`, so downtime doesn't skip or double it.

## Decision log

Every decision is logged, including timing "wait" decisions (about 30 a day),
which have no reward but show when the model held back. Together with
`suggestions` this answers, in SQL:

- how often each slot hour sends, and how those nudges are answered;
- which categories get rerolled or dismissed, in which weather;
- how the share of nudges that lead to completion moves week by week;
- what the rules would have done (shadow mode, below) against what the model did.

**Propensity.** For each decision, estimate the probability that Thompson
sampling picks the action it picked, by drawing 200 extra samples and
counting. That makes off-policy evaluation possible later (comparing a new
model or new rewards against the log) without running them live. It costs
a few milliseconds per decision.

**Privacy.** The log stores `task_id`, the category, and numbers. No task
names, no coordinates (weather is stored as derived values like "precipitation
probability"). Nothing in it leaves the database, and it is covered by the
existing backups.

**Options.** `bandit_options` lists every unit a decision could have picked and how
likely each was. The raw context also has `minutes_since_crossed_off` and
`self_running`, which the encoder doesn't read yet: they're logged now so that
adding them later starts with real history.

**What a nudge adds.** The `nudge_log` view puts each decision to nudge or wait next to
how much got crossed off in the 45 minutes after it.

## The shared decide step

[`assistant/decide.py`](../assistant/decide.py) answers one question for the app's
nudges: given these tasks and this moment, nudge or wait, which task, and how likely
was that choice? The rules or the models answer it, and the caller can't tell which.
The rules do something else on purpose about 1 time in 10 (`explore_percent`), so the
log has something to compare them with.

## Exploration safety

The hard constraints above bound what exploration can do: at worst it sends
up to `daily_cap` reasonable nudges at moments the user wouldn't have chosen,
never during quiet hours or rest, never two within 45 minutes, and never a
dismissed task. Beyond that:

- **Scores are clipped** to [-2, 2] before comparing, so one odd feature value
  can't dominate.
- **Feature values are clipped** in the encoder. All inputs are numbers we
  compute or categories mapped through the frozen vocabulary, so text from
  Asana can't create features or reach the model as anything but a vocabulary
  lookup.
- **Exploration scale `v`** and **`interruption_cost`** are settings, so too
  many or too few nudges can be fixed without code.
- **Kill switch:** `/nudges rules | shadow | learned` sets `nudge_engine` to
  `rules`, `shadow` (the default) or `bandit`. `rules` is the old behavior
  exactly and logs nothing. The rules code stays in place until the bandit has
  run for a while.
- **Knobs** in the settings table: `interruption_cost` (default 0, clamped to
  [-1, 1]; higher means fewer, surer nudges) and `exploration_scale`
  (default 1, clamped to [0.1, 3]).
- **Any exception** in the bandit path is reported and falls back to the rule
  engine for that run. A model bug can cost a suggestion, never a deadline.

## Evaluation

**Before it goes live (tests):**

- Unit tests for the encoder (boundaries: midnight, DST change days,
  sunset in December and June, missing forecast, unknown category, a 0- or
  10000-minute estimate) and the model (update order doesn't matter, rebuild
  equals incremental, forgetting never drops below the prior, Cholesky failure
  falls back).
- **Simulated users**, seeded and deterministic: a fake user who never answers
  after 21:00, one who always rerolls outdoor tasks in the rain, one whose
  habits flip halfway through. Each test asserts that the model's behavior
  moves the right way within a set number of decisions (for example, after
  60 simulated days, fewer than 10% of nudges to the night-averse user go
  out after 21:00). These are the tests that can fail when the learning is
  wrong.
- Integration test of the user-visible flow: real Postgres, the real loop,
  Telegram stubbed. A nudge goes out, Pick another is pressed, the next pick
  is logged with `rerolled`, the window event resolves the first decision,
  and a restart in between doesn't double count.

**After it goes live (from the log):**

- Primary: tasks completed per week, and the share of nudges followed by a
  completion within the window.
- Guard rails: dismisses per week, nudges per day, and the share of slots
  where the model sent.
- The shadow-phase rule baseline for the same metrics.
- `/status` gets one line, for example `Nudge engine: learned (live), 412 outcomes learned`.
- `scripts/bandit_report.sql` prints the tables above from the log:
  `docker compose exec -T db psql -U assistant assistant < scripts/bandit_report.sql`.

## Migration from the rule engine

1. **Shadow** (the default). The rules decide everything, as before. The
   models log each suggestion the rules send (`mode = 'shadow'`, with the
   weighted pick's probability as the propensity) and learn from its outcome.
   The rules' choices aren't the models', so shadow learning is approximate,
   but it builds the log and checks the plumbing with no visible change.
2. **Live** (`/nudges learned`). The choice model picks for R4, `/free` and
   Pick another, from the same pool the rules use. The timing model replaces
   R4's window, 2-hour gap and 2-a-day limit, deciding once per 30-minute
   slot inside the hard limits. A 'wait' is logged at once. A 'send' is logged
   with the suggestion, so a failed Telegram send leaves the slot undecided
   and it is retried. Choice and timing go live together, with one switch,
   rather than in two stages.
3. **Clean up.** Once it has run well for a few weeks, remove the R4 constants
   and the weighted pick, and keep `rules` mode only as the fallback path.

Each step is a settings change, and each can be reverted the same way.

## Implementation

Built in PRs 32 to 36 for #31:

| Part | Where |
| --- | --- |
| Feature encoder | `assistant/bandit/features.py` |
| Sunrise and sunset | `assistant/bandit/sun.py` |
| Linear Thompson sampling | `assistant/bandit/model.py` |
| Weather | `assistant/weather.py`, `005_weather.sql` |
| Decision log, rewards, persistence | `assistant/bandit/store.py`, `006_bandit.sql` |
| Priors | `assistant/bandit/priors.py` |
| Raw context | `assistant/bandit/context.py` |
| Shadow and live engine | `assistant/bandit/shadow.py`, hooks in `assistant/rules.py` |
| Switch | `/nudges` (`assistant/commands/nudges.py`) |
| Report | `scripts/bandit_report.sql` |

## Open questions

- Is the 3-hour reward window right? A longer window catches more delayed
  completions but credits nudges for things that would have happened anyway.
- Should Snooze count as slightly positive for timing instead (you engaged),
  rather than slightly negative?
- Should the timing model eventually also learn the 24-hour deadline
  heads-up (R1 normal), or should deadlines stay fixed forever?
- Is `/status` enough visibility, or is a short "why this one?" on a nudge
  worth it?
