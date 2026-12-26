#!/usr/bin/env python3
"""Read-only slate auditor for Holiday Gauntlet (stdlib only, no LLM calls).

    python3 ops/slate_audit.py --date 2026-12-25 [--now ISO] [--root DIR] [--remote origin] [--json]

For every modelled game whose start falls on the given Central-time date, report one status:

  OK           tagged before T-10m, tag commit on origin/main, tag bytes == origin/main bytes
  NOT_MERGED   valid tag (on time) but its commit is not on origin/main
  MISSED       no tag, a missed-freeze receipt exists (main or ops-state)
  UNACCOUNTED  past the T-10m hard stop, no tag, no missed-freeze receipt
  INVALID      late tag, invalid/local-only tag, or bytes differ from origin/main
  PENDING      hard stop not reached yet

It reads tags, origin/main and receipts only; it never writes to freeze/, ops/ records, tags or
main. Exit code is 1 when any game is NOT_MERGED, UNACCOUNTED or INVALID, else 0.

Reuses ops/frozen.py for tag state/containment and ops/watchdog.py for UNACCOUNTED_GAME and
missed-freeze receipt lookup (including the ops-state branch).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from datetime import date as date_cls
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

if __package__:
    from . import frozen, watchdog
    from .missed_freeze import FREEZE_LEAD_MINUTES, load_slate, parse_now, parse_ts
else:
    import frozen
    import watchdog
    from missed_freeze import FREEZE_LEAD_MINUTES, load_slate, parse_now, parse_ts

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
CT = ZoneInfo("America/Chicago")
SCHEMA = "holiday-gauntlet/slate-audit/v1"
STATUS_ORDER = ("OK", "NOT_MERGED", "MISSED", "UNACCOUNTED", "INVALID", "PENDING")
FAILING_STATUSES = frozenset({"NOT_MERGED", "UNACCOUNTED", "INVALID"})


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_date(value: str) -> str:
    try:
        parsed = date_cls.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"date must be YYYY-MM-DD: {value!r}") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"date must be YYYY-MM-DD: {value!r}")
    return parsed.isoformat()


def _blob(root: Path, spec: str) -> bytes | None:
    try:
        res = subprocess.run(["git", "show", spec], cwd=root, capture_output=True)
    except OSError as exc:
        raise frozen.FrozenCheckError(f"git show {spec} failed: {exc}") from exc
    return res.stdout if res.returncode == 0 else None


def _remote_main_sha(root: Path, remote: str) -> str | None:
    res = frozen._git(root, "ls-remote", remote, "refs/heads/main")
    if res.returncode != 0:
        raise frozen.FrozenCheckError(f"git ls-remote {remote} refs/heads/main failed: {res.stderr.strip()}")
    lines = [line for line in res.stdout.splitlines() if line.strip()]
    return lines[0].split()[0] if lines else None


def _classify_tagged(root: Path, game_id: str, check: frozen.FrozenCheck, remote: str,
                     remote_main_sha: str | None) -> tuple[str, bool | None, bool | None, str]:
    if check.state in ("TAG_LATE", "TAG_INVALID", "LOCAL_TAG_ONLY"):
        return "INVALID", None, None, check.reason
    commit = check.tag_commit
    if commit is None:
        return "INVALID", None, None, check.reason
    on_main = frozen.verify_commit_on_remote(root, commit, "main", remote)
    if not on_main:
        return ("NOT_MERGED", False, None,
                f"valid tag {check.tag} ({check.tag_time_utc}) but commit {commit[:12]} is not on {remote}/main")
    rel = frozen.freeze_rel(game_id)
    main_ref = remote_main_sha or commit
    tag_bytes = _blob(root, f"{check.tag}:{rel}")
    main_bytes = _blob(root, f"{main_ref}:{rel}")
    if tag_bytes is None or main_bytes is None or tag_bytes != main_bytes:
        return ("INVALID", True, False,
                f"tag {check.tag} bytes do not match {remote}/main ({main_ref[:12]}):{rel}")
    return ("OK", True, True,
            f"tag {check.tag} created {check.tag_time_utc} before hard stop; on {remote}/main; bytes match")


def audit(root: Path, on_date: str, now: datetime, remote: str = "origin") -> dict[str, Any]:
    root = Path(root).resolve()
    central_date = _parse_date(on_date)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    now = now.astimezone(UTC)

    remote_tags = frozen.remote_tag_names(root, remote)
    remote_main_sha = _remote_main_sha(root, remote)
    state_missed = watchdog.load_state_branch_files(root, "ops/missed-freeze", ref=f"{remote}/ops-state")
    # Reuse watchdog's UNACCOUNTED_GAME logic, but at the exact hard stop (grace 0) as this audit defines it.
    config = {**watchdog.load_config(root), "grace_minutes": 0}
    findings = watchdog.compute_findings(root, now, None, {"jobs": {}}, config, state_missed=state_missed)
    unaccounted = {str(f["key"]) for f in findings if f.get("check") == "UNACCOUNTED_GAME"}

    selected: list[tuple[datetime, dict[str, Any]]] = []
    for game in load_slate(root):
        if not game.get("modelled", True):
            continue
        start = parse_ts(str(game["start_utc"]))
        if start.astimezone(CT).date().isoformat() != central_date:
            continue
        selected.append((start, game))
    selected.sort(key=lambda item: (item[0], str(item[1]["game_id"])))

    rows: list[dict[str, Any]] = []
    counts = {status: 0 for status in STATUS_ORDER}
    for start, game in selected:
        game_id = str(game["game_id"])
        hard_stop = start - timedelta(minutes=FREEZE_LEAD_MINUTES)
        check = frozen.check_frozen(root, game_id, start, remote_tags=remote_tags)
        on_main: bool | None = None
        bytes_match: bool | None = None
        if check.tag_exists:
            status, on_main, bytes_match, detail = _classify_tagged(
                root, game_id, check, remote, remote_main_sha)
        elif game_id in unaccounted:
            status = "UNACCOUNTED"
            detail = f"no tag and no missed-freeze receipt past hard stop {iso(hard_stop)} ({check.reason})"
        elif now >= hard_stop:
            status = "MISSED"
            detail = f"no tag; missed-freeze receipt exists ({check.reason})"
        else:
            status = "PENDING"
            detail = f"hard stop {iso(hard_stop)} not reached ({check.reason})"
        counts[status] += 1
        rows.append({
            "game_id": game_id,
            "sport": game.get("sport"),
            "away": game.get("away"),
            "home": game.get("home"),
            "start_utc": iso(start),
            "start_ct": start.astimezone(CT).isoformat(),
            "hard_stop_utc": iso(hard_stop),
            "hard_stop_ct": hard_stop.astimezone(CT).isoformat(),
            "status": status,
            "tag": check.tag,
            "tag_exists": check.tag_exists,
            "tag_time_utc": check.tag_time_utc,
            "on_main": on_main,
            "bytes_match": bytes_match,
            "detail": detail,
        })

    exit_code = 1 if any(counts[s] for s in FAILING_STATUSES) else 0
    return {
        "schema": SCHEMA,
        "central_date": central_date,
        "now_utc": iso(now),
        "timezone": "America/Chicago",
        "remote": remote,
        "rows": rows,
        "counts": counts,
        "total": len(rows),
        "exit_code": exit_code,
    }


def render_table(result: dict[str, Any]) -> str:
    lines = [
        f"Central date: {result['central_date']} ({result['timezone']})  "
        f"now: {result['now_utc']}  remote: {result['remote']}",
        "",
        f"{'GAME':<16} {'SPORT':<5} {'MATCHUP':<14} {'START CT':<16} {'HARD STOP CT':<16} "
        f"{'STATUS':<12} DETAIL",
    ]
    for row in result["rows"]:
        start_ct = datetime.fromisoformat(row["start_ct"]).strftime("%Y-%m-%d %H:%M")
        hard_ct = datetime.fromisoformat(row["hard_stop_ct"]).strftime("%Y-%m-%d %H:%M")
        matchup = f"{row['away']} @ {row['home']}"
        lines.append(
            f"{row['game_id']:<16} {str(row['sport'] or ''):<5} {matchup:<14} {start_ct:<16} {hard_ct:<16} "
            f"{row['status']:<12} {row['detail']}"
        )
    if not result["rows"]:
        lines.append("(no modelled games on this Central-time date)")
    counts = " ".join(f"{status}={result['counts'][status]}" for status in STATUS_ORDER)
    lines.append("")
    lines.append(f"Counts: {counts}  total={result['total']}")
    if result["exit_code"]:
        lines.append("FAIL: NOT_MERGED, UNACCOUNTED and INVALID games need attention")
    else:
        lines.append("PASS: no NOT_MERGED, UNACCOUNTED or INVALID games")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--date", required=True, help="Central-time date, YYYY-MM-DD")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--now", help="ISO timestamp for 'now' (default: current UTC)")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--json", action="store_true", help="print the JSON result instead of the table")
    args = parser.parse_args(argv)
    try:
        result = audit(args.root, args.date, parse_now(args.now), args.remote)
    except (OSError, ValueError, json.JSONDecodeError, frozen.FrozenCheckError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(render_table(result))
    return int(result["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
