"""Strict point-in-time (PIT) features for the NFL, NBA and CFB.

One pass over a time-ordered event queue holds two kinds of event:

* **snapshot** at ``as_of_utc``: read team state and write the feature row;
* **update** at ``completed_at``: fold a final score into team state.

At equal timestamps snapshots run first, so a row can only see games with
``completed_at < as_of_utc < start_utc``. Leakage is prevented by ordering, not by filters.

``completed_at`` is a conservative upper bound (start plus a generous game length), because the
sources do not publish final-whistle times. Rest features use the published *schedule*, which is
known in advance, so a game still to be played tonight counts toward Friday's rest.

Parameters are conventional values fixed in advance. They were not tuned on the backtest.
"""

from __future__ import annotations

import heapq
import math
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from src import paths
from src.team_xref import ET, TEAMS, Sport, lookup

WINDOWS = (5, 10, 20)
FREEZE_LEAD = timedelta(minutes=10)


@dataclass(frozen=True)
class SportConfig:
    k: float
    home_edge: float
    """Home advantage in Elo points; zero at neutral sites."""
    revert: float
    """Share of the gap to the prior mean removed between seasons."""
    points_per_elo: float
    duration: timedelta
    rest_cap: int
    refit_days: int
    test_seasons: tuple[int, ...]


CONFIG: dict[Sport, SportConfig] = {
    "nba": SportConfig(20.0, 70.0, 0.25, 1 / 28, timedelta(hours=3, minutes=30), 7, 30, (2024, 2025, 2026, 2027)),
    "nfl": SportConfig(20.0, 48.0, 0.33, 1 / 25, timedelta(hours=4, minutes=30), 14, 14, tuple(range(2022, 2027))),
    "cfb": SportConfig(35.0, 60.0, 0.35, 1 / 22, timedelta(hours=5), 21, 14, (2024, 2025, 2026)),
    "ncaam": SportConfig(30.0, 85.0, 0.35, 1 / 25, timedelta(hours=3, minutes=30), 10, 30, (2024, 2025, 2026, 2027)),
}
NCAAM_POSS = (40.0, 130.0)
"""Plausible possessions per team in one game, overtime included. Anything outside is a broken box score."""
DIVISION_PRIOR = {"fbs": 1500.0, "fcs": 1250.0, "ii": 1000.0, "iii": 800.0}

GAME_SCHEMA: dict[str, Any] = {
    "game_uid": pl.String, "sport": pl.String, "season": pl.Int64, "start_utc": pl.Datetime("us", "UTC"),
    "completed_at": pl.Datetime("us", "UTC"), "home_key": pl.String, "away_key": pl.String,
    "neutral": pl.Boolean, "home_score": pl.Float64, "away_score": pl.Float64,
    "home_prior": pl.Float64, "away_prior": pl.Float64,
    "home_eff": pl.Float64, "away_eff": pl.Float64, "eligible": pl.Boolean,
}

FEATURE_COLUMNS: tuple[str, ...] = (
    "elo_diff", "neutral",
    *(f"{m}{w}_diff" for w in WINDOWS for m in ("pd", "off", "def", "adj")),
    "rest_home", "rest_away", "rest_diff",
    "b2b_home", "b2b_away", "three_in_four_home", "three_in_four_away",
    "season_games_home", "season_games_away",
)
_FORBIDDEN = ("market", "odds", "moneyline", "devig", "kalshi", "dk_", "ml_", "spread", "score", "result")


def assert_feature_columns(columns: tuple[str, ...] = FEATURE_COLUMNS) -> None:
    """Refuse any model input that names a market price or an outcome."""
    bad = [c for c in columns if any(token in c.lower() for token in _FORBIDDEN)]
    if bad:
        raise ValueError(f"market or outcome columns may not be model inputs: {bad}")


# --- loaders ---------------------------------------------------------------------------------------


def _parquets(hist: Path, prefix: str) -> list[pl.DataFrame]:
    """Read every season file for a prefix. Missing seasons were saved as tiny 404 bodies; skip those."""
    return [pl.read_parquet(p) for p in sorted(hist.glob(f"{prefix}_20*.parquet")) if p.read_bytes()[:4] == b"PAR1"]


def _utc(column: str) -> pl.Expr:
    """Parse '2026-12-25T17:00Z' and '2026-12-25T17:00:00.000Z' alike."""
    minute = pl.col(column).str.slice(0, 16)
    return minute.str.to_datetime("%Y-%m-%dT%H:%M", time_unit="us").dt.replace_time_zone("UTC")


def _finish(frame: pl.DataFrame, sport: Sport) -> pl.DataFrame:
    dup = frame.height - frame["game_uid"].n_unique()
    if dup:
        raise ValueError(f"{sport}: {dup} duplicated game ids in source files")
    return frame.select(pl.col(c).cast(t) for c, t in GAME_SCHEMA.items()).sort("start_utc", "game_uid")


def _load_nba(hist: Path) -> pl.DataFrame:
    keep = ["game_id", "season", "start_date", "neutral_site", "home_id", "away_id", "home_score", "away_score",
            "status_type_completed", "status_type_name", "time_valid"]
    games = pl.concat([f.select(keep) for f in _parquets(hist, "nba_schedule")], how="vertical_relaxed")
    cols = ["field_goals_attempted", "free_throws_attempted", "offensive_rebounds", "turnovers"]
    box = pl.concat([f.select("game_id", *cols) for f in _parquets(hist, "nba_team_box")], how="vertical_relaxed")
    # Standard possession estimate, averaged over both sides. The feed's ``sc_poss`` column is
    # *second-chance* possessions, not possessions. Truncated box scores fall outside the bounds.
    estimate = pl.col(cols[0]) + 0.44 * pl.col(cols[1]) - pl.col(cols[2]) + pl.col(cols[3])
    poss = (box.group_by("game_id").agg(poss=estimate.mean(), sides=pl.len())
            .filter((pl.col("sides") == 2) & pl.col("poss").is_between(75, 150)))
    ids = {int(t.espn_id): t.key for t in TEAMS["nba"]}
    done = pl.col("status_type_completed")
    out = (
        games.filter(pl.col("home_id").is_in(list(ids)) & pl.col("away_id").is_in(list(ids))
                     & ~pl.col("status_type_name").is_in(["STATUS_POSTPONED", "STATUS_CANCELED"]))
        .join(poss, on="game_id", how="left")
        .with_columns(start_utc=_utc("start_date"))
        .with_columns(
            game_uid=pl.format("nba-{}", "game_id"), sport=pl.lit("nba"),
            completed_at=pl.col("start_utc") + _length("nba", pl.col("time_valid").not_()),
            home_key=pl.col("home_id").replace_strict(ids), away_key=pl.col("away_id").replace_strict(ids),
            neutral=pl.col("neutral_site").fill_null(False),
            # Unplayed games carry a score of 0 in this feed.
            home_score=pl.when(done).then("home_score"), away_score=pl.when(done).then("away_score"),
            home_prior=pl.lit(1500.0), away_prior=pl.lit(1500.0), eligible=pl.lit(True),
        )
        .with_columns(home_eff=100 * pl.col("home_score") / pl.col("poss"),
                      away_eff=100 * pl.col("away_score") / pl.col("poss"))
    )
    return _finish(out, "nba")


def _load_cfb(hist: Path) -> pl.DataFrame:
    keep = ["game_id", "season", "start_date", "start_time_tbd", "neutral_site", "completed", "home_id", "away_id",
            "home_points", "away_points", "home_division", "away_division", "fbs_game"]
    games = pl.concat([f.select(keep) for f in _parquets(hist, "cfb_schedules")], how="vertical_relaxed")
    box = pl.concat([f.select("game_id", "team_id", "totalYards", "rushingAttempts", "completionAttempts")
                     for f in _parquets(hist, "team_box")], how="vertical_relaxed")
    plays = (pl.col("rushingAttempts").cast(pl.Float64, strict=False)
             + pl.col("completionAttempts").str.split("/").list.last().cast(pl.Float64, strict=False))
    ypp = (box.with_columns(plays=plays, yards=pl.col("totalYards").cast(pl.Float64, strict=False))
           .filter(pl.col("plays") >= 20)
           .select("game_id", "team_id", eff=pl.col("yards") / pl.col("plays")).unique(["game_id", "team_id"]))
    prior = {**DIVISION_PRIOR}
    # CFB has no ties: an equal "final" score is a cancelled or unreported game.
    done = pl.col("completed") & pl.col("home_points").is_not_null() & (pl.col("home_points") != pl.col("away_points"))
    out = (
        games.filter(pl.col("home_id").is_not_null() & pl.col("away_id").is_not_null()
                     & (pl.col("home_id") > 0) & (pl.col("away_id") > 0))
        .join(ypp.rename({"team_id": "home_id", "eff": "home_eff"}), on=["game_id", "home_id"], how="left")
        .join(ypp.rename({"team_id": "away_id", "eff": "away_eff"}), on=["game_id", "away_id"], how="left")
        .with_columns(start_utc=_utc("start_date"))
        .with_columns(
            game_uid=pl.format("cfb-{}", "game_id"), sport=pl.lit("cfb"),
            completed_at=pl.col("start_utc") + _length("cfb", pl.col("start_time_tbd").fill_null(False)),
            home_key=pl.col("home_id").cast(pl.String), away_key=pl.col("away_id").cast(pl.String),
            neutral=pl.col("neutral_site").fill_null(False),
            home_score=pl.when(done).then("home_points"), away_score=pl.when(done).then("away_points"),
            home_prior=pl.col("home_division").replace_strict(prior, default=900.0, return_dtype=pl.Float64),
            away_prior=pl.col("away_division").replace_strict(prior, default=900.0, return_dtype=pl.Float64),
            eligible=pl.col("fbs_game").fill_null(False),
        )
    )
    return _finish(out, "cfb")


def ncaam_prior(conference: pl.Expr) -> pl.Expr:
    """Schedule-level prior. A team without a D-I conference is a lower-division opponent."""
    return pl.when(conference.is_null()).then(1000.0).otherwise(1500.0)


def _load_ncaam(hist: Path) -> pl.DataFrame:
    """D-I men's college basketball. Games against lower divisions update ratings but are never scored."""
    keep = ["game_id", "season", "start_date", "neutral_site", "home_id", "away_id", "home_score", "away_score",
            "home_conference_id", "away_conference_id", "status_type_completed", "status_type_name", "time_valid"]
    games = pl.concat([f.select(keep) for f in _parquets(hist, "mbb_schedule")], how="vertical_relaxed")
    done = pl.col("status_type_completed") & (pl.col("home_score") != pl.col("away_score"))
    out = (
        # Negative ids are undecided tournament slots. Forfeits have a bookkeeping score, not a result.
        games.filter((pl.col("home_id") > 0) & (pl.col("away_id") > 0) & ~pl.col("status_type_name").is_in(
            ["STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_FORFEIT"]))
        .with_columns(start_utc=_utc("start_date"))
        .with_columns(
            game_uid=pl.format("ncaam-{}", "game_id"), sport=pl.lit("ncaam"),
            completed_at=pl.col("start_utc") + _length("ncaam", pl.col("time_valid").not_().fill_null(True)),
            home_key=pl.col("home_id").cast(pl.String), away_key=pl.col("away_id").cast(pl.String),
            neutral=pl.col("neutral_site").fill_null(False),
            home_score=pl.when(done).then("home_score"), away_score=pl.when(done).then("away_score"),
            home_prior=ncaam_prior(pl.col("home_conference_id")), away_prior=ncaam_prior(pl.col("away_conference_id")),
            eligible=pl.col("home_conference_id").is_not_null() & pl.col("away_conference_id").is_not_null(),
        )
        # Points, not points per possession: v1 folds this in at the final whistle, before box scores are published.
        .with_columns(home_eff="home_score", away_eff="away_score")
    )
    return _finish(out, "ncaam")


def _load_nfl(csv: Path) -> pl.DataFrame:
    """nflverse ``games.csv``, 2012 onward. Kickoff times are Eastern. Efficiency is points scored."""
    raw = pl.read_csv(csv, infer_schema_length=None)
    raw = raw.filter((pl.col("season") >= 2012) & pl.col("gametime").is_not_null())
    codes = {c: lookup("nfl", "stats", c).key for c in {*raw["home_team"], *raw["away_team"]}}
    start = (pl.concat_str("gameday", pl.lit(" "), "gametime").str.to_datetime("%Y-%m-%d %H:%M", time_unit="us")
             .dt.replace_time_zone("America/New_York").dt.convert_time_zone("UTC"))
    out = raw.with_columns(start_utc=start).with_columns(
        game_uid=pl.format("nfl-{}", pl.coalesce(pl.col("espn").cast(pl.String), "game_id")), sport=pl.lit("nfl"),
        completed_at=pl.col("start_utc") + CONFIG["nfl"].duration,
        home_key=pl.col("home_team").replace_strict(codes), away_key=pl.col("away_team").replace_strict(codes),
        neutral=pl.col("location") == "Neutral",
        home_prior=pl.lit(1500.0), away_prior=pl.lit(1500.0), eligible=pl.lit(True),
        home_eff=pl.col("home_score"), away_eff=pl.col("away_score"),
    )
    return _finish(out, "nfl")


def _length(sport: Sport, time_unknown: pl.Expr) -> pl.Expr:
    """Game-length bound. A placeholder start time could be hours early, so allow it a full extra day."""
    base = CONFIG[sport].duration
    return pl.when(time_unknown).then(pl.lit(base + timedelta(days=1))).otherwise(pl.lit(base))


def load_games(sport: Sport, hist: Path | None = None) -> pl.DataFrame:
    """Normalised games (played and scheduled) for one sport in ``GAME_SCHEMA``."""
    if sport == "nfl":
        return _load_nfl(paths.NFL_GAMES_CSV)
    return {"nba": _load_nba, "cfb": _load_cfb, "ncaam": _load_ncaam}[sport](hist or paths.HIST)


# --- state -----------------------------------------------------------------------------------------


@dataclass(slots=True)
class _Team:
    elo: float
    season: int
    season_games: int = 0
    total_games: int = 0
    last_input: datetime | None = None
    # (margin, off_eff, def_eff, margin above Elo expectation), newest last
    recent: deque[tuple[float, float, float, float]] = field(default_factory=lambda: deque(maxlen=max(WINDOWS)))


def mov_multiplier(sport: Sport, margin: float, winner_elo_edge: float) -> float:
    """Margin-of-victory multiplier, damped when the favourite wins (avoids Elo autocorrelation)."""
    if sport in ("nba", "ncaam"):
        return float((abs(margin) + 3) ** 0.8 / (7.5 + 0.006 * winner_elo_edge))
    return math.log(abs(margin) + 1) * 2.2 / (0.001 * winner_elo_edge + 2.2)


def elo_probability(diff: float) -> float:
    return 1.0 / (1.0 + 10.0 ** (-diff / 400.0))


class PITEngine:
    """Team state for one sport. ``view`` never mutates; only ``update`` does."""

    def __init__(self, sport: Sport) -> None:
        self.sport, self.cfg = sport, CONFIG[sport]
        self.teams: dict[str, _Team] = {}

    def _rated(self, key: str, season: int, prior: float) -> tuple[float, int]:
        """Rating and season game count as seen from ``season``, applying mean reversion lazily."""
        team = self.teams.get(key)
        if team is None:
            return prior, 0
        if season > team.season:
            return team.elo + self.cfg.revert * (prior - team.elo), 0
        return team.elo, team.season_games

    def _edge(self, home: float, away: float, neutral: bool) -> float:
        return home - away + (0.0 if neutral else self.cfg.home_edge)

    def view(self, g: dict[str, Any]) -> dict[str, Any]:
        home, n_home = self._rated(g["home_key"], g["season"], g["home_prior"])
        away, n_away = self._rated(g["away_key"], g["season"], g["away_prior"])
        diff = self._edge(home, away, g["neutral"])
        row: dict[str, Any] = {
            "elo_home": home, "elo_away": away, "elo_diff": diff, "elo_prob": elo_probability(diff),
            "season_games_home": float(n_home), "season_games_away": float(n_away),
        }
        sides = [self.teams.get(g["home_key"]), self.teams.get(g["away_key"])]
        for w in WINDOWS:
            h, a = (self._means(t, w) for t in sides)
            for i, metric in enumerate(("pd", "off", "def", "adj")):
                row[f"{metric}{w}_diff"] = h[i] - a[i]
        row["history_home"], row["history_away"] = (float(t.total_games) if t else 0.0 for t in sides)
        row["last_input_utc"] = max((t.last_input for t in sides if t and t.last_input), default=None)
        return row

    @staticmethod
    def _means(team: _Team | None, window: int) -> tuple[float, float, float, float]:
        if team is None or not team.recent:
            return (math.nan,) * 4
        block = np.array(list(team.recent)[-window:], dtype=float)
        out = []
        for col in block.T:
            ok = col[~np.isnan(col)]
            out.append(math.fsum(ok) / len(ok) if len(ok) else math.nan)
        return out[0], out[1], out[2], out[3]

    def update(self, g: dict[str, Any]) -> None:
        season = g["season"]
        margin = g["home_score"] - g["away_score"]
        rated = [self._rated(g[f"{s}_key"], season, g[f"{s}_prior"]) for s in ("home", "away")]
        ratings, counts = [r for r, _ in rated], [n for _, n in rated]
        edge = self._edge(ratings[0], ratings[1], g["neutral"])
        outcome = 0.5 if margin == 0 else float(margin > 0)
        shift = self.cfg.k * mov_multiplier(self.sport, margin, edge if margin >= 0 else -edge) * (
            outcome - elo_probability(edge))
        surprise = margin - edge * self.cfg.points_per_elo
        eff = [math.nan if g[c] is None else float(g[c]) for c in ("home_eff", "away_eff")]
        for i, side in enumerate(("home", "away")):
            sign = 1.0 if i == 0 else -1.0
            team = self.teams.setdefault(g[f"{side}_key"], _Team(ratings[i], season))
            team.elo, team.season = ratings[i] + sign * shift, max(season, team.season)
            team.season_games, team.total_games = counts[i] + 1, team.total_games + 1
            team.last_input = max(filter(None, (team.last_input, g["completed_at"])))
            team.recent.append((sign * margin, eff[i], eff[1 - i], sign * surprise))


def _rest(games: list[dict[str, Any]], cap: int) -> dict[tuple[str, str], tuple[float, float, float, list[str]]]:
    """(game, team) -> (rest days, back-to-back, third game in four nights, earlier game ids), by ET date."""
    calendar: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
    for g in games:
        for side in ("home_key", "away_key"):
            calendar[g[side]].append((g["start_utc"], g["game_uid"]))
    out: dict[tuple[str, str], tuple[float, float, float, list[str]]] = {}
    for team, slots in calendar.items():
        slots.sort()
        days = [s.astimezone(ET).date() for s, _ in slots]
        for i, (_, uid) in enumerate(slots):
            gap = (days[i] - days[i - 1]).days if i else cap
            in_four = sum((days[i] - d).days <= 3 for d in days[max(0, i - 3):i])
            out[(uid, team)] = (float(min(gap, cap)), float(gap == 1), float(in_four >= 2),
                                [u for _, u in slots[max(0, i - 3):i]])
    return out


def build_features(games: pl.DataFrame, sport: Sport, now_utc: datetime | None = None) -> pl.DataFrame:
    """Build one PIT row per eligible game.

    ``now_utc`` caps every row's ``as_of_utc``, which is how a live freeze is produced: results after
    ``now_utc`` are ignored even if they are present in the input.
    """
    if now_utc is not None and now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware")
    cfg = CONFIG[sport]
    records = games.sort("start_utc", "game_uid").to_dicts()
    rest = _rest(records, cfg.rest_cap)
    finish = {g["game_uid"]: (g["completed_at"], g["home_score"] is not None) for g in records}
    queue: list[tuple[datetime, int, int]] = []
    for i, g in enumerate(records):
        if g["home_score"] is not None and g["away_score"] is not None:
            queue.append((g["completed_at"], 1, i))
        if g["eligible"]:
            as_of = g["start_utc"] - FREEZE_LEAD
            queue.append((as_of if now_utc is None else min(as_of, now_utc.astimezone(UTC)), 0, i))
    heapq.heapify(queue)
    engine, rows = PITEngine(sport), []
    while queue:
        at, kind, i = heapq.heappop(queue)
        g = records[i]
        if kind == 1:
            engine.update(g)
            continue
        row = {k: g[k] for k in ("game_uid", "sport", "season", "start_utc", "home_key", "away_key")}
        row |= {"as_of_utc": at, "neutral": float(g["neutral"]), **engine.view(g)}
        pending = stale = 0
        for side in ("home", "away"):
            days, b2b, dense, earlier = rest[(g["game_uid"], g[f"{side}_key"])]
            row |= {f"rest_{side}": days, f"b2b_{side}": b2b, f"three_in_four_{side}": dense}
            # Uses finish times and whether a result exists, never the score itself.
            for done_at, has_result in (finish[u] for u in earlier):
                pending += done_at >= at  # still to be played or finished as of this row
                stale += done_at < at and not has_result  # should be final, but the source has no score
        row |= {"rest_diff": row["rest_home"] - row["rest_away"], "pending_prior_games": pending,
                "stale_prior_games": stale}
        rows.append(row)
    ts = pl.Datetime("us", "UTC")
    order = ["game_uid", "sport", "season", "start_utc", "as_of_utc", "last_input_utc", "home_key", "away_key",
             "elo_home", "elo_away", "elo_prob", "history_home", "history_away",
             "pending_prior_games", "stale_prior_games", *FEATURE_COLUMNS]
    schema: dict[str, Any] = {c: pl.Float64 for c in order} | {
        "game_uid": pl.String, "sport": pl.String, "season": pl.Int64, "home_key": pl.String, "away_key": pl.String,
        "pending_prior_games": pl.Int64, "stale_prior_games": pl.Int64,
        "start_utc": ts, "as_of_utc": ts, "last_input_utc": ts}
    return pl.DataFrame(rows, schema={c: schema[c] for c in order}, orient="row").sort("start_utc", "game_uid")


def with_outcomes(features: pl.DataFrame, games: pl.DataFrame) -> pl.DataFrame:
    """Attach labels *after* features exist. Ties get a null label and are neither trained on nor scored."""
    labels = games.select("game_uid", "completed_at", home_margin=pl.col("home_score") - pl.col("away_score"))
    return features.join(labels, on="game_uid", how="left", validate="1:1").with_columns(
        home_win=pl.when(pl.col("home_margin") != 0).then((pl.col("home_margin") > 0).cast(pl.Int8)))


assert_feature_columns()
