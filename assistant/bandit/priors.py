"""Cold-start priors: today's rules written down as beliefs (docs/bandit.md, "Cold start").

The mean says what the rules would do; the precision says how strongly, in
observations' worth. Rule features are held more firmly than the rest, so
on day one the models behave like the rule engine, and evidence moves them.
Changing anything here changes the prior fingerprint, which rebuilds the
models from the log on the next start.
"""
from __future__ import annotations

import numpy as np

from .features import HOUR_BUCKETS, Encoder

RULE_PRECISION = 25.0     # about a month of contrary evidence to overturn
OTHER_PRECISION = 20.0    # no opinion, but not so loose that noise drowns the rules on day one
OUTDOOR = "outside"       # the category whose rain and daylight leanings come from issue #15

# R4's 13:00-21:00 window, as bucket names: 12-14 through 20-22 lean yes. The buckets are
# 2 hours wide, so the prior's window is 12:00-22:00; the data narrows it if that's wrong.
WINDOW_BUCKETS = {f"hour_{lo:02d}_{hi:02d}" for lo, hi in HOUR_BUCKETS if 12 <= lo < 21}


def _build(encoder: Encoder, means: dict[str, float]) -> tuple[np.ndarray, np.ndarray]:
    names = encoder.names()
    mean = np.zeros(len(names))
    precision = np.full(len(names), OTHER_PRECISION)
    for name, value in means.items():
        if name in names:  # e.g. the outdoor interactions only exist if 'outside' is in the vocabulary
            i = names.index(name)
            mean[i] = value
            precision[i] = RULE_PRECISION
    return mean, precision


def timing(encoder: Encoder) -> tuple[np.ndarray, np.ndarray]:
    means = {name: (0.6 if name in WINDOW_BUCKETS else -0.6)
             for name in encoder.names() if name.startswith("hour_")}
    # R4's 2-hour gap outweighs the window's +0.6. Its 2 a day isn't here: there's no daily limit any more,
    # so how many is too many is only what your answers say.
    means.update(since_nudge_0_45=-1.5, since_nudge_45_120=-1.2, since_nudge_120_240=0.0)
    means.update({f"cat_{OUTDOOR}_x_rain": -0.5, f"cat_{OUTDOOR}_x_short_of_daylight": -0.5})
    return _build(encoder, means)


def choice(encoder: Encoder) -> tuple[np.ndarray, np.ndarray]:
    means = {
        "log_minutes": -0.5,       # the weighted pick favors short tasks
        "getting_ahead": -0.2,     # due-today first, as pick.candidates does
        f"cat_{OUTDOOR}_x_rain": -0.5,
        f"cat_{OUTDOOR}_x_short_of_daylight": -0.5,
    }
    return _build(encoder, means)

