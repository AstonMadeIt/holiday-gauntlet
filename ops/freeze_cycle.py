#!/usr/bin/env python3
"""One scheduled freeze-window tick: plan, freeze only due games, publish/tag in official mode.

    python3 ops/freeze_cycle.py [--root DIR] [--now ISO] [--within-minutes 30]

Dry run by default. Official mode requires ``HG_FREEZE_OFFICIAL=1`` AND a non-admin machine
identity (ops/identity.py); it writes official freezes, then commits, tags, pushes and verifies
each ``freeze/<game_id>`` tag on the remote (ops/freeze_publish.py). Fail closed: any unreadable
tag state, failed freeze command, missing due game, or failed publish exits non-zero.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

if __package__:
    from . import freeze_publish, freeze_window, frozen, identity
else:
    import freeze_publish
    import freeze_window
    import frozen
    import identity

DEFAULT_ROOT = Path(__file__).resolve().parent.parent


def build_freeze_command(date: str, game_ids: list[str], official: bool, within_minutes: int,
                         sport: str | None = None) -> list[str]:
    """The exact ``src.freeze_v2`` invocation for one date (and one sport when given)."""
    cmd = ["uv", "run", "--locked", "python", "-m", "src.freeze_v2", "--date", date,
           "--within-minutes", str(within_minutes)]
    if sport:
        cmd += ["--sports", sport.lower()]
    cmd += ["--game-ids", *game_ids]
    if official:
        cmd.append("--official")
    return cmd


def _default_freeze_runner(cmd: list[str], root: Path) -> int:
    print("freeze-cycle: $", " ".join(cmd), flush=True)
    return subprocess.run(cmd, cwd=root).returncode


def _default_prepare_tags(root: Path, env: dict[str, str] | None = None) -> set[str]:
    remote_url, git_env = identity.git_transport(root, "origin", env)
    frozen.fetch_tags(root, remote_url, env=git_env)
    return frozen.remote_tag_names(root, remote_url, env=git_env)


def run_cycle(root: Path, now: datetime | None = None, within_minutes: int = 30, official: bool = False,
              env: dict[str, str] | None = None,
              freeze_runner: Callable[[list[str], Path], int] | None = None,
              publisher: Callable[..., dict[str, Any]] | None = None,
              identity_checker: Callable[..., dict[str, Any]] | None = None,
              prepare_tags: Callable[[Path], set[str]] | None = None) -> dict[str, Any]:
    root = Path(root).resolve()
    now = now or datetime.now(UTC)
    env = dict(os.environ) if env is None else dict(env)
    freeze_runner = freeze_runner or _default_freeze_runner
    publisher = publisher or freeze_publish.publish
    identity_checker = identity_checker or identity.require_machine
    prepare_tags = prepare_tags or (lambda r: _default_prepare_tags(r, env))

    if official and env.get("HG_FREEZE_OFFICIAL") != "1":
        raise ValueError("official freeze-cycle needs HG_FREEZE_OFFICIAL=1")
    identity_state = identity_checker(root, env=env) if official else None
    remote_tags = prepare_tags(root)
    plan = freeze_window.plan(root, now, within_minutes=within_minutes, remote_tags=remote_tags)
    report: dict[str, Any] = {
        "schema": "holiday-gauntlet/freeze-cycle/v1",
        "now_utc": frozen.iso(now),
        "mode": "official" if official else "dry_run",
        "plan": plan,
        "commands": [],
        "freeze_exit_codes": [],
        "published": None,
        "missing": [],
    }
    if plan["action"] != "freeze":
        report["exit_code"] = 0
        return report

    due_ids = [g["game_id"] for g in plan["games"]]
    codes: list[int] = []
    failures: list[dict[str, Any]] = []
    # Split by date and sport so a data-quality failure in one sport cannot block the others
    # (autonomy review: failure isolation). Every combination is attempted; any failure exits 1.
    for date in plan["dates"]:
        day_games = [g for g in plan["games"] if date in g["dates"]]
        for sport in sorted({str(g.get("sport") or "unknown") for g in day_games}):
            ids = [g["game_id"] for g in day_games if str(g.get("sport") or "unknown") == sport]
            if not ids:
                continue
            cmd = build_freeze_command(date, ids, official, within_minutes, sport=sport)
            report["commands"].append(cmd)
            try:
                code = int(freeze_runner(cmd, root))
            except Exception as exc:  # noqa: BLE001 - isolate this sport's failure and continue
                code = 1
                failures.append({"date": date, "sport": sport.lower(), "error": f"{exc.__class__.__name__}: {exc}"})
            report["freeze_exit_codes"].append(code)
            codes.append(code)
            if code != 0:
                failures.append({"date": date, "sport": sport.lower(), "exit_code": code})
    report["failures"] = failures

    existing = [gid for gid in due_ids if (root / frozen.freeze_rel(gid)).exists()]
    missing = [gid for gid in due_ids if gid not in existing]
    report["missing"] = missing
    ok = all(code == 0 for code in codes) and not missing
    if official and existing:
        try:
            report["published"] = publisher(root, existing, now=now, push=True, env=env,
                                             identity_checker=identity_checker)
        except Exception as exc:  # noqa: BLE001 - report and fail closed
            report["publish_error"] = f"{exc.__class__.__name__}: {exc}"
            ok = False
    report["identity"] = identity_state
    report["exit_code"] = 0 if ok else 1
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--now", help="ISO timestamp (default: now UTC; rehearsal only)")
    parser.add_argument("--within-minutes", type=int, default=30)
    args = parser.parse_args(argv)
    now = frozen.parse_ts(args.now) if args.now else datetime.now(UTC)
    official = os.environ.get("HG_FREEZE_OFFICIAL") == "1"
    print(f"freeze-cycle: {'OFFICIAL' if official else 'dry-run'} mode"
          + (" (HG_FREEZE_OFFICIAL=1)" if official else " (set HG_FREEZE_OFFICIAL=1 for official)"))
    try:
        report = run_cycle(args.root, now=now, within_minutes=args.within_minutes, official=official)
    except (identity.IdentityError, frozen.FrozenCheckError, freeze_publish.PublishError, OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": f"{exc.__class__.__name__}: {exc}"}, indent=2, sort_keys=True))
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return int(report.get("exit_code", 1))


if __name__ == "__main__":
    raise SystemExit(main())
