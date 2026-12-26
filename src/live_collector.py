"""Poll ESPN and Kalshi for frozen games, append to the DuckLake store and export ``live.json``.

    uv run python -m src.live_collector --date 2026-12-24 --loop 60 --export-site

Read-only against both APIs and unauthenticated. When Kalshi refuses (some networks get 403 ip_blocked) the run goes on
with the quote frozen in each receipt, labelled as frozen, and in-game edges are withheld rather than priced off it.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import time
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from ops.identity import git_transport
from src import paths, production
from src.ducklake_store import DEFAULT_STATE, LakeStore, market_tick
from src.live_wp import (
    CLOCKS,
    DISAGREEMENT_LIMIT,
    MIN_EDGE_CENTS,
    POSSESSION_FADE_SEC,
    QB_OUT_STATUSES,
    SIGMA_FLOOR,
    SPREAD_SIGMA_COEF,
    UNPROVEN_EDGE_HURDLE_CENTS,
    Edge,
    Gate,
    attribution,
    callout,
    effective_sigma,
    kalshi_executable_edge,
    live_win_prob,
    possession_points,
    pregame_margin,
    rung_spread,
    seconds_remaining,
)
from src.market import ESPN_LEAGUE, KALSHI_URL, american_to_implied, devig_shin, kalshi_quote, parse_kalshi
from src.score_v2 import load_results, model_label

SCHEMA = "holiday-gauntlet/live/v2"
REPLAYS = ("cfb-401874414", "nba-401910186")
LIVE_BRANCH = "live-data"
PRICED = "artifacts/backtest/production/priced_metrics.json"
CT = ZoneInfo("America/Chicago")
QUOTE_TTL = timedelta(seconds=180)
SUMMARY_URL = "https://site.api.espn.com/apis/site/v2/sports/{league}/summary"
ROSTER_URL = "https://site.api.espn.com/apis/site/v2/sports/{league}/teams/{team}/roster"
ROSTER_SPORTS = ("nfl", "cfb")
QB_OUT_GROUPS = frozenset({"injuredReserveOrOut", "suspended"})
CANDLES_URL = KALSHI_URL.removesuffix("/markets") + "/series/{series}/markets/{ticker}/candlesticks"
KALSHI_VENUES = ("kalshi", "kalshi_candle")
CAVEAT = ("Edge = model minus price, spread and fee. The live model uses fixed sigmas and is not yet backtested. "
          "ESPN's feed can trail Kalshi by a play, so an edge right after a score may only be our delay. "
          "A BUY pill is withheld when a QB is listed out, the sub-models split by more than 15 points, or the edge is "
          "under 5¢ while the model has no proven out-of-sample edge over the market.")


def _utc(value: str | datetime) -> datetime:
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt.astimezone(UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


# --- ESPN ------------------------------------------------------------------------------------------


def parse_plays(sport: str, summary: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Plays in game order with a non-decreasing wall clock. Football plays sit inside drives."""
    raw: list[dict[str, Any]] = list(summary.get("plays") or [])
    drives = summary.get("drives") or {}
    for drive in [*(drives.get("previous") or []), *([drives["current"]] if drives.get("current") else [])]:
        raw += drive.get("plays") or []
    espn = {str(w["playId"]): w["homeWinPercentage"] for w in summary.get("winprobability") or []}
    home_id = next((c["team"]["id"] for c in summary["header"]["competitions"][0]["competitors"]
                    if c["homeAway"] == "home"), None)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    clock_at: datetime | None = None
    for p in raw:
        if p["id"] in seen or not p.get("wallclock") or "homeScore" not in p:
            continue
        seen.add(p["id"])
        at = _utc(p["wallclock"])
        clock_at = max(at, clock_at) if clock_at else at
        end = p.get("end") or {}
        holder = None if p.get("scoringPlay") else (end.get("team") or {}).get("id")
        out.append({"ts": clock_at, "period": int(p["period"]["number"]), "clock": p["clock"]["displayValue"],
                    "home": int(p["homeScore"]), "away": int(p["awayScore"]),
                    "home_ball": None if holder is None else holder == home_id, "yards": end.get("yardsToEndzone"),
                    "text": p.get("text") or (p.get("type") or {}).get("text") or "", "espn": espn.get(str(p["id"]))})
    # ESPN sometimes stamps a play with a score that the next play takes back. No play may exceed a later score.
    for prev, following in zip(out[-2::-1], out[:0:-1], strict=True):
        prev["home"], prev["away"] = min(prev["home"], following["home"]), min(prev["away"], following["away"])
    return out


@dataclass(frozen=True)
class Status:
    state: str
    score: tuple[int, int] | None
    """(home, away)"""


def parse_status(summary: Mapping[str, Any]) -> Status:
    comp = summary["header"]["competitions"][0]
    side = {c["homeAway"]: int(c.get("score") or 0) for c in comp["competitors"]}
    kind = comp["status"]["type"]
    state = kind["state"] if kind["state"] != "post" or kind.get("completed", True) else "pre"  # postponed, not final
    return Status(state, None if state == "pre" else (side["home"], side["away"]))


def build_trace(doc: Mapping[str, Any], plays: Sequence[Mapping[str, Any]], final: bool,
                ticks: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Price every play from the frozen prior and join the latest Kalshi quote known at that moment."""
    sport, gid = doc["sport"], doc["game_id"]
    c, prior = CLOCKS[sport], doc["p_home"]["ensemble"]
    sigma = effective_sigma(c.sigma, rung_spread(doc["p_home"]))
    mu, times = pregame_margin(prior, sigma), [t["ts_utc"] for t in ticks]
    rows, last = [], prior
    for i, p in enumerate(plays):
        over = final and i == len(plays) - 1
        sec = 0.0 if over else seconds_remaining(sport, p["period"], p["clock"])
        diff = p["home"] - p["away"]
        ball = possession_points(sport, p["yards"], p["home_ball"], sec)
        wp = live_win_prob(mu, sigma, diff, sec, c.total_sec, ball, c.ot_sec)
        k = bisect_right(times, p["ts"]) - 1
        q = ticks[k] if k >= 0 and p["ts"] - times[k] <= QUOTE_TTL else None
        edge = kalshi_executable_edge(wp, q["yes_bid"], q["yes_ask"]).net_cents if q and not over else None
        rows.append({
            "game_id": gid, "ts_utc": p["ts"], "period": p["period"], "clock_display": p["clock"], "sec_remaining": sec,
            "home_score": p["home"], "away_score": p["away"],
            "possession": None if p["home_ball"] is None else doc["home"] if p["home_ball"] else doc["away"],
            "wp_prior": prior, "wp_live": round(wp, 6), "kalshi_bid": q["yes_bid"] if q else None,
            "kalshi_ask": q["yes_ask"] if q else None, "kalshi_mid": q["mid"] if q else None,
            "exec_edge_cents": edge,
            "leverage": round(wp - last, 6), "play_text": p["text"]})
        last = wp
    return rows


# --- Kalshi ----------------------------------------------------------------------------------------


class Kalshi:
    """Public market data. ``status`` says how the last call went and is shown on the page."""

    def __init__(self, http: httpx.Client) -> None:
        self.http, self.status = http, "not_polled"

    def _get(self, url: str, params: dict[str, Any]) -> dict[str, Any] | None:
        try:
            body: dict[str, Any] = self.http.get(url, params=params).raise_for_status().json()
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            self.status = "ip_blocked" if code == 403 and "ip_blocked" in exc.response.text else f"http_{code}"
            return None
        except (httpx.HTTPError, ValueError) as exc:
            self.status = type(exc).__name__
            return None
        self.status = "ok"
        return body

    @property
    def blocked(self) -> bool:
        return self.status in ("ip_blocked", "http_403", "http_429")

    def _sides(self, doc: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
        frozen = doc["market_snapshot"].get("kalshi")
        if not frozen:
            return None
        body = self._get(KALSHI_URL, {"event_ticker": frozen["event_ticker"]})
        for sides in parse_kalshi(doc["sport"], body).values() if body else ():
            if set(sides) == {doc["market_snapshot"]["home_key"], doc["market_snapshot"]["away_key"]}:
                return sides[doc["market_snapshot"]["home_key"]], sides[doc["market_snapshot"]["away_key"]]
        return None

    def quote(self, doc: Mapping[str, Any]) -> dict[str, Any] | None:
        sides = self._sides(doc)
        q = kalshi_quote(*sides) if sides else None
        if q is None or sides is None:
            return None
        volume = sides[0].get("volume_fp")
        return market_tick(doc["game_id"], datetime.now(UTC), "kalshi", q.bid_home, q.ask_home, q.p_home,
                           float(volume) if volume else None)

    def candles(self, doc: Mapping[str, Any], start: datetime, end: datetime) -> list[dict[str, Any]]:
        """One-minute closing bid and ask of the home contract, for games this collector did not watch live."""
        sides = self._sides(doc)
        if sides is None:
            return []
        ticker = sides[0]["ticker"]
        body = self._get(CANDLES_URL.format(series=ticker.split("-")[0], ticker=ticker),
                         {"start_ts": int(start.timestamp()), "end_ts": int(end.timestamp()), "period_interval": 1})
        out = []
        for c in (body or {}).get("candlesticks") or []:
            bid, ask = ((c.get(k) or {}).get("close_dollars") for k in ("yes_bid", "yes_ask"))
            if bid is not None and ask is not None:
                out.append(market_tick(doc["game_id"], datetime.fromtimestamp(c["end_period_ts"], UTC), "kalshi_candle",
                                       float(bid), float(ask), None, float(c.get("volume_fp") or 0)))
        return out


# --- collector -------------------------------------------------------------------------------------


class Collector:
    def __init__(self, store: LakeStore, http: httpx.Client, day: str, root: Path = paths.ROOT,
                 replays: Sequence[str] = REPLAYS) -> None:
        self.store, self.http, self.root, self.day = store, http, root, day
        self.kalshi = Kalshi(http)
        self.docs = store.backfill_official_receipts(root)
        self.targets = sorted((g for g, d in self.docs.items()
                               if _utc(d["start_utc"]).astimezone(CT).date().isoformat() == day),
                              key=lambda g: self.docs[g]["start_utc"])
        self.replays = [g for g in replays if g in self.docs and g not in self.targets]
        self.summaries: dict[str, dict[str, Any]] = {}
        self.errors: dict[str, str] = {}

    @property
    def games(self) -> list[str]:
        return [*self.targets, *self.replays]

    def state(self, gid: str) -> str:
        s = self.summaries.get(gid)
        return parse_status(s).state if s else "pre"

    def poll(self) -> None:
        self.kalshi.status = "not_polled"
        for gid in self.games:
            if self.state(gid) == "post":
                continue  # final and already stored
            doc = self.docs[gid]
            try:
                self.summaries[gid] = self.http.get(
                    SUMMARY_URL.format(league=ESPN_LEAGUE[doc["sport"]]),
                    params={"event": gid.split("-", 1)[1]}).raise_for_status().json()
                self.errors.pop(gid, None)
            except (httpx.HTTPError, ValueError) as exc:
                self.errors[gid] = type(exc).__name__
            self._store(gid)

    def _store(self, gid: str) -> None:
        doc, summary = self.docs[gid], self.summaries.get(gid)
        final = self.state(gid) == "post"
        if not final and not self.kalshi.blocked and (tick := self.kalshi.quote(doc)):
            self.store.append("raw_market_ticks", [tick])
        if summary is None:
            return
        if self.state(gid) == "pre":
            self._draftkings(gid, summary)
            if gid not in self.errors:
                self._record_qbs(doc)
        self._injuries(gid, summary)
        plays = parse_plays(doc["sport"], summary)
        if not plays:
            return
        if final and not self.kalshi.blocked and not self.ticks(gid, ("kalshi_candle",)):
            pad = timedelta(minutes=5)
            self.store.append("raw_market_ticks", self.kalshi.candles(doc, plays[0]["ts"] - pad, plays[-1]["ts"] + pad))
        trace = build_trace(doc, plays, final, self.ticks(gid))
        have = {self._key(r) for r in self.trace(gid)}
        self.store.append("live_pbp_wp_trace_v2", [r for r in trace if self._key(r) not in have])

    @staticmethod
    def _key(r: Mapping[str, Any]) -> tuple[Any, ...]:
        # A final 0:00 row is a different fact from the same play seen while the game was still open.
        return (_utc(r["ts_utc"]), r["period"], r["clock_display"], r["home_score"], r["away_score"], r["play_text"],
                r["sec_remaining"])

    def _draftkings(self, gid: str, summary: Mapping[str, Any]) -> None:
        for book in summary.get("pickcenter") or []:
            if "draft" not in str(book.get("provider", {}).get("name", "")).lower():
                continue
            with contextlib.suppress(KeyError, TypeError, ValueError):
                p = devig_shin(american_to_implied(book["homeTeamOdds"]["moneyLine"]),
                               american_to_implied(book["awayTeamOdds"]["moneyLine"]))
                self.store.append("raw_market_ticks", [{"game_id": gid, "ts_utc": datetime.now(UTC),
                                                        "venue": "draftkings", "vig_free_p": p}])
            return

    def _injuries(self, gid: str, summary: Mapping[str, Any]) -> None:
        """Store the report when it changes. Point impacts stay NULL: nothing here has estimated them."""
        now = {(t["team"]["abbreviation"], i["athlete"]["displayName"], i.get("status") or "")
               for t in summary.get("injuries") or [] for i in t.get("injuries") or []}
        if now and now != {(r["team"], r["player_name"], r["status"]) for r in self.injuries(gid)}:
            at = datetime.now(UTC)
            self.store.append("raw_injury_snapshots", [
                {"game_id": gid, "ts_utc": at, "team": t, "player_name": n, "status": s, "source": "espn"}
                for t, n, s in sorted(now)])

    def _record_qbs(self, doc: Mapping[str, Any]) -> None:
        """Capture both teams before kickoff. Missing coverage is an explicit unknown."""
        sport, gid, start = doc["sport"], doc["game_id"], _utc(doc["start_utc"])
        now = datetime.now(UTC)
        if sport not in ROSTER_SPORTS or now >= start:
            return
        last = self.store.rows("SELECT max(ts_utc) AS at_utc FROM lake.pregame_qb_reports WHERE game_id = ?", [gid])
        if last[0]["at_utc"] and now - last[0]["at_utc"] < QUOTE_TTL:
            return
        ruled_out = []
        complete = True
        for team in (doc["away"], doc["home"]):
            try:
                url = ROSTER_URL.format(league=ESPN_LEAGUE[sport], team=team.lower())
                roster = self.http.get(url).raise_for_status().json()
                seen = False
                for group in roster["athletes"]:
                    for player in group["items"]:
                        if player["position"]["abbreviation"] != "QB":
                            continue
                        status = player["status"]["name"]
                        flags = [i["status"] for i in player.get("injuries") or []] + [status]
                        reason = next((s for s in flags if s.lower() in QB_OUT_STATUSES), None)
                        if reason or group["position"] in QB_OUT_GROUPS:
                            ruled_out.append({"team": team, "name": player["displayName"],
                                              "status": reason or group["position"]})
                        seen = True
                complete = complete and seen
            except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError):
                complete = False
        observed = datetime.now(UTC)
        if observed < start:
            self.store.append("pregame_qb_reports", [{"game_id": gid, "ts_utc": observed, "complete": complete,
                                                      "ruled_out_json": json.dumps(ruled_out)}])

    def qb_report(self, doc: Mapping[str, Any], now: datetime) -> tuple[list[dict[str, str]], bool]:
        if doc["sport"] not in ROSTER_SPORTS:
            return [], True
        cutoff = min(now, _utc(doc["start_utc"]))
        rows = self.store.rows("SELECT * FROM lake.pregame_qb_reports WHERE game_id = ? AND ts_utc < ? "
                               "ORDER BY ts_utc DESC LIMIT 1", [doc["game_id"], cutoff])
        if not rows:
            return [], False
        row = rows[0]
        return json.loads(row["ruled_out_json"]), bool(row["complete"] and cutoff - row["ts_utc"] <= 2 * QUOTE_TTL)

    def gate(self, doc: Mapping[str, Any], now: datetime) -> Gate:
        out, known = self.qb_report(doc, now)
        backtest = self._backtest(doc["sport"], model_label(doc))
        return Gate(round(rung_spread(doc["p_home"]), 6), tuple(q["name"] for q in out),
                    bool(backtest and backtest["market_edge"]), qb_unknown=not known)

    # --- reads -------------------------------------------------------------------------------------

    def ticks(self, gid: str, venues: Sequence[str] = KALSHI_VENUES) -> list[dict[str, Any]]:
        marks = ", ".join("?" * len(venues))
        return self.store.rows(f"SELECT * FROM lake.raw_market_ticks WHERE game_id = ? AND venue IN ({marks}) "
                               "ORDER BY ts_utc", [gid, *venues])

    def trace(self, gid: str) -> list[dict[str, Any]]:
        return self.store.rows("SELECT * FROM lake.live_pbp_wp_trace_v2 WHERE game_id = ? "
                               "ORDER BY ts_utc, period, sec_remaining DESC", [gid])

    def injuries(self, gid: str) -> list[dict[str, Any]]:
        return self.store.rows("SELECT * FROM lake.raw_injury_snapshots WHERE game_id = ? "
                               "QUALIFY ts_utc = max(ts_utc) OVER () ORDER BY team, player_name", [gid])

    # --- export ------------------------------------------------------------------------------------

    def card(self, gid: str, now: datetime) -> dict[str, Any]:
        doc, summary = self.docs[gid], self.summaries.get(gid)
        sport, p = doc["sport"], doc["p_home"]
        c, snap = CLOCKS[sport], doc["market_snapshot"]
        sigma = effective_sigma(c.sigma, rung_spread(p))
        parts = attribution(p, doc["training"]["blend_weights"], sigma)
        qb_out, qb_known = self.qb_report(doc, now)
        backtest = self._backtest(sport, model_label(doc))
        gate = Gate(disagreement=parts["disagreement"], qb_out=tuple(f"{q['team']} {q['name']}" for q in qb_out),
                    market_edge=bool(backtest and backtest["market_edge"]), qb_unknown=not qb_known)
        plays = parse_plays(sport, summary) if summary else []
        status = parse_status(summary) if summary else Status("pre", None)
        final = status.state == "post"
        stored = {self._key(r)[:6]: r for r in self.trace(gid)}
        fresh = build_trace(doc, plays, final, [])  # order and state come from the feed, quotes from the store
        trace = [r | {k: stored.get(self._key(r)[:6], r)[k] for k in ("kalshi_bid", "kalshi_ask", "kalshi_mid")}
                 for r in fresh]
        ticks = self.ticks(gid)
        latest = ticks[-1] if ticks else None
        frozen = snap.get("kalshi")
        quote: dict[str, Any] | None = None
        if latest and not final and now - latest["ts_utc"] <= QUOTE_TTL:
            quote = {"kind": "live", "bid": latest["yes_bid"], "ask": latest["yes_ask"], "p": latest["vig_free_p"],
                     "ts": _iso(latest["ts_utc"])}
        elif frozen:
            quote = {"kind": "frozen", "bid": frozen["bid_home"], "ask": frozen["ask_home"], "p": frozen["p_home"],
                     "ts": _iso(_utc(snap["captured_at_utc"]))}
        wp = trace[-1]["wp_live"] if trace else p["ensemble"]
        in_play = status.state == "in"
        pregame_edge = (kalshi_executable_edge(p["ensemble"], frozen["bid_home"], frozen["ask_home"], gate)
                        if frozen else None)
        edge: Edge | None = pregame_edge
        if quote and quote["kind"] == "live":
            edge = kalshi_executable_edge(wp, quote["bid"], quote["ask"], gate)
        elif in_play:
            edge = None
        order = sorted(range(len(trace)), key=lambda i: -abs(trace[i]["leverage"]))[:5]
        top = order[0] if order else None
        lag = None
        if top is not None and trace[top]["kalshi_mid"] is not None:
            after = next((t for t in ticks if t["ts_utc"] > trace[top]["ts_utc"]), None)
            lag = 100 * (after["mid"] - trace[top]["kalshi_mid"]) if after else None
        p_kalshi = quote["p"] if quote and status.state == "pre" else frozen["p_home"] if frozen else None
        swing = trace[top] if top is not None else None
        text = callout(sport, status.state, doc["home"], doc["away"], p, swing, wp, edge, p_kalshi, status.score, lag)
        return {
            "game_id": gid, "sport": sport, "model_version": model_label(doc), "state": status.state,
            "score": status.score, "start_utc": _iso(_utc(doc["start_utc"])),
            "home": doc["home"], "away": doc["away"], "home_name": doc["home_name"], "away_name": doc["away_name"],
            "neutral": doc["neutral_site"], "frozen_at_utc": _iso(_utc(doc["frozen_at_utc"])),
            "tag": f"freeze/{gid}", "sha256": self._sha(gid), "p_home": p, "mu": parts["mu"], "sigma": sigma,
            "sigma_base": c.sigma, "period_label": c.period_label, "periods": c.periods,
            "waterfall": parts["steps"], "disagreement": parts["disagreement"], "wp_now": wp, "quote": quote,
            "dk_p": snap["dk_p_home_shin"], "edge": _edge(edge), "pregame_edge": _edge(pregame_edge),
            "callout": text,
            "injuries": [{"team": i["team"], "name": i["player_name"], "status": i["status"]}
                         for i in self.injuries(gid)],
            "qb_out": qb_out, "qb_unknown": not qb_known,
            "grade": _grade(trace, [e["espn"] for e in plays], status.score) if final else None,
            "top_plays": order,
            "kalshi_series": [[int(t["ts_utc"].timestamp()), t["yes_bid"], t["yes_ask"]] for t in ticks],
            "trace": [_trace_point(r, e, sport, c.total_sec, c.ot_sec) for r, e in zip(trace, plays, strict=True)],
            "backtest": backtest, "feed_error": self.errors.get(gid),
        }

    def _backtest(self, sport: str, version: str) -> dict[str, Any] | None:
        """Model and market Brier on the same priced games, so the BSS shown can be checked by hand."""
        m = json.loads((self.root / PRICED).read_text())[sport]
        if version not in m:
            return None
        return {"games": m["games"], "brier": round(m[version]["brier"], 6), "bss": round(m[version]["bss"], 6),
                "market_brier": round(m["market"]["brier"], 6),
                "market_edge": production.market_edge_proven(self.root, sport, version)}

    def _sha(self, gid: str) -> str:
        rows = self.store.rows("SELECT receipt_sha256 FROM lake.freeze_receipts WHERE game_id = ?", [gid])
        return str(rows[0]["receipt_sha256"])

    def payload(self, only_targets: bool = False) -> dict[str, Any]:
        now = datetime.now(UTC)
        return {
            "schema": SCHEMA, "generated_at_utc": _iso(now), "date": self.day, "kalshi_status": self.kalshi.status,
            "caveat": CAVEAT, "live_branch": LIVE_BRANCH, "quote_ttl_sec": int(QUOTE_TTL.total_seconds()),
            "params": {"sigma_floor": SIGMA_FLOOR, "min_edge_cents": MIN_EDGE_CENTS,
                       "possession_fade_sec": POSSESSION_FADE_SEC, "disagreement_limit": DISAGREEMENT_LIMIT,
                       "unproven_hurdle_cents": UNPROVEN_EDGE_HURDLE_CENTS, "spread_sigma_coef": SPREAD_SIGMA_COEF},
            "lake": self._lake(),
            "ledger": paper_ledger(self.docs, load_results(self.root / "scores" / "results.csv"),
                                   {g: self.gate(d, now) for g, d in self.docs.items()}),
            "cards": [self.card(g, now) for g in (self.targets if only_targets else self.games)],
        }

    def _lake(self) -> dict[str, Any]:
        """Catalog facts, plus one time-travel query run against the lake just now."""
        snaps = self.store.snapshots()
        counts = {t: self.store.rows(f"SELECT count(*) n FROM lake.{t}")[0]["n"]
                  for t in ("live_pbp_wp_trace_v2", "raw_market_ticks", "freeze_receipts", "raw_injury_snapshots")}
        out: dict[str, Any] = {**self.store.versions(), "snapshots": len(snaps), "rows": counts}
        first = self.store.con.execute(
            "SELECT min(snapshot_id) FROM ducklake_table_insertions('lake', 'main', 'live_pbp_wp_trace_v2', 0, ?)",
            [snaps[-1][0]]).fetchone()
        if first and first[0] is not None:
            at = next(t for i, t in snaps if i == first[0])
            out["time_travel"] = {
                "sql": ("SELECT count(*) FROM lake.live_pbp_wp_trace_v2 "
                        f"AT (TIMESTAMP => TIMESTAMPTZ '{at.isoformat()}')"),
                "rows_then": len(self.store.query_as_of("live_pbp_wp_trace_v2", at)),
                "rows_now": counts["live_pbp_wp_trace_v2"]}
        return out

    def export_site(self, site: Path) -> Path:
        out = site / "data" / "live.json"
        write_json(out, self.payload())
        for gid in self.games:
            if self.state(gid) == "post":
                self.store.export_parquet("live_pbp_wp_trace_v2", gid, site / "data" / "replay" / f"{gid}.parquet")
        return out


def _edge(e: Edge | None) -> dict[str, Any] | None:
    if e is None:
        return None
    return {"side": e.side, "net": e.net_cents, "price": e.price, "fee": e.fee_cents, "pill": e.pill,
            "reason": e.reason}


def _trace_point(r: Mapping[str, Any], play: Mapping[str, Any], sport: str, total: float, ot: float) -> list[Any]:
    """[t, share left, home, away, ball pts, wp, espn wp, period, clock, swing, bid, ask, text]; share -1 = over."""
    sec, diff = r["sec_remaining"], r["home_score"] - r["away_score"]
    share = -1 if sec <= 0 and diff else round((sec or ot) / total, 6)
    ball = possession_points(sport, play["yards"], play["home_ball"], sec)
    return [int(r["ts_utc"].timestamp()), share, r["home_score"], r["away_score"], round(ball, 3),
            round(r["wp_live"], 4), play["espn"], r["period"], r["clock_display"], round(r["leverage"], 4),
            r["kalshi_bid"], r["kalshi_ask"], r["play_text"][:140]]


def _grade(trace: Sequence[Mapping[str, Any]], espn: Sequence[float | None],
           score: Sequence[int] | None) -> dict[str, Any] | None:
    """Mean Brier over the plays before the last one. Plays in one game are not independent: this is one data point."""
    if not score or len(trace) < 2 or score[0] == score[1]:
        return None
    y = float(score[0] > score[1])
    pairs = [(r["wp_live"], e) for r, e in zip(trace[:-1], espn[:-1], strict=True) if e is not None]
    n = max(len(pairs), 1)
    return {"plays": len(pairs), "live_brier": round(sum((p - y) ** 2 for p, _ in pairs) / n, 4),
            "espn_brier": round(sum((e - y) ** 2 for _, e in pairs) / n, 4)}


def paper_ledger(docs: Mapping[str, Mapping[str, Any]], results: Mapping[str, Mapping[str, Any]],
                 gates: Mapping[str, Gate] | None = None) -> dict[str, Any]:
    """Every settled freeze's gated pre-game signal at one contract, so the replays are not a hand-picked sample."""
    out: dict[str, Any] = {"settled": 0, "signals": 0, "wins": 0, "net_cents": 0.0}
    for gid, doc in docs.items():
        r, k = results.get(gid), doc["market_snapshot"].get("kalshi")
        if not r or r["status"] != "FINAL" or not k:
            continue
        out["settled"] += 1
        gate = gates[gid] if gates and gid in gates else Gate(disagreement=round(rung_spread(doc["p_home"]), 6),
                                                             qb_unknown=doc["sport"] in ROSTER_SPORTS)
        e = kalshi_executable_edge(doc["p_home"]["ensemble"], k["bid_home"], k["ask_home"], gate)
        if e.side == "PASS" or e.price is None or e.fee_cents is None:
            continue
        won = (float(r["home_score"]) > float(r["away_score"])) == (e.side == "BUY_HOME")
        out["signals"] += 1
        out["wins"] += won
        out["net_cents"] = round(out["net_cents"] + 100 * (won - e.price) - e.fee_cents, 2)
    return out


def write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Replace the file in one step, so a reader never sees half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n")
    tmp.replace(path)


def publish(root: Path, payload: Mapping[str, Any], remote: str = "origin") -> str:
    """Commit ``live.json`` to the ``live-data`` branch and push it. The working tree and index are not touched.

    Uses the non-admin machine deploy key when ``HG_OPS_DEPLOY_KEY`` is set (ops/IDENTITY.md).
    """
    remote_url, git_env = git_transport(root, remote)
    full_env = {**os.environ, **git_env}

    def git(*args: str, data: bytes | None = None) -> str:
        return subprocess.run(["git", *args], cwd=root, input=data, capture_output=True, check=True,
                              timeout=60, env=full_env).stdout.decode().strip()

    ref = f"refs/heads/{LIVE_BRANCH}"
    parent = (git("ls-remote", remote_url, ref).split() or [""])[0]
    if parent:
        git("fetch", "-q", "--no-tags", "--depth=1", remote_url, ref)
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
    blob = git("hash-object", "-w", "--stdin", data=body)
    tree = git("mktree", data=f"100644 blob {blob}\tlive.json\n".encode())
    commit = git("commit-tree", tree, *(["-p", parent] if parent else []), "-m", f"live {payload['generated_at_utc']}")
    git("push", "-q", remote_url, f"{commit}:{ref}")
    return commit


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", default=datetime.now(CT).date().isoformat(), help="game date in Central Time")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="poll once (default)")
    mode.add_argument("--loop", type=int, metavar="SEC", help="poll every SEC seconds until every game is final")
    ap.add_argument("--export-site", action="store_true", help="write site/data/live.json and replay Parquet files")
    ap.add_argument("--publish", action="store_true", help=f"also push live.json to the {LIVE_BRANCH} branch")
    ap.add_argument("--seed-dec23-replays", action=argparse.BooleanOptionalAction, default=True,
                    help="include the two Dec 23 replays (default: on)")
    ap.add_argument("--state-dir", type=Path, default=DEFAULT_STATE)
    args = ap.parse_args()
    if args.loop is not None and args.loop < 15:
        ap.error("--loop must be at least 15 seconds")

    with LakeStore(args.state_dir) as store, httpx.Client(timeout=20) as http:
        col = Collector(store, http, args.date, replays=REPLAYS if args.seed_dec23_replays else ())
        cycle = 0
        try:
            while True:
                began = time.monotonic()
                col.poll()
                states = {g: col.state(g) for g in col.targets}
                if args.export_site:
                    col.export_site(paths.ROOT / "site")
                done = all(s == "post" for s in states.values())
                # A pre-game page needs a refresh every few minutes; a live one needs every poll.
                if args.publish and (done or cycle % 5 == 0 or "in" in states.values()):
                    try:
                        publish(paths.ROOT, col.payload(only_targets=True))
                    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                        print("publish failed:", (exc.stderr or b"").decode(errors="replace").strip()[:200], flush=True)
                print(f"{datetime.now(CT):%H:%M:%S} CT  kalshi={col.kalshi.status}  "
                      + "  ".join(f"{col.docs[g]['away']}@{col.docs[g]['home']}:{s}" for g, s in states.items())
                      + (f"  errors={col.errors}" if col.errors else ""), flush=True)
                cycle += 1
                if args.loop is None or done:
                    break
                time.sleep(max(1.0, args.loop - (time.monotonic() - began)))
        except KeyboardInterrupt:
            print("stopped")
        store.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
