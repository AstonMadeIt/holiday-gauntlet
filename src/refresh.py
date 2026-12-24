"""Refresh current-season results from free public sources before a freeze.

sportsdataverse-data republishes NBA, CFB and NCAAM files each morning; nflverse updates after each game.
Files are validated as Parquet and swapped in atomically, so a failed download never damages good
data. Point ``GAUNTLET_HIST`` at the target directory to use it for features.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

import httpx

from src import paths
from src.telemetry import RunLogger, sha256_bytes

_SDV = "https://github.com/sportsdataverse/sportsdataverse-data/releases/download"
SOURCES: dict[str, str] = {
    "nba_schedule_2027.parquet": f"{_SDV}/espn_nba_schedules/nba_schedule_2027.parquet",
    "nba_team_box_2027.parquet": f"{_SDV}/espn_nba_team_boxscores/team_box_2027.parquet",
    "cfb_schedules_2026.parquet": f"{_SDV}/cfb_schedules/cfb_schedules_2026.parquet",
    "team_box_2026.parquet": f"{_SDV}/espn_cfb_team_box/team_box_2026.parquet",
    "mbb_schedule_2027.parquet": f"{_SDV}/espn_mens_college_basketball_schedules/mbb_schedule_2027.parquet",
    "mbb_team_box_2027.parquet": f"{_SDV}/espn_mens_college_basketball_team_boxscores/team_box_2027.parquet",
}
NFL_URL = "https://github.com/nflverse/nfldata/raw/master/data/games.csv"


def _swap(target: Path, body: bytes) -> None:
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_bytes(body)
    os.replace(tmp, target)


def refresh(target: Path, logger: RunLogger) -> None:
    """Seed ``target`` with the saved history once, then overwrite the current-season files."""
    target.mkdir(parents=True, exist_ok=True)
    for saved in paths.HIST.glob("*.parquet"):
        if not (target / saved.name).exists():
            shutil.copy2(saved, target / saved.name)
    with httpx.Client(timeout=60, follow_redirects=True) as client:
        for name, url in SOURCES.items():
            with logger.stage("refresh", extra_file=name) as rec:
                body = client.get(url).raise_for_status().content
                if body[:4] != b"PAR1" or body[-4:] != b"PAR1":
                    raise ValueError(f"{url} did not return a Parquet file")
                rec.input_sha256 = sha256_bytes(body)
                _swap(target / name, body)
        with logger.stage("refresh", "nfl", extra_file="nfl_games.csv") as rec:
            body = client.get(NFL_URL).raise_for_status().content
            if not body.startswith(b"game_id,season"):
                raise ValueError("nflverse games.csv has an unexpected header")
            rec.input_sha256 = sha256_bytes(body)
            _swap(paths.NFL_GAMES_CSV, body)


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh current-season results")
    parser.add_argument("--target", type=Path, default=paths.DATA / "hist")
    refresh(parser.parse_args().target, RunLogger())
    return 0


if __name__ == "__main__":
    sys.exit(main())
