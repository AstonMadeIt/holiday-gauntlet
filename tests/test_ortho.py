"""Market-orthogonal beta: recovery, null behaviour, constraints and strict walk-forward ordering."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from scipy.optimize import minimize_scalar
from scipy.special import expit, logit

from src import ortho
from src.ladder import log_loss

T0 = datetime(2025, 1, 1, tzinfo=UTC)


def world(n: int, weight: float, seed: int = 0):
    """Truth is the blend with a known beta, so a correct estimator must recover ``weight``."""
    rng = np.random.default_rng(seed)
    market = expit(rng.normal(0.2, 0.9, n))
    model = expit(logit(market) + rng.normal(0, 0.8, n))
    y = (rng.random(n) < ortho.blend(model, market, weight)).astype(float)
    return model, market, y


@pytest.mark.parametrize("weight", [0.0, 0.3, 1.0])
def test_beta_recovers_a_known_weight(weight):
    model, market, y = world(60_000, weight)
    assert ortho.fit_beta(model, market, y) == pytest.approx(weight, abs=0.04)


def test_beta_matches_a_generic_optimiser_and_blend_endpoints():
    model, market, y = world(800, 0.4, seed=3)
    best = minimize_scalar(lambda b: log_loss(ortho.blend(model, market, b), y), bounds=(-3, 3), method="bounded",
                           options={"xatol": 1e-9})
    assert ortho.fit_beta(model, market, y) == pytest.approx(best.x, abs=1e-5)
    np.testing.assert_allclose(ortho.blend(model, market, 0.0), market)
    np.testing.assert_allclose(ortho.blend(model, market, 1.0), model)


def test_interval_covers_zero_for_noise_and_excludes_it_for_signal():
    clusters = np.arange(6000) // 8
    _, low, high = ortho.beta_ci(*world(6000, 0.0, seed=5), clusters)
    assert low < 0 < high
    beta, low, high = ortho.beta_ci(*world(6000, 0.5, seed=5), clusters)
    assert 0 < low < beta < high


def test_joint_weight_ignores_pure_market_miscalibration():
    """An overconfident market gives weight to any milder copy of itself; the joint fit must not be fooled."""
    rng = np.random.default_rng(11)
    truth = rng.normal(0, 1.0, 20_000)
    y = (rng.random(20_000) < expit(truth)).astype(float)
    market, model = expit(1.4 * truth), expit(0.7 * truth + rng.normal(0, 0.3, 20_000))
    clusters = np.arange(20_000) // 10
    assert ortho.beta_ci(model, market, y, clusters)[1] > 0.2
    _, low, high = ortho.joint_weight(model, market, y, clusters)
    assert low < 0 < high


def test_cluster_weights_resample_whole_clusters():
    clusters = np.repeat(np.arange(5), [1, 2, 3, 4, 5])
    w = ortho.cluster_weights(clusters, draws=50)
    for c in range(5):
        assert (np.ptp(w[:, clusters == c], axis=1) == 0).all()
    np.testing.assert_allclose(w[:, [0, 1, 3, 6, 10]].sum(axis=1), 5)


def timeline(n: int, per_block: int):
    opens = [T0 + timedelta(days=i // per_block) for i in range(n)]
    return [o + timedelta(hours=6) for o in opens], opens


def test_walk_forward_beta_never_sees_its_own_block_or_later():
    model, market, y = world(1000, 0.4, seed=9)
    done, opens = timeline(1000, 100)
    base = ortho.walk_forward_beta(model, market, y, done, opens, min_fit=300)
    assert base.scored.tolist() == [False] * 300 + [True] * 700
    flipped = y.copy()
    flipped[600:] = 1 - flipped[600:]
    new = ortho.walk_forward_beta(model, market, flipped, done, opens, min_fit=300)
    assert np.array_equal(base.p_free[:700].view(np.uint64), new.p_free[:700].view(np.uint64))
    assert not np.array_equal(base.p_free[700:], new.p_free[700:])  # positive control
    assert base.beta[300] == ortho.fit_beta(model[:300], market[:300], y[:300])


def test_games_finishing_exactly_at_block_open_are_excluded():
    model, market, y = world(400, 0.4, seed=2)
    opens = [T0] * 300 + [T0 + timedelta(days=1)] * 100
    done = [T0 + timedelta(days=1)] * 300 + [T0 + timedelta(days=2)] * 100
    assert not ortho.walk_forward_beta(model, market, y, done, opens, min_fit=1).scored.any()


def test_constrained_blend_stays_between_market_and_model():
    model, market, y = world(1000, -0.8, seed=4)
    done, opens = timeline(1000, 100)
    wf = ortho.walk_forward_beta(model, market, y, done, opens)
    assert (wf.beta[wf.scored] < 0).all()
    np.testing.assert_allclose(wf.p_unit[wf.scored], market[wf.scored])
