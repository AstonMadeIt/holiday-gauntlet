"""Margin-regression rungs and the ablation arms, on exactly the v1 walk-forward blocks.

Each arm is (feature columns, target, Elo column). Everything else is held equal: the same training rows, refit
dates, four time-ordered folds, blend rule and random seed as ``src.ladder``.

Regression settings are the v1 classification settings carried over, not new choices. A log-loss Hessian is at
most 1/4 per game and a squared-error Hessian is 1, so L2 penalties and minimum child weight are multiplied by 4
to give the same shrinkage per game.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal

import numpy as np
import polars as pl
from catboost import CatBoostRegressor
from scipy.special import expit
from scipy.stats import norm
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.model_selection import TimeSeriesSplit
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from xgboost import XGBRegressor

from src import ladder
from src.features import CONFIG, FEATURE_COLUMNS, assert_feature_columns
from src.features_v2 import EFFICIENCY_COLUMNS, MRE_COLUMNS, NCAAM_FACTORS, NCAAM_RATINGS, v2_columns
from src.ladder import Array, Calibrator, _clip, brier, trainable
from src.team_xref import Sport

LEARNERS = ("ridge", "catboost", "xgboost")
HESSIAN_RATIO = 4.0
WINSOR: dict[Sport, float] = {"nba": 30.0, "nfl": 28.0, "cfb": 35.0, "ncaam": 35.0}
"""Training margins are clipped to this many points. Test margins are never clipped or read."""


def margin_params() -> dict[str, dict[str, Any]]:
    cat, xgb = dict(ladder.PARAMS["catboost"]), dict(ladder.PARAMS["xgboost"])
    cat |= {"l2_leaf_reg": cat["l2_leaf_reg"] * HESSIAN_RATIO, "loss_function": "RMSE"}
    xgb |= {k: xgb[k] * HESSIAN_RATIO for k in ("min_child_weight", "reg_lambda")}
    return {"ridge": {"alpha": ladder.PARAMS["ridge"]["alpha"] * HESSIAN_RATIO}, "catboost": cat, "xgboost": xgb}


@dataclass(frozen=True)
class Arm:
    name: str
    columns: tuple[str, ...]
    target: Literal["win", "margin"]
    elo: Literal["elo_prob", "mre_diff"]

    @property
    def rungs(self) -> tuple[str, ...]:
        tail = "_margin" if self.target == "margin" else ""
        extra = ("ensemble_normal",) if self.target == "margin" else ()
        return ("elo_mr" if self.elo == "mre_diff" else "elo", *(f"{m}{tail}" for m in LEARNERS), "ensemble", *extra)


def arms(sport: Sport) -> tuple[Arm, ...]:
    v1 = FEATURE_COLUMNS
    if sport == "ncaam":
        return (
            Arm("v2a_margin_only", v1, "margin", "elo_prob"),
            Arm("v2b_full", (*v1, *v2_columns(sport)), "margin", "mre_diff"),
            Arm("d1_v2feat_binary", (*v1, *v2_columns(sport)), "win", "mre_diff"),
            Arm("d2_margin_plus_ratings", (*v1, *NCAAM_RATINGS), "margin", "elo_prob"),
            Arm("d3_margin_plus_factors", (*v1, *NCAAM_FACTORS), "margin", "elo_prob"),
        )
    return (
        Arm("v2a_margin_only", v1, "margin", "elo_prob"),
        Arm("v2b_full", (*v1, *v2_columns(sport)), "margin", "mre_diff"),
        # Diagnostics that attribute the change in v2b to its parts.
        Arm("d1_v2feat_binary", (*v1, *v2_columns(sport)), "win", "mre_diff"),
        Arm("d2_margin_plus_mre", (*v1, *MRE_COLUMNS), "margin", "mre_diff"),
        Arm("d3_margin_plus_eff", (*v1, *EFFICIENCY_COLUMNS[sport]), "margin", "elo_prob"),
    )


class MarginLink:
    """Predicted margin to win probability: logistic in the margin (primary) or Normal CDF (sensitivity).

    Both are fitted on margins the model did not train on.
    """

    def __init__(self, mu: Array, y: Array, margin: Array) -> None:
        model = LogisticRegression(alpha=1e-6, max_iter=1000).fit(np.asarray(mu).reshape(-1, 1), y)
        self.slope, self.intercept = float(model.coef_[0, 0]), float(model.intercept_[0])
        self.sigma = float(np.sqrt(np.mean((np.asarray(margin) - mu) ** 2)))

    def __call__(self, mu: Array) -> Array:
        return _clip(expit(self.slope * np.asarray(mu) + self.intercept))

    def normal(self, mu: Array) -> Array:
        return _clip(norm.cdf(np.asarray(mu) / self.sigma))


def _learner(name: str, target: str) -> Any:
    if target == "win":
        return ladder._new_model(name)
    params = margin_params()[name]
    if name == "ridge":
        return make_pipeline(SimpleImputer(strategy="constant", fill_value=0.0, keep_empty_features=True),
                             StandardScaler(), Ridge(**params))
    return CatBoostRegressor(**params) if name == "catboost" else XGBRegressor(**params)


def _raw(model: Any, x: Array, target: str) -> Array:
    out = model.predict_proba(x)[:, 1] if target == "win" else model.predict(x)
    return np.asarray(out, dtype=float)


def _x(frame: pl.DataFrame, arm: Arm) -> Array:
    assert_feature_columns(arm.columns)
    return frame.select(arm.columns).to_numpy().astype(float)


def fit_predict(train: pl.DataFrame, block: pl.DataFrame, sport: Sport, arm: Arm) -> dict[str, Array]:
    """Fit one arm on finished games and predict a block. ``block`` contributes features only."""
    train = trainable(train)
    x, x_new = _x(train, arm), _x(block, arm)
    y, margin = train["home_win"].to_numpy().astype(float), train["home_margin"].to_numpy().astype(float)
    target = y if arm.target == "win" else np.clip(margin, -WINSOR[sport], WINSOR[sport])
    folds = list(TimeSeriesSplit(n_splits=4).split(x))
    held = np.concatenate([v for _, v in folds])
    truth = y[held]
    elo_name, *names = arm.rungs[:4]
    out: dict[str, Array] = {}
    score: dict[str, float] = {}
    normal: dict[str, Array] = {}

    rating, rating_new = train[arm.elo].to_numpy(), block[arm.elo].to_numpy()
    if arm.elo == "elo_prob":
        out[elo_name], score[elo_name] = _clip(rating_new), brier(rating[held], truth)
    else:  # the rating is itself a point-in-time prediction, so every training row is out of sample
        link = MarginLink(rating, y, margin)
        out[elo_name], score[elo_name] = link(rating_new), brier(link(rating[held]), truth)
    for learner, name in zip(LEARNERS, names, strict=True):
        oof = np.concatenate([_raw(_learner(learner, arm.target).fit(x[a], target[a]), x[b], arm.target)
                              for a, b in folds])
        new = _raw(_learner(learner, arm.target).fit(x, target), x_new, arm.target)
        if arm.target == "margin":
            link = MarginLink(oof, truth, margin[held])
            out[name], score[name], normal[name] = link(new), brier(link(oof), truth), link.normal(new)
        elif learner == "ridge":  # v1 leaves the logistic rung uncalibrated
            out[name], score[name] = _clip(new), brier(oof, truth)
        else:
            cal = Calibrator().fit(oof, truth)
            out[name], score[name] = cal(new), brier(cal(oof), truth)
    total = sum(1.0 / s for s in score.values())
    weight = {n: 1.0 / s / total for n, s in score.items()}
    out["ensemble"] = _clip(np.sum([weight[n] * out[n] for n in weight], axis=0))
    if arm.target == "margin":
        out["ensemble_normal"] = _clip(np.sum([weight[n] * normal.get(n, out[n]) for n in weight], axis=0))
    return out


def blocks(table: pl.DataFrame, sport: Sport) -> list[tuple[pl.DataFrame, pl.DataFrame]]:
    """The v1 walk-forward schedule as (train, test) pairs. Must stay in step with ``ladder.walk_forward``."""
    cfg = CONFIG[sport]
    test = table.filter(pl.col("season").is_in(cfg.test_seasons) & pl.col("home_win").is_not_null()).sort("start_utc")
    out = []
    while test.height:
        opens = test["as_of_utc"].min()
        block = test.filter(pl.col("start_utc") < opens + timedelta(days=cfg.refit_days))  # type: ignore[operator]
        test = test.filter(~pl.col("game_uid").is_in(block["game_uid"].to_list()))
        train = table.filter(pl.col("completed_at") < opens)
        if not (train["completed_at"].max() < block["as_of_utc"].min()):  # type: ignore[operator]
            raise AssertionError("walk-forward leakage: training overlaps the test block")
        out.append((train, block.with_columns(block_open=pl.lit(opens))))
    return out


def walk_forward_arms(table: pl.DataFrame, sport: Sport, chosen: tuple[Arm, ...] | None = None) -> pl.DataFrame:
    """Out-of-sample probabilities for every arm, one column ``<arm>__<rung>`` each."""
    frames = []
    for train, block in blocks(table, sport):
        cols = [pl.Series(f"{arm.name}__{rung}", p) for arm in (chosen or arms(sport))
                for rung, p in fit_predict(train, block, sport, arm).items()]
        frames.append(block.select("game_uid", "sport", "season", "start_utc", "as_of_utc", "completed_at",
                                   "block_open", "home_win").with_columns(cols))
    return pl.concat(frames).sort("start_utc", "game_uid")
