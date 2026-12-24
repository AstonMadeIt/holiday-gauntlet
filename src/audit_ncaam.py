"""Forensic leakage audit of the NCAAM features on real games. Writes artifacts/backtest/v2/ncaam_audit.json.

For each cutoff, everything a forecaster could not have had is deleted: games that start later, results of games
not finished, and box scores not yet published. Features are rebuilt from what is left and must match the
backtest's saved rows bit for bit. Then deliberate leaks are injected, and the same check must catch every one.
"""

from __future__ import annotations

import json
import multiprocessing
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta
from typing import Any

import numpy as np
import polars as pl

from src import features_ncaam, features_v2, ladder_v2
from src.ablation_ncaam import OUT, PREDICTIONS, build_table, fit_block, one_thread
from src.features import FEATURE_COLUMNS, load_games
from src.features_v2 import load_conferences, load_stats, v2_columns
from src.ladder import SEED

LAG = timedelta(hours=12)  # restated here on purpose, so a changed constant cannot hide from its own audit
COLUMNS = ("elo_prob", *FEATURE_COLUMNS, *v2_columns("ncaam"))
Bug = Callable[[pl.DataFrame], pl.DataFrame]


def truncate(games: pl.DataFrame, stats: pl.DataFrame, now: datetime) -> tuple[pl.DataFrame, pl.DataFrame]:
    finished, published = pl.col("completed_at") < now, pl.col("completed_at") + LAG < now
    seen = games.filter(published)["game_uid"].implode()
    kept = games.filter(pl.col("start_utc") <= now + timedelta(minutes=10)).with_columns(
        pl.when(finished).then(c).alias(c) for c in ("home_score", "away_score", "home_eff", "away_eff"))
    return kept, stats.filter(pl.col("game_uid").is_in(seen))


def mismatches(a: pl.DataFrame, b: pl.DataFrame, columns: tuple[str, ...] = COLUMNS) -> int:
    """Rows of ``b`` that differ from ``a`` in at least one bit of one column."""
    left = b.select("game_uid").join(a, on="game_uid", how="left", validate="1:1", maintain_order="left")
    x, y = (f.select(pl.col(columns).cast(pl.Float64)).to_numpy().copy(order="C").view(np.uint64) for f in (left, b))
    return int((x != y).any(axis=1).sum())


def check(cutoff: datetime) -> dict[str, Any]:
    one_thread()
    games, conferences = load_games("ncaam"), load_conferences("ncaam")
    saved = pl.read_parquet(OUT / "ncaam_features_v2.parquet")
    kept, stats = truncate(games, load_stats("ncaam", games), cutoff)
    new = build_table(kept, stats, conferences).filter(pl.col("as_of_utc") <= cutoff)
    sharp = new.filter(pl.col("as_of_utc") == cutoff)
    return {"cutoff": str(cutoff), "sharp_rows": sharp.height, "sharp_mismatches": mismatches(saved, sharp),
            "rows": new.height, "mismatches": mismatches(saved, new)}


def refit(k: int) -> dict[str, Any]:
    """Rebuild and refit one whole test block from data that existed when it opened. Predictions must not move."""
    one_thread()
    games, conferences = load_games("ncaam"), load_conferences("ncaam")
    saved = pl.read_parquet(PREDICTIONS)
    opens = saved["block_open"].unique().sort()[k]
    kept, stats = truncate(games, load_stats("ncaam", games), opens)
    table = build_table(kept, stats, conferences)
    train, sharp = table.filter(pl.col("completed_at") < opens), table.filter(pl.col("as_of_utc") == opens)
    full = pl.read_parquet(OUT / "ncaam_features_v2.parquet")
    old_train, old_block = next(p for p in ladder_v2.blocks(full, "ncaam") if p[1]["block_open"][0] == opens)
    # Matrix products round differently for different row counts (about 1e-16), so the rebuilt rows are predicted
    # inside a block of the original shape. The other rows are padding: they are never compared or trained on.
    inside = pl.col("game_uid").is_in(sharp["game_uid"].implode())
    others = old_block.drop("block_open").filter(~inside)
    padded = pl.concat([others, sharp.select(others.columns)])
    order = old_block.select("game_uid")
    padded = order.join(padded, on="game_uid", how="left", validate="1:1", maintain_order="left")
    preds = fit_block((train, padded.select(sharp.columns).with_columns(block_open=pl.lit(opens)))).filter(inside)
    cols = tuple(c for c in preds.columns if "__" in c)
    return {"block_open": str(opens), "train_rows": train.height,
            "train_mismatches": abs(old_train.height - train.height)
            + mismatches(old_train, train, (*COLUMNS, "home_margin", "home_win")),
            "rows": preds.height, "columns": len(cols), "mismatches": mismatches(saved, preds, cols)}


def _same(games: pl.DataFrame) -> pl.DataFrame:
    return games


def _peek(self: Any, season: int) -> Any:
    """Deliberate leak: start a season from its own final ratings, learned in an earlier pass."""
    if season not in self.seasons:
        self.seasons[season] = features_ncaam.SeasonRatings(self.by_season[season], _FINAL.get(season), self.level)
        _LAST[season] = self.seasons[season]
    return self.seasons[season]


_FINAL: dict[int, Any] = {}
_LAST: dict[int, Any] = {}


def inject(name: str) -> dict[str, Any]:
    """Build with one bug, on the full and on the truncated history. A difference before the cutoff is a catch."""
    one_thread()
    games = load_games("ncaam").filter(pl.col("season").is_in([2025, 2026]))
    conferences, stats = load_conferences("ncaam"), load_stats("ncaam", games)
    row = games.filter((pl.col("season") == 2026) & pl.col("eligible")).group_by("start_utc").len().sort(
        "len", "start_utc", descending=True).row(0, named=True)
    cutoff = row["start_utc"] - timedelta(minutes=10)
    bug: Bug = _same
    if name == "box scores visible at the final whistle":
        features_v2.STATS_LAG = timedelta(0)
    elif name == "box scores visible at tip-off":
        features_v2.STATS_LAG = -timedelta(hours=3, minutes=30)
    elif name == "results visible at tip-off":
        def bug(g: pl.DataFrame) -> pl.DataFrame:
            return g.with_columns(completed_at="start_utc")
    elif name == "own result visible before the start":
        def bug(g: pl.DataFrame) -> pl.DataFrame:
            return g.with_columns(completed_at=pl.col("start_utc") - pl.duration(hours=1))
    elif name == "update before snapshot at equal times":
        near = pl.col("completed_at").is_between(cutoff - timedelta(minutes=30), cutoff + timedelta(minutes=30))
        games = games.with_columns(completed_at=pl.when(near).then(pl.lit(cutoff)).otherwise("completed_at"))
        def bug(g: pl.DataFrame) -> pl.DataFrame:
            return g.with_columns(completed_at=pl.col("completed_at") - pl.duration(microseconds=1))
    elif name == "season prior taken from the same season's final ratings":
        features_ncaam.NcaamEngine.season = _peek  # type: ignore[method-assign]
    elif name != "control: no bug":
        raise ValueError(name)
    # Truncation always uses the true finish times; only the builder is given the bug.
    kept, seen = truncate(games, stats, cutoff)
    out = []
    for g, s in ((games, stats), (kept, seen)):
        if "same season" in name:  # first pass learns the final ratings that the second pass leaks
            _FINAL.clear()
            build_table(g, s, conferences)
            _FINAL.update(_LAST)
        out.append(build_table(bug(g), s, conferences).filter(pl.col("as_of_utc") <= cutoff))
    wrong = mismatches(out[0], out[1])
    return {"bug": name, "rows_flagged": wrong, "caught": wrong > 0}


BUGS = ("control: no bug", "box scores visible at the final whistle", "box scores visible at tip-off",
        "results visible at tip-off", "own result visible before the start", "update before snapshot at equal times",
        "season prior taken from the same season's final ratings")


def main() -> None:
    saved = pl.read_parquet(PREDICTIONS)
    rng = np.random.default_rng(SEED)
    # Half the cutoffs come from the holiday window; each one checks every game frozen at that instant.
    et = pl.col("start_utc").dt.convert_time_zone("America/New_York")
    slots = saved.group_by("as_of_utc", "season").agg(pl.len(), md=(et.dt.month().cast(pl.Int32) * 100 + et.dt.day())
                                                      .first()).filter(pl.col("len") >= 4).sort("as_of_utc")
    window = pl.col("md").is_between(1220, 1231) | (pl.col("md") <= 110)
    cutoffs = [t for part in (slots.filter(window), slots.filter(~window))
               for t in part["as_of_utc"].gather(sorted(rng.choice(part.height, 12, replace=False).tolist()))]
    blocks = saved["block_open"].n_unique()
    with ProcessPoolExecutor(8, mp_context=multiprocessing.get_context("spawn"), max_tasks_per_child=1) as pool:
        refits = [pool.submit(refit, k) for k in (blocks // 3, blocks - 1)]
        checks, bugs = pool.map(check, cutoffs), pool.map(inject, BUGS)
        out = {"features": list(checks), "refits": [r.result() for r in refits], "injected": list(bugs)}
    clean = (all(c["mismatches"] == 0 for c in out["features"])
             and all(r["mismatches"] == r["train_mismatches"] == 0 for r in out["refits"])
             and all(b["caught"] == (not b["bug"].startswith("control")) for b in out["injected"]))
    summary = {"sharp_rows": sum(c["sharp_rows"] for c in out["features"]), "cutoffs": len(cutoffs), "clean": clean}
    (OUT / "ncaam_audit.json").write_text(json.dumps({"summary": summary, **out}, indent=2) + "\n")
    print(json.dumps({"summary": summary, "refits": out["refits"], "injected": out["injected"]}, indent=1))
    assert ladder_v2.WINSOR["ncaam"] and clean, "leakage audit failed"


if __name__ == "__main__":
    main()
