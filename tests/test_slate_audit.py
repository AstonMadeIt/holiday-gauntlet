"""Slate auditor tests: one per classification status plus CLI, date boundary and read-only checks."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ops import frozen, slate_audit  # noqa: E402

NOW = datetime(2026, 12, 25, 19, 0, tzinfo=UTC)  # 13:00 CT
DATE = "2026-12-25"


def ts(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def git(root: Path, *args: str, env: dict | None = None, check: bool = True) -> subprocess.CompletedProcess:
    full = {**os.environ, **(env or {})}
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, env=full, check=check)


def init_git(root: Path) -> None:
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "test")
    git(root, "config", "user.email", "test@example.invalid")


def commit_files(root: Path, files: dict[str, str], message: str, when: datetime) -> str:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        git(root, "add", rel)
    stamp = ts(when)
    env = {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    git(root, "-c", "user.name=test", "-c", "user.email=test@example.invalid",
        "commit", "-q", "-m", message, env=env)
    return git(root, "rev-parse", "HEAD").stdout.strip()


def tag(root: Path, name: str, when: datetime) -> None:
    stamp = ts(when)
    env = {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    git(root, "-c", "user.name=test", "-c", "user.email=test@example.invalid",
        "tag", "-a", name, "-m", name, env=env)


def commit_and_tag(root: Path, rel: str, content: str, name: str, when: datetime) -> str:
    commit = commit_files(root, {rel: content}, f"tag {name}", when)
    tag(root, name, when)
    return commit


def make_root(tmp_path: Path, games: list[dict] | None = None) -> Path:
    root = tmp_path / "hg"
    (root / "site" / "data").mkdir(parents=True)
    (root / "ops").mkdir(parents=True, exist_ok=True)
    (root / "freeze").mkdir(exist_ok=True)
    slate = games if games is not None else []
    (root / "site" / "data" / "dashboard.json").write_text(json.dumps({"slate": slate}))
    (root / "ops" / "watchdog.json").write_text(json.dumps({"grace_minutes": 20}))
    return root


def game(game_id: str, start: datetime, **extra) -> dict:
    return {"game_id": game_id, "sport": "NBA", "away": "AWY", "home": "HOM", "start_utc": ts(start),
            "status": "PENDING", "modelled": True, **extra}


def setup_remote(root: Path, tmp_path: Path) -> Path:
    init_git(root)
    commit_files(root, {"README.md": "base\n"}, "base", NOW - timedelta(days=1))
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    git(root, "remote", "add", "origin", str(bare))
    git(root, "push", "-q", "origin", "main")
    return bare


def push_main_and_tag(root: Path, name: str) -> None:
    git(root, "push", "-q", "origin", "main")
    git(root, "push", "-q", "origin", f"refs/tags/{name}")


def freeze_content(game_id: str, start: datetime) -> str:
    return json.dumps({"game_id": game_id, "start_utc": ts(start)}, sort_keys=True) + "\n"


def one_row(result: dict) -> dict:
    assert len(result["rows"]) == 1
    return result["rows"][0]


def test_ok_tagged_before_hard_stop_on_main_and_bytes_match(tmp_path):
    start = datetime(2026, 12, 25, 18, 0, tzinfo=UTC)
    gid = "g-ok"
    root = make_root(tmp_path, [game(gid, start)])
    setup_remote(root, tmp_path)
    commit_and_tag(root, f"freeze/{gid}.json", freeze_content(gid, start), f"freeze/{gid}",
                   start - timedelta(minutes=55))
    push_main_and_tag(root, f"freeze/{gid}")

    result = slate_audit.audit(root, DATE, NOW)
    row = one_row(result)
    assert row["status"] == "OK"
    assert row["on_main"] is True and row["bytes_match"] is True
    assert result["counts"]["OK"] == 1 and result["exit_code"] == 0


def test_not_merged_valid_tag_absent_from_origin_main(tmp_path):
    start = datetime(2026, 12, 25, 19, 0, tzinfo=UTC)
    gid = "g-unmerged"
    root = make_root(tmp_path, [game(gid, start)])
    setup_remote(root, tmp_path)
    commit_and_tag(root, f"freeze/{gid}.json", freeze_content(gid, start), f"freeze/{gid}",
                   start - timedelta(minutes=55))
    git(root, "push", "-q", "origin", f"refs/tags/freeze/{gid}")  # tag on remote, commit not on main

    result = slate_audit.audit(root, DATE, NOW)
    row = one_row(result)
    assert row["status"] == "NOT_MERGED"
    assert row["on_main"] is False
    assert result["exit_code"] == 1


def test_missed_no_tag_with_missed_freeze_receipt(tmp_path):
    start = datetime(2026, 12, 25, 18, 0, tzinfo=UTC)
    gid = "g-missed"
    root = make_root(tmp_path, [game(gid, start)])
    setup_remote(root, tmp_path)
    (root / "ops" / "missed-freeze").mkdir(parents=True)
    (root / "ops" / "missed-freeze" / f"{gid}.json").write_text(json.dumps({"game_id": gid}))

    result = slate_audit.audit(root, DATE, NOW)
    assert one_row(result)["status"] == "MISSED"
    assert result["exit_code"] == 0


def test_missed_freeze_receipt_on_ops_state_branch_counts_as_missed(tmp_path):
    start = datetime(2026, 12, 25, 18, 0, tzinfo=UTC)
    gid = "g-state"
    root = make_root(tmp_path, [game(gid, start)])
    bare = setup_remote(root, tmp_path)
    # Publish a missed-freeze receipt only on the ops-state branch.
    state_rel = f"ops/missed-freeze/{gid}.json"
    commit_files(root, {state_rel: json.dumps({"game_id": gid})}, "ops-state receipt",
                 start - timedelta(minutes=40))
    git(root, "push", "-q", "origin", "HEAD:refs/heads/ops-state")
    git(root, "fetch", "-q", "origin", "ops-state:refs/remotes/origin/ops-state")
    git(root, "reset", "-q", "--hard", "origin/main")
    assert git(bare, "rev-parse", "refs/heads/main").stdout.strip() == git(root, "rev-parse", "main").stdout.strip()

    result = slate_audit.audit(root, DATE, NOW)
    assert one_row(result)["status"] == "MISSED"


def test_unaccounted_past_hard_stop_without_tag_or_record(tmp_path):
    start = datetime(2026, 12, 25, 18, 0, tzinfo=UTC)
    gid = "g-unaccounted"
    root = make_root(tmp_path, [game(gid, start)])
    setup_remote(root, tmp_path)

    result = slate_audit.audit(root, DATE, NOW)
    assert one_row(result)["status"] == "UNACCOUNTED"
    assert result["exit_code"] == 1


def test_invalid_late_tag(tmp_path):
    start = datetime(2026, 12, 25, 18, 0, tzinfo=UTC)
    gid = "g-late"
    root = make_root(tmp_path, [game(gid, start)])
    setup_remote(root, tmp_path)
    commit_and_tag(root, f"freeze/{gid}.json", freeze_content(gid, start), f"freeze/{gid}",
                   start - timedelta(minutes=2))  # after the T-10m hard stop
    push_main_and_tag(root, f"freeze/{gid}")

    result = slate_audit.audit(root, DATE, NOW)
    row = one_row(result)
    assert row["status"] == "INVALID"
    assert "TAG_LATE" in row["detail"] or "hard stop" in row["detail"]
    assert result["exit_code"] == 1


def test_invalid_byte_mismatch_between_tag_and_main(tmp_path):
    start = datetime(2026, 12, 25, 18, 0, tzinfo=UTC)
    gid = "g-tampered"
    root = make_root(tmp_path, [game(gid, start)])
    setup_remote(root, tmp_path)
    rel = f"freeze/{gid}.json"
    commit_and_tag(root, rel, freeze_content(gid, start), f"freeze/{gid}", start - timedelta(minutes=55))
    push_main_and_tag(root, f"freeze/{gid}")
    # A later commit on main changes the bytes after tagging.
    commit_files(root, {rel: '{"game_id": "g-tampered", "tampered": true}\n'}, "edit freeze on main",
                 start - timedelta(minutes=5))
    git(root, "push", "-q", "origin", "main")

    result = slate_audit.audit(root, DATE, NOW)
    row = one_row(result)
    assert row["status"] == "INVALID"
    assert row["on_main"] is True and row["bytes_match"] is False
    assert result["exit_code"] == 1


def test_pending_hard_stop_not_reached(tmp_path):
    start = datetime(2026, 12, 25, 20, 0, tzinfo=UTC)  # 14:00 CT, hard stop 19:50Z > NOW 19:00Z
    gid = "g-pending"
    root = make_root(tmp_path, [game(gid, start)])
    setup_remote(root, tmp_path)

    result = slate_audit.audit(root, DATE, NOW)
    assert one_row(result)["status"] == "PENDING"
    assert result["exit_code"] == 0


def test_filters_by_central_date_and_modelled_only(tmp_path):
    # 03:30Z on Dec 25 is 21:30 CT on Dec 24 -> belongs to Dec 24, not Dec 25.
    dec24_ct = datetime(2026, 12, 25, 3, 30, tzinfo=UTC)
    # 01:15Z on Dec 26 is 19:15 CT on Dec 25 -> belongs to Dec 25.
    dec25_ct = datetime(2026, 12, 26, 1, 15, tzinfo=UTC)
    root = make_root(tmp_path, [
        game("g-dec24-ct", dec24_ct),
        game("g-dec25-ct", dec25_ct),
        game("g-unmodelled", dec25_ct, modelled=False),
    ])
    setup_remote(root, tmp_path)

    result = slate_audit.audit(root, DATE, NOW)
    assert [row["game_id"] for row in result["rows"]] == ["g-dec25-ct"]
    assert result["rows"][0]["start_ct"] == "2026-12-25T19:15:00-06:00"


def test_cli_prints_table_and_counts_and_exits_nonzero_on_findings(tmp_path):
    start = datetime(2026, 12, 25, 18, 0, tzinfo=UTC)
    root = make_root(tmp_path, [game("g-unaccounted", start)])
    setup_remote(root, tmp_path)

    proc = subprocess.run(
        [sys.executable, str(ROOT / "ops" / "slate_audit.py"), "--root", str(root),
         "--date", DATE, "--now", ts(NOW)],
        capture_output=True, text=True,
    )
    assert proc.returncode == 1
    assert "g-unaccounted" in proc.stdout and "UNACCOUNTED" in proc.stdout
    assert "UNACCOUNTED=1" in proc.stdout


def test_cli_exits_zero_when_only_ok_missed_pending(tmp_path):
    ok_start = datetime(2026, 12, 25, 18, 0, tzinfo=UTC)
    missed_start = datetime(2026, 12, 25, 18, 0, tzinfo=UTC)
    pending_start = datetime(2026, 12, 25, 20, 0, tzinfo=UTC)
    root = make_root(tmp_path, [
        game("g-ok", ok_start),
        game("g-missed", missed_start),
        game("g-pending", pending_start),
    ])
    setup_remote(root, tmp_path)
    commit_and_tag(root, "freeze/g-ok.json", freeze_content("g-ok", ok_start), "freeze/g-ok",
                   ok_start - timedelta(minutes=55))
    push_main_and_tag(root, "freeze/g-ok")
    (root / "ops" / "missed-freeze").mkdir(parents=True)
    (root / "ops" / "missed-freeze" / "g-missed.json").write_text(json.dumps({"game_id": "g-missed"}))

    proc = subprocess.run(
        [sys.executable, str(ROOT / "ops" / "slate_audit.py"), "--root", str(root),
         "--date", DATE, "--now", ts(NOW)],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "OK=1" in proc.stdout and "MISSED=1" in proc.stdout and "PENDING=1" in proc.stdout


def test_auditor_is_read_only(tmp_path):
    start = datetime(2026, 12, 25, 18, 0, tzinfo=UTC)
    gid = "g-ro"
    root = make_root(tmp_path, [game(gid, start)])
    setup_remote(root, tmp_path)
    commit_and_tag(root, f"freeze/{gid}.json", freeze_content(gid, start), f"freeze/{gid}",
                   start - timedelta(minutes=55))
    push_main_and_tag(root, f"freeze/{gid}")
    (root / "ops" / "missed-freeze").mkdir(parents=True)
    (root / "ops" / "missed-freeze" / "existing.json").write_text("{}")

    def snapshot() -> dict:
        files = {str(p.relative_to(root)): p.read_bytes()
                 for p in root.rglob("*") if p.is_file() and ".git" not in p.parts}
        return {
            "files": files,
            "main": git(root, "rev-parse", "refs/heads/main").stdout.strip(),
            "tags": git(root, "tag", "-l").stdout,
            "status": git(root, "status", "--porcelain").stdout,
        }

    before = snapshot()
    slate_audit.audit(root, DATE, NOW)
    after = snapshot()
    assert after == before


def test_parse_now_and_bad_date_are_rejected(tmp_path):
    root = make_root(tmp_path, [])
    setup_remote(root, tmp_path)
    try:
        slate_audit.audit(root, "2026-13-40", NOW)
    except ValueError:
        pass
    else:
        raise AssertionError("bad date must raise ValueError")
    assert frozen.FREEZE_LEAD_MINUTES == 10
