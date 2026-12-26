"""Multi-sport atomic freeze with SHA-256 receipts.

A freeze is one immutable JSON file per game. It is published with ``os.link``, which fails if the
name exists, so a freeze can be neither overwritten nor seen half-written. The deadline
``now_utc < start_utc - 10 min`` is checked before any work and again immediately before the link.

Local clocks can be wrong, so the public proof of time is the git tag pushed after the freeze; this
module writes the bytes that get tagged. Dry runs go to a separate directory and are marked as such.

Each sport freezes with the version ``src.production`` assigns it (v1 for NFL and NBA, v2b_full for CFB and NCAAM).
The receipt records that as ``model_version``, with ``model_fingerprint`` identifying the exact code and training rows.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import polars as pl

from src import dq, paths, production
from src.features import FREEZE_LEAD, build_features, load_games, with_outcomes
from src.ladder import RUNGS, FittedLadder
from src.ladder_v2 import FittedArm
from src.market import MarketSnapshot, live_snapshots, saved_snapshots, snapshots_frame
from src.team_xref import SPORTS, Sport, by_key
from src.telemetry import RunLogger, canonical_json, code_sha256, git_sha, sha256_bytes

SCHEMA = "holiday-gauntlet/freeze/v2"
Mode = Literal["official", "dry_run"]
Clock = Callable[[], datetime]
STALE_MARKET = timedelta(minutes=30)


class FreezeDeadlineError(RuntimeError):
    """The hard stop has passed. A missed game is recorded as missed and never back-filled."""


class AlreadyFrozenError(RuntimeError):
    """A freeze for this game already exists. Freezes are immutable."""


def _now() -> datetime:
    return datetime.now(UTC)


def assert_before_deadline(now: datetime, start: datetime) -> None:
    if now.tzinfo is None or start.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    if not now < start - FREEZE_LEAD:
        raise FreezeDeadlineError(f"now={now.isoformat()} is not before hard stop {(start - FREEZE_LEAD).isoformat()}")


def publish_atomic(path: Path, payload: bytes, guard: Callable[[], None] = lambda: None) -> None:
    """Write ``payload`` to a new ``path`` or fail. ``guard`` runs last, just before the link."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("xb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        guard()
        try:
            os.link(tmp, path)
        except FileExistsError:
            raise AlreadyFrozenError(str(path)) from None
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        tmp.unlink(missing_ok=True)


@dataclass(frozen=True)
class FrozenGame:
    path: Path
    receipt_path: Path
    sha256: str
    document: dict[str, Any]


def blindspots(row: dict[str, Any], snap: MarketSnapshot, probs: dict[str, float], now: datetime) -> list[str]:
    """Known reasons this forecast may be wrong. Read by people and reports, never by the model."""
    flags = ["injuries_and_lineups_not_modelled"]
    if row["sport"] == "nfl":
        flags.append("quarterback_changes_not_modelled")
        if min(row["season_games_home"], row["season_games_away"]) >= 15:
            flags.append("late_season_resting_starters_risk")
    if row["sport"] == "cfb":
        flags.append("opt_outs_and_transfers_not_modelled")
    if row["neutral"]:
        flags.append("neutral_site")
    if row["pending_prior_games"]:
        flags.append(f"pending_prior_games:{row['pending_prior_games']}")
    if row["stale_prior_games"]:
        flags.append(f"stale_results:{row['stale_prior_games']}")
    if min(row["season_games_home"], row["season_games_away"]) < 5:
        flags.append("early_season")
    if snap.kalshi is None:
        flags.append("kalshi_missing")
    elif not snap.kalshi.usable:
        flags.append("kalshi_wide_spread")
    if snap.dk_p_home_shin is None:
        flags.append("sportsbook_missing")
    if snap.p_home_devig is None:
        flags.append("no_market_benchmark")
    elif abs(snap.p_home_devig - probs["ensemble"]) > 0.10:
        flags.append("model_market_gap_over_10pp")
    if snap.kalshi and snap.dk_p_home_shin and abs(snap.kalshi.p_home - snap.dk_p_home_shin) > 0.03:
        flags.append("markets_disagree_over_3pp")
    if now - snap.captured_at_utc > STALE_MARKET:
        flags.append("market_snapshot_stale")
    return flags


def freeze_game(row: dict[str, Any], probs: dict[str, float], ladder: FittedLadder | FittedArm, snap: MarketSnapshot,
                out_dir: Path, mode: Mode, run_id: str, inputs: dict[str, str], gates: list[str],
                clock: Clock = _now) -> FrozenGame:
    """Publish one freeze and its receipt. Raises rather than writing late, twice or with a leak."""
    # The scoreboard start is fresher than the schedule file; use the earlier so a moved start is safe.
    start = min(row["start_utc"], snap.start_utc)
    now = clock()
    assert_before_deadline(now, start)
    if row["game_uid"] != snap.game_uid or (row["home_key"], row["away_key"]) != (snap.home_key, snap.away_key):
        raise ValueError(f"features and market describe different games: {row['game_uid']} / {snap.game_uid}")
    if not row["as_of_utc"] <= now or (row["last_input_utc"] and not row["last_input_utc"] < row["as_of_utc"]):
        raise ValueError(f"{row['game_uid']}: point-in-time ordering violated")
    if set(probs) != set(RUNGS) or not all(0 < p < 1 for p in probs.values()):
        raise ValueError(f"{row['game_uid']}: incomplete or invalid probabilities")
    features = {c: None if row[c] is None or math.isnan(row[c]) else row[c] for c in ladder.columns}
    home, away = by_key(row["sport"], row["home_key"]), by_key(row["sport"], row["away_key"])
    flags = blindspots(row, snap, probs, now)
    if row["start_utc"] != snap.start_utc:
        flags.append("start_time_differs_between_sources")
    document = {
        "schema": SCHEMA, "mode": mode, "game_id": row["game_uid"], "sport": row["sport"],
        "home": home.espn, "away": away.espn, "home_name": home.name, "away_name": away.name,
        "neutral_site": bool(row["neutral"]), "start_utc": start.isoformat(),
        "hard_stop_utc": (start - FREEZE_LEAD).isoformat(), "as_of_utc": row["as_of_utc"].isoformat(),
        "last_input_utc": row["last_input_utc"].isoformat() if row["last_input_utc"] else None,
        "frozen_at_utc": now.isoformat(), "run_id": run_id, "git_sha": git_sha(), "code_sha256": code_sha256(),
        "model_version": ladder.model_version, "model_fingerprint": ladder.version,
        "training": {"target": ladder.target,
                     "rows": ladder.n_train, "last_completed_at": ladder.train_end, "sha256": ladder.train_sha256,
                     "blend_weights": ladder.weights,
                     "calibration": ladder.calibration},
        "p_home": probs, "features": features, "feature_sha256": sha256_bytes(canonical_json(features)),
        "market_snapshot": {**snap.to_dict(), "read_only": True}, "blindspot_flags": flags,
        "input_sha256": inputs, "dq_gates_passed": gates,
    }
    payload = canonical_json(document) + b"\n"
    digest = sha256_bytes(payload)
    path = out_dir / f"{row['game_uid']}.json"
    publish_atomic(path, payload, guard=lambda: assert_before_deadline(clock(), start))
    return FrozenGame(path, ensure_receipt(path), digest, document)


def ensure_receipt(freeze_path: Path) -> Path:
    """Write the receipt if it is missing. It is derived only from the frozen bytes, so a crash between
    the two writes can be repaired later without weakening the freeze."""
    target = freeze_path.with_name(freeze_path.stem + ".receipt.json")
    if not target.exists():
        payload = freeze_path.read_bytes()
        doc = json.loads(payload)
        kept = ("game_id", "mode", "frozen_at_utc", "start_utc", "model_version", "model_fingerprint", "git_sha",
                "code_sha256")
        publish_atomic(target, canonical_json({
            "schema": "holiday-gauntlet/receipt/v2", "file": freeze_path.name, "sha256": sha256_bytes(payload),
            "bytes": len(payload), **{k: doc[k] for k in kept if k in doc}}) + b"\n")
    return target


def verify_receipt(freeze_path: Path) -> dict[str, Any]:
    """Re-hash a freeze and check it against its receipt and its own time rules. Raises on mismatch."""
    payload = freeze_path.read_bytes()
    receipt = json.loads(freeze_path.with_name(freeze_path.stem + ".receipt.json").read_text())
    if sha256_bytes(payload) != receipt["sha256"] or len(payload) != receipt["bytes"]:
        raise ValueError(f"{freeze_path.name}: SHA-256 does not match its receipt")
    doc: dict[str, Any] = json.loads(payload)
    if doc["game_id"] != receipt["game_id"] or doc["mode"] != receipt["mode"]:
        raise ValueError(f"{freeze_path.name}: receipt belongs to a different freeze")
    assert_before_deadline(datetime.fromisoformat(doc["frozen_at_utc"]), datetime.fromisoformat(doc["start_utc"]))
    if sha256_bytes(canonical_json(doc["features"])) != doc["feature_sha256"]:
        raise ValueError(f"{freeze_path.name}: feature hash mismatch")
    return doc


def select_due_snapshots(snaps: list[MarketSnapshot], now: datetime, within: timedelta | None = None,
                         only_game_ids: frozenset[str] | None = None) -> tuple[list[MarketSnapshot], list[str]]:
    """Only games inside the window (and, when given, in ``only_game_ids``) are due.

    Returns (due, late game ids). Late means the hard stop has already passed; never freeze them.
    """
    due = [s for s in snaps
           if (within is None or s.start_utc - now <= within)
           and (only_game_ids is None or s.game_uid in only_game_ids)]
    late = [s.game_uid for s in due if not now < s.start_utc - FREEZE_LEAD]
    due = [s for s in due if now < s.start_utc - FREEZE_LEAD]
    return due, late


def freeze_slate(day: str, sports: tuple[Sport, ...], mode: Mode, source: Literal["saved", "live"],
                 out_dir: Path, logger: RunLogger, clock: Clock = _now,
                 within: timedelta | None = None,
                 only_game_ids: frozenset[str] | None = None) -> tuple[list[FrozenGame], list[str]]:
    """Freeze every open game on an Eastern date (scoped to ``within`` and ``only_game_ids``).

    Returns (frozen, missed game ids).
    """
    if mode == "official" and source != "live":
        raise ValueError("an official freeze needs live prices")
    frozen: list[FrozenGame] = []
    missed: list[str] = []
    for sport in sports:
        with logger.stage("market_snapshot", sport) as rec:
            snaps = (live_snapshots(day, (sport,), require_kalshi=mode == "official") if source == "live"
                     else saved_snapshots(day, sports=(sport,)))
            rec.row_count = len(snaps)
            rec.input_sha256 = snaps[0].raw_sha256["kalshi"] if snaps else None
            if snaps:
                rec.extra["source"] = snaps[0].source
        now = clock()
        due, late = select_due_snapshots(snaps, now, within, only_game_ids)
        # Games still flagged "pre" by ESPN after their start (delayed tip) are past the hard stop:
        # never freeze them, and keep them out of the market DQ gate so they cannot block open games.
        if late:
            print(f"skip past hard stop ({sport}): {sorted(late)}", file=sys.stderr)
        if mode == "official":
            done = [p for s in due if (p := out_dir / f"{s.game_uid}.json").exists()]
            for path in done:
                ensure_receipt(path)
            due = [s for s in due if out_dir / f"{s.game_uid}.json" not in done]
        if not due:
            continue
        priced = snapshots_frame(due)
        if priced.height:
            dq.run_gate(priced, dq.MARKET, logger, sport)
        with logger.stage("freeze_features", sport) as rec:
            games = load_games(sport)
            dq.run_gate(games, dq.games_contract(sport), logger, sport)
            inputs = {"games": sha256_bytes(games.write_csv().encode()), **due[0].raw_sha256}
            table = with_outcomes(production.feature_table(games, sport, logger, now), games)
            rec.row_count, rec.input_sha256 = table.height, inputs["games"]
        # Training rows need their own historical as-of times, not today's. ``now`` only caps games still to start, so
        # finished rows in the (slow) v2 table already have them.
        past = (with_outcomes(build_features(games, sport), games)
                if production.MODEL_VERSION[sport] == production.V1 else table)
        history = past.filter(pl.col("completed_at") < now)
        with logger.stage("fit", sport, inputs["games"]) as rec:
            ladder = production.fit(history, sport)
            rec.row_count, rec.extra = ladder.n_train, {"model_version": ladder.model_version,
                                                    "model_fingerprint": ladder.version}
        rows = table.filter(pl.col("game_uid").is_in([s.game_uid for s in due]))
        absent = {s.game_uid for s in due} - set(rows["game_uid"])
        if absent:
            raise dq.DQCircuitBreakerError("slate", {"missing_from_schedule": str(sorted(absent))})
        if mode == "official" and rows["stale_prior_games"].sum():
            raise dq.DQCircuitBreakerError("slate", {"stale_results": "an earlier game has no result; run src.refresh"})
        preds = ladder.predict(rows)
        gated = rows.with_columns(pl.Series(f"p_{r}", preds[r]) for r in RUNGS)
        dq.run_gate(gated, dq.FREEZE, logger, sport)
        by_uid = {s.game_uid: s for s in due}
        for row in gated.sort("start_utc", "game_uid").to_dicts():
            probs = {r: round(float(row[f"p_{r}"]), 6) for r in RUNGS}
            try:
                with logger.stage("freeze", sport, inputs["games"], game_id=row["game_uid"], mode=mode) as rec:
                    game = freeze_game(row, probs, ladder, by_uid[row["game_uid"]], out_dir, mode, logger.run_id,
                                       inputs, ["games", "market", "freeze"], clock)
                    verify_receipt(game.path)
                    rec.row_count = 1
                    rec.extra["sha256"] = game.sha256
                    frozen.append(game)
            except FreezeDeadlineError:
                missed.append(row["game_uid"])  # already logged as an error by the stage
    return frozen, missed


def format_slate(frozen: list[FrozenGame]) -> str:
    """Markdown comparison of every rung with the market, as P(home)."""
    def pct(value: float | None) -> str:
        return "-" if value is None else f"{value:.1%}"

    head = ["game", *RUNGS, "Kalshi", "DK (Shin)", "ensemble - market"]
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for f in sorted(frozen, key=lambda g: (g.document["start_utc"], g.document["game_id"])):
        d, m = f.document, f.document["market_snapshot"]
        kalshi = m["kalshi"]["p_home"] if m["kalshi"] else None
        gap = f"{(d['p_home']['ensemble'] - m['p_home_devig']) * 100:+.1f} pp" if m["p_home_devig"] else "-"
        cells = [f"{d['sport'].upper()} {d['away']} @ {d['home']}", *(pct(d["p_home"][r]) for r in RUNGS),
                 pct(kalshi), pct(m["dk_p_home_shin"]), gap]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Freeze a slate. Dry run unless --official is given.")
    parser.add_argument("--date", required=True, help="Eastern date, YYYY-MM-DD")
    parser.add_argument("--sports", nargs="+", default=list(SPORTS), choices=SPORTS)
    parser.add_argument("--source", choices=("saved", "live"), default="live")
    parser.add_argument("--within-minutes", type=int, help="only games starting within this many minutes")
    parser.add_argument("--game-ids", nargs="+", help="only freeze these game ids (from the freeze-window plan)")
    parser.add_argument("--official", action="store_true")
    args = parser.parse_args()
    logger = RunLogger()
    out = paths.ROOT / "freeze" if args.official else paths.ARTIFACTS / "dry_run" / args.date / logger.run_id
    within = timedelta(minutes=args.within_minutes) if args.within_minutes else None
    only = frozenset(args.game_ids) if args.game_ids else None
    frozen, missed = freeze_slate(args.date, tuple(args.sports), "official" if args.official else "dry_run",
                                  args.source, out, logger, within=within, only_game_ids=only)
    table = format_slate(frozen)
    if frozen and not args.official:
        manifest = {"run_id": logger.run_id, "date": args.date, "mode": "dry_run", "missed": missed,
                    "games": {f.document["game_id"]: f.sha256 for f in frozen}}
        (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
        (out / "PREVIEW.md").write_text(f"# Dry-run preview, {args.date}\n\nHome win probability.\n\n{table}\n")
    print(f"{out}\n{table}\nfrozen={len(frozen)} missed={missed}")
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main())
