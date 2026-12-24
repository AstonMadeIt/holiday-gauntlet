"""Adversarial leakage tests: change the future and require the past to be bit-for-bit identical."""

from __future__ import annotations

import shutil
from datetime import timedelta

import numpy as np
import polars as pl
import pytest
from conftest import needs_feeds, synthetic_games

from src import ladder, ladder_v2, paths
from src.ablation_v2 import SPORTS as V2_SPORTS  # test_ncaam.py holds the same tests for NCAAM
from src.features import FEATURE_COLUMNS, FREEZE_LEAD, assert_feature_columns, build_features, load_games, with_outcomes
from src.features_v2 import EPA_METRICS, FOUR, STATS_LAG, build_v2, load_conferences, load_stats, v2_columns
from src.fetch_nfl_epa import TEAM_EPA, aggregate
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


# --- v2 features -----------------------------------------------------------------------------------

METRICS = {"nba": FOUR, "nfl": EPA_METRICS, "cfb": ("ypp",)}


def synthetic_stats(games: pl.DataFrame, sport: str, seed: int = 3) -> pl.DataFrame:
    rng = np.random.default_rng(seed)
    return games.select("game_uid").with_columns(
        pl.Series(f"{s}_{m}", rng.normal(0.5, 0.1, games.height)) for s in ("home", "away") for m in METRICS[sport])


def synthetic_conferences(games: pl.DataFrame) -> dict[tuple[int, str], str]:
    teams = sorted({*games["home_key"], *games["away_key"]})
    return {(s, t): "ABC"[i % 3] for s in games["season"].unique() for i, t in enumerate(teams)}


def corrupt_stats(stats: pl.DataFrame, games: pl.DataFrame, hit: pl.Expr, seed: int = 0) -> pl.DataFrame:
    """Wild box scores for every game matching ``hit``."""
    rng = np.random.default_rng(seed)
    ids = games.filter(hit)["game_uid"].to_list()
    return stats.with_columns(
        pl.when(pl.col("game_uid").is_in(ids)).then(pl.Series(rng.uniform(-9, 9, stats.height))).otherwise(pl.col(c))
        .alias(c) for c in stats.columns if c != "game_uid")


@pytest.mark.parametrize("sport", V2_SPORTS)
@pytest.mark.parametrize("quantile", [0.1, 0.5, 0.9])
def test_v2_future_perturbation_leaves_past_rows_bit_identical(sport, quantile):
    games = synthetic_games(sport)
    stats, conf = synthetic_stats(games, sport), synthetic_conferences(games)
    cutoff = games["completed_at"].sort()[int(quantile * games.height)]
    late = pl.col("completed_at") >= cutoff
    base = build_v2(games, stats, sport, conf)
    new = build_v2(corrupt_future(games, cutoff), corrupt_stats(stats, games, late), sport, conf)
    past = pl.col("as_of_utc") <= cutoff
    assert_bit_identical(base.filter(past), new.filter(past))
    # Positive control, column by column: a feature that never moves would make this test worthless.
    # Conference strength is exactly zero, before and after, when both teams share a conference.
    after = pl.col("as_of_utc") > cutoff + timedelta(days=4)
    for c in v2_columns(sport):
        assert (base.filter(after)[c] != new.filter(after)[c]).mean() > (0.6 if c == "conf_srs_diff" else 0.9), c


@pytest.mark.parametrize("sport", V2_SPORTS)
def test_v2_deleting_the_future_changes_nothing(sport):
    games = synthetic_games(sport)
    stats, conf = synthetic_stats(games, sport), synthetic_conferences(games)
    cutoff = games["start_utc"][games.height // 2]
    late = pl.col("completed_at") >= cutoff
    unplayed = games.with_columns(pl.when(late).then(None).otherwise(pl.col(c)).alias(c) for c in OUTCOMES)
    kept = stats.filter(pl.col("game_uid").is_in(games.filter(~late)["game_uid"].to_list()))
    past = pl.col("as_of_utc") <= cutoff
    assert_bit_identical(build_v2(games, stats, sport, conf).filter(past),
                         build_v2(unplayed, kept, sport, conf).filter(past))


@pytest.mark.parametrize("sport", V2_SPORTS)
def test_v2_game_never_sees_itself_or_overlapping_games(sport):
    games = synthetic_games(sport, seasons=(2025,), rounds=12)
    stats, conf = synthetic_stats(games, sport), synthetic_conferences(games)
    base = build_v2(games, stats, sport, conf)
    for row in base.sample(12, seed=1).iter_rows(named=True):
        hit = pl.col("completed_at") >= row["as_of_utc"]
        changed = games.with_columns(pl.when(hit).then(999.0).otherwise(pl.col(c)).alias(c) for c in OUTCOMES)
        only = pl.col("game_uid") == row["game_uid"]
        new = build_v2(changed, corrupt_stats(stats, games, hit), sport, conf)
        assert_bit_identical(base.filter(only), new.filter(only))


@pytest.mark.parametrize("sport", V2_SPORTS)
def test_v2_box_scores_wait_for_publication(sport):
    """Stats of a finished game stay invisible until ``STATS_LAG`` has passed, including at the exact instant."""
    games = synthetic_games(sport, seasons=(2025,), rounds=12)
    stats, conf = synthetic_stats(games, sport), synthetic_conferences(games)
    now = games["completed_at"].sort()[games.height // 2] + STATS_LAG
    unpublished = pl.col("completed_at") + STATS_LAG >= now
    base = build_v2(games, stats, sport, conf, now_utc=now)
    new = build_v2(games, corrupt_stats(stats, games, unpublished), sport, conf, now_utc=now)
    assert games.filter(unpublished & (pl.col("completed_at") < now)).height > 0
    assert_bit_identical(base, new)


def test_v2_column_names_contain_no_market_or_outcome_tokens():
    for sport in SPORTS:
        assert_feature_columns(v2_columns(sport))
        assert set(v2_columns(sport)).isdisjoint(FEATURE_COLUMNS)


def test_margin_residual_elo_penalises_a_win_that_underperforms():
    games = synthetic_games("nfl", seasons=(2025,), rounds=1, teams=4).head(2)
    home, away = games["home_key"][0], games["away_key"][0]
    third = games.head(1).with_columns(game_uid=pl.lit("nfl-next"), start_utc=pl.col("start_utc") + timedelta(days=7),
                                       completed_at=pl.col("completed_at") + timedelta(days=7))
    def edge(margin):
        first = games.head(1).with_columns(home_prior=pl.lit(1800.0), neutral=pl.lit(True), home_score=20.0 + margin,
                                           away_score=pl.lit(20.0))
        both = pl.concat([first, third.with_columns(home_prior=pl.lit(1800.0), neutral=pl.lit(True))])
        return build_v2(both, synthetic_stats(both, "nfl"), "nfl")["mre_diff"].to_list()

    assert home != away
    before, after = edge(2.0)  # favoured by 12, wins by 2
    assert before == pytest.approx(12.0) and after < before
    assert edge(20.0)[1] > before
    assert edge(-1.0)[1] < after


def test_epa_filters_drop_garbage_time_fumbles_and_kneels():
    good = {"game_id": "g", "season": 2025, "posteam": "KC", "pass": 1.0, "rush": 0.0, "epa": 0.5, "wp": 0.5,
            "success": 1.0, "fumble": 0.0, "two_point_attempt": 0.0, "qb_kneel": 0.0, "qb_spike": 0.0}
    rows = [good] * 10 + [{**good, "epa": -50.0, **bad} for bad in (
        {"wp": 0.99}, {"wp": 0.01}, {"fumble": 1.0}, {"two_point_attempt": 1.0}, {"qb_kneel": 1.0}, {"qb_spike": 1.0},
        {"pass": 0.0})]
    out = aggregate(pl.DataFrame(rows)).row(0, named=True)
    assert out["n_pass"] == 10 and out["epa_pass"] == 0.5 and out["sr_pass"] == 1.0 and out["epa_rush"] is None


def test_margin_arms_ignore_future_labels(monkeypatch):
    """End to end through both v2 arms: later results must not move an earlier probability by one bit."""
    monkeypatch.setitem(ladder.PARAMS, "catboost", {**ladder.PARAMS["catboost"], "iterations": 15, "thread_count": 1})
    monkeypatch.setitem(ladder.PARAMS, "xgboost", {**ladder.PARAMS["xgboost"], "n_estimators": 15, "n_jobs": 1})
    games = synthetic_games("nba", seasons=(2023, 2024))
    stats = synthetic_stats(games, "nba")
    test = games.filter(pl.col("season") == 2024)
    cutoff = test["completed_at"].sort()[int(test.height * 0.6)]

    def predict(g, s):
        extra = build_v2(g, s, "nba").select("game_uid", *v2_columns("nba"))
        return ladder_v2.walk_forward_arms(with_outcomes(build_features(g, "nba").join(extra, on="game_uid"), g), "nba")

    base = predict(games, stats)
    new = predict(corrupt_future(games, cutoff), corrupt_stats(stats, games, pl.col("completed_at") >= cutoff))
    cols = ["game_uid", *(c for c in base.columns if "__" in c)]
    past = pl.col("as_of_utc") <= cutoff
    assert_bit_identical(base.filter(past).select(cols), new.filter(past).select(cols))
    for c in cols[1:]:
        assert not base.filter(~past)[c].equals(new.filter(~past)[c]), c


def test_margin_blocks_match_the_v1_schedule(monkeypatch):
    seen = []
    def spy(train, sport):
        seen.append(train["game_uid"].to_list())
        raise StopIteration

    games = synthetic_games("nba", seasons=(2023, 2024))
    table = with_outcomes(build_features(games, "nba"), games)
    monkeypatch.setattr(ladder, "fit_ladder", spy)
    with pytest.raises(StopIteration):
        ladder.walk_forward(table, "nba")
    schedule = ladder_v2.blocks(table, "nba")
    assert schedule[0][0]["game_uid"].to_list() == seen[0]
    assert sum(b.height for _, b in schedule) == table.filter(pl.col("season") == 2024)["home_win"].count()


@needs_feeds
@pytest.mark.parametrize("sport", V2_SPORTS)
def test_v2_real_files_with_mutated_future(sport, tmp_path):
    """Corrupt scores and box scores in the real history after a date, going through the real loaders."""
    games, conf = load_games(sport), load_conferences(sport)
    cutoff = pl.lit("2025-11-15T00:00").str.to_datetime("%Y-%m-%dT%H:%M", time_zone="UTC")
    late = pl.col("start_utc") >= cutoff
    ids = [g.split("-", 1)[1] for g in games.filter(late)["game_uid"]]
    bad = corrupt_future(games, games.filter(late)["completed_at"].min())
    if sport == "nba":
        for f in paths.HIST.glob("nba_team_box_20*.parquet"):
            box = pl.read_parquet(f)
            hit = pl.col("game_id").cast(pl.String).is_in(ids)
            wild = {"field_goals_made": 70, "field_goals_attempted": 90, "three_point_field_goals_made": 40,
                    "free_throws_made": 60, "turnovers": 1, "offensive_rebounds": 3, "defensive_rebounds": 1}
            box.with_columns(pl.when(hit).then(pl.lit(v)).otherwise(pl.col(c)).cast(box.schema[c]).alias(c)
                             for c, v in wild.items()).write_parquet(tmp_path / f.name)
        stats = load_stats("nba", bad, tmp_path)
    elif sport == "nfl":
        epa = pl.read_parquet(TEAM_EPA)
        hit = (pl.col("season") > 2025) | ((pl.col("season") == 2025) & (pl.col("game_id").str.slice(5, 2) >= "11"))
        stats = load_stats("nfl", bad, epa=epa.with_columns(
            pl.when(hit).then(pl.lit(5.0)).otherwise(pl.col(m)).alias(m) for m in EPA_METRICS))
    else:
        stats = load_stats("cfb", bad)
    base, new = build_v2(games, load_stats(sport, games), sport, conf), build_v2(bad, stats, sport, conf)
    # NFL week 11 of 2025 starts on Nov 13, two days before the general cutoff.
    past = pl.col("start_utc") <= (cutoff - pl.duration(days=3) if sport == "nfl" else cutoff)
    assert base.filter(past).height > 2000
    assert_bit_identical(base.filter(past), new.filter(past))
    for c in v2_columns(sport):
        assert not base.filter(~past)[c].equals(new.filter(~past)[c]), c
