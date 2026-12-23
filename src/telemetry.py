"""Structured JSONL run telemetry.

One line is appended to ``logs/runs.jsonl`` per stage. A line is written on success and on failure,
so a crashed stage is always visible. Lines are written with a single ``O_APPEND`` write.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from src import paths


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_json(obj: Any) -> bytes:
    """Deterministic JSON encoding used for every hash. NaN and infinity are rejected."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str).encode()


@lru_cache(maxsize=1)
def git_sha() -> str:
    """HEAD of the enclosing repository, suffixed ``-dirty`` when uncommitted; ``unversioned`` if none."""
    if not (paths.ROOT / ".git").exists():
        return "unversioned"
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=paths.ROOT, capture_output=True,
                              text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--", "src", "pyproject.toml"],
                               cwd=paths.ROOT, capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unversioned"
    return f"{head}-dirty" if dirty else head


@lru_cache(maxsize=1)
def code_sha256() -> str:
    """Content hash of ``src/*.py``: identifies the code even outside a git checkout."""
    digest = hashlib.sha256()
    for path in sorted((Path(__file__).parent).glob("*.py")):
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


@dataclass
class StageRecord:
    """Mutable record handed to the body of a stage; fill in counts and hashes as they are known."""

    run_id: str
    stage: str
    sport: str | None = None
    git_sha: str = field(default_factory=git_sha)
    code_sha256: str = field(default_factory=code_sha256)
    input_sha256: str | None = None
    started_at_utc: str = ""
    duration_ms: float = 0.0
    row_count: int | None = None
    status: str = "running"
    error: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class RunLogger:
    """Append-only JSONL logger. All stages of one process share a ``run_id``."""

    def __init__(self, path: Path | None = None, run_id: str | None = None) -> None:
        self.path = path or paths.LOGS / "runs.jsonl"
        self.run_id = run_id or f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, record: StageRecord) -> None:
        line = json.dumps(asdict(record), sort_keys=True, default=str) + "\n"
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)

    @contextmanager
    def stage(self, stage: str, sport: str | None = None, input_sha256: str | None = None,
              **extra: Any) -> Iterator[StageRecord]:
        record = StageRecord(self.run_id, stage, sport, input_sha256=input_sha256, extra=extra,
                             started_at_utc=datetime.now(UTC).isoformat())
        start = time.perf_counter()
        try:
            yield record
        except BaseException as exc:
            record.status, record.error = "error", f"{type(exc).__name__}: {exc}"
            raise
        else:
            record.status = "ok"
        finally:
            record.duration_ms = round((time.perf_counter() - start) * 1000, 3)
            self.emit(record)
