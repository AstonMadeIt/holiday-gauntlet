#!/usr/bin/env python3
"""Compute whether a freeze window is open and print the plan (stdlib only, no side effects).

    python3 ops/freeze_window.py [--now ISO] [--within-minutes 30] [--remote-tags] [--root DIR]

A game is frozen only when the matching ``freeze/<game_id>`` tag exists and was created before
the T-10m hard stop (an untagged freeze file is never frozen). A game is due when it is not
frozen, its hard stop (start - 10 min) has not passed, and the hard stop is within the next N
minutes. The shell wrapper runs the actual freeze only when ``action == "freeze"``; official mode
requires HG_FREEZE_OFFICIAL=1 and a non-admin machine identity.
"""
from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

if __package__:
    from . import frozen
    from .missed_freeze import FREEZE_LEAD_MINUTES, load_slate, parse_now, parse_ts
else:
    import frozen
    from missed_freeze import FREEZE_LEAD_MINUTES, load_slate, parse_now, parse_ts

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
CT = ZoneInfo("America/Chicago")


def plan(root: Path, now: datetime, within_minutes: int = 30,
         remote_tags: set[str] | None = None) -> dict:
    root = root.resolve()
    horizon = now + timedelta(minutes=within_minutes)
    due = []
    frozen_ids = []
    for game in load_slate(root):
        game_id = str(game["game_id"])
        start = parse_ts(game["start_utc"])
        hard_stop = start - timedelta(minutes=FREEZE_LEAD_MINUTES)
        if not now < hard_stop <= horizon:
            continue
        check = frozen.check_frozen(root, game_id, start, remote_tags=remote_tags)
        if check.frozen:
            frozen_ids.append(game_id)
            continue
        due.append({
            "game_id": game_id,
            "sport": game.get("sport"),
            "away": game.get("away"),
            "home": game.get("home"),
            "start_utc": game["start_utc"],
            "hard_stop_utc": hard_stop.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "dates": sorted({start.astimezone(CT).date().isoformat(),
                             hard_stop.astimezone(CT).date().isoformat()}),
            "frozen_state": check.state,
            "frozen_reason": check.reason,
        })
    dates = sorted({d for game in due for d in game["dates"]})
    return {
        "schema": "holiday-gauntlet/freeze-window-plan/v1",
        "now_utc": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "within_minutes": within_minutes,
        "action": "freeze" if due else "skip",
        "dates": dates,
        "games": due,
        "frozen_skipped": frozen_ids,
        "remote_tags_checked": remote_tags is not None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--now", help="ISO timestamp (default: now UTC)")
    parser.add_argument("--within-minutes", type=int, default=30)
    parser.add_argument("--remote-tags", action="store_true",
                        help="require the matching tag to exist on origin (fetches ls-remote tags)")
    parser.add_argument("--remote", default="origin")
    args = parser.parse_args(argv)
    try:
        remote_tags = frozen.remote_tag_names(args.root, args.remote) if args.remote_tags else None
        print(json.dumps(plan(args.root, parse_now(args.now), args.within_minutes, remote_tags=remote_tags),
                         indent=2, sort_keys=True))
    except (OSError, ValueError, json.JSONDecodeError, frozen.FrozenCheckError) as exc:
        print(f"error: {exc}", flush=True)
        raise SystemExit(1) from exc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
