"""Devig maths, crosswalk and snapshot tests."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime

import httpx
import pytest
from conftest import needs_feeds

from src import market as mk
from src.fetch_odds import parse_items
from src.team_xref import (
    SPORTS,
    TEAMS,
    UnknownTeamError,
    by_key,
    eastern_date,
    kalshi_event_date,
    lookup,
    translate,
    verify_coverage,
)

T0 = datetime(2026, 12, 25, 12, tzinfo=UTC)


@pytest.mark.parametrize(("odds", "p"), [
    (100, 0.5), (-100, 0.5), ("EVEN", 0.5), ("+150", 0.4), (-150, 0.6), (-300, 0.75)])
def test_american_to_implied(odds, p):
    assert mk.american_to_implied(odds) == pytest.approx(p, abs=1e-15)
    assert mk.american_to_decimal(odds) == pytest.approx(1 / p)


@pytest.mark.parametrize("odds", [0, 50, -99, "nan"])
def test_invalid_american_odds(odds):
    with pytest.raises(ValueError):
        mk.american_to_implied(odds)


@pytest.mark.parametrize("name", mk.DEVIG)
@pytest.mark.parametrize(("home", "away"), [(-110, -110), (-176, 148), (133, -158), (-900, 600), (-10000, 2500)])
def test_devig_is_a_probability_and_symmetric(name, home, away):
    fn = mk.DEVIG[name]
    h, a = mk.american_to_implied(home), mk.american_to_implied(away)
    p = fn(h, a)
    assert 0 < p < 1
    assert p + fn(a, h) == pytest.approx(1, abs=1e-9)
    assert (p > 0.5) == (h > a)
    if h == a:
        assert p == pytest.approx(0.5)


def test_devig_known_values():
    h, a = mk.american_to_implied(-176), mk.american_to_implied(148)
    assert mk.devig_multiplicative(h, a) == pytest.approx(0.6126207, abs=1e-7)
    p = mk.devig_power(h, a)
    k = math.log(p) / math.log(h)
    assert h**k + a**k == pytest.approx(1, abs=1e-12)
    # For two outcomes Shin equals removing half the overround from each side.
    assert mk.devig_shin(h, a) == pytest.approx(h - (h + a - 1) / 2, abs=1e-9)
    # All three agree when there is no vig, and Shin/power favour the favourite when there is.
    assert {round(f(0.6, 0.4), 12) for f in mk.DEVIG.values()} == {0.6}
    assert min(p, mk.devig_shin(h, a)) > mk.devig_multiplicative(h, a)


def test_devig_rejects_impossible_inputs():
    for fn in mk.DEVIG.values():
        with pytest.raises(ValueError):
            fn(1.0, 0.2)


@pytest.mark.parametrize(("sport", "espn", "kalshi", "stats"), [
    ("nfl", "WSH", "WAS", "WAS"), ("nfl", "JAX", "JAC", "JAX"), ("nfl", "LAR", "LAR", "LA"),
    ("nba", "SA", "SAS", "SAS"), ("nba", "NY", "NYK", "NYK"), ("nba", "UTAH", "UTA", "UTA"),
    ("nba", "GS", "GSW", "GSW"), ("nba", "NO", "NOP", "NOP"), ("nba", "WSH", "WAS", "WAS"),
    ("cfb", "NU", "NW", "NU"), ("cfb", "MIZ", "MIZZ", "MIZ"), ("cfb", "SC", "SCAR", "SC"), ("cfb", "OU", "OKLA", "OU")])
def test_crosswalk_pairs(sport, espn, kalshi, stats):
    assert translate(sport, espn, "espn", "kalshi") == kalshi
    assert translate(sport, kalshi, "kalshi", "espn") == espn
    assert translate(sport, stats, "stats", "espn") == espn


def test_crosswalk_is_complete_and_bijective():
    assert {s: len(TEAMS[s]) for s in SPORTS} == {"nfl": 32, "nba": 30, "cfb": 138, "ncaam": 365}
    for sport in SPORTS:
        for team in TEAMS[sport]:
            assert by_key(sport, team.key) is team
            for source in ("espn", "kalshi", "stats", "espn_id"):
                assert lookup(sport, source, getattr(team, source)) is team


def test_unknown_team_raises_and_sports_do_not_mix():
    with pytest.raises(UnknownTeamError):
        lookup("nba", "espn", "XYZ")
    with pytest.raises(UnknownTeamError):
        by_key("nfl", "GSW")
    assert lookup("nfl", "stats", "OAK").key == "LV"
    assert lookup("nba", "espn", "PHI").name != lookup("nfl", "espn", "PHI").name


def test_event_dates_are_eastern():
    assert kalshi_event_date("KXNCAAFGAME-26DEC29HOUORE") == date(2026, 12, 29)
    assert eastern_date(datetime(2026, 12, 30, 2, tzinfo=UTC)) == date(2026, 12, 29)
    with pytest.raises(ValueError):
        kalshi_event_date("KXNCAAF-27")


def _kalshi(bid_h="0.38", ask_h="0.39", bid_a="0.61", ask_a="0.63", last="0.38"):
    event = "KXNBAGAME-26DEC25SASNYK"
    return {"markets": [
        {"event_ticker": event, "ticker": f"{event}-NYK", "yes_bid_dollars": bid_h, "yes_ask_dollars": ask_h,
         "last_price_dollars": last, "open_interest_fp": "10"},
        {"event_ticker": event, "ticker": f"{event}-SAS", "yes_bid_dollars": bid_a, "yes_ask_dollars": ask_a,
         "last_price_dollars": "0.62", "open_interest_fp": "10"}]}


def _board(state="pre", ml=("+133", "-158")):
    odds = [{"provider": {"name": "DraftKings"},
             "moneyline": {"home": {"close": {"odds": ml[0]}}, "away": {"close": {"odds": ml[1]}}}}] if ml else []
    return {"events": [{"id": "1", "date": "2026-12-25T17:00Z", "status": {"type": {"state": state}}, "competitions": [
        {"neutralSite": False, "odds": odds, "competitors": [
            {"homeAway": "home", "id": "18"}, {"homeAway": "away", "id": "24"}]}]}]}


def _snap(board=None, kalshi=None):
    return mk.snapshot_games("nba", board or _board(), kalshi or _kalshi(), T0, T0, "test")


def test_snapshot_uses_kalshi_mid_then_falls_back_to_the_book():
    s = _snap()[0]
    assert s.home_key == "NY" and s.p_home_devig == pytest.approx(0.385 / (0.385 + 0.62))
    wide = _snap(kalshi=_kalshi(bid_h="0.20", ask_h="0.60"))[0]
    assert not wide.kalshi.usable and wide.p_home_devig == wide.dk_p_home_shin
    assert _snap(kalshi={"markets": []})[0].p_home_devig == pytest.approx(s.dk_p_home_shin)
    assert _snap(_board(ml=None), {"markets": []})[0].p_home_devig is None


def test_empty_kalshi_book_uses_last_trade_but_is_not_the_benchmark():
    s = _snap(kalshi=_kalshi(bid_h="0.0000", ask_h="1.0000", last="0.41"))[0]
    assert s.kalshi.p_home == pytest.approx(0.41 / (0.41 + 0.62)) and not s.kalshi.usable


def test_in_play_games_are_never_snapshotted():
    assert _snap(_board(state="in")) == []


def _hoops_board(*games):
    pre = {"type": {"state": "pre"}}
    return {"events": [{"id": str(i), "date": "2026-12-29T01:00Z", "status": pre, "competitions": [
        {"neutralSite": False, "odds": [], "competitors": [
            {"homeAway": s, "id": t, "team": {"id": t, **({"conferenceId": c} if c else {})}}
            for s, (t, c) in zip(("home", "away"), g, strict=True)]}]} for i, g in enumerate(games)]}


def test_ncaam_matches_kalshi_and_skips_lower_division_opponents():
    event = "KXNCAAMBGAME-26DEC28CORWASH"
    markets = [{"event_ticker": event, "ticker": f"{event}-{c}", "yes_bid_dollars": b, "yes_ask_dollars": a}
               for c, b, a in (("COR", "0.10", "0.12"), ("WASH", "0.88", "0.90"))]
    board = _hoops_board((("264", "7"), ("172", "12")), (("2172", "10"), ("99999", None)))
    snaps = mk.snapshot_games("ncaam", board, {"markets": markets}, T0, T0, "test")
    assert [s.game_uid for s in snaps] == ["ncaam-0"] and snaps[0].p_home_devig == pytest.approx(0.89)
    with pytest.raises(UnknownTeamError):  # a D-I team missing from the crosswalk is an error, never a silent skip
        mk.snapshot_games("ncaam", _hoops_board((("264", "7"), ("99999", "12"))), {"markets": []}, T0, T0, "test")


def test_kalshi_outage_stops_official_snapshots_but_not_dry_runs():
    def reply(request):
        if "kalshi" in request.url.host:
            return httpx.Response(403, json={"error": {"code": "ip_blocked"}})
        assert request.url.params["groups"] == "50"
        return httpx.Response(200, json=_hoops_board((("264", "7"), ("172", "12"))))

    client = httpx.Client(transport=httpx.MockTransport(reply))
    with pytest.raises(httpx.HTTPStatusError):
        mk.live_snapshots("2026-12-28", ("ncaam",), client)
    snap, = mk.live_snapshots("2026-12-28", ("ncaam",), client, require_kalshi=False)
    assert snap.source == "live_kalshi_unavailable:403" and snap.kalshi is None and snap.p_home_devig is None


def test_payload_hash_tracks_content():
    a, b, c = _snap()[0], _snap()[0], _snap(kalshi=_kalshi(bid_h="0.37"))[0]
    assert a.raw_sha256 == b.raw_sha256 and a.raw_sha256["kalshi"] != c.raw_sha256["kalshi"]
    assert a.raw_sha256["espn"] == c.raw_sha256["espn"] and len(a.raw_sha256["espn"]) == 64


def test_live_books_are_dropped_and_close_is_preferred():
    side = {"moneyLine": -120, "close": {"moneyLine": {"american": "-150"}},
            "team": {"$ref": "http://x/teams/18?lang=en"}}
    items = [{"provider": {"name": "ESPN BET"}, "homeTeamOdds": side, "awayTeamOdds": {"moneyLine": 130}},
             {"provider": {"name": "Caesars - Live Odds"}, "homeTeamOdds": side, "awayTeamOdds": {"moneyLine": 130}}]
    assert parse_items(1, "nba", items) == [
        {"sport": "nba", "game_id": 1, "book": "ESPN BET", "home_team_id": "18", "ml_home": -150, "ml_away": 130}]


@needs_feeds
def test_slate_and_kalshi_coverage():
    report = verify_coverage(ignore_codes=frozenset({"cfb:MTST", "cfb:SDST"}))  # FCS title game, out of scope
    assert report.complete, report
    assert report.slate_games == 147 and report.slate_matched == 78
    assert all(g.startswith("nba:") for g in report.slate_without_event)  # NBA lists only days ahead


@needs_feeds
def test_christmas_snapshots_have_both_markets():
    snaps = mk.saved_snapshots("2026-12-25", sports=("nfl", "nba"))
    assert len(snaps) == 8
    for s in snaps:
        assert s.kalshi and s.kalshi.usable and s.dk_p_home_shin
        assert abs(s.kalshi.p_home - s.dk_p_home_shin) < 0.05  # an inverted crosswalk would break this
