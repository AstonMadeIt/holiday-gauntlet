"""Which model version each sport freezes with, and the backtest record of exactly those versions.

    uv run python -m src.production     # rebuild artifacts/backtest/production/ from the saved ablation predictions

The policy follows the pre-registered rules in ``artifacts/backtest/V2_PREREG.md`` and ``NCAAM_PREREG.md``. A version
changes here, in a commit, or not at all: freezes read this table and record its value in every receipt.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import polars as pl

from src import dq, ladder_v2, paths
from src.features import build_features, load_games
from src.features_v2 import build_v2, contract, load_conferences, load_stats, v2_columns
from src.ladder import BLENDED, FittedLadder, evaluate, fit_ladder
from src.market import historical_market
from src.team_xref import SPORTS, Sport
from src.telemetry import RunLogger, code_sha256

V1 = "v1"
MODEL_VERSION: dict[Sport, str] = {"nfl": V1, "nba": V1, "cfb": "v2b_full", "ncaam": "v2b_full"}
SHADOW: dict[Sport, str] = {"nba": "v2b_full"}
"""Challengers that are reported but never frozen as the official model."""
REASON: dict[Sport, str] = {
    "nfl": "v2b_full failed the pre-registered rule: its interval against v1 includes zero.",
    "nba": "v2b_full passed narrowly and its gain faded over the latest two seasons, so it stays a shadow challenger.",
    "cfb": "v2b_full passed the pre-registered rule. Most of the gain is early-season; expect less in bowls.",
    "ncaam": "v2b_full passed the pre-registered rule, improved in every season and in the Dec 20 to Jan 10 window.",
}
BACKTEST = Path("artifacts") / "backtest"


def ortho_beta(root: Path, sport: Sport, version: str) -> dict[str, Any] | None:
    """Market-orthogonal beta record of the ensemble for this arm: ``beta`` [point, lo, hi], path, OOS games."""
    name = "ncaam_metrics.json" if sport == "ncaam" else "v2_metrics.json"
    path = root / BACKTEST / "v2" / name
    if not path.exists():
        return None
    doc: dict[str, Any] = json.loads(path.read_text())
    arm_doc = doc["ncaam"] if sport == "ncaam" else doc["sports"][sport]
    arm = "v1_baseline" if version == V1 else version
    record: dict[str, Any] | None = arm_doc.get("ortho", {}).get(f"{arm}__ensemble")
    return record


def market_edge_proven(root: Path, sport: Sport, version: str) -> bool:
    """True only when the ensemble's market-orthogonal beta interval and its walk-forward path are both above zero."""
    record = ortho_beta(root, sport, version)
    if not record:
        return False
    beta, low, _high = record["beta"]
    return bool(beta > 0 and low > 0 and min(record.get("beta_path", [0.0])) > 0)


def arm(sport: Sport) -> ladder_v2.Arm:
    return next(a for a in ladder_v2.arms(sport) if a.name == MODEL_VERSION[sport])


def feature_table(games: pl.DataFrame, sport: Sport, logger: RunLogger, now: datetime | None = None) -> pl.DataFrame:
    """The feature rows the sport's production model needs: v1 columns, plus gated v2 columns when promoted."""
    base = build_features(games, sport, now_utc=now)
    if MODEL_VERSION[sport] == V1:
        return base
    extra = build_v2(games, load_stats(sport, games), sport, load_conferences(sport), now_utc=now)
    dq.run_gate(extra, contract(sport), logger, sport)
    v2 = extra.select("game_uid", "last_input_v2_utc", *v2_columns(sport), v2_as_of="as_of_utc")
    table = base.join(v2, on="game_uid", how="left", validate="1:1", maintain_order="left")
    if table["mre_diff"].null_count() or not (table["as_of_utc"] == table["v2_as_of"]).all():
        raise AssertionError("v2 features do not cover the v1 rows at the same as-of times")
    return table.with_columns(last_input_utc=pl.max_horizontal("last_input_utc", "last_input_v2_utc")).drop(
        "last_input_v2_utc", "v2_as_of")


def fit(history: pl.DataFrame, sport: Sport) -> FittedLadder | ladder_v2.FittedArm:
    """Fit the sport's production model on finished games."""
    return fit_ladder(history, sport) if MODEL_VERSION[sport] == V1 else ladder_v2.fit_arm(history, sport, arm(sport))


# --- backtest record -------------------------------------------------------------------------------


def backtest_files(root: Path, sport: Sport) -> tuple[Path, Path]:
    """(metrics, predictions) of the version in production. v1 sports use the original v1 artifacts."""
    base = root / BACKTEST if MODEL_VERSION[sport] == V1 else root / BACKTEST / "production"
    return base / f"{sport}_metrics.json", base / f"{sport}_predictions.parquet"


def ablation_metrics(root: Path, sport: Sport) -> dict[str, Any]:
    name = "ncaam_metrics.json" if sport == "ncaam" else "v2_metrics.json"
    doc: dict[str, Any] = json.loads((root / BACKTEST / "v2" / name).read_text())
    out: dict[str, Any] = doc["ncaam"] if sport == "ncaam" else doc["sports"][sport]
    return out


def model_cards(root: Path) -> list[dict[str, Any]]:
    """One record per sport: production ensemble, the other version, and the paired difference. All copied.

    Every number shown uses the games with a closing price. ``passes_rule`` is the registered decision, which was made
    on all games.
    """
    cards = []
    priced = json.loads((root / BACKTEST / "production" / "priced_metrics.json").read_text())
    for sport in SPORTS:
        m = ablation_metrics(root, sport)
        same = priced[sport]
        diff = next(c for c in m["comparisons"] if (c["new"], c["old"]) == ("v2b_full", "v1_baseline"))
        version = MODEL_VERSION[sport]
        cards.append({
            "sport": sport, "production": version, "shadow": SHADOW.get(sport), "reason": REASON[sport],
            "decision": "PROMOTED" if version != V1 else "SHADOW" if sport in SHADOW else "KEPT",
            "games": same["games"], "games_all": same["games_all"],
            **{k: {n: round(v, 6) for n, v in same[k].items()} for k in ("v1", "v2b_full", "market")},
            "v2b_minus_v1_brier": round(same["v2b_minus_v1"]["brier_diff"], 6),
            "ci95": [round(x, 6) for x in same["v2b_minus_v1"]["ci95"]],
            "passes_rule": bool(diff["promoted"])})
    return cards


def build(root: Path, sport: Sport) -> dict[str, Any]:
    """Compact copy of a promoted arm's out-of-sample predictions in the v1 schema, scored by the v1 scorer."""
    chosen = arm(sport)
    full = pl.read_parquet(root / BACKTEST / "v2" / f"{sport}_predictions_v2.parquet")
    rungs = {"ensemble": f"{chosen.name}__ensemble", "home": "v1_baseline__home",
             **{r: f"{chosen.name}__{n}" for r, n in zip(BLENDED, chosen.rungs, strict=False)}}
    preds = full.select("game_uid", "sport", "season", "start_utc", "as_of_utc", "home_win",
                        *(pl.col(rungs[r]).alias(f"p_{r}") for r in dq.RUNGS), model_version=pl.lit(chosen.name))
    market = historical_market(sport, load_games(sport))
    metrics = evaluate(preds, market)
    want = ablation_metrics(root, sport)["rungs"][f"{chosen.name}__ensemble"]
    got = metrics["rungs"]["ensemble"]
    if abs(got["brier"] - want["brier"]) > 1e-12 or abs(got["vs_market"]["bss"] - want["bss"]) > 1e-12:
        raise AssertionError(f"{sport}: production record does not reproduce the ablation")
    metrics |= {"model_version": chosen.name, "code_sha256": code_sha256()}
    m_path, p_path = backtest_files(root, sport)
    m_path.parent.mkdir(parents=True, exist_ok=True)
    preds.join(market, on="game_uid", how="left", maintain_order="left").write_parquet(p_path, compression_level=19)
    m_path.write_text(json.dumps(metrics, indent=2, allow_nan=False) + "\n")
    return metrics


def main() -> int:
    for sport in SPORTS:
        if MODEL_VERSION[sport] != V1:
            m = build(paths.ROOT, sport)
            r = m["rungs"]["ensemble"]
            print(f"{sport} {m['model_version']}: {m['games']} games, Brier {r['brier']:.4f}, "
                  f"BSS {r['vs_market']['bss']:+.2%}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
