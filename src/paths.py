"""Filesystem layout, overridable through environment variables."""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(os.environ.get("GAUNTLET_ROOT", Path(__file__).resolve().parents[1]))
FEEDS = Path(os.environ.get("GAUNTLET_FEEDS", "/workspace/holiday-feeds"))
HIST = Path(os.environ.get("GAUNTLET_HIST", FEEDS / "hist"))
DATA = ROOT / "data"
ODDS = DATA / "odds"
LOGS = ROOT / "logs"
ARTIFACTS = ROOT / "artifacts"
SLATE_CSV = FEEDS / "holiday_slate.csv"
NFL_GAMES_CSV = DATA / "nfl_games.csv"

for _d in (DATA, ODDS, LOGS, ARTIFACTS):
    _d.mkdir(parents=True, exist_ok=True)
