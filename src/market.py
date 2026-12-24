"""Read-only market benchmark: Kalshi order book mids and sportsbook moneylines, de-vigged.

Nothing here may reach a model. ``features.assert_feature_columns`` rejects market-named inputs, and
no training code imports a price. Prices are used for scoring and are embedded in receipts.

Benchmark definition, fixed in advance:

* sportsbook: Shin de-vig of the two-way moneyline (median across books for history);
* Kalshi: mid of each side's yes bid/ask, normalised over the two sides, used only when both
  spreads are at most ``MAX_KALSHI_SPREAD``;
* ``p_home_devig``: Kalshi when usable, otherwise the sportsbook. Both are always recorded.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import polars as pl
from scipy.optimize import brentq

from src import paths
from src.team_xref import (
    SERIES,
    SPORTS,
    TEAMS,
    EventKey,
    Sport,
    UnknownTeamError,
    eastern_date,
    kalshi_event_date,
    lookup,
)
from src.telemetry import canonical_json, sha256_bytes

KALSHI_URL = "https://external-api.kalshi.com/trade-api/v2/markets"
ESPN_URL = "https://site.api.espn.com/apis/site/v2/sports/{league}/scoreboard"
ESPN_LEAGUE: dict[Sport, str] = {
    "nfl": "football/nfl", "nba": "basketball/nba", "cfb": "football/college-football",
    "ncaam": "basketball/mens-college-basketball"}
ESPN_GROUPS: dict[Sport, int] = {"cfb": 80, "ncaam": 50}
"""ESPN shows only ranked teams for college sports unless asked for the whole division."""
MAX_KALSHI_SPREAD = 0.10


# --- odds maths ------------------------------------------------------------------------------------


def american_to_implied(odds: int | float | str) -> float:
    """Implied probability of an American price, vig included. ``+150 -> 0.4``, ``-150 -> 0.6``."""
    text = str(odds).strip().upper()
    value = 100.0 if text in {"EVEN", "EV"} else float(text)
    if not math.isfinite(value) or abs(value) < 100:
        raise ValueError(f"invalid American odds {odds!r}")
    return 100.0 / (value + 100.0) if value > 0 else -value / (-value + 100.0)


def american_to_decimal(odds: int | float | str) -> float:
    return 1.0 / american_to_implied(odds)


def _check(home: float, away: float) -> None:
    if not (0 < home < 1 and 0 < away < 1):
        raise ValueError(f"implied probabilities must be in (0, 1): {home}, {away}")


def devig_multiplicative(home: float, away: float) -> float:
    """Scale both sides to sum to one."""
    _check(home, away)
    return home / (home + away)


def devig_power(home: float, away: float) -> float:
    """Find k with ``home**k + away**k == 1``; corrects favourite-longshot bias."""
    _check(home, away)
    k = brentq(lambda x: home**x + away**x - 1.0, 1e-3, 100.0, xtol=1e-14)
    return float(home**k)


def _shin_side(q: float, booksum: float, z: float) -> float:
    return (math.sqrt(z * z + 4 * (1 - z) * q * q / booksum) - z) / (2 * (1 - z))


def devig_shin(home: float, away: float) -> float:
    """Shin (1993): treat the overround as protection against a share ``z`` of insider money."""
    _check(home, away)
    total = home + away
    if total <= 1.0 + 1e-12:  # no overround, so there is nothing for Shin to explain
        return home / total
    z = brentq(lambda s: _shin_side(home, total, s) + _shin_side(away, total, s) - 1.0, 0.0, 0.999, xtol=1e-14)
    p = _shin_side(home, total, z)
    return p / (p + _shin_side(away, total, z))


DEVIG: dict[str, Callable[[float, float], float]] = {
    "multiplicative": devig_multiplicative, "power": devig_power, "shin": devig_shin}


# --- snapshots -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class KalshiQuote:
    event_ticker: str
    bid_home: float
    ask_home: float
    bid_away: float
    ask_away: float
    last_home: float | None
    open_interest: float
    p_home: float
    max_spread: float

    @property
    def usable(self) -> bool:
        return self.max_spread <= MAX_KALSHI_SPREAD + 1e-9


@dataclass(frozen=True)
class MarketSnapshot:
    """One game's benchmark at ``captured_at_utc``. Read-only."""

    game_uid: str
    sport: str
    start_utc: datetime
    captured_at_utc: datetime
    home_key: str
    away_key: str
    neutral: bool
    dk_ml_home: int | None
    dk_ml_away: int | None
    dk_p_home_mult: float | None
    dk_p_home_power: float | None
    dk_p_home_shin: float | None
    kalshi: KalshiQuote | None
    p_home_devig: float | None
    source: str
    raw_sha256: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["start_utc"], out["captured_at_utc"] = self.start_utc.isoformat(), self.captured_at_utc.isoformat()
        return out


def _dollars(market: dict[str, Any], name: str) -> float | None:
    raw = market.get(name)
    return None if raw in (None, "") else float(raw)


def _mid(market: dict[str, Any]) -> tuple[float, float, float] | None:
    """(bid, ask, mid); falls back to the last trade only when the book is one-sided or empty."""
    bid, ask = _dollars(market, "yes_bid_dollars") or 0.0, _dollars(market, "yes_ask_dollars") or 1.0
    if bid > 0 and 0 < ask < 1 and ask >= bid:
        return bid, ask, (bid + ask) / 2
    last = _dollars(market, "last_price_dollars")
    return (bid, ask, last) if last and 0 < last < 1 else None


def parse_kalshi(sport: Sport, payload: dict[str, Any]) -> dict[EventKey, dict[str, dict[str, Any]]]:
    """Index game-winner markets by (ET date, {team keys}) -> team key -> market. Skips unknown teams."""
    events: dict[str, dict[str, dict[str, Any]]] = {}
    for market in payload["markets"]:
        try:
            key = lookup(sport, "kalshi", market["ticker"].rsplit("-", 1)[-1]).key
        except UnknownTeamError:
            continue
        events.setdefault(market["event_ticker"], {})[key] = market
    out: dict[EventKey, dict[str, dict[str, Any]]] = {}
    for event, sides in events.items():
        if len(sides) != 2:
            continue
        index = (kalshi_event_date(event), frozenset(sides))
        if index in out:
            raise ValueError(f"two Kalshi events for {index}")
        out[index] = sides
    return out


def kalshi_quote(home: dict[str, Any], away: dict[str, Any]) -> KalshiQuote | None:
    h, a = _mid(home), _mid(away)
    if h is None or a is None:
        return None
    return KalshiQuote(home["event_ticker"], h[0], h[1], a[0], a[1], _dollars(home, "last_price_dollars"),
                       _dollars(home, "open_interest_fp") or 0.0, h[2] / (h[2] + a[2]),
                       round(max(h[1] - h[0], a[1] - a[0]), 6))


def _espn_moneyline(competition: dict[str, Any]) -> tuple[int, int] | None:
    """DraftKings (home, away) price. Uses the current line: ESPN calls it ``close`` even before tip."""
    for item in competition.get("odds") or []:
        if not item or "draft" not in str(item.get("provider", {}).get("name", "")).lower():
            continue
        try:
            raw = [item["moneyline"][side]["close"]["odds"] for side in ("home", "away")]
            values = [100 if str(r).upper() in {"EVEN", "EV"} else int(r) for r in raw]
        except (KeyError, TypeError, ValueError):
            continue
        if min(abs(v) for v in values) >= 100:
            return values[0], values[1]
    return None


def snapshot_games(sport: Sport, scoreboard: dict[str, Any], kalshi: dict[str, Any],
                   espn_captured_at: datetime, kalshi_captured_at: datetime, source: str) -> list[MarketSnapshot]:
    """Combine one ESPN scoreboard and one Kalshi series payload into per-game snapshots.

    Only games still ``pre`` are priced, so an in-play line can never be recorded as pre-game.
    The older capture time is recorded, so staleness is never understated.
    """
    index = parse_kalshi(sport, kalshi)
    hashes = {"espn": sha256_bytes(canonical_json(scoreboard)), "kalshi": sha256_bytes(canonical_json(kalshi))}
    captured = min(espn_captured_at, kalshi_captured_at)
    out: list[MarketSnapshot] = []
    for event in scoreboard.get("events", []):
        if event["status"]["type"].get("state") != "pre":
            continue
        comp = event["competitions"][0]
        if sport == "ncaam" and not all(c.get("team", {}).get("conferenceId") for c in comp["competitors"]):
            continue  # a lower-division opponent: such games update ratings but were never scored, so never frozen
        teams = {c["homeAway"]: lookup(sport, "espn_id", c["id"]) for c in comp["competitors"]}
        home, away = teams["home"].key, teams["away"].key
        start = datetime.fromisoformat(event["date"].replace("Z", "+00:00"))
        ml = _espn_moneyline(comp)
        implied = (american_to_implied(ml[0]), american_to_implied(ml[1])) if ml else None
        dk = {name: fn(*implied) for name, fn in DEVIG.items()} if implied else {}
        sides = index.get((eastern_date(start), frozenset((home, away))))
        quote = kalshi_quote(sides[home], sides[away]) if sides else None
        primary = quote.p_home if quote and quote.usable else dk.get("shin")
        out.append(MarketSnapshot(
            f"{sport}-{event['id']}", sport, start, captured, home, away, bool(comp.get("neutralSite")),
            ml[0] if ml else None, ml[1] if ml else None,
            dk.get("multiplicative"), dk.get("power"), dk.get("shin"), quote,
            primary, source, hashes))
    return out


def saved_snapshots(day: str, feeds: Path | None = None, sports: tuple[Sport, ...] = SPORTS) -> list[MarketSnapshot]:
    """Snapshots from payloads saved on disk. Capture time is the file's modification time."""
    feeds = feeds or paths.FEEDS
    espn_path = feeds / "espn_daily.json"
    daily = json.loads(espn_path.read_text())
    out: list[MarketSnapshot] = []
    for sport in sports:
        status, board = daily[sport].get(day, (None, {}))
        if status != 200:
            raise ValueError(f"no saved ESPN scoreboard for {sport} {day}")
        kalshi_path = feeds / f"k_{SERIES[sport]}.json"
        out += snapshot_games(sport, board, json.loads(kalshi_path.read_text()),
                              datetime.fromtimestamp(espn_path.stat().st_mtime, UTC),
                              datetime.fromtimestamp(kalshi_path.stat().st_mtime, UTC), "saved_feed")
    return out


def _kalshi_markets(http: httpx.Client, sport: Sport) -> list[dict[str, Any]]:
    markets: list[dict[str, Any]] = []
    cursor = ""
    while True:
        page = http.get(KALSHI_URL, params={"series_ticker": SERIES[sport], "status": "open", "limit": 1000,
                                            **({"cursor": cursor} if cursor else {})}).raise_for_status().json()
        markets += page["markets"]
        cursor = page.get("cursor") or ""
        if not cursor:
            return markets


def live_snapshots(day: str, sports: tuple[Sport, ...] = SPORTS, client: httpx.Client | None = None,
                   require_kalshi: bool = True) -> list[MarketSnapshot]:
    """Fetch current prices from the public ESPN and Kalshi endpoints. No credentials are used.

    A Kalshi outage raises unless ``require_kalshi`` is false, which only dry runs use. Those snapshots say so in
    their ``source`` and hash the reason in place of the payload.
    """
    http = client or httpx.Client(timeout=20)
    out: list[MarketSnapshot] = []
    try:
        for sport in sports:
            params: dict[str, Any] = {"dates": day.replace("-", ""), "limit": 300}
            if sport in ESPN_GROUPS:
                params["groups"] = ESPN_GROUPS[sport]
            at_espn = datetime.now(UTC)
            board = http.get(ESPN_URL.format(league=ESPN_LEAGUE[sport]), params=params).raise_for_status().json()
            at_kalshi, source = datetime.now(UTC), "live"
            payload: dict[str, Any]
            try:
                payload = {"markets": _kalshi_markets(http, sport)}
            except httpx.HTTPError as exc:
                if require_kalshi:
                    raise
                reason = str(exc.response.status_code) if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
                payload, source = {"markets": [], "unavailable": reason}, f"live_kalshi_unavailable:{reason}"
            out += snapshot_games(sport, board, payload, at_espn, at_kalshi, source)
    finally:
        if client is None:
            http.close()
    return out


def snapshots_frame(snapshots: list[MarketSnapshot]) -> pl.DataFrame:
    """Tabular view of the priced games, for the DQ gate."""
    ts = pl.Datetime("us", "UTC")
    return pl.DataFrame(
        [{"game_uid": s.game_uid, "sport": s.sport, "start_utc": s.start_utc, "captured_at_utc": s.captured_at_utc,
          "p_home_devig": s.p_home_devig} for s in snapshots if s.p_home_devig is not None],
        schema={"game_uid": pl.String, "sport": pl.String, "start_utc": ts, "captured_at_utc": ts,
                "p_home_devig": pl.Float64})


# --- history ---------------------------------------------------------------------------------------


def _from_books(books: pl.DataFrame) -> pl.DataFrame:
    """Median across books of Shin probabilities and of decimal prices, one row per game."""
    ok = books.filter((pl.col("ml_home").abs() >= 100) & (pl.col("ml_away").abs() >= 100))
    rows = []
    for uid, h, a in ok.select("game_uid", "ml_home", "ml_away").iter_rows():
        ih, ia = american_to_implied(h), american_to_implied(a)
        if 0.99 <= ih + ia <= 1.15:  # outside this band the two prices are not one coherent market
            rows.append((uid, devig_shin(ih, ia), 1 / ih, 1 / ia))
    frame = pl.DataFrame(rows, schema=["game_uid", "p", "dh", "da"], orient="row")
    return frame.group_by("game_uid").agg(
        p_market=pl.col("p").median(), dec_home=pl.col("dh").median(), dec_away=pl.col("da").median(),
        books=pl.len()).sort("game_uid")


def historical_market(sport: Sport, games: pl.DataFrame) -> pl.DataFrame:
    """Final pre-game market per historical game: ``p_market``, decimal prices and book count.

    NFL comes from nflverse closing moneylines, NBA and CFB from ESPN's archived book lines.
    """
    if sport == "nfl":
        raw = pl.read_csv(paths.NFL_GAMES_CSV, infer_schema_length=None).filter(pl.col("home_moneyline").is_not_null())
        books = raw.select(
            game_uid=pl.format("nfl-{}", pl.coalesce(pl.col("espn").cast(pl.String), "game_id")),
            ml_home=pl.col("home_moneyline").cast(pl.Float64), ml_away=pl.col("away_moneyline").cast(pl.Float64))
        return _from_books(books)
    if sport == "ncaam":  # team keys are already ESPN ids
        lines = pl.read_parquet(paths.ODDS / "ncaam_moneylines.parquet")
        known = games.filter(pl.col("eligible")).select("game_uid", hid="home_key", aid="away_key")
    else:
        lines = pl.read_parquet(paths.ODDS / "hist_moneylines.parquet").filter(pl.col("sport") == sport)
        ids = {t.key: t.espn_id for t in TEAMS[sport]}
        known = games.filter(pl.col("eligible")).select(
            "game_uid", hid=pl.col("home_key").replace_strict(ids), aid=pl.col("away_key").replace_strict(ids))
    joined = lines.with_columns(game_uid=pl.format("{}-{}", "sport", "game_id")).join(known, on="game_uid")
    flipped = pl.col("home_team_id") == pl.col("aid")
    aligned = joined.filter(pl.col("home_team_id").is_null() | flipped | (pl.col("home_team_id") == pl.col("hid")))
    return _from_books(aligned.select(
        "game_uid", ml_home=pl.when(flipped).then("ml_away").otherwise("ml_home"),
        ml_away=pl.when(flipped).then("ml_home").otherwise("ml_away")))
