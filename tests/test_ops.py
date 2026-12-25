"""Ops layer tests: job wrapper, pause flag, DLQ, missed-freeze receipts, watchdog, schedules."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import plistlib
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ops import (  # noqa: E402
    freeze_cycle,
    freeze_publish,
    freeze_window,
    frozen,
    identity,
    missed_freeze,
    publish_state,
    run_job,
    watchdog,
)
from ops.schedule import render as schedule_render  # noqa: E402
from src import freeze_v2 as fz  # noqa: E402
from src.features import FREEZE_LEAD  # noqa: E402

NOW = datetime(2026, 12, 25, 19, 0, tzinfo=UTC)


def ts(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def git(root: Path, *args: str, env: dict | None = None, check: bool = True) -> subprocess.CompletedProcess:
    full = {**os.environ, **(env or {})}
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, env=full, check=check)


def init_git(root: Path) -> None:
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "test")
    git(root, "config", "user.email", "test@example.invalid")


def commit_and_tag(root: Path, rel: str, content: str, tag: str, when: datetime) -> str:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    git(root, "add", rel)
    stamp = ts(when)
    env = {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    git(root, "-c", "user.name=test", "-c", "user.email=test@example.invalid",
        "commit", "-q", "-m", f"tag {tag}", env=env)
    git(root, "-c", "user.name=test", "-c", "user.email=test@example.invalid",
        "tag", "-a", tag, "-m", tag, env=env)
    return git(root, "rev-parse", "HEAD").stdout.strip()


def make_root(tmp_path: Path, games: list[dict] | None = None, jobs: dict | None = None) -> Path:
    root = tmp_path / "hg"
    (root / "site" / "data").mkdir(parents=True)
    (root / "ops").mkdir(parents=True, exist_ok=True)
    (root / "freeze").mkdir(exist_ok=True)
    slate = games if games is not None else []
    (root / "site" / "data" / "dashboard.json").write_text(json.dumps({"slate": slate}))
    (root / "ops" / "jobs.json").write_text(json.dumps({
        "schema": "holiday-gauntlet/ops-jobs/v1",
        "defaults": {"timeout_seconds": 10, "attempts": 1, "retry_backoff_seconds": 0},
        "jobs": jobs or {
            "ok": {"command": "true", "timeout_seconds": 10, "attempts": 1},
        },
    }))
    (root / "ops" / "watchdog.json").write_text(json.dumps({"grace_minutes": 20}))
    return root


def game(game_id: str, start: datetime, **extra) -> dict:
    return {"game_id": game_id, "sport": "NFL", "away": "AWY", "home": "HOM", "start_utc": ts(start),
            "status": "PENDING", **extra}


def test_runner_writes_readable_receipt_and_heartbeat(tmp_path):
    root = make_root(tmp_path, jobs={"hello": {"command": "printf hello", "timeout_seconds": 10, "attempts": 1}})
    flag = tmp_path / "nostate" / "bots.paused"
    receipt_path, code = run_job.run_job(root, "hello", flag_path=flag, backoff_seconds=0)
    assert code == 0
    receipt = json.loads(receipt_path.read_text())
    assert receipt["schema"] == "holiday-gauntlet/ops-receipt/v1"
    assert receipt["status"] == "ok" and receipt["stdout_tail"] == "hello" and receipt["exit_code"] == 0
    hb = json.loads((root / "ops" / "state" / "heartbeats.json").read_text())
    assert hb["jobs"]["hello"]["last_status"] == "ok"
    assert hb["jobs"]["hello"]["consecutive_failures"] == 0
    assert Path(receipt["log_path"]).exists()


def test_pause_flag_stops_job_and_writes_paused_receipt(tmp_path):
    root = make_root(tmp_path, jobs={"marker": {"command": "touch ran.marker", "timeout_seconds": 10, "attempts": 1}})
    flag = tmp_path / "state" / "bots.paused"
    flag.parent.mkdir()
    flag.write_text("2026-12-25T19:00:00Z\n")
    receipt_path, code = run_job.run_job(root, "marker", flag_path=flag)
    assert code == 0
    assert not (root / "ran.marker").exists(), "paused job must not run its command"
    receipt = json.loads(receipt_path.read_text())
    assert receipt["status"] == "paused"
    out = subprocess.run([sys.executable, str(ROOT / "ops" / "run_job.py"), "--root", str(root),
                          "run", "marker", "--flag-path", str(flag)], capture_output=True, text=True)
    assert "paused (flag:" in out.stdout


def test_unreadable_pause_flag_fails_closed(tmp_path):
    root = make_root(tmp_path, jobs={"marker": {"command": "touch ran.marker", "timeout_seconds": 10, "attempts": 1}})
    flag = tmp_path / "state" / "bots.paused"
    flag.mkdir(parents=True)  # exists but is not a readable file
    receipt_path, code = run_job.run_job(root, "marker", flag_path=flag)
    assert code == 1
    assert not (root / "ran.marker").exists()
    receipt = json.loads(receipt_path.read_text())
    assert receipt["status"] == "failed" and "pause flag unreadable" in receipt["failure_reason"]
    dlq = list((root / "ops" / "dlq").glob("marker__*.json"))
    assert len(dlq) == 1 and json.loads(dlq[0].read_text())["job"] == "marker"


def test_timeout_fails_retries_are_recorded_and_dlq_written(tmp_path):
    root = make_root(tmp_path, jobs={
        "slow": {"command": f"{sys.executable} -c 'import time; time.sleep(2)'",
                 "timeout_seconds": 0.2, "attempts": 1},
        "flaky": {"command": f"{sys.executable} -c \"import pathlib,sys; p=pathlib.Path('counter'); "
                             "n=int(p.read_text())+1 if p.exists() else 1; p.write_text(str(n)); "
                             "sys.exit(0 if n==2 else 1)\"",
                  "timeout_seconds": 10, "attempts": 2},
    })
    flag = tmp_path / "nostate" / "bots.paused"
    slow_path, slow_code = run_job.run_job(root, "slow", flag_path=flag, backoff_seconds=0)
    slow = json.loads(slow_path.read_text())
    assert slow_code == 1 and slow["status"] == "failed" and slow["failure_reason"] == "timeout"
    assert slow["attempts"][0]["timed_out"] is True
    assert len(list((root / "ops" / "dlq").glob("slow__*.json"))) == 1

    flaky_path, flaky_code = run_job.run_job(root, "flaky", flag_path=flag)
    flaky = json.loads(flaky_path.read_text())
    assert flaky_code == 0 and flaky["status"] == "ok" and len(flaky["attempts"]) == 2


def test_lock_skips_overlapping_run(tmp_path):
    root = make_root(tmp_path, jobs={"busy": {"command": "true", "timeout_seconds": 10, "attempts": 1}})
    lock_path = root / "ops" / "state" / "locks" / "busy.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        receipt_path, code = run_job.run_job(root, "busy", flag_path=tmp_path / "nostate" / "bots.paused")
    assert code == 0
    assert json.loads(receipt_path.read_text())["status"] == "skipped_locked"


def test_missed_freeze_receipts_are_write_once_and_never_touch_freeze(tmp_path):
    assert missed_freeze.FREEZE_LEAD_MINUTES * 60 == int(FREEZE_LEAD.total_seconds())
    past = NOW - timedelta(hours=2)
    future = NOW + timedelta(hours=2)
    frozen_past = NOW - timedelta(hours=3)
    root = make_root(tmp_path, games=[
        game("g-missed", past),
        game("g-future", future),
        game("g-frozen", frozen_past),
        game("g-untagged", past),
    ])
    init_git(root)
    # A tagged freeze created before its hard stop is frozen; an untagged file is NOT frozen.
    commit_and_tag(root, "freeze/g-frozen.json", '{"game_id":"g-frozen"}', "freeze/g-frozen",
                   frozen_past - timedelta(hours=1))
    (root / "freeze" / "g-untagged.json").write_text('{"game_id":"g-untagged"}')
    report = missed_freeze.check_missed(root, NOW)
    assert report["created"] == ["g-missed", "g-untagged"]
    assert report["frozen"] == ["g-frozen"]
    receipt_path = root / "ops" / "missed-freeze" / "g-missed.json"
    receipt = json.loads(receipt_path.read_text())
    assert receipt["schema"] == "holiday-gauntlet/missed-freeze/v1"
    assert receipt["backfilled"] is False
    assert receipt["hard_stop_utc"] == ts(past - FREEZE_LEAD)
    assert receipt["detected_at_utc"] == ts(NOW)
    assert receipt["tag_state"] == "NOT_FROZEN"
    untagged_receipt = json.loads((root / "ops" / "missed-freeze" / "g-untagged.json").read_text())
    assert untagged_receipt["tag_state"] == "UNTAGGED_FILE"
    assert untagged_receipt["freeze_file_untagged"] is True
    assert not (root / "freeze" / "g-missed.json").exists()
    frozen_bytes = (root / "freeze" / "g-frozen.json").read_bytes()
    before = receipt_path.read_bytes()
    again = missed_freeze.check_missed(root, NOW + timedelta(minutes=5))
    assert again["created"] == [] and again["already_recorded"] == ["g-missed", "g-untagged"]
    assert receipt_path.read_bytes() == before, "missed receipt must never be overwritten"
    assert (root / "freeze" / "g-frozen.json").read_bytes() == frozen_bytes


def test_missed_freeze_tag_after_hard_stop_is_still_missed(tmp_path):
    past = NOW - timedelta(hours=2)
    root = make_root(tmp_path, games=[game("g-late-tag", past)])
    init_git(root)
    # tag created an hour after the hard stop: not a valid freeze
    commit_and_tag(root, "freeze/g-late-tag.json", '{"game_id":"g-late-tag"}', "freeze/g-late-tag",
                   past + timedelta(hours=1))
    report = missed_freeze.check_missed(root, NOW)
    assert report["created"] == ["g-late-tag"]
    receipt = json.loads((root / "ops" / "missed-freeze" / "g-late-tag.json").read_text())
    assert receipt["tag_state"] == "TAG_LATE"


def test_missed_freeze_fails_closed_without_a_slate(tmp_path):
    root = make_root(tmp_path, games=[])
    with pytest.raises(ValueError):
        missed_freeze.check_missed(root, NOW)


def test_freeze_window_plan_only_selects_games_inside_window_and_requires_tags(tmp_path):
    now = datetime(2026, 12, 25, 19, 0, tzinfo=UTC)
    root = make_root(tmp_path, games=[
        game("due", now + timedelta(minutes=20)),       # hard stop in 10 minutes
        game("late", now + timedelta(minutes=90)),      # hard stop in 80 minutes
        game("past", now - timedelta(minutes=30)),      # hard stop passed
        game("untagged", now + timedelta(minutes=20)),  # file exists, no tag: NOT frozen
        game("tagged", now + timedelta(minutes=20)),    # tagged before hard stop: frozen
    ])
    init_git(root)
    (root / "freeze" / "untagged.json").write_text("{}")
    commit_and_tag(root, "freeze/tagged.json", "{}", "freeze/tagged", now - timedelta(hours=1))
    plan = freeze_window.plan(root, now, within_minutes=30)
    assert plan["action"] == "freeze"
    assert [g["game_id"] for g in plan["games"]] == ["due", "untagged"]
    by_id = {g["game_id"]: g for g in plan["games"]}
    assert by_id["untagged"]["frozen_state"] == "UNTAGGED_FILE"
    assert plan["frozen_skipped"] == ["tagged"]
    assert plan["dates"] == ["2026-12-25"]
    # With remote tags checked, a local-only tag does not count as frozen on GitHub.
    remote_plan = freeze_window.plan(root, now, within_minutes=30, remote_tags=set())
    assert [g["game_id"] for g in remote_plan["games"]] == ["due", "untagged", "tagged"]
    assert {g["game_id"]: g for g in remote_plan["games"]}["tagged"]["frozen_state"] == "LOCAL_TAG_ONLY"
    remote_ok = freeze_window.plan(root, now, within_minutes=30, remote_tags={"freeze/tagged"})
    assert [g["game_id"] for g in remote_ok["games"]] == ["due", "untagged"]
    assert remote_ok["remote_tags_checked"] is True
    empty = freeze_window.plan(root, now + timedelta(hours=4), within_minutes=5)
    assert empty["action"] == "skip"


def test_freeze_slate_selection_freezes_only_due_games():
    now = NOW
    snaps = [
        SimpleNamespace(game_uid="due", start_utc=now + timedelta(minutes=20)),
        SimpleNamespace(game_uid="other-due", start_utc=now + timedelta(minutes=15)),
        SimpleNamespace(game_uid="later", start_utc=now + timedelta(minutes=90)),
        SimpleNamespace(game_uid="past", start_utc=now - timedelta(minutes=30)),
    ]
    due, late = fz.select_due_snapshots(snaps, now, within=timedelta(minutes=30))
    assert [s.game_uid for s in due] == ["due", "other-due"] and late == ["past"]
    due_only, late_only = fz.select_due_snapshots(snaps, now, within=timedelta(minutes=30),
                                                  only_game_ids=frozenset({"due"}))
    assert [s.game_uid for s in due_only] == ["due"] and late_only == []


def test_freeze_cycle_scopes_freeze_v2_to_due_games(tmp_path):
    root = make_root(tmp_path, games=[
        game("due1", NOW + timedelta(minutes=20)),
        game("due2", NOW + timedelta(minutes=25)),
        game("late", NOW + timedelta(minutes=90)),
        game("past", NOW - timedelta(minutes=30)),
    ])
    seen: list[list[str]] = []

    def runner(cmd: list[str], cwd: Path) -> int:
        seen.append(cmd)
        ids = cmd[cmd.index("--game-ids") + 1:]
        for gid in ids:
            (cwd / "freeze").mkdir(exist_ok=True)
            (cwd / "freeze" / f"{gid}.json").write_text("{}")
        return 0

    report = freeze_cycle.run_cycle(root, now=NOW, within_minutes=30, official=False, env={},
                                    freeze_runner=runner, prepare_tags=lambda _: set())
    assert report["exit_code"] == 0
    assert len(seen) == 1
    cmd = seen[0]
    assert cmd[cmd.index("--within-minutes") + 1] == "30"
    assert "official" not in cmd
    assert set(cmd[cmd.index("--game-ids") + 1:]) == {"due1", "due2"}
    assert report["missing"] == []


def test_freeze_cycle_missing_due_game_fails_closed(tmp_path):
    root = make_root(tmp_path, games=[game("due1", NOW + timedelta(minutes=20)),
                                      game("due2", NOW + timedelta(minutes=25))])

    def runner(cmd: list[str], cwd: Path) -> int:
        (cwd / "freeze" / "due1.json").write_text("{}")  # due2 never frozen
        return 0

    report = freeze_cycle.run_cycle(root, now=NOW, within_minutes=30, official=False, env={},
                                    freeze_runner=runner, prepare_tags=lambda _: set())
    assert report["exit_code"] == 1 and report["missing"] == ["due2"]


def test_freeze_cycle_official_requires_flag_identity_and_publishes(tmp_path):
    root = make_root(tmp_path, games=[game("due", NOW + timedelta(minutes=20))])
    with pytest.raises(ValueError):
        freeze_cycle.run_cycle(root, now=NOW, within_minutes=30, official=True, env={},
                               freeze_runner=lambda c, r: 0, prepare_tags=lambda _: set())
    calls: list[str] = []

    def checker(root: Path, env: dict | None = None) -> dict:
        calls.append("identity")
        return {"login": "bot", "admin": False, "push": True}

    def runner(cmd: list[str], cwd: Path) -> int:
        calls.append("freeze")
        assert "--official" in cmd
        (cwd / "freeze" / "due.json").write_text("{}")
        return 0

    published: list[tuple] = []

    def publisher(root: Path, ids: list[str], **kw) -> dict:
        calls.append("publish")
        published.append((tuple(ids), kw.get("push"), kw.get("now")))
        return {"ok": True}

    report = freeze_cycle.run_cycle(root, now=NOW, within_minutes=30, official=True,
                                    env={"HG_FREEZE_OFFICIAL": "1"}, freeze_runner=runner,
                                    publisher=publisher, identity_checker=checker,
                                    prepare_tags=lambda _: set())
    assert report["exit_code"] == 0 and calls == ["identity", "freeze", "publish"]
    assert published == [(("due",), True, NOW)]


def test_identity_requires_declared_non_admin_machine_login(tmp_path):
    def fake_gh(login: str, admin: bool, push: bool = True):
        def run(args: list[str], root: Path) -> subprocess.CompletedProcess:
            if args[:2] == ["api", "user"]:
                return subprocess.CompletedProcess(args, 0, login + "\n", "")
            return subprocess.CompletedProcess(args, 0, json.dumps({"permissions": {"admin": admin, "push": push}}), "")
        return run

    with pytest.raises(identity.IdentityError, match="HG_OPS_MACHINE_LOGIN is not set"):
        identity.require_machine(tmp_path, env={}, gh=fake_gh("bot", False), repo="o/r")
    with pytest.raises(identity.IdentityError, match="does not match"):
        identity.require_machine(tmp_path, env={"HG_OPS_MACHINE_LOGIN": "bot"},
                                 gh=fake_gh("AstonMadeIt", True), repo="o/r")
    with pytest.raises(identity.IdentityError, match="admin permission"):
        identity.require_machine(tmp_path, env={"HG_OPS_MACHINE_LOGIN": "AstonMadeIt"},
                                 gh=fake_gh("AstonMadeIt", True), repo="o/r")
    ok = identity.require_machine(tmp_path, env={"HG_OPS_MACHINE_LOGIN": "bot"},
                                  gh=fake_gh("bot", False), repo="o/r")
    assert ok == {"login": "bot", "repo": "o/r", "admin": False, "push": True}


def _write_freeze(root: Path, game_id: str, start: datetime, frozen_at: datetime, mode: str = "official") -> None:
    root.joinpath("freeze").mkdir(exist_ok=True)
    doc = {"schema": "holiday-gauntlet/freeze/v2", "mode": mode, "game_id": game_id, "sport": "nba",
           "start_utc": start.isoformat(), "frozen_at_utc": frozen_at.isoformat(),
           "hard_stop_utc": (start - FREEZE_LEAD).isoformat()}
    payload = (json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n").encode()
    (root / "freeze" / f"{game_id}.json").write_bytes(payload)
    (root / "freeze" / f"{game_id}.receipt.json").write_text(json.dumps({
        "schema": "holiday-gauntlet/receipt/v2", "file": f"{game_id}.json",
        "sha256": hashlib.sha256(payload).hexdigest(), "bytes": len(payload), "game_id": game_id}))


def _publish_repo(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "repo"
    root.mkdir()
    init_git(root)
    (root / "README.md").write_text("base\n")
    git(root, "add", "README.md")
    git(root, "commit", "-q", "-m", "base")
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    git(root, "remote", "add", "origin", str(bare))
    git(root, "push", "-q", "origin", "HEAD:refs/heads/main")
    return root, bare


def test_freeze_publish_commits_tags_pushes_and_verifies(tmp_path):
    root, bare = _publish_repo(tmp_path)
    now = datetime.now(UTC)
    start = now + timedelta(minutes=40)
    _write_freeze(root, "g1", start, now - timedelta(minutes=2))
    _write_freeze(root, "g2", start, now - timedelta(minutes=2))

    def checker(root: Path, env: dict | None = None) -> dict:
        return {"login": "holiday-gauntlet-bot", "repo": "o/r", "admin": False, "push": True}

    result = freeze_publish.publish(
        root, ["g1", "g2"], now=now, push=True, env={"HG_GIT_AUTHOR_NAME": "ops-bot", "HG_GIT_AUTHOR_EMAIL": "ops@x"},
        identity_checker=checker)
    assert result["ok"] and result["pushed"] and result["verified_on_remote"] == ["g1", "g2"]
    commit = result["commit"]
    assert commit and git(bare, "rev-parse", "refs/heads/main").stdout.strip() == commit
    for gid in ("g1", "g2"):
        peeled = git(bare, "rev-parse", f"refs/tags/freeze/{gid}^{{}}").stdout.strip()
        assert peeled == commit
    authors = git(root, "log", "-1", "--format=%an <%ae>").stdout.strip()
    assert authors == "ops-bot <ops@x>"
    check = frozen.check_frozen(root, "g1", start, remote_tags=frozen.remote_tag_names(root))
    assert check.frozen and check.tag_commit == commit
    # Second call is idempotent: already published on the remote, nothing new committed.
    again = freeze_publish.publish(root, ["g1", "g2"], now=now, push=True,
                                   env={"HG_GIT_AUTHOR_NAME": "ops-bot", "HG_GIT_AUTHOR_EMAIL": "ops@x"},
                                   identity_checker=checker)
    assert again["already_published"] == ["g1", "g2"] and again["committed"] == [] and again["pushed"] is False


def test_freeze_publish_refuses_late_non_official_and_bad_identity(tmp_path):
    root, _ = _publish_repo(tmp_path)
    now = datetime.now(UTC)
    checker = lambda root, env=None: {"login": "bot", "admin": False, "push": True}  # noqa: E731

    late_start = now - timedelta(minutes=5)
    _write_freeze(root, "late", late_start, late_start - timedelta(hours=1))
    with pytest.raises(freeze_publish.PublishError, match="too late"):
        freeze_publish.publish(root, ["late"], now=now, identity_checker=checker)

    start = now + timedelta(minutes=30)
    _write_freeze(root, "dry", start, now, mode="dry_run")
    with pytest.raises(freeze_publish.PublishError, match="not an official freeze"):
        freeze_publish.publish(root, ["dry"], now=now, identity_checker=checker)

    _write_freeze(root, "ok", start, now)
    with pytest.raises(identity.IdentityError):
        freeze_publish.publish(root, ["ok"], now=now, env={},
                               identity_checker=identity.require_machine)


def test_watchdog_reports_unaccounted_game_stale_failing_and_paused_jobs(tmp_path):
    root = make_root(tmp_path, games=[
        game("accounted", NOW - timedelta(hours=2)),
        game("unaccounted", NOW - timedelta(hours=2)),
    ], jobs={
        "fresh": {"command": "true", "every_minutes": 10, "watchdog": True},
        "stale": {"command": "true", "every_minutes": 10, "grace_minutes": 10, "watchdog": True},
        "failing": {"command": "true", "every_minutes": 10, "watchdog": True},
        "paused": {"command": "true", "every_minutes": 10, "watchdog": True},
    })
    (root / "ops" / "missed-freeze").mkdir(parents=True)
    (root / "ops" / "missed-freeze" / "accounted.json").write_text("{}")
    heartbeats = {"jobs": {
        "fresh": {"last_run_utc": ts(NOW - timedelta(minutes=2)), "last_status": "ok", "consecutive_failures": 0},
        "stale": {"last_run_utc": ts(NOW - timedelta(hours=3)), "last_status": "ok", "consecutive_failures": 0},
        "failing": {"last_run_utc": ts(NOW - timedelta(minutes=2)), "last_status": "failed", "consecutive_failures": 2},
        "paused": {"last_run_utc": ts(NOW - timedelta(minutes=2)), "last_status": "paused", "consecutive_failures": 0},
    }}
    cfg = json.loads((root / "ops" / "jobs.json").read_text())
    findings = watchdog.compute_findings(root, NOW, heartbeats, cfg, {"grace_minutes": 20})
    by_check = {(f["check"], f["key"]) for f in findings}
    assert ("UNACCOUNTED_GAME", "unaccounted") in by_check
    assert ("UNACCOUNTED_GAME", "accounted") not in by_check
    assert ("STALE_JOB", "stale") in by_check
    assert ("FAILING_JOB", "failing") in by_check
    assert ("PAUSED_JOB", "paused") in by_check
    assert not any(f["key"] == "fresh" for f in findings)
    # missing heartbeats is a finding of its own (fail closed on missing data)
    missing = watchdog.compute_findings(root, NOW, None, cfg, {"grace_minutes": 20})
    assert ("NO_OPS_STATE", "heartbeats") in {(f["check"], f["key"]) for f in missing}
    # A missed-freeze receipt published to ops-state (not in the main checkout) counts as accounted.
    state_findings = watchdog.compute_findings(
        root, NOW, heartbeats, cfg, {"grace_minutes": 20},
        state_missed={"ops/missed-freeze/unaccounted.json"})
    assert ("UNACCOUNTED_GAME", "unaccounted") not in {(f["check"], f["key"]) for f in state_findings}


def test_watchdog_reconciles_one_issue_and_closes_it_when_clean(tmp_path):
    calls = []
    state = {"issues": []}

    def fake_gh(args, input_text=None):
        calls.append(args)
        if args[:2] == ["issue", "list"]:
            return subprocess.CompletedProcess(args, 0, json.dumps(state["issues"]), "")
        if args[:2] == ["issue", "create"]:
            state["issues"].append({"number": 9, "title": watchdog.ISSUE_TITLE})
            return subprocess.CompletedProcess(args, 0, "https://github.com/o/r/issues/9\n", "")
        if args[:2] == ["issue", "close"]:
            state["issues"] = [i for i in state["issues"] if str(i["number"]) != args[2]]
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    finding = [{"check": "UNACCOUNTED_GAME", "key": "g1", "detail": "d"}]
    created = watchdog.reconcile_issue(finding, NOW, "o/r", gh=fake_gh)
    assert created["action"] == "created" and created["issue"] == 9
    commented = watchdog.reconcile_issue(finding, NOW, "o/r", gh=fake_gh)
    assert commented["action"] == "commented"
    closed = watchdog.reconcile_issue([], NOW, "o/r", gh=fake_gh)
    assert closed["action"] == "closed" and closed["issue"] == 9 and state["issues"] == []
    assert any(c[:2] == ["issue", "close"] for c in calls)
    noop = watchdog.reconcile_issue([], NOW, "o/r", gh=fake_gh)
    assert noop["action"] == "noop"


def test_publish_state_pushes_only_the_ops_state_branch(tmp_path):
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    root = make_root(tmp_path)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=root, check=True)
    (root / "main.txt").write_text("main")
    subprocess.run(["git", "add", "main.txt"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "main"],
                   cwd=root, check=True)
    main_before = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True,
                                check=True).stdout
    # write some state: historical repo receipts plus runtime state (gitignored on main)
    (root / "ops" / "receipts" / "hello").mkdir(parents=True, exist_ok=True)
    (root / "ops" / "receipts" / "hello" / "r1.json").write_text("{}")
    (root / "ops" / "state" / "receipts" / "hello").mkdir(parents=True, exist_ok=True)
    (root / "ops" / "state" / "receipts" / "hello" / "r2.json").write_text("{}")
    (root / "ops" / "state" / "missed-freeze").mkdir(parents=True, exist_ok=True)
    (root / "ops" / "state" / "missed-freeze" / "g9.json").write_text('{"game_id":"g9"}')
    (root / "ops" / "state" / "heartbeats.json").write_text('{"jobs":{}}')
    result = publish_state.publish(root, push=True, workdir=root / "ops" / "state-git")
    assert result["branch"] == "ops-state" and result["committed"] and result["pushed"]
    branches = subprocess.run(["git", "--git-dir", str(bare), "branch", "--list"], capture_output=True, text=True,
                              check=True).stdout
    assert "ops-state" in branches and "main" not in branches
    shown = subprocess.run(["git", "--git-dir", str(bare), "show", "ops-state:ops/state/heartbeats.json"],
                           capture_output=True, text=True, check=True).stdout
    assert shown == '{"jobs":{}}'
    r2 = subprocess.run(["git", "--git-dir", str(bare), "show", "ops-state:ops/receipts/hello/r2.json"],
                        capture_output=True, text=True, check=True).stdout
    assert r2 == "{}"
    missed = subprocess.run(["git", "--git-dir", str(bare), "show", "ops-state:ops/missed-freeze/g9.json"],
                            capture_output=True, text=True, check=True).stdout
    assert missed == '{"game_id":"g9"}'
    main_after = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True,
                               check=True).stdout
    assert main_after == main_before, "publishing state must never move the checked-out branch"


def test_schedule_plists_render_and_parse(tmp_path):
    out = tmp_path / "gen"
    paths = schedule_render.render_all(ROOT, out)
    jobs = json.loads((ROOT / "ops" / "jobs.json").read_text())["jobs"]
    assert sorted(p.stem for p in paths) == sorted(jobs)
    for p in paths:
        plist = plistlib.loads(p.read_bytes())
        assert plist["Label"].startswith("com.holidaygauntlet.ops.")
        assert plist["ProgramArguments"][1].endswith("ops/scheduled_job.sh")
        assert int(plist["StartInterval"]) > 0
        env = plist["EnvironmentVariables"]
        assert "/.local/bin" in env["PATH"] and "/opt/homebrew/bin" in env["PATH"]  # uv + gh reachable
        assert env["HG_OPS_MACHINE_LOGIN"] == "deploy-key:holiday-gauntlet-ops"
        assert env["HG_OPS_DEPLOY_KEY"].endswith("/.ssh/holiday_gauntlet_ops")
        assert env["HG_GIT_AUTHOR_EMAIL"] == "ops@holiday-gauntlet.local"
        assert "HG_FREEZE_OFFICIAL" not in env  # official stays off until a clean dry-run day


def test_scheduled_job_starts_from_main_and_routes_outputs_through_state_or_pr():
    script = (ROOT / "ops" / "scheduled_job.sh").read_text()
    assert "git reset -q --hard origin/main" in script
    assert "refusing to run from branch" in script
    assert "ops/state/receipts" in script and "publish_state.py" in script
    assert "|| true" not in script
    outputs = (ROOT / "ops" / "jobs" / "outputs_to_pr.sh").read_text()
    assert "git push -q origin \"HEAD:refs/heads/${branch}\"" in outputs
    assert "gh pr create" in outputs and "|| true" not in outputs
    jobs = json.loads((ROOT / "ops" / "jobs.json").read_text())["jobs"]
    assert "--out-dir ops/state/missed-freeze" in jobs["missed-freeze"]["command"]
    assert "outputs_to_pr.sh" in jobs["settle-score"]["command"]
    assert "outputs_to_pr.sh" in jobs["site-build"]["command"]


def test_just_recipes_that_write_are_labelled():
    text = (ROOT / "justfile").read_text()
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith(("bots-off:", "bots-on:", "ops-run", "missed-freeze:", "schedule-apply:")):
            prev = next((ln for ln in reversed(lines[:i]) if ln.strip()), "")
            assert "[WRITE]" in prev, f"{line} must be labelled [WRITE]"


def test_identity_accepts_locked_down_deploy_key_identity(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    init_git(repo)
    git(repo, "remote", "add", "origin", "https://github.com/AstonMadeIt/holiday-gauntlet.git")
    key = tmp_path / "ops_deploy_key"
    key.write_text("dummy-key")
    key.chmod(0o600)
    env = {"HG_OPS_DEPLOY_KEY": str(key), "HG_OPS_MACHINE_LOGIN": "deploy-key:holiday-gauntlet-ops"}
    state = identity.require_machine(repo, env=env)
    assert state["kind"] == "deploy-key" and state["admin"] is False and state["push"] is True
    url, git_env = identity.git_transport(repo, env=env)
    assert url == "git@github.com:AstonMadeIt/holiday-gauntlet.git"
    assert "IdentitiesOnly=yes" in git_env["GIT_SSH_COMMAND"] and str(key) in git_env["GIT_SSH_COMMAND"]
    with pytest.raises(identity.IdentityError, match="HG_OPS_MACHINE_LOGIN is not set"):
        identity.require_machine(repo, env={"HG_OPS_DEPLOY_KEY": str(key)})
    key.chmod(0o644)
    with pytest.raises(identity.IdentityError, match="group/world-readable"):
        identity.require_machine(repo, env=env)
    key.chmod(0o600)
    inside = repo / "ops_key"
    inside.write_text("dummy")
    inside.chmod(0o600)
    with pytest.raises(identity.IdentityError, match="outside the repository"):
        identity.require_machine(repo, env={"HG_OPS_DEPLOY_KEY": str(inside), "HG_OPS_MACHINE_LOGIN": "x"})


def test_live_job_runs_only_inside_slate_window():
    from ops import live_job

    start = datetime(2026, 12, 25, 21, 30, tzinfo=UTC)
    dashboard = {"slate": [
        {"game_id": "g1", "start_utc": "2026-12-25T21:30:00Z"},
        {"game_id": "g2", "start_utc": "2027-01-05T02:00:00Z"},
    ]}
    assert [g["game_id"] for g in live_job.active_games(dashboard, start)] == ["g1"]
    assert [g["game_id"] for g in live_job.active_games(dashboard, start + timedelta(hours=5))] == ["g1"]
    assert live_job.active_games(dashboard, start - timedelta(hours=7)) == []
    assert live_job.active_games(dashboard, start + timedelta(hours=7)) == []
    assert len(live_job.active_games(json.loads((ROOT / "site" / "data" / "dashboard.json").read_text()),
                                     datetime(2026, 12, 25, 21, 30, tzinfo=UTC))) >= 1
    cmd = live_job.build_command(ROOT, start)
    assert cmd[:5] == ["uv", "run", "--locked", "python", "-m"]
    assert "src.live_collector" in cmd and "--publish" in cmd and "--once" in cmd
    assert cmd[cmd.index("--date") + 1] == start.astimezone(live_job.CT).date().isoformat()
    # Outside any window the tick exits 0 without calling the collector.
    rc = live_job.main(["--root", str(ROOT), "--now", "2020-01-01T00:00:00Z"])
    assert rc == 0


def test_live_collector_job_and_workflows_are_wired():
    jobs = json.loads((ROOT / "ops" / "jobs.json").read_text())["jobs"]
    live = jobs["live-collector"]
    assert "ops/live_job.py" in live["command"]
    assert live["launchd_interval_seconds"] == 60 and live["watchdog"] is True
    assert live["command"].startswith("uv run --locked python ops/live_job.py")
    pages = (ROOT / ".github" / "workflows" / "pages.yml").read_text()
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "branches: [main]" in pages and "holiday-gauntlet" not in pages
    assert "branches: [main]" in ci and "holiday-gauntlet" not in ci


def test_watchdog_alert_webhook_fires_once_per_finding_set(tmp_path):
    from ops import alerts

    sent: list[dict] = []

    def transport(provider: dict, token: str, payload: dict) -> dict:
        sent.append({"url": provider["url"], "token": token, "payload": payload})
        return {"ok": True, "status": 200}

    res = alerts.send_alert("https://alerts.example/hook?secret=abc", "title", "text",
                            token="tok", transport=transport)
    assert res == {"ok": True, "status": 200}
    assert sent and sent[0]["payload"]["title"] == "title" and sent[0]["token"] == "tok"
    assert "secret" not in alerts.redacted("https://alerts.example/hook?secret=abc")
    with pytest.raises(alerts.AlertError):
        alerts.send_alert("ftp://bad", "t", "b")
    with pytest.raises(alerts.AlertError, match="transport failed"):
        alerts.send_alert("https://alerts.example/hook", "t", "b",
                          transport=lambda *_: (_ for _ in ()).throw(RuntimeError("down")))

    findings = [{"check": "UNACCOUNTED_GAME", "key": "g1", "detail": "missed"}]
    assert watchdog.should_send_alert(findings, None, None) is True
    assert watchdog.should_send_alert([], 5, None) is False
    body = watchdog.render_body(findings, NOW)
    assert "ops-watchdog-fingerprint:" in body
    assert watchdog.should_send_alert(findings, 5, None, prior_last=body) is False
    other = [{"check": "STALE_JOB", "key": "freeze-window", "detail": "stale"}]
    assert watchdog.should_send_alert(other, 5, None, prior_last=body) is True

    # End-to-end main(): --alert reads the webhook from env, sends on new findings, skips duplicates.
    root = make_root(tmp_path, games=[game("g-missed", NOW - timedelta(hours=2))])
    init_git(root)
    calls = []

    class _FakeResp:
        status = 204

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req, timeout=0):
        calls.append(req)
        return _FakeResp()

    import os as _os
    import urllib.request as _ur
    old_open = _ur.urlopen
    _ur.urlopen = fake_urlopen
    try:
        env_keys = {"HG_ALERT_WEBHOOK_URL": "https://alerts.example/hook", "HG_ALERT_WEBHOOK_TOKEN": "tok"}
        old_env = {k: _os.environ.get(k) for k in env_keys}
        _os.environ.update(env_keys)
        try:
            rc = watchdog.main(["--root", str(root), "--now", ts(NOW), "--no-state-branch", "--alert"])
            assert rc == 0 and len(calls) == 1
            assert calls[0].get_header("Title").startswith("[Holiday Gauntlet] watchdog")
            assert b"UNACCOUNTED_GAME" in calls[0].data
            # Same finding set again with the previous comment body suppresses a duplicate alert.
            cfg = json.loads((ROOT / "ops" / "jobs.json").read_text())
            cmd_findings = watchdog.compute_findings(root, NOW, None, cfg, {"grace_minutes": 20})
            prior = watchdog.render_body(cmd_findings, NOW)
            assert watchdog.should_send_alert(cmd_findings, 1, None, prior_last=prior) is False
        finally:
            for k, v in old_env.items():
                if v is None:
                    _os.environ.pop(k, None)
                else:
                    _os.environ[k] = v
    finally:
        _ur.urlopen = old_open


def test_freeze_cycle_isolates_sport_failures(tmp_path):
    root = make_root(tmp_path, games=[
        game("nfl-due", NOW + timedelta(minutes=20)),
        game("nba-due", NOW + timedelta(minutes=20), sport="NBA"),
    ])
    seen: list[tuple[str, list[str]]] = []

    def runner(cmd: list[str], cwd: Path) -> int:
        sport = cmd[cmd.index("--sports") + 1]
        ids = cmd[cmd.index("--game-ids") + 1:]
        seen.append((sport, ids))
        if sport == "nba":
            return 1  # simulated data-quality failure for one sport
        for gid in ids:
            (cwd / "freeze" / f"{gid}.json").write_text("{}")
        return 0

    report = freeze_cycle.run_cycle(root, now=NOW, within_minutes=30, official=False, env={},
                                    freeze_runner=runner, prepare_tags=lambda _: set())
    assert [s for s, _ in seen] == ["nba", "nfl"]
    assert seen[0][1] == ["nba-due"] and seen[1][1] == ["nfl-due"]
    assert report["exit_code"] == 1
    assert report["missing"] == ["nba-due"]
    assert (root / "freeze" / "nfl-due.json").exists(), "the working sport still freezes"
    assert any(f.get("sport") == "nba" for f in report["failures"])


def test_tag_arrival_verdict_and_workflow():
    from ops import tag_arrival

    start = "2026-12-25T21:30:00Z"
    early = tag_arrival.arrival_verdict("freeze/nfl-401873142", "2026-12-25T21:00:05Z", start)
    assert early["on_time"] is True and early["conclusion"] == "success"
    assert early["hard_stop_utc"] == "2026-12-25T21:20:00Z"
    assert early["seconds_before_hard_stop"] == 1195.0
    late = tag_arrival.arrival_verdict("freeze/nfl-401873142", "2026-12-25T21:20:00Z", start)
    assert late["on_time"] is False and late["conclusion"] == "failure"
    payload = tag_arrival.check_run_payload(late, "abc123")
    assert payload["name"] == "freeze-tag-arrival" and payload["head_sha"] == "abc123"
    assert payload["conclusion"] == "failure" and "LATE" in payload["output"]["title"]
    workflow = (ROOT / ".github" / "workflows" / "freeze-tag-arrival.yml").read_text()
    assert "tags:" in workflow and '"freeze/*"' in workflow
    assert "tags: write" not in workflow and "checks: write" in workflow
    assert "actions/runs/${RUN_ID}" in workflow and "import tag_arrival" in workflow
