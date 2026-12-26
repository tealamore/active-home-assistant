"""The feature encoder: boundaries, hostile input, and the rule that missing
data encodes to 0 (which is what lets features be added without losing the model)."""
import math

import pytest

from assistant.bandit.features import (CATEGORY_MAX_LEN, ENCODER_VERSION, RAW_FIELDS, Encoder,
                                       build_vocabulary, normalize_category)

ENC = Encoder(("outside", "home", "admin"))


def feat(raw, name, enc=ENC):
    return dict(zip(enc.names(), enc.encode(raw)))[name]


def full_raw(**overrides):
    raw = {
        "local_hour": 15.5, "weekday": 5, "minutes_since_nudge": 90, "nudges_today": 2,
        "recent_negative": 1, "category": "Outside", "minutes": 30, "trackable": False, "has_subtasks": True,
        "getting_ahead": False, "overdue": True, "rerolled": False, "forecast_fresh": True,
        "precip_prob_3h": 0.7, "daylight_known": True, "dark": False, "minutes_to_sunset": 120,
    }
    raw.update(overrides)
    return raw


# ---------- shape and identity ----------

@pytest.mark.parametrize("vocab", [(), ("a",), tuple(f"c{i}" for i in range(12))])
def test_names_and_vector_always_agree(vocab):
    enc = Encoder(vocab)
    names = enc.names()
    assert len(names) == len(set(names)) == enc.dim
    assert len(enc.encode(full_raw())) == enc.dim
    assert len(enc.encode({})) == enc.dim


def test_dimension_stays_small_with_a_full_vocabulary():
    assert Encoder(tuple(f"c{i}" for i in range(12))).dim <= 80


def test_fingerprint_changes_with_vocabulary_and_version_only():
    assert ENC.fingerprint() == Encoder(("outside", "home", "admin")).fingerprint()
    assert ENC.fingerprint() != Encoder(("outside", "home")).fingerprint()
    assert ENC.fingerprint() != Encoder(("outside", "home", "admin"), version=ENCODER_VERSION + 1).fingerprint()


def test_every_value_is_finite_and_bounded():
    hostile = {name: v for name, v in zip(RAW_FIELDS, [1e308, -1e308, math.inf, -math.inf, math.nan] * 4)}
    for raw in (full_raw(), hostile, {k: "x" * 10_000 for k in RAW_FIELDS}, {k: [1] for k in RAW_FIELDS}):
        for value in ENC.encode(raw):
            assert math.isfinite(value) and 0.0 <= value <= 1.0


# ---------- the missing-data rule ----------

def test_a_decision_logged_with_the_old_daily_limit_reads_the_same():
    """It was logged but never a feature, so taking it away changes no vector, and no model has to be rebuilt."""
    assert "daily_cap" not in RAW_FIELDS and not any("cap" in name for name in ENC.names())
    assert ENC.encode(full_raw(daily_cap=6)) == ENC.encode(full_raw())


def test_empty_context_is_bias_only():
    """Absent data must encode to 0, so old decisions say nothing about a feature
    added later and its posterior stays at the prior. The bias is the only exception."""
    x = ENC.encode({})
    assert x[0] == 1.0
    assert x[1:] == [0.0] * (ENC.dim - 1)


@pytest.mark.parametrize("field", list(RAW_FIELDS))
def test_dropping_a_field_never_turns_a_feature_on(field):
    raw = full_raw()
    with_it = ENC.encode(raw)
    del raw[field]
    without = ENC.encode(raw)
    for name, a, b in zip(ENC.names(), with_it, without):
        assert b <= a or a == 0 and b == 0, f"dropping {field} raised {name}"


def test_a_task_without_category_differs_from_no_task():
    assert feat({"category": None}, "cat_none") == 1.0
    assert feat({}, "cat_none") == 0.0


def test_new_vocabulary_backfills_from_logged_raw_category():
    # A category that used to be 'other' gets its own feature in a newer encoder,
    # and the same logged raw context lights it up.
    old, new = Encoder(("home",)), Encoder(("home", "garden"))
    raw = full_raw(category="Garden")
    assert feat(raw, "cat_other", old) == 1.0
    assert feat(raw, "cat_garden", new) == 1.0 and feat(raw, "cat_other", new) == 0.0


# ---------- time ----------

@pytest.mark.parametrize("hour,bucket", [
    (0.0, "hour_00_06"), (5.999, "hour_00_06"), (6.0, "hour_06_08"), (12.0, "hour_12_14"),
    (13.99, "hour_12_14"), (23.999, "hour_22_24"),
])
def test_hour_buckets_boundaries(hour, bucket):
    x = dict(zip(ENC.names(), ENC.encode({"local_hour": hour})))
    on = [n for n, v in x.items() if n.startswith("hour_") and v]
    assert on == [bucket]


@pytest.mark.parametrize("hour", [24, 24.5, -0.01, math.nan, math.inf, "12", True, None])
def test_out_of_range_or_malformed_hours_light_no_bucket(hour):
    x = dict(zip(ENC.names(), ENC.encode({"local_hour": hour})))
    assert not any(v for n, v in x.items() if n.startswith("hour_"))


@pytest.mark.parametrize("weekday,weekend", [(0, 0), (4, 0), (5, 1), (6, 1), (7, 0), (-1, 0), (None, 0), (5.5, 0)])
def test_weekend(weekday, weekend):
    assert feat({"weekday": weekday}, "weekend") == weekend


# ---------- fatigue ----------

def lit(raw, prefix):
    return [n for n, v in zip(ENC.names(), ENC.encode(raw)) if n.startswith(prefix) and v]


@pytest.mark.parametrize("minutes,bucket", [
    (0, ["since_nudge_0_45"]), (-30, ["since_nudge_0_45"]), (44.9, ["since_nudge_0_45"]),
    (45, ["since_nudge_45_120"]), (119.9, ["since_nudge_45_120"]), (120, ["since_nudge_120_240"]),
    (240, []), (10**9, []), (None, []), (math.nan, []), ("5", []),
])
def test_since_nudge_buckets(minutes, bucket):
    assert lit({"minutes_since_nudge": minutes}, "since_nudge_") == bucket


@pytest.mark.parametrize("sent,bucket", [
    (0, []), (1, ["nudges_today_1"]), (2, ["nudges_today_2"]), (3, ["nudges_today_3_plus"]),
    (50, ["nudges_today_3_plus"]), (1.5, []), (-1, []), (None, []),
])
def test_nudges_today_buckets(sent, bucket):
    assert lit({"nudges_today": sent}, "nudges_today_") == bucket


def test_recent_negative_is_clipped():
    assert feat({"recent_negative": 50}, "recent_negative") == 1.0
    assert feat({"recent_negative": -3}, "recent_negative") == 0.0


# ---------- task ----------

@pytest.mark.parametrize("raw_category,bucket", [
    ("Outside", "cat_outside"), ("  outside  ", "cat_outside"), ("OUTSIDE", "cat_outside"),
    ("garden", "cat_other"), ("other", "cat_other"), ("None", "cat_other"),
    ("", "cat_none"), ("   ", "cat_none"), (None, "cat_none"), (42, "cat_none"), (["outside"], "cat_none"),
    ("x" * 100_000, "cat_other"),
])
def test_category_lookup_is_bounded_to_the_vocabulary(raw_category, bucket):
    x = dict(zip(ENC.names(), ENC.encode({"category": raw_category})))
    on = [n for n, v in x.items() if n.startswith("cat_") and "_x_" not in n and v]
    assert on == [bucket]


@pytest.mark.parametrize("minutes,expected", [
    (None, 0.0), (0, 0.0), (1, 0.0), (-5, 0.0), (240, 1.0), (10_000, 1.0), (30, math.log(30) / math.log(240)),
])
def test_log_minutes(minutes, expected):
    assert feat({"minutes": minutes}, "log_minutes") == pytest.approx(expected)


@pytest.mark.parametrize("value,expected", [(True, 1.0), (1, 1.0), (False, 0.0), (0, 0.0), ("yes", 0.0), (2, 0.0)])
def test_flags_need_a_real_true(value, expected):
    assert feat({"overdue": value}, "overdue") == expected


# ---------- weather ----------

def test_rain_counts_only_with_a_fresh_forecast():
    assert feat({"forecast_fresh": True, "precip_prob_3h": 0.7}, "rain") == pytest.approx(0.7)
    assert feat({"forecast_fresh": False, "precip_prob_3h": 0.7}, "rain") == 0.0
    # Stale forecast is "unknown", not "dry": both rain and fresh are 0.
    assert feat({"forecast_fresh": True}, "forecast_fresh") == 0.0
    assert feat({"forecast_fresh": True, "precip_prob_3h": math.nan}, "forecast_fresh") == 0.0


@pytest.mark.parametrize("precip,expected", [(5, 1.0), (-1, 0.0), (0, 0.0), (1, 1.0)])
def test_rain_is_clipped(precip, expected):
    assert feat({"forecast_fresh": True, "precip_prob_3h": precip}, "rain") == expected


# ---------- daylight ----------

def test_daylight_needs_known_coordinates():
    raw = {"daylight_known": False, "dark": True, "minutes_to_sunset": 30, "minutes": 60}
    assert feat(raw, "dark") == 0.0
    assert feat(raw, "short_of_daylight") == 0.0
    assert feat(raw, "until_sunset") == 0.0


def test_task_that_would_run_past_sunset_is_short_of_daylight():
    raw = {"daylight_known": True, "dark": False, "minutes_to_sunset": 30}
    assert feat({**raw, "minutes": 60}, "short_of_daylight") == 1.0
    assert feat({**raw, "minutes": 20}, "short_of_daylight") == 0.0
    assert feat({**raw, "minutes": 30}, "short_of_daylight") == 0.0  # just fits
    assert feat(raw, "short_of_daylight") == 0.0  # no estimate: can't tell


def test_dark_is_short_of_daylight_and_has_no_time_left():
    raw = {"daylight_known": True, "dark": True, "minutes_to_sunset": 500}
    assert feat(raw, "short_of_daylight") == 1.0
    assert feat(raw, "until_sunset") == 0.0


def test_polar_day_has_plenty_of_daylight():
    raw = {"daylight_known": True, "dark": False, "minutes_to_sunset": None, "minutes": 600}
    assert feat(raw, "until_sunset") == 1.0
    assert feat(raw, "short_of_daylight") == 0.0


def test_until_sunset_scale():
    raw = {"daylight_known": True, "dark": False}
    assert feat({**raw, "minutes_to_sunset": 120}, "until_sunset") == pytest.approx(0.5)
    assert feat({**raw, "minutes_to_sunset": 9999}, "until_sunset") == 1.0
    assert feat({**raw, "minutes_to_sunset": -5}, "until_sunset") == 0.0


# ---------- interactions ----------

def test_interactions_only_for_the_task_category():
    x = dict(zip(ENC.names(), ENC.encode(full_raw(category="outside", dark=True))))
    assert x["cat_outside_x_rain"] == pytest.approx(0.7)
    assert x["cat_outside_x_short_of_daylight"] == 1.0
    assert all(v == 0 for n, v in x.items() if "_x_" in n and not n.startswith("cat_outside_"))


# ---------- vocabulary ----------

def test_vocabulary_merges_spelling_and_applies_limits():
    counts = {"Home": 2, "home ": 2, "outside": 10, "admin": 3, "rare": 2, "Other": 50, "none": 9, "": 7}
    assert build_vocabulary(counts) == ("outside", "home", "admin")


def test_vocabulary_caps_size_with_stable_ties():
    counts = {f"c{i:02d}": 5 for i in range(20)}
    vocab = build_vocabulary(counts, max_size=12)
    assert vocab == tuple(f"c{i:02d}" for i in range(12))
    assert build_vocabulary(counts, max_size=0) == ()
    assert build_vocabulary(counts, max_size=-1) == ()


def test_vocabulary_ignores_bad_counts_and_bounds_names():
    counts = {"a": "7", "b": -4, "c": True, "d": 3.5, "x" * 500: 9, 42: 9}
    assert build_vocabulary(counts) == ("x" * CATEGORY_MAX_LEN,)


@pytest.mark.parametrize("vocab", [("home", "Home"), ("other",), ("none",), ("",), (None,), (5,)])
def test_encoder_rejects_bad_vocabularies(vocab):
    with pytest.raises(ValueError):
        Encoder(vocab)


def test_normalize_category():
    assert normalize_category("  Back   Yard ") == "back yard"
    assert normalize_category("\t\n") is None
    assert normalize_category(b"home") is None
