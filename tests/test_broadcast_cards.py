"""Broadcast cards: shot filtering, pass-zone totals, storage and the exported page file."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import duckdb
import httpx
import pytest

from src import paths
from src.broadcast_cards import (
    DEPTHS,
    HALF_COURT,
    PREVIEW,
    SIDES,
    CardStore,
    accent,
    arc_margin,
    build_nba_broadcast_card,
    build_nfl_broadcast_card,
    export_cards,
    nba_shots,
    pass_zones,
    save_card,
    zone_key,
)

PAGE = PREVIEW / "data" / "broadcast_cards.json"


def _play(x: float | None, y: float | None, points: int = 2, made: bool = True, who: str = "1",
          team: str = "10") -> dict[str, Any]:
    kind = "Free Throw - 1 of 2" if points == 1 else "Jump Shot"
    return {"shootingPlay": True, "team": {"id": team}, "participants": [{"athlete": {"id": who}}],
            "coordinate": {"x": x, "y": y}, "pointsAttempted": points, "scoringPlay": made, "type": {"text": kind},
            "period": {"number": 1}, "clock": {"displayValue": "9:00"}}


def _nba(plays: list[dict[str, Any]]) -> dict[str, Any]:
    names = ["PTS", "FG", "3PT", "FT", "REB", "AST", "+/-"]

    def team(tid: str, people: list[tuple[str, list[str]]]) -> dict[str, Any]:
        return {"team": {"id": tid}, "statistics": [{
                "names": names, "totals": ["10", "4-9", "1-3", "1-2", "8", "3", ""],
                "athletes": [{"athlete": {"id": i, "displayName": f"Player {i}", "jersey": i}, "stats": s}
                             for i, s in people]}]}

    return {"plays": plays, "header": {"competitions": [{"competitors": [
                {"homeAway": "home", "score": "8", "team": {"id": "20", "abbreviation": "HOM", "color": "000000"}},
                {"homeAway": "away", "score": "10", "team": {"id": "10", "abbreviation": "AWY", "color": "fdb927"}}]}]},
            "boxscore": {"players": [
                team("10", [("1", ["2", "1-2", "0-0", "0-0", "1", "0", "+2"]),
                            ("2", ["4", "2-3", "0-0", "0-0", "1", "1", "-1"]),
                            ("3", ["4", "1-4", "1-3", "1-2", "6", "2", "+1"]), ("4", [])]), team("20", [])]}}


# --- NBA -------------------------------------------------------------------------------------------


def test_only_located_field_goals_are_kept() -> None:
    plays = [_play(25, 0), _play(2, -2, 3), _play(-214748340, -214748365, 1), _play(25, 14, 1),
             _play(-214748340, -214748365), _play(None, None), _play(5, 69, 3, False)]
    shots, tried = nba_shots({"plays": plays})
    assert tried == 5 and len(shots) == 3  # two field goals had no usable location
    assert all(0 <= s["x"] <= 50 and 0 <= s["y"] <= HALF_COURT for s in shots)
    assert [s["y"] for s in shots] == [5.25, 3.25, 47.0]
    assert [s["beyond"] for s in shots] == [False, False, True] and shots[2]["feet_y"] == 74.25


def test_nba_card_picks_top_scorers_and_reports_coverage() -> None:
    card = build_nba_broadcast_card("nba-1", _nba([_play(25, 0), _play(-900, -900), _play(10, 10, who="3", team="10")]))
    assert card is not None
    assert [s["name"] for s in card["subjects"]] == ["AWY", "Player 3", "Player 2", "HOM"]  # tie: rebounds + assists
    assert card["xy_coverage"]["tracked"] == 2 and card["xy_coverage"]["attempts"] == 3
    assert card["subjects"][0]["stats"]["plus_minus"] == 2
    assert card["subjects"][1]["stats"]["ts_pct"] == pytest.approx(4 / (2 * (4 + 0.44 * 2)), abs=1e-4)
    assert build_nba_broadcast_card("nba-1", _nba([])) is None


def test_three_point_line_and_off_court_values() -> None:
    assert arc_margin(25, 5.25 + 23.75) == pytest.approx(0) and arc_margin(3, 5) == 0
    assert arc_margin(2, 3.25) == 1 and arc_margin(4, 3.25) == -1 and arc_margin(25, 5.25) < 0
    plays = [_play(-3, 5), _play(53, 5), _play(20, -9), _play(20, 95), _play(48, 13, 3), _play(24, 50, 3)]
    shots, tried = nba_shots({"plays": plays})
    assert tried == 6 and [(s["x"], s["y"], s["beyond"]) for s in shots] == [(48, 18.25, False), (24, 47, True)]
    assert all(arc_margin(s["x"], s["y"]) > 0 for s in shots)


def test_accent_is_readable_on_the_dark_floor() -> None:
    assert accent("fdb927", "1d428a") == "#fdb927"
    assert accent("12173f", "c8102e") == "#c8102e"
    assert accent("000000") != "#000000"


# --- NFL -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("air,depth", [(-6, "behind_los"), (0, "behind_los"), (1, "short"), (9, "short"),
                                       (10, "intermediate"), (19, "intermediate"), (20, "deep"), (55, "deep")])
def test_zone_depth_edges(air: float, depth: str) -> None:
    assert zone_key("left", air) == f"left|{depth}"


@pytest.fixture
def nflverse(tmp_path: Path) -> dict[str, str]:
    """Small Parquet files with the columns the builder reads."""
    pbp, ngs = tmp_path / "pbp.parquet", tmp_path / "ngs.parquet"
    con = duckdb.connect()
    con.execute(f"""COPY (SELECT 'REG' AS season_type, week, posteam, 'id-' || who AS passer_player_id,
            who AS passer_player_name, row_number() OVER ()::DOUBLE AS play_id, 1 AS qtr, '10:00' AS "time",
            side AS pass_location, air AS air_yards, done AS complete_pass, 1 - done - pick AS incomplete_pass,
            CASE WHEN done = 1 THEN 10 END AS passing_yards, td AS pass_touchdown, pick AS interception,
            epa::DOUBLE AS epa, epa::DOUBLE * 10 AS cpoe,
            two AS two_point_attempt
        FROM (VALUES (1, 'AAA', 'S.Tarter', 'left', 25, 1, 0, 1, 2.0, 0),
            (1, 'AAA', 'S.Tarter', 'left', 30, 0, 1, 0, -3.0, 0),
            (2, 'AAA', 'S.Tarter', 'middle', 0, 1, 0, 0, 0.5, 0), (2, 'AAA', 'S.Tarter', NULL, 4, 0, 0, 0, -0.5, 0),
            (2, 'AAA', 'S.Tarter', 'left', 2, 1, 0, 0, 0.0, 1), (16, 'AAA', 'S.Tarter', 'left', 5, 1, 0, 0, 9.0, 0),
            (1, 'AAA', 'B.Ackup', 'right', 12, 1, 0, 0, 1.0, 0), (1, 'WAS', 'O.Ther', 'right', 5, 1, 0, 0, 0.3, 0),
            (1, 'WAS', NULL, NULL, NULL, 0, 0, 0, -1.0, 0)
        ) v(week, posteam, who, side, air, done, pick, td, epa, two)) TO '{pbp}' (FORMAT parquet)""")
    con.execute(f"""COPY (SELECT 2026 AS season, 'REG' AS season_type, week, attempts,
            cpoe::DOUBLE AS completion_percentage_above_expectation, 8.0::DOUBLE AS avg_intended_air_yards,
            2.5::DOUBLE AS avg_time_to_throw, 15.0::DOUBLE AS aggressiveness, 'Sam Tarter' AS player_display_name,
            7 AS player_jersey_number,
            'id-S.Tarter' AS player_gsis_id
        FROM (VALUES (0, 4, 1.5), (1, 30, 4.0), (2, 10, -4.0)) v(week, attempts, cpoe)) TO '{ngs}' (FORMAT parquet)""")
    return {"pbp": str(pbp), "ngs": str(ngs)}


def _nfl(week: int) -> dict[str, Any]:
    return {"header": {"week": week, "competitions": [{"competitors": [
        {"homeAway": "away", "team": {"id": "1", "abbreviation": "AAA", "displayName": "Team A"}},
        {"homeAway": "home", "team": {"id": "2", "abbreviation": "WSH", "displayName": "Team W"}}]}]}}


def _http() -> httpx.Client:
    def handle(r: httpx.Request) -> httpx.Response:
        if r.url.path.endswith("teams/1/depthcharts"):
            qb = {"athletes": [{"rank": 2, "athlete": {"$ref": "http://espn/b"}},
                               {"rank": 1, "athlete": {"$ref": "http://espn/a"}}]}
            return httpx.Response(200, json={"items": [{"positions": {"qb": qb}}]})
        if r.url.path == "/a":
            return httpx.Response(200, json={"displayName": "Sam Tarter", "firstName": "Sam", "lastName": "Tarter",
                                             "jersey": "7"})
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handle))


def test_nfl_zones_add_up_and_carry_no_locations(nflverse: dict[str, str]) -> None:
    card = build_nfl_broadcast_card("nfl-1", "AAA", "WSH", summary=_nfl(16), http=_http(), **nflverse)
    assert card is not None and card["through_week"] == 2 and card["window_label"] == "Season through Week 2"
    assert card["as_of"].endswith("Z")
    qb, team, other, _ = card["subjects"]
    assert (qb["name"], qb["jersey"], qb["stats"]["att"], qb["located"]) == ("Sam Tarter", "7", 4, 3)
    assert qb["excluded"] == 1  # no pass_location
    assert team["stats"]["att"] == 5 and other["basis"] == "most attempts for the team"
    for s in card["subjects"]:
        assert set(s["zones"]) == {f"{a}|{b}" for a in SIDES for b in DEPTHS}
        assert sum(z["attempts"] for z in s["zones"].values()) == s["located"]
        assert all({"x", "y"}.isdisjoint(z) for z in s["zones"].values())
    assert qb["zones"]["left|deep"] == {"attempts": 2, "completions": 1, "comp_pct": 0.5, "tds": 1, "ints": 1,
                                        "mean_epa": -0.5}
    assert qb["zones"]["right|deep"]["comp_pct"] is None
    assert all({"x", "y"}.isdisjoint(p) for p in card["passes"])


def test_ngs_cpoe_is_kept_apart_from_play_by_play(nflverse: dict[str, str]) -> None:
    def stats(week: int) -> dict[str, Any]:
        card = build_nfl_broadcast_card("nfl-1", "AAA", "WSH", summary=_nfl(week), http=_http(), **nflverse)
        assert card is not None
        return card["subjects"][0]["stats"]

    early = stats(16)
    assert "cpoe" not in early and early["pbp_epa_per_att"] == -0.25
    assert early["pbp_cpoe"] == -2.5 and "pbp_cpoe" not in early["ngs"]
    # Week 0 is the season summary. Adding it to the weekly rows would give 44 attempts.
    assert early["ngs"]["ngs_cpoe"] == 1.5 and early["ngs"]["attempts"] == 4
    assert early["ngs"]["basis"] == "week 0 season summary"
    # Once the file holds this game's week, its season row would include the game, so earlier weeks are averaged.
    late = stats(2)
    assert late["ngs"]["ngs_cpoe"] == 4.0 and late["ngs"]["attempts"] == 30 and late["ngs"]["basis"] == "weekly rows"


def test_passer_under_the_ngs_minimum_has_no_ngs_numbers(nflverse: dict[str, str]) -> None:
    card = build_nfl_broadcast_card("nfl-1", "AAA", "WSH", summary=_nfl(16), http=_http(), **nflverse)
    assert card is not None
    other = next(s for s in card["subjects"] if s["name"] == "O.Ther")
    assert other["stats"]["ngs"] is None and other["stats"]["pbp_cpoe"] == 3.0
    assert '"Not qualified"' in (paths.ROOT / "site" / "broadcast_cards.js").read_text()


def test_empty_zones() -> None:
    assert all(z["attempts"] == 0 and z["mean_epa"] is None for z in pass_zones([]).values())


# --- storage and page file -------------------------------------------------------------------------


def test_cards_replace_themselves_in_the_lake(tmp_path: Path, nflverse: dict[str, str]) -> None:
    nba = build_nba_broadcast_card("nba-1", _nba([_play(25, 0)]))
    nfl = build_nfl_broadcast_card("nfl-1", "AAA", "WSH", summary=_nfl(16), http=_http(), **nflverse)
    assert nba is not None and nfl is not None
    with CardStore(tmp_path / "lake") as store:
        save_card(store, nba)
        save_card(store, nfl)
        before = len(store.snapshots())
        save_card(store, nba)
        assert len(store.snapshots()) == before  # same content, so nothing is written
        grown = build_nba_broadcast_card("nba-1", _nba([_play(25, 0), _play(10, 10)]))
        assert grown is not None
        save_card(store, grown)
        count = "SELECT count(*) n FROM lake.spatial_events WHERE game_id = 'nba-1'"
        assert store.rows(count)[0]["n"] == 2
        assert store.rows("SELECT count(*) n FROM lake.spatial_events WHERE sport = 'nfl' AND "
                          "(x IS NOT NULL OR y IS NOT NULL)")[0]["n"] == 0
    out = export_cards(tmp_path / "cards.json", {"nba-1": grown})
    export_cards(out, {"nfl-1": nfl})
    games = json.loads(out.read_text())["games"]
    assert set(games) == {"nba-1", "nfl-1"} and "passes" not in games["nfl-1"]


def test_espn_derived_output_is_ignored_by_git() -> None:
    for name in ("site/data/broadcast_cards.json", "state/preview/site/data/broadcast_cards.json"):
        assert subprocess.run(["git", "check-ignore", "-q", name], cwd=paths.ROOT).returncode == 0
    found = ["git", "ls-files", "*broadcast_cards.json"]
    assert subprocess.run(found, cwd=paths.ROOT, capture_output=True, text=True).stdout == ""


def test_collector_does_not_depend_on_the_cards() -> None:
    for name in ("live_collector.py", "ducklake_store.py"):
        assert "broadcast" not in (paths.ROOT / "src" / name).read_text()


@pytest.mark.skipif(not PAGE.exists(), reason="needs a local preview: python -m src.broadcast_cards")
def test_local_preview_on_real_games() -> None:
    raw = PAGE.read_text()
    assert not re.search(r"https?:|\.png|\.jpg|\.svg|headshot|logo", raw, re.I)
    games = json.loads(raw)["games"].values()
    for g in (g for g in games if g["sport"] == "nba"):
        assert g["xy_coverage"]["tracked"] == len(g["shots"]) <= g["xy_coverage"]["attempts"]
        assert all(0 <= s[0] <= 50 and 0 <= s[1] <= HALF_COURT for s in g["shots"])
        assert all(arc_margin(s[0], s[1]) >= 0 for s in g["shots"] if s[3] == 3)
        # ESPN rounds to the foot, so a two may sit on the line but not a foot past it.
        assert all(arc_margin(s[0], s[1]) < 1 for s in g["shots"] if s[3] == 2)
    for g in (g for g in games if g["sport"] == "nfl"):
        assert "shots" not in g and "passes" not in g
        assert g["window_label"] == f"Season through Week {g['through_week']}" and g["as_of"]
        for s in g["subjects"]:
            assert sum(z["attempts"] for z in s["zones"].values()) == s["located"] == s["stats"]["att"] - s["excluded"]


def test_page_script_loads_nothing_from_outside() -> None:
    text = (paths.ROOT / "site" / "broadcast_cards.js").read_text()
    assert set(re.findall(r"https?://[^\"'\s]+", text)) == {"http://www.w3.org/2000/svg"}
    assert text == (paths.ROOT / "ui_kit" / "site_assets" / "broadcast_cards.js").read_text()
