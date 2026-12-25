"""Ops layer tests: job wrapper, pause flag, DLQ, missed-freeze receipts, watchdog, schedules."""
from __future__ import annotations

import fcntl
import json
import plistlib
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ops import freeze_window, missed_freeze, publish_state, run_job, watchdog  # noqa: E402
from ops.schedule import render as schedule_render  # noqa: E402
from src.features import FREEZE_LEAD  # noqa: E402

NOW = datetime(2026, 12, 25, 19, 0, tzinfo=UTC)


def ts(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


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
    ])
    (root / "freeze" / "g-frozen.json").write_text('{"game_id":"g-frozen"}')
    report = missed_freeze.check_missed(root, NOW)
    assert report["created"] == ["g-missed"]
    receipt_path = root / "ops" / "missed-freeze" / "g-missed.json"
    receipt = json.loads(receipt_path.read_text())
    assert receipt["schema"] == "holiday-gauntlet/missed-freeze/v1"
    assert receipt["backfilled"] is False
    assert receipt["hard_stop_utc"] == ts(past - FREEZE_LEAD)
    assert receipt["detected_at_utc"] == ts(NOW)
    assert not (root / "freeze" / "g-missed.json").exists()
    frozen_bytes = (root / "freeze" / "g-frozen.json").read_bytes()
    before = receipt_path.read_bytes()
    again = missed_freeze.check_missed(root, NOW + timedelta(minutes=5))
    assert again["created"] == [] and again["already_recorded"] == ["g-missed"]
    assert receipt_path.read_bytes() == before, "missed receipt must never be overwritten"
    assert (root / "freeze" / "g-frozen.json").read_bytes() == frozen_bytes


def test_missed_freeze_fails_closed_without_a_slate(tmp_path):
    root = make_root(tmp_path, games=[])
    with pytest.raises(ValueError):
        missed_freeze.check_missed(root, NOW)


def test_freeze_window_plan_only_selects_games_inside_window(tmp_path):
    now = datetime(2026, 12, 25, 19, 0, tzinfo=UTC)
    root = make_root(tmp_path, games=[
        game("due", now + timedelta(minutes=20)),       # hard stop in 10 minutes
        game("late", now + timedelta(minutes=90)),      # hard stop in 80 minutes
        game("past", now - timedelta(minutes=30)),      # hard stop passed
        game("frozen", now + timedelta(minutes=20)),    # already has a freeze
    ])
    (root / "freeze" / "frozen.json").write_text("{}")
    plan = freeze_window.plan(root, now, within_minutes=30)
    assert plan["action"] == "freeze"
    assert [g["game_id"] for g in plan["games"]] == ["due"]
    assert plan["dates"] == ["2026-12-25"]
    empty = freeze_window.plan(root, now + timedelta(hours=4), within_minutes=5)
    assert empty["action"] == "skip"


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
    # write some state
    (root / "ops" / "receipts" / "hello").mkdir(parents=True, exist_ok=True)
    (root / "ops" / "receipts" / "hello" / "r1.json").write_text("{}")
    (root / "ops" / "state").mkdir(exist_ok=True)
    (root / "ops" / "state" / "heartbeats.json").write_text('{"jobs":{}}')
    result = publish_state.publish(root, push=True, workdir=root / "ops" / "state-git")
    assert result["branch"] == "ops-state" and result["committed"] and result["pushed"]
    branches = subprocess.run(["git", "--git-dir", str(bare), "branch", "--list"], capture_output=True, text=True,
                              check=True).stdout
    assert "ops-state" in branches and "main" not in branches
    shown = subprocess.run(["git", "--git-dir", str(bare), "show", "ops-state:ops/state/heartbeats.json"],
                           capture_output=True, text=True, check=True).stdout
    assert shown == '{"jobs":{}}'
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


def test_just_recipes_that_write_are_labelled():
    text = (ROOT / "justfile").read_text()
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith(("bots-off:", "bots-on:", "ops-run", "missed-freeze:", "schedule-apply:")):
            prev = next((ln for ln in reversed(lines[:i]) if ln.strip()), "")
            assert "[WRITE]" in prev, f"{line} must be labelled [WRITE]"
