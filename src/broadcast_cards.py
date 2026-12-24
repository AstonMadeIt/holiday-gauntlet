"""Broadcast cards for the Live Cockpit: NBA shot charts and NFL pass zones with player and team totals.

    uv run python -m src.broadcast_cards --game nfl-401873140 --game nba-401910186 [--loop 60]

NFL cards are a batch: nflverse gives a side of the field and air yards for each pass, not a location, so passes are
counted in twelve zones and never drawn as points. NBA cards plot ESPN's shot coordinates; they have been checked on
final games only, not on a game in progress. College basketball is untested and refused.

This runs apart from ``src.live_collector`` on purpose, with its own process, DuckLake and preview folder under
``state/``. The output includes ESPN-derived data, so nothing here is committed or published.
No headshot or logo is stored or linked.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import httpx

from src import paths
from src.ducklake_store import LakeStore

SCHEMA = "holiday-gauntlet/broadcast/v1"
STATE = paths.ROOT / "state" / "broadcast"
PREVIEW = paths.ROOT / "state" / "preview" / "site"
TABLES = {
    "player_broadcast_cards": """game_id VARCHAR, sport VARCHAR, team VARCHAR, player_name VARCHAR, jersey VARCHAR,
        position VARCHAR, source VARCHAR, window_label VARCHAR, stats_json VARCHAR, as_of TIMESTAMPTZ""",
    "spatial_events": """game_id VARCHAR, sport VARCHAR, team VARCHAR, player_name VARCHAR, event_type VARCHAR,
        x DOUBLE, y DOUBLE, zone_key VARCHAR, made BOOLEAN, value DOUBLE, epa DOUBLE, period INTEGER,
        clock VARCHAR""",
}
SUMMARY_URL = "https://site.api.espn.com/apis/site/v2/sports/{league}/summary"
DEPTH_URL = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/{season}/teams/{team}/depthcharts"
NFLVERSE = "https://github.com/nflverse/nflverse-data/releases/download"
PBP_URL = NFLVERSE + "/pbp/play_by_play_{season}.parquet"
NGS_URL = NFLVERSE + "/nextgen_stats/ngs_passing.parquet"
NFLVERSE_TEAM = {"WSH": "WAS", "LAR": "LA"}  # ESPN abbreviation -> nflverse abbreviation

COURT_W, HALF_COURT = 50.0, 47.0
RIM_Y = 5.25
"""Feet from the baseline to the rim. ESPN measures y from the rim, so corner shots arrive as small negatives."""
ARC_R, CORNER_X = 23.75, 22.0
SENTINEL = 200
SIDES = ("left", "middle", "right")
DEPTHS = ("behind_los", "short", "intermediate", "deep")
FLOOR = (13, 17, 23)

Row = dict[str, Any]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _num(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _pair(value: Any) -> tuple[int, int]:
    made, _, tried = str(value or "0-0").partition("-")
    return _num(made), _num(tried)


def _luminance(rgb: Sequence[float]) -> float:
    lin = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in (c / 255 for c in rgb)]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def accent(*colors: str | None) -> str:
    """The first team color with 3:1 contrast on the dark floor, or the first one lightened until it has it."""
    rgbs = [[int(c[i:i + 2], 16) for i in (0, 2, 4)] for c in colors if c and len(c) == 6]

    def clear(rgb: Sequence[float]) -> bool:
        return (_luminance(rgb) + 0.05) / (_luminance(FLOOR) + 0.05) >= 3

    pick = next((c for c in rgbs if clear(c)), rgbs[0] if rgbs else [148, 163, 184])
    while not clear(pick):
        pick = [round(v + (255 - v) * 0.15) for v in pick]
    return "#" + "".join(f"{v:02x}" for v in pick)


def _sides(summary: Mapping[str, Any]) -> list[Row]:
    """Away team, then home team."""
    out = [{"id": str(c["team"]["id"]), "abbr": c["team"]["abbreviation"], "home": c["homeAway"] == "home",
            "name": c["team"].get("displayName") or c["team"]["abbreviation"], "score": _num(c.get("score")),
            "accent": accent(c["team"].get("color"), c["team"].get("alternateColor"))}
           for c in summary["header"]["competitions"][0]["competitors"]]
    return sorted(out, key=lambda t: t["home"])


def _summary(http: httpx.Client, league: str, game_id: str) -> Row:
    event = game_id.split("-", 1)[1]
    return http.get(SUMMARY_URL.format(league=league), params={"event": event}).raise_for_status().json()


# --- NBA -------------------------------------------------------------------------------------------


def arc_margin(x: float, feet_y: float) -> float:
    """Feet outside the three-point line; negative is inside. The line is straight beside the corners."""
    corner = RIM_Y + math.sqrt(ARC_R**2 - CORNER_X**2)
    across, away = abs(x - COURT_W / 2), feet_y - RIM_Y
    return across - CORNER_X if feet_y <= corner else math.hypot(across, away) - ARC_R


def nba_shots(summary: Mapping[str, Any]) -> tuple[list[Row], int]:
    """Field goals with a usable location, and the number of field goals attempted in the feed.

    x runs 0 to 50 across the floor and y runs 0 to 47 from the baseline. A heave from past half court is held at the
    half-court line and flagged ``beyond``; ``feet_y`` keeps its true distance. A field goal with a missing,
    placeholder or off-court location is left out of the list but still counted as attempted.
    """
    shots, tried = [], 0
    for p in summary.get("plays") or []:
        if not p.get("shootingPlay") or "team" not in p:
            continue
        if p.get("pointsAttempted") == 1 or p["type"]["text"].startswith("Free Throw"):
            continue
        tried += 1
        at = p.get("coordinate") or {}
        x, y = at.get("x"), at.get("y")
        if x is None or y is None or abs(x) >= SENTINEL or abs(y) >= SENTINEL:
            continue
        feet_y = y + RIM_Y
        if not 0 <= x <= COURT_W or not 0 <= feet_y <= 2 * HALF_COURT:
            continue
        who = p.get("participants") or []
        shots.append({
            "team_id": str(p["team"]["id"]), "player_id": str(who[0]["athlete"]["id"]) if who else None,
            "x": float(x), "y": min(feet_y, HALF_COURT), "feet_y": feet_y, "beyond": feet_y > HALF_COURT,
            "made": bool(p.get("scoringPlay")), "value": 3 if p.get("pointsAttempted") == 3 else 2,
            "period": p["period"]["number"], "clock": p["clock"]["displayValue"], "type": p["type"]["text"]})
    return shots, tried


def _nba_stats(names: Sequence[str], values: Sequence[str]) -> Row:
    s = dict(zip(names, values, strict=False))
    fgm, fga = _pair(s.get("FG"))
    tpm, tpa = _pair(s.get("3PT"))
    ftm, fta = _pair(s.get("FT"))
    pts, used = _num(s.get("PTS")), 2 * (fga + 0.44 * fta)
    return {"pts": pts, "fgm": fgm, "fga": fga, "tpm": tpm, "tpa": tpa, "ftm": ftm, "fta": fta,
            "ts_pct": round(pts / used, 4) if used else None, "reb": _num(s.get("REB")), "ast": _num(s.get("AST")),
            "plus_minus": _num(s.get("+/-"))}


def build_nba_broadcast_card(game_id: str, summary: Mapping[str, Any] | None = None,
                             http: httpx.Client | None = None) -> Row | None:
    """Shot chart with both teams and each team's two top scorers, or None before the first shot.

    Players level on points are ordered by rebounds plus assists.
    """
    if summary is None:
        with http or httpx.Client(timeout=20) as client:
            summary = _summary(client, "basketball/nba", game_id)
    shots, tried = nba_shots(summary)
    box = {str(t["team"]["id"]): t["statistics"][0] for t in (summary.get("boxscore") or {}).get("players") or []
           if t.get("statistics")}
    teams = _sides(summary)
    if not shots or any(t["id"] not in box for t in teams):
        return None
    subjects: list[Row] = []
    names: dict[str, str] = {}
    for t, other in zip(teams, teams[::-1], strict=True):
        stats = box[t["id"]]
        team = _nba_stats(stats["names"], stats.get("totals") or [])
        team["plus_minus"] = t["score"] - other["score"]
        people = []
        for a in stats.get("athletes") or []:
            who = a["athlete"]
            names[str(who["id"])] = who["displayName"]
            if a.get("stats"):
                people.append({"id": str(who["id"]), "kind": "player", "name": who["displayName"],
                               "jersey": who.get("jersey"), "team": t["abbr"], "accent": t["accent"],
                               "position": (who.get("position") or {}).get("abbreviation"),
                               "stats": _nba_stats(stats["names"], a["stats"])})
        people.sort(key=lambda p: (-p["stats"]["pts"], -p["stats"]["reb"] - p["stats"]["ast"], p["name"]))
        subjects.append({"id": t["abbr"], "kind": "team", "name": t["name"], "jersey": None, "team": t["abbr"],
                         "accent": t["accent"], "position": None, "stats": team})
        subjects += people[:2]
    abbr = {t["id"]: t["abbr"] for t in teams}
    for s in shots:
        s["team"], s["player"] = abbr[s["team_id"]], names.get(s["player_id"] or "")
    for sub in subjects:
        mine = [s for s in shots if sub["id"] in (s["team"], s["player_id"])]
        sub["tracked"] = {"made": sum(s["made"] for s in mine), "shots": len(mine)}
    return {
        "game_id": game_id, "sport": "nba", "as_of": _now(), "source": "ESPN play-by-play and box score",
        "window_label": "This game",
        "xy_coverage": {"tracked": len(shots), "attempts": tried,
                        "box_fga": sum(s["stats"]["fga"] for s in subjects if s["kind"] == "team"),
                        "beyond_half": sum(s["beyond"] for s in shots)},
        "subjects": subjects, "shots": shots}


# --- NFL -------------------------------------------------------------------------------------------


def zone_key(side: str, air_yards: float) -> str:
    depth = DEPTHS[0 if air_yards <= 0 else 1 if air_yards < 10 else 2 if air_yards < 20 else 3]
    return f"{side}|{depth}"


def pass_zones(passes: Sequence[Mapping[str, Any]]) -> dict[str, Row]:
    """All twelve zones; an empty zone has zero attempts and no rates."""
    out = {}
    for depth in DEPTHS:
        for side in SIDES:
            mine = [p for p in passes if p["zone_key"] == f"{side}|{depth}"]
            epas = [p["epa"] for p in mine if p["epa"] is not None]
            n, done = len(mine), sum(p["complete"] for p in mine)
            out[f"{side}|{depth}"] = {
                "attempts": n, "completions": done, "comp_pct": round(done / n, 4) if n else None,
                "tds": sum(p["td"] for p in mine), "ints": sum(p["int"] for p in mine),
                "mean_epa": round(sum(epas) / len(epas), 4) if epas else None}
    return out


def _passes(con: duckdb.DuckDBPyConnection, source: str, teams: Sequence[str], before_week: int) -> list[Row]:
    """Official pass attempts (no sacks, no two-point tries) before ``before_week``."""
    cur = con.execute("""
        SELECT posteam AS team, passer_player_id AS id, passer_player_name AS name, week,
               qtr AS period, "time" AS clock,
               pass_location AS side, air_yards, coalesce(complete_pass, 0) = 1 AS complete,
               coalesce(passing_yards, 0) AS yards, coalesce(pass_touchdown, 0) = 1 AS td,
               coalesce(interception, 0) = 1 AS "int", epa, cpoe
        FROM read_parquet(?)
        WHERE season_type = 'REG' AND week < ? AND posteam IN (?, ?) AND passer_player_id IS NOT NULL
          AND (complete_pass = 1 OR incomplete_pass = 1 OR interception = 1) AND coalesce(two_point_attempt, 0) = 0
        ORDER BY week, play_id""", [source, before_week, *teams])
    cols = [d[0] for d in cur.description or []]
    rows = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
    for r in rows:
        located = r["side"] in SIDES and r["air_yards"] is not None
        r["zone_key"] = zone_key(r["side"], r["air_yards"]) if located else None
    return rows


def _ngs(con: duckdb.DuckDBPyConnection, source: str, season: int, player_id: str, before_week: int) -> Row | None:
    """Next Gen Stats passing up to ``before_week``, or None for a passer under the NFL's attempt minimum.

    Week 0 is the file's season summary and is never combined with weekly rows. It is used on its own until the file
    reaches this game's week, when it would include the game. After that the earlier weekly rows are averaged by
    attempts, on their own. The file simply has no row for a passer who does not qualify.
    """
    cur = con.execute("""
        SELECT week, attempts, completion_percentage_above_expectation AS cpoe, avg_intended_air_yards AS air_yards,
               avg_time_to_throw AS time_to_throw, aggressiveness, player_display_name AS name,
               player_jersey_number AS jersey, max(week) OVER () AS last_week
        FROM read_parquet(?) WHERE season = ? AND season_type = 'REG' AND player_gsis_id = ? ORDER BY week""",
                      [source, season, player_id])
    cols = [d[0] for d in cur.description or []]
    rows = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
    if not rows:
        return None
    use = [r for r in rows if r["week"] == 0] if rows[0]["last_week"] < before_week else []
    basis = "week 0 season summary" if use else "weekly rows"
    use = use or [r for r in rows if 0 < r["week"] < before_week]
    use = [r for r in use if r["attempts"] and r["cpoe"] is not None and math.isfinite(r["cpoe"])]
    if not (n := sum(r["attempts"] for r in use)):
        return None
    means = {k: round(sum(r[k] * r["attempts"] for r in use) / n, 3)
             for k in ("cpoe", "air_yards", "time_to_throw", "aggressiveness")}
    return {"name": rows[-1]["name"], "jersey": str(rows[-1]["jersey"]), "attempts": int(n), "basis": basis,
            "ngs_cpoe": means.pop("cpoe"), **means}


def _starter(http: httpx.Client, season: int, team_id: str) -> Row | None:
    """The first quarterback on ESPN's depth chart."""
    try:
        chart = http.get(DEPTH_URL.format(season=season, team=team_id)).raise_for_status().json()
        ranked = next(i["positions"]["qb"]["athletes"] for i in chart["items"] if "qb" in i.get("positions", {}))
        ref = min(ranked, key=lambda a: a["rank"])["athlete"]["$ref"].replace("http:", "https:")
        who = http.get(ref).raise_for_status().json()
        return {"name": who["displayName"], "short": f"{who['firstName'][0]}.{who['lastName']}",
                "jersey": who.get("jersey")}
    except (httpx.HTTPError, ValueError, KeyError, StopIteration, IndexError):
        return None


def _nfl_stats(passes: Sequence[Mapping[str, Any]], ngs: Mapping[str, Any] | None) -> Row:
    epas = [p["epa"] for p in passes if p["epa"] is not None]
    over = [p["cpoe"] for p in passes if p["cpoe"] is not None]
    return {"comp": sum(p["complete"] for p in passes), "att": len(passes),
            "yards": int(sum(p["yards"] for p in passes)),
            "tds": sum(p["td"] for p in passes), "ints": sum(p["int"] for p in passes),
            "pbp_epa_per_att": round(sum(epas) / len(epas), 4) if epas else None,
            "pbp_cpoe": round(sum(over) / len(over), 3) if over else None, "pbp_cpoe_attempts": len(over),
            "ngs": {k: v for k, v in ngs.items() if k not in ("name", "jersey")} if ngs else None}


def build_nfl_broadcast_card(game_id: str, away_team: str, home_team: str, season: int = 2026, *,
                             summary: Mapping[str, Any] | None = None, http: httpx.Client | None = None,
                             pbp: str | None = None, ngs: str = NGS_URL) -> Row | None:
    """Season-to-date pass zones for each listed starter and each team, from games before this one's week."""
    own = None if http else httpx.Client(timeout=20)
    client = http or own
    assert client is not None
    con = duckdb.connect()
    try:
        summary = summary or _summary(client, "football/nfl", game_id)
        week = summary["header"].get("week") or 99
        pbp = pbp or PBP_URL.format(season=season)
        if "://" in pbp or "://" in ngs:
            con.execute("INSTALL httpfs")
            con.execute("LOAD httpfs")
        abbrs = (away_team, home_team)
        passes = _passes(con, pbp, [NFLVERSE_TEAM.get(a, a) for a in abbrs], week)
        if not passes:
            return None
        through = max(p["week"] for p in passes)
        subjects, events = [], []
        for abbr, side in zip(abbrs, _sides(summary), strict=True):
            mine = [p for p in passes if p["team"] == NFLVERSE_TEAM.get(abbr, abbr)]
            starter = _starter(client, season, side["id"])
            qb = [p for p in mine if starter and p["name"] == starter["short"]]
            basis = "listed starter, ESPN depth chart"
            if not qb and mine:
                ids = [p["id"] for p in mine]
                most = max(set(ids), key=lambda i: (ids.count(i), i))
                qb, starter = [p for p in mine if p["id"] == most], None
                basis = "most attempts for the team"
            groups: list[tuple[Row, list[Row], Row | None]] = []
            if qb:
                ref = _ngs(con, ngs, season, qb[0]["id"], week)
                named = starter or ref or {"name": qb[0]["name"], "jersey": None}
                groups.append(({"id": qb[0]["id"], "kind": "player", "name": named["name"], "jersey": named["jersey"],
                                "position": "QB", "basis": basis}, qb, ref))
            groups.append(({"id": abbr, "kind": "team", "name": side["name"], "jersey": None, "position": None,
                            "basis": "all passers"}, mine, None))
            for head, group, ref in groups:
                located = [p for p in group if p["zone_key"]]
                subjects.append({**head, "team": abbr, "accent": side["accent"], "stats": _nfl_stats(group, ref),
                                 "weeks": sorted({p["week"] for p in group}), "located": len(located),
                                 "excluded": len(group) - len(located),
                                 "zones": pass_zones(located)})
            events += [{"team": abbr, "player": p["name"], "zone_key": p["zone_key"], "made": p["complete"],
                        "value": p["air_yards"], "epa": p["epa"], "period": p["period"], "clock": p["clock"]}
                       for p in mine if p["zone_key"]]
        return {"game_id": game_id, "sport": "nfl", "as_of": _now(), "season": season,
                "through_week": int(through), "source": "nflverse play-by-play and Next Gen Stats (batch)",
                "window_label": f"Season through Week {through}", "subjects": subjects, "passes": events}
    finally:
        con.close()
        if own:
            own.close()


# --- storage and export ----------------------------------------------------------------------------


class CardStore(LakeStore):
    """A lake for the cards alone, so writing them can never hold a lock the live collector needs."""

    def __enter__(self) -> CardStore:
        return self

    def __init__(self, state_dir: Path = STATE) -> None:
        super().__init__(state_dir)
        for name, ddl in TABLES.items():
            self.con.execute(f"CREATE TABLE IF NOT EXISTS lake.{name} ({ddl})")

    def replace_game(self, table: str, game_id: str, rows: Sequence[Mapping[str, Any]]) -> bool:
        """Swap one game's rows in one snapshot. Writes nothing when they are unchanged."""
        cols = [c.split()[0] for c in TABLES[table].split(",")]
        old, new = f"(SELECT * FROM lake.{table} WHERE game_id = ?)", "(SELECT * FROM incoming)"
        self.con.execute(f"CREATE OR REPLACE TEMP TABLE incoming ({TABLES[table]})")
        if rows:
            self.con.executemany(f"INSERT INTO incoming VALUES ({', '.join('?' * len(cols))})",
                                 [[r.get(c) for c in cols] for r in rows])
        differ = self.con.execute(f"SELECT count(*) FROM (({old} EXCEPT ALL {new}) UNION ALL ({new} EXCEPT ALL {old}))",
                                  [game_id, game_id]).fetchone()
        if not differ or not differ[0]:
            return False
        self.con.execute("BEGIN")
        try:
            self.con.execute(f"DELETE FROM lake.{table} WHERE game_id = ?", [game_id])
            self.con.execute(f"INSERT INTO lake.{table} SELECT * FROM incoming")
            self.con.execute("COMMIT")
        except Exception:
            self.con.execute("ROLLBACK")
            raise
        return True


def save_card(store: CardStore, card: Mapping[str, Any]) -> None:
    """Replace this game's rows. Earlier versions stay readable through DuckLake time travel."""
    gid, sport = card["game_id"], card["sport"]
    store.replace_game("player_broadcast_cards", gid, [
        {"game_id": gid, "sport": sport, "team": s["team"], "player_name": s["name"], "jersey": s["jersey"],
         "position": s["position"] or "TEAM", "source": card["source"], "window_label": card["window_label"],
         "stats_json": json.dumps({k: v for k, v in s.items()
                                    if k in ("stats", "zones", "tracked", "located", "excluded", "weeks")}),
         "as_of": card["as_of"]} for s in card["subjects"]])
    if sport == "nba":
        events = [{"team": s["team"], "player_name": s["player"], "event_type": "field_goal", "x": s["x"],
                   "y": s["feet_y"], "made": s["made"], "value": s["value"], "period": s["period"],
                   "clock": s["clock"]} for s in card["shots"]]
    else:  # value is air yards; x and y stay NULL because the source has no location
        events = [{"team": p["team"], "player_name": p["player"], "event_type": "pass", "zone_key": p["zone_key"],
                   "made": p["made"], "value": p["value"], "epa": p["epa"], "period": p["period"],
                   "clock": p["clock"]} for p in card["passes"]]
    store.replace_game("spatial_events", gid, [{"game_id": gid, "sport": sport, **e} for e in events])


def public_card(card: Mapping[str, Any]) -> Row:
    """What the page needs. Shots become [x, y, made, value, team, player id, beyond half court]."""
    out = {k: v for k, v in card.items() if k not in ("shots", "passes")}
    if "shots" in card:
        out["shots"] = [[s["x"], round(s["y"], 2), int(s["made"]), s["value"], s["team"], s["player_id"],
                         int(s["beyond"])] for s in card["shots"]]
    return out


def export_cards(path: Path, cards: Mapping[str, Mapping[str, Any]]) -> Path:
    """Write ``broadcast_cards.json``, keeping games already in the file that were not rebuilt."""
    games = json.loads(path.read_text())["games"] if path.exists() else {}
    games |= {gid: public_card(c) for gid, c in cards.items()}
    body = {"schema": SCHEMA, "generated_at_utc": _now(), "games": games}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(body, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n")
    tmp.replace(path)
    return path


def build(gid: str, season: int, http: httpx.Client) -> Row | None:
    summary = _summary(http, {"nba": "basketball/nba", "nfl": "football/nfl"}[gid.split("-")[0]], gid)
    if gid.startswith("nba-"):
        return build_nba_broadcast_card(gid, summary)
    away, home = (t["abbr"] for t in _sides(summary))
    return build_nfl_broadcast_card(gid, away, home, season, summary=summary, http=http)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--game", action="append", required=True, help="nba-<espn id> or nfl-<espn id>; repeatable")
    ap.add_argument("--season", type=int, default=2026)
    ap.add_argument("--loop", type=int, metavar="SEC", help="rebuild NBA cards every SEC seconds until interrupted")
    ap.add_argument("--state-dir", type=Path, default=STATE)
    ap.add_argument("--preview", type=Path, default=PREVIEW, help="local copy of the site that gets the cards")
    args = ap.parse_args()
    if bad := [g for g in args.game if g.split("-")[0] not in ("nba", "nfl")]:
        ap.error(f"{bad[0]}: only nba and nfl games have broadcast cards")
    if args.loop is not None and args.loop < 15:
        ap.error("--loop must be at least 15 seconds")
    shutil.copytree(paths.ROOT / "site", args.preview, dirs_exist_ok=True)
    out = args.preview / "data" / "broadcast_cards.json"
    games = list(args.game)
    with CardStore(args.state_dir) as store, httpx.Client(timeout=20) as http:
        while games:
            for gid in games:
                try:
                    card = build(gid, args.season, http)
                except (httpx.HTTPError, duckdb.Error, LookupError, TypeError, ValueError) as exc:
                    if args.loop is None:
                        raise
                    print(f"{gid}: {type(exc).__name__}, trying again next time", flush=True)
                    continue
                if card is None:
                    print(f"{gid}: nothing to show yet", flush=True)
                    continue
                save_card(store, card)
                export_cards(out, {gid: card})
                print(f"{gid}: " + "; ".join(f"{s['name']} ({s['team']})" for s in card["subjects"]), flush=True)
            if args.loop is None:
                break
            games = [g for g in games if g.startswith("nba-")]  # NFL cards are a batch: one build is enough
            time.sleep(args.loop)
        store.flush()
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
