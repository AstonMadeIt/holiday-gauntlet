#!/usr/bin/env python3
"""Compute whether a freeze window is open and print the plan (stdlib only, no side effects).

    python3 ops/freeze_window.py [--now ISO] [--within-minutes 30] [--root DIR]

A game is due when it has no freeze/<game_id>.json, its hard stop (start - 10 min) has not
passed, and the hard stop is within the next N minutes. The shell wrapper runs the actual
freeze only when ``action == "freeze"``; official mode requires HG_FREEZE_OFFICIAL=1.
"""
from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

if __package__:
    from .missed_freeze import FREEZE_LEAD_MINUTES, load_slate, parse_now, parse_ts
else:
    from missed_freeze import FREEZE_LEAD_MINUTES, load_slate, parse_now, parse_ts

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
CT = ZoneInfo("America/Chicago")


def plan(root: Path, now: datetime, within_minutes: int = 30) -> dict:
    root = root.resolve()
    horizon = now + timedelta(minutes=within_minutes)
    due = []
    for game in load_slate(root):
        game_id = str(game["game_id"])
        if (root / "freeze" / f"{game_id}.json").exists():
            continue
        start = parse_ts(game["start_utc"])
        hard_stop = start - timedelta(minutes=FREEZE_LEAD_MINUTES)
        if now < hard_stop <= horizon:
            due.append({
                "game_id": game_id,
                "sport": game.get("sport"),
                "away": game.get("away"),
                "home": game.get("home"),
                "start_utc": game["start_utc"],
                "hard_stop_utc": hard_stop.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                "dates": sorted({start.astimezone(CT).date().isoformat(),
                                 hard_stop.astimezone(CT).date().isoformat()}),
            })
    dates = sorted({d for game in due for d in game["dates"]})
    return {
        "schema": "holiday-gauntlet/freeze-window-plan/v1",
        "now_utc": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "within_minutes": within_minutes,
        "action": "freeze" if due else "skip",
        "dates": dates,
        "games": due,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--now", help="ISO timestamp (default: now UTC)")
    parser.add_argument("--within-minutes", type=int, default=30)
    args = parser.parse_args(argv)
    try:
        print(json.dumps(plan(args.root, parse_now(args.now), args.within_minutes), indent=2, sort_keys=True))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", flush=True)
        raise SystemExit(1) from exc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
