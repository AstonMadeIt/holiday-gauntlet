"""NCAAM: ridge correctness, lower-division handling, and adversarial leakage tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import polars as pl
import pytest
from conftest import needs_feeds
from test_leakage import assert_bit_identical, corrupt_future, corrupt_stats

from src import ladder, ladder_v2
from src.features import GAME_SCHEMA, build_features, load_games, with_outcomes
from src.features_ncaam import FACTORS, OTHER, NcaamEngine, Recursive, SeasonRatings, box_table
from src.features_v2 import STATS_LAG, build_v2, load_conferences, load_stats, v2_columns

COLS = v2_columns("ncaam")


def league(seasons=(2024, 2025), rounds=30, seed=3):
    """Sixteen D-I teams in four conferences, plus a few one-off lower-division visitors."""
    rng = np.random.default_rng(seed)
    keys = [str(i) for i in range(100, 116)]
    skill = dict(zip(keys, rng.normal(0, 7, 16), strict=True))
    conf = {(s, k): str(1 + i % 4) for s in seasons for i, k in enumerate(keys)}
    rows = []
    for season in seasons:
        day = datetime(season - 1, 11, 6, 17, tzinfo=UTC)
        for r in range(rounds):
            order = [str(k) for k in rng.permutation(keys)]
            for i in range(0, 16, 2):
                home, away = order[i], order[i + 1]
                if r < 4 and i == 0:
                    away = str(9000 + r)
                start = day + timedelta(minutes=30 * int(rng.integers(0, 20)))
                margin = round(float(skill[home] - skill.get(away, -20.0) + 3 + rng.normal(0, 11))) or 1
                base = float(rng.integers(60, 80))
                rows.append({"game_uid": f"ncaam-{len(rows)}", "sport": "ncaam", "season": season, "start_utc": start,
                             "completed_at": start + timedelta(hours=3, minutes=30), "home_key": home, "away_key": away,
                             "neutral": bool(rng.random() < 0.15), "home_score": base + margin, "away_score": base,
                             "home_prior": 1500.0, "away_prior": 1500.0 if away in skill else 1000.0,
                             "home_eff": base + margin, "away_eff": base, "eligible": away in skill})
            day += timedelta(days=int(rng.integers(1, 4)))
    games = pl.DataFrame(rows, schema=GAME_SCHEMA).sort("start_utc", "game_uid")
    stats = games.select("game_uid", *(pl.Series(f"{s}_{m}", rng.normal(0.4, 0.08, games.height))
                                       for m in FACTORS for s in ("home", "away")),
                         *(pl.Series(f"{s}_eff", rng.normal(103, 11, games.height)) for s in ("home", "away")),
                         home_tempo=pl.Series(rng.normal(69, 5, games.height)), away_tempo=pl.lit(69.0))
    return games, stats, conf


def test_recursive_updates_equal_the_batch_ridge_solution():
    rng = np.random.default_rng(0)
    n, prior, lam = 9, np.arange(9.0) - 4, 2.5
    model, rows, ys = Recursive(prior, np.full(n, lam)), [], []
    for _ in range(200):
        i, j = (int(k) for k in rng.choice(n, 2, replace=False))
        y, x = float(rng.normal(0, 12)), np.zeros(n)
        x[i], x[j] = 1.0, -1.0
        rows.append(x)
        ys.append(y)
        model.add((i, j), (1.0, -1.0), y)
    a, b = np.array(rows), np.array(ys)
    batch = np.linalg.solve(a.T @ a + lam * np.eye(n), a.T @ b + lam * prior)
    np.testing.assert_allclose(model.x, batch, atol=1e-9)


def test_new_teams_inherit_their_conference_and_others_share_one_low_node():
    last = SeasonRatings({"a": "1", "b": "1", "c": "2"}, None, -20.0)
    for _ in range(10):
        last.srs.add((last.at("a"), last.at("c")), (1.0, -1.0), 20.0)
    now = SeasonRatings({"a": "1", "b": "1", "c": "2", "new": "1"}, last, -20.0)
    peers = (last.srs.x[last.at("a")] + last.srs.x[last.at("b")]) / 2
    assert now.srs.x[now.at("new")] == pytest.approx(peers)
    assert now.at("nobody") == now.at("someone else") == now.at(OTHER)
    assert now.srs.x[now.at(OTHER)] == pytest.approx(-20.0)
    assert now.units.x[now.at(OTHER)] < 0 < now.units.x[now.at(OTHER) + len(now.teams)]


def test_box_table_scales_overtime_to_forty_minutes():
    side = {"game_id": 1, "team_score": 90, "field_goals_attempted": 70, "field_goals_made": 30,
            "three_point_field_goals_made": 10, "three_point_field_goals_attempted": 28, "free_throws_attempted": 20,
            "free_throws_made": 15, "offensive_rebounds": 10, "defensive_rebounds": 25, "turnovers": 12}
    box = pl.DataFrame([{**side, "team_home_away": "home"}, {**side, "team_home_away": "away"}])
    out = box_table(box, pl.DataFrame({"game_id": [1], "status_period": [3.0]})).row(0, named=True)
    poss = 70 + 0.475 * 20 - 10 + 12
    assert out["tempo"] == pytest.approx(poss * 40 / 45) and out["eff"] == pytest.approx(9000 / poss)
    assert out["efg"] == pytest.approx(0.5) and out["orb"] == pytest.approx(10 / 35)
    assert out["tpr"] == pytest.approx(0.4)


@pytest.mark.parametrize("quantile", [0.1, 0.5, 0.9])
def test_future_perturbation_leaves_past_rows_bit_identical(quantile):
    games, stats, conf = league()
    cutoff = games["completed_at"].sort()[int(quantile * games.height)]
    late, past = pl.col("completed_at") >= cutoff, pl.col("as_of_utc") <= cutoff
    bad, wild = corrupt_future(games, cutoff), corrupt_stats(stats, games, late)
    base, new = build_v2(games, stats, "ncaam", conf), build_v2(bad, wild, "ncaam", conf)
    assert_bit_identical(base.filter(past), new.filter(past))
    after = pl.col("as_of_utc") > cutoff + timedelta(days=5)
    for c in COLS:  # positive control
        assert (base.filter(after)[c] != new.filter(after)[c]).mean() > (0.6 if c == "conf_srs_diff" else 0.9), c
    assert_bit_identical(build_features(games, "ncaam").filter(past), build_features(bad, "ncaam").filter(past))


def test_box_scores_wait_twelve_hours_including_the_exact_instant():
    games, stats, conf = league(seasons=(2025,), rounds=12)
    assert STATS_LAG == timedelta(hours=12)
    now = games["completed_at"].sort()[games.height // 2] + STATS_LAG
    hidden = pl.col("completed_at") + STATS_LAG >= now
    assert games.filter(hidden & (pl.col("completed_at") < now)).height > 0
    assert_bit_identical(build_v2(games, stats, "ncaam", conf, now_utc=now),
                         build_v2(games, corrupt_stats(stats, games, hidden), "ncaam", conf, now_utc=now))


def test_a_game_never_sees_itself():
    games, stats, conf = league(seasons=(2025,), rounds=12)
    base = build_v2(games, stats, "ncaam", conf)
    for row in base.sample(10, seed=1).iter_rows(named=True):
        hit, only = pl.col("completed_at") >= row["as_of_utc"], pl.col("game_uid") == row["game_uid"]
        new = build_v2(corrupt_future(games, row["as_of_utc"]), corrupt_stats(stats, games, hit), "ncaam", conf)
        assert_bit_identical(base.filter(only), new.filter(only))


def test_view_does_not_change_state():
    games, stats, conf = league(seasons=(2025,), rounds=4)
    engine, g = NcaamEngine(conf), games.row(5, named=True)
    engine.result(g)
    engine.stats(g, stats.row(5, named=True))
    assert engine.view(g) == engine.view(g)


def test_arms_ignore_future_labels(monkeypatch):
    quick = {"catboost": {"iterations": 10, "thread_count": 1}, "xgboost": {"n_estimators": 10, "n_jobs": 1}}
    for name, small in quick.items():
        monkeypatch.setitem(ladder.PARAMS, name, {**ladder.PARAMS[name], **small})
    games, stats, conf = league(seasons=(2023, 2024))
    test = games.filter(pl.col("season") == 2024)
    cutoff = test["completed_at"].sort()[int(test.height * 0.6)]

    def predict(g, s):
        extra = build_v2(g, s, "ncaam", conf).select("game_uid", *COLS)
        table = with_outcomes(build_features(g, "ncaam").join(extra, on="game_uid"), g)
        return ladder_v2.walk_forward_arms(table, "ncaam")

    base = predict(games, stats)
    new = predict(corrupt_future(games, cutoff), corrupt_stats(stats, games, pl.col("completed_at") >= cutoff))
    cols, past = ["game_uid", *(c for c in base.columns if "__" in c)], pl.col("as_of_utc") <= cutoff
    assert_bit_identical(base.filter(past).select(cols), new.filter(past).select(cols))
    assert not base.filter(~past)["v2b_full__ensemble"].equals(new.filter(~past)["v2b_full__ensemble"])


@needs_feeds
def test_real_history_with_corrupted_future():
    games = load_games("ncaam").filter(pl.col("season").is_in([2025, 2026]))
    if not games.height:
        pytest.skip("NCAAM feeds absent")
    conf, stats = load_conferences("ncaam"), load_stats("ncaam", games)
    stats = stats.join(games.select("game_uid"), on="game_uid", how="semi")
    cutoff = datetime(2025, 12, 28, 17, tzinfo=UTC)
    late, past = pl.col("completed_at") >= cutoff, pl.col("as_of_utc") <= cutoff
    base = build_v2(games, stats, "ncaam", conf)
    new = build_v2(corrupt_future(games, cutoff), corrupt_stats(stats, games, late), "ncaam", conf)
    assert base.filter(past).height > 7000
    assert_bit_identical(base.filter(past), new.filter(past))
    assert (base.filter(~past)["kp_margin"] != new.filter(~past)["kp_margin"]).mean() > 0.9
