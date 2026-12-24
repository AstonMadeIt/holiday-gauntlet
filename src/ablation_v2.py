"""Run and score the v2 ablation. Rules and arms are registered in artifacts/backtest/V2_PREREG.md.

    uv run python -m src.ablation_v2                 # fit all sports, then score
    uv run python -m src.ablation_v2 --score-only    # rebuild tables from saved predictions
"""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from typing import Any

import numpy as np
import polars as pl
from polars.testing import assert_frame_equal
from threadpoolctl import threadpool_limits

from src import dq, ladder, ladder_v2, ortho, paths
from src.features import build_features, load_games, with_outcomes
from src.features_v2 import build_v2, contract, load_conferences, load_stats, v2_columns
from src.ladder import brier, ece, log_loss
from src.team_xref import Sport
from src.telemetry import RunLogger, code_sha256, sha256_bytes

BASE = paths.ARTIFACTS / "backtest"
OUT = BASE / "v2"
V1 = "v1_baseline"
SPORTS: tuple[Sport, ...] = ("nfl", "nba", "cfb")
"""NCAAM has its own pre-registration and runner: ``src.ablation_ncaam``."""
V1_RUNGS = ("home", "elo", "ridge", "catboost", "xgboost", "ensemble")
COMPARISONS: tuple[tuple[str, str, str], ...] = (
    ("v2b_full", V1, "PRIMARY: everything in v2"),
    ("v2a_margin_only", V1, "margin target, v1 features"),
    ("v2b_full", "v2a_margin_only", "v2 features, given a margin target"),
    ("v2b_full", "d1_v2feat_binary", "margin target, given v2 features"),
    ("d1_v2feat_binary", V1, "v2 features, binary target"),
    ("d2_margin_plus_mre", "v2a_margin_only", "margin-residual Elo only"),
    ("d3_margin_plus_eff", "v2a_margin_only", "sport efficiency block only"),
    ("v2b_full", "d3_margin_plus_eff", "POST HOC: margin-residual Elo on top of efficiency"),
)


def run(sport: Sport) -> str:
    """Build features, walk forward, and save one prediction row per v1 out-of-sample game."""
    threadpool_limits(1, user_api="blas")  # BLAS threads competing with the tree learners cost far more than they save
    logger = RunLogger()
    games = load_games(sport)
    stats = load_stats(sport, games)
    with logger.stage("features_v2", sport, sha256_bytes(stats.write_csv().encode())) as rec:
        base = build_features(games, sport)
        extra = build_v2(games, stats, sport, load_conferences(sport))
        dq.run_gate(extra, contract(sport), logger, sport)
        rec.row_count = extra.height
    table = base.join(extra.select("game_uid", *v2_columns(sport)), on="game_uid", how="left", validate="1:1")
    table = with_outcomes(table, games)
    if table.height != base.height or table["mre_diff"].null_count():
        raise AssertionError("v2 features do not cover the v1 rows")
    with logger.stage("walk_forward_v2", sport) as rec:
        saved = pl.read_parquet(BASE / f"{sport}_predictions.parquet")
        again = ladder.walk_forward(with_outcomes(base, games), sport)
        cols = ["game_uid", "home_win", *(f"p_{r}" for r in V1_RUNGS)]
        assert_frame_equal(saved.select(cols), again.select(cols), check_exact=False, rel_tol=0, abs_tol=1e-9)
        preds = ladder_v2.walk_forward_arms(table, sport)
        if preds["game_uid"].to_list() != saved["game_uid"].to_list():
            raise AssertionError("v2 was not scored on exactly the v1 games")
        rec.row_count = preds.height
    v1 = saved.select("game_uid", "p_market", *(pl.col(f"p_{r}").alias(f"{V1}__{r}") for r in V1_RUNGS))
    OUT.mkdir(parents=True, exist_ok=True)
    extra.write_parquet(OUT / f"{sport}_features_v2.parquet")
    preds.join(v1, on="game_uid", validate="1:1").sort("start_utc", "game_uid").write_parquet(
        OUT / f"{sport}_predictions_v2.parquet")
    return f"{sport}: {preds.height} games; v1 reproduced; {len(ladder_v2.arms(sport))} arms"


def _clusters(frame: pl.DataFrame) -> np.ndarray:
    unit = "1d" if frame["sport"][0] in ("nba", "ncaam") else "1w"
    return frame["start_utc"].dt.convert_time_zone("America/New_York").dt.truncate(unit).dt.date().to_numpy()


def _nll(p: np.ndarray, y: np.ndarray) -> np.ndarray:
    return np.asarray(-(y * np.log(p) + (1 - y) * np.log(1 - p)))


def compare(frame: pl.DataFrame, new: str, old: str) -> dict[str, Any]:
    """Paired difference (new - old) on the same games. Negative is better."""
    y, a, b = (frame[c].to_numpy().astype(float) for c in ("home_win", f"{new}__ensemble", f"{old}__ensemble"))
    clusters, delta = _clusters(frame), (a - y) ** 2 - (b - y) ** 2
    diff, low, high = ortho.mean_ci(delta, clusters)
    _, blow, bhigh = ortho.mean_ci(delta, clusters, 1 - 0.05 / 3)
    nll, nlow, nhigh = ortho.mean_ci(_nll(a, y) - _nll(b, y), clusters)
    seasons = {str(s): float(delta[frame["season"].to_numpy() == s].mean()) for s in frame["season"].unique().sort()}
    return {"brier_diff": diff, "ci95": [low, high], "ci_bonferroni3": [blow, bhigh], "log_loss_diff": nll,
            "log_loss_ci95": [nlow, nhigh], "by_season": seasons, "promoted": bool(high < 0 and nll < 0)}


def score(sport: Sport, comparisons: tuple[tuple[str, str, str], ...] = COMPARISONS) -> dict[str, Any]:
    frame = pl.read_parquet(OUT / f"{sport}_predictions_v2.parquet")
    priced = frame.filter(pl.col("p_market").is_not_null())
    y, ym = (f["home_win"].to_numpy().astype(float) for f in (frame, priced))
    pm, clusters = priced["p_market"].to_numpy(), _clusters(priced)
    done, opens = priced["completed_at"].to_list(), priced["block_open"].to_list()
    out: dict[str, Any] = {"sport": sport, "games": frame.height, "priced": priced.height, "rungs": {}, "ortho": {},
                           "market": {"brier": brier(pm, ym), "log_loss": log_loss(pm, ym), "ece": ece(pm, ym)}}
    for col in [c for c in frame.columns if "__" in c]:
        p, q = frame[col].to_numpy(), priced[col].to_numpy()
        diff, low, high = ortho.mean_ci((q - ym) ** 2 - (pm - ym) ** 2, clusters)
        out["rungs"][col] = {"brier": brier(p, y), "log_loss": log_loss(p, y), "ece": ece(p, y),
                             "bss": ladder.brier_skill(q, pm, ym), "vs_market": diff, "ci95": [low, high]}
        if col.endswith("__home"):
            continue
        wf = ortho.walk_forward_beta(q, pm, ym, done, opens)
        s = wf.scored
        entry: dict[str, Any] = {"beta": ortho.beta_ci(q, pm, ym, clusters), "oos_games": int(s.sum()),
                                 "beta_path": [float(wf.beta[s].min()), float(wf.beta[s].max())],
                                 "beta_last": float(wf.beta[s][-1])}
        for name, blended in (("free", wf.p_free), ("unit", wf.p_unit)):
            sq = (blended - ym) ** 2 - (pm - ym) ** 2
            entry[f"brier_diff_{name}"] = ortho.mean_ci(sq[s], clusters[s])
            entry[f"log_loss_diff_{name}"] = ortho.mean_ci((_nll(blended, ym) - _nll(pm, ym))[s], clusters[s])
        if col.endswith("__ensemble"):
            entry["joint"] = ortho.joint_weight(q, pm, ym, clusters)
        out["ortho"][col] = entry
    out["comparisons"] = [{"new": a, "old": b, "what": w, **compare(frame, a, b)} for a, b, w in comparisons]
    return out


def _ci(triple: Any, digits: int = 4) -> str:
    mean, low, high = triple
    return f"{mean:+.{digits}f} [{low:+.{digits}f}, {high:+.{digits}f}]"


def tables(m: dict[str, Any]) -> str:
    lines = [f"### {m['sport'].upper()} ({m['games']} games, {m['priced']} priced)", "",
             "| arm | rung | Brier | log-loss | ECE | BSS vs market | Brier - market [95% CI] |",
             "|---|---|---|---|---|---|---|"]
    for col, r in m["rungs"].items():
        arm, rung = col.split("__")
        lines.append(f"| {arm} | {rung} | {r['brier']:.4f} | {r['log_loss']:.4f} | {r['ece']:.4f} | {r['bss']:+.2%} | "
                     f"{_ci((r['vs_market'], *r['ci95']))} |")
    k = m["market"]
    lines += [f"| market | - | {k['brier']:.4f} | {k['log_loss']:.4f} | {k['ece']:.4f} | - | - |", "",
              "| ensemble comparison (new vs old) | isolates | Brier diff [95% CI] | log-loss diff [95% CI] | passes |",
              "|---|---|---|---|---|"]
    for c in m["comparisons"]:
        lines.append(f"| {c['new']} vs {c['old']} | {c['what']} | {_ci((c['brier_diff'], *c['ci95']), 5)} | "
                     f"{_ci((c['log_loss_diff'], *c['log_loss_ci95']), 5)} | {'yes' if c['promoted'] else 'no'} |")
    lines += ["", "| rung | beta, all games [95% CI] | walk-forward beta range | OOS games | "
              "OOS Brier blend - market, free beta [95% CI] | same, beta in [0, 1] | joint weight [95% CI] |",
              "|---|---|---|---|---|---|---|"]
    for col, o in m["ortho"].items():
        lines.append(f"| {col} | {_ci(o['beta'], 3)} | {o['beta_path'][0]:+.3f} to {o['beta_path'][1]:+.3f} | "
                     f"{o['oos_games']} | {_ci(o['brier_diff_free'], 5)} | {_ci(o['brier_diff_unit'], 5)} | "
                     f"{_ci(o['joint'], 3) if 'joint' in o else '-'} |")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the v2 ablation")
    parser.add_argument("--sports", nargs="+", default=list(SPORTS), choices=SPORTS)
    parser.add_argument("--score-only", action="store_true")
    args = parser.parse_args()
    if not args.score_only:
        with ProcessPoolExecutor(2) as pool:
            for line in pool.map(run, args.sports):
                print(line, flush=True)
    results = {s: score(s) for s in args.sports}
    payload = {"code_sha256": code_sha256(), "margin_params": ladder_v2.margin_params(), "sports": results}
    (OUT / "v2_metrics.json").write_text(json.dumps(payload, indent=2, allow_nan=False, default=str) + "\n")
    (OUT / "V2_TABLES.md").write_text("\n\n".join(tables(results[s]) for s in args.sports) + "\n")
    print((OUT / "V2_TABLES.md").read_text())
    return 0


if __name__ == "__main__":
    sys.exit(main())
