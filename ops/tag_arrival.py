#!/usr/bin/env python3
"""Server-side proof of when a freeze tag reached GitHub (autonomy review fix-next: proof of time).

Local commit/tagger dates come from the worker's clock. GitHub's own receive time is recorded by
``.github/workflows/freeze-tag-arrival.yml``: on every push of a ``freeze/<game_id>`` tag, GitHub
Actions reads the run's server ``created_at`` timestamp from the Actions API and writes a
``freeze-tag-arrival`` check run on the tagged commit with ``arrived_utc`` and ``hard_stop_utc``;
the conclusion is success only when arrival was strictly before T-10m.

    python3 ops/tag_arrival.py --tag freeze/nfl-401873142 --repo AstonMadeIt/holiday-gauntlet

Read-only; uses ``gh api``. The check run is evidence, not a gate on the local scorer yet.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

CHECK_NAME = "freeze-tag-arrival"
FREEZE_LEAD = timedelta(minutes=10)


def parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def arrival_verdict(tag: str, arrived_utc: str, start_utc: str) -> dict[str, Any]:
    """Pure verdict: did the tag reach GitHub strictly before the T-10m hard stop?"""
    arrived = parse_ts(arrived_utc)
    start = parse_ts(start_utc)
    hard_stop = start - FREEZE_LEAD
    ok = arrived < hard_stop
    return {
        "schema": "holiday-gauntlet/tag-arrival/v1",
        "tag": tag,
        "arrived_utc": iso(arrived),
        "start_utc": iso(start),
        "hard_stop_utc": iso(hard_stop),
        "seconds_before_hard_stop": round((hard_stop - arrived).total_seconds(), 1),
        "on_time": ok,
        "conclusion": "success" if ok else "failure",
        "reason": "tag arrived on GitHub before T-10m" if ok else "tag arrived at/after the T-10m hard stop",
    }


def check_run_payload(verdict: dict[str, Any], head_sha: str) -> dict[str, Any]:
    title = f"{verdict['tag']}: arrived {verdict['arrived_utc']} ({'on time' if verdict['on_time'] else 'LATE'})"
    text = "\n".join(f"{k}: {verdict[k]}" for k in (
        "tag", "arrived_utc", "hard_stop_utc", "seconds_before_hard_stop", "reason"))
    return {
        "name": CHECK_NAME,
        "head_sha": head_sha,
        "status": "completed",
        "conclusion": verdict["conclusion"],
        "started_at": verdict["arrived_utc"],
        "completed_at": verdict["arrived_utc"],
        "output": {"title": title[:255], "summary": text},
    }


def fetch_arrivals(tag: str, repo: str) -> list[dict[str, Any]]:
    """Read ``freeze-tag-arrival`` check runs for the commit the tag points at (uses gh)."""
    res = subprocess.run(["gh", "api", f"repos/{repo}/commits/{tag}/check-runs?check_name={CHECK_NAME}",
                          "--jq", f'.check_runs[] | select(.name=="{CHECK_NAME}")'],
                         capture_output=True, text=True, check=True)
    # gh --jq over multiple objects prints one JSON doc per line
    return [json.loads(line) for line in res.stdout.splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tag", required=True)
    ap.add_argument("--repo", default="AstonMadeIt/holiday-gauntlet")
    args = ap.parse_args(argv)
    try:
        runs = fetch_arrivals(args.tag, args.repo)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not runs:
        print(json.dumps({"tag": args.tag, "found": False,
                          "detail": "no freeze-tag-arrival check run (workflow not active on main yet)"},
                         indent=2, sort_keys=True))
        return 2
    latest = runs[-1]
    print(json.dumps({"tag": args.tag, "found": True, "conclusion": latest.get("conclusion"),
                      "completed_at": latest.get("completed_at"),
                      "summary": (latest.get("output") or {}).get("summary")},
                     indent=2, sort_keys=True))
    return 0 if latest.get("conclusion") == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
