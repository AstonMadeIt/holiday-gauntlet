"""Shared fixtures. Synthetic data keeps CI self-contained; real-feed tests skip where feeds are absent."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import polars as pl
import pytest

from src import paths
from src.features import CONFIG, GAME_SCHEMA
from src.team_xref import TEAMS, Sport
from src.telemetry import RunLogger

needs_feeds = pytest.mark.skipif(not (paths.HIST / "nba_schedule_2026.parquet").exists(), reason="saved feeds absent")


def synthetic_games(sport: Sport, seasons: tuple[int, ...] = (2024, 2025), rounds: int = 40, teams: int = 12,
                    seed: int = 7) -> pl.DataFrame:
    """Random league with real team keys. Several games overlap each night, some are neutral or ties."""
    rng = np.random.default_rng(seed)
    keys = [t.key for t in TEAMS[sport][:teams]]
    skill = dict(zip(keys, rng.normal(0, 6, teams), strict=True))
    rows, serial = [], 0
    for season in seasons:
        day = datetime(season - 1, 10, 20, 23, 0, tzinfo=UTC)
        for _ in range(rounds):
            order = rng.permutation(keys)
            for i in range(0, teams, 2):
                home, away = str(order[i]), str(order[i + 1])
                start = day + timedelta(minutes=30 * int(rng.integers(0, 8)))
                margin = round(float(skill[home] - skill[away] + 2.5 + rng.normal(0, 12)))
                margin = margin if margin or sport == "nfl" else 1
                base = float(rng.integers(80, 120))
                rows.append({
                    "game_uid": f"{sport}-{serial}", "sport": sport, "season": season, "start_utc": start,
                    "completed_at": start + CONFIG[sport].duration, "home_key": home, "away_key": away,
                    "neutral": bool(rng.random() < 0.05), "home_score": base + margin, "away_score": base,
                    "home_prior": 1500.0, "away_prior": 1500.0, "home_eff": float(rng.normal(110, 8)),
                    "away_eff": float(rng.normal(110, 8)), "eligible": True})
                serial += 1
            day += timedelta(days=int(rng.integers(1, 3)))
    return pl.DataFrame(rows, schema=GAME_SCHEMA).sort("start_utc", "game_uid")


@pytest.fixture
def logger(tmp_path):
    return RunLogger(tmp_path / "runs.jsonl", run_id="test")
