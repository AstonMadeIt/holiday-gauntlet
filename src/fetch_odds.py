"""Backfill historical pre-game moneylines from ESPN's public core odds API (free, no key).

Benchmark data only. Output: ``data/odds/hist_moneylines.parquet``, one row per (game, book).
Live / in-play books are excluded because their stored line is an in-game price, not a closing line.
Resumable: finished games are cached in ``data/odds/raw_<sport>.jsonl``.
"""

from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import polars as pl

from src import paths
from src.team_xref import Sport

LEAGUE = {"nba": "basketball/leagues/nba", "ncaam": "basketball/leagues/mens-college-basketball",
          "cfb": "football/leagues/college-football", "nfl": "football/leagues/nfl"}
URL = "https://sports.core.api.espn.com/v2/sports/{lg}/events/{g}/competitions/{g}/odds?limit=50"
# Prediction sites that republish a book's line, and in-play feeds.
EXCLUDED_BOOKS = ("live", "accuscore", "teamrankings", "numberfire")


def _american(value: Any) -> int | None:
    """Parse an American price from an int, a '+150' string or an ESPN odds object."""
    if isinstance(value, dict):
        value = value.get("american") or value.get("alternateDisplayValue")
    if value is None:
        return None
    text = str(value).strip().upper()
    if text in {"EVEN", "EV"}:
        return 100
    try:
        out = int(float(text))
    except ValueError:
        return None
    return out if abs(out) >= 100 else None


def parse_items(game_id: int, sport: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten one odds payload to book rows; prefer the explicit ``close`` price when present."""
    rows: list[dict[str, Any]] = []
    for item in items:
        name = str(item.get("provider", {}).get("name", ""))
        if any(tag in name.lower() for tag in EXCLUDED_BOOKS):
            continue
        prices: dict[str, int | None] = {}
        for side in ("home", "away"):
            odds = item.get(f"{side}TeamOdds") or {}
            close = _american((odds.get("close") or {}).get("moneyLine"))
            prices[side] = close if close is not None else _american(odds.get("moneyLine"))
        if prices["home"] is None or prices["away"] is None:
            continue
        # ESPN sometimes swaps home/away at neutral sites; keep the id so the join can realign prices.
        ref = str(((item.get("homeTeamOdds") or {}).get("team") or {}).get("$ref", ""))
        match = re.search(r"/teams/(\d+)", ref)
        rows.append({"sport": sport, "game_id": game_id, "book": name,
                     "home_team_id": match.group(1) if match else None,
                     "ml_home": prices["home"], "ml_away": prices["away"]})
    return rows


def _fetch(client: httpx.Client, sport: str, game_id: int) -> dict[str, Any]:
    for attempt in range(4):
        try:
            resp = client.get(URL.format(lg=LEAGUE[sport], g=game_id))
            if resp.status_code == 200:
                return {"game_id": game_id, "rows": parse_items(game_id, sport, resp.json().get("items", []))}
            if resp.status_code == 404:
                return {"game_id": game_id, "rows": []}
        except (httpx.HTTPError, ValueError):
            pass
        time.sleep(1.5 * 2**attempt)
    return {"game_id": game_id, "rows": None}


def backfill(sport: str, game_ids: list[int], workers: int = 8) -> Path:
    """Fetch odds for ``game_ids``, skipping games already cached. Failures are retried next run."""
    cache = paths.ODDS / f"raw_{sport}.jsonl"
    done = {json.loads(line)["game_id"] for line in cache.open()} if cache.exists() else set()
    todo = [g for g in game_ids if g not in done]
    failed = 0
    with httpx.Client(timeout=20) as client, ThreadPoolExecutor(workers) as pool, cache.open("a") as out:
        for i, rec in enumerate(pool.map(lambda g: _fetch(client, sport, g), todo)):
            if rec["rows"] is None:
                failed += 1
            else:
                out.write(json.dumps(rec) + "\n")
            if i % 500 == 0:
                print(sport, i, "/", len(todo), "failed", failed, flush=True)
    print(sport, "done", len(todo), "failed", failed, flush=True)
    return cache


def consolidate() -> int:
    """Merge every cached sport into the single parquet read by ``market.historical_market``."""
    rows = [r for f in sorted(paths.ODDS.glob("raw_*.jsonl")) for line in f.open()
            for r in json.loads(line)["rows"]]
    frame = pl.DataFrame(rows).unique().sort("sport", "game_id", "book")
    frame.write_parquet(paths.ODDS / "hist_moneylines.parquet")
    return frame.height


def main() -> None:
    from src.features import load_games

    # 2022-23 are training-only seasons and never scored, so they need no benchmark.
    seasons: tuple[tuple[Sport, int], ...] = (("cfb", 2024), ("nba", 2024))
    for sport, first in seasons:
        g = load_games(sport).filter(
            pl.col("home_score").is_not_null() & (pl.col("season") >= first) & pl.col("eligible")
        )
        backfill(sport, [int(u.split("-")[1]) for u in g["game_uid"]])
    print("rows", consolidate())


if __name__ == "__main__":
    main()
