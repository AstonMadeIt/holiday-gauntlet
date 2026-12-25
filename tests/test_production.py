"""The promotion policy, the v2b freeze path, and the promise that published receipts never change."""

from __future__ import annotations

import csv
import json
import subprocess
from collections import Counter
from datetime import timedelta
from pathlib import Path

import httpx
import polars as pl
import pytest
from conftest import synthetic_games
from polars.testing import assert_frame_equal
from test_leakage import synthetic_conferences, synthetic_stats
from test_ncaam import league

from src import freeze_v2 as fz
from src import ladder, paths, production, score_v2
from src import market as mk
from src.build_site import build_dashboard
from src.features import FEATURE_COLUMNS, with_outcomes
from src.features_v2 import v2_columns

QUICK = {"catboost": {"iterations": 10, "thread_count": 1}, "xgboost": {"n_estimators": 10, "n_jobs": 1}}


def test_policy_is_the_registered_outcome():
    assert production.MODEL_VERSION == {"nfl": "v1", "nba": "v1", "cfb": "v2b_full", "ncaam": "v2b_full"}
    cards = {c["sport"]: c for c in production.model_cards(paths.ROOT)}
    for sport, card in cards.items():
        if card["production"] != "v1":
            assert card["passes_rule"] and card["ci95"][1] < 0, sport
    assert not cards["nfl"]["passes_rule"] and cards["nba"]["decision"] == "SHADOW"
    assert round(cards["cfb"]["v2b_full"]["brier"], 4) == 0.1899  # priced games; .1839 is all 2,395
    assert round(cards["ncaam"]["v2b_full"]["bss"], 4) == -0.0287


def test_every_displayed_bss_follows_from_the_displayed_briers():
    """Model and market rows must share one set of games, in both backtest tables."""
    dash = build_dashboard(paths.ROOT)
    for card in dash["models"]:
        registered = production.ablation_metrics(paths.ROOT, card["sport"].lower().replace("cfp", "cfb"))["rungs"]
        for version, column in (("v1", "v1_baseline"), ("v2b_full", "v2b_full")):
            row = card[version]
            assert row["bss"] == pytest.approx(1 - row["brier"] / card["market"]["brier"], abs=2e-5)
            assert row["bss"] == pytest.approx(registered[f"{column}__ensemble"]["bss"], abs=1e-6)
    for scope, rows in dash["ladder"].items():
        market = next(r for r in rows if r["id"] == "market")
        for row in rows:
            assert row["games_scored"] == market["games_scored"], scope
            want = 1 - row["brier"] / market["brier"]
            assert row["bss_vs_market"] == pytest.approx(want, abs=2e-5), (scope, row["id"])


@pytest.mark.parametrize("sport", ["cfb", "ncaam"])
def test_production_backtest_record_matches_the_ablation(sport):
    metrics, predictions = production.backtest_files(paths.ROOT, sport)
    frame, doc = pl.read_parquet(predictions), json.loads(metrics.read_text())
    want = production.ablation_metrics(paths.ROOT, sport)["rungs"]["v2b_full__ensemble"]
    y = frame["home_win"].to_numpy().astype(float)
    assert ladder.brier(frame["p_ensemble"].to_numpy(), y) == pytest.approx(want["brier"], abs=1e-12)
    assert doc["rungs"]["ensemble"]["vs_market"]["bss"] == pytest.approx(want["bss"], abs=1e-12)


@pytest.fixture(params=["cfb", "ncaam"])
def promoted(request, monkeypatch):
    """(sport, games) with the real loaders replaced by a synthetic league."""
    for name, small in QUICK.items():
        monkeypatch.setitem(ladder.PARAMS, name, {**ladder.PARAMS[name], **small})
    if request.param == "ncaam":
        games, stats, conf = league(seasons=(2023, 2024))
    else:
        games = synthetic_games("cfb").with_columns(pl.col("home_eff", "away_eff") / 20)  # points per drive scale
        stats, conf = synthetic_stats(games, "cfb"), synthetic_conferences(games)
    monkeypatch.setattr(production, "load_stats", lambda *_: stats)
    monkeypatch.setattr(production, "load_conferences", lambda *_: conf)
    return request.param, games


def test_capping_at_now_leaves_finished_training_rows_unchanged(promoted, logger):
    """freeze_slate trains from the capped table, so its finished rows must equal the uncapped ones."""
    sport, games = promoted
    now = games["start_utc"][int(games.height * 0.8)] - timedelta(hours=1)
    capped, full = (with_outcomes(production.feature_table(games, sport, logger, at), games).filter(
        pl.col("completed_at") < now) for at in (now, None))
    assert capped.height > 50
    assert_frame_equal(capped, full, check_exact=True)


def test_v2b_freezes_a_verifiable_receipt(promoted, monkeypatch, tmp_path, logger):
    sport, games = promoted
    last = games.filter(pl.col("eligible"))["start_utc"].max()
    target, now = games.filter((pl.col("start_utc") == last) & pl.col("eligible")), last - timedelta(hours=2)
    monkeypatch.setattr(fz, "load_games", lambda _: games)
    # Synthetic keys stand in for real teams in the NCAAM league, so use a crosswalk that accepts them.
    keys = frozenset({*games["home_key"], *games["away_key"]})
    monkeypatch.setattr(fz, "by_key", lambda s, k: mk.TEAMS[s][0])
    monkeypatch.setattr(fz.dq, "known_keys", lambda s: keys)

    def snaps(day, sports=(), **_):
        return [mk.MarketSnapshot(g["game_uid"], sport, g["start_utc"], now - timedelta(minutes=1), g["home_key"],
                                  g["away_key"], False, None, None, None, None, None, None, 0.5, "test",
                                  {"kalshi": "x", "espn": "y"}) for g in target.to_dicts()]
    monkeypatch.setattr(fz, "live_snapshots", snaps)
    frozen, missed = fz.freeze_slate("d", (sport,), "dry_run", "live", tmp_path, logger, lambda: now)
    assert not missed and len(frozen) == target.height > 0
    doc = fz.verify_receipt(frozen[0].path)
    assert doc["model_version"] == "v2b_full" and doc["model_fingerprint"].startswith(f"ladder-{sport}-v2b_full-")
    assert set(doc["features"]) == {*FEATURE_COLUMNS, *v2_columns(sport)} and set(doc["p_home"]) == set(ladder.RUNGS)
    assert doc["training"]["target"] == "margin" and sum(doc["training"]["blend_weights"].values()) == pytest.approx(1)
    receipt = json.loads(frozen[0].receipt_path.read_text())
    assert receipt["model_version"] == "v2b_full" and receipt["model_fingerprint"] == doc["model_fingerprint"]


def test_slate_keeps_the_original_games_and_flags_lower_division_ones():
    with (paths.DATA / "holiday_slate.csv").open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert Counter(r["sport"] for r in rows) == {"nfl": 32, "nba": 107, "cfb": 30, "ncaam": 449}
    assert len({(r["sport"], r["espn_event_id"]) for r in rows}) == 618
    assert Counter((r["sport"], r["modelled"]) for r in rows)[("ncaam", "False")] == 70
    assert all(r["modelled"] == "True" for r in rows if r["sport"] != "ncaam")


def git(*args):
    return subprocess.run(["git", *args], cwd=paths.ROOT, capture_output=True, check=True).stdout


def _freeze_stems_on_branch() -> set[str]:
    """Stems of freeze JSON files in the worktree or in HEAD (including files merged into the branch)."""
    stems: set[str] = set()
    freeze_dir = paths.ROOT / "freeze"
    if freeze_dir.exists():
        for path in freeze_dir.iterdir():
            if path.is_file() and path.name.endswith(".json"):
                stems.add(path.name.removesuffix(".receipt.json").removesuffix(".json"))
    head = subprocess.run(["git", "ls-tree", "-r", "--name-only", "HEAD", "--", "freeze"],
                          cwd=paths.ROOT, capture_output=True, text=True, check=False)
    if head.returncode == 0:
        for rel in head.stdout.splitlines():
            name = Path(rel).name
            if rel.startswith("freeze/") and name.endswith(".json"):
                stems.add(name.removesuffix(".receipt.json").removesuffix(".json"))
    return stems


def _tag_merged_into_head(tag: str) -> bool:
    return subprocess.run(["git", "merge-base", "--is-ancestor", f"{tag}^{{commit}}", "HEAD"],
                          cwd=paths.ROOT, capture_output=True).returncode == 0


def test_dec_23_receipts_still_match_their_tags():
    """Every freeze file on this branch, or merged into it, matches its immutable tag byte for byte.

    Parallel freeze PRs may have fetched tags whose files are not on this branch yet; those tags are ignored
    here and checked on the branch (or merge) that includes their files.
    """
    tags = set(git("tag", "-l", "freeze/*").decode().split())
    stems = _freeze_stems_on_branch()
    if not tags and not stems:
        pytest.skip("checked out without tags or freezes")
    assert len(stems) >= 8
    for stem in sorted(stems):
        tag = f"freeze/{stem}"
        assert tag in tags, f"freeze/{stem}.json has no tag {tag}"
        freeze_path = paths.ROOT / "freeze" / f"{stem}.json"
        assert freeze_path.exists(), f"{tag} is on this branch but freeze/{stem}.json is missing from the worktree"
        for suffix in (".json", ".receipt.json"):
            rel = f"freeze/{stem}{suffix}"
            tagged = git("show", f"{tag}:{rel}")
            disk = paths.ROOT / rel
            assert disk.exists(), f"{rel} is missing from the worktree"
            assert disk.read_bytes() == tagged, rel
            head = subprocess.run(["git", "show", f"HEAD:{rel}"], cwd=paths.ROOT, capture_output=True)
            assert head.returncode == 0, f"{rel} is not committed on this branch"
            assert head.stdout == tagged, f"{rel}: HEAD bytes differ from {tag}"
        assert score_v2.model_label(fz.verify_receipt(freeze_path)) in {"v1", "v2b_full"}
    merged_without_files = sorted(
        tag for tag in tags if _tag_merged_into_head(tag) and tag.removeprefix("freeze/") not in stems)
    assert not merged_without_files, f"freeze tags merged into this branch without files: {merged_without_files}"


def test_dashboard_covers_four_sports_and_never_relabels_the_backtest():
    dash = build_dashboard(paths.ROOT)
    assert dash["sports"] == ["ALL", "NFL", "NBA", "CFP", "NCAAM"] and set(dash["ladder"]) == set(dash["sports"])
    assert {m["sport"]: m["production"] for m in dash["models"]} == {
        "NFL": "v1", "NBA": "v1", "CFP": "v2b_full", "NCAAM": "v2b_full"}
    assert dash["metrics_basis"] == "walk_forward_backtest" and "Dec 23 2026" in dash["window"]["label"]
    assert dash["telemetry"]["receipts"]["expected"] == 548
    for g in dash["slate"]:
        assert (g["status"] == "OUT_OF_SCOPE") == (not g["modelled"])


def test_fetch_results_asks_for_all_of_division_one_and_never_records_live_scores(tmp_path):
    (tmp_path / "freeze").mkdir()
    for i in (1, 2):
        (tmp_path / "freeze" / f"ncaam-{i}.json").write_text(json.dumps(
            {"game_id": f"ncaam-{i}", "sport": "ncaam", "start_utc": "2026-12-29T01:00:00+00:00"}))

    def reply(request):
        assert request.url.path.endswith("basketball/mens-college-basketball/scoreboard")
        assert request.url.params["groups"] == "50" and request.url.params["dates"] == "20261228"
        return httpx.Response(200, json={"events": [
            {"id": str(i), "status": {"type": {"name": name}}, "competitions": [{"competitors": [
                {"homeAway": "home", "score": "70"}, {"homeAway": "away", "score": "61"}]}]}
            for i, name in ((1, "STATUS_FINAL"), (2, "STATUS_IN_PROGRESS"), (3, "STATUS_FINAL"))]})

    got = score_v2.fetch_results(tmp_path, httpx.Client(transport=httpx.MockTransport(reply)))
    assert {g: r["home_score"] for g, r in got.items()} == {"ncaam-1": "70", "ncaam-2": ""}
    score_v2.save_results(tmp_path / "scores" / "results.csv", got)
    assert score_v2.load_results(tmp_path / "scores" / "results.csv")["ncaam-1"]["status"] == "FINAL"
