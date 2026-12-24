"""Aggregate free nflverse play-by-play into one small team-game efficiency table.

Fifteen seasons are about 310 MB. Only the columns below are read, and the committed result is small, so
the backtest itself never needs the raw files.

Choices, fixed in advance:

* garbage time is dropped using ``wp``, the score-and-clock win probability. nflverse also ships
  ``vegas_wp``, which embeds the closing spread. Using it would smuggle the market into a model input.
* any play with a fumble is dropped, whoever recovered it, because recovery is close to a coin flip;
* two-point tries, kneels and spikes are not scrimmage efficiency and are dropped.

Caveat: nflverse fits its EPA and win-probability models once, on many seasons, and republishes old
seasons. The *plays* are point-in-time but the yardstick is a retrospective vintage.
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import polars as pl

from src import paths
from src.telemetry import RunLogger, sha256_file

URL = "https://github.com/nflverse/nflverse-data/releases/download/pbp/play_by_play_{season}.parquet"
SEASONS = range(2012, 2027)
RAW = paths.HIST / "nfl_pbp"
TEAM_EPA = paths.DATA / "nfl_team_epa.parquet"
WP_LOW, WP_HIGH = 0.05, 0.95
MIN_PLAYS = 8
METRICS = ("epa_pass", "epa_rush", "sr_pass", "sr_rush", "epa_all")


def aggregate(plays: pl.DataFrame | pl.LazyFrame) -> pl.DataFrame:
    """One row per (game, offence) with EPA per play and success rate, by pass and rush."""
    used = plays.lazy().filter(
        ((pl.col("pass") == 1) | (pl.col("rush") == 1)) & pl.col("epa").is_not_null() & pl.col("posteam").is_not_null()
        & pl.col("wp").is_between(WP_LOW, WP_HIGH) & (pl.col("fumble").fill_null(0) == 0)
        & (pl.col("two_point_attempt").fill_null(0) == 0) & (pl.col("qb_kneel") == 0) & (pl.col("qb_spike") == 0))
    kinds = {"pass": pl.col("pass") == 1, "rush": pl.col("pass") != 1}
    aggs = [pl.len().alias("n_all"), pl.col("epa").mean().alias("epa_all")]
    for kind, mask in kinds.items():
        aggs += [mask.sum().alias(f"n_{kind}"), pl.col("epa").filter(mask).mean().alias(f"epa_{kind}"),
                 pl.col("success").filter(mask).mean().alias(f"sr_{kind}")]
    enough = [pl.when(pl.col(f"n_{m.split('_')[1]}") >= MIN_PLAYS).then(pl.col(m).cast(pl.Float64)).alias(m)
              for m in METRICS]
    # Rounding makes the file independent of the order in which threads add the plays up.
    return (used.group_by("game_id", "season", "posteam").agg(aggs).with_columns(enough)
            .with_columns(pl.col(METRICS).round(9))
            .select("game_id", "season", "posteam", "n_all", "n_pass", "n_rush", *METRICS)
            .sort("game_id", "posteam").collect())


def _download(season: int) -> Path:
    target = RAW / f"pbp_{season}.parquet"
    if not target.exists():
        body = httpx.get(URL.format(season=season), timeout=120, follow_redirects=True).raise_for_status().content
        if body[:4] != b"PAR1" or body[-4:] != b"PAR1":
            raise ValueError(f"play-by-play {season} is not a Parquet file")
        target.write_bytes(body)
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="Build data/nfl_team_epa.parquet")
    parser.add_argument("--refresh-current", action="store_true", help="download the latest season again")
    args = parser.parse_args()
    RAW.mkdir(parents=True, exist_ok=True)
    if args.refresh_current:
        (RAW / f"pbp_{SEASONS[-1]}.parquet").unlink(missing_ok=True)
    logger = RunLogger()
    with logger.stage("nfl_epa", "nfl") as rec:
        with ThreadPoolExecutor(8) as pool:
            files = list(pool.map(_download, SEASONS))
        table = pl.concat([aggregate(pl.scan_parquet(f)) for f in files])
        table.write_parquet(TEAM_EPA)
        rec.row_count, rec.extra = table.height, {"sources": {f.name: sha256_file(f) for f in files}}
    print(f"{table.height} team-games -> {TEAM_EPA}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
