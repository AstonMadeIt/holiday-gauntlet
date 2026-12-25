#!/usr/bin/env python3
"""Record MISSED_FREEZE receipts for games whose hard stop passed without a tagged freeze.

Rules (Holiday Gauntlet I3 / freeze-slate skill, autonomy review #1):
  * hard stop = start_utc - 10 minutes (must match src.features.FREEZE_LEAD; a test checks it).
  * frozen means a matching ``freeze/<game_id>`` tag created before T-10m; an untagged freeze
    file is NOT frozen and is reported as missed.
  * a missed freeze is recorded once, never back-filled and never under freeze/.
  * an existing tag-verified freeze or an existing receipt means nothing to do.

Writes ops/missed-freeze/<game_id>.json (write-once, read back). Stdlib only.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import socket
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

if __package__:
    from . import frozen as frozen_state
else:
    import frozen as frozen_state

SCHEMA = "holiday-gauntlet/missed-freeze/v1"
FREEZE_LEAD_MINUTES = 10
DEFAULT_ROOT = Path(__file__).resolve().parent.parent


def parse_now(value: str | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return dt.astimezone(UTC)


def parse_ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def identity() -> str:
    return os.environ.get("HG_OPS_IDENTITY") or os.environ.get("AGENT_LAB_IDENTITY") or (
        f"{getpass.getuser()}@{socket.gethostname()}")


def git_sha(root: Path) -> str | None:
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True)
        return out.stdout.strip()
    except Exception:  # noqa: BLE001
        return None


def load_slate(root: Path) -> list[dict[str, Any]]:
    dashboard = json.loads((root / "site" / "data" / "dashboard.json").read_text(encoding="utf-8"))
    slate = dashboard.get("slate")
    if not isinstance(slate, list) or not slate:
        raise ValueError("dashboard.json has no slate; refusing to guess what was due")
    out = []
    for game in slate:
        if not game.get("game_id") or not game.get("start_utc"):
            raise ValueError(f"slate entry missing game_id/start_utc: {game!r}")
        out.append(game)
    return out


def check_missed(root: Path, now: datetime, out_dir: Path | None = None, write: bool = True) -> dict[str, Any]:
    root = root.resolve()
    out_dir = out_dir or root / "ops" / "missed-freeze"
    slate = load_slate(root)
    created, existing, frozen, not_due = [], [], [], []
    for game in slate:
        game_id = str(game["game_id"])
        start = parse_ts(game["start_utc"])
        hard_stop = start - timedelta(minutes=FREEZE_LEAD_MINUTES)
        check = frozen_state.check_frozen(root, game_id, start)
        receipt_path = out_dir / f"{game_id}.json"
        if check.frozen:
            frozen.append(game_id)
            continue
        if now < hard_stop:
            not_due.append(game_id)
            continue
        if receipt_path.exists():
            existing.append(game_id)
            continue
        receipt = {
            "schema": SCHEMA,
            "game_id": game_id,
            "sport": game.get("sport"),
            "away": game.get("away"),
            "home": game.get("home"),
            "start_utc": game["start_utc"],
            "hard_stop_utc": iso(hard_stop),
            "detected_at_utc": iso(now),
            "reason": "no tagged freeze before hard stop (T-10m); never back-filled",
            "tag_state": check.state,
            "freeze_file_untagged": bool(check.file_exists and not check.tag_exists),
            "backfilled": False,
            "status_at_detection": game.get("status"),
            "git_sha": git_sha(root),
            "identity": identity(),
        }
        if write:
            out_dir.mkdir(parents=True, exist_ok=True)
            with receipt_path.open("x", encoding="utf-8") as fh:
                fh.write(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
            back = json.loads(receipt_path.read_text(encoding="utf-8"))
            if back != receipt:
                raise RuntimeError(f"read-back mismatch for {receipt_path}")
        created.append(game_id)
    return {
        "schema": "holiday-gauntlet/missed-freeze-report/v1",
        "now_utc": iso(now),
        "checked": len(slate),
        "created": created,
        "already_recorded": existing,
        "frozen": frozen,
        "not_due": len(not_due),
        "out_dir": str(out_dir),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--now", help="ISO timestamp (default: now UTC)")
    parser.add_argument("--out-dir", type=Path)
    parser.add_argument("--dry-run", action="store_true", help="report without writing receipts")
    args = parser.parse_args(argv)
    try:
        report = check_missed(args.root, parse_now(args.now), args.out_dir, write=not args.dry_run)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
