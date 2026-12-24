"""Point-in-time v2 features: margin-residual Elo, NBA Four Factors, CFB/NFL opponent-adjusted ratings, NFL EPA.

Same guarantee as ``src.features``: one ordered event queue, snapshots before updates at equal times, so a row
at ``as_of_utc`` can only see events strictly before it. There are three kinds of event:

* **snapshot** at ``as_of_utc``: read state, write the row;
* **result** at ``completed_at``: the final score;
* **stats** at ``completed_at + STATS_LAG``: box score or play-by-play, which are published later than scores.

Every constant is conventional and was fixed before the first v2 backtest. None was searched.
"""

from __future__ import annotations

import heapq
import math
from collections import defaultdict, deque
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from src import dq, paths
from src.features import CONFIG, FREEZE_LEAD, _parquets, assert_feature_columns
from src.fetch_nfl_epa import METRICS as EPA_METRICS
from src.fetch_nfl_epa import TEAM_EPA
from src.team_xref import Sport, lookup

STATS_LAG = timedelta(hours=12)
SEASON_DECAY = 0.4
"""Weight kept by last season's games in every moving average once a new season starts."""

# Margin-residual Elo, in points: (learning rate per team, residual clip). The rates match the average step
# the v1 Elo takes for the same surprise.
MRE: dict[Sport, tuple[float, float]] = {"nba": (0.04, 25.0), "nfl": (0.08, 24.0), "cfb": (0.15, 28.0),
                                         "ncaam": (0.07, 28.0)}

FOUR = ("efg", "tov", "orb", "ftr")
NBA_ROLL, NBA_HALFLIFE, NFL_HALFLIFE = 10, 15.0, 8.0
VENUE_SHRINK = 5.0
"""Pseudo-games of a team's overall net rating mixed into its home-only and road-only ratings."""

# Opponent-adjusted ratings. Penalties are noise variance / talent variance for one game.
MARGIN_CLIP = 28.0
SRS_LAMBDA: dict[Sport, float] = {"cfb": 2.5, "nfl": 5.0}
UNIT_LAMBDA: dict[Sport, float] = {"cfb": 4.5, "nfl": 6.0}
SRS_CARRY: dict[Sport, float] = {"cfb": 0.6, "nfl": 0.5}
YPP_PER_POINT = 0.035
"""Prior yards per play, on each side of the ball, for one point of division-level strength (CFB)."""

MRE_COLUMNS = ("mre_diff",)
NCAAM_RATINGS = ("srs_diff", "adj_off_diff", "adj_def_diff", "adj_tempo_diff", "pace", "kp_margin", "conf_srs_diff")
NCAAM_FACTORS = (*(f"{side}_{m}_{h}_diff" for m in FOUR for side in ("off", "def") for h in ("r10", "ew")),
                 "off_tpr_ew_diff", "def_tpr_ew_diff", "net_home_at_home", "net_away_on_road", "net_venue_diff")
EFFICIENCY_COLUMNS: dict[Sport, tuple[str, ...]] = {
    "nba": (*(f"{side}_{m}_{h}_diff" for m in FOUR for side in ("off", "def") for h in ("r10", "ew")),
            "net_home_at_home", "net_away_on_road", "net_venue_diff"),
    "cfb": ("srs_diff", "adj_off_diff", "adj_def_diff", "conf_srs_diff"),
    "nfl": (*(f"{side}_{m}_ew_diff" for m in EPA_METRICS[:4] for side in ("off", "def")),
            "srs_diff", "adj_off_diff", "adj_def_diff"),
    "ncaam": (*NCAAM_RATINGS, *NCAAM_FACTORS),
}


def v2_columns(sport: Sport) -> tuple[str, ...]:
    return (*MRE_COLUMNS, *EFFICIENCY_COLUMNS[sport])


def contract(sport: Sport) -> dq.Contract:
    """Quality gate for a v2 feature table: ordering in time is the check that matters most."""
    return dq.Contract(
        "features_v2", {"game_uid": "VARCHAR", "start_utc": dq.TS, "as_of_utc": dq.TS, "mre_diff": "DOUBLE"},
        non_null=("game_uid", "sport", "start_utc", "as_of_utc", "mre_diff"),
        before=(("as_of_utc", "start_utc"), ("last_input_v2_utc", "as_of_utc")), finite=("mre_diff",),
        ranges=(("mre_diff", -120, 120),))


# --- per-game statistics ---------------------------------------------------------------------------


def four_factors(box: pl.DataFrame) -> pl.DataFrame:
    """Per (game, team): eFG%, TOV%, ORB% and FT rate. Truncated box scores are dropped, as in v1."""
    fga, fta = pl.col("field_goals_attempted"), pl.col("free_throws_attempted")
    orb, tov = pl.col("offensive_rebounds"), pl.col("turnovers")
    poss = (fga + 0.44 * fta - orb + tov).mean().over("game_id")
    opp_drb = pl.col("defensive_rebounds").sum().over("game_id") - pl.col("defensive_rebounds")
    return (box.filter((pl.len().over("game_id") == 2) & poss.is_between(75, 150))
            .select("game_id", "team_id",
                    efg=(pl.col("field_goals_made") + 0.5 * pl.col("three_point_field_goals_made")) / fga,
                    tov=tov / (fga + 0.44 * fta + tov), orb=orb / (orb + opp_drb),
                    ftr=pl.col("free_throws_made") / fga))


def load_stats(sport: Sport, games: pl.DataFrame, hist: Path | None = None,
               epa: pl.DataFrame | None = None) -> pl.DataFrame:
    """One row per game: ``home_<metric>`` and ``away_<metric>`` are each side's *offensive* numbers."""
    if sport == "ncaam":
        from src.features_ncaam import load_box
        return load_box(hist)
    if sport == "cfb":
        return games.select("game_uid", home_ypp="home_eff", away_ypp="away_eff")
    if sport == "nba":
        cols = ["game_id", "team_id", "team_home_away", "field_goals_attempted", "field_goals_made",
                "three_point_field_goals_made", "free_throws_attempted", "free_throws_made", "offensive_rebounds",
                "defensive_rebounds", "turnovers"]
        box = pl.concat([f.select(cols) for f in _parquets(hist or paths.HIST, "nba_team_box")], how="vertical_relaxed")
        sides = box.select("game_id", "team_id", side="team_home_away")
        long = four_factors(box).join(sides, on=["game_id", "team_id"]).with_columns(
            game_uid=pl.format("nba-{}", "game_id"))
        names: tuple[str, ...] = FOUR
    else:
        raw = pl.read_csv(paths.NFL_GAMES_CSV, infer_schema_length=None)
        ids = raw.select("game_id", "home_team", "away_team", game_uid=pl.format(
            "nfl-{}", pl.coalesce(pl.col("espn").cast(pl.String), "game_id")))
        table = pl.read_parquet(TEAM_EPA) if epa is None else epa
        codes = {c: lookup("nfl", "stats", c).key for c in {*raw["home_team"], *raw["away_team"], *table["posteam"]}}
        key = pl.col("posteam").replace_strict(codes)
        long = table.join(ids, on="game_id").with_columns(
            side=pl.when(key == pl.col("home_team").replace_strict(codes)).then(pl.lit("home"))
            .when(key == pl.col("away_team").replace_strict(codes)).then(pl.lit("away")))
        if long["side"].null_count():
            raise ValueError("play-by-play team does not match the schedule")
        names = EPA_METRICS
    halves = [long.filter(pl.col("side") == s).select("game_uid", *(pl.col(m).alias(f"{s}_{m}") for m in names))
              for s in ("home", "away")]
    return halves[0].join(halves[1], on="game_uid", how="full", coalesce=True, validate="1:1").sort("game_uid")


def load_conferences(sport: Sport, hist: Path | None = None) -> dict[tuple[int, str], str]:
    """(season, team) -> conference, read from the published schedule. Known before the season starts."""
    if sport not in ("cfb", "ncaam"):
        return {}
    prefix, column = ("cfb_schedules", "conference") if sport == "cfb" else ("mbb_schedule", "conference_id")
    out: dict[tuple[int, str], str] = {}
    for frame in _parquets(hist or paths.HIST, prefix):
        for s in ("home", "away"):
            for season, team, conf in frame.select("season", f"{s}_id", f"{s}_{column}").iter_rows():
                if team and conf:
                    out.setdefault((season, str(team)), str(conf))
    return out


# --- opponent-adjusted ratings ---------------------------------------------------------------------


def solve_margin(home: np.ndarray, away: np.ndarray, y: np.ndarray, prior: np.ndarray, lam: float) -> np.ndarray:
    """Ridge ratings r minimising sum (y - r_home + r_away)^2 + lam * |r - prior|^2."""
    a, b = lam * np.eye(len(prior)), lam * prior
    np.add.at(a, (home, home), 1.0)
    np.add.at(a, (away, away), 1.0)
    np.add.at(a, (home, away), -1.0)
    np.add.at(a, (away, home), -1.0)
    np.add.at(b, home, y)
    np.add.at(b, away, -y)
    return np.asarray(np.linalg.solve(a, b))


def solve_units(off: np.ndarray, dfn: np.ndarray, y: np.ndarray, prior: np.ndarray, lam: float) -> np.ndarray:
    """Ridge offence and defence (stacked) minimising sum (y - o_off - d_dfn)^2 + lam * |x - prior|^2."""
    n = len(prior) // 2
    a, b, d = lam * np.eye(2 * n), lam * prior, dfn + n
    np.add.at(a, (off, off), 1.0)
    np.add.at(a, (d, d), 1.0)
    np.add.at(a, (off, d), 1.0)
    np.add.at(a, (d, off), 1.0)
    np.add.at(b, off, y)
    np.add.at(b, d, y)
    return np.asarray(np.linalg.solve(a, b))


class Ratings:
    """Within-season ridge ratings with last season's ratings, damped to the conference mean, as the prior.

    Results are cached on the number of games consumed, so each answer depends only on games already added.
    """

    def __init__(self, sport: Sport, conferences: dict[tuple[int, str], str]) -> None:
        self.sport, self.conf = sport, conferences
        self.level: dict[tuple[int, str], float] = {}  # division strength in points, from the schedule
        self.members: dict[tuple[int, str], list[str]] = defaultdict(list)
        for (season, team), name in sorted(conferences.items()):
            self.members[(season, name)].append(team)
        self.margins: dict[int, list[tuple[str, str, float]]] = defaultdict(list)
        self.units: dict[int, list[tuple[str, str, float]]] = defaultdict(list)
        self._cache: dict[tuple[str, int], tuple[int, dict[str, Any]]] = {}

    def add_margin(self, season: int, home: str, away: str, margin: float, neutral: bool) -> None:
        cfg = CONFIG[self.sport]
        edge = 0.0 if neutral else cfg.home_edge * cfg.points_per_elo
        self.margins[season].append((home, away, max(-MARGIN_CLIP, min(MARGIN_CLIP, margin)) - edge))

    def add_unit(self, season: int, offence: str, defence: str, value: float) -> None:
        if not math.isnan(value):
            self.units[season].append((offence, defence, value))

    def _solved(self, kind: str, season: int) -> dict[str, Any]:
        book = self.margins if kind == "srs" else self.units
        seen = sum(len(v) for s, v in book.items() if s <= season)
        hit = self._cache.get((kind, season))
        if hit and hit[0] == seen:
            return hit[1]
        out: dict[str, Any] = {}
        if rows := book.get(season):
            teams = sorted({t for r in rows for t in r[:2]})
            index = {t: i for i, t in enumerate(teams)}
            one, two = np.array([index[r[0]] for r in rows]), np.array([index[r[1]] for r in rows])
            y = np.array([r[2] for r in rows])
            if kind == "srs":
                prior = np.array([self._prior_margin(season, t) for t in teams])
                out = dict(zip(teams, solve_margin(one, two, y, prior, SRS_LAMBDA[self.sport]).tolist(), strict=True))
            else:
                recent = [r[2] for s in (season - 1, season) for r in book.get(s, [])]
                pairs = [self._prior_units(season, t) for t in teams]
                prior = np.array([p[0] for p in pairs] + [p[1] for p in pairs])
                sol = solve_units(one, two, y - math.fsum(recent) / len(recent), prior, UNIT_LAMBDA[self.sport])
                out = {t: (float(sol[i]), float(sol[i + len(teams)])) for t, i in index.items()}
        self._cache[(kind, season)] = (seen, out)
        return out

    def _prior_margin(self, season: int, team: str) -> float:
        last = self._solved("srs", season - 1)
        base = self.level.get((season, team), 0.0)
        peers = [last[t] for t in self.members.get((season, self.conf.get((season, team), "")), []) if t in last]
        if peers:
            base = math.fsum(peers) / len(peers)
        carry = SRS_CARRY[self.sport]
        return carry * last[team] + (1 - carry) * base if team in last else base

    def _prior_units(self, season: int, team: str) -> tuple[float, float]:
        last = self._solved("units", season - 1).get(team)
        shift = YPP_PER_POINT * self.level.get((season, team), 0.0)
        carry = SRS_CARRY[self.sport]
        if last is None:
            return shift, -shift
        return carry * last[0] + (1 - carry) * shift, carry * last[1] - (1 - carry) * shift

    def margin(self, season: int, team: str) -> float:
        found = self._solved("srs", season).get(team)
        return self._prior_margin(season, team) if found is None else float(found)

    def unit(self, season: int, team: str) -> tuple[float, float]:
        found = self._solved("units", season).get(team)
        return self._prior_units(season, team) if found is None else found

    def conference(self, season: int, team: str) -> float:
        peers = self.members.get((season, self.conf.get((season, team), "")), [team])
        return math.fsum(self.margin(season, t) for t in peers) / len(peers)


# --- moving averages -------------------------------------------------------------------------------


class Average:
    """Exponentially weighted mean plus a plain rolling window, with extra decay at each new season."""

    __slots__ = ("den", "num", "recent", "season", "step")

    def __init__(self, halflife: float, window: int = NBA_ROLL) -> None:
        self.step, self.num, self.den, self.season = 0.5 ** (1 / halflife), 0.0, 0.0, 0
        self.recent: deque[float] = deque(maxlen=window)

    def add(self, value: float, season: int) -> None:
        if math.isnan(value):
            return
        keep = self.step * (SEASON_DECAY if self.season and season > self.season else 1.0)
        self.num, self.den, self.season = self.num * keep + value, self.den * keep + 1.0, max(season, self.season)
        self.recent.append(value)

    @property
    def ew(self) -> float:
        return self.num / self.den if self.den else math.nan

    @property
    def r10(self) -> float:
        return math.fsum(self.recent) / len(self.recent) if self.recent else math.nan


# --- engine ----------------------------------------------------------------------------------------


class V2Engine:
    """All v2 state for one sport. ``view`` reads; ``result`` and ``stats`` write."""

    def __init__(self, sport: Sport, conferences: dict[tuple[int, str], str]) -> None:
        self.sport, self.cfg = sport, CONFIG[sport]
        self.elo: dict[str, tuple[float, int]] = {}
        self.ratings = Ratings(sport, conferences)
        self.halflife = NBA_HALFLIFE if sport in ("nba", "ncaam") else NFL_HALFLIFE
        self.avg: dict[tuple[str, str], Average] = {}

    def _points(self, g: dict[str, Any], side: str) -> float:
        """Margin-residual rating as seen from this game's season, reverted lazily to the prior."""
        prior = (g[f"{side}_prior"] - 1500.0) * self.cfg.points_per_elo
        rating, season = self.elo.get(g[f"{side}_key"], (prior, g["season"]))
        return rating + self.cfg.revert * (prior - rating) if g["season"] > season else rating

    def expected(self, g: dict[str, Any]) -> float:
        edge = 0.0 if g["neutral"] else self.cfg.home_edge * self.cfg.points_per_elo
        return self._points(g, "home") - self._points(g, "away") + edge

    def result(self, g: dict[str, Any]) -> None:
        rate, cap = MRE[self.sport]
        margin = g["home_score"] - g["away_score"]
        step = rate * max(-cap, min(cap, margin - self.expected(g)))
        new = {s: self._points(g, s) + sign * step for s, sign in (("home", 1.0), ("away", -1.0))}
        for s, value in new.items():
            season = max(g["season"], self.elo.get(g[f"{s}_key"], (0.0, 0))[1])
            self.elo[g[f"{s}_key"]] = (value, season)
        if self.sport not in ("nba", "ncaam"):
            self.ratings.add_margin(g["season"], g["home_key"], g["away_key"], margin, g["neutral"])

    def _average(self, team: str, name: str) -> Average:
        return self.avg.setdefault((team, name), Average(self.halflife))

    def stats(self, g: dict[str, Any], s: dict[str, float]) -> None:
        home, away, season = g["home_key"], g["away_key"], g["season"]
        if self.sport != "nba":
            name = "ypp" if self.sport == "cfb" else "epa_all"
            self.ratings.add_unit(season, home, away, s[f"home_{name}"])
            self.ratings.add_unit(season, away, home, s[f"away_{name}"])
        if self.sport == "cfb":
            return
        for m in FOUR if self.sport == "nba" else EPA_METRICS[:4]:
            for team, own, other in ((home, "home", "away"), (away, "away", "home")):
                self._average(team, f"off_{m}").add(s[f"{own}_{m}"], season)
                self._average(team, f"def_{m}").add(s[f"{other}_{m}"], season)
        if self.sport == "nba" and g["home_eff"] is not None and g["away_eff"] is not None:
            net = g["home_eff"] - g["away_eff"]
            for team, value, venue in ((home, net, "net_home"), (away, -net, "net_road")):
                self._average(team, "net").add(value, season)
                if not g["neutral"]:
                    self._average(team, venue).add(value, season)

    def _venue(self, team: str, name: str) -> float:
        split, overall = self.avg.get((team, name)), self.avg.get((team, "net"))
        if overall is None:
            return math.nan
        num, den = (split.num, split.den) if split else (0.0, 0.0)
        return (num + VENUE_SHRINK * overall.ew) / (den + VENUE_SHRINK)

    def view(self, g: dict[str, Any]) -> dict[str, float]:
        home, away, season = g["home_key"], g["away_key"], g["season"]
        row = {"mre_diff": self.expected(g)}
        if self.sport != "nba":
            row["srs_diff"] = self.ratings.margin(season, home) - self.ratings.margin(season, away)
            h, a = self.ratings.unit(season, home), self.ratings.unit(season, away)
            row |= {"adj_off_diff": h[0] - a[0], "adj_def_diff": h[1] - a[1]}
        if self.sport == "cfb":
            row["conf_srs_diff"] = self.ratings.conference(season, home) - self.ratings.conference(season, away)
            return row
        empty = Average(1.0)
        for m in FOUR if self.sport == "nba" else EPA_METRICS[:4]:
            for unit in ("off", "def"):
                x, y = (self.avg.get((t, f"{unit}_{m}"), empty) for t in (home, away))
                row[f"{unit}_{m}_ew_diff"] = x.ew - y.ew
                if self.sport == "nba":
                    row[f"{unit}_{m}_r10_diff"] = x.r10 - y.r10
        if self.sport == "nba":
            at_home, on_road = self._venue(home, "net_home"), self._venue(away, "net_road")
            row |= {"net_home_at_home": at_home, "net_away_on_road": on_road, "net_venue_diff": at_home - on_road}
        return row


def _by_uid(stats: pl.DataFrame) -> Iterable[tuple[str, dict[str, float]]]:
    for r in stats.iter_rows(named=True):
        yield r.pop("game_uid"), {k: math.nan if v is None else float(v) for k, v in r.items()}


def _engine(sport: Sport, conferences: dict[tuple[int, str], str]) -> V2Engine:
    if sport == "ncaam":
        from src.features_ncaam import NcaamEngine
        return NcaamEngine(conferences)
    return V2Engine(sport, conferences)


def build_v2(games: pl.DataFrame, stats: pl.DataFrame, sport: Sport,
             conferences: dict[tuple[int, str], str] | None = None, now_utc: datetime | None = None) -> pl.DataFrame:
    """One row of v2 features per eligible game. ``now_utc`` caps ``as_of_utc``, as in ``build_features``."""
    if now_utc is not None and now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware")
    records = games.sort("start_utc", "game_uid").to_dicts()
    boxes = dict(_by_uid(stats))
    engine = _engine(sport, conferences or {})
    queue: list[tuple[datetime, int, int]] = []
    for i, g in enumerate(records):
        for s in ("home", "away"):  # division level comes from the schedule, not from results
            engine.ratings.level.setdefault((g["season"], g[f"{s}_key"]),
                                            (g[f"{s}_prior"] - 1500.0) * engine.cfg.points_per_elo)
        if g["home_score"] is not None and g["away_score"] is not None:
            queue.append((g["completed_at"], 1, i))
            if g["game_uid"] in boxes:
                queue.append((g["completed_at"] + STATS_LAG, 2, i))
        if g["eligible"]:
            as_of = g["start_utc"] - FREEZE_LEAD
            queue.append((as_of if now_utc is None else min(as_of, now_utc.astimezone(UTC)), 0, i))
    heapq.heapify(queue)
    rows: list[dict[str, Any]] = []
    last: datetime | None = None
    while queue:
        at, kind, i = heapq.heappop(queue)
        g = records[i]
        if kind == 1:
            engine.result(g)
        elif kind == 2:
            engine.stats(g, boxes[g["game_uid"]])
        else:
            rows.append({k: g[k] for k in ("game_uid", "sport", "season", "start_utc")}
                        | {"as_of_utc": at, "last_input_v2_utc": last} | engine.view(g))
        last = at if kind else last
    ts = pl.Datetime("us", "UTC")
    schema: dict[str, Any] = {"game_uid": pl.String, "sport": pl.String, "season": pl.Int64, "start_utc": ts,
                              "as_of_utc": ts, "last_input_v2_utc": ts, **{c: pl.Float64 for c in v2_columns(sport)}}
    return pl.DataFrame(rows, schema=schema, orient="row").sort("start_utc", "game_uid")


for _sport in CONFIG:
    assert_feature_columns(v2_columns(_sport))
