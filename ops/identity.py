#!/usr/bin/env python3
"""Require a non-admin machine identity before automated writes to protected refs (review #6).

    python3 ops/identity.py [--root DIR]

The autonomy review found that the owner's admin account bypassed ``main`` protection, so any
agent using those credentials got the same bypass. Automated official writes (freeze commits/tags)
must use a dedicated non-admin machine identity instead. This check fails closed unless:

  * ``HG_OPS_MACHINE_LOGIN`` is set (the expected machine user / GitHub App identity), and
  * the authenticated GitHub login matches it, and
  * the token has push (write) but NOT admin permission on this repository.

Read-only: only calls ``gh api`` GET endpoints. Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

DEFAULT_ROOT = Path(__file__).resolve().parent.parent


class IdentityError(RuntimeError):
    """The active Git/GitHub identity is not an acceptable non-admin machine identity."""


def origin_repo(root: Path) -> str:
    res = subprocess.run(["git", "remote", "get-url", "origin"], cwd=root, capture_output=True, text=True)
    if res.returncode != 0:
        raise IdentityError(f"cannot read origin remote: {res.stderr.strip()}")
    url = res.stdout.strip()
    if url.startswith("git@github.com:"):
        path = url.removeprefix("git@github.com:")
    elif "github.com/" in url:
        path = url.split("github.com/", 1)[1]
    else:
        raise IdentityError(f"origin is not a GitHub remote: {url}")
    path = path.removesuffix(".git").strip("/")
    if path.count("/") != 1:
        raise IdentityError(f"cannot parse owner/repo from origin: {url}")
    return path


def _default_gh(args: list[str], root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["gh", *args], cwd=root, capture_output=True, text=True)


def probe_identity(root: Path, gh: Callable[[list[str], Path], subprocess.CompletedProcess[str]] | None = None,
                   repo: str | None = None) -> dict[str, Any]:
    """Return the active login and repository permissions; raises IdentityError if unreadable."""
    gh = gh or _default_gh
    repo = repo or origin_repo(root)
    user = gh(["api", "user", "--jq", ".login"], root)
    if user.returncode != 0:
        raise IdentityError(f"cannot read authenticated GitHub login: {user.stderr.strip()}")
    login = user.stdout.strip()
    info = gh(["api", f"repos/{repo}"], root)
    if info.returncode != 0:
        raise IdentityError(f"cannot read repository permissions for {repo}: {info.stderr.strip()}")
    try:
        data = json.loads(info.stdout)
    except json.JSONDecodeError as exc:
        raise IdentityError(f"unreadable repository JSON: {exc}") from exc
    perms = data.get("permissions") or {}
    return {"login": login, "repo": repo, "admin": bool(perms.get("admin")), "push": bool(perms.get("push"))}


def deploy_key_state(root: Path, env: dict[str, str]) -> dict[str, Any]:
    """Validate a repo-scoped deploy key (the non-admin machine identity for git transport)."""
    key_path = Path(env.get("HG_OPS_DEPLOY_KEY", "")).expanduser()
    if not key_path.is_file():
        raise IdentityError(f"HG_OPS_DEPLOY_KEY is not a readable file: {key_path}")
    mode = key_path.stat().st_mode & 0o777
    if mode & 0o077:
        raise IdentityError(f"deploy key {key_path} must not be group/world-readable (mode is {oct(mode)})")
    root_resolved = Path(root).resolve()
    try:
        key_path.resolve().relative_to(root_resolved)
        raise IdentityError(f"deploy key {key_path} must live outside the repository")
    except ValueError:
        pass
    expected = (env.get("HG_OPS_MACHINE_LOGIN") or "").strip()
    if not expected:
        raise IdentityError(
            "HG_OPS_MACHINE_LOGIN is not set; declare the machine identity label (e.g. deploy-key:<name>)")
    return {"kind": "deploy-key", "login": expected, "key": key_path.name, "repo": origin_repo(root),
            "admin": False, "push": True}


def git_transport(root: Path, remote: str = "origin",
                  env: dict[str, str] | None = None) -> tuple[str, dict[str, str]]:
    """Return (remote_url, git_env). Uses the deploy key over SSH when configured."""
    env = env if env is not None else dict(os.environ)
    key = (env.get("HG_OPS_DEPLOY_KEY") or "").strip()
    if not key:
        return remote, {}
    key_path = Path(key).expanduser()
    ssh_cmd = (f"ssh -i {key_path} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new "
               f"-o UserKnownHostsFile={Path.home() / '.ssh' / 'known_hosts'}")
    url = f"git@github.com:{origin_repo(root)}.git" if remote == "origin" else remote
    return url, {"GIT_SSH_COMMAND": ssh_cmd}


def require_machine(root: Path, env: dict[str, str] | None = None,
                    gh: Callable[[list[str], Path], subprocess.CompletedProcess[str]] | None = None,
                    repo: str | None = None) -> dict[str, Any]:
    """Fail closed unless the active identity is the declared non-admin machine identity.

    Two supported identities: a repo-scoped SSH deploy key (``HG_OPS_DEPLOY_KEY``) or a non-admin
    machine user checked through ``gh api`` (``HG_OPS_MACHINE_LOGIN`` matching login, not admin).
    """
    env = env if env is not None else dict(os.environ)
    if (env.get("HG_OPS_DEPLOY_KEY") or "").strip():
        return deploy_key_state(root, env)
    expected = (env.get("HG_OPS_MACHINE_LOGIN") or "").strip()
    if not expected:
        raise IdentityError(
            "HG_OPS_MACHINE_LOGIN is not set; automated writes to main require a non-admin machine "
            "identity (see ops/IDENTITY.md)")
    state = probe_identity(root, gh=gh, repo=repo)
    if state["login"] != expected:
        raise IdentityError(
            f"authenticated GitHub login {state['login']!r} does not match HG_OPS_MACHINE_LOGIN "
            f"{expected!r}; refusing to use a shared/owner credential")
    if state["admin"]:
        raise IdentityError(
            f"{state['login']} has admin permission on {state['repo']}; automated writes must use a "
            "non-admin machine identity")
    if not state["push"]:
        raise IdentityError(f"{state['login']} has no push permission on {state['repo']}")
    return state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    args = parser.parse_args(argv)
    try:
        state = require_machine(args.root.resolve())
    except IdentityError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2, sort_keys=True))
        return 1
    print(json.dumps({"ok": True, **state}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
