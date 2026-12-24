"""Backtest metrics on one set of games: those with a closing market price.

The ablation reports score each model on every out-of-sample game but the market, and BSS, only on priced games. Shown
side by side those Briers do not reproduce the BSS. This writes a compact table in which model, market and BSS all use
the priced games, so ``1 - brier / market_brier == bss`` holds for every row. The site and vault read this file.

    uv run python -m src.priced_metrics      # needs the rebuildable *_predictions_v2.parquet files
"""

from __future__ import annotations

import json
from typing import Any

import polars as pl

from src import ablation_v2, paths
from src.ladder import brier, brier_skill, ece, log_loss
from src.team_xref import SPORTS

PATH = paths.ARTIFACTS / "backtest" / "production" / "priced_metrics.json"
VERSIONS = {"v1": "v1_baseline", "v2b_full": "v2b_full"}


def score(frame: pl.DataFrame) -> dict[str, Any]:
    priced = frame.filter(pl.col("p_market").is_not_null())
    y, pm = priced["home_win"].to_numpy().astype(float), priced["p_market"].to_numpy()

    def metrics(p: Any) -> dict[str, float]:
        return {"brier": brier(p, y), "log_loss": log_loss(p, y), "ece": ece(p, y)}

    out: dict[str, Any] = {"games_all": frame.height, "games": priced.height, "market": metrics(pm)}
    for name, column in VERSIONS.items():
        p = priced[f"{column}__ensemble"].to_numpy()
        out[name] = metrics(p) | {"bss": brier_skill(p, pm, y)}
    diff = ablation_v2.compare(priced, VERSIONS["v2b_full"], VERSIONS["v1"])
    out["v2b_minus_v1"] = {"brier_diff": diff["brier_diff"], "ci95": diff["ci95"]}
    return out


def main() -> int:
    table = {s: score(pl.read_parquet(ablation_v2.OUT / f"{s}_predictions_v2.parquet")) for s in SPORTS}
    PATH.write_text(json.dumps(table, indent=1) + "\n")
    for sport, m in table.items():
        print(f"{sport:6} n={m['games']:>6} market={m['market']['brier']:.4f} " + "  ".join(
            f"{v}={m[v]['brier']:.4f} ({m[v]['bss']:+.2%})" for v in VERSIONS)
            + "  diff={:+.5f} [{:+.5f}, {:+.5f}]".format(m["v2b_minus_v1"]["brier_diff"], *m["v2b_minus_v1"]["ci95"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
