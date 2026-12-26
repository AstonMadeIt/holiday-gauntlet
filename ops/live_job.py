#!/usr/bin/env python3
"""Scheduled live-collector tick (autonomy review #3).

Runs one poll of ``src.live_collector`` for today's Central-Time slate and publishes live.json to
the ``live-data`` branch, but only while a slate game is inside its active window
(start - 6 h .. start + 6 h). Outside a window the tick exits 0 without touching the network or
the branch. Uses the non-admin machine deploy key via ``HG_OPS_DEPLOY_KEY``.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
CT = ZoneInfo("America/Chicago")
WINDOW_BEFORE = timedelta(hours=6)
WINDOW_AFTER = timedelta(hours=6)


def parse_utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def active_games(dashboard: dict, now: datetime) -> list[dict]:
    """Slate games whose start is within [start - 6 h, start + 6 h] of ``now`` (UTC)."""
    out = []
    for game in dashboard.get("slate", []):
        start = game.get("start_utc")
        if not start:
            continue
        t = parse_utc(start)
        if t - WINDOW_BEFORE <= now <= t + WINDOW_AFTER:
            out.append(game)
    return out


def build_command(root: Path, now: datetime) -> list[str]:
    day = now.astimezone(CT).date().isoformat()
    return ["uv", "run", "--locked", "python", "-m", "src.live_collector", "--date", day, "--once", "--publish"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--now", help="ISO UTC (default: now)")
    ap.add_argument("--force", action="store_true", help="run even when no slate game is in window")
    args = ap.parse_args(argv)
    root = args.root.resolve()
    now = parse_utc(args.now) if args.now else datetime.now(UTC)
    dashboard = json.loads((root / "site" / "data" / "dashboard.json").read_text())
    games = active_games(dashboard, now)
    if not games and not args.force:
        print(f"live_job: no slate game within window at {now.isoformat()}; skip")
        return 0
    cmd = build_command(root, now)
    env = {**os.environ}
    try:
        res = subprocess.run(cmd, cwd=root, env=env, timeout=180)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"live_job: collector failed: {exc}", file=sys.stderr)
        return 1
    if res.returncode != 0:
        print(f"live_job: collector exited {res.returncode}", file=sys.stderr)
    return res.returncode


if __name__ == "__main__":
    raise SystemExit(main())
