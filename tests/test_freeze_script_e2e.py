"""End-to-end dry-run of the freeze CLI (``python -m src.freeze_v2``) for every sport.

Builds a small self-contained fixture in a temp root and runs the real command as a subprocess
with ``--source saved`` and no ``--official``. Nothing touches the repository's freeze/ or feeds.
"""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl
import pytest

from src import freeze_v2 as fz
from src.team_xref import SERIES, TEAMS, Team

ROOT = Path(__file__).resolve().parent.parent
DAY = "2099-01-15"
START_UTC = "2099-01-15T19:00:00Z"
TARGET_ID = 999999001
ET = ZoneInfo("America/New_York")


def _history(sport: str, rng: random.Random) -> tuple[list[dict], list[Team]]:
    teams = list(TEAMS[sport][:12])
    skill = {t.key: rng.uniform(-1, 1) for t in teams}
    rows, gid = [], 900000
    for season in (2024, 2025):
        day = (datetime(season, 9, 5, 19, tzinfo=UTC) if sport == "nfl"
               else datetime(season - 1, 10, 20, 19, tzinfo=UTC))
        for _round in range(36):
            order = teams[:]
            rng.shuffle(order)
            for i in range(0, len(order), 2):
                home, away = order[i], order[i + 1]
                start = day + timedelta(minutes=30 * rng.randrange(0, 8))
                edge = skill[home.key] - skill[away.key]
                if sport == "nba":
                    hs = round(110 + 8 * edge + 2.5 + rng.gauss(0, 9))
                    as_ = round(110 - 8 * edge + rng.gauss(0, 9))
                    hs, as_ = max(85, min(135, hs)), max(85, min(135, as_))
                elif sport == "nfl":
                    hs = round(22 + 4 * edge + 2.5 + rng.gauss(0, 8))
                    as_ = round(22 - 4 * edge + rng.gauss(0, 8))
                    hs, as_ = max(0, min(50, hs)), max(0, min(50, as_))
                elif sport == "cfb":
                    hs = round(28 + 7 * edge + 3 + rng.gauss(0, 10))
                    as_ = round(28 - 7 * edge + rng.gauss(0, 10))
                    hs, as_ = max(0, min(70, hs)), max(0, min(70, as_))
                else:
                    hs = round(72 + 8 * edge + 2 + rng.gauss(0, 9))
                    as_ = round(72 - 8 * edge + rng.gauss(0, 9))
                    hs, as_ = max(45, min(100, hs)), max(45, min(100, as_))
                if hs == as_ and sport != "nfl":
                    hs += 1
                rows.append({"game_id": gid, "season": season, "start": start,
                             "home": home, "away": away, "hs": hs, "as": as_})
                gid += 1
            day += timedelta(days=rng.choice([1, 2, 2]))
    return rows, teams


def _write_nfl(home: Team, away: Team, hist: list[dict], root: Path) -> None:
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    rows = []
    for i, g in enumerate(hist):
        t = g["start"].astimezone(ET)
        rows.append({
            "game_id": f"{g['season']}_h{i}", "season": g["season"], "game_type": "REG", "week": 1,
            "gameday": t.strftime("%Y-%m-%d"), "gametime": t.strftime("%H:%M"), "away_team": g["away"].stats,
            "away_score": g["as"], "home_team": g["home"].stats, "home_score": g["hs"], "location": "Home",
            "result": g["hs"] - g["as"], "total": g["hs"] + g["as"], "overtime": 0, "espn": g["game_id"],
        })
    t = datetime.fromisoformat(START_UTC.replace("Z", "+00:00")).astimezone(ET)
    rows.append({
        "game_id": "2099_target", "season": 2099, "game_type": "REG", "week": 1,
        "gameday": t.strftime("%Y-%m-%d"), "gametime": t.strftime("%H:%M"), "away_team": away.stats,
        "away_score": None, "home_team": home.stats, "home_score": None, "location": "Home",
        "result": None, "total": None, "overtime": 0, "espn": TARGET_ID,
    })
    pl.DataFrame(rows).write_csv(data / "nfl_games.csv")


def _write_nba(home: Team, away: Team, hist: list[dict], hist_dir: Path) -> None:
    sched, box = [], []
    for g in hist:
        sched.append({
            "game_id": g["game_id"], "season": g["season"], "start_date": g["start"].strftime("%Y-%m-%dT%H:%MZ"),
            "neutral_site": False, "home_id": int(g["home"].espn_id), "away_id": int(g["away"].espn_id),
            "home_score": g["hs"], "away_score": g["as"], "status_type_completed": True,
            "status_type_name": "STATUS_FINAL", "time_valid": True,
        })
        for team, score, side in ((g["home"], g["hs"], "home"), (g["away"], g["as"], "away")):
            box.append({"game_id": g["game_id"], "team_id": int(team.espn_id), "field_goals_attempted": 85,
                        "free_throws_attempted": 20, "offensive_rebounds": 10, "turnovers": 15,
                        "team_home_away": side, "team_score": score})
    sched.append({
        "game_id": TARGET_ID, "season": 2099, "start_date": START_UTC, "neutral_site": False,
        "home_id": int(home.espn_id), "away_id": int(away.espn_id), "home_score": 0, "away_score": 0,
        "status_type_completed": False, "status_type_name": "STATUS_SCHEDULED", "time_valid": True,
    })
    for team, side in ((home, "home"), (away, "away")):
        box.append({"game_id": TARGET_ID, "team_id": int(team.espn_id), "field_goals_attempted": 85,
                    "free_throws_attempted": 20, "offensive_rebounds": 10, "turnovers": 15,
                    "team_home_away": side, "team_score": 0})
    pl.DataFrame(sched).write_parquet(hist_dir / "nba_schedule_2099.parquet")
    pl.DataFrame(box).write_parquet(hist_dir / "nba_team_box_2099.parquet")


def _write_cfb(home: Team, away: Team, hist: list[dict], hist_dir: Path) -> None:
    sched, box = [], []
    for g in hist:
        sched.append({
            "game_id": g["game_id"], "season": g["season"],
            "start_date": g["start"].strftime("%Y-%m-%dT%H:%M:%S.000Z"), "start_time_tbd": False,
            "neutral_site": False, "completed": True, "home_id": int(g["home"].espn_id),
            "away_id": int(g["away"].espn_id), "home_points": g["hs"], "away_points": g["as"],
            "home_division": "fbs", "away_division": "fbs", "fbs_game": True,
            "home_conference": "SEC", "away_conference": "SEC",
        })
        for team in (g["home"], g["away"]):
            box.append({"game_id": g["game_id"], "team_id": int(team.espn_id), "totalYards": "400",
                        "rushingAttempts": "30", "completionAttempts": "20/30"})
    sched.append({
        "game_id": TARGET_ID, "season": 2099, "start_date": START_UTC, "start_time_tbd": False,
        "neutral_site": False, "completed": False, "home_id": int(home.espn_id), "away_id": int(away.espn_id),
        "home_points": None, "away_points": None, "home_division": "fbs", "away_division": "fbs",
        "fbs_game": True, "home_conference": "SEC", "away_conference": "SEC",
    })
    for team in (home, away):
        box.append({"game_id": TARGET_ID, "team_id": int(team.espn_id), "totalYards": "400",
                    "rushingAttempts": "30", "completionAttempts": "20/30"})
    pl.DataFrame(sched).write_parquet(hist_dir / "cfb_schedules_2099.parquet")
    pl.DataFrame(box).write_parquet(hist_dir / "team_box_2099.parquet")


def _write_ncaam(home: Team, away: Team, hist: list[dict], hist_dir: Path) -> None:
    sched, box = [], []
    for g in hist:
        sched.append({
            "game_id": g["game_id"], "season": g["season"], "start_date": g["start"].strftime("%Y-%m-%dT%H:%MZ"),
            "neutral_site": False, "home_id": int(g["home"].espn_id), "away_id": int(g["away"].espn_id),
            "home_score": g["hs"], "away_score": g["as"], "home_conference_id": 1, "away_conference_id": 1,
            "status_type_completed": True, "status_type_name": "STATUS_FINAL", "time_valid": True,
            "status_period": 2.0,
        })
        for score, side in ((g["hs"], "home"), (g["as"], "away")):
            box.append({"game_id": g["game_id"], "team_home_away": side, "team_score": score,
                        "field_goals_attempted": 60, "field_goals_made": 25,
                        "three_point_field_goals_made": 8, "three_point_field_goals_attempted": 22,
                        "free_throws_attempted": 15, "free_throws_made": 12,
                        "offensive_rebounds": 10, "defensive_rebounds": 25, "turnovers": 12})
    sched.append({
        "game_id": TARGET_ID, "season": 2099, "start_date": START_UTC, "neutral_site": False,
        "home_id": int(home.espn_id), "away_id": int(away.espn_id), "home_score": 0, "away_score": 0,
        "home_conference_id": 1, "away_conference_id": 1, "status_type_completed": False,
        "status_type_name": "STATUS_SCHEDULED", "time_valid": True, "status_period": 2.0,
    })
    for side in ("home", "away"):
        box.append({"game_id": TARGET_ID, "team_home_away": side, "team_score": 0,
                    "field_goals_attempted": 60, "field_goals_made": 25,
                    "three_point_field_goals_made": 8, "three_point_field_goals_attempted": 22,
                    "free_throws_attempted": 15, "free_throws_made": 12,
                    "offensive_rebounds": 10, "defensive_rebounds": 25, "turnovers": 12})
    pl.DataFrame(sched).write_parquet(hist_dir / "mbb_schedule_2099.parquet")
    pl.DataFrame(box).write_parquet(hist_dir / "mbb_team_box_2099.parquet")


def _write_feeds(sport: str, home: Team, away: Team, feeds: Path) -> None:
    feeds.mkdir(parents=True, exist_ok=True)
    start = datetime.fromisoformat(START_UTC.replace("Z", "+00:00"))
    tail = f"{start:%y}{start:%b}".upper() + f"{start:%d}{away.kalshi}{home.kalshi}"
    event_ticker = f"{SERIES[sport]}-{tail}"

    def market(team: Team, bid: float, ask: float) -> dict:
        return {"event_ticker": event_ticker, "ticker": f"{event_ticker}-{team.kalshi}",
                "yes_bid_dollars": f"{bid:.2f}", "yes_ask_dollars": f"{ask:.2f}",
                "last_price_dollars": f"{(bid + ask) / 2:.2f}", "open_interest_fp": "100"}

    (feeds / f"k_{SERIES[sport]}.json").write_text(
        json.dumps({"markets": [market(home, 0.54, 0.56), market(away, 0.44, 0.46)]}))
    event = {
        "id": str(TARGET_ID), "date": START_UTC, "status": {"type": {"state": "pre"}},
        "competitions": [{
            "neutralSite": False,
            "competitors": [
                {"homeAway": "home", "id": str(home.espn_id), "team": {"conferenceId": "1"}},
                {"homeAway": "away", "id": str(away.espn_id), "team": {"conferenceId": "1"}},
            ],
            "odds": [{"provider": {"name": "DraftKings"}, "moneyline": {
                "home": {"close": {"odds": "-150"}}, "away": {"close": {"odds": "130"}}}}],
        }],
    }
    espn_path = feeds / "espn_daily.json"
    daily = json.loads(espn_path.read_text()) if espn_path.exists() else {}
    daily.setdefault(sport, {})[DAY] = [200, {"events": [event]}]
    espn_path.write_text(json.dumps(daily))


@pytest.mark.parametrize(("sport", "model_version"), [
    ("nfl", "v1"), ("nba", "v1"), ("cfb", "v2b_full"), ("ncaam", "v2b_full"),
])
def test_freeze_script_end_to_end_each_sport_dry_run(tmp_path, sport, model_version):
    root, feeds, hist_dir = tmp_path / "root", tmp_path / "feeds", tmp_path / "hist"
    root.mkdir()
    hist_dir.mkdir()
    hist, teams = _history(sport, random.Random(42))
    home, away = teams[0], teams[1]
    if sport == "nfl":
        _write_nfl(home, away, hist, root)
    else:
        {"nba": _write_nba, "cfb": _write_cfb, "ncaam": _write_ncaam}[sport](home, away, hist, hist_dir)
    _write_feeds(sport, home, away, feeds)
    env = {
        **os.environ, "GAUNTLET_ROOT": str(root), "GAUNTLET_FEEDS": str(feeds),
        "GAUNTLET_HIST": str(hist_dir), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(ROOT),
    }
    proc = subprocess.run(
        [sys.executable, "-m", "src.freeze_v2", "--date", DAY, "--sports", sport, "--source", "saved"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=180, check=False)
    assert proc.returncode == 0, proc.stdout[-2000:] + "\n" + proc.stderr[-2000:]
    assert "frozen=1 missed=[]" in proc.stdout
    runs = list((root / "artifacts" / "dry_run" / DAY).glob("*"))
    assert len(runs) == 1
    freeze_path, = runs[0].glob(f"{sport}-{TARGET_ID}.json")
    doc = fz.verify_receipt(freeze_path)
    assert doc["mode"] == "dry_run" and doc["sport"] == sport
    assert doc["game_id"] == f"{sport}-{TARGET_ID}"
    assert doc["home"] == home.espn and doc["away"] == away.espn
    assert doc["model_version"] == model_version
    assert set(doc["p_home"]) == {"home", "elo", "ridge", "catboost", "xgboost", "ensemble"}
    assert all(0 < p < 1 for p in doc["p_home"].values())
    assert doc["market_snapshot"]["read_only"] is True
    assert (runs[0] / "manifest.json").exists() and (runs[0] / "PREVIEW.md").exists()
    assert not (root / "freeze").exists()
