"""Frozen state is a matching ``freeze/<game_id>`` tag created before the T-10m hard stop.

The autonomy review (Dec 25, 2026) found that an untagged file under ``freeze/`` counted as
frozen. That is never true here: a game is frozen only when the annotated tag exists (and, when
asked, is present on the remote) and the tag was created before ``start_utc - 10 minutes``.
Stdlib only.
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

FREEZE_LEAD_MINUTES = 10
TAG_PREFIX = "freeze/"


class FrozenCheckError(RuntimeError):
    """Git could not answer the frozen-state question (fail closed)."""


def tag_name(game_id: str) -> str:
    return f"{TAG_PREFIX}{game_id}"


def freeze_rel(game_id: str) -> str:
    return f"freeze/{game_id}.json"


def parse_ts(value: str | datetime) -> datetime:
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return dt.astimezone(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _git(root: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    full_env = {**os.environ, **(env or {})}
    try:
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, env=full_env)
    except OSError as exc:  # git missing or cwd gone
        raise FrozenCheckError(f"git {' '.join(args)} failed: {exc}") from exc


@dataclass(frozen=True)
class FrozenCheck:
    game_id: str
    state: str
    tag: str
    file_exists: bool
    tag_exists: bool
    tag_commit: str | None
    tag_time_utc: str | None
    before_hard_stop: bool | None
    on_remote: bool | None
    reason: str

    @property
    def frozen(self) -> bool:
        return self.state == "FROZEN"

    def to_dict(self) -> dict:
        return {**asdict(self), "frozen": self.frozen}


def check_frozen(root: Path, game_id: str, start_utc: str | datetime,
                 remote_tags: set[str] | None = None) -> FrozenCheck:
    """Classify one game's freeze state from its Git tag, never from file existence alone."""
    root = Path(root)
    start = parse_ts(start_utc)
    hard_stop = start - timedelta(minutes=FREEZE_LEAD_MINUTES)
    tag = tag_name(game_id)
    file_exists = (root / freeze_rel(game_id)).exists()
    tag_exists = _git(root, "rev-parse", "-q", "--verify", f"refs/tags/{tag}").returncode == 0
    on_remote = (tag in remote_tags) if remote_tags is not None else None
    if not tag_exists:
        state = "UNTAGGED_FILE" if file_exists else "NOT_FROZEN"
        reason = ("freeze file exists but matching tag is missing" if file_exists
                  else "no freeze file and no matching tag")
        return FrozenCheck(game_id, state, tag, file_exists, False, None, None, None, on_remote, reason)

    commit = _git(root, "rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}")
    tag_commit = commit.stdout.strip() if commit.returncode == 0 else None
    blob = _git(root, "show", f"{tag}:{freeze_rel(game_id)}")
    has_blob = blob.returncode == 0
    tagger = _git(root, "for-each-ref", "--format=%(taggerdate:iso-strict)", f"refs/tags/{tag}").stdout.strip()
    stamp = tagger
    if not stamp and tag_commit:
        stamp = _git(root, "log", "-1", "--format=%cI", f"{tag}^{{commit}}").stdout.strip()
    tag_time: datetime | None = None
    if stamp:
        try:
            tag_time = parse_ts(stamp)
        except ValueError:
            tag_time = None
    before = tag_time is not None and tag_time < hard_stop
    tag_time_utc = iso(tag_time) if tag_time else None

    if tag_commit is None or not has_blob:
        state, reason = "TAG_INVALID", f"tag {tag} does not contain {freeze_rel(game_id)}"
    elif tag_time is None:
        state, reason = "TAG_INVALID", f"tag {tag} has no readable creation time"
    elif not before:
        state, reason = "TAG_LATE", f"tag {tag} time {tag_time_utc} is not before hard stop {iso(hard_stop)}"
    elif on_remote is False:
        state, reason = "LOCAL_TAG_ONLY", f"tag {tag} exists locally but not on the remote"
    else:
        state, reason = "FROZEN", f"tag {tag} created {tag_time_utc} before hard stop {iso(hard_stop)}"
    return FrozenCheck(game_id, state, tag, file_exists, True, tag_commit, tag_time_utc, before, on_remote, reason)


def fetch_tags(root: Path, remote: str = "origin", env: dict[str, str] | None = None) -> None:
    """Fetch remote tags so local tag timestamps match what is on GitHub. Raises on failure."""
    res = _git(root, "fetch", "--tags", "--quiet", remote, env=env)
    if res.returncode != 0:
        raise FrozenCheckError(f"git fetch --tags {remote} failed: {res.stderr.strip()}")


def remote_tag_names(root: Path, remote: str = "origin", env: dict[str, str] | None = None) -> set[str]:
    """Names of tags that exist on the remote (without refs/tags/). Raises on failure."""
    res = _git(root, "ls-remote", "--tags", remote, env=env)
    if res.returncode != 0:
        raise FrozenCheckError(f"git ls-remote --tags {remote} failed: {res.stderr.strip()}")
    names: set[str] = set()
    for line in res.stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2 or not parts[1].startswith("refs/tags/"):
            continue
        name = parts[1].removeprefix("refs/tags/")
        if not name.endswith("^{}"):
            names.add(name)
    return names


def verify_remote_tag(root: Path, game_id: str, commit: str, remote: str = "origin",
                      env: dict[str, str] | None = None) -> bool:
    """True when the annotated/lightweight tag on the remote resolves to ``commit``."""
    tag = tag_name(game_id)
    res = _git(root, "ls-remote", "--tags", remote, f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}", env=env)
    if res.returncode != 0:
        raise FrozenCheckError(f"git ls-remote failed: {res.stderr.strip()}")
    peeled: str | None = None
    direct: str | None = None
    for line in res.stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        sha, ref = parts[0], parts[1]
        if ref == f"refs/tags/{tag}^{{}}":
            peeled = sha
        elif ref == f"refs/tags/{tag}":
            direct = sha
    return (peeled or direct) == commit


def verify_commit_on_remote(root: Path, commit: str, branch: str = "main", remote: str = "origin",
                            env: dict[str, str] | None = None) -> bool:
    """True when ``commit`` is contained in the remote ``branch``."""
    res = _git(root, "ls-remote", remote, f"refs/heads/{branch}", env=env)
    if res.returncode != 0:
        raise FrozenCheckError(f"git ls-remote failed: {res.stderr.strip()}")
    if not res.stdout.strip():
        return False
    head = res.stdout.split()[0]
    if head == commit:
        return True
    fetch = _git(root, "fetch", "--quiet", "--no-tags", remote, branch, env=env)
    if fetch.returncode != 0:
        return False
    return _git(root, "merge-base", "--is-ancestor", commit, "FETCH_HEAD", env=env).returncode == 0
