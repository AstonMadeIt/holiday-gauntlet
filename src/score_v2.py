"""Tagged-only post-game settlement scorer.

A game is scored only from the bytes stored in its Git tag: `git show freeze/<game_id>:freeze/<game_id>.json`.
The working tree is never trusted. A freeze is excluded (and reported) when

* the tag `freeze/<game_id>` does not exist, or does not contain the freeze;
* the tagged bytes differ from the working tree or HEAD (receipt modified after tagging);
* the SHA-256 recorded in `freeze/<game_id>.receipt.json` does not match the tagged bytes;
* `frozen_at_utc` is not before the hard stop (`start_utc - 10 min`), or `as_of_utc >= start_utc`;
* the tag's commit time is not before `start_utc`;
* the freeze is a dry run (`mode != "official"`).

Results come from a results file (CSV or JSON) with `game_id, home_score, away_score[, status]`, or with
`--fetch` from the ESPN scoreboards of every sport that has a freeze, which are saved to `scores/results.csv`.
Ties and VOID games are excluded with a logged reason. Metrics reuse `src.ladder` so backtest and
live scoring share one implementation of every scoring rule.

Outputs: `scores/settlements.jsonl` (one record per scored game), `scores/summary.json`,
and telemetry lines in `logs/runs.jsonl`.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np

from src import paths
from src.dq import RUNGS
from src.ladder import brier, brier_skill, ece, log_loss, paired_bootstrap, reliability
from src.market import ESPN_GROUPS, ESPN_LEAGUE, ESPN_URL
from src.team_xref import SPORTS, eastern_date
from src.telemetry import RunLogger

SCHEMA = "holiday-gauntlet/settlement/v1"
FREEZE_LEAD = timedelta(minutes=10)
RUNG_IDS = {"home": "r0_home", "elo": "r1_elo", "ridge": "r2_ridge", "catboost": "r3_catboost",
            "xgboost": "r4_xgboost", "ensemble": "r5_ensemble"}


class VerificationError(RuntimeError):
    """The tagged receipt failed a provenance check; the game must not be scored."""


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], cwd=root, capture_output=True)


def _ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def tag_name(game_id: str) -> str:
    return f"freeze/{game_id}"


def freeze_rel(game_id: str) -> str:
    return f"freeze/{game_id}.json"


def read_tagged_freeze(root: Path, game_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (freeze document, verification record) from tagged bytes, or raise VerificationError."""
    tag, rel = tag_name(game_id), freeze_rel(game_id)
    if _git(root, "rev-parse", "-q", "--verify", f"refs/tags/{tag}").returncode != 0:
        raise VerificationError("untagged")
    blob = _git(root, "show", f"{tag}:{rel}")
    if blob.returncode != 0:
        raise VerificationError(f"tag {tag} does not contain {rel}")
    tagged = blob.stdout
    digest = hashlib.sha256(tagged).hexdigest()
    work = root / rel
    if not work.exists() or work.read_bytes() != tagged:
        raise VerificationError("working-tree bytes differ from tag")
    head = _git(root, "show", f"HEAD:{rel}")
    if head.returncode != 0 or head.stdout != tagged:
        raise VerificationError("HEAD bytes differ from tag")
    receipt_path = root / "freeze" / f"{game_id}.receipt.json"
    receipt_ok: bool | None = None
    if receipt_path.exists():
        receipt_ok = json.loads(receipt_path.read_text()).get("sha256") == digest
        if not receipt_ok:
            raise VerificationError("receipt sha256 does not match tagged bytes")
    doc: dict[str, Any] = json.loads(tagged)
    if doc.get("game_id") != game_id:
        raise VerificationError("freeze game_id does not match its file name")
    if doc.get("mode") != "official":
        raise VerificationError(f"not an official freeze (mode={doc.get('mode')})")
    start = _ts(doc["start_utc"])
    frozen_at = _ts(doc.get("frozen_at_utc") or doc["created_at_utc"])
    as_of = _ts(doc["as_of_utc"])
    if not frozen_at < start - FREEZE_LEAD:
        raise VerificationError("frozen_at_utc is not before the T-10m hard stop")
    if not as_of < start:
        raise VerificationError("as_of_utc is not before start_utc")
    commit_iso = _git(root, "log", "-1", "--format=%cI", f"{tag}^{{commit}}").stdout.decode().strip()
    commit_ok = bool(commit_iso) and _ts(commit_iso) < start
    if not commit_ok:
        raise VerificationError("tag commit time is not before start_utc")
    verification = {
        "tag": tag, "tag_exists": True, "sha256": digest, "bytes_match_tag": True, "receipt_sha256_ok": receipt_ok,
        "commit": _git(root, "rev-parse", f"{tag}^{{commit}}").stdout.decode().strip(),
        "commit_time_utc": commit_iso, "commit_before_start": commit_ok,
        "frozen_before_hard_stop": True, "as_of_before_start": True,
    }
    return doc, verification


def load_results(path: Path) -> dict[str, dict[str, Any]]:
    if path.suffix == ".json":
        rows = json.loads(path.read_text())
        rows = rows["results"] if isinstance(rows, dict) else rows
    else:
        with path.open(newline="") as fh:
            rows = list(csv.DictReader(fh))
    out = {}
    for r in rows:
        gid = r.get("game_id") or f"{str(r['sport']).lower()}-{r['espn_event_id']}"
        out[gid] = r
    return out


def fetch_results(root: Path, client: httpx.Client | None = None) -> dict[str, dict[str, Any]]:
    """Current ESPN status and score of every frozen game, whether or not it has finished."""
    wanted: dict[tuple[Any, str], set[str]] = {}
    for path in (root / "freeze").glob("*.json"):
        if not path.name.endswith(".receipt.json"):
            doc = json.loads(path.read_text())
            day = f"{eastern_date(_ts(doc['start_utc'])):%Y%m%d}"
            wanted.setdefault((doc["sport"], day), set()).add(doc["game_id"])
    out: dict[str, dict[str, Any]] = {}
    http = client or httpx.Client(timeout=20)
    try:
        for (sport, day), ids in sorted(wanted.items()):
            params: dict[str, Any] = {"dates": day, "limit": 300}
            if sport in ESPN_GROUPS:
                params["groups"] = ESPN_GROUPS[sport]
            board = http.get(ESPN_URL.format(league=ESPN_LEAGUE[sport]), params=params).raise_for_status().json()
            at = datetime.now(UTC).isoformat(timespec="seconds")
            for event in board.get("events", []):
                gid = f"{sport}-{event['id']}"
                if gid not in ids:
                    continue
                side = {c["homeAway"]: c for c in event["competitions"][0]["competitors"]}
                kind = event["status"]["type"]
                final = kind["name"] == "STATUS_FINAL"  # a live score is not a result, so it is not recorded
                out[gid] = {"game_id": gid, "status": kind["name"].removeprefix("STATUS_"),
                            "home_score": side["home"]["score"] if final else "",
                            "away_score": side["away"]["score"] if final else "",
                            "detail": kind.get("detail", ""), "fetched_at_utc": at}
    finally:
        if client is None:
            http.close()
    return out


def save_results(path: Path, results: dict[str, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as fh:
        writer = csv.DictWriter(fh, ["game_id", "status", "home_score", "away_score", "detail", "fetched_at_utc"],
                                lineterminator="\n")
        writer.writeheader()
        writer.writerows(results[g] for g in sorted(results))


def _outcome(result: dict[str, Any]) -> tuple[str, int | None]:
    status = str(result.get("status") or "FINAL").upper()
    if status in {"VOID", "POSTPONED", "CANCELED", "CANCELLED"}:
        return "VOID", None
    if status not in {"FINAL", "STATUS_FINAL", "SETTLED"}:
        return "NOT_FINAL", None
    if result.get("home_score") in (None, "") or result.get("away_score") in (None, ""):
        return "NOT_FINAL", None
    h, a = float(result["home_score"]), float(result["away_score"])
    if h == a:
        return "TIE", None
    return "SETTLED", int(h > a)


def model_label(doc: dict[str, Any]) -> str:
    """Model version of a freeze. The Dec 23 freezes predate the field: they hold a v1 ladder fingerprint."""
    version = str(doc.get("model_version") or "unknown")
    return "v1" if version.startswith("ladder-") else version


def score_game(doc: dict[str, Any], verification: dict[str, Any], result: dict[str, Any],
               home_win: int) -> dict[str, Any]:
    y = float(home_win)
    market = doc.get("market_snapshot", {}).get("p_home_devig")
    scores: dict[str, Any] = {}
    for rung in RUNGS:
        p = float(doc["p_home"][rung])
        scores[RUNG_IDS[rung]] = {"p_home": p, "brier": round((p - y) ** 2, 6),
                                  "log_loss": round(log_loss(np.array([p]), np.array([y])), 6)}
    if market is not None:
        m = float(market)
        scores["market"] = {"p_home": m, "brier": round((m - y) ** 2, 6),
                            "log_loss": round(log_loss(np.array([m]), np.array([y])), 6)}
    snap = doc.get("market_snapshot", {})
    books = {}
    kalshi = (snap.get("kalshi") or {}).get("p_home")
    for name, price in (("kalshi", kalshi), ("draftkings", snap.get("dk_p_home_shin"))):
        if price is not None:
            books[name] = {"p_home": price, "brier": round((price - y) ** 2, 6),
                           "log_loss": round(log_loss(np.array([price]), np.array([y])), 6)}
    return {
        "schema": SCHEMA, "game_id": doc["game_id"], "sport": doc["sport"], "away": doc["away"], "home": doc["home"],
        "start_utc": doc["start_utc"], "status": "SETTLED",
        "result": {"home_score": float(result["home_score"]), "away_score": float(result["away_score"]),
                   "home_win": home_win},
        "market_p_home": market, "scores": scores, "books": books, "model_version": model_label(doc),
        "tag": verification["tag"], "sha256": verification["sha256"],
        "verification": verification, "blindspot_flags": doc.get("blindspot_flags", []),
    }


def aggregate(records: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for scope in ("ALL", *SPORTS):
        recs = [r for r in records if scope == "ALL" or r["sport"] == scope]
        if not recs:
            continue
        y = np.array([r["result"]["home_win"] for r in recs], dtype=float)
        with_m = [r for r in recs if r["market_p_home"] is not None]
        ym = np.array([r["result"]["home_win"] for r in with_m], dtype=float)
        pm = np.array([float(r["market_p_home"]) for r in with_m])
        rows: dict[str, Any] = {}
        for rid in [*RUNG_IDS.values(), "market"]:
            if rid == "market":
                if not with_m:
                    continue
                rows[rid] = {"games": len(with_m), "brier": brier(pm, ym), "log_loss": log_loss(pm, ym),
                             "ece": ece(pm, ym), "bss_vs_market": 0.0, "bss_ci95": None,
                             "reliability": reliability(pm, ym)}
                continue
            p = np.array([r["scores"][rid]["p_home"] for r in recs])
            row: dict[str, Any] = {"games": len(recs), "brier": brier(p, y), "log_loss": log_loss(p, y),
                                   "ece": ece(p, y), "reliability": reliability(p, y)}
            if with_m:
                q = np.array([r["scores"][rid]["p_home"] for r in with_m])
                row["bss_vs_market"] = brier_skill(q, pm, ym)
                if len(with_m) >= 2:
                    _, lo, hi = paired_bootstrap(q, pm, ym)
                    bm = brier(pm, ym)
                    row["bss_ci95"] = [-hi / bm, -lo / bm]
                else:
                    row["bss_ci95"] = None
            rows[rid] = row
        for row in rows.values():
            bins = row["reliability"]
            n = row["games"]
            rate = sum(b["n"] * b["win_rate"] for b in bins) / n
            rel = sum(b["n"] * (b["mean_p"] - b["win_rate"]) ** 2 for b in bins) / n
            res = sum(b["n"] * (b["win_rate"] - rate) ** 2 for b in bins) / n
            unc = rate * (1 - rate)
            # Murphy decomposition is exact for bin-mean predictions. Report the raw-score remainder.
            row["brier_decomposition"] = {"bins": 10, "reliability": rel, "resolution": res, "uncertainty": unc,
                                          "within_bin_remainder": row["brier"] - (rel - res + unc)}
        books = {}
        for name in ("kalshi", "draftkings"):
            quoted = [r for r in recs if name in r.get("books", {})]
            if quoted:
                books[name] = {"games": len(quoted), **{k: float(np.mean([r["books"][name][k] for r in quoted]))
                                                        for k in ("brier", "log_loss")}}
        out[scope.upper().replace("CFB", "CFP")] = {"games": len(recs), "games_with_market": len(with_m),
                                                    "rungs": rows, "books": books}
    return out


def settle(root: Path, results: dict[str, dict[str, Any]], logger: RunLogger | None = None,
           write: bool = True) -> dict[str, Any]:
    logger = logger or RunLogger(root / "logs" / "runs.jsonl")
    freeze_dir = root / "freeze"
    game_ids = sorted(p.stem for p in freeze_dir.glob("*.json") if not p.name.endswith(".receipt.json")) \
        if freeze_dir.exists() else []
    scored: list[dict[str, Any]] = []
    excluded: list[dict[str, str]] = []
    with logger.stage("score.tagged_only") as rec:
        for gid in game_ids:
            try:
                doc, verification = read_tagged_freeze(root, gid)
            except VerificationError as exc:
                excluded.append({"game_id": gid, "reason": str(exc)})
                continue
            result = results.get(gid)
            if result is None:
                excluded.append({"game_id": gid, "reason": "no_result_yet"})
                continue
            state, home_win = _outcome(result)
            if state != "SETTLED" or home_win is None:
                excluded.append({"game_id": gid, "reason": state.lower()})
                continue
            scored.append(score_game(doc, verification, result, home_win))
        rec.row_count = len(scored)
        rec.extra = {"verified_scored": len(scored), "excluded": len(excluded),
                     "verification_failures": sum(e["reason"] != "no_result_yet" and e["reason"] not in
                                                  {"void", "tie", "not_final"} for e in excluded)}
    summary = {"schema": "holiday-gauntlet/score-summary/v1", "generated_at_utc": datetime.now(UTC).isoformat(),
               "run_id": logger.run_id, "scored": len(scored), "excluded": excluded,
               "scopes": aggregate(scored)}
    if write:
        out = root / "scores"
        out.mkdir(parents=True, exist_ok=True)
        (out / "settlements.jsonl").write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in scored))
        (out / "summary.json").write_text(json.dumps(summary, indent=1, sort_keys=True) + "\n")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Score settled games from Git-tagged freezes only")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--results", type=Path, help="CSV/JSON with game_id, home_score, away_score")
    source.add_argument("--fetch", action="store_true", help="read ESPN scoreboards and save scores/results.csv")
    parser.add_argument("--root", type=Path, default=paths.ROOT)
    args = parser.parse_args()
    if args.fetch:
        results = fetch_results(args.root)
        save_results(args.root / "scores" / "results.csv", results)
    else:
        results = load_results(args.results)
    summary = settle(args.root, results)
    print(json.dumps({k: summary[k] for k in ("scored", "excluded")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
