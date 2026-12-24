"""Point-in-time features for D-I men's basketball: KenPom-style ratings, SRS, tempo and Four Factors.

Runs inside ``features_v2.build_v2``, so it inherits the same guarantee: one ordered event queue, snapshots before
updates at equal times, results visible at the estimated finish and box scores 12 hours after it.

Ratings are ridge regressions with last season's ratings, damped to the conference mean, as the prior:

* SRS: margin = r_home - r_away + home edge;
* efficiency: points per 100 possessions = league mean + offence + opponent's defence +/- half the home edge;
* tempo: possessions per 40 minutes = league mean + tempo_home + tempo_away.

They are solved by recursive least squares, one game at a time. That gives the batch ridge solution exactly (up to
rounding) after every game, without refitting hundreds of teams thousands of times.

Every constant is conventional and was fixed before the first NCAAM backtest. None was searched.
"""

from __future__ import annotations

import math
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from src import paths
from src.features import NCAAM_POSS, _parquets
from src.features_v2 import FOUR, V2Engine

OTHER = "~non-d1"
"""All lower-division opponents share one node: most appear once or twice a season, so they cannot be rated alone."""
FACTORS = (*FOUR, "tpr")
CARRY = 0.6
MARGIN_CLIP = 28.0
TEMPO0, EFFICIENCY0 = 69.0, 102.0
"""Starting league means, used only until the first season's games arrive."""
# Penalties are noise variance over the talent variance left after the prior, for one game.
LAMBDA = {"srs": 2.5, "units": 6.0, "tempo": 5.0}
MEAN_LAMBDA = 50.0


def box_table(box: pl.DataFrame, periods: pl.DataFrame) -> pl.DataFrame:
    """Per (game, team): Four Factors, 3PA rate, points per 100 possessions, and possessions per 40 minutes."""
    fga, fta = pl.col("field_goals_attempted"), pl.col("free_throws_attempted")
    orb, tov, tpa = pl.col("offensive_rebounds"), pl.col("turnovers"), pl.col("three_point_field_goals_attempted")
    opp_drb = pl.col("defensive_rebounds").sum().over("game_id") - pl.col("defensive_rebounds")
    minutes = 40.0 + 5.0 * (pl.col("status_period").fill_null(2.0) - 2.0).clip(0.0, 8.0)
    return (box.join(periods, on="game_id", how="left")
            .with_columns(poss=(fga + 0.475 * fta - orb + tov).mean().over("game_id"))
            .filter((pl.len().over("game_id") == 2) & pl.col("poss").is_between(*NCAAM_POSS)
                    & (fga.min().over("game_id") > 0))
            .select("game_id", side="team_home_away",
                    efg=(pl.col("field_goals_made") + 0.5 * pl.col("three_point_field_goals_made")) / fga,
                    tov=tov / (fga + 0.475 * fta + tov), orb=orb / (orb + opp_drb),
                    ftr=pl.col("free_throws_made") / fga, tpr=tpa / fga,
                    eff=100.0 * pl.col("team_score") / pl.col("poss"), tempo=pl.col("poss") * 40.0 / minutes))


def load_box(hist: Path | None = None) -> pl.DataFrame:
    """One row per game: ``home_<metric>`` and ``away_<metric>`` are each side's offensive numbers."""
    root = hist or paths.HIST
    cols = ["game_id", "team_home_away", "team_score", "field_goals_attempted", "field_goals_made",
            "three_point_field_goals_made", "three_point_field_goals_attempted", "free_throws_attempted",
            "free_throws_made", "offensive_rebounds", "defensive_rebounds", "turnovers"]
    box = pl.concat([f.select(cols) for f in _parquets(root, "mbb_team_box")], how="vertical_relaxed")
    periods = pl.concat([f.select("game_id", "status_period") for f in _parquets(root, "mbb_schedule")],
                        how="vertical_relaxed")
    long = box_table(box, periods).with_columns(game_uid=pl.format("ncaam-{}", "game_id"))
    names = (*FACTORS, "eff", "tempo")
    home, away = (long.filter(pl.col("side") == s).select("game_uid", *(pl.col(m).alias(f"{s}_{m}") for m in names))
                  for s in ("home", "away"))
    return home.join(away, on="game_uid", validate="1:1").fill_nan(None).sort("game_uid")


class Recursive:
    """Ridge regression updated one observation at a time: the posterior mean under a Gaussian prior."""

    def __init__(self, prior: np.ndarray, penalty: np.ndarray) -> None:
        self.x = np.array(prior, dtype=float)
        self.p = np.diag(1.0 / np.asarray(penalty, dtype=float))

    def add(self, index: tuple[int, ...], sign: tuple[float, ...], y: float) -> None:
        v = np.zeros_like(self.x)
        fitted = 0.0
        for i, s in zip(index, sign, strict=True):
            v += s * self.p[i]
            fitted += s * self.x[i]
        denom = 1.0 + math.fsum(s * v[i] for i, s in zip(index, sign, strict=True))
        self.x += v * ((y - fitted) / denom)
        self.p -= np.multiply.outer(v / denom, v)


class SeasonRatings:
    """One season's ratings. ``last`` is the previous season's object, read once to build the prior."""

    srs: Recursive
    units: Recursive
    tempo: Recursive

    def __init__(self, conf: dict[str, str], last: SeasonRatings | None, level: float) -> None:
        self.conf = conf
        self.teams = [*sorted(conf), OTHER]
        self.index = {t: i for i, t in enumerate(self.teams)}
        self.members: dict[str, list[int]] = defaultdict(list)
        for t, c in sorted(conf.items()):
            self.members[c].append(self.index[t])
        n = len(self.teams)
        per100 = level * 100.0 / TEMPO0 / 2.0
        srs = self._prior(last, lambda r, i: float(r.srs.x[i]), level)
        off = self._prior(last, lambda r, i: float(r.units.x[i]), per100)
        dfn = self._prior(last, lambda r, i: float(r.units.x[i + len(r.teams)]), -per100)
        tempo = self._prior(last, lambda r, i: float(r.tempo.x[i]), 0.0)
        mean_eff = float(last.units.x[-1]) if last else EFFICIENCY0
        mean_tempo = float(last.tempo.x[-1]) if last else TEMPO0
        self.srs = Recursive(srs, np.full(n, LAMBDA["srs"]))
        self.units = Recursive(np.array([*off, *dfn, mean_eff]), np.array([LAMBDA["units"]] * (2 * n) + [MEAN_LAMBDA]))
        self.tempo = Recursive(np.array([*tempo, mean_tempo]), np.array([LAMBDA["tempo"]] * n + [MEAN_LAMBDA]))

    def _prior(self, last: SeasonRatings | None, read: Any, other: float) -> np.ndarray:
        """Last season's rating shrunk to the mean of this season's conference peers. New teams get the peer mean."""
        out = np.zeros(len(self.teams))
        out[-1] = other if last is None else read(last, len(last.teams) - 1)
        if last is None:
            return out
        old = {t: read(last, last.index[t]) for t in self.conf if t in last.index}
        for idx in self.members.values():
            peers = [old[self.teams[i]] for i in idx if self.teams[i] in old]
            base = math.fsum(peers) / len(peers) if peers else 0.0
            for i in idx:
                t = self.teams[i]
                out[i] = CARRY * old[t] + (1 - CARRY) * base if t in old else base
        return out

    def at(self, team: str) -> int:
        return self.index.get(team, len(self.teams) - 1)

    def conference(self, team: str) -> float:
        """Mean SRS of a team's conference, including the team."""
        idx = self.members.get(self.conf.get(team, ""), [self.at(team)])
        return float(self.srs.x[idx].mean())


class NcaamEngine(V2Engine):
    """All NCAAM v2 state. ``view`` reads; ``result`` (final score) and ``stats`` (box score) write."""

    def __init__(self, conferences: dict[tuple[int, str], str]) -> None:
        super().__init__("ncaam", conferences)
        self.by_season: dict[int, dict[str, str]] = defaultdict(dict)
        for (season, team), name in conferences.items():
            self.by_season[season][team] = name
        self.seasons: dict[int, SeasonRatings] = {}
        self.edge = self.cfg.home_edge * self.cfg.points_per_elo
        self.level = -500.0 * self.cfg.points_per_elo

    def season(self, season: int) -> SeasonRatings:
        """Created at the season's first event, when every game of the season before has been played."""
        if season not in self.seasons:
            last = self.seasons.get(season - 1)
            self.seasons[season] = SeasonRatings(self.by_season.get(season, {}), last, self.level)
        return self.seasons[season]

    def result(self, g: dict[str, Any]) -> None:
        super().result(g)
        r = self.season(g["season"])
        h, a = r.at(g["home_key"]), r.at(g["away_key"])
        if h != a:
            margin = max(-MARGIN_CLIP, min(MARGIN_CLIP, g["home_score"] - g["away_score"]))
            r.srs.add((h, a), (1.0, -1.0), margin - (0.0 if g["neutral"] else self.edge))

    def stats(self, g: dict[str, Any], s: dict[str, float]) -> None:
        home, away, season = g["home_key"], g["away_key"], g["season"]
        r = self.season(season)
        h, a, n = r.at(home), r.at(away), len(r.teams)
        value = {k: math.nan if v is None else float(v) for k, v in s.items() if k != "game_uid"}
        eff, tempo = (value["home_eff"], value["away_eff"]), value["home_tempo"]
        half = 0.0 if g["neutral"] else self.edge * 100.0 / TEMPO0 / 2.0
        if h != a:
            r.units.add((h, a + n, 2 * n), (1.0, 1.0, 1.0), eff[0] - half)
            r.units.add((a, h + n, 2 * n), (1.0, 1.0, 1.0), eff[1] + half)
            r.tempo.add((h, a, n), (1.0, 1.0, 1.0), tempo)
        for m in FACTORS:
            for team, own, other in ((home, "home", "away"), (away, "away", "home")):
                self._average(team, f"off_{m}").add(value[f"{own}_{m}"], season)
                self._average(team, f"def_{m}").add(value[f"{other}_{m}"], season)
        net = eff[0] - eff[1]
        for team, x, venue in ((home, net, "net_home"), (away, -net, "net_road")):
            self._average(team, "net").add(x, season)
            if not g["neutral"]:
                self._average(team, venue).add(x, season)

    def view(self, g: dict[str, Any]) -> dict[str, float]:
        home, away = g["home_key"], g["away_key"]
        r = self.season(g["season"])
        h, a, n = r.at(home), r.at(away), len(r.teams)
        u, t = r.units.x, r.tempo.x
        pace = float(t[h] + t[a] + t[n])
        net = float((u[h] - u[h + n]) - (u[a] - u[a + n]))
        row = {
            "mre_diff": self.expected(g), "srs_diff": float(r.srs.x[h] - r.srs.x[a]),
            "adj_off_diff": float(u[h] - u[a]), "adj_def_diff": float(u[h + n] - u[a + n]),
            "adj_tempo_diff": float(t[h] - t[a]), "pace": pace,
            "kp_margin": net * pace / 100.0 + (0.0 if g["neutral"] else self.edge),
            "conf_srs_diff": r.conference(home) - r.conference(away)}
        for m in FACTORS:
            for side in ("off", "def"):
                x, y = (self.avg.get((team, f"{side}_{m}")) for team in (home, away))
                row[f"{side}_{m}_ew_diff"] = (x.ew if x else math.nan) - (y.ew if y else math.nan)
                if m in FOUR:
                    row[f"{side}_{m}_r10_diff"] = (x.r10 if x else math.nan) - (y.r10 if y else math.nan)
        at_home, on_road = self._venue(home, "net_home"), self._venue(away, "net_road")
        return row | {"net_home_at_home": at_home, "net_away_on_road": on_road, "net_venue_diff": at_home - on_road}
