"""Adversarial leakage tests: change the future and require the past to be bit-for-bit identical."""

from __future__ import annotations

import shutil
from datetime import timedelta

import numpy as np
import polars as pl
import pytest
from conftest import needs_feeds, synthetic_games

from src import ladder, paths
from src.features import FEATURE_COLUMNS, FREEZE_LEAD, assert_feature_columns, build_features, load_games, with_outcomes
from src.team_xref import SPORTS

OUTCOMES = ["home_score", "away_score", "home_eff", "away_eff"]


def corrupt_future(games: pl.DataFrame, cutoff, seed: int = 0) -> pl.DataFrame:
    """Replace every outcome of every game finishing at or after ``cutoff`` with wild values."""
    rng = np.random.default_rng(seed)
    future = pl.col("completed_at") >= cutoff
    return games.with_columns(
        pl.when(future & pl.col(c).is_not_null()).then(pl.Series(rng.integers(0, 400, games.height).astype(float)))
        .otherwise(pl.col(c)).alias(c) for c in OUTCOMES)


def assert_bit_identical(a: pl.DataFrame, b: pl.DataFrame) -> None:
    """Compare raw IEEE-754 bits, so NaN payloads and signed zeros count as differences too."""
    assert a.height == b.height > 0 and a.columns == b.columns
    for name, dtype in a.schema.items():
        if dtype == pl.Float64:
            x, y = (f[name].to_numpy().view(np.uint64) for f in (a, b))
            assert np.array_equal(x, y), f"{name}: {(x != y).sum()} rows differ"
        else:
            assert a[name].equals(b[name], null_equal=True), name


@pytest.mark.parametrize("sport", SPORTS)
@pytest.mark.parametrize("quantile", [0.1, 0.5, 0.9])
def test_future_perturbation_leaves_past_rows_bit_identical(sport, quantile):
    games = synthetic_games(sport)
    cutoff = games["completed_at"].sort()[int(quantile * games.height)]
    changed = corrupt_future(games, cutoff)
    base, new = build_features(games, sport), build_features(changed, sport)
    past = pl.col("as_of_utc") <= cutoff
    assert_bit_identical(base.filter(past), new.filter(past))
    # Positive control: the corruption is strong enough that later rows do move.
    late = pl.col("as_of_utc") > cutoff + timedelta(days=2)
    assert (base.filter(late)["elo_diff"] != new.filter(late)["elo_diff"]).mean() > 0.9


@pytest.mark.parametrize("sport", SPORTS)
def test_deleting_the_future_changes_nothing(sport):
    games = synthetic_games(sport)
    cutoff = games["start_utc"][games.height // 2]
    unplayed = games.with_columns(
        pl.when(pl.col("completed_at") >= cutoff).then(None).otherwise(pl.col(c)).alias(c) for c in OUTCOMES)
    past = pl.col("as_of_utc") <= cutoff
    # ``stale`` counts results missing as of the row's own time, so it is also unaffected here.
    assert_bit_identical(build_features(games, sport).filter(past), build_features(unplayed, sport).filter(past))


@pytest.mark.parametrize("sport", SPORTS)
def test_a_game_never_sees_itself_or_overlapping_games(sport):
    games = synthetic_games(sport, seasons=(2025,), rounds=12)
    base = build_features(games, sport)
    for row in base.sample(12, seed=1).iter_rows(named=True):
        hit = pl.col("completed_at") >= row["as_of_utc"]
        changed = games.with_columns(pl.when(hit).then(999.0).otherwise(pl.col(c)).alias(c) for c in OUTCOMES)
        only = pl.col("game_uid") == row["game_uid"]
        assert_bit_identical(base.filter(only), build_features(changed, sport).filter(only))


def test_result_landing_exactly_at_as_of_is_excluded():
    games = synthetic_games("nba", seasons=(2025,), rounds=3)
    last = games.row(-1, named=True)
    team, as_of = last["home_key"], last["start_utc"] - FREEZE_LEAD
    prior = games.filter(((pl.col("home_key") == team) | (pl.col("away_key") == team))
                         & (pl.col("game_uid") != last["game_uid"]))["game_uid"][-1]

    def history(finish):
        moved = games.with_columns(completed_at=pl.when(pl.col("game_uid") == prior).then(pl.lit(finish))
                                   .otherwise("completed_at").cast(pl.Datetime("us", "UTC")))
        return build_features(moved, "nba").filter(pl.col("game_uid") == last["game_uid"])["history_home"][0]

    assert history(as_of - timedelta(microseconds=1)) == history(as_of) + 1


@pytest.mark.parametrize("sport", SPORTS)
def test_temporal_ordering_holds_on_every_row(sport):
    f = build_features(synthetic_games(sport), sport)
    assert (f["as_of_utc"] < f["start_utc"]).all()
    seen = f.filter(pl.col("last_input_utc").is_not_null())
    assert seen.height and (seen["last_input_utc"] < seen["as_of_utc"]).all()


def test_live_build_ignores_results_after_now():
    games = synthetic_games("nba")
    now = games["start_utc"][games.height // 2] - timedelta(hours=1)
    known = games.with_columns(
        pl.when(pl.col("completed_at") >= now).then(None).otherwise(pl.col(c)).alias(c) for c in OUTCOMES)
    upcoming = pl.col("start_utc") > now
    leaky = build_features(games, "nba", now_utc=now).filter(upcoming)
    clean = build_features(known, "nba", now_utc=now).filter(upcoming)
    # Result-availability counters may differ; every model input and rating must not.
    assert_bit_identical(leaky.drop("stale_prior_games"), clean.drop("stale_prior_games"))
    assert (leaky["as_of_utc"] == now).all()


def test_market_and_outcome_columns_are_refused():
    assert_feature_columns(FEATURE_COLUMNS)
    for bad in ("p_market", "dk_p_home", "kalshi_mid", "home_moneyline", "ml_home", "p_home_devig", "home_score"):
        with pytest.raises(ValueError, match="may not be model inputs"):
            assert_feature_columns((*FEATURE_COLUMNS, bad))


def test_walk_forward_predictions_ignore_future_labels(monkeypatch):
    """End to end: corrupt the last blocks' results and earlier predictions must not move by one bit."""
    monkeypatch.setitem(ladder.PARAMS, "catboost", {**ladder.PARAMS["catboost"], "iterations": 15, "thread_count": 1})
    monkeypatch.setitem(ladder.PARAMS, "xgboost", {**ladder.PARAMS["xgboost"], "n_estimators": 15, "n_jobs": 1})
    games = synthetic_games("nba", seasons=(2023, 2024))  # 2024 is a scored season, 2023 is training only
    test = games.filter(pl.col("season") == 2024)
    cutoff = test["completed_at"].sort()[int(test.height * 0.6)]

    def predict(frame):
        return ladder.walk_forward(with_outcomes(build_features(frame, "nba"), frame), "nba")

    base, new = predict(games), predict(corrupt_future(games, cutoff))
    cols = ["game_uid", *(f"p_{r}" for r in ladder.RUNGS)]
    # Blocks are refitted at their first freeze, so compare rows whose features predate the cutoff.
    past = pl.col("as_of_utc") <= cutoff
    assert_bit_identical(base.filter(past).select(cols), new.filter(past).select(cols))
    assert not base.filter(~past)["p_elo"].equals(new.filter(~past)["p_elo"])


@needs_feeds
@pytest.mark.parametrize("sport", ["nba", "cfb"])
def test_real_files_with_mutated_future_scores(sport, tmp_path):
    """Mutate scores inside copies of the real Parquet files, then rebuild through the real loader."""
    for f in paths.HIST.glob("*.parquet"):
        shutil.copy2(f, tmp_path / f.name)
    cutoff = "2025-11-15T00:00"
    schedule, box = (("nba_schedule_2026", "nba_team_box_2026") if sport == "nba" else
                     ("cfb_schedules_2025", "team_box_2025"))
    scores = ("home_score", "away_score") if sport == "nba" else ("home_points", "away_points")
    path = tmp_path / f"{schedule}.parquet"
    raw = pl.read_parquet(path)
    late = pl.col("start_date").str.slice(0, 16) >= cutoff
    raw.with_columns(pl.when(late).then(pl.lit(v)).otherwise(pl.col(c)).cast(raw.schema[c]).alias(c)
                     for c, v in zip(scores, (7, 201), strict=True)).write_parquet(path)
    late_ids = raw.filter(late)["game_id"].to_list()
    stats = pl.read_parquet(tmp_path / f"{box}.parquet")
    column = "field_goals_attempted" if sport == "nba" else "totalYards"
    stats.with_columns(pl.when(pl.col("game_id").is_in(late_ids)).then(pl.lit("99").cast(stats.schema[column]))
                       .otherwise(column).alias(column)).write_parquet(tmp_path / f"{box}.parquet")

    base = build_features(load_games(sport), sport)
    new = build_features(load_games(sport, tmp_path), sport)
    past = pl.col("start_utc") <= pl.lit(cutoff).str.to_datetime("%Y-%m-%dT%H:%M", time_zone="UTC")
    assert base.filter(past).height > 2000
    assert_bit_identical(base.filter(past), new.filter(past))
    assert not base.filter(~past)["elo_diff"].equals(new.filter(~past)["elo_diff"])
