"""Run and score the NCAAM backtest. Rules and arms are registered in artifacts/backtest/NCAAM_PREREG.md.

    uv run python -m src.ablation_ncaam                 # fit, then score
    uv run python -m src.ablation_ncaam --score-only    # rebuild tables from saved predictions
"""

from __future__ import annotations

import argparse
import json
import multiprocessing
import sys
from concurrent.futures import ProcessPoolExecutor
from typing import Any

import numpy as np
import polars as pl
from threadpoolctl import threadpool_limits

from src import dq, ladder, ladder_v2, ortho, paths
from src.ablation_v2 import OUT, V1, V1_RUNGS, _ci, _nll, score, tables
from src.features import _parquets, build_features, load_games, with_outcomes
from src.features_v2 import build_v2, contract, load_conferences, load_stats, v2_columns
from src.ladder import brier, brier_skill
from src.market import historical_market
from src.telemetry import RunLogger, code_sha256, sha256_bytes

NEW, OLD = "v2b_full", V1
COMPARISONS: tuple[tuple[str, str, str], ...] = (
    (NEW, V1, "PRIMARY: everything in v2"),
    ("v2a_margin_only", V1, "margin target, v1 features"),
    (NEW, "v2a_margin_only", "v2 features, given a margin target"),
    (NEW, "d1_v2feat_binary", "margin target, given v2 features"),
    ("d1_v2feat_binary", V1, "v2 features, binary target"),
    ("d2_margin_plus_ratings", "v2a_margin_only", "SRS, efficiency and tempo only"),
    ("d3_margin_plus_factors", "v2a_margin_only", "Four Factors and venue splits only"),
    (NEW, "d2_margin_plus_ratings", "Four Factors and margin Elo on top of ratings"),
)
PREDICTIONS = OUT / "ncaam_predictions_v2.parquet"
WORKERS = 8


def build_table(games: pl.DataFrame, stats: pl.DataFrame, conferences: dict[tuple[int, str], str]) -> pl.DataFrame:
    """v1 and v2 features side by side, with outcomes attached last."""
    extra = build_v2(games, stats, "ncaam", conferences)
    base = build_features(games, "ncaam")
    table = base.join(extra.select("game_uid", "last_input_v2_utc", *v2_columns("ncaam")), on="game_uid", how="left",
                      validate="1:1", maintain_order="left")
    if table.height != base.height or table["mre_diff"].null_count():
        raise AssertionError("v2 features do not cover the v1 rows")
    return with_outcomes(table, games)


def one_thread() -> None:
    """One block per process and one thread per learner: no contention, and results do not depend on core count."""
    threadpool_limits(1)
    ladder.PARAMS["catboost"]["thread_count"] = 1
    ladder.PARAMS["xgboost"]["n_jobs"] = 1


def fit_block(pair: tuple[pl.DataFrame, pl.DataFrame]) -> pl.DataFrame:
    train, block = pair
    v1 = ladder.fit_ladder(train, "ncaam").predict(block)
    cols = [pl.Series(f"{V1}__{r}", v1[r]) for r in V1_RUNGS]
    for arm in ladder_v2.arms("ncaam"):
        cols += [pl.Series(f"{arm.name}__{r}", p)
                 for r, p in ladder_v2.fit_predict(train, block, "ncaam", arm).items()]
    return block.select("game_uid", "sport", "season", "start_utc", "as_of_utc", "completed_at", "block_open",
                        "home_win").with_columns(cols)


def run() -> None:
    logger = RunLogger()
    games, conferences = load_games("ncaam"), load_conferences("ncaam")
    stats = load_stats("ncaam", games)
    with logger.stage("features_v2", "ncaam", sha256_bytes(stats.write_csv().encode())) as rec, threadpool_limits(1):
        table = build_table(games, stats, conferences)
        dq.run_gate(table.select("game_uid", "sport", "start_utc", "as_of_utc", "last_input_v2_utc", "mre_diff"),
                    contract("ncaam"), logger, "ncaam")
        rec.row_count = table.height
    OUT.mkdir(parents=True, exist_ok=True)
    table.write_parquet(OUT / "ncaam_features_v2.parquet")
    with logger.stage("walk_forward_v2", "ncaam") as rec:
        pairs = ladder_v2.blocks(table, "ncaam")
        # Spawn, not fork: a forked child can inherit a locked Polars thread pool and hang.
        spawn = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(WORKERS, mp_context=spawn, initializer=one_thread) as pool:  # largest first
            done = list(pool.map(fit_block, pairs[::-1]))
        preds = pl.concat(done).sort("start_utc", "game_uid")
        rec.row_count = preds.height
    market = historical_market("ncaam", games).select("game_uid", "p_market")
    preds.join(market, on="game_uid", how="left", validate="1:1", maintain_order="left").write_parquet(PREDICTIONS)
    print(f"ncaam: {preds.height} games in {len(pairs)} blocks", flush=True)


def phases(frame: pl.DataFrame) -> pl.DataFrame:
    """Registered slices, by Eastern date."""
    et = pl.col("start_utc").dt.convert_time_zone("America/New_York")
    md = et.dt.month().cast(pl.Int32) * 100 + et.dt.day()
    flags = pl.concat([f.select(pl.format("ncaam-{}", "game_id").alias("game_uid"), "conference_competition")
                       for f in _parquets(paths.HIST, "mbb_schedule")])
    return frame.join(flags, on="game_uid", how="left", validate="1:1", maintain_order="left").with_columns(
        phase=pl.when(md >= 1100).then(pl.when(md < 1201).then(pl.lit("1 Nov")).when(md < 1220)
                                      .then(pl.lit("2 Dec 1-19")).otherwise(pl.lit("3 Dec 20-Jan 10")))
        .when(md <= 110).then(pl.lit("3 Dec 20-Jan 10")).when(md < 301).then(pl.lit("4 Jan 11-Feb"))
        .otherwise(pl.lit("5 Mar-Apr")),
        kind=pl.when("conference_competition").then(pl.lit("conference")).otherwise(pl.lit("non-conference")))


def days(frame: pl.DataFrame, unit: str = "1d") -> np.ndarray:
    return frame["start_utc"].dt.convert_time_zone("America/New_York").dt.truncate(unit).dt.date().to_numpy()


def slice_row(name: str, f: pl.DataFrame) -> dict[str, Any]:
    y, new, old = (f[c].to_numpy().astype(float) for c in ("home_win", f"{NEW}__ensemble", f"{OLD}__ensemble"))
    q = f.filter(pl.col("p_market").is_not_null())
    ym, pm, nm = (q[c].to_numpy().astype(float) for c in ("home_win", "p_market", f"{NEW}__ensemble"))
    return {"slice": name, "games": f.height, "priced": q.height, "v1": brier(old, y), "v2b": brier(new, y),
            "diff": ortho.mean_ci((new - y) ** 2 - (old - y) ** 2, days(f)),
            "log_loss_diff": ortho.mean_ci(_nll(new, y) - _nll(old, y), days(f)),
            "market": brier(pm, ym), "bss": brier_skill(nm, pm, ym),
            "vs_market": ortho.mean_ci((nm - ym) ** 2 - (pm - ym) ** 2, days(q)),
            "beta": ortho.beta_ci(nm, pm, ym, days(q))}


def stability(frame: pl.DataFrame) -> list[dict[str, Any]]:
    f = phases(frame)
    rows = [slice_row("all", f)]
    rows += [slice_row(f"season {s}", f.filter(pl.col("season") == s)) for s in f["season"].unique().sort()]
    rows.append(slice_row("seasons 2026-2027", f.filter(pl.col("season") >= 2026)))
    rows += [slice_row(p[2:], f.filter(pl.col("phase") == p)) for p in f["phase"].unique().sort()]
    rows += [slice_row(f"Dec 20-Jan 10, season {s}", f.filter((pl.col("phase") == "3 Dec 20-Jan 10")
                                                            & (pl.col("season") == s)))
             for s in f["season"].unique().sort()]
    return rows + [slice_row(k, f.filter(pl.col("kind") == k)) for k in ("non-conference", "conference")]


def verdict(m: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The registered rules, applied mechanically."""
    by = {r["slice"]: r for r in rows}
    primary = m["comparisons"][0]
    o = m["ortho"][f"{NEW}__ensemble"]
    passed = primary["promoted"]
    recent, holiday = by["seasons 2026-2027"]["diff"][2] < 0, by["Dec 20-Jan 10"]["diff"][0] < 0
    return {"passes_primary": passed, "recent_seasons_hold": recent, "holiday_window_improves": holiday,
            "decision": "promote" if passed and recent and holiday else "shadow" if passed else "keep v1",
            "adds_information_to_market": bool(o["beta"][1] > 0 and o["brier_diff_free"][2] < 0)}


def slice_table(rows: list[dict[str, Any]]) -> str:
    lines = ["| slice | games | priced | v1 | v2b | v2b - v1 [95% CI] | market | BSS | "
             "v2b - market [95% CI] | beta [95% CI] |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['slice']} | {r['games']} | {r['priced']} | {r['v1']:.4f} | {r['v2b']:.4f} | "
                     f"{_ci(r['diff'])} | {r['market']:.4f} | {r['bss']:+.2%} | {_ci(r['vs_market'])} | "
                     f"{_ci(r['beta'], 3)} |")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the NCAAM backtest")
    parser.add_argument("--score-only", action="store_true")
    if not parser.parse_args().score_only:
        run()
    metrics, frame = score("ncaam", COMPARISONS), pl.read_parquet(PREDICTIONS)
    rows = stability(frame)
    y, new, old = (frame[c].to_numpy().astype(float) for c in ("home_win", f"{NEW}__ensemble", f"{OLD}__ensemble"))
    metrics |= {"stability": rows, "verdict": verdict(metrics, rows),
                "primary_week_clusters": ortho.mean_ci((new - y) ** 2 - (old - y) ** 2, days(frame, "1w"))}
    payload = {"code_sha256": code_sha256(), "margin_params": ladder_v2.margin_params(), "ncaam": metrics}
    (OUT / "ncaam_metrics.json").write_text(json.dumps(payload, indent=2, allow_nan=False, default=str) + "\n")
    (OUT / "NCAAM_TABLES.md").write_text(tables(metrics) + "\n\n" + slice_table(rows) + "\n")
    print((OUT / "NCAAM_TABLES.md").read_text())
    print(json.dumps(metrics["verdict"]), "week clusters", _ci(metrics["primary_week_clusters"], 5))
    return 0


if __name__ == "__main__":
    sys.exit(main())
