"""Tagged-only settlement scorer: provenance failures must exclude games, never score them."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from src.score_v2 import VerificationError, load_results, read_tagged_freeze, settle
from src.telemetry import RunLogger, canonical_json

ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@example.com"}


def git(root: Path, *args: str, date: str | None = None) -> str:
    import os
    env = {**os.environ, **ENV}
    if date:
        env |= {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True, check=True).stdout


def make_doc(game_id: str = "nba-1", mode: str = "official",
             frozen: str = "2026-12-25T16:45:00+00:00") -> dict[str, Any]:
    return {
        "schema": "holiday-gauntlet/freeze/v2", "mode": mode, "game_id": game_id, "sport": "nba",
        "home": "NY", "away": "SA", "start_utc": "2026-12-25T17:00:00+00:00",
        "hard_stop_utc": "2026-12-25T16:50:00+00:00", "as_of_utc": "2026-12-25T16:44:00+00:00",
        "frozen_at_utc": frozen,
        "p_home": {"home": 0.55, "elo": 0.45, "ridge": 0.41, "catboost": 0.47, "xgboost": 0.48, "ensemble": 0.45},
        "market_snapshot": {"p_home_devig": 0.38}, "blindspot_flags": [],
    }


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "freeze").mkdir()
    return tmp_path


def commit_freeze(root: Path, doc: dict[str, Any], tag: bool = True, date: str = "2026-12-25T16:46:00+00:00",
                  receipt_sha: str | None = None) -> bytes:
    gid = doc["game_id"]
    payload = canonical_json(doc) + b"\n"
    (root / "freeze" / f"{gid}.json").write_bytes(payload)
    (root / "freeze" / f"{gid}.receipt.json").write_text(
        json.dumps({"game_id": gid, "sha256": receipt_sha or hashlib.sha256(payload).hexdigest()}))
    git(root, "add", "freeze")
    git(root, "commit", "-q", "-m", f"freeze {gid}", date=date)
    if tag:
        git(root, "tag", "-a", f"freeze/{gid}", "-m", "receipt", date=date)
    return payload


def results_file(root: Path, rows: list[dict[str, Any]]) -> Path:
    p = root / "results.json"
    p.write_text(json.dumps(rows))
    return p


def logger(root: Path) -> RunLogger:
    return RunLogger(root / "logs" / "runs.jsonl")


def test_tagged_freeze_is_scored_from_tag_bytes(repo: Path) -> None:
    commit_freeze(repo, make_doc())
    res = load_results(results_file(repo, [{"game_id": "nba-1", "home_score": 90, "away_score": 100}]))
    summary = settle(repo, res, logger(repo))
    assert summary["scored"] == 1 and summary["excluded"] == []
    rec = json.loads((repo / "scores" / "settlements.jsonl").read_text().splitlines()[0])
    assert rec["result"]["home_win"] == 0
    assert rec["scores"]["r5_ensemble"]["brier"] == pytest.approx(0.45 ** 2)
    assert rec["scores"]["market"]["brier"] == pytest.approx(0.38 ** 2)
    assert rec["verification"]["bytes_match_tag"] and rec["verification"]["commit_before_start"]
    assert summary["scopes"]["ALL"]["rungs"]["market"]["brier"] == pytest.approx(0.38 ** 2)
    terms = summary["scopes"]["ALL"]["rungs"]["r5_ensemble"]["brier_decomposition"]
    assert terms["reliability"] == pytest.approx(0.45 ** 2)
    assert (terms["resolution"], terms["uncertainty"], terms["within_bin_remainder"]) == (0, 0, 0)
    last = json.loads((repo / "logs" / "runs.jsonl").read_text().splitlines()[-1])
    assert last["stage"] == "score.tagged_only" and last["status"] == "ok"


def test_working_tree_edit_after_tagging_is_excluded(repo: Path) -> None:
    commit_freeze(repo, make_doc())
    tampered = make_doc()
    tampered["p_home"]["ensemble"] = 0.99
    (repo / "freeze" / "nba-1.json").write_bytes(canonical_json(tampered) + b"\n")
    with pytest.raises(VerificationError, match="working-tree"):
        read_tagged_freeze(repo, "nba-1")
    summary = settle(repo, {"nba-1": {"home_score": 1, "away_score": 0}}, logger(repo))
    assert summary["scored"] == 0 and "working-tree" in summary["excluded"][0]["reason"]


def test_untagged_freeze_is_excluded(repo: Path) -> None:
    commit_freeze(repo, make_doc(), tag=False)
    summary = settle(repo, {"nba-1": {"home_score": 1, "away_score": 0}}, logger(repo))
    assert summary["scored"] == 0 and summary["excluded"] == [{"game_id": "nba-1", "reason": "untagged"}]


def test_freeze_after_hard_stop_is_excluded(repo: Path) -> None:
    commit_freeze(repo, make_doc(frozen="2026-12-25T16:55:00+00:00"))
    summary = settle(repo, {"nba-1": {"home_score": 1, "away_score": 0}}, logger(repo))
    assert summary["scored"] == 0 and "hard stop" in summary["excluded"][0]["reason"]


def test_tag_committed_after_start_is_excluded(repo: Path) -> None:
    commit_freeze(repo, make_doc(), date="2026-12-25T18:00:00+00:00")
    summary = settle(repo, {"nba-1": {"home_score": 1, "away_score": 0}}, logger(repo))
    assert summary["scored"] == 0 and "commit time" in summary["excluded"][0]["reason"]


def test_receipt_sha_mismatch_is_excluded(repo: Path) -> None:
    commit_freeze(repo, make_doc(), receipt_sha="0" * 64)
    summary = settle(repo, {"nba-1": {"home_score": 1, "away_score": 0}}, logger(repo))
    assert summary["scored"] == 0 and "sha256" in summary["excluded"][0]["reason"]


def test_dry_run_freeze_is_never_scored(repo: Path) -> None:
    commit_freeze(repo, make_doc(mode="dry_run"))
    summary = settle(repo, {"nba-1": {"home_score": 1, "away_score": 0}}, logger(repo))
    assert summary["scored"] == 0 and "official" in summary["excluded"][0]["reason"]


def test_ties_and_voids_are_excluded_and_pending_results_wait(repo: Path) -> None:
    for i in (1, 2, 3):
        commit_freeze(repo, make_doc(f"nfl-{i}"))
    res = {"nfl-1": {"home_score": 20, "away_score": 20}, "nfl-2": {"status": "POSTPONED"}}
    summary = settle(repo, res, logger(repo))
    reasons = {e["game_id"]: e["reason"] for e in summary["excluded"]}
    assert summary["scored"] == 0
    assert reasons == {"nfl-1": "tie", "nfl-2": "void", "nfl-3": "no_result_yet"}
