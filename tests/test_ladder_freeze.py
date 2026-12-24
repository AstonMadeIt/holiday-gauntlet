"""Scoring maths, calibration and freeze/receipt guarantees."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import numpy as np
import polars as pl
import pytest
from conftest import synthetic_games

from src import freeze_v2 as fz
from src import ladder as ld
from src import market as mk
from src.features import build_features, with_outcomes

RNG = np.random.default_rng(0)


@pytest.fixture(scope="module")
def setup():
    games = synthetic_games("nba")
    table = with_outcomes(build_features(games, "nba"), games)
    return games, table, ld.fit_ladder(table, "nba")


def test_scores_by_hand():
    p, y = np.array([0.8, 0.4]), np.array([1.0, 0.0])
    assert ld.brier(p, y) == pytest.approx((0.04 + 0.16) / 2)
    assert ld.log_loss(p, y) == pytest.approx(-(np.log(0.8) + np.log(0.6)) / 2)
    assert ld.ece(np.array([0.75, 0.75, 0.75, 0.75]), np.array([1, 1, 1, 0.0])) == pytest.approx(0)
    assert ld.ece(np.array([0.9, 0.9, 0.1, 0.1]), np.array([1, 0, 0, 0.0])) == pytest.approx(0.25)
    assert ld.brier_skill(p, p, y) == 0
    assert sum(b["n"] for b in ld.reliability(np.array([0.0, 0.5, 1.0]), np.array([0, 1, 1.0]))) == 3


def test_paired_bootstrap_sign_and_determinism():
    truth = RNG.uniform(0.2, 0.8, 1500)
    y = (RNG.random(1500) < truth).astype(float)
    noisy = np.clip(truth + RNG.normal(0, 0.2, 1500), 0.01, 0.99)
    mean, low, high = ld.paired_bootstrap(noisy, truth, y)
    assert low < mean < high and low > 0
    assert ld.paired_bootstrap(noisy, truth, y) == (mean, low, high)
    assert ld.paired_bootstrap(truth, truth, y, np.arange(1500) // 10) == (0, 0, 0)


def test_calibrator_fixes_overconfidence():
    truth = RNG.uniform(0.1, 0.9, 4000)
    y = (RNG.random(4000) < truth).astype(float)
    hot = 1 / (1 + np.exp(-2.5 * np.log(truth / (1 - truth))))
    fixed = ld.Calibrator().fit(hot[:3000], y[:3000])(hot[3000:])
    assert ld.ece(fixed, y[3000:]) < ld.ece(hot[3000:], y[3000:]) / 2


def test_kelly_only_bets_edges_and_compounds():
    day = datetime(2026, 1, 1, 20, tzinfo=UTC)
    row = {"start_utc": day, "p_elo": 0.6, "dec_home": 2.0, "dec_away": 1.8, "home_win": 1}
    out = ld.shadow_kelly(pl.DataFrame([row]), "elo")
    assert out["bets"] == 1 and out["final_bankroll"] == pytest.approx(1.02)  # 0.25 * 0.2 capped at 2%
    fair = {**row, "p_elo": 0.5}
    assert ld.shadow_kelly(pl.DataFrame([fair]), "elo")["bets"] == 0


def test_every_rung_predicts_and_versions_are_reproducible(setup):
    _, table, ladder = setup
    preds = ladder.predict(table.tail(50))
    assert tuple(preds) == ld.RUNGS and all(((p > 0) & (p < 1)).all() for p in preds.values())
    assert sum(ladder.weights.values()) == pytest.approx(1)
    again = ld.fit_ladder(table, "nba")
    assert again.version == ladder.version
    assert all(np.array_equal(preds[r], again.predict(table.tail(50))[r]) for r in ld.RUNGS)
    changed = table.with_columns(home_win=(1 - pl.col("home_win")).cast(pl.Int8))
    assert ld.fit_ladder(changed, "nba").version != ladder.version


@pytest.fixture
def frozen_args(setup, tmp_path):
    _, table, ladder = setup
    row = table.row(-1, named=True)
    probs = {r: 0.6 for r in ld.RUNGS}
    snap = mk.MarketSnapshot(row["game_uid"], "nba", row["start_utc"], row["as_of_utc"], row["home_key"],
                             row["away_key"], False, -150, 130, 0.58, 0.58, 0.58, None, 0.58, "test", {})

    def freeze(offset=timedelta(minutes=-11), **kw):
        clock = kw.pop("clock", lambda: row["start_utc"] + offset)
        args = {"row": {**row, "as_of_utc": row["start_utc"] - timedelta(hours=1)}, "probs": probs, "ladder": ladder,
                "snap": snap, "out_dir": tmp_path / "f", "mode": "official", "run_id": "t", "inputs": {}, "gates": [],
                "clock": clock} | kw
        return fz.freeze_game(**args)
    return freeze, row


def test_freeze_writes_a_verifiable_receipt(frozen_args):
    freeze, row = frozen_args
    game = freeze()
    doc = fz.verify_receipt(game.path)
    assert doc["market_snapshot"]["read_only"] is True and doc["market_snapshot"]["p_home_devig"] == 0.58
    assert not any("market" in k or "ml_" in k for k in doc["features"])
    assert "injuries_and_lineups_not_modelled" in doc["blindspot_flags"] and "kalshi_missing" in doc["blindspot_flags"]
    assert set(doc["p_home"]) == set(ld.RUNGS) and doc["model_version"] == "v1"
    assert doc["model_fingerprint"].startswith("ladder-nba-")
    assert sorted(p.name for p in game.path.parent.iterdir()) == [
        f"{row['game_uid']}.json", f"{row['game_uid']}.receipt.json"]  # no temp files left behind


@pytest.mark.parametrize("offset", [timedelta(minutes=-10), timedelta(minutes=-9), timedelta(hours=1)])
def test_hard_stop_is_strict(frozen_args, offset, tmp_path):
    with pytest.raises(fz.FreezeDeadlineError):
        frozen_args[0](offset)
    assert not (tmp_path / "f").exists()


def test_deadline_passing_mid_freeze_publishes_nothing(frozen_args, tmp_path):
    freeze, row = frozen_args
    ticks = iter([timedelta(minutes=-11), timedelta(minutes=-9)])
    with pytest.raises(fz.FreezeDeadlineError):
        freeze(clock=lambda: row["start_utc"] + next(ticks))
    assert list((tmp_path / "f").iterdir()) == []


def test_freeze_is_immutable_and_tamper_evident(frozen_args):
    freeze, _ = frozen_args
    game = freeze()
    before = game.path.read_bytes()
    with pytest.raises(fz.AlreadyFrozenError):
        freeze(probs={r: 0.9 for r in ld.RUNGS})
    assert game.path.read_bytes() == before
    game.path.write_bytes(before.replace(b'"ensemble":0.6', b'"ensemble":0.7'))
    with pytest.raises(ValueError, match="does not match"):
        fz.verify_receipt(game.path)


def test_missing_receipt_can_be_rebuilt_from_the_freeze(frozen_args):
    game = frozen_args[0]()
    original = json.loads(game.receipt_path.read_text())
    game.receipt_path.unlink()
    assert json.loads(fz.ensure_receipt(game.path).read_text()) == original


def test_concurrent_freezes_have_exactly_one_winner(tmp_path):
    target = tmp_path / "g.json"

    def attempt(i):
        try:
            fz.publish_atomic(target, str(i).encode() * 1000)
            return i
        except fz.AlreadyFrozenError:
            return None

    with ThreadPoolExecutor(16) as pool:
        winners = [w for w in pool.map(attempt, range(64)) if w is not None]
    assert len(winners) == 1 and target.read_bytes() == str(winners[0]).encode() * 1000


def test_freeze_rejects_mismatched_game_and_bad_probabilities(frozen_args):
    freeze, row = frozen_args
    with pytest.raises(ValueError, match="invalid probabilities"):
        freeze(probs={**{r: 0.5 for r in ld.RUNGS}, "elo": 1.0})
    with pytest.raises(ValueError, match="different games"):
        freeze(row={**row, "home_key": "BOS" if row["home_key"] != "BOS" else "NY"})


def test_slate_probabilities_do_not_depend_on_prices(setup, monkeypatch, tmp_path, logger):
    """Freeze one slate under two opposite markets: model output must be identical to the last bit."""
    games = setup[0]
    last = games["start_utc"].max()
    target = games.filter(pl.col("start_utc") == last)
    now = last - timedelta(hours=2)
    monkeypatch.setattr(fz, "load_games", lambda sport: games)
    results = []
    for i, p in enumerate((0.2, 0.8)):
        def snaps(day, sports=(), price=p, **_):
            return [mk.MarketSnapshot(g["game_uid"], "nba", g["start_utc"], now - timedelta(minutes=1), g["home_key"],
                                      g["away_key"], False, None, None, None, None, None, None, price, "test",
                                      {"kalshi": "x", "espn": "y"}) for g in target.to_dicts()]
        monkeypatch.setattr(fz, "live_snapshots", snaps)
        frozen, missed = fz.freeze_slate("d", ("nba",), "dry_run", "live", tmp_path / str(i), logger, lambda: now)
        assert not missed and len(frozen) == target.height
        results.append([[f.document[k] for k in ("p_home", "feature_sha256", "model_fingerprint")] for f in frozen])
    assert results[0] == results[1]
    with pytest.raises(ValueError, match="live prices"):
        fz.freeze_slate("d", ("nba",), "official", "saved", tmp_path / "x", logger, lambda: now)
