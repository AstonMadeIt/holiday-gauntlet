"""Market-orthogonal weight: does a model know anything the market price does not?

    logit(p_blend) = logit(p_market) + beta * (logit(p_model) - logit(p_market))

beta = 0 means "use the market". beta = 1 means "use the model". The walk-forward version fits beta only on games
that finished before a block opened, then scores the blend on that block.

A positive beta alone does not prove that a model has information. If the market price is slightly mis-scaled,
any model that is less (or more) extreme earns weight. ``joint_weight`` therefore also fits an intercept and a
free slope on the market, so the model's coefficient reflects only what the market cannot express.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import numpy as np
from numpy.typing import NDArray
from scipy.special import expit, logit

from src.ladder import SEED, Array

MIN_FIT = 300
"""Priced, finished, out-of-sample games needed before beta is estimated at all."""
DRAWS = 2000
_JITTER = 1e-9


def _lo(p: Array) -> Array:
    return np.asarray(logit(np.clip(np.asarray(p, dtype=float), 1e-4, 1 - 1e-4)))


def _newton(x: Array, offset: Array, y: Array, w: Array) -> Array:
    """Batched weighted logistic regression. x: (n, k), w: (draws, n). Returns (draws, k)."""
    k = x.shape[1]
    beta = np.zeros((len(w), k))
    pairs = np.stack([x[:, i] * x[:, j] for i in range(k) for j in range(k)], axis=1)
    for _ in range(50):
        p = expit(offset + beta @ x.T)
        grad = (w * (y - p)) @ x
        hess = ((w * p * (1 - p)) @ pairs).reshape(-1, k, k) + _JITTER * np.eye(k)
        step = np.clip(np.linalg.solve(hess, grad[..., None])[..., 0], -2.0, 2.0)
        beta += step
        if np.abs(step).max() < 1e-10:
            break
    return beta


def fit_beta(model: Array, market: Array, y: Array, weights: Array | None = None) -> float:
    """Unconstrained log-loss-minimising beta. The loss is convex, so clipping gives the constrained optimum."""
    lm = _lo(market)
    w = np.ones((1, len(lm))) if weights is None else np.asarray(weights, dtype=float)[None]
    return float(_newton((_lo(model) - lm)[:, None], lm, np.asarray(y, dtype=float), w)[0, 0])


def blend(model: Array, market: Array, beta: float | Array) -> Array:
    lm = _lo(market)
    return np.asarray(expit(lm + beta * (_lo(model) - lm)))


def cluster_weights(clusters: NDArray[Any], draws: int = DRAWS, seed: int = SEED) -> Array:
    """(draws, n) multiplicities from resampling whole clusters with replacement."""
    _, inverse = np.unique(clusters, return_inverse=True)
    size = int(inverse.max()) + 1
    picks = np.random.default_rng(seed).integers(0, size, (draws, size))
    counts = np.zeros((draws, size))
    np.add.at(counts, (np.arange(draws)[:, None], picks), 1.0)
    return counts[:, inverse]


def mean_ci(delta: Array, clusters: NDArray[Any], level: float = 0.95) -> tuple[float, float, float]:
    """Mean of a per-game quantity with a cluster-bootstrap percentile interval."""
    w = cluster_weights(clusters)
    means = (w @ delta) / w.sum(axis=1)
    low, high = np.percentile(means, [50 * (1 - level), 50 * (1 + level)])
    return float(delta.mean()), float(low), float(high)


def beta_ci(model: Array, market: Array, y: Array, clusters: NDArray[Any]) -> tuple[float, float, float]:
    """Full-sample beta with a 95% interval that refits beta in every cluster resample."""
    lm = _lo(market)
    draws = _newton((_lo(model) - lm)[:, None], lm, np.asarray(y, dtype=float), cluster_weights(clusters))[:, 0]
    low, high = np.percentile(draws, [2.5, 97.5])
    return fit_beta(model, market, y), float(low), float(high)


def joint_weight(model: Array, market: Array, y: Array, clusters: NDArray[Any]) -> tuple[float, float, float]:
    """Model coefficient in y ~ 1 + logit(market) + logit(model), with a 95% cluster-bootstrap interval."""
    x = np.column_stack([np.ones(len(y)), _lo(market), _lo(model)])
    truth, zero = np.asarray(y, dtype=float), np.zeros(len(y))
    point = _newton(x, zero, truth, np.ones((1, len(y))))[0, 2]
    low, high = np.percentile(_newton(x, zero, truth, cluster_weights(clusters))[:, 2], [2.5, 97.5])
    return float(point), float(low), float(high)


@dataclass(frozen=True)
class WalkForward:
    """Arrays cover all games passed in. Games before enough history exists have ``scored`` False."""

    beta: Array
    p_free: Array
    p_unit: Array
    scored: NDArray[np.bool_]


def walk_forward_beta(model: Array, market: Array, y: Array, completed_at: list[datetime], block_open: list[datetime],
                      min_fit: int = MIN_FIT) -> WalkForward:
    """Blend each block with a beta learned only from games finished strictly before the block opened."""
    done, opens = np.array(completed_at, dtype=object), np.array(block_open, dtype=object)
    beta = np.full(len(y), np.nan)
    for start in sorted(set(block_open)):
        past = np.array(done < start, dtype=bool)
        if past.sum() >= min_fit:
            beta[np.array(opens == start, dtype=bool)] = fit_beta(model[past], market[past], y[past])
    scored = ~np.isnan(beta)
    free = np.nan_to_num(beta)
    return WalkForward(beta, blend(model, market, free), blend(model, market, np.clip(free, 0, 1)), scored)
