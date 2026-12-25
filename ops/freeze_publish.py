#!/usr/bin/env python3
"""Commit official freezes, create their tags, push and verify them on GitHub (review #1, #6).

    python3 ops/freeze_publish.py --game-ids ID [ID ...] [--push] [--now ISO] [--root DIR]

A freeze only counts as frozen when ``freeze/<game_id>`` is a tag on the remote created before the
T-10m hard stop. This script:

  1. requires the non-admin machine identity (``ops/identity.py``) before writing anything;
  2. verifies each freeze file is official, matches its receipt, and is before its hard stop;
  3. commits the freeze files to ``main`` with an explicit ops author (never the owner's identity);
  4. creates annotated tags ``freeze/<game_id>`` at that commit (still before T-10m);
  5. pushes main + tags with ``--push`` and verifies each tag resolves to the commit on the remote.

Any failure raises/returns non-zero (fail closed); never force-pushes and never moves a tag.
Stdlib only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

if __package__:
    from . import frozen, identity
else:
    import frozen
    import identity

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BRANCH = "main"
DEFAULT_AUTHOR_NAME = "holiday-gauntlet-ops"
DEFAULT_AUTHOR_EMAIL = "ops@holiday-gauntlet.local"


class PublishError(RuntimeError):
    """An official freeze could not be published; nothing is forced."""


def _git(root: Path, *args: str, check: bool = True,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    full_env = {**os.environ, **(env or {})}
    res = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, env=full_env)
    if check and res.returncode != 0:
        raise PublishError(f"git {' '.join(args)} failed: {res.stderr.strip() or res.stdout.strip()}")
    return res


def validate_freeze_file(root: Path, game_id: str, now: datetime) -> dict[str, Any]:
    """Check that freeze/<id>.json is an official, receipted freeze created before T-10m."""
    path = root / frozen.freeze_rel(game_id)
    receipt = root / "freeze" / f"{game_id}.receipt.json"
    if not path.exists():
        raise PublishError(f"{game_id}: freeze file missing; nothing to publish")
    if not receipt.exists():
        raise PublishError(f"{game_id}: freeze receipt missing; refusing to tag")
    payload = path.read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    try:
        rec = json.loads(receipt.read_text(encoding="utf-8"))
        doc = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise PublishError(f"{game_id}: invalid freeze JSON: {exc}") from exc
    if rec.get("sha256") != digest:
        raise PublishError(f"{game_id}: receipt sha256 does not match freeze bytes")
    if doc.get("game_id") != game_id:
        raise PublishError(f"{game_id}: freeze game_id is {doc.get('game_id')!r}")
    if doc.get("mode") != "official":
        raise PublishError(f"{game_id}: not an official freeze (mode={doc.get('mode')!r})")
    start = frozen.parse_ts(doc["start_utc"])
    hard_stop = start - timedelta(minutes=frozen.FREEZE_LEAD_MINUTES)
    frozen_at = frozen.parse_ts(doc["frozen_at_utc"])
    if not frozen_at < hard_stop:
        raise PublishError(
            f"{game_id}: frozen_at_utc {frozen.iso(frozen_at)} is not before hard stop {frozen.iso(hard_stop)}")
    if not now < hard_stop:
        raise PublishError(
            f"{game_id}: too late to create a tag before the T-10m hard stop {frozen.iso(hard_stop)}")
    return doc


def _author_env(env: dict[str, str]) -> tuple[str, str]:
    name = (env.get("HG_GIT_AUTHOR_NAME") or DEFAULT_AUTHOR_NAME).strip()
    email = (env.get("HG_GIT_AUTHOR_EMAIL") or DEFAULT_AUTHOR_EMAIL).strip()
    return name, email


def publish(root: Path, game_ids: list[str], now: datetime | None = None, push: bool = False,
            remote: str = "origin", branch: str = DEFAULT_BRANCH, env: dict[str, str] | None = None,
            identity_checker: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Commit, tag, push and verify official freezes. Returns a receipt-ready summary."""
    root = Path(root).resolve()
    now = now or datetime.now(UTC)
    env = dict(os.environ) if env is None else dict(env)
    identity_checker = identity_checker or identity.require_machine
    identity_state = identity_checker(root, env=env)
    remote_url, git_env = identity.git_transport(root, remote, env)

    def g(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return _git(root, *args, check=check, env=git_env)

    doc_by_id: dict[str, dict[str, Any]] = {}
    for game_id in game_ids:
        doc_by_id[game_id] = validate_freeze_file(root, game_id, now)

    # Refuse to touch a tag that already exists locally but is not valid (never move a tag).
    local_only: list[str] = []
    already_published: list[str] = []
    to_commit: list[str] = []
    for game_id, doc in doc_by_id.items():
        check = frozen.check_frozen(root, game_id, doc["start_utc"])
        if check.tag_exists:
            if not check.frozen or check.tag_commit is None:
                raise PublishError(f"{game_id}: tag {check.tag} exists but is not valid ({check.reason})")
            if frozen.verify_remote_tag(root, game_id, check.tag_commit, remote=remote_url, env=git_env):
                already_published.append(game_id)
            else:
                local_only.append(game_id)
        else:
            to_commit.append(game_id)

    author_name, author_email = _author_env(env)
    identity_args = ["-c", f"user.name={author_name}", "-c", f"user.email={author_email}"]
    commit: str | None = None
    if to_commit:
        current = g("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if current != branch:
            raise PublishError(f"refusing to publish from branch {current!r}; expected {branch!r}")
        paths = []
        for game_id in to_commit:
            paths += [frozen.freeze_rel(game_id), f"freeze/{game_id}.receipt.json"]
        g("add", "--", *paths)
        diff = g("diff", "--cached", "--quiet", "--", *paths, check=False)
        if diff.returncode != 0:
            message = "Freeze " + ", ".join(sorted(to_commit)) + " (official, before T-10m)"
            g(*identity_args, "commit", "-q", "-m", message, "--", *paths)
        else:
            # Files already committed but untagged: tag HEAD only if its bytes match the working tree.
            head = g("rev-parse", "HEAD").stdout.strip()
            for game_id in to_commit:
                rel = frozen.freeze_rel(game_id)
                blob = g("show", f"{head}:{rel}", check=False)
                if blob.returncode != 0 or blob.stdout.encode() != (root / rel).read_bytes():
                    raise PublishError(f"{game_id}: working tree bytes are not in HEAD; cannot tag safely")
        commit = g("rev-parse", "HEAD").stdout.strip()
        tag_paths = []
        for game_id in to_commit:
            tag = frozen.tag_name(game_id)
            date = doc_by_id[game_id]["start_utc"][:10]
            g(*identity_args, "tag", "-a", tag, "-m",
                 f"Official pre-game freeze {game_id} ({date})", commit)
            tag_paths.append(f"refs/tags/{tag}")
    elif local_only:
        commit = frozen.check_frozen(root, local_only[0], doc_by_id[local_only[0]]["start_utc"]).tag_commit
    else:
        commit = None

    pushed = False
    verified: list[str] = []
    if push:
        refspecs = []
        if commit and (to_commit or local_only):
            refspecs.append(f"HEAD:refs/heads/{branch}")
        for game_id in [*to_commit, *local_only]:
            refspecs.append(f"refs/tags/{frozen.tag_name(game_id)}")
        if refspecs:
            g("push", "-q", remote_url, *refspecs)
            pushed = True
        target_commit = commit
        if target_commit is None and game_ids:
            target_commit = frozen.check_frozen(
                root, game_ids[0], doc_by_id[game_ids[0]]["start_utc"]).tag_commit
        for game_id in game_ids:
            doc = doc_by_id[game_id]
            tag_commit = frozen.check_frozen(root, game_id, doc["start_utc"]).tag_commit
            if not tag_commit or not frozen.verify_remote_tag(
                    root, game_id, tag_commit, remote=remote_url, env=git_env):
                raise PublishError(f"{game_id}: tag {frozen.tag_name(game_id)} not verified on {remote_url}")
            verified.append(game_id)
        if target_commit and not frozen.verify_commit_on_remote(
                root, target_commit, branch=branch, remote=remote_url, env=git_env):
            raise PublishError(f"commit {target_commit[:12]} is not on {remote}/{branch}")

    return {
        "ok": True,
        "identity": identity_state,
        "commit": commit,
        "committed": sorted(to_commit),
        "already_published": sorted(already_published),
        "pushed": pushed,
        "verified_on_remote": verified,
        "author": {"name": author_name, "email": author_email},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--game-ids", nargs="+", required=True)
    parser.add_argument("--now", help="ISO timestamp (default: now UTC; tests/rehearsal)")
    parser.add_argument("--push", action="store_true", help="[WRITE] push main + freeze tags to origin")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--branch", default=DEFAULT_BRANCH)
    args = parser.parse_args(argv)
    now = frozen.parse_ts(args.now) if args.now else datetime.now(UTC)
    try:
        result = publish(args.root, args.game_ids, now=now, push=args.push, remote=args.remote,
                         branch=args.branch)
    except (PublishError, identity.IdentityError, frozen.FrozenCheckError, OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2, sort_keys=True))
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
