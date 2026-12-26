#!/usr/bin/env python3
"""Receipted job wrapper for Holiday Gauntlet operations (stdlib only).

    python3 ops/run_job.py run <job> [--command "..."] [--now ISO] [--root DIR]
    python3 ops/run_job.py status [--root DIR]

Guarantees, in order:
  1. Kill switch. The shared crew flag ``$AGENT_LAB_STATE/bots.paused`` (default
     ``~/.agent-lab/bots.paused``) stops every job. A missing flag means running; a flag that
     exists but cannot be read is a FAILURE with a receipt (R11 fail closed), never a quiet pause.
  2. One instance per job (non-blocking advisory lock). An overlapping tick writes a
     ``skipped_locked`` receipt and exits 0 without running the command.
  3. Timeout + attempts with a small backoff; stdout/stderr are saved to a log file.
  4. A write-once receipt, read back after writing, kept beside the job's evidence.
  5. A final failure is copied to the dead-letter directory and exits 1.
  6. ``ops/state/heartbeats.json`` is updated atomically for the outside watchdog.

Exit codes: 0 = ok / paused / skipped_locked, 1 = failed (also DLQ), 2 = usage/config error.
"""
from __future__ import annotations

import argparse
import fcntl
import getpass
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = "holiday-gauntlet/ops-receipt/v1"
DEFAULT_ROOT = Path(__file__).resolve().parent.parent


def parse_now(value: str | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    text = value.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return dt.astimezone(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def identity() -> str:
    return os.environ.get("HG_OPS_IDENTITY") or os.environ.get("AGENT_LAB_IDENTITY") or (
        f"{getpass.getuser()}@{socket.gethostname()}")


def git_sha(root: Path) -> str | None:
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True)
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True, check=True)
        return None if dirty.stdout.strip() else out.stdout.strip()
    except Exception:  # noqa: BLE001 - not a git checkout
        return None


def default_flag_path() -> Path:
    state = Path(os.environ.get("AGENT_LAB_STATE", str(Path.home() / ".agent-lab")))
    return state / "bots.paused"


def read_pause_flag(flag_path: Path) -> tuple[bool, str | None]:
    """Return (paused, detail). Raises OSError when the flag exists but cannot be read."""
    try:
        st = os.stat(flag_path)
    except FileNotFoundError:
        return False, None
    if not stat_is_regular(st.st_mode):
        raise OSError(f"pause flag is not a readable regular file: {flag_path}")
    text = flag_path.read_text(encoding="utf-8")
    return True, text.strip()


def stat_is_regular(mode: int) -> bool:
    import stat
    return stat.S_ISREG(mode)


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, indent=2, default=str) + "\n"


def write_once(path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as fh:
        fh.write(canonical(payload))
    back = json.loads(path.read_text(encoding="utf-8"))
    if back != json.loads(canonical(payload)):
        raise RuntimeError(f"receipt read-back mismatch at {path}")
    return back


def tail(text: str | None, limit: int = 4000) -> str:
    if not text:
        return ""
    return text[-limit:]


def load_jobs(root: Path) -> dict[str, Any]:
    path = root / "ops" / "jobs.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != "holiday-gauntlet/ops-jobs/v1":
        raise ValueError(f"unexpected jobs schema in {path}")
    return data


def update_heartbeat(state_dir: Path, job: str, entry: dict[str, Any]) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "heartbeats.json"
    lock = state_dir / "heartbeats.lock"
    with lock.open("w") as lock_fh:
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        try:
            current = (json.loads(path.read_text(encoding="utf-8")) if path.exists()
                       else {"schema": "holiday-gauntlet/ops-heartbeats/v1", "jobs": {}})
        except (OSError, json.JSONDecodeError):
            current = {"schema": "holiday-gauntlet/ops-heartbeats/v1", "jobs": {}}
        prev = current.setdefault("jobs", {}).get(job, {})
        merged = dict(prev)
        merged.update(entry)
        if entry.get("last_status") == "ok":
            merged["last_success_utc"] = entry.get("last_run_utc")
            merged["consecutive_failures"] = 0
        elif entry.get("last_status") == "failed":
            merged["last_failure_utc"] = entry.get("last_run_utc")
            merged["consecutive_failures"] = int(prev.get("consecutive_failures", 0)) + 1
        current["jobs"][job] = merged
        current["updated_utc"] = entry.get("last_run_utc")
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(canonical(current), encoding="utf-8")
        os.replace(tmp, path)
        return path


def _apply_heartbeat(state_dir: Path, job: str, status: str, finished: datetime, receipt_path: Path) -> None:
    update_heartbeat(state_dir, job, {
        "last_run_utc": iso(finished),
        "last_status": status,
        "last_receipt": str(receipt_path),
    })


def _finalize(root: Path, receipts_dir: Path, state_dir: Path, dlq_dir: Path, job: str, payload: dict[str, Any],
              failed: bool) -> tuple[Path, int]:
    payload = dict(payload)
    payload["identity"] = payload.get("identity") or identity()
    payload["git_sha"] = git_sha(root)
    finished = parse_now(payload["finished_utc"])
    stamp = finished.strftime("%Y%m%dT%H%M%S.%fZ") + f"-{os.getpid()}"
    path = receipts_dir / job / f"{stamp}.json"
    write_once(path, payload)
    _apply_heartbeat(state_dir, job, payload["status"], finished, path)
    if failed:
        dlq_path = dlq_dir / f"{job}__{stamp}.json"
        write_once(dlq_path, {
            "schema": "holiday-gauntlet/ops-dlq/v1",
            "job": job,
            "receipt": str(path),
            "reason": payload.get("failure_reason") or payload.get("status"),
            "failed_at_utc": payload["finished_utc"],
            "exit_code": payload.get("exit_code"),
        })
    return path, (1 if failed else 0)


def run_job(root: Path, job: str, command_override: str | None = None, now: datetime | None = None,
            flag_path: Path | None = None, receipts_dir: Path | None = None,
            state_dir: Path | None = None, dlq_dir: Path | None = None,
            backoff_seconds: float | None = None, lock_wait: bool = False) -> tuple[Path, int]:
    root = root.resolve()
    jobs_cfg = load_jobs(root)
    defaults = jobs_cfg.get("defaults", {})
    if job not in jobs_cfg.get("jobs", {}):
        raise ValueError(f"unknown job: {job}")
    cfg = dict(defaults)
    cfg.update(jobs_cfg["jobs"][job])
    command = command_override or cfg.get("command")
    if not command:
        raise ValueError(f"job {job} has no command")
    timeout = float(cfg.get("timeout_seconds", 900))
    attempts = max(1, int(cfg.get("attempts", 1)))
    backoff = float(cfg.get("retry_backoff_seconds", 5) if backoff_seconds is None else backoff_seconds)

    flag = flag_path or default_flag_path()
    receipts_dir = receipts_dir or root / "ops" / "receipts"
    state_dir = state_dir or root / "ops" / "state"
    dlq_dir = dlq_dir or root / "ops" / "dlq"
    (state_dir / "locks").mkdir(parents=True, exist_ok=True)
    started = now or datetime.now(UTC)

    lock_path = state_dir / "locks" / f"{job}.lock"
    with lock_path.open("w") as lock_fh:
        flags = fcntl.LOCK_EX if lock_wait else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(lock_fh, flags)
        except BlockingIOError:
            payload = {
                "schema": SCHEMA, "job": job, "status": "skipped_locked", "started_utc": iso(started),
                "finished_utc": iso(datetime.now(UTC)), "command": command, "exit_code": None,
                "timeout_seconds": timeout, "attempts": [], "failure_reason": "job lock is held by another run",
            }
            return _finalize(root, receipts_dir, state_dir, dlq_dir, job, payload, failed=False)

        # Kill switch (R29 + R11): readable -> paused receipt; unreadable -> failure.
        try:
            paused, detail = read_pause_flag(flag)
            flag_error = None
        except OSError as exc:
            paused, detail, flag_error = False, None, str(exc)

        if flag_error:
            payload = {
                "schema": SCHEMA, "job": job, "status": "failed", "started_utc": iso(started),
                "finished_utc": iso(datetime.now(UTC)), "command": command, "exit_code": None,
                "timeout_seconds": timeout, "attempts": [], "flag_path": str(flag),
                "failure_reason": f"pause flag unreadable: {flag_error}",
            }
            return _finalize(root, receipts_dir, state_dir, dlq_dir, job, payload, failed=True)

        if paused:
            payload = {
                "schema": SCHEMA, "job": job, "status": "paused", "started_utc": iso(started),
                "finished_utc": iso(datetime.now(UTC)), "command": command, "exit_code": None,
                "timeout_seconds": timeout, "attempts": [], "flag_path": str(flag), "flag_detail": detail,
                "failure_reason": "paused by bots-off flag (R29)",
            }
            return _finalize(root, receipts_dir, state_dir, dlq_dir, job, payload, failed=False)

        attempt_records: list[dict[str, Any]] = []
        success = False
        failure_reason = None
        final_exit: int | None = None
        stdout_all, stderr_all = [], []
        for index in range(1, attempts + 1):
            a_start = time.monotonic()
            t0 = datetime.now(UTC)
            timed_out = False
            try:
                proc = subprocess.run(command, shell=True, cwd=root, capture_output=True, text=True,
                                      timeout=timeout)
                code = proc.returncode
                out, err = proc.stdout, proc.stderr
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                code = None
                out = (exc.stdout if isinstance(exc.stdout, str)
                       else (exc.stdout or b"").decode(errors="replace"))
                err = (exc.stderr if isinstance(exc.stderr, str)
                       else (exc.stderr or b"").decode(errors="replace"))
            dur_ms = round((time.monotonic() - a_start) * 1000, 1)
            stdout_all.append(out)
            stderr_all.append(err)
            attempt_records.append({
                "attempt": index, "started_utc": iso(t0), "finished_utc": iso(datetime.now(UTC)),
                "duration_ms": dur_ms, "exit_code": code, "timed_out": timed_out,
            })
            if not timed_out and code == 0:
                success = True
                final_exit = 0
                failure_reason = None
                break
            final_exit = code
            failure_reason = "timeout" if timed_out else f"exit code {code}"
            if index < attempts and backoff > 0:
                time.sleep(backoff)

        finished = datetime.now(UTC)
        log_dir = state_dir / "logs" / job
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / (finished.strftime("%Y%m%dT%H%M%S.%fZ") + f"-{os.getpid()}.log")
        log_path.write_text(
            "".join(f"--- attempt {i + 1} stdout ---\n{o}\n--- attempt {i + 1} stderr ---\n{e}\n"
                    for i, (o, e) in enumerate(zip(stdout_all, stderr_all, strict=True))),
            encoding="utf-8",
        )
        payload = {
            "schema": SCHEMA, "job": job, "status": "ok" if success else "failed",
            "started_utc": iso(started), "finished_utc": iso(finished), "command": command,
            "exit_code": final_exit, "timeout_seconds": timeout, "attempts": attempt_records,
            "failure_reason": failure_reason, "stdout_tail": tail("\n".join(stdout_all)),
            "stderr_tail": tail("\n".join(stderr_all)), "log_path": str(log_path),
            "flag_path": str(flag),
        }
        return _finalize(root, receipts_dir, state_dir, dlq_dir, job, payload, failed=not success)


def status(root: Path, state_dir: Path | None = None) -> dict[str, Any]:
    root = root.resolve()
    state_dir = state_dir or root / "ops" / "state"
    path = state_dir / "heartbeats.json"
    heartbeats = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"jobs": {}}
    flag = default_flag_path()
    try:
        paused, _ = read_pause_flag(flag)
        flag_state = "paused" if paused else "running"
    except OSError as exc:
        flag_state = f"unreadable: {exc}"
    return {"flag_path": str(flag), "flag_state": flag_state, "heartbeats": heartbeats.get("jobs", {})}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("job")
    run.add_argument("--command", help="override the command from ops/jobs.json (rehearsal only)")
    run.add_argument("--now", help="ISO timestamp for started_utc")
    run.add_argument("--flag-path", type=Path)
    run.add_argument("--receipts-dir", type=Path)
    run.add_argument("--state-dir", type=Path)
    run.add_argument("--dlq-dir", type=Path)
    run.add_argument("--backoff-seconds", type=float)
    run.add_argument("--wait-lock", action="store_true")
    st = sub.add_parser("status")
    st.add_argument("--state-dir", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.cmd == "run":
            path, code = run_job(
                args.root, args.job, command_override=args.command, now=parse_now(args.now),
                flag_path=args.flag_path, receipts_dir=args.receipts_dir, state_dir=args.state_dir,
                dlq_dir=args.dlq_dir, backoff_seconds=args.backoff_seconds, lock_wait=args.wait_lock)
            payload = json.loads(path.read_text(encoding="utf-8"))
            print(canonical({"receipt": str(path), "status": payload["status"], "exit_code": code}).rstrip())
            if payload["status"] == "paused":
                print(f"paused (flag: {payload['flag_path']})")
            return code
        print(canonical(status(args.root, args.state_dir)).rstrip())
        return 0
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
