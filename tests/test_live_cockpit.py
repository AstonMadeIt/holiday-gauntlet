"""Live cockpit: DuckLake store, live win probability, executable edge and the collector with fake APIs."""

from __future__ import annotations

import json
import math
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from src import paths
from src.ducklake_store import SCHEMA, LakeStore
from src.live_collector import Collector, build_trace, parse_plays, publish
from src.live_wp import (
    CLOCKS,
    RUNGS,
    Gate,
    attribution,
    effective_sigma,
    kalshi_executable_edge,
    kalshi_taker_fee,
    live_win_prob,
    possession_points,
    pregame_margin,
    rung_spread,
    seconds_remaining,
)

GAME = "cfb-401874415"  # WYO @ TULN: Kalshi 49/50, ensemble .581579


@pytest.fixture
def store(tmp_path: Path):
    with LakeStore(tmp_path / "lake") as s:
        yield s


# --- store -----------------------------------------------------------------------------------------


def test_catalog_is_ducklake_on_sqlite(store: LakeStore) -> None:
    assert (store.state_dir / "gauntlet_catalog.sqlite").read_bytes().startswith(b"SQLite format 3")
    assert store.versions()["ducklake_format"].startswith("1.")
    found = store.rows("SELECT table_name FROM duckdb_tables() WHERE database_name = 'lake'")
    tables = {r["table_name"] for r in found}
    assert set(SCHEMA) <= tables


def test_time_travel_by_timestamp_and_version(store: LakeStore) -> None:
    def tick(second: int) -> dict[str, Any]:
        return {"game_id": "g", "ts_utc": datetime(2026, 12, 24, 20, 0, second, tzinfo=UTC), "venue": "kalshi"}

    store.append("raw_market_ticks", [tick(1)])
    version, at = store.snapshots()[-1]
    store.append("raw_market_ticks", [tick(2), tick(3)])
    store.con.execute("DELETE FROM lake.raw_market_ticks WHERE ts_utc = TIMESTAMPTZ '2026-12-24 20:00:01+00'")
    now = store.rows("SELECT ts_utc FROM lake.raw_market_ticks")
    assert sorted(r["ts_utc"].second for r in now) == [2, 3]
    assert [r["ts_utc"].second for r in store.query_as_of("raw_market_ticks", at)] == [1]
    assert [r["ts_utc"].second for r in store.query_at_version("raw_market_ticks", version)] == [1]
    with pytest.raises(ValueError, match="timezone"):
        store.query_as_of("raw_market_ticks", datetime(2026, 12, 24))
    with pytest.raises(ValueError, match="unknown table"):
        store.query_as_of("raw_market_ticks; DROP", at)


def test_append_rejects_unknown_columns_and_flush_writes_parquet(store: LakeStore) -> None:
    with pytest.raises(ValueError, match="unknown columns"):
        store.append("raw_market_ticks", [{"game_id": "g", "price": 1}])
    store.append("raw_market_ticks", [{"game_id": "g", "venue": "kalshi"}])
    store.flush()
    assert list(store.data_path.rglob("*.parquet"))
    assert len(store.rows("SELECT * FROM lake.raw_market_ticks")) == 1


def test_backfill_loads_verified_receipts_once(store: LakeStore) -> None:
    docs = store.backfill_official_receipts()
    snapshots = len(store.snapshots())
    store.backfill_official_receipts()
    assert len(store.snapshots()) == snapshots  # nothing new, so nothing written
    rows = {r["game_id"]: r for r in store.rows("SELECT * FROM lake.freeze_receipts")}
    assert set(rows) == set(docs) and len(docs) >= 11
    settled = json.loads((paths.ROOT / "scores" / "settlements.jsonl").read_text().splitlines()[0])
    row = rows[settled["game_id"]]
    assert row["ens_brier"] == pytest.approx(settled["scores"]["r5_ensemble"]["brier"], abs=1e-6)
    assert row["mkt_brier"] == pytest.approx(settled["scores"]["market"]["brier"], abs=1e-6)
    assert row["receipt_sha256"] == settled["sha256"]


# --- win probability -------------------------------------------------------------------------------


@pytest.mark.parametrize("sport", list(CLOCKS))
@pytest.mark.parametrize("p", [0.03, 0.378367, 0.5, 0.581579, 0.97])
def test_kickoff_recovers_the_frozen_probability(sport: str, p: float) -> None:
    c = CLOCKS[sport]
    assert live_win_prob(pregame_margin(p, c.sigma), c.sigma, 0, c.total_sec, c.total_sec) == pytest.approx(p, abs=1e-9)


@pytest.mark.parametrize("sport", list(CLOCKS))
def test_final_whistle_and_score_monotonicity(sport: str) -> None:
    c = CLOCKS[sport]
    assert live_win_prob(-20, c.sigma, 1, 0, c.total_sec) == 1.0
    assert live_win_prob(20, c.sigma, -1, 0, c.total_sec) == 0.0
    assert 0.5 < live_win_prob(3, c.sigma, 0, 0, c.total_sec) < 0.6  # tied at 0:00 goes to overtime
    for sec in (c.total_sec, c.total_sec / 2, 60, 1):
        probs = [live_win_prob(2.0, c.sigma, d, sec, c.total_sec) for d in range(-30, 31)]
        assert probs == sorted(probs) and all(0 <= p <= 1 for p in probs)


def test_clock_and_possession() -> None:
    assert seconds_remaining("nfl", 1, "15:00") == 3600
    assert seconds_remaining("nba", 4, "45.3") == pytest.approx(45.3)
    assert seconds_remaining("ncaam", 2, "20:00") == 1200
    assert seconds_remaining("nba", 5, "2:00") == 120
    assert possession_points("nfl", 50, True, 1800) == 3 == -possession_points("nfl", 50, False, 1800)
    assert possession_points("nfl", 5, True, 10) < 0.3  # no time left to use the field position
    assert possession_points("nba", 50, True, 1800) == 0


# --- edge ------------------------------------------------------------------------------------------


def test_fee_rounds_up_to_the_cent() -> None:
    assert kalshi_taker_fee(0.5) == 0.02  # 1.75 cents
    assert kalshi_taker_fee(0.05) == 0.01  # 0.3325 cents
    assert kalshi_taker_fee(0.5) == math.ceil(0.07 * 0.25 * 100) / 100


def test_edge_pays_the_spread_and_the_fee() -> None:
    home = kalshi_executable_edge(0.581579, 0.49, 0.50)
    assert (home.side, home.pill) == ("BUY_HOME", "+6.2¢ BUY HOME")
    assert home.net_cents == pytest.approx(58.1579 - 50 - 2)
    away = kalshi_executable_edge(0.540113, 0.59, 0.60)
    assert away.side == "BUY_AWAY" and away.net_cents == pytest.approx(45.9887 - 41 - 2)
    # A 2-cent gap to the mid is not an edge once the ask and fee are paid.
    assert kalshi_executable_edge(0.52, 0.49, 0.51).pill == "Tight — Pass"
    assert kalshi_executable_edge(0.9, 0.0, 1.0).side == "PASS"  # empty book


def test_attribution_adds_up_to_the_ensemble_margin() -> None:
    doc = json.loads((paths.ROOT / "freeze" / f"{GAME}.json").read_text())
    parts = attribution(doc["p_home"], doc["training"]["blend_weights"], 16.5)
    want = pregame_margin(doc["p_home"]["ensemble"], 16.5)
    assert sum(s["pts"] for s in parts["steps"]) == pytest.approx(want, abs=0.01)
    assert [s["id"] for s in parts["steps"]] == ["home", *RUNGS, "residual"]


# --- collector -------------------------------------------------------------------------------------


def _summary(state: str, plays: list[tuple[int, str, int, int]], at: datetime) -> dict[str, Any]:
    """Football summary; each play is (period, clock, home, away), one minute apart and ending at ``at``."""
    drive = [{"id": str(i), "period": {"number": q}, "clock": {"displayValue": clock}, "homeScore": h, "awayScore": a,
              "text": f"play {i}", "wallclock": (at - timedelta(minutes=len(plays) - 1 - i)).isoformat(),
              "end": {"team": {"id": "2655"}, "yardsToEndzone": 50}} for i, (q, clock, h, a) in enumerate(plays)]
    score = plays[-1][2:] if plays else (0, 0)
    return {"header": {"competitions": [{"status": {"type": {"state": state}}, "competitors": [
                {"homeAway": "home", "team": {"id": "2655"}, "score": str(score[0])},
                {"homeAway": "away", "team": {"id": "2751"}, "score": str(score[1])}]}]},
            "drives": {"previous": [], "current": {"plays": drive}}}


def _client(summary: dict[str, Any], kalshi: httpx.Response) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        return kalshi if "kalshi" in request.url.host else httpx.Response(200, json=summary)

    return httpx.Client(transport=httpx.MockTransport(handle))


def _book(bid: float, ask: float) -> httpx.Response:
    def side(team: str, b: float, a: float) -> dict[str, Any]:
        event = "KXNCAAFGAME-26DEC24WYOTULN"
        return {"ticker": f"{event}-{team}", "event_ticker": event, "yes_bid_dollars": str(b),
                "yes_ask_dollars": str(a), "last_price_dollars": str(b), "volume_fp": "10"}

    return httpx.Response(200, json={"markets": [side("TULN", bid, ask), side("WYO", 1 - ask, 1 - bid)]})


BLOCKED = httpx.Response(403, json={"error": {"code": "ip_blocked"}})
PLAYS = [(1, "15:00", 0, 0), (1, "10:00", 7, 0), (2, "10:00", 7, 3)]


def _run(store: LakeStore, summary: dict[str, Any], kalshi: httpx.Response) -> tuple[Collector, dict[str, Any]]:
    col = Collector(store, _client(summary, kalshi), "2026-12-24", replays=())
    assert GAME in col.targets
    col.targets = [GAME]
    col.poll()
    payload = col.payload()
    json.dumps(payload, allow_nan=False)
    return col, payload["cards"][0]


def test_blocked_kalshi_withholds_the_in_game_edge(store: LakeStore) -> None:
    col, card = _run(store, _summary("in", PLAYS, datetime.now(UTC)), BLOCKED)
    assert col.kalshi.status == "ip_blocked"
    assert card["state"] == "in" and card["edge"] is None and card["quote"]["kind"] == "frozen"
    assert card["pregame_edge"]["reason"] == "disagreement"
    assert "no fresh Kalshi quote" in card["callout"]


def test_blocked_kalshi_uses_the_frozen_quote_before_kickoff(store: LakeStore) -> None:
    _, card = _run(store, _summary("pre", [], datetime.now(UTC)), BLOCKED)
    assert card["quote"]["kind"] == "frozen" and card["edge"]["reason"] == "disagreement" and card["trace"] == []


def test_live_quote_prices_the_edge_and_repolling_adds_no_duplicate_plays(store: LakeStore) -> None:
    col, card = _run(store, _summary("in", PLAYS, datetime.now(UTC)), _book(0.55, 0.57))
    assert card["quote"]["kind"] == "live" and card["score"] == (7, 3)
    want = kalshi_executable_edge(card["wp_now"], 0.55, 0.57)
    assert card["edge"]["net"] == want.net_cents and card["edge"]["reason"] == "disagreement"
    col.poll()
    assert len(col.trace(GAME)) == len(PLAYS)
    assert len(col.ticks(GAME)) == 2


def test_score_that_espn_takes_back_is_not_a_swing() -> None:
    glitch = [(2, "1:00", 16, 3), (3, "15:00", 16, 10), (3, "14:54", 16, 3), (3, "12:20", 16, 10)]
    plays = parse_plays("cfb", _summary("in", glitch, datetime.now(UTC)))
    assert [p["away"] for p in plays] == [3, 3, 3, 10]


def test_final_play_settles_the_trace() -> None:
    doc = json.loads((paths.ROOT / "freeze" / f"{GAME}.json").read_text())
    plays = parse_plays("cfb", _summary("post", [*PLAYS, (4, "0:12", 10, 13)], datetime.now(UTC)))
    trace = build_trace(doc, plays, True, [])
    sigma = effective_sigma(16.5, rung_spread(doc["p_home"]))
    want = live_win_prob(pregame_margin(0.581579, sigma), sigma, 0, 3600, 3600, 3.0)
    assert trace[0]["wp_live"] == pytest.approx(want, abs=1e-6)
    assert trace[-1]["wp_live"] == 0.0


def test_publish_appends_to_the_data_branch_only(tmp_path: Path) -> None:
    def git(*args: str, cwd: Path) -> str:
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    remote, work = tmp_path / "remote.git", tmp_path / "work"
    git("init", "-q", "--bare", str(remote), cwd=tmp_path)
    git("init", "-q", str(work), cwd=tmp_path)
    git("config", "user.email", "t@example.com", cwd=work)
    git("config", "user.name", "t", cwd=work)
    git("remote", "add", "origin", str(remote), cwd=work)
    for i in range(2):
        publish(work, {"generated_at_utc": str(i)})
    assert git("rev-list", "--count", "live-data", cwd=remote) == "2"
    assert git("branch", "--format=%(refname:short)", cwd=remote) == "live-data"
    assert json.loads(git("show", "live-data:live.json", cwd=remote)) == {"generated_at_utc": "1"}
    assert git("status", "--short", cwd=work) == ""


def test_gate_boundaries_and_missing_qb_report() -> None:
    assert Gate(qb_out=("QB1",)).block(11)[0] == "qb_out"
    assert Gate(disagreement=0.150001).block(8)[0] == "disagreement"
    assert Gate(disagreement=0.15).block(5) is None
    assert Gate().block(4.999)[0] == "model_gap"
    assert Gate(market_edge=True).block(3) is None
    assert Gate(qb_unknown=True).block(11)[0] == "qb_unknown"


def test_roster_evidence_is_captured_before_kickoff(store: LakeStore) -> None:
    now = datetime.now(UTC)
    roster = {"athletes": [{"position": "offense", "items": [
        {"position": {"abbreviation": "QB"}, "status": {"name": "Active"},
         "displayName": "Test QB", "injuries": [{"status": "Out"}]}]}]}
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=roster))) as http:
        col = Collector(store, http, "2026-12-24", replays=())
        doc = dict(col.docs[GAME], start_utc=(now + timedelta(minutes=2)).isoformat())
        col._record_qbs(doc)
        assert col.qb_report(doc, now) == ([], False)
        out, known = col.qb_report(doc, now + timedelta(days=1))
        assert known and {q["team"] for q in out} == {doc["home"], doc["away"]}
        assert col.qb_report(dict(doc, start_utc=now.isoformat()), now + timedelta(days=1)) == ([], False)
