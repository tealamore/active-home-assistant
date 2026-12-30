"""Linear Thompson sampling: the math, storage, feature changes, and simulated
users whose preferences the model must learn. Every test is seeded."""
import itertools

import numpy as np
import pytest

from assistant.bandit.features import Encoder
from assistant.bandit.model import SCORE_LIMIT, LinearTS, ModelStateError


def rng(seed=0):
    return np.random.default_rng(seed)


def flat_model(dim=3, mean=0.0, precision=1.0):
    return LinearTS(np.full(dim, mean), np.full(dim, precision))


# ---------- the math ----------

def test_prior_alone_is_the_prior():
    model = LinearTS([0.5, -0.2], [10.0, 2.0])
    assert np.allclose(model.mean(), [0.5, -0.2])
    draws = model.sample(rng(), draws=20_000)
    # Covariance is sigma^2 A0^-1 = 0.25 / [10, 2].
    assert np.allclose(draws.var(axis=0), [0.025, 0.125], rtol=0.05)
    assert np.allclose(draws.mean(axis=0), [0.5, -0.2], atol=0.01)


def test_update_order_does_not_matter():
    data = [(rng(i).random(4), float(rng(i + 100).uniform(-1, 1))) for i in range(12)]
    reference = flat_model(4)
    for x, r in data:
        reference.update(x, r)
    for order in (data[::-1], data[3:] + data[:3], sorted(data, key=lambda d: d[1])):
        model = flat_model(4)
        for x, r in order:
            model.update(x, r)
        assert np.allclose(model.A, reference.A) and np.allclose(model.b, reference.b)
        assert np.allclose(model.mean(), reference.mean())


def test_recovers_true_weights_from_noisy_rewards():
    true_w = np.array([0.4, -0.6, 0.2])
    model = flat_model(3, precision=1.0)
    gen = rng(1)
    for _ in range(3000):
        x = gen.random(3)
        model.update(x, float(np.clip(x @ true_w + gen.normal(0, 0.3), -1, 1)))
    assert np.allclose(model.mean(), true_w, atol=0.05)


def test_uncertainty_shrinks_with_data():
    model = flat_model(2)
    before = model.sample(rng(), draws=2000).std(axis=0)
    for _ in range(200):
        model.update([1.0, 0.0], 0.5)
    after = model.sample(rng(), draws=2000).std(axis=0)
    assert after[0] < before[0] / 5     # learned about feature 0
    assert after[1] == pytest.approx(before[1], rel=0.1)  # nothing about feature 1


def test_seeded_runs_repeat_exactly():
    a, b = flat_model(), flat_model()
    assert np.array_equal(a.sample(rng(7)), b.sample(rng(7)))
    assert a.choose(np.eye(3), rng(7))[0] == b.choose(np.eye(3), rng(7))[0]


# ---------- choosing ----------

def test_learns_the_best_arm():
    true_value = np.array([0.1, 0.6, -0.2, 0.3])
    model = flat_model(4)
    gen = rng(2)
    picks = []
    for _ in range(600):
        i, _, _ = model.choose(np.eye(4), gen)
        model.update(np.eye(4)[i], float(np.clip(true_value[i] + gen.normal(0, 0.3), -1, 1)))
        picks.append(i)
    assert np.mean(np.array(picks[-200:]) == 1) > 0.9
    # It explored the others, but not much.
    assert set(picks) == {0, 1, 2, 3}


def test_ties_are_broken_at_random():
    model = LinearTS([1.0], [1e9])  # effectively certain
    counts = [0, 0]
    gen = rng(3)
    for _ in range(400):
        counts[model.choose([[1.0], [1.0]], gen)[0]] += 1
    assert 150 < counts[0] < 250


def test_scores_are_clipped():
    model = LinearTS([100.0, -100.0], [1e9, 1e9])
    _, sampled, mean = model.choose([[1.0, 0.0], [0.0, 1.0]], rng())
    assert sampled.tolist() == [SCORE_LIMIT, -SCORE_LIMIT]
    assert mean.tolist() == pytest.approx([100.0, -100.0])
    send, score, _ = model.should_send([0.0, 1.0], rng(), threshold=-5.0)
    assert score == -SCORE_LIMIT and send


def test_should_send_respects_threshold():
    model = LinearTS([0.3], [1e9])
    assert model.should_send([1.0], rng(), threshold=0.0)[0]
    assert not model.should_send([1.0], rng(), threshold=0.5)[0]


def test_propensities():
    sure = LinearTS([1.0, 0.0], [1e9, 1e9])
    assert sure.choice_propensity([[1.0, 0.0], [0.0, 1.0]], 0, rng()) == 1.0
    assert sure.choice_propensity([[1.0, 0.0], [0.0, 1.0]], 1, rng()) == 0.0
    # An exact tie splits the win.
    assert sure.choice_propensity([[1.0, 0.0], [1.0, 0.0]], 0, rng()) == pytest.approx(0.5)
    unsure = LinearTS([0.0], [1.0])
    assert 0.4 < unsure.send_propensity([1.0], rng()) < 0.6
    p = unsure.choice_propensity(np.eye(1).repeat(3, axis=0) * [[1.0], [0.5], [0.0]], 2, rng())
    assert 0.0 <= p <= 1.0


def test_propensity_matches_actual_choice_frequency():
    model = LinearTS([0.2, 0.0, -0.1], [3.0, 3.0, 3.0])
    rows = np.eye(3)
    estimated = model.choice_propensity(rows, 0, rng(4), draws=5000)
    gen = rng(5)
    actual = np.mean([model.choose(rows, gen)[0] == 0 for _ in range(5000)])
    assert estimated == pytest.approx(actual, abs=0.03)


# ---------- forgetting ----------

def test_forgetting_fades_evidence_toward_the_prior_never_below():
    model = LinearTS([0.2, -0.1], [5.0, 5.0])
    for _ in range(100):
        model.update([1.0, 1.0], -1.0)
    model.forget(0.5)
    evidence = model.A - np.diag(model.prior_precision)
    assert np.all(np.linalg.eigvalsh(evidence) >= -1e-9)
    model.forget(0.0)
    assert np.allclose(model.A, np.diag([5.0, 5.0]))
    assert np.allclose(model.mean(), [0.2, -0.1])


def test_forget_days_uses_half_life():
    model = flat_model(1)
    model.update([1.0], 1.0)
    model.update([1.0], 1.0)
    model.forget_days(60, half_life_days=60)
    assert model.A[0, 0] == pytest.approx(1.0 + 2.0 * 0.5)
    model.forget_days(0, half_life_days=60)
    assert model.A[0, 0] == pytest.approx(2.0)


@pytest.mark.parametrize("gamma", [-0.1, 1.1, float("nan"), True, "0.5"])
def test_bad_gamma(gamma):
    with pytest.raises(ValueError):
        flat_model().forget(gamma)


@pytest.mark.parametrize("days,half_life", [(-1, 60), (1, 0), (1, -5)])
def test_bad_forget_days(days, half_life):
    with pytest.raises(ValueError):
        flat_model().forget_days(days, half_life)


# ---------- bad input ----------

@pytest.mark.parametrize("x", [[1.0, 2.0], [1.0, 2.0, 3.0, 4.0], [1.0, float("nan"), 0.0], [[1.0, 2.0, 3.0]]])
def test_update_rejects_bad_features(x):
    model = flat_model()
    with pytest.raises(ValueError):
        model.update(x, 0.5)
    assert model.n_updates == 0 and np.allclose(model.A, np.eye(3))


@pytest.mark.parametrize("reward", [1.01, -2, float("nan"), float("inf"), True, "1", None])
def test_update_rejects_bad_rewards(reward):
    model = flat_model()
    with pytest.raises(ValueError):
        model.update([1.0, 0.0, 0.0], reward)
    assert model.n_updates == 0


@pytest.mark.parametrize("rows", [[], [[1.0, 2.0]], [[1.0, 2.0, float("inf")]], [1.0, 2.0, 3.0]])
def test_choose_rejects_bad_rows(rows):
    with pytest.raises(ValueError):
        flat_model().choose(rows, rng())


def test_other_bad_arguments():
    with pytest.raises(ValueError):
        flat_model().sample(rng(), scale=0)
    with pytest.raises(ValueError):
        flat_model().choice_propensity(np.eye(3), 3, rng())
    for mean, precision, noise in (([], [], 0.25), ([0.0], [0.0], 0.25), ([0.0], [1.0], 0.0),
                                   ([0.0, 1.0], [1.0], 0.25), ([float("nan")], [1.0], 0.25)):
        with pytest.raises(ValueError):
            LinearTS(mean, precision, noise)


def test_broken_state_raises_model_state_error():
    model = flat_model(2)
    model.A = np.array([[1.0, 2.0], [2.0, 1.0]])  # symmetric but not positive definite
    model._cache = None
    with pytest.raises(ModelStateError):
        model.sample(rng())


def test_a_result_that_is_not_a_number_is_refused():
    model = flat_model(2)
    model.b = np.array([float("nan"), 0.0])
    model._cache = None
    with pytest.raises(ModelStateError):
        model.sample(rng())


# ---------- storage ----------

def test_storage_round_trip():
    model = flat_model(3)
    model.update([1.0, 0.5, 0.0], 0.7)
    precision, b_vector = model.to_bytes()
    restored = flat_model(3)
    restored.load_bytes(precision, b_vector, model.n_updates)
    assert np.array_equal(restored.A, model.A) and np.array_equal(restored.b, model.b)
    assert restored.n_updates == 1
    assert np.array_equal(restored.sample(rng(9)), model.sample(rng(9)))


def _corrupt(kind):
    model = flat_model(2)
    precision, b_vector = model.to_bytes()
    A = np.eye(2)
    if kind == "short":
        return precision[:-8], b_vector, 0
    if kind == "long_b":
        return precision, b_vector + b"\0" * 8, 0
    if kind == "nan":
        A[0, 0] = np.nan
    if kind == "asymmetric":
        A[0, 1] = 0.5
    if kind == "not_pd":
        A = np.array([[1.0, 2.0], [2.0, 1.0]])
    if kind == "negative_count":
        return precision, b_vector, -1
    if kind == "bool_count":
        return precision, b_vector, True
    return A.astype("<f8").tobytes(), b_vector, 0


@pytest.mark.parametrize("kind", ["short", "long_b", "nan", "asymmetric", "not_pd", "negative_count", "bool_count"])
def test_corrupt_storage_is_refused_and_leaves_the_model_intact(kind):
    model = flat_model(2)
    model.update([1.0, 0.0], 1.0)
    before = (model.A.copy(), model.b.copy(), model.n_updates)
    with pytest.raises(ModelStateError):
        model.load_bytes(*_corrupt(kind))
    assert np.array_equal(model.A, before[0]) and np.array_equal(model.b, before[1])
    assert model.n_updates == before[2]
    model.sample(rng())  # still usable


# ---------- changing features ----------

def test_reindex_keeps_learning_and_starts_new_features_at_prior():
    """Teal's question: adding context must not throw the model away."""
    old_names = ["bias", "evening", "outside"]
    model = LinearTS([0.0, 0.0, 0.0], [2.0, 2.0, 2.0])
    data = [([1.0, 1.0, 0.0], -1.0), ([1.0, 0.0, 1.0], 0.5), ([1.0, 1.0, 1.0], -0.25)] * 20
    for x, r in data:
        model.update(x, r)
    # 'dark' is new and inserted in the middle; 'outside' moves.
    new_names = ["bias", "evening", "dark", "outside"]
    grown = model.reindex(old_names, new_names, [0.0, 0.0, -0.5, 0.0], [2.0, 2.0, 10.0, 2.0])

    # Same as replaying the log with dark = 0 in every old decision.
    replayed = LinearTS([0.0, 0.0, -0.5, 0.0], [2.0, 2.0, 10.0, 2.0])
    for x, r in data:
        replayed.update([x[0], x[1], 0.0, x[2]], r)
    assert np.allclose(grown.A, replayed.A) and np.allclose(grown.b, replayed.b)
    assert grown.n_updates == model.n_updates
    # Old weights kept, new one at its prior.
    assert np.allclose(grown.mean()[[0, 1, 3]], model.mean())
    assert grown.mean()[2] == pytest.approx(-0.5)


def test_reindex_refuses_removed_or_mismatched_features():
    model = flat_model(2)
    with pytest.raises(ValueError, match="rebuild"):
        model.reindex(["a", "b"], ["a", "c"], [0.0, 0.0], [1.0, 1.0])
    with pytest.raises(ValueError):
        model.reindex(["a"], ["a", "b"], [0.0, 0.0], [1.0, 1.0])
    with pytest.raises(ValueError):
        model.reindex(["a", "a"], ["a", "b"], [0.0, 0.0], [1.0, 1.0])
    with pytest.raises(ValueError):
        model.reindex(["a", "b"], ["a", "b", "c"], [0.0, 0.0], [1.0, 1.0])


def test_reindex_with_encoder_vocabulary_growth():
    old, new = Encoder(("home",)), Encoder(("home", "garden"))
    model = LinearTS(np.zeros(old.dim), np.ones(old.dim))
    model.update(old.encode({"category": "home", "local_hour": 15}), 1.0)
    grown = model.reindex(old.names(), new.names(), np.zeros(new.dim), np.ones(new.dim))
    assert grown.dim == new.dim
    assert grown.mean()[new.names().index("cat_garden")] == 0.0


# ---------- simulated users ----------

ENC = Encoder(("outside", "home", "admin"))
NAMES = ENC.names()


def context(hour, **extra):
    raw = {"local_hour": hour, "weekday": 2, "minutes_since_nudge": 180, "nudges_today": 1,
           "daylight_known": True, "dark": hour >= 17 or hour < 7, "forecast_fresh": True,
           "precip_prob_3h": 0.0}
    raw.update(extra)
    return raw


def biased_prior(**means):
    mean = np.zeros(ENC.dim)
    for name, value in means.items():
        mean[NAMES.index(name)] = value
    return LinearTS(mean, np.full(ENC.dim, 5.0))


def test_night_averse_user_teaches_timing_to_hold_back_late():
    """A user who never answers after 21:00, against a prior that likes evenings."""
    model = biased_prior(hour_20_22=0.3, hour_22_24=0.3, bias=0.1)
    gen = rng(10)
    hours = [9, 11, 13, 15, 17, 19, 21, 21.5, 22, 23]
    for _ in range(60):  # simulated days
        for hour in hours:
            x = ENC.encode(context(hour, category="home", minutes=15))
            send, _, _ = model.should_send(x, gen)
            if send:
                late = hour >= 21
                reward = -0.25 if late else (1.0 if gen.random() < 0.6 else -0.25)
                model.update(x, reward)
    late_sends = [model.should_send(ENC.encode(context(h, category="home", minutes=15)), gen)[0]
                  for h in (21, 21.5, 22, 23) for _ in range(100)]
    day_sends = [model.should_send(ENC.encode(context(h, category="home", minutes=15)), gen)[0]
                 for h in (11, 13, 15) for _ in range(100)]
    assert np.mean(late_sends) < 0.10
    assert np.mean(day_sends) > 0.80


def test_user_who_rejects_outdoor_tasks_in_rain():
    """Rain is a feature, not a rule: outdoor tasks fade in rain but still come up when dry."""
    model = biased_prior()
    gen = rng(11)
    for _ in range(400):
        rain = gen.random() < 0.5
        precip = 0.9 if rain else 0.0
        rows = [ENC.encode(context(14, category=c, minutes=20, precip_prob_3h=precip)) for c in ("outside", "home")]
        i, _, _ = model.choose(rows, gen)
        if i == 0:
            reward = -0.5 if rain else 1.0   # rerolled in rain, done when dry
        else:
            reward = 0.6 if gen.random() < 0.8 else -0.5
        model.update(rows[i], reward)

    def outdoor_share(precip):
        rows = [ENC.encode(context(14, category=c, minutes=20, precip_prob_3h=precip)) for c in ("outside", "home")]
        return np.mean([model.choose(rows, gen)[0] == 0 for _ in range(300)])

    assert outdoor_share(0.9) < 0.15
    assert outdoor_share(0.0) > 0.60


def test_forgetting_adapts_faster_when_habits_flip():
    """Mornings were good for 90 days, then become bad. With forgetting, the model notices sooner."""
    def run(half_life):
        model = biased_prior()
        gen = rng(12)
        x = ENC.encode(context(9, category="admin", minutes=10))
        for day in range(150):
            if half_life:
                model.forget_days(1, half_life)
            reward = 1.0 if day < 90 else -0.25
            send, _, _ = model.should_send(x, gen)
            if send:
                model.update(x, reward)
        return float(x @ model.mean())

    assert run(half_life=20) < run(half_life=None)
    assert run(half_life=20) < 0.0  # it has flipped to "don't"


def test_new_feature_is_explored_after_being_added():
    """A feature added later starts uncertain, so it gets tried, and is learned."""
    small = Encoder(("home",))
    model = LinearTS(np.zeros(small.dim), np.full(small.dim, 5.0))
    gen = rng(13)
    for _ in range(100):
        model.update(small.encode(context(14, category="home", minutes=10)), 0.6)
    big = Encoder(("home", "garden"))
    model = model.reindex(small.names(), big.names(), np.zeros(big.dim), np.full(big.dim, 5.0))
    garden = big.encode(context(14, category="garden", minutes=10))
    home = big.encode(context(14, category="home", minutes=10))
    picks = []
    for _ in range(200):
        i, _, _ = model.choose([home, garden], gen)
        model.update([home, garden][i], 0.6 if i == 0 else 1.0)  # garden turns out better
        picks.append(i)
    assert 1 in picks[:50]                     # explored early
    assert np.mean(picks[-50:]) > 0.8          # and learned it's better
