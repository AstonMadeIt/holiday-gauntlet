"""Live win probability, fee-aware Kalshi edge and rule-based callouts. Pure functions, no I/O.

The live model is a Gaussian random walk on the home margin whose prior is the frozen pre-game probability:

    sigma_game = sigma_sport * (1 + SPREAD_SIGMA_COEF * rung_spread)   widen when the sub-models disagree
    mu_rem     = f * mu_pregame + score_diff + possession_bonus       f = share of regulation left
    sigma_rem  = max(sigma_game * sqrt(f), SIGMA_FLOOR)
    P(home)    = Phi(mu_rem / sigma_rem)

At kickoff it returns the frozen probability exactly. The sigmas are fixed assumptions, not fitted values, and the live
model has no backtest yet. ``ui_kit/site_assets/cockpit.js`` repeats this arithmetic for the what-if slider.

The edge pill passes an uncertainty gate before a BUY can appear (``Gate``): a QB listed out, a sub-model spread over
``DISAGREEMENT_LIMIT``, or a net edge under ``UNPROVEN_EDGE_HURDLE_CENTS`` while the model has no proven out-of-sample
edge over the market. Gated pills read ``PASS`` with a reason; they never invent a signal.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from statistics import NormalDist
from typing import Any

_N = NormalDist()
SIGMA_FLOOR = 0.75
MIN_EDGE_CENTS = 1.0
"""A net edge must exceed this to be called anything but a pass."""
POSSESSION_FADE_SEC = 300.0
DISAGREEMENT_LIMIT = 0.15
"""Rung spread (max minus min of the four sub-models) above which no BUY pill is shown."""
UNPROVEN_EDGE_HURDLE_CENTS = 5.0
"""Net edge a BUY pill must clear while the model has no out-of-sample edge over the market."""
SPREAD_SIGMA_COEF = 1.0
"""Fractional widening of the live sigma per unit of rung spread."""
QB_OUT_STATUSES = frozenset({"out", "injured reserve", "suspended", "suspension"})
"""Roster or injury statuses that count as a quarterback ruled out for the blindspot gate."""
RUNGS = ("elo", "ridge", "catboost", "xgboost")
RUNG_LABEL = {"home": "Home prior", "elo": "Elo", "ridge": "Ridge", "catboost": "CatBoost", "xgboost": "XGBoost"}


@dataclass(frozen=True)
class SportClock:
    periods: int
    period_sec: int
    ot_sec: int
    sigma: float
    period_label: str = "Q"

    @property
    def total_sec(self) -> int:
        return self.periods * self.period_sec


CLOCKS: dict[str, SportClock] = {
    "nfl": SportClock(4, 900, 600, 13.5),
    "cfb": SportClock(4, 900, 300, 16.5),  # college overtime is untimed; 300s is a nominal remaining length
    "nba": SportClock(4, 720, 300, 12.0),
    "ncaam": SportClock(2, 1200, 300, 11.0, "H"),
}


def pregame_margin(p_home: float, sigma: float) -> float:
    """Expected home margin implied by a win probability."""
    return sigma * _N.inv_cdf(min(max(p_home, 1e-6), 1 - 1e-6))


def rung_spread(p_home: Mapping[str, float]) -> float:
    """Largest minus smallest probability among the four sub-model rungs."""
    probs = [p_home[r] for r in RUNGS]
    return max(probs) - min(probs)


def effective_sigma(sigma: float, disagreement: float) -> float:
    """Widen the live sigma in proportion to the rung spread, shrinking confidence when the rungs disagree."""
    return sigma * (1.0 + SPREAD_SIGMA_COEF * max(0.0, disagreement))


def parse_clock(text: str) -> float:
    """Seconds shown by a game clock: ``"12:00"`` or ``"45.3"``."""
    minutes, _, seconds = text.strip().rpartition(":")
    return (float(minutes) if minutes else 0.0) * 60 + float(seconds or 0)


def seconds_remaining(sport: str, period: int, clock: str) -> float:
    """Seconds left in regulation, or left in the current overtime once regulation is over."""
    c = CLOCKS[sport]
    if period > c.periods:
        return float(c.ot_sec) if sport == "cfb" else parse_clock(clock)
    return (c.periods - max(period, 1)) * c.period_sec + parse_clock(clock)


def possession_points(sport: str, yards_to_endzone: float | None, home_has_ball: bool | None,
                      sec_remaining: float) -> float:
    """Signed value of the ball in points, football only: 6 at the goal line falling to 0 at a team's own goal.

    It fades over the last five minutes, when there is less time to turn field position into points.
    """
    if sport not in ("nfl", "cfb") or home_has_ball is None or yards_to_endzone is None:
        return 0.0
    value = 6.0 * (1 - min(max(yards_to_endzone, 0.0), 100.0) / 100.0) * min(1.0, sec_remaining / POSSESSION_FADE_SEC)
    return value if home_has_ball else -value


def live_win_prob(mu_pregame: float, sigma_game: float, score_diff: float, sec_remaining: float, total_sec: float,
                  possession_bonus: float = 0.0, ot_sec: float = 300.0) -> float:
    """P(home wins). A tie at 0:00 is priced as a fresh overtime of ``ot_sec``."""
    if sec_remaining <= 0:
        if score_diff:
            return 1.0 if score_diff > 0 else 0.0
        sec_remaining = ot_sec
    f = min(max(sec_remaining / total_sec, 0.0), 1.0)
    return _N.cdf((f * mu_pregame + score_diff + possession_bonus) / max(sigma_game * math.sqrt(f), SIGMA_FLOOR))


# --- executable edge -------------------------------------------------------------------------------


def kalshi_taker_fee(price: float) -> float:
    """Taker fee in dollars for one contract, rounded up to a whole cent. Larger orders round once, so pay less."""
    return math.ceil(round(7.0 * price * (1 - price), 9)) / 100


@dataclass(frozen=True)
class Gate:
    """Uncertainty gate for an edge pill. It only ever suppresses a BUY; it never invents one."""

    disagreement: float = 0.0
    qb_out: tuple[str, ...] = ()
    market_edge: bool = False
    qb_unknown: bool = False

    def block(self, net_cents: float) -> tuple[str, str] | None:
        """(reason, pill text) when the gate suppresses a BUY, else None."""
        if self.qb_out:
            return "qb_out", "Blindspot — QB out"
        if self.disagreement > DISAGREEMENT_LIMIT:
            return "disagreement", f"High uncertainty — rungs {100 * self.disagreement:.1f} pts apart"
        if not self.market_edge and net_cents < UNPROVEN_EDGE_HURDLE_CENTS:
            return "model_gap", "Model gap — no BUY"
        if self.qb_unknown:
            return "qb_unknown", "Blindspot — QB report unavailable"
        return None


@dataclass(frozen=True)
class Edge:
    side: str
    net_cents: float
    price: float | None
    fee_cents: float | None
    pill: str
    reason: str = "edge"


def kalshi_executable_edge(p_model: float, yes_bid: float, yes_ask: float, gate: Gate | None = None) -> Edge:
    """Better of buying YES (home) at the ask and NO (away) at 1 - bid, after the spread and the fee.

    The uncertainty gate runs after the arithmetic: it can turn a BUY into a PASS with a readable pill, never the
    reverse. ``net_cents`` is the raw post-fee edge either way, so the gate never hides the arithmetic.
    """
    options: list[tuple[float, str, float, float]] = []
    for side, p, price in (("BUY_HOME", p_model, yes_ask), ("BUY_AWAY", 1 - p_model, 1 - yes_bid)):
        if 0 < price < 1:  # an empty book quotes 0 or 1, which nobody can buy
            fee = kalshi_taker_fee(price)
            options.append((round(100 * (p - price - fee), 4), side, round(price, 4), round(100 * fee, 2)))
    if not options:
        return Edge("PASS", 0.0, None, None, "No book — Pass", "no_book")
    net, side, price, fee_c = max(options)
    if net <= MIN_EDGE_CENTS:
        return Edge("PASS", net, price, fee_c, "Tight — Pass", "tight")
    blocked = gate.block(net) if gate else None
    if blocked is not None:
        reason, pill = blocked
        return Edge("PASS", net, price, fee_c, pill, reason)
    return Edge(side, net, price, fee_c, f"+{net:.1f}¢ {side.replace('_', ' ')}")


# --- attribution and callouts ----------------------------------------------------------------------


def attribution(p_home: Mapping[str, float], weights: Mapping[str, float], sigma: float) -> dict[str, Any]:
    """Split the ensemble margin into the home prior plus each rung's weighted pull away from it.

    The parts add up exactly; ``residual`` is what averaging probabilities adds over averaging margins. This explains
    the blend's arithmetic. It does not say what causes a team to win.
    """
    margin = {k: pregame_margin(v, sigma) for k, v in p_home.items()}
    w = {r: next((float(v) for k, v in weights.items() if k.split("_")[0] == r), 0.0) for r in RUNGS}
    total = sum(w.values()) or 1.0
    steps: list[dict[str, Any]] = [{"id": "home", "label": RUNG_LABEL["home"], "pts": margin["home"]}]
    steps += [{"id": r, "label": RUNG_LABEL[r], "pts": w[r] / total * (margin[r] - margin["home"])} for r in RUNGS]
    rest = margin["ensemble"] - sum(s["pts"] for s in steps)
    steps.append({"id": "residual", "label": "Blend residual", "pts": rest})
    probs = [p_home[r] for r in RUNGS]
    return {"steps": [s | {"pts": round(s["pts"], 3)} for s in steps], "mu": round(margin["ensemble"], 4),
            "disagreement": round(max(probs) - min(probs), 6)}


_GATE_REASONS = ("qb_out", "qb_unknown", "disagreement", "model_gap")


def _pct(p: float) -> str:
    return f"{100 * p:.1f}%"


def _edge_text(edge: Edge, home: str, away: str) -> str:
    if edge.side == "PASS" or edge.price is None or edge.fee_cents is None:
        if edge.reason in _GATE_REASONS:
            return f"the uncertainty gate withholds a buy signal ({edge.pill})"
        return "no side clears the spread and fee, so it is a pass"
    team = home if edge.side == "BUY_HOME" else away
    return f"buying {team} at {100 * edge.price:.0f}¢ shows {edge.net_cents:+.1f}¢ after a {edge.fee_cents:.0f}¢ fee"


def _play_text(play: Mapping[str, Any], limit: int = 110) -> str:
    text = re.sub(r"^\(\d*:\d\d\)\s*", "", " ".join(str(play["play_text"] or "play").split())).rstrip(".")
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


def swing_sentence(sport: str, play: Mapping[str, Any], home: str) -> str:
    c = CLOCKS[sport]
    period = f"{c.period_label}{play['period']}" if play["period"] <= c.periods else "OT"
    before = play["wp_live"] - play["leverage"]
    return (f"{period} {play['clock_display']}: {_play_text(play)} — moved {home} from {_pct(before)} "
            f"to {_pct(play['wp_live'])}.")


def callout(sport: str, state: str, home: str, away: str, p_home: Mapping[str, float],
            top_play: Mapping[str, Any] | None, wp_now: float, edge: Edge | None, p_kalshi: float | None,
            score: Sequence[int] | None, lag_cents: float | None = None) -> str:
    """At most two sentences, assembled from stored numbers only. ``score`` is (home, away)."""
    if state == "pre":
        ens, probs = p_home["ensemble"], {r: p_home[r] for r in RUNGS}
        hi, lo = max(probs, key=probs.__getitem__), min(probs, key=probs.__getitem__)
        first = f"Frozen model has {home} at {_pct(ens)}"
        first += f" against Kalshi's {_pct(p_kalshi)}" if p_kalshi is not None else ""
        first += f"; {_edge_text(edge, home, away)}." if edge else "."
        return (f"{first} The rungs split from {_pct(probs[lo])} ({RUNG_LABEL[lo]}) to {_pct(probs[hi])} "
                f"({RUNG_LABEL[hi]}).")
    first = "Biggest swing, " + swing_sentence(sport, top_play, home) if top_play else ""
    if state == "post" and score:
        won, hi_s, lo_s = (home if score[0] > score[1] else away), max(score), min(score)
        market = f" against Kalshi's {_pct(p_kalshi)}" if p_kalshi is not None else ""
        second = f"{won} won {hi_s}–{lo_s}; the frozen model had {home} at {_pct(p_home['ensemble'])}{market}."
    elif edge:
        moved = f"Kalshi moved {lag_cents:+.0f}¢ by its next quote; " if lag_cents is not None else ""
        second = f"{moved}live model has {home} at {_pct(wp_now)} and {_edge_text(edge, home, away)}."
        second = second[0].upper() + second[1:]
    else:
        second = f"Live model has {home} at {_pct(wp_now)}; there is no fresh Kalshi quote, so no edge is shown."
    return f"{first} {second}".strip()
