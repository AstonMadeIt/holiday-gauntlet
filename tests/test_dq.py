"""Circuit-breaker and telemetry tests."""

from __future__ import annotations

import json
import math
from datetime import timedelta

import polars as pl
import pytest
from conftest import needs_feeds, synthetic_games

from src import dq
from src.features import build_features, load_games
from src.team_xref import SPORTS


@pytest.fixture(scope="module")
def good() -> pl.DataFrame:
    f = build_features(synthetic_games("nba", rounds=10), "nba")
    return f.with_columns(pl.lit(0.5 + 0.01 * i).alias(f"p_{r}") for i, r in enumerate(dq.RUNGS))


def first(frame: pl.DataFrame, column: str, value) -> pl.DataFrame:
    """Set one cell in the first row."""
    return frame.with_row_index("_i").with_columns(
        pl.when(pl.col("_i") == 0).then(value if isinstance(value, pl.Expr) else pl.lit(value))
        .otherwise(pl.col(column)).cast(frame.schema[column]).alias(column)).drop("_i")


def trip(frame, contract, logger) -> dict[str, str]:
    with pytest.raises(dq.DQCircuitBreakerError) as err:
        dq.run_gate(frame, contract, logger)
    return err.value.violations


def test_clean_frame_passes_and_logs(good, logger, tmp_path):
    assert dq.run_gate(good, dq.FREEZE, logger).passed
    good.write_parquet(tmp_path / "f.parquet")
    assert dq.run_gate(tmp_path / "f.parquet", dq.FEATURES, logger).rows == good.height
    events = [json.loads(x) for x in logger.path.read_text().splitlines()]
    assert [e["status"] for e in events] == ["ok", "ok"] and events[0]["row_count"] == good.height


@pytest.mark.parametrize("bad", [0.0, 1.0, -0.2, 1.3, math.nan, math.inf])
def test_bad_probability(good, logger, bad):
    assert "probability:p_ensemble" in trip(first(good, "p_ensemble", bad), dq.FREEZE, logger)


def test_null_probability(good, logger):
    assert "non_null:p_ridge" in trip(first(good, "p_ridge", None), dq.FREEZE, logger)


@pytest.mark.parametrize("shift", [timedelta(0), timedelta(minutes=1)])
def test_as_of_not_before_start(good, logger, shift):
    bad = first(good, "as_of_utc", pl.col("start_utc") + shift)
    assert "temporal:as_of_utc<start_utc" in trip(bad, dq.FREEZE, logger)


def test_input_newer_than_as_of(good, logger):
    assert "temporal:last_input_utc<as_of_utc" in trip(
        first(good, "last_input_utc", pl.col("as_of_utc")), dq.FREEZE, logger)


def test_missing_team_crosswalk(good, logger):
    v = trip(first(good, "home_key", "SEA_SONICS"), dq.FREEZE, logger)
    assert "nba:SEA_SONICS" in v["xref:home_key"]


def test_duplicate_game_uid(good, logger):
    assert "unique:game_uid" in trip(pl.concat([good, good.head(1)]), dq.FREEZE, logger)


def test_wrong_type_missing_column_and_empty(good, logger):
    assert "schema_types" in trip(good.with_columns(pl.col("elo_prob").cast(pl.String)), dq.FEATURES, logger)
    assert "columns_present" in trip(good.drop("p_elo"), dq.FREEZE, logger)
    assert "min_rows" in trip(good.clear(), dq.FREEZE, logger)


def test_every_violation_is_reported_and_logged(good, logger):
    bad = first(first(good, "p_home", 2.0), "away_key", "???")
    assert {"probability:p_home", "xref:away_key"} <= set(trip(bad, dq.FREEZE, logger))
    event = json.loads(logger.path.read_text().splitlines()[-1])
    assert event["status"] == "error" and "DQCircuitBreakerError" in event["error"]
    assert {"run_id", "stage", "sport", "git_sha", "input_sha256", "duration_ms", "row_count"} <= event.keys()
    assert "probability:p_home" in event["extra"]["violations"]


def test_implausible_efficiency_is_caught(logger):
    """Regression: the NBA feed's ``sc_poss`` is second-chance possessions and gave ratings near 800."""
    games = first(synthetic_games("nba", rounds=3), "home_eff", 800.0)
    assert "range:home_eff" in trip(games, dq.games_contract("nba"), logger)


@needs_feeds
@pytest.mark.parametrize("sport", SPORTS)
def test_real_feeds_pass(sport, logger):
    games = load_games(sport)
    dq.run_gate(games, dq.games_contract(sport), logger, sport)
    features = build_features(games, sport)
    if sport == "ncaam":  # the crosswalk is the 2026-27 membership; three teams have left D-I since 2023
        features = features.filter(pl.col("season") == 2027)
    dq.run_gate(features, dq.FEATURES, logger, sport)
