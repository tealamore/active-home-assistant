"""Linear Thompson sampling: Bayesian linear regression with a Gaussian prior.

State, for d features (docs/bandit.md, "The math"):
    precision A = A0 + sum(x x^T)      b = A0 mu0 + sum(r x)
    posterior mean mu = A^-1 b,        covariance sigma^2 A^-1
A Thompson sample is mu + scale * sigma * L^-T z, where A = L L^T and z ~ N(0, I).

Updates are sums, so their order doesn't matter: late, out-of-order or replayed
rewards give the same model. Nothing here does I/O; the caller stores the
state (`to_bytes`) and the decision log it can be rebuilt from.
"""
from __future__ import annotations

import numpy as np

NOISE_VARIANCE = 0.25        # rewards are in [-1, 1]
SCORE_LIMIT = 2.0            # sampled scores are clipped to [-2, 2] before comparing
PROPENSITY_DRAWS = 200
SYMMETRY_TOLERANCE = 1e-8


class ModelStateError(Exception):
    """The stored or computed state is unusable (wrong size, not finite, not positive definite).
    The caller rebuilds from the log, or falls back to the rule engine."""


def _vector(values, dim: int, name: str) -> np.ndarray:
    array = np.asarray(values, dtype=np.float64)
    if array.shape != (dim,):
        raise ValueError(f"{name} must have {dim} values, got shape {array.shape}")
    if not np.all(np.isfinite(array)):
        raise ValueError(f"{name} must be finite")
    return array


class LinearTS:
    def __init__(self, prior_mean, prior_precision, noise_variance: float = NOISE_VARIANCE):
        """prior_precision is the diagonal of A0: how many observations' worth each prior belief is."""
        mean = np.asarray(prior_mean, dtype=np.float64)
        if mean.ndim != 1 or mean.size == 0:
            raise ValueError("prior_mean must be a non-empty vector")
        self.dim = mean.size
        self.prior_mean = _vector(mean, self.dim, "prior_mean")
        self.prior_precision = _vector(prior_precision, self.dim, "prior_precision")
        if np.any(self.prior_precision <= 0):
            raise ValueError("prior_precision must be positive")
        if not (np.isfinite(noise_variance) and noise_variance > 0):
            raise ValueError("noise_variance must be positive")
        self.noise_variance = float(noise_variance)
        self.A = np.diag(self.prior_precision)
        self.b = self.prior_precision * self.prior_mean
        self.n_updates = 0
        self._cache = None  # (L, mean), invalidated on every change

    # ---------- learning ----------

    def update(self, x, reward: float) -> None:
        x = _vector(x, self.dim, "x")
        if isinstance(reward, bool) or not isinstance(reward, (int, float, np.floating)) \
                or not np.isfinite(reward) or not -1.0 <= reward <= 1.0:
            raise ValueError("reward must be a number in [-1, 1]")
        self.A += np.outer(x, x)
        self.b += reward * x
        self.n_updates += 1
        self._cache = None

    def forget(self, gamma: float) -> None:
        """Fade the evidence toward the prior (never below it): gamma = 1 keeps all, 0 keeps none."""
        if isinstance(gamma, bool) or not isinstance(gamma, (int, float)) or not 0.0 <= gamma <= 1.0:
            raise ValueError("gamma must be in [0, 1]")
        prior_A = np.diag(self.prior_precision)
        prior_b = self.prior_precision * self.prior_mean
        self.A = prior_A + gamma * (self.A - prior_A)
        self.b = prior_b + gamma * (self.b - prior_b)
        self._cache = None

    def forget_days(self, days: int, half_life_days: float) -> None:
        if days < 0 or not half_life_days > 0:
            raise ValueError("days must be >= 0 and half_life_days > 0")
        if days:
            self.forget(0.5 ** (days / half_life_days))

    # ---------- predicting ----------

    def _factor(self):
        if self._cache is None:
            try:
                L = np.linalg.cholesky(self.A)
                mean = np.linalg.solve(self.A, self.b)
            except np.linalg.LinAlgError as e:
                raise ModelStateError("precision matrix is not positive definite") from e
            if not np.all(np.isfinite(mean)):
                raise ModelStateError("posterior mean is not finite")
            self._cache = (L, mean)
        return self._cache

    def mean(self) -> np.ndarray:
        return self._factor()[1].copy()

    def sample(self, rng: np.random.Generator, scale: float = 1.0, draws: int | None = None) -> np.ndarray:
        """One weight vector (shape d), or `draws` of them (shape draws x d)."""
        if not (np.isfinite(scale) and scale > 0):
            raise ValueError("scale must be positive")
        L, mean = self._factor()
        count = 1 if draws is None else draws
        z = rng.standard_normal((self.dim, count))
        # L^T u = z gives u ~ N(0, A^-1).
        noise = np.linalg.solve(L.T, z) * (scale * np.sqrt(self.noise_variance))
        weights = (mean[:, None] + noise).T
        return weights[0] if draws is None else weights

    def _rows(self, rows) -> np.ndarray:
        X = np.asarray(rows, dtype=np.float64)
        if X.ndim != 2 or X.shape[0] == 0 or X.shape[1] != self.dim:
            raise ValueError(f"need one or more rows of {self.dim} features")
        if not np.all(np.isfinite(X)):
            raise ValueError("features must be finite")
        return X

    def choose(self, rows, rng: np.random.Generator, scale: float = 1.0) -> tuple[int, np.ndarray, np.ndarray]:
        """Thompson-sample one weight vector and pick the best row.
        Returns (index, sampled scores, mean scores). Ties are broken at random."""
        X = self._rows(rows)
        sampled = np.clip(X @ self.sample(rng, scale), -SCORE_LIMIT, SCORE_LIMIT)
        best = np.flatnonzero(sampled == sampled.max())
        index = int(best[0] if best.size == 1 else rng.choice(best))
        return index, sampled, X @ self.mean()

    def should_send(self, x, rng: np.random.Generator, threshold: float = 0.0,
                    scale: float = 1.0) -> tuple[bool, float, float]:
        """Timing: send when the sampled value beats `threshold` (not sending is worth 0).
        Returns (send, sampled score, mean score)."""
        X = self._rows([x])
        sampled = float(np.clip(X[0] @ self.sample(rng, scale), -SCORE_LIMIT, SCORE_LIMIT))
        return sampled > threshold, sampled, float(X[0] @ self.mean())

    def choice_propensity(self, rows, chosen: int, rng: np.random.Generator, scale: float = 1.0,
                          draws: int = PROPENSITY_DRAWS) -> float:
        """Estimated probability that `choose` picks row `chosen`, for offline evaluation."""
        X = self._rows(rows)
        if not 0 <= chosen < X.shape[0]:
            raise ValueError("chosen is out of range")
        scores = np.clip(self.sample(rng, scale, draws) @ X.T, -SCORE_LIMIT, SCORE_LIMIT)  # draws x rows
        best = scores == scores.max(axis=1, keepdims=True)
        # A tie shares the win equally, as the random tie-break does.
        return float(np.mean(best[:, chosen] / best.sum(axis=1)))

    def send_propensity(self, x, rng: np.random.Generator, threshold: float = 0.0, scale: float = 1.0,
                        draws: int = PROPENSITY_DRAWS) -> float:
        X = self._rows([x])
        scores = np.clip(self.sample(rng, scale, draws) @ X[0], -SCORE_LIMIT, SCORE_LIMIT)
        return float(np.mean(scores > threshold))

    # ---------- changing features ----------

    def reindex(self, old_names: list[str], new_names: list[str], prior_mean, prior_precision) -> "LinearTS":
        """A model for a new feature list that keeps everything learned for features in both lists.
        New features start at their prior: exactly what replaying the log gives when the new
        feature was 0 in every logged decision. Removing a feature needs a rebuild from the log
        (dropping rows of a precision matrix would not marginalize it correctly)."""
        if len(old_names) != self.dim or len(set(old_names)) != self.dim or len(set(new_names)) != len(new_names):
            raise ValueError("feature names must be distinct and match the model")
        removed = set(old_names) - set(new_names)
        if removed:
            raise ValueError("features were removed; rebuild the model from the log instead")
        grown = LinearTS(prior_mean, prior_precision, self.noise_variance)
        if grown.dim != len(new_names):
            raise ValueError("prior size must match new_names")
        where = np.array([new_names.index(name) for name in old_names])
        old_prior_A = np.diag(self.prior_precision)
        old_prior_b = self.prior_precision * self.prior_mean
        # Move the evidence (state minus the old prior) onto the new positions, over the new prior.
        grown.A[np.ix_(where, where)] += self.A - old_prior_A
        grown.b[where] += self.b - old_prior_b
        grown.n_updates = self.n_updates
        return grown

    # ---------- storage ----------

    def to_bytes(self) -> tuple[bytes, bytes]:
        """(precision matrix, b vector) as little-endian float64, row-major."""
        return self.A.astype("<f8").tobytes(), self.b.astype("<f8").tobytes()

    def load_bytes(self, precision: bytes, b_vector: bytes, n_updates: int) -> None:
        """Restore stored state onto this model (built with the current prior). Checks everything."""
        size = self.dim * 8
        if len(precision) != size * self.dim or len(b_vector) != size:
            raise ModelStateError("stored state has the wrong size")
        A = np.frombuffer(precision, dtype="<f8").reshape(self.dim, self.dim).astype(np.float64)
        b = np.frombuffer(b_vector, dtype="<f8").astype(np.float64)
        if not (np.all(np.isfinite(A)) and np.all(np.isfinite(b))):
            raise ModelStateError("stored state is not finite")
        if not np.allclose(A, A.T, atol=SYMMETRY_TOLERANCE, rtol=0):
            raise ModelStateError("stored precision matrix is not symmetric")
        if isinstance(n_updates, bool) or not isinstance(n_updates, int) or n_updates < 0:
            raise ModelStateError("stored update count is invalid")
        previous = (self.A, self.b, self.n_updates, self._cache)
        self.A, self.b, self.n_updates, self._cache = A, b, n_updates, None
        try:
            self._factor()
        except ModelStateError:
            self.A, self.b, self.n_updates, self._cache = previous
            raise
