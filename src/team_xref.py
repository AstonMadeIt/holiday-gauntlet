"""Deterministic ESPN <-> Kalshi <-> stats-source team crosswalk for the NFL, NBA, CFB and D-I men's basketball.

The canonical key is the ESPN code for NFL and NBA, and the ESPN *team id* for CFB and NCAAM: ESPN's CFB
schedule files change codes between seasons (WISC/WIS, NCST/NCSU) and swap the two teams' codes at
some neutral sites, so CFB codes are not a safe join key.

``stats`` is the nflverse code for the NFL and the stats.nba.com code for the NBA.
Unknown codes raise; nothing is guessed or fuzzy matched.
"""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Literal, cast
from zoneinfo import ZoneInfo

from src import paths
from src._cfb_teams import FBS_TEAMS
from src._mbb_teams import MBB_TEAMS

Sport = Literal["nfl", "nba", "cfb", "ncaam"]
Source = Literal["espn", "kalshi", "stats", "espn_id"]
SPORTS: tuple[Sport, ...] = ("nfl", "nba", "cfb", "ncaam")
"""Sports with a published ladder. ``src.production`` says which model version each one freezes with."""
ET = ZoneInfo("America/New_York")


class UnknownTeamError(KeyError):
    """A source used a team code that is not in the crosswalk."""


@dataclass(frozen=True, slots=True)
class Team:
    sport: Sport
    key: str
    espn_id: str
    espn: str
    kalshi: str
    stats: str
    name: str


# ESPN id, ESPN, Kalshi, nflverse, name
_NFL = """1 ATL ATL ATL Atlanta Falcons|2 BUF BUF BUF Buffalo Bills|3 CHI CHI CHI Chicago Bears
4 CIN CIN CIN Cincinnati Bengals|5 CLE CLE CLE Cleveland Browns|6 DAL DAL DAL Dallas Cowboys
7 DEN DEN DEN Denver Broncos|8 DET DET DET Detroit Lions|9 GB GB GB Green Bay Packers
10 TEN TEN TEN Tennessee Titans|11 IND IND IND Indianapolis Colts|12 KC KC KC Kansas City Chiefs
13 LV LV LV Las Vegas Raiders|14 LAR LAR LA Los Angeles Rams|15 MIA MIA MIA Miami Dolphins
16 MIN MIN MIN Minnesota Vikings|17 NE NE NE New England Patriots|18 NO NO NO New Orleans Saints
19 NYG NYG NYG New York Giants|20 NYJ NYJ NYJ New York Jets|21 PHI PHI PHI Philadelphia Eagles
22 ARI ARI ARI Arizona Cardinals|23 PIT PIT PIT Pittsburgh Steelers|24 LAC LAC LAC Los Angeles Chargers
25 SF SF SF San Francisco 49ers|26 SEA SEA SEA Seattle Seahawks|27 TB TB TB Tampa Bay Buccaneers
28 WSH WAS WAS Washington Commanders|29 CAR CAR CAR Carolina Panthers|30 JAX JAC JAX Jacksonville Jaguars
33 BAL BAL BAL Baltimore Ravens|34 HOU HOU HOU Houston Texans"""

# ESPN id, ESPN, Kalshi, stats.nba.com, name
_NBA = """1 ATL ATL ATL Atlanta Hawks|2 BOS BOS BOS Boston Celtics|3 NO NOP NOP New Orleans Pelicans
4 CHI CHI CHI Chicago Bulls|5 CLE CLE CLE Cleveland Cavaliers|6 DAL DAL DAL Dallas Mavericks
7 DEN DEN DEN Denver Nuggets|8 DET DET DET Detroit Pistons|9 GS GSW GSW Golden State Warriors
10 HOU HOU HOU Houston Rockets|11 IND IND IND Indiana Pacers|12 LAC LAC LAC LA Clippers
13 LAL LAL LAL Los Angeles Lakers|14 MIA MIA MIA Miami Heat|15 MIL MIL MIL Milwaukee Bucks
16 MIN MIN MIN Minnesota Timberwolves|17 BKN BKN BKN Brooklyn Nets|18 NY NYK NYK New York Knicks
19 ORL ORL ORL Orlando Magic|20 PHI PHI PHI Philadelphia 76ers|21 PHX PHX PHX Phoenix Suns
22 POR POR POR Portland Trail Blazers|23 SAC SAC SAC Sacramento Kings|24 SA SAS SAS San Antonio Spurs
25 OKC OKC OKC Oklahoma City Thunder|26 UTAH UTA UTA Utah Jazz|27 WSH WAS WAS Washington Wizards
28 TOR TOR TOR Toronto Raptors|29 MEM MEM MEM Memphis Grizzlies|30 CHA CHA CHA Charlotte Hornets"""

# Extra spellings accepted on input only: relocated franchises and codes seen in other feeds.
_ALIASES: dict[tuple[Sport, str], str] = {
    ("nfl", "OAK"): "LV", ("nfl", "SD"): "LAC", ("nfl", "STL"): "LAR", ("nfl", "LA"): "LAR",
    ("nfl", "WAS"): "WSH", ("nfl", "JAC"): "JAX", ("nfl", "ARZ"): "ARI",
    ("nba", "SAS"): "SA", ("nba", "NYK"): "NY", ("nba", "UTA"): "UTAH", ("nba", "GSW"): "GS",
    ("nba", "NOP"): "NO", ("nba", "WAS"): "WSH", ("nba", "PHO"): "PHX", ("nba", "BRK"): "BKN",
    ("cfb", "WISC"): "WIS", ("cfb", "NCST"): "NCSU", ("cfb", "JVST"): "JXST",
    ("cfb", "NW"): "NU", ("cfb", "MIZZ"): "MIZ", ("cfb", "SCAR"): "SC", ("cfb", "OKLA"): "OU",
}


def _build() -> dict[Sport, tuple[Team, ...]]:
    out: dict[Sport, tuple[Team, ...]] = {}
    blocks: tuple[tuple[Sport, str], ...] = (("nfl", _NFL), ("nba", _NBA))
    for sport, block in blocks:
        teams = []
        for row in block.replace("\n", "|").split("|"):
            tid, espn, kalshi, stats, name = row.split(" ", 4)
            teams.append(Team(sport, espn, tid, espn, kalshi, stats, name))
        out[sport] = tuple(teams)
    out["cfb"] = tuple(Team("cfb", i, i, e, k, e, n) for i, e, k, n in FBS_TEAMS)
    out["ncaam"] = tuple(Team("ncaam", i, i, e, k, e, n) for i, e, k, n in MBB_TEAMS)
    return out


TEAMS: dict[Sport, tuple[Team, ...]] = _build()
_BY_KEY: dict[tuple[Sport, str], Team] = {(s, t.key): t for s in SPORTS for t in TEAMS[s]}
_INDEX: dict[tuple[Sport, Source, str], Team] = {}
for _s in SPORTS:
    for _t in TEAMS[_s]:
        for _src, _code in (("espn", _t.espn), ("kalshi", _t.kalshi), ("stats", _t.stats), ("espn_id", _t.espn_id)):
            _slot = (_s, _src, _code)
            if _slot in _INDEX:
                raise ValueError(f"ambiguous crosswalk code {_slot}")
            _INDEX[_slot] = _t  # type: ignore[index]


def lookup(sport: Sport, source: Source, code: str | int) -> Team:
    """Resolve a source's code to its team. An alias is used only if the source's own code misses."""
    text = str(code).strip().upper()
    team = _INDEX.get((sport, source, text))
    if team is None and source != "espn_id" and (sport, text) in _ALIASES:
        team = _INDEX.get((sport, "espn", _ALIASES[(sport, text)]))
    if team is None:
        raise UnknownTeamError(f"{sport}/{source}: unknown team code {code!r}")
    return team


def by_key(sport: Sport, key: str) -> Team:
    """Reverse lookup from the canonical key; every source's code hangs off the returned team."""
    try:
        return _BY_KEY[(sport, key)]
    except KeyError:
        raise UnknownTeamError(f"{sport}: unknown canonical key {key!r}") from None


def translate(sport: Sport, code: str | int, source: Source, target: Source) -> str:
    return str(getattr(lookup(sport, source, code), target))


def known_keys(sport: Sport) -> frozenset[str]:
    return frozenset(t.key for t in TEAMS[sport])


# --- Kalshi event identity -------------------------------------------------------------------------

SERIES: dict[Sport, str] = {
    "nfl": "KXNFLGAME", "nba": "KXNBAGAME", "cfb": "KXNCAAFGAME", "ncaam": "KXNCAAMBGAME"}
_EVENT_RE = re.compile(r"^(KX[A-Z]+GAME)-(\d{2})([A-Z]{3})(\d{2})([A-Z0-9&-]+)$")
_MONTHS = {m: i for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}
EventKey = tuple[date, frozenset[str]]


def kalshi_event_date(event_ticker: str) -> date:
    """Eastern calendar date encoded in an event ticker such as ``KXNBAGAME-26DEC25SASNYK``."""
    match = _EVENT_RE.match(event_ticker)
    if not match:
        raise ValueError(f"unparseable Kalshi event ticker {event_ticker!r}")
    return date(2000 + int(match[2]), _MONTHS[match[3]], int(match[4]))


def eastern_date(start_utc: datetime) -> date:
    return start_utc.astimezone(ET).date()


@dataclass(frozen=True)
class CoverageReport:
    slate_games: int
    slate_matched: int
    kalshi_events: int
    kalshi_unknown_codes: tuple[str, ...]
    slate_unknown_codes: tuple[str, ...]
    slate_without_event: tuple[str, ...]

    @property
    def complete(self) -> bool:
        """True when every code resolves. A game Kalshi has not listed yet is not a crosswalk failure."""
        return not self.kalshi_unknown_codes and not self.slate_unknown_codes


def _events(sport: Sport, markets: Iterable[dict[str, str]]) -> tuple[dict[EventKey, str], list[str]]:
    teams: dict[str, set[str]] = {}
    unknown: list[str] = []
    for market in markets:
        teams.setdefault(market["event_ticker"], set())
        code = market["ticker"].rsplit("-", 1)[-1]
        try:
            teams[market["event_ticker"]].add(lookup(sport, "kalshi", code).key)
        except UnknownTeamError:
            unknown.append(f"{sport}:{code}")
    return {(kalshi_event_date(e), frozenset(k)): e for e, k in teams.items() if len(k) == 2}, unknown


def verify_coverage(slate_csv: Path | None = None, feeds: Path | None = None,
                    ignore_codes: frozenset[str] = frozenset()) -> CoverageReport:
    """Resolve every code in the slate and the saved Kalshi payloads and match games to events."""
    feeds = feeds or paths.FEEDS
    index: dict[Sport, dict[EventKey, str]] = {}
    bad_k: set[str] = set()
    bad_s: set[str] = set()
    n_events = 0
    for sport, series in SERIES.items():
        feed = feeds / f"k_{series}.json"  # a series with no saved feed leaves its slate games unmatched, and reported
        markets = json.loads(feed.read_text())["markets"] if feed.exists() else []
        n_events += len({m["event_ticker"] for m in markets})
        index[sport], unknown = _events(sport, markets)
        bad_k.update(u for u in unknown if u not in ignore_codes)
    games = matched = 0
    missing: list[str] = []
    with (slate_csv or paths.SLATE_CSV).open() as fh:
        for row in csv.DictReader(fh):
            games += 1
            game_sport = cast(Sport, row["sport"])
            keys = set()
            for side in ("home", "away"):
                try:
                    keys.add(lookup(game_sport, "espn", row[side]).key)
                except UnknownTeamError:
                    bad_s.add(f"{game_sport}:{row[side]}")
            day = eastern_date(datetime.fromisoformat(row["start_utc"].replace("Z", "+00:00")))
            if (day, frozenset(keys)) in index[game_sport]:
                matched += 1
            else:
                missing.append(f"{game_sport}:{day}:{row['away']}@{row['home']}")
    return CoverageReport(games, matched, n_events, tuple(sorted(bad_k)), tuple(sorted(bad_s)), tuple(missing))
