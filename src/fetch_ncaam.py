"""Download the free NCAA men's basketball inputs: season files, archived moneylines, and the holiday slate.

    uv run python -m src.fetch_ncaam            # season files, odds for scored seasons, slate snapshot
    uv run python -m src.fetch_ncaam --odds     # odds only (resumable)

Prices are a read-only benchmark. They are kept in their own file and never reach a feature table.
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import polars as pl

from src import paths
from src.fetch_odds import LEAGUE, URL, parse_items

RELEASE = "https://github.com/sportsdataverse/sportsdataverse-data/releases/download"
FILES = {"mbb_schedule": "espn_mens_college_basketball_schedules/mbb_schedule_{y}.parquet",
         "mbb_team_box": "espn_mens_college_basketball_team_boxscores/team_box_{y}.parquet"}
SEASONS = (2023, 2024, 2025, 2026, 2027)
SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2/markets"
RAW = paths.ODDS / "raw_ncaam.jsonl"
LINES = paths.ODDS / "ncaam_moneylines.parquet"
SLATE = paths.ODDS.parent / "ncaam_holiday_slate.csv"


def download() -> None:
    """Season files. NBA box scores use the same upstream name, so the local copy is prefixed with mbb_."""
    with httpx.Client(timeout=60, follow_redirects=True) as client:
        for prefix, template in FILES.items():
            for y in SEASONS:
                body = client.get(f"{RELEASE}/{template.format(y=y)}").raise_for_status().content
                if body[:4] != b"PAR1":
                    raise ValueError(f"{prefix} {y} is not a Parquet file")
                (paths.HIST / f"{prefix}_{y}.parquet").write_bytes(body)


def _fetch(client: httpx.Client, game_id: int) -> dict[str, Any] | None:
    for attempt in range(4):
        try:
            resp = client.get(URL.format(lg=LEAGUE["ncaam"], g=game_id))
            if resp.status_code in (200, 404):
                items = resp.json().get("items", []) if resp.status_code == 200 else []
                # ``listed`` counts books with any line, so games with a spread but no moneyline are visible.
                return {"game_id": game_id, "listed": len(items), "rows": parse_items(game_id, "ncaam", items)}
        except (httpx.HTTPError, ValueError):
            pass
        time.sleep(1.0 * 2**attempt)
    return None


def backfill(game_ids: list[int], workers: int = 64, budget_s: float = 420.0) -> dict[str, int]:
    """Fetch odds with a hard time budget. Finished games are cached; anything left is reported, not hidden."""
    done = {json.loads(line)["game_id"] for line in RAW.open()} if RAW.exists() else set()
    todo = [g for g in game_ids if g not in done]
    deadline, lock, failed = time.monotonic() + budget_s, threading.Lock(), 0
    limits = httpx.Limits(max_connections=workers, max_keepalive_connections=workers)
    with httpx.Client(timeout=20, limits=limits) as client, RAW.open("a") as out, ThreadPoolExecutor(workers) as pool:
        def one(game_id: int) -> bool:
            if time.monotonic() > deadline:
                return False
            rec = _fetch(client, game_id)
            if rec is None:
                return False
            with lock:
                out.write(json.dumps(rec) + "\n")
            return True
        failed = sum(not ok for ok in pool.map(one, todo))
    return {"requested": len(game_ids), "cached_before": len(done), "missing_after": failed}


def consolidate() -> int:
    rows = [r for line in RAW.open() for r in json.loads(line)["rows"]]
    frame = pl.DataFrame(rows, infer_schema_length=None).unique().sort("game_id", "book", "ml_home", "ml_away")
    frame.write_parquet(LINES)
    return frame.height


def snapshot_slate(first: date, last: date) -> pl.DataFrame:
    """Upcoming ESPN games (every D-I team's games, groups=50) with any Kalshi winner market on the same day."""
    rows: list[dict[str, Any]] = []
    with httpx.Client(timeout=30) as client:
        for i in range((last - first).days + 1):
            day = first + timedelta(days=i)
            query = {"groups": "50", "limit": "500", "dates": f"{day:%Y%m%d}"}
            for e in client.get(SCOREBOARD, params=query).raise_for_status().json().get("events", []):
                comp = e["competitions"][0]
                side = {c["homeAway"]: c["team"] for c in comp["competitors"]}
                rows.append({"game_id": int(e["id"]), "et_date": str(day), "start_utc": e["date"],
                             "status": e["status"]["type"]["name"], "neutral": bool(comp.get("neutralSite")),
                             "home": side["home"].get("displayName"), "away": side["away"].get("displayName"),
                             "home_conf": side["home"].get("conferenceId"),
                             "away_conf": side["away"].get("conferenceId"),
                             "espn_priced": bool(comp.get("odds"))})
    frame = pl.DataFrame(rows, infer_schema_length=None).unique("game_id").sort("start_utc", "game_id")
    frame = frame.with_columns(snapshot_utc=pl.lit(f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}"))
    frame.write_csv(SLATE)
    return frame


def kalshi_events() -> list[str]:
    """Open KXNCAAMBGAME event tickers."""
    out: set[str] = set()
    cursor = ""
    with httpx.Client(timeout=30) as client:
        while True:
            query = {"series_ticker": "KXNCAAMBGAME", "status": "open", "limit": "1000", "cursor": cursor}
            page = client.get(KALSHI, params=query).raise_for_status().json()
            out |= {m["event_ticker"] for m in page.get("markets", [])}
            cursor = page.get("cursor") or ""
            if not cursor:
                return sorted(out)


def main() -> None:
    from src.features import CONFIG, load_games

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--odds", action="store_true", help="only fetch odds")
    args = parser.parse_args()
    if not args.odds:
        download()
        slate = snapshot_slate(date(2026, 12, 28), date(2027, 1, 5))
        print("slate", slate.height, "kalshi open events", len(kalshi_events()))
    games = load_games("ncaam").filter(pl.col("eligible") & pl.col("home_score").is_not_null()
                                       & pl.col("season").is_in(CONFIG["ncaam"].test_seasons))
    print(backfill([int(u.split("-")[1]) for u in games["game_uid"]]), "rows", consolidate())


if __name__ == "__main__":
    main()
