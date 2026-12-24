"""Build the static observability console: `site/` + `site/data/dashboard.json`.

Everything the console shows is derived deterministically from committed artifacts:

* `artifacts/backtest/` (v1: NFL, NBA) and `artifacts/backtest/production/` (v2b_full: CFB, NCAAM): real walk-forward
  out-of-sample ladder metrics, rolling BSS curves and reliability buckets for the version in production;
* `freeze/**/<game_id>.json`: official pre-game freezes (with git-tag provenance when available);
* `artifacts/dry_run/<date>/<run_id>/`: dry-run previews, used only for games without an official
  freeze and labelled `DRY_RUN_PREVIEW` end to end;
* `data/holiday_slate.csv`: the Dec 23 2026 - Jan 5 2027 slate (618 games, 548 of them modelled);
* `scores/settlements.jsonl`: tagged-only settlement records written by `src.score_v2`;
* `logs/runs.jsonl`: stage telemetry.

The schema is `holiday-gauntlet/dashboard/v1`, consumed by `ui_kit/site_assets/app.js`.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import numpy as np
import polars as pl

from src import paths, production
from src.ladder import brier, ece, log_loss, paired_bootstrap, reliability
from src.market import american_to_implied
from src.score_v2 import model_label
from src.team_xref import SPORTS, Sport
from src.telemetry import RunLogger, sha256_bytes

SCHEMA = "holiday-gauntlet/dashboard/v1"
REPO_URL = "https://github.com/AstonMadeIt/holiday-gauntlet"
RUNG_IDS = {"home": "r0_home", "elo": "r1_elo", "ridge": "r2_ridge", "catboost": "r3_catboost",
            "xgboost": "r4_xgboost", "ensemble": "r5_ensemble"}
RUNG_META = [
    ("r0_home", 0, "Home baseline", "Smoothed sport-level home win rate; separate smoothed rate at neutral sites"),
    ("r1_elo", 1, "Dynamic Elo", "Margin-of-victory Elo updated strictly after completion; per-sport K and home edge"),
    ("r2_ridge", 2, "Ridge (points + efficiency + rest)",
     "L2 logistic on Elo diff, rolling 5/10/20-game point differential, offensive/defensive efficiency and "
     "Elo-adjusted margin, rest, back-to-back, 3-in-4, neutral site"),
    ("r3_catboost", 3, "CatBoost (calibrated)", "Depth-4 CatBoost on the numeric PIT features; OOF Platt/isotonic"),
    ("r4_xgboost", 4, "XGBoost (calibrated)", "Depth-3 XGBoost on the same numeric PIT features; OOF Platt/isotonic"),
    ("r5_ensemble", 5, "Ensemble blend", "Inverse-OOF-Brier weighted blend of Elo, Ridge, CatBoost, XGBoost"),
    ("market", None, "Closing Market", "Historical de-vigged closing sportsbook line (backtest); frozen pre-game "
     "Kalshi mid with DK fallback (live). Read-only benchmark."),
]
V2_RUNGS = {
    "r1_elo": ("Margin-residual Elo", "Elo in points, updated on the margin's surprise; logistic link"),
    "r2_ridge": ("Ridge (margin, v2 features)", "Ridge regression on the final margin with opponent-adjusted ratings"),
    "r3_catboost": ("CatBoost (margin, v2 features)", "Depth-4 CatBoost on the final margin; OOF logistic link"),
    "r4_xgboost": ("XGBoost (margin, v2 features)", "Depth-3 XGBoost on the final margin; OOF logistic link"),
}
"""What R1-R4 are in the sports that run v2b_full. R0, the blend and the market are the same in both versions."""
SPORT_LABEL = {"nfl": "NFL", "nba": "NBA", "cfb": "CFP", "ncaam": "NCAAM"}
SCOPES = ("ALL", "NFL", "NBA", "CFP", "NCAAM")
CHAMPION = "r5_ensemble"
FREEZE_LEAD = timedelta(minutes=10)
WINDOW = {"start_date": "2026-12-23", "end_date": "2027-01-05", "label": "Holiday Gauntlet · Dec 23 2026 – Jan 5 2027"}

BLINDSPOT_NOTES = {
    "injuries_and_lineups_not_modelled": "No injury or lineup feed enters the model.",
    "quarterback_changes_not_modelled": "Starting QB changes are not modelled.",
    "late_season_resting_starters_risk": "Late-season teams may rest starters.",
    "opt_outs_and_transfers_not_modelled": "Bowl opt-outs and transfers are not modelled.",
    "neutral_site": "Neutral site: no home edge applied.",
    "early_season": "Fewer than 5 games played this season.",
    "kalshi_missing": "Kalshi market not listed at snapshot.",
    "kalshi_wide_spread": "Kalshi spread too wide to use.",
    "sportsbook_missing": "No DraftKings moneyline at snapshot.",
    "no_market_benchmark": "No market benchmark available.",
    "model_market_gap_over_10pp": "Ensemble and market differ by more than 10 points.",
    "markets_disagree_over_3pp": "Kalshi and DraftKings differ by more than 3 points.",
    "market_snapshot_stale": "Market snapshot older than 30 minutes at freeze time.",
    "start_time_differs_between_sources": "Schedule and scoreboard disagree on start time.",
}
WARN_FLAGS = {"no_market_benchmark", "model_market_gap_over_10pp", "markets_disagree_over_3pp", "market_snapshot_stale",
              "start_time_differs_between_sources", "kalshi_wide_spread"}


def _iso(value: str | datetime | None) -> str | None:
    """Normalize any ISO timestamp to `YYYY-MM-DDTHH:MM:SSZ`."""
    if value is None or value == "":
        return None
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _r(x: float | None, digits: int = 6) -> float | None:
    return None if x is None else round(float(x), digits)


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True)


# --- backtest ---------------------------------------------------------------------------------------


BACKTEST_COLUMNS = ("game_uid", "sport", "start_utc", "home_win", *(f"p_{r}" for r in RUNG_IDS), "p_market")


def load_backtest(root: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for sport in SPORTS:
        m_path, p_path = production.backtest_files(root, sport)
        if m_path.exists() and p_path.exists():
            out[sport] = {"metrics": json.loads(m_path.read_text()), "preds": pl.read_parquet(p_path)}
    return out


def _scope_frame(bt: dict[str, dict[str, Any]], scope: str) -> pl.DataFrame | None:
    frames = [v["preds"].select(BACKTEST_COLUMNS) for s, v in bt.items() if scope == "ALL" or SPORT_LABEL[s] == scope]
    if not frames:
        return None
    return pl.concat(frames, how="vertical").sort("start_utc", "game_uid")


def _bss_ci(p: np.ndarray, m: np.ndarray, y: np.ndarray) -> list[float] | None:
    if len(p) < 2:
        return None
    _, lo, hi = paired_bootstrap(p, m, y, n=2000)
    bm = brier(m, y)
    return [round(-hi / bm, 6), round(-lo / bm, 6)]


def ladder_rows(frame: pl.DataFrame) -> list[dict[str, Any]]:
    sports = frame["sport"].unique().to_list()
    v2 = len(sports) == 1 and production.MODEL_VERSION[sports[0]] != production.V1
    # Every row, market included, is scored on the priced games only, so each BSS follows from the two Briers shown.
    mk = frame.filter(pl.col("p_market").is_not_null())
    ym, pm = mk["home_win"].to_numpy().astype(float), mk["p_market"].to_numpy()
    rows = []
    for rid, rung, name, desc in RUNG_META:
        if v2 and rid in V2_RUNGS:
            name, desc = V2_RUNGS[rid]
        base: dict[str, Any] = {"id": rid, "rung": rung, "name": name, "description": desc,
                            "is_benchmark": rid == "market", "games_scheduled": None, "basis": "walk_forward_backtest"}
        if rid == "market":
            base |= {"games_scored": mk.height, "brier": _r(brier(pm, ym)), "log_loss": _r(log_loss(pm, ym)),
                     "bss_vs_market": 0.0, "bss_ci95": None, "ece": _r(ece(pm, ym)), "kelly_roi_shadow": None}
        else:
            col = "p_" + rid.split("_", 1)[1]
            q = mk[col].to_numpy()
            base |= {"games_scored": mk.height, "brier": _r(brier(q, ym)), "log_loss": _r(log_loss(q, ym)),
                     "bss_vs_market": _r(1 - brier(q, ym) / brier(pm, ym)), "bss_ci95": _bss_ci(q, pm, ym),
                     "ece": _r(ece(q, ym)), "kelly_roi_shadow": None}
        rows.append(base)
    return rows


def _kelly_by_sport(bt: dict[str, dict[str, Any]], scope: str) -> dict[str, float | None]:
    """Paper 0.25x Kelly ROI is only defined per sport (bankroll path); ALL shows none."""
    sports = [s for s in bt if SPORT_LABEL[s] == scope]
    if len(sports) != 1:
        return {}
    rungs = bt[sports[0]]["metrics"]["rungs"]
    return {RUNG_IDS[r]: _r(v["shadow_kelly_quarter"]["roi"], 4) for r, v in rungs.items()}


def rolling_bss(frame: pl.DataFrame) -> dict[str, Any]:
    mk = frame.filter(pl.col("p_market").is_not_null()).with_columns(
        month=pl.col("start_utc").dt.strftime("%Y-%m"))
    months = sorted(mk["month"].unique().to_list())
    # Keep the last month of each quarter (plus the final month) so ~4 years of history stays readable.
    # Every point is still cumulative from the first backtest game.
    keep_idx = [i for i, m in enumerate(months)
                if i == len(months) - 1 or months[i + 1][:4] != m[:4]
                or (int(months[i + 1][5:]) - 1) // 3 != (int(m[5:]) - 1) // 3]
    idx = np.array([months.index(m) for m in mk["month"].to_list()])
    y, pm = mk["home_win"].to_numpy().astype(float), mk["p_market"].to_numpy()
    points = [{"date": months[i], "games_scheduled_cum": int((idx <= i).sum()),
               "games_scored_cum": int((idx <= i).sum())} for i in keep_idx]
    mkt_cum = {i: float(((pm - y) ** 2)[idx <= i].sum()) for i in keep_idx}
    series = []
    for rid in RUNG_IDS.values():
        q = mk["p_" + rid.split("_", 1)[1]].to_numpy()
        vals = [round(1 - float(((q - y) ** 2)[idx <= i].sum()) / mkt_cum[i], 6) if mkt_cum[i] > 0 else None
                for i in keep_idx]
        series.append({"id": rid, "name": next(n for r, _, n, _ in RUNG_META if r == rid), "values": vals})
    return {"dates": [months[i] for i in keep_idx], "points": points, "series": series,
            "note": "Walk-forward out-of-sample backtest: cumulative BSS vs the historical closing market at each "
                    "quarter end (x labels YY/MM). Live curves replace this once tagged holiday freezes settle."}


def reliability_block(frame: pl.DataFrame) -> dict[str, Any]:
    y = frame["home_win"].to_numpy().astype(float)
    series = []
    for rid in [*RUNG_IDS.values(), "market"]:
        if rid == "market":
            sub = frame.filter(pl.col("p_market").is_not_null())
            p, yy = sub["p_market"].to_numpy(), sub["home_win"].to_numpy().astype(float)
        else:
            p, yy = frame["p_" + rid.split("_", 1)[1]].to_numpy(), y
        buckets = [{"bin_lo": b["low"], "bin_hi": b["high"], "mean_pred": _r(b["mean_p"]),
                    "emp_rate": _r(b["win_rate"]), "n": int(b["n"])} for b in reliability(p, yy)]
        series.append({"id": rid, "name": next(n for r, _, n, _ in RUNG_META if r == rid), "buckets": buckets})
    return {"live_series": series, "note": "Walk-forward out-of-sample backtest reliability, 10 equal-width bins; "
                                           "dot area is proportional to bucket count."}


# --- slate, freezes, settlements ---------------------------------------------------------------------


def load_slate(root: Path) -> list[dict[str, str]]:
    for candidate in (root / "data" / "holiday_slate.csv", paths.SLATE_CSV):
        if candidate.exists():
            with candidate.open(newline="") as fh:
                return list(csv.DictReader(fh))
    raise FileNotFoundError("holiday slate CSV not found (data/holiday_slate.csv)")


def _freeze_files(directory: Path) -> list[Path]:
    if not directory.exists():
        return []
    return sorted(p for p in directory.rglob("*.json")
                  if not p.name.endswith(".receipt.json") and p.name != "manifest.json")


def load_official(root: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for p in _freeze_files(root / "freeze"):
        doc = json.loads(p.read_text())
        if doc.get("mode") == "official":
            out[doc["game_id"]] = {"doc": doc, "path": p, "bytes": p.read_bytes()}
    return out


def load_dry_runs(root: Path) -> dict[str, dict[str, Any]]:
    """Latest dry-run preview per game (run directories are named by UTC run id, so lexical order is time)."""
    out: dict[str, dict[str, Any]] = {}
    base = root / "artifacts" / "dry_run"
    for p in _freeze_files(base):
        doc = json.loads(p.read_text())
        gid = doc["game_id"]
        if gid not in out or p.parent.name > out[gid]["path"].parent.name:
            out[gid] = {"doc": doc, "path": p, "bytes": p.read_bytes()}
    return out


def load_settlements(root: Path) -> dict[str, dict[str, Any]]:
    path = root / "scores" / "settlements.jsonl"
    out: dict[str, dict[str, Any]] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if line.strip():
                rec = json.loads(line)
                out[rec["game_id"]] = rec
    return out


def tag_provenance(root: Path, game_id: str, rel: str, payload: bytes, start_utc: str) -> dict[str, Any]:
    tag = f"freeze/{game_id}"
    v: dict[str, Any] = {"tag_exists": False, "bytes_match_tag": None, "commit_before_start": None}
    if _git("rev-parse", "-q", "--verify", f"refs/tags/{tag}", cwd=root).returncode != 0:
        return {**v, "tag": tag, "commit": None}
    v["tag_exists"] = True
    blob = _git("show", f"{tag}:{rel}", cwd=root)
    v["bytes_match_tag"] = blob.returncode == 0 and blob.stdout == payload
    commit = _git("rev-parse", f"{tag}^{{commit}}", cwd=root).stdout.decode().strip() or None
    ct = _git("log", "-1", "--format=%cI", f"{tag}^{{commit}}", cwd=root).stdout.decode().strip()
    if ct:
        v["commit_before_start"] = datetime.fromisoformat(ct) < datetime.fromisoformat(start_utc.replace("Z", "+00:00"))
    return {**v, "tag": tag, "commit": commit}


def _flags(flags: list[str]) -> list[dict[str, str]]:
    out = []
    for f in flags:
        code = f.split(":", 1)[0]
        note = BLINDSPOT_NOTES.get(code, "")
        if ":" in f:
            note = f"{note} ({f.split(':', 1)[1]})".strip()
        out.append({"code": f, "severity": "warn" if code in WARN_FLAGS else "info", "note": note})
    return out


def _market_view(
    doc: dict[str, Any] | None, row: dict[str, str], frozen: bool
) -> tuple[dict[str, Any] | None, float | None, str | None]:
    if doc is not None:
        m = doc["market_snapshot"]
        k = m.get("kalshi")
        kalshi = None
        if k:
            kalshi = {"ticker": f"{k['event_ticker']}-{doc['home']}", "event_ticker": k["event_ticker"],
                      "yes_bid": k.get("bid_home"), "yes_ask": k.get("ask_home"),
                      "mid": _r((k["bid_home"] + k["ask_home"]) / 2, 4) if k.get("bid_home") is not None else None,
                      "p_home_devig": _r(k.get("p_home")), "spread": k.get("max_spread")}
        dk = None
        if m.get("dk_ml_home") is not None and m.get("dk_ml_away") is not None:
            rh, ra = american_to_implied(m["dk_ml_home"]), american_to_implied(m["dk_ml_away"])
            dk = {"details": row.get("dk_details") or None, "ml_home": m["dk_ml_home"], "ml_away": m["dk_ml_away"],
                  "over_under": float(row["dk_ou"]) if row.get("dk_ou") else None,
                  "p_home_raw": _r(rh), "p_away_raw": _r(ra), "p_home_devig": _r(m.get("dk_p_home_shin")),
                  "vig": _r(rh + ra - 1), "source": "DraftKings via ESPN scoreboard odds (Shin de-vig)"}
        view = {"kalshi": kalshi, "draftkings": dk, "captured_at_utc": _iso(m.get("captured_at_utc")), "frozen": frozen}
        p = m.get("p_home_devig")
        source = None if p is None else ("kalshi" if k and k.get("p_home") == p else "draftkings")
        return view, _r(p), source
    # No freeze or preview: fall back to the slate's DraftKings snapshot from Dec 23, if present.
    if row.get("dk_ml_home") and row.get("dk_ml_away"):
        rh, ra = american_to_implied(row["dk_ml_home"]), american_to_implied(row["dk_ml_away"])
        p = rh / (rh + ra)
        dk = {"details": row.get("dk_details") or None, "ml_home": int(row["dk_ml_home"]),
              "ml_away": int(row["dk_ml_away"]), "over_under": float(row["dk_ou"]) if row.get("dk_ou") else None,
              "p_home_raw": _r(rh), "p_away_raw": _r(ra), "p_home_devig": _r(p), "vig": _r(rh + ra - 1),
              "source": "DraftKings via ESPN scoreboard odds (slate snapshot 2026-12-23, multiplicative de-vig)"}
        return {"kalshi": None, "draftkings": dk, "captured_at_utc": None, "frozen": False}, _r(p), "draftkings"
    return None, None, None


def build_slate(root: Path, slate: list[dict[str, str]], now: datetime) -> tuple[list[dict[str, Any]], dict[str, int]]:
    official, dry, settled = load_official(root), load_dry_runs(root), load_settlements(root)
    games: list[dict[str, Any]] = []
    counts = {"official": 0, "verified": 0, "preview": 0, "settled": 0, "modelled": 0}
    for row in slate:
        sport = cast(Sport, row["sport"])
        gid = f"{sport}-{row['espn_event_id']}"
        start = datetime.fromisoformat(row["start_utc"].replace("Z", "+00:00"))
        hard_stop = start - FREEZE_LEAD
        src = official.get(gid)
        is_official = src is not None
        if src is None:
            src = dry.get(gid)
        doc = src["doc"] if src else None
        preview = doc is not None and not is_official
        preds = None
        if doc is not None:
            preds = {RUNG_IDS[r]: _r(p) for r, p in doc["p_home"].items()}
        counts["modelled"] += int(row.get("modelled", "True") == "True")
        view, mkt_p, mkt_src = _market_view(doc, row, frozen=is_official)
        champ = preds[CHAMPION] if preds else None
        modelled = row.get("modelled", "True") == "True"
        status = "PENDING" if modelled else "OUT_OF_SCOPE"
        receipt: dict[str, Any]
        tag = f"freeze/{gid}"
        if is_official and src is not None:
            counts["official"] += 1
            rel = src["path"].relative_to(root).as_posix()
            prov = tag_provenance(root, gid, rel, src["bytes"], doc["start_utc"])  # type: ignore[index]
            digest = sha256_bytes(src["bytes"])
            receipt_path = src["path"].with_name(src["path"].stem + ".receipt.json")
            sha_ok = None
            if receipt_path.exists():
                sha_ok = json.loads(receipt_path.read_text()).get("sha256") == digest
            as_of = datetime.fromisoformat(doc["as_of_utc"])  # type: ignore[index]
            frozen_at = datetime.fromisoformat(doc["frozen_at_utc"])  # type: ignore[index]
            as_of_ok = as_of < start and frozen_at < start - FREEZE_LEAD
            ok = bool(prov["tag_exists"] and prov["bytes_match_tag"] and prov["commit_before_start"] and as_of_ok
                      and sha_ok is not False)
            counts["verified"] += int(ok)
            status = "FROZEN"
            receipt = {"state": "FROZEN" if prov["tag_exists"] else "FROZEN_UNTAGGED", "preview": False, "tag": tag,
                       "tag_url": None, "commit": prov["commit"], "sha256": digest, "as_of_utc": _iso(doc["as_of_utc"]),  # type: ignore[index]
                       "frozen_at_utc": _iso(doc["frozen_at_utc"]), "start_utc": _iso(start), "provenance_ok": ok,  # type: ignore[index]
                       "freeze_json": doc, "path": rel,
                       "verification": {"tag_exists": prov["tag_exists"], "bytes_match_tag": prov["bytes_match_tag"],
                                        "commit_before_start": prov["commit_before_start"],
                                        "as_of_before_start": as_of_ok, "sha256_matches_receipt": sha_ok}}
        elif preview and src is not None:
            counts["preview"] += 1
            receipt = {"state": "DRY_RUN_PREVIEW", "preview": True, "tag": tag, "tag_url": None, "commit": None,
                       "sha256": sha256_bytes(src["bytes"]), "as_of_utc": _iso(doc["as_of_utc"]),  # type: ignore[index]
                       "frozen_at_utc": _iso(doc["frozen_at_utc"]), "start_utc": _iso(start), "provenance_ok": None,  # type: ignore[index]
                       "freeze_json": doc, "path": src["path"].relative_to(root).as_posix(),
                       "verification": {"tag_exists": None, "bytes_match_tag": None, "commit_before_start": None,
                                        "as_of_before_start": None}}
        else:
            if modelled and now >= hard_stop:
                status = "MISSED_FREEZE"
            receipt = {"state": "NOT_FROZEN", "preview": False, "tag": tag, "tag_url": None, "commit": None,
                       "sha256": None, "as_of_utc": None, "start_utc": _iso(start), "provenance_ok": None,
                       "freeze_json": None,
                       "verification": {"tag_exists": False, "bytes_match_tag": None, "commit_before_start": None,
                                        "as_of_before_start": None}}
        result = None
        s = settled.get(gid)
        if s is not None and is_official:
            status = s.get("status", "SETTLED")
            result = s.get("result")
            counts["settled"] += int(status == "SETTLED")
        receipt["postmortem"] = None
        games.append({
            "game_id": gid, "sport": SPORT_LABEL[sport], "espn_event_id": row["espn_event_id"],
            "away": row["away"], "home": row["home"], "neutral_site": row["neutral_site"] == "True",
            "event_name": row.get("notes") or None, "week": int(row["week"]) if row.get("week") else None,
            "start_utc": _iso(start), "freeze_hard_stop_utc": _iso(hard_stop), "status": status,
            "modelled": modelled, "model_version": model_label(doc) if doc else production.MODEL_VERSION[sport]
            if modelled else None,
            "preview": preview, "predictions": preds, "champion_rung": CHAMPION, "champion_p_home": champ,
            "market_p_home": mkt_p, "market_source": mkt_src,
            "edge": _r(champ - mkt_p) if champ is not None and mkt_p is not None else None,
            "market_snapshot": view, "blindspots": _flags(doc.get("blindspot_flags", [])) if doc else [],
            "result": result, "receipt": receipt,
        })
    games.sort(key=lambda g: (g["start_utc"], g["game_id"]))
    return games, counts


# --- telemetry ---------------------------------------------------------------------------------------


def load_runs(root: Path, limit: int = 80) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    path = root / "logs" / "runs.jsonl"
    raw = [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []
    runs = []
    for r in raw:
        extra = r.get("extra") or {}
        detail = ", ".join(f"{k}={json.dumps(v) if isinstance(v, (dict, list)) else v}" for k, v in extra.items()
                           if k not in {"sha256"})
        if extra.get("sha256"):
            detail = (detail + ", " if detail else "") + f"sha256={str(extra['sha256'])[:12]}…"
        runs.append({"ts_utc": _iso(r.get("started_at_utc") or r.get("ts_utc")), "run_id": r.get("run_id"),
                     "stage": r.get("stage"), "sport": (r.get("sport") or "—").upper().replace("CFB", "CFP"),
                     "status": {"ok": "PASS", "error": "FAIL"}.get(str(r.get("status")), str(r.get("status")).upper()),
                     "duration_ms": r.get("duration_ms"), "row_count": r.get("row_count"),
                     "detail": r.get("error") or detail})
    return runs[-limit:], raw


def dq_summary(raw: list[dict[str, Any]]) -> tuple[str, list[dict[str, str]]]:
    latest: dict[str, dict[str, Any]] = {}
    for r in raw:
        if str(r.get("stage", "")).startswith("dq:"):
            key = f"{r['stage']} [{(r.get('sport') or 'all').upper().replace('CFB', 'CFP')}]"
            latest[key] = r
    gates = []
    for key, r in sorted(latest.items()):
        viol = (r.get("extra") or {}).get("violations") or {}
        status = "PASS" if r.get("status") == "ok" and not viol else "FAIL"
        gates.append({"name": key, "status": status})
    overall = "PASS" if gates and all(g["status"] == "PASS" for g in gates) else ("FAIL" if gates else "UNKNOWN")
    return overall, gates


def head_sha(root: Path) -> tuple[str | None, str]:
    env = os.environ.get("HG_GIT_SHA")
    if env:
        return env, env[:7]
    p = _git("rev-parse", "HEAD", cwd=root)
    if p.returncode != 0:
        return None, "uncommitted"
    sha = p.stdout.decode().strip()
    return sha, sha[:7]


# --- assembly ----------------------------------------------------------------------------------------


def live_block(root: Path, games: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Scorecard of settled, tag-verified freezes. Copied from `scores/`; nothing is recomputed here."""
    path = root / "scores" / "summary.json"
    settled = load_settlements(root)
    if not path.exists() or not settled:
        return None
    summary = json.loads(path.read_text())
    rows = [{"game_id": g["game_id"], "sport": g["sport"], "away": g["away"], "home": g["home"],
             "away_score": s["result"]["away_score"], "home_score": s["result"]["home_score"],
             "model_version": s.get("model_version"), "ensemble": s["scores"][CHAMPION],
             "market": s["scores"].get("market"), "books": s.get("books", {})}
            for g in games if (s := settled.get(g["game_id"])) is not None]
    return {"scored": summary["scored"], "excluded": summary["excluded"], "games": rows,
            "scopes": {k: {"games": v["games"], "ensemble": v["rungs"][CHAMPION], "market": v["rungs"].get("market"),
                           "books": v.get("books", {})} for k, v in summary["scopes"].items()},
            "note": "Official freezes only, scored from Git-tagged bytes against the market frozen with them. "
                    "A handful of games says almost nothing about skill."}


def build_dashboard(root: Path, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    bt = load_backtest(root)
    slate_rows = load_slate(root)
    games, counts = build_slate(root, slate_rows, now)
    runs, raw = load_runs(root)
    dq_status, dq_gates = dq_summary(raw)
    scheduled = Counter(g["sport"] for g in games)
    scheduled["ALL"] = len(games)

    ladder: dict[str, Any] = {}
    rolling: dict[str, Any] = {}
    reliab: dict[str, Any] = {}
    for scope in SCOPES:
        frame = _scope_frame(bt, scope)
        if frame is None:
            continue
        rows = ladder_rows(frame)
        kelly = _kelly_by_sport(bt, scope)
        for row in rows:
            if row["id"] in kelly:
                row["kelly_roi_shadow"] = kelly[row["id"]]
        ladder[scope] = rows
        rolling[scope] = rolling_bss(frame)
        reliab[scope] = reliability_block(frame)

    live = counts["settled"] > 0
    mode = "LIVE" if live else ("PRE_FREEZE" if counts["official"] else "DRY_RUN_PREVIEW")
    n_bt = sum(v["preds"].height for v in bt.values())
    disclaimer = (
        f" Ladder, rolling BSS and reliability are REAL walk-forward out-of-sample backtest results of each sport's "
        f"production model on {n_bt:,} historical games (NFL/NBA v1, CFP/NCAAM v2b_full), scored against historical "
        f"closing sportsbook lines. No model beats the closing market. Slate probabilities"
        + (f" for {counts['preview']} games are DRY_RUN_PREVIEW freezes: real model output and real pre-game "
           "quotes, but not official and not git-tagged."
           if counts["preview"] else " come from official freezes.")
        + f" Official tagged freezes so far: {counts['official']}, of which {counts['settled']} settled.")

    pending = [g for g in games if g["status"] in {"PENDING", "FROZEN"}
               and datetime.fromisoformat(g["freeze_hard_stop_utc"].replace("Z", "+00:00")) > now]
    nf = None
    if pending:
        g = min(pending, key=lambda g: g["freeze_hard_stop_utc"])
        nf = {"game_id": g["game_id"], "label": f"{g['away']} {'vs' if g['neutral_site'] else '@'} {g['home']}",
              "sport": g["sport"], "start_utc": g["start_utc"], "hard_stop_utc": g["freeze_hard_stop_utc"]}
    sha, short = head_sha(root)
    last = raw[-1] if raw else {}
    return {
        "schema_version": SCHEMA, "mode": mode, "disclaimer": disclaimer.strip(), "generated_at_utc": _iso(now),
        "window": WINDOW, "repo": {"url": REPO_URL, "branch": "main"},
        "metrics_basis": "walk_forward_backtest",  # live results have their own block and never relabel the backtest
        "telemetry": {
            "dq_status": dq_status, "dq_gates": dq_gates,
            "receipts": {"verified": counts["verified"], "total": counts["official"],
                         "expected": counts["modelled"]},
            "next_freeze": nf, "git_sha": sha, "git_sha_short": short,
            "last_run_utc": _iso(last.get("started_at_utc")), "last_run_id": last.get("run_id"),
        },
        "sports": list(SCOPES), "champion_rung": CHAMPION,
        "rungs": [{"id": r, "rung": n, "name": name} for r, n, name, _ in RUNG_META],
        "ladder": ladder, "rolling_bss": rolling, "reliability": reliab, "slate": games, "runs": runs,
        "models": [c | {"sport": SPORT_LABEL[c["sport"]]} for c in production.model_cards(root)],
        "live": live_block(root, games),
    }


def build_site(root: Path, out: Path | None = None) -> Path:
    out = out or root / "site"
    (out / "data").mkdir(parents=True, exist_ok=True)
    for name in ("index.html", "style.css", "app.js", "broadcast_cards.js", "cockpit.js"):
        shutil.copyfile(root / "ui_kit" / "site_assets" / name, out / name)
    (out / ".nojekyll").write_text("")
    dash = build_dashboard(root)
    (out / "data" / "dashboard.json").write_text(json.dumps(dash, indent=1, sort_keys=False, allow_nan=False) + "\n")
    return out / "data" / "dashboard.json"


def main() -> int:
    parser = argparse.ArgumentParser(description="Build site/ and site/data/dashboard.json")
    parser.add_argument("--root", type=Path, default=paths.ROOT)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    logger = RunLogger(args.root / "logs" / "runs.jsonl")
    with logger.stage("site.build") as rec:
        path = build_site(args.root, args.out)
        dash = json.loads(path.read_text())
        rec.row_count = len(dash["slate"])
        rec.extra = {"mode": dash["mode"], "sha256": sha256_bytes(path.read_bytes())}
    print(f"wrote {path} (mode={dash['mode']}, games={len(dash['slate'])})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
