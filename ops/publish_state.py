#!/usr/bin/env python3
"""Publish local ops receipts/heartbeats to the ``ops-state`` branch (never main).

    python3 ops/publish_state.py [--root DIR] [--push]

The state lives in a tiny separate git repository under ``ops/state-git/`` (gitignored) whose
``origin`` is the same remote as the project. It checks out the ``ops-state`` branch (orphan on
first run), copies the receipt files, commits if changed, and pushes ``HEAD:ops-state`` only
with ``--push`` or ``HG_OPS_PUBLISH=1``. ``main`` is never touched.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
BRANCH = "ops-state"
# Runtime outputs stay under gitignored ops/state/ so the main worktree never drifts; they are
# republished to their canonical paths on the ops-state branch (review #4).
COPY_PAIRS = (
    ("ops/receipts", "ops/receipts"),
    ("ops/state/receipts", "ops/receipts"),
    ("ops/missed-freeze", "ops/missed-freeze"),
    ("ops/state/missed-freeze", "ops/missed-freeze"),
    ("ops/dlq", "ops/dlq"),
    ("ops/state/dlq", "ops/dlq"),
    ("ops/state/heartbeats.json", "ops/state/heartbeats.json"),
)


def git(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=check)


def remote_url(root: Path) -> str:
    return git(["remote", "get-url", "origin"], root).stdout.strip()


def ensure_state_repo(root: Path, workdir: Path) -> None:
    if not (workdir / ".git").exists():
        workdir.mkdir(parents=True, exist_ok=True)
        git(["init", "-q"], workdir)
        git(["remote", "add", "origin", remote_url(root)], workdir)
    branches = git(["ls-remote", "--heads", "origin", BRANCH], workdir, check=False)
    if branches.returncode == 0 and branches.stdout.strip():
        git(["fetch", "-q", "origin", BRANCH], workdir)
        git(["checkout", "-q", "-B", BRANCH, "FETCH_HEAD"], workdir)
    else:
        git(["checkout", "-q", "--orphan", BRANCH], workdir)


def copy_state(root: Path, workdir: Path) -> list[str]:
    copied = []
    for rel, dest_rel in COPY_PAIRS:
        src = root / rel
        if not src.exists():
            continue
        dst = workdir / dest_rel
        if src.is_dir():
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src, dst)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        copied.append(rel)
    return copied


def publish(root: Path, push: bool = False, workdir: Path | None = None) -> dict:
    root = root.resolve()
    workdir = workdir or root / "ops" / "state-git"
    if not (workdir / ".git").exists():
        ensure_state_repo(root, workdir)
    copied = copy_state(root, workdir)
    git(["add", "-A"], workdir)
    changed = git(["diff", "--cached", "--quiet"], workdir, check=False).returncode != 0
    committed = False
    if changed:
        git(["-c", "user.name=holiday-gauntlet-ops", "-c", "user.email=ops@holiday-gauntlet.local",
             "commit", "-q", "-m", "ops state: receipts and heartbeats"], workdir)
        committed = True
    pushed = False
    if push:
        git(["push", "-q", "origin", f"HEAD:{BRANCH}"], workdir)
        pushed = True
    return {"branch": BRANCH, "workdir": str(workdir), "copied": copied, "committed": committed, "pushed": pushed}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--push", action="store_true", help="[WRITE] push HEAD:ops-state to origin")
    args = parser.parse_args(argv)
    push = args.push or os.environ.get("HG_OPS_PUBLISH") == "1"
    try:
        result = publish(args.root, push=push)
    except subprocess.CalledProcessError as exc:
        print(f"error: {exc.stderr.strip() or exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
