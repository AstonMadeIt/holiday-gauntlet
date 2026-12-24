"""Walk-forward calibrated model ladder and its scoring.

Every rung sees the same PIT table. For each block of games the ladder is refitted on games that had
finished before the block's first freeze, so every backtest prediction is out of sample. Calibration
and blend weights come from time-ordered out-of-fold predictions *inside* the training window.

Hyperparameters are fixed in advance and were not searched on the backtest.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import numpy as np
import polars as pl
from catboost import CatBoostClassifier
from numpy.typing import NDArray
from scipy.special import expit, logit
from sklearn.impute import SimpleImputer
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import TimeSeriesSplit
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from xgboost import XGBClassifier

from src import dq, paths
from src.features import CONFIG, FEATURE_COLUMNS, assert_feature_columns, build_features, load_games, with_outcomes
from src.market import historical_market
from src.team_xref import SPORTS, Sport
from src.telemetry import RunLogger, canonical_json, code_sha256, sha256_bytes

Array = NDArray[np.float64]
RUNGS = dq.RUNGS
BLENDED = ("elo", "ridge", "catboost", "xgboost")
EPS = 1e-4  # bound on published probabilities, so one upset cannot produce an infinite loss
MIN_HISTORY = 5
ISOTONIC_MIN = 1500
SEED = 20261225

PARAMS: dict[str, dict[str, Any]] = {
    "ridge": {"alpha": 100.0, "max_iter": 2000},
    "catboost": {"iterations": 300, "depth": 4, "learning_rate": 0.03, "l2_leaf_reg": 20.0, "random_seed": SEED,
                 "verbose": False, "allow_writing_files": False, "thread_count": 4},
    "xgboost": {"n_estimators": 250, "max_depth": 3, "learning_rate": 0.03, "min_child_weight": 20, "subsample": 0.8,
                "colsample_bytree": 0.7, "reg_lambda": 20.0, "tree_method": "hist", "random_state": SEED, "n_jobs": 4},
}

assert_feature_columns()


def _clip(p: Array) -> Array:
    return np.clip(np.asarray(p, dtype=float), EPS, 1 - EPS)


# --- models ----------------------------------------------------------------------------------------


def _new_model(rung: str) -> Any:
    if rung == "ridge":
        return make_pipeline(SimpleImputer(strategy="constant", fill_value=0.0, keep_empty_features=True),
                             StandardScaler(), LogisticRegression(**PARAMS["ridge"]))
    return CatBoostClassifier(**PARAMS["catboost"]) if rung == "catboost" else XGBClassifier(**PARAMS["xgboost"])


class Calibrator:
    """Platt scaling on the logit, or isotonic when it wins on a later, held-out slice of OOF data."""

    def __init__(self) -> None:
        self.method = "identity"
        self._fn: Callable[[Array], Array] = _clip

    @staticmethod
    def _platt(p: Array, y: Array) -> Callable[[Array], Array]:
        model = LogisticRegression(alpha=1e-6, max_iter=1000).fit(logit(_clip(p)).reshape(-1, 1), y)
        slope, icpt = float(model.coef_[0, 0]), float(model.intercept_[0])
        if slope <= 0:  # would reverse the ranking: OOF signal is noise, so leave scores alone
            return _clip
        return lambda q: expit(slope * logit(_clip(q)) + icpt)

    @staticmethod
    def _isotonic(p: Array, y: Array) -> Callable[[Array], Array]:
        model = IsotonicRegression(y_min=0.02, y_max=0.98, out_of_bounds="clip").fit(p, y)
        return lambda q: np.asarray(model.predict(q), dtype=float)

    def fit(self, p: Array, y: Array) -> Calibrator:
        builder, self.method = self._platt, "platt"
        if len(p) >= ISOTONIC_MIN:
            cut = int(0.7 * len(p))
            platt, isotonic = (log_loss(f(p[:cut], y[:cut])(p[cut:]), y[cut:]) for f in (self._platt, self._isotonic))
            if isotonic < platt:
                builder, self.method = self._isotonic, "isotonic"
        self._fn = builder(p, y)
        return self

    def __call__(self, p: Array) -> Array:
        return _clip(self._fn(np.asarray(p, dtype=float)))


@dataclass
class FittedLadder:
    sport: Sport
    home_rate: float
    neutral_rate: float
    models: dict[str, Any]
    calibrators: dict[str, Calibrator]
    weights: dict[str, float]
    n_train: int
    train_end: str
    train_sha256: str
    model_version = "v1"
    target = "win"
    columns = FEATURE_COLUMNS

    @property
    def calibration(self) -> dict[str, str]:
        return {r: c.method for r, c in self.calibrators.items()}

    @property
    def version(self) -> str:
        """Identifies code, parameters and training rows; the same inputs give the same version."""
        return f"ladder-{self.sport}-" + sha256_bytes(canonical_json(
            {"params": PARAMS, "features": FEATURE_COLUMNS, "train": self.train_sha256, "code": code_sha256()}))[:16]

    def predict(self, frame: pl.DataFrame) -> dict[str, Array]:
        x = _matrix(frame)
        neutral = frame["neutral"].to_numpy() > 0
        out = {"home": np.where(neutral, self.neutral_rate, self.home_rate), "elo": _clip(frame["elo_prob"].to_numpy())}
        out["ridge"] = _clip(self.models["ridge"].predict_proba(x)[:, 1])
        for rung in ("catboost", "xgboost"):
            out[rung] = self.calibrators[rung](self.models[rung].predict_proba(x)[:, 1])
        out["ensemble"] = _clip(np.sum([self.weights[r] * out[r] for r in BLENDED], axis=0))
        return out


def _matrix(frame: pl.DataFrame) -> Array:
    assert_feature_columns()
    return frame.select(FEATURE_COLUMNS).to_numpy().astype(float)


def _smoothed(wins: float, n: int, prior: float, strength: float) -> float:
    return (wins + prior * strength) / (n + strength)


def home_rates(y: Array, neutral: NDArray[Any]) -> tuple[float, float]:
    """Smoothed win rate of the listed home team: (true home games, neutral sites)."""
    at_home = y[~neutral]
    return (_smoothed(at_home.sum(), len(at_home), 0.55, 50),
            _smoothed(y[neutral].sum(), int(neutral.sum()), 0.5, 50))


def trainable(table: pl.DataFrame) -> pl.DataFrame:
    """Labelled rows where both teams have enough history for their features to mean something."""
    return table.filter(pl.col("home_win").is_not_null() & (pl.col("history_home") >= MIN_HISTORY)
                        & (pl.col("history_away") >= MIN_HISTORY)).sort("start_utc", "game_uid")


def fit_ladder(train: pl.DataFrame, sport: Sport) -> FittedLadder:
    """Fit every rung on ``train``, which must hold only games finished before the prediction time."""
    train = trainable(train)
    x, y = _matrix(train), train["home_win"].to_numpy().astype(float)
    neutral = train["neutral"].to_numpy() > 0
    oof: dict[str, list[Array]] = {r: [] for r in BLENDED}
    oof_y: list[Array] = []
    elo = train["elo_prob"].to_numpy()
    for fit_idx, val_idx in TimeSeriesSplit(n_splits=4).split(x):
        oof["elo"].append(elo[val_idx])
        for rung in ("ridge", "catboost", "xgboost"):
            oof[rung].append(_new_model(rung).fit(x[fit_idx], y[fit_idx]).predict_proba(x[val_idx])[:, 1])
        oof_y.append(y[val_idx])
    truth = np.concatenate(oof_y)
    stacked = {r: np.concatenate(v).astype(float) for r, v in oof.items()}
    calibrators = {r: Calibrator().fit(stacked[r], truth) for r in ("catboost", "xgboost")}
    inverse = {r: 1.0 / brier(calibrators[r](p) if r in calibrators else p, truth) for r, p in stacked.items()}
    fingerprint = train.select("game_uid", "home_win", "as_of_utc", *FEATURE_COLUMNS).write_csv().encode()
    return FittedLadder(
        sport, *home_rates(y, neutral),
        {r: _new_model(r).fit(x, y) for r in ("ridge", "catboost", "xgboost")}, calibrators,
        {r: w / sum(inverse.values()) for r, w in inverse.items()}, len(y), str(train["completed_at"].max()),
        sha256_bytes(fingerprint))


def walk_forward(table: pl.DataFrame, sport: Sport) -> pl.DataFrame:
    """Out-of-sample predictions for every finished game in the configured test seasons."""
    cfg = CONFIG[sport]
    test = table.filter(pl.col("season").is_in(cfg.test_seasons) & pl.col("home_win").is_not_null()).sort("start_utc")
    blocks: list[pl.DataFrame] = []
    while test.height:
        opens = test["as_of_utc"].min()
        block = test.filter(pl.col("start_utc") < opens + timedelta(days=cfg.refit_days))  # type: ignore[operator]
        test = test.filter(~pl.col("game_uid").is_in(block["game_uid"].to_list()))
        train = table.filter(pl.col("completed_at") < opens)
        if not (train["completed_at"].max() < block["as_of_utc"].min()):  # type: ignore[operator]
            raise AssertionError("walk-forward leakage: training overlaps the test block")
        ladder = fit_ladder(train, sport)
        preds = ladder.predict(block)
        blocks.append(block.select("game_uid", "sport", "season", "start_utc", "as_of_utc", "home_key", "away_key",
                                   "neutral", "home_win").with_columns(
            *(pl.Series(f"p_{r}", preds[r]) for r in RUNGS), n_train=pl.lit(ladder.n_train),
            model_version=pl.lit(ladder.version)))
    return pl.concat(blocks).sort("start_utc", "game_uid")


# --- scoring ---------------------------------------------------------------------------------------


def brier(p: Array, y: Array) -> float:
    return float(np.mean((p - y) ** 2))


def log_loss(p: Array, y: Array) -> float:
    q = np.clip(p, 1e-6, 1 - 1e-6)
    return float(-np.mean(y * np.log(q) + (1 - y) * np.log(1 - q)))


def reliability(p: Array, y: Array, bins: int = 10) -> list[dict[str, float]]:
    """Equal-width reliability bins; empty bins are omitted."""
    which = np.minimum((p * bins).astype(int), bins - 1)
    return [{"low": b / bins, "high": (b + 1) / bins, "n": int(m.sum()),
             "mean_p": float(p[m].mean()), "win_rate": float(y[m].mean())}
            for b in range(bins) if (m := which == b).any()]


def ece(p: Array, y: Array, bins: int = 10) -> float:
    return float(sum(b["n"] * abs(b["mean_p"] - b["win_rate"]) for b in reliability(p, y, bins)) / len(p))


def brier_skill(p: Array, market: Array, y: Array) -> float:
    """1 - Brier(model) / Brier(market). Positive means the model beat the market."""
    return 1.0 - brier(p, y) / brier(market, y)


def paired_bootstrap(p: Array, market: Array, y: Array, clusters: NDArray[Any] | None = None, n: int = 2000,
                     seed: int = SEED) -> tuple[float, float, float]:
    """(mean, low, high) 95% interval for Brier(model) - Brier(market) on the same games.

    With ``clusters``, whole groups are resampled, which allows for correlation inside a day or week.
    """
    delta = (p - y) ** 2 - (market - y) ** 2
    rng = np.random.default_rng(seed)
    if clusters is None:
        means = np.array([delta[rng.integers(0, len(delta), len(delta))].mean() for _ in range(n)])
    else:
        _, inverse = np.unique(clusters, return_inverse=True)
        sums, sizes = np.bincount(inverse, delta), np.bincount(inverse)
        draws = rng.integers(0, len(sums), (n, len(sums)))
        means = sums[draws].sum(axis=1) / sizes[draws].sum(axis=1)
    low, high = np.percentile(means, [2.5, 97.5])
    return float(delta.mean()), float(low), float(high)


def shadow_kelly(frame: pl.DataFrame, rung: str, fraction: float = 0.25, min_edge: float = 0.02,
                 bet_cap: float = 0.02, day_cap: float = 0.20) -> dict[str, float]:
    """Paper-only fractional Kelly at vig-inclusive prices. A diagnostic: nothing here places a bet.

    All of a day's stakes are sized from the opening bankroll and settled together.
    """
    bank = peak = 1.0
    drawdown = staked = profit = 0.0
    bets = wins = 0
    days = frame.with_columns(day=pl.col("start_utc").dt.convert_time_zone("America/New_York").dt.date())
    for (_,), day in days.sort("start_utc").group_by("day", maintain_order=True):
        slips: list[tuple[float, float]] = []
        for p, dh, da, y in day.select(f"p_{rung}", "dec_home", "dec_away", "home_win").iter_rows():
            for prob, dec, won in ((p, dh, y == 1), (1 - p, da, y == 0)):
                edge = prob * dec - 1
                if edge > min_edge:
                    slips.append((min(fraction * edge / (dec - 1), bet_cap), dec - 1 if won else -1.0))
                    bets, wins = bets + 1, wins + won
        exposure = sum(s for s, _ in slips)
        scale = min(1.0, day_cap / exposure) if exposure else 0.0
        pnl = sum(s * scale * r for s, r in slips) * bank
        staked, profit = staked + exposure * scale * bank, profit + pnl
        bank += pnl
        peak = max(peak, bank)
        drawdown = max(drawdown, 1 - bank / peak)
    return {"final_bankroll": bank, "bets": bets, "win_rate": wins / bets if bets else 0.0,
            "roi": profit / staked if staked else 0.0, "max_drawdown": drawdown}


def evaluate(preds: pl.DataFrame, market: pl.DataFrame) -> dict[str, Any]:
    """Score every rung on all games, and against the market on the games the market priced."""
    y = preds["home_win"].to_numpy().astype(float)
    joined = preds.join(market, on="game_uid", how="inner").sort("start_utc", "game_uid")
    ym, pm = joined["home_win"].to_numpy().astype(float), joined["p_market"].to_numpy()
    # Basketball is played daily and football weekly, so those are the natural correlation clusters.
    unit = "1d" if preds["sport"][0] in ("nba", "ncaam") else "1w"
    clusters = joined["start_utc"].dt.convert_time_zone("America/New_York").dt.truncate(unit).dt.date().to_numpy()
    out: dict[str, Any] = {
        "sport": preds["sport"][0], "games": preds.height, "games_with_market": joined.height,
        "first_game": str(preds["start_utc"].min()), "last_game": str(preds["start_utc"].max()),
        "market": {"brier": brier(pm, ym), "log_loss": log_loss(pm, ym), "ece": ece(pm, ym),
                   "reliability": reliability(pm, ym)}, "rungs": {}, "by_season": {}}
    for rung in RUNGS:
        p, q = preds[f"p_{rung}"].to_numpy(), joined[f"p_{rung}"].to_numpy()
        mean, low, high = paired_bootstrap(q, pm, ym)
        _, clow, chigh = paired_bootstrap(q, pm, ym, clusters)
        out["rungs"][rung] = {
            "brier": brier(p, y), "log_loss": log_loss(p, y), "ece": ece(p, y), "reliability": reliability(p, y),
            "vs_market": {"brier": brier(q, ym), "log_loss": log_loss(q, ym), "bss": brier_skill(q, pm, ym),
                          "brier_diff": mean, "ci95": [low, high], "ci95_clustered": [clow, chigh]},
            "shadow_kelly_quarter": shadow_kelly(joined, rung)}
    for (season,), group in joined.group_by("season", maintain_order=True):
        gy = group["home_win"].to_numpy().astype(float)
        out["by_season"][str(season)] = {"games": group.height, "market": brier(group["p_market"].to_numpy(), gy),
                                         **{r: brier(group[f"p_{r}"].to_numpy(), gy) for r in RUNGS}}
    return out


# --- CLI -------------------------------------------------------------------------------------------


def run_backtest(sport: Sport, logger: RunLogger) -> dict[str, Any]:
    """Load, gate, build features, walk forward, score and write artifacts for one sport."""
    out = paths.ARTIFACTS / "backtest"
    out.mkdir(parents=True, exist_ok=True)
    with logger.stage("features", sport) as rec:
        games = load_games(sport)
        dq.run_gate(games, dq.games_contract(sport), logger, sport)
        features = build_features(games, sport)
        features.write_parquet(out / f"{sport}_features.parquet")
        rec.row_count, rec.input_sha256 = features.height, sha256_bytes(games.write_csv().encode())
    dq.run_gate(out / f"{sport}_features.parquet", dq.FEATURES, logger, sport)
    with logger.stage("walk_forward", sport, sha256_bytes(features.write_csv().encode())) as rec:
        preds = walk_forward(with_outcomes(features, games), sport)
        rec.row_count = preds.height
    dq.run_gate(preds.join(features.select("game_uid", "last_input_utc"), on="game_uid"), dq.FREEZE, logger, sport)
    with logger.stage("score", sport) as rec:
        market = historical_market(sport, games)
        preds.join(market, on="game_uid", how="left").write_parquet(out / f"{sport}_predictions.parquet")
        metrics = evaluate(preds, market)
        metrics |= {"run_id": logger.run_id, "code_sha256": code_sha256(), "params": PARAMS}
        (out / f"{sport}_metrics.json").write_text(json.dumps(metrics, indent=2, allow_nan=False))
        rec.row_count = metrics["games_with_market"]
    return metrics


def format_table(m: dict[str, Any]) -> str:
    lines = [f"{m['sport'].upper()}: {m['games']} games out of sample, {m['games_with_market']} with a market price",
             "", "| rung | Brier | log-loss | ECE | BSS vs market | Brier diff (95% CI, clustered) | paper Kelly end |",
             "|---|---|---|---|---|---|---|"]
    for name, r in m["rungs"].items():
        v, k = r["vs_market"], r["shadow_kelly_quarter"]
        low, high = v["ci95_clustered"]
        lines.append(f"| {name} | {r['brier']:.4f} | {r['log_loss']:.4f} | {r['ece']:.4f} | {v['bss']:+.2%} | "
                     f"{v['brier_diff']:+.4f} ({low:+.4f}, {high:+.4f}) | {k['final_bankroll']:.3f}x |")
    mk = m["market"]
    lines.append(f"| market | {mk['brier']:.4f} | {mk['log_loss']:.4f} | {mk['ece']:.4f} | - | - | - |")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the walk-forward backtest")
    parser.add_argument("--sports", nargs="+", default=list(SPORTS), choices=SPORTS)
    args = parser.parse_args()
    logger = RunLogger()
    tables = []
    for sport in args.sports:
        tables.append(format_table(run_backtest(sport, logger)))
        print(tables[-1] + "\n", flush=True)
    (paths.ARTIFACTS / "backtest" / "SUMMARY.md").write_text("\n\n".join(tables) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
