#!/usr/bin/env python3
"""Outside watchdog for Holiday Gauntlet operations (runs in GitHub Actions, not on the mini).

    python3 ops/watchdog.py [--root DIR] [--now ISO] [--post]

Findings are computed from files in the repo (and the ops-state branch when present):
  * UNACCOUNTED_GAME — a slate game whose hard stop (start - 10 min) passed more than
    ``grace_minutes`` ago with neither freeze/<game_id>.json nor ops/missed-freeze/<game_id>.json.
  * NO_OPS_STATE — the ops-state heartbeats file is missing while jobs are expected.
  * STALE_JOB — a job's last heartbeat is older than its cadence + tolerance, or never existed.
  * FAILING_JOB — a job's last run failed (consecutive_failures > 0).
  * PAUSED_JOB — a job's last run was a paused receipt (kill switch on).

With --post, findings are reconciled to ONE GitHub issue labelled ``maintenance``: create or
comment when there are findings, close with an OK comment when there are none (alarm hygiene).
Stdlib only; uses `gh` for issue calls so it works with GH_TOKEN in Actions.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

if __package__:
    from . import frozen as frozen_state
    from .missed_freeze import FREEZE_LEAD_MINUTES, load_slate, parse_now, parse_ts
else:
    import frozen as frozen_state
    from missed_freeze import FREEZE_LEAD_MINUTES, load_slate, parse_now, parse_ts

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
ISSUE_TITLE = "[ops-watchdog] Holiday Gauntlet operations finding"


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def load_config(root: Path) -> dict[str, Any]:
    path = root / "ops" / "watchdog.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def load_state_branch_files(root: Path, prefix: str, ref: str = "origin/ops-state") -> set[str]:
    """Paths under ``prefix`` committed on the remote ops-state branch (best effort read-only)."""
    try:
        out = subprocess.run(["git", "ls-tree", "-r", "--name-only", ref, "--", prefix], cwd=root,
                             capture_output=True, text=True, check=True)
        return {line.strip() for line in out.stdout.splitlines() if line.strip()}
    except Exception:  # noqa: BLE001 - missing branch is handled by NO_OPS_STATE/heartbeats finding
        return set()


def load_heartbeats(root: Path, ref: str = "origin/ops-state") -> tuple[dict[str, Any] | None, str]:
    local = root / "ops" / "state" / "heartbeats.json"
    if local.exists():
        return json.loads(local.read_text(encoding="utf-8")), f"file:{local}"
    try:
        out = subprocess.run(["git", "show", f"{ref}:ops/state/heartbeats.json"], cwd=root,
                             capture_output=True, text=True, check=True)
        return json.loads(out.stdout), f"git:{ref}"
    except Exception as exc:  # noqa: BLE001 - missing state is itself a finding
        return None, f"missing:{exc.__class__.__name__}"


def compute_findings(root: Path, now: datetime, heartbeats: dict[str, Any] | None,
                     jobs_cfg: dict[str, Any], config: dict[str, Any],
                     state_missed: set[str] | None = None) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    grace = timedelta(minutes=float(config.get("grace_minutes", 20)))

    try:
        slate = load_slate(root)
    except Exception as exc:  # noqa: BLE001 - unreadable slate is a finding, not an empty pass
        findings.append({"check": "SLATE_UNREADABLE", "key": "slate", "detail": str(exc)})
        slate = []
    for game in slate:
        game_id = str(game["game_id"])
        hard_stop = parse_ts(game["start_utc"]) - timedelta(minutes=FREEZE_LEAD_MINUTES)
        if now < hard_stop + grace:
            continue
        check = frozen_state.check_frozen(root, game_id, game["start_utc"])
        if check.frozen:
            continue
        missed_rel = f"ops/missed-freeze/{game_id}.json"
        if (root / missed_rel).exists() or (state_missed and missed_rel in state_missed):
            continue
        findings.append({
            "check": "UNACCOUNTED_GAME", "key": game_id, "tag_state": check.state,
            "detail": f"{game.get('away')} @ {game.get('home')} ({game.get('sport')}) hard stop "
                      f"{iso(hard_stop)} passed with no tagged freeze ({check.reason}) "
                      "and no MISSED_FREEZE receipt",
        })

    enabled_jobs = {name: cfg for name, cfg in jobs_cfg.get("jobs", {}).items() if cfg.get("watchdog", True)}
    if enabled_jobs:
        hb = (heartbeats or {}).get("jobs", {}) if isinstance(heartbeats, dict) else {}
        if heartbeats is None:
            findings.append({
                "check": "NO_OPS_STATE", "key": "heartbeats",
                "detail": "ops-state heartbeats are missing; scheduled jobs have never reported",
            })
        for name, cfg in enabled_jobs.items():
            entry = hb.get(name)
            every = cfg.get("every_minutes")
            if not entry or not entry.get("last_run_utc"):
                findings.append({"check": "STALE_JOB", "key": name, "detail": f"{name}: no heartbeat found"})
                continue
            last = parse_ts(entry["last_run_utc"])
            if every:
                grace_min = float(cfg.get("grace_minutes", config.get("grace_minutes", 20)))
                limit = timedelta(minutes=float(every) + grace_min)
                if now > last + limit:
                    findings.append({
                        "check": "STALE_JOB", "key": name,
                        "detail": (f"{name}: last run {entry['last_run_utc']} is older than "
                               f"every_minutes={every} + grace"),
                    })
            if int(entry.get("consecutive_failures", 0)) > 0 or entry.get("last_status") == "failed":
                findings.append({
                    "check": "FAILING_JOB", "key": name,
                    "detail": (f"{name}: consecutive_failures={entry.get('consecutive_failures', 0)} "
                               f"last_status={entry.get('last_status')}"),
                })
            elif entry.get("last_status") == "paused":
                findings.append({"check": "PAUSED_JOB", "key": name, "detail": f"{name}: last receipt was paused"})
    return findings


def render_body(findings: list[dict[str, Any]], now: datetime) -> str:
    lines = [f"Outside watchdog checked at {iso(now)}.", "", f"Findings: {len(findings)}", ""]
    for f in findings:
        lines.append(f"- **{f['check']}** `{f['key']}` — {f['detail']}")
    lines += ["", "Fix the cause, never the receipt. The watchdog closes this issue when a later run is clean."]
    return "\n".join(lines) + "\n"


def _default_gh(args: list[str], input_text: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True, input=input_text, check=True)


def reconcile_issue(findings: list[dict[str, Any]], now: datetime, repo: str | None,
                    gh: Callable[..., subprocess.CompletedProcess] = _default_gh) -> dict[str, Any]:
    repo_flag = ["--repo", repo] if repo else []
    listed = gh(["issue", "list", "--label", "maintenance", "--state", "open", "--limit", "50",
                 "--json", "number,title", *repo_flag])
    issues = json.loads(listed.stdout or "[]")
    mine = next((i for i in issues if i.get("title") == ISSUE_TITLE), None)
    if findings:
        body = render_body(findings, now)
        if mine:
            gh(["issue", "comment", str(mine["number"]), "--body", body, *repo_flag])
            return {"action": "commented", "issue": mine["number"]}
        created = gh(["issue", "create", "--title", ISSUE_TITLE, "--body", body, "--label", "maintenance",
                      *repo_flag])
        url = (created.stdout or "").strip().splitlines()[-1] if created.stdout else ""
        tail_part = url.rstrip("/").split("/")[-1]
        number = int(tail_part) if tail_part.isdigit() else None
        return {"action": "created", "issue": number, "url": url}
    if mine:
        gh(["issue", "close", str(mine["number"]), "--comment",
            f"OK as of {iso(now)}: watchdog found no findings; closing (alarm hygiene).", *repo_flag])
        return {"action": "closed", "issue": mine["number"]}
    return {"action": "noop"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--now", help="ISO timestamp (default: now UTC)")
    parser.add_argument("--no-state-branch", action="store_true", help="ignore origin/ops-state (tests)")
    parser.add_argument("--post", action="store_true", help="reconcile the GitHub issue with gh")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    args = parser.parse_args(argv)
    root = args.root.resolve()
    now = parse_now(args.now)
    try:
        jobs_cfg = json.loads((root / "ops" / "jobs.json").read_text(encoding="utf-8"))
        config = load_config(root)
        heartbeats, source = (None, "disabled") if args.no_state_branch else load_heartbeats(root)
        state_missed = set() if args.no_state_branch else load_state_branch_files(root, "ops/missed-freeze")
        findings = compute_findings(root, now, heartbeats, jobs_cfg, config, state_missed=state_missed)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    result: dict[str, Any] = {"now_utc": iso(now), "heartbeat_source": source, "findings": findings}
    if args.post:
        try:
            result["issue"] = reconcile_issue(findings, now, args.repo)
        except subprocess.CalledProcessError as exc:
            result["issue_error"] = (exc.stderr or str(exc)).strip()
            print(json.dumps(result, indent=2, sort_keys=True))
            return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
