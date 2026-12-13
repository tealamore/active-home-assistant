"""Turn a decision's raw context into the feature vector the models see.

The raw context (a flat mapping of names to numbers, booleans, text or None) is
what gets logged. The vector is always rebuilt from it by `Encoder.encode`, so
a newer encoder can re-read old decisions (docs/bandit.md, "Adding features
later").

The rule that makes adding features safe: **a feature is 0 when its data is
missing.** Flags say "data present = 1", never "missing = 1". Old decisions
then contribute nothing to a feature they never had, which is exactly the
prior: the model keeps everything it learned and the new feature starts
uncertain.

Everything here is pure and does no I/O.
"""
from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping
from dataclasses import dataclass

# Bump when the meaning of any feature changes. The vocabulary is part of the
# fingerprint too, so a new category also triggers a rebuild from the log.
ENCODER_VERSION = 2   # 2: fatigue as buckets, so the prior can express R4's gap and limit

# Local-time buckets: night as one, then 2-hour buckets. A linear model can't
# learn a peak in the afternoon from a single hour number.
HOUR_BUCKETS = ((0, 6), (6, 8), (8, 10), (10, 12), (12, 14), (14, 16), (16, 18), (18, 20), (20, 22), (22, 24))
MAX_MINUTES = 240           # task estimates above this all look "long"
SUNSET_HORIZON = 240        # minutes; more daylight than this all looks "plenty"
# Fatigue buckets. Like the hours, buckets let a linear model learn steps ("not within
# 2 hours", "not a third today") that a single smooth number can't.
SINCE_BUCKETS = ((0, 45), (45, 120), (120, 240))   # minutes since the last nudge; none if longer
TODAY_BUCKETS = ((1, 1), (2, 2), (3, None))        # nudges sent today; 0 lights none
MAX_RECENT_NEGATIVE = 5
CATEGORY_MAX_LEN = 64
VOCAB_MIN_COUNT = 3
VOCAB_MAX_SIZE = 12
OTHER = "other"
NONE = "none"

# The raw context's fields and their kinds. Unknown keys are ignored; missing
# or malformed values count as missing.
RAW_FIELDS = {
    "local_hour": "number",           # 0 <= h < 24, with minutes as a fraction
    "weekday": "number",              # Monday = 0
    "minutes_since_nudge": "number",  # since the last non-critical nudge; None if none today
    "nudges_today": "number",
    "daily_cap": "number",
    "recent_negative": "number",      # dismisses and ignores in the last 24 hours
    "category": "text",               # None for a task without one; leave out for no task
    "minutes": "number",              # the unit's estimate
    "trackable": "flag",
    "has_subtasks": "flag",
    "getting_ahead": "flag",
    "overdue": "flag",
    "rerolled": "flag",
    "forecast_fresh": "flag",
    "precip_prob_3h": "number",       # 0..1, max over the next 3 hours
    "daylight_known": "flag",         # coordinates are configured
    "dark": "flag",
    "minutes_to_sunset": "number",    # None in polar day (or after sunset); leave out if unknown
}


def normalize_category(value) -> str | None:
    """Casefolded, single-spaced and bounded, or None if empty or not text."""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split()).casefold()[:CATEGORY_MAX_LEN]
    return text or None


def build_vocabulary(counts: Mapping[str, int], min_count: int = VOCAB_MIN_COUNT,
                     max_size: int = VOCAB_MAX_SIZE) -> tuple[str, ...]:
    """The categories that get their own features: seen at least `min_count`
    times, the `max_size` most common, ties broken by name so it's stable."""
    merged: dict[str, int] = {}
    for raw, n in counts.items():
        name = normalize_category(raw)
        if name is None or name in (OTHER, NONE) or not isinstance(n, int) or n <= 0:
            continue
        merged[name] = merged.get(name, 0) + n
    eligible = [(name, n) for name, n in merged.items() if n >= min_count]
    eligible.sort(key=lambda item: (-item[1], item[0]))
    return tuple(name for name, _ in eligible[:max(0, max_size)])


def _number(raw: Mapping, name: str) -> float | None:
    value = raw.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _flag(raw: Mapping, name: str) -> float:
    return 1.0 if raw.get(name) is True or raw.get(name) == 1 else 0.0


def _clip(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return min(high, max(low, value))


@dataclass(frozen=True)
class Encoder:
    """Feature names and encoding for one encoder version and vocabulary."""
    vocabulary: tuple[str, ...] = ()
    version: int = ENCODER_VERSION

    def __post_init__(self):
        cleaned = tuple(normalize_category(c) for c in self.vocabulary)
        if any(c is None or c in (OTHER, NONE) for c in cleaned) or len(set(cleaned)) != len(cleaned):
            raise ValueError("vocabulary must be distinct non-empty categories, without 'other' or 'none'")
        object.__setattr__(self, "vocabulary", cleaned)

    @property
    def categories(self) -> tuple[str, ...]:
        return self.vocabulary + (OTHER, NONE)

    def names(self) -> list[str]:
        names = ["bias"]
        names += [f"hour_{lo:02d}_{hi:02d}" for lo, hi in HOUR_BUCKETS]
        names += ["weekend"]
        names += [f"since_nudge_{lo}_{hi}" for lo, hi in SINCE_BUCKETS]
        names += [f"nudges_today_{lo}" + ("_plus" if hi is None else "") for lo, hi in TODAY_BUCKETS]
        names += ["recent_negative"]
        names += [f"cat_{c}" for c in self.categories]
        names += ["log_minutes", "trackable", "has_subtasks", "getting_ahead", "overdue", "rerolled"]
        names += ["forecast_fresh", "rain", "daylight_known", "dark", "until_sunset", "short_of_daylight"]
        names += [f"cat_{c}_x_rain" for c in self.categories]
        names += [f"cat_{c}_x_short_of_daylight" for c in self.categories]
        return names

    @property
    def dim(self) -> int:
        return len(self.names())

    def fingerprint(self) -> str:
        """Changes whenever the features change, so a cached model knows to rebuild."""
        text = f"{self.version}|" + "|".join(self.names())
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    def category_of(self, raw: Mapping) -> str | None:
        """The task's category bucket, or None when the context has no task category at all."""
        if "category" not in raw:
            return None
        name = normalize_category(raw["category"])
        if name is None:
            return NONE
        return name if name in self.vocabulary else OTHER

    def encode(self, raw: Mapping) -> list[float]:
        x: list[float] = [1.0]

        hour = _number(raw, "local_hour")
        in_range = hour is not None and 0 <= hour < 24
        x += [1.0 if in_range and lo <= hour < hi else 0.0 for lo, hi in HOUR_BUCKETS]

        weekday = _number(raw, "weekday")
        x.append(1.0 if weekday in (5.0, 6.0) else 0.0)

        # Fatigue. A negative "since" (clock skew) counts as just now.
        since = _number(raw, "minutes_since_nudge")
        if since is not None:
            since = max(since, 0.0)
        x += [1.0 if since is not None and lo <= since < hi else 0.0 for lo, hi in SINCE_BUCKETS]
        sent = _number(raw, "nudges_today")
        x += [1.0 if sent is not None and sent >= lo and (hi is None or sent <= hi) else 0.0
              for lo, hi in TODAY_BUCKETS]
        negative = _number(raw, "recent_negative")
        x.append(0.0 if negative is None else _clip(negative / MAX_RECENT_NEGATIVE))

        category = self.category_of(raw)
        one_hot = [1.0 if c == category else 0.0 for c in self.categories]
        x += one_hot

        minutes = _number(raw, "minutes")
        x.append(0.0 if minutes is None or minutes <= 1 else _clip(math.log(minutes) / math.log(MAX_MINUTES)))
        x += [_flag(raw, f) for f in ("trackable", "has_subtasks", "getting_ahead", "overdue", "rerolled")]

        # Weather counts only when the forecast is fresh; otherwise it's absent (0), not "dry".
        fresh = _flag(raw, "forecast_fresh")
        precip = _number(raw, "precip_prob_3h")
        rain = _clip(precip) if fresh and precip is not None else 0.0
        if precip is None:
            fresh = 0.0
        x += [fresh, rain]

        known = _flag(raw, "daylight_known")
        dark = known * _flag(raw, "dark")
        to_sunset = _number(raw, "minutes_to_sunset")
        if not known or dark:
            until_sunset = 0.0
        elif to_sunset is None:
            # An explicit None means the sun doesn't set today (polar day); an absent key means unknown.
            until_sunset = 1.0 if "minutes_to_sunset" in raw and raw["minutes_to_sunset"] is None else 0.0
        else:
            until_sunset = _clip(to_sunset / SUNSET_HORIZON)
        # Dark now, or the task would run past sunset.
        overruns = (known and not dark and to_sunset is not None and minutes is not None
                    and minutes > max(to_sunset, 0.0))
        short_of_daylight = 1.0 if dark or overruns else 0.0
        x += [known, dark, until_sunset, short_of_daylight]

        x += [h * rain for h in one_hot]
        x += [h * short_of_daylight for h in one_hot]
        return x
