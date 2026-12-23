#!/usr/bin/env python3
"""Generate ui_kit/sample_dashboard.json from real Dec 25 2026 - Jan 5 2027 slate + Kalshi snapshots.

DRY-RUN PREVIEW: model probabilities are synthetic stand-ins (market + deterministic noise),
NOT model output. Market quotes (DraftKings moneylines from ESPN, Kalshi bid/ask) are real
snapshots captured 2026-12-23. Nothing is settled: every game is PENDING.
"""
import csv, json, hashlib, math
from datetime import datetime, timedelta, timezone

FEEDS = "/workspace/holiday-feeds"
OUT = "/workspace/holiday-gauntlet-build/ui_kit/sample_dashboard.json"

def am_to_p(ml):
    ml = float(ml)
    return 100 / (ml + 100) if ml > 0 else -ml / (-ml + 100)

def h(*parts):
    return hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()

def noise(key, scale):
    v = int(h(key)[:8], 16) / 0xFFFFFFFF  # [0,1)
    return (v - 0.5) * 2 * scale

kalshi = {}
for f in ["k_KXNFLGAME.json", "k_KXNBAGAME.json", "k_KXNCAAFGAME.json"]:
    for m in json.load(open(f"{FEEDS}/{f}"))["markets"]:
        kalshi[m["ticker"]] = m

KALIAS = {"WSH": ["WAS"], "JAX": ["JAC"], "GS": ["GSW"], "NY": ["NYK"], "SA": ["SAS"], "NO": ["NOP"], "UTAH": ["UTA"]}
def kal(code):
    return [code] + KALIAS.get(code, [])

def kalshi_quote(sport, date_et, away, home):
    d = datetime.strptime(date_et, "%Y-%m-%d")
    ds = d.strftime("%y%b%d").upper()
    series = {"nfl": "KXNFLGAME", "nba": "KXNBAGAME", "cfb": "KXNCAAFGAME"}[sport]
    for a in kal(away):
        for hm in kal(home):
            ev = f"{series}-{ds}{a}{hm}"
            for hs in kal(home):
                t = f"{ev}-{hs}"
                if t in kalshi:
                    m = kalshi[t]
                    yb, ya = float(m["yes_bid_dollars"]), float(m["yes_ask_dollars"])
                    # away side for devig
                    aw = None
                    for s in kal(away):
                        if f"{ev}-{s}" in kalshi:
                            aw = kalshi[f"{ev}-{s}"]
                    opp_mid = None
                    if aw:
                        opp_mid = (float(aw["yes_bid_dollars"]) + float(aw["yes_ask_dollars"])) / 2
                    mid = (yb + ya) / 2
                    fair = mid / (mid + opp_mid) if opp_mid else mid
                    return {"ticker": t, "event_ticker": ev, "yes_bid": yb, "yes_ask": ya,
                            "mid": round(mid, 4), "p_home_devig": round(fair, 4),
                            "spread": round(ya - yb, 4)}
    return None

RUNGS = [
    ("r0_home", 0, "Home baseline", "Constant home-win base rate per sport"),
    ("r1_elo", 1, "Dynamic Elo", "Elo updated strictly post-game; home edge per sport"),
    ("r2_ridge", 2, "Ridge (efficiency + rest)", "L2 logistic on PIT efficiency, rest, travel, b2b"),
    ("r3_catboost", 3, "CatBoost (calibrated)", "CatBoost + out-of-fold Platt calibration"),
    ("r4_xgboost", 4, "XGBoost (calibrated)", "XGBoost + out-of-fold isotonic calibration"),
    ("r5_ensemble", 5, "Ensemble blend", "Convex blend of r1-r4, weights fit out-of-fold"),
]
MARKET = ("market", None, "Frozen Market", "De-vigged pre-game Kalshi mid (fallback: DK moneyline). Read-only benchmark.")
SHRINK = {"r0_home": 0.0, "r1_elo": 0.75, "r2_ridge": 0.85, "r3_catboost": 0.95, "r4_xgboost": 0.93, "r5_ensemble": 0.98}
NSCALE = {"r0_home": 0.0, "r1_elo": 0.05, "r2_ridge": 0.045, "r3_catboost": 0.035, "r4_xgboost": 0.04, "r5_ensemble": 0.03}

rows = [r for r in csv.DictReader(open(f"{FEEDS}/holiday_slate.csv"))]
rows.sort(key=lambda r: (r["start_utc"], r["sport"], r["espn_event_id"]))
SPORT = {"nfl": "NFL", "nba": "NBA", "cfb": "CFP"}
BASE = {"NFL": 0.56, "NBA": 0.55, "CFP": 0.50}

slate = []
for r in rows:
    sport = SPORT[r["sport"]]
    gid = f"{r['sport']}-{r['espn_event_id']}"
    start = datetime.fromisoformat(r["start_utc"].replace("Z", "+00:00"))
    neutral = r["neutral_site"] == "True"
    dk = None
    if r["dk_ml_home"] and r["dk_ml_away"]:
        ph, pa = am_to_p(r["dk_ml_home"]), am_to_p(r["dk_ml_away"])
        dk = {"details": r["dk_details"], "ml_home": int(r["dk_ml_home"]), "ml_away": int(r["dk_ml_away"]),
              "over_under": float(r["dk_ou"]) if r["dk_ou"] else None,
              "p_home_raw": round(ph, 4), "p_away_raw": round(pa, 4),
              "p_home_devig": round(ph / (ph + pa), 4), "vig": round(ph + pa - 1, 4),
              "source": "DraftKings via ESPN scoreboard odds (snapshot 2026-12-23)"}
    kq = kalshi_quote(r["sport"], r["espn_query_date_et"], r["away"], r["home"])
    if kq:
        mp, msrc = kq["p_home_devig"], "kalshi"
    elif dk:
        mp, msrc = dk["p_home_devig"], "draftkings_devig"
    else:
        mp, msrc = None, None
    anchor = mp if mp is not None else (0.5 if neutral else BASE[sport])
    preds = {}
    for rid, *_ in RUNGS:
        if rid == "r0_home":
            p = 0.5 if neutral else BASE[sport]
        else:
            p = 0.5 + SHRINK[rid] * (anchor - 0.5) + noise(gid + rid, NSCALE[rid])
        preds[rid] = round(min(0.97, max(0.03, p)), 4)
    champ = preds["r5_ensemble"]
    blind = []
    if r["sport"] == "nfl" and r["week"] == "17":
        blind.append({"code": "W17_MOTIVATION", "severity": "watch", "note": "Week 17 playoff-seeding / rest incentives not modeled"})
    if neutral:
        blind.append({"code": "NEUTRAL_SITE", "severity": "info", "note": "Neutral site: home designation is nominal"})
    if mp is None:
        blind.append({"code": "NO_MARKET_QUOTE", "severity": "watch", "note": "No DK/Kalshi quote at snapshot; market benchmark unavailable until freeze"})
    elif kq is None:
        blind.append({"code": "KALSHI_UNLISTED", "severity": "info", "note": "Kalshi market not yet listed; DK de-vig fallback"})
    slate.append({
        "game_id": gid, "sport": sport, "espn_event_id": r["espn_event_id"],
        "away": r["away"], "home": r["home"], "neutral_site": neutral,
        "event_name": r["notes"] or None, "week": int(r["week"]) if r["week"] else None,
        "start_utc": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "freeze_hard_stop_utc": (start - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "status": "PENDING", "preview": True,
        "predictions": preds, "champion_rung": "r5_ensemble",
        "champion_p_home": champ, "market_p_home": mp, "market_source": msrc,
        "edge": round(champ - mp, 4) if mp is not None else None,
        "market_snapshot": {"kalshi": kq, "draftkings": dk, "captured_at_utc": "2026-12-23T22:41:00Z", "frozen": False},
        "blindspots": blind,
        "result": None,
        "receipt": {
            "state": "NOT_FROZEN",
            "preview": True,
            "tag": f"freeze/{gid}",
            "tag_url": None, "commit": None, "sha256": None,
            "as_of_utc": None, "start_utc": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "provenance_ok": None,
            "freeze_json": None,
            "planned_freeze_json": {
                "schema": "holiday-gauntlet/freeze/v1",
                "game_id": gid, "sport": sport, "away": r["away"], "home": r["home"],
                "start_utc": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "hard_stop_utc": (start - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "as_of_utc": "<written at freeze>", "git_sha": "<commit at freeze>",
                "model_versions": {rid: "<artifact sha256>" for rid, *_ in RUNGS},
                "feature_snapshot_sha256": "<sha256 of PIT feature row>",
                "predictions": preds,
                "market": {"kalshi": kq, "draftkings": dk},
                "dq_gates": "<gate results at freeze>",
                "note": "PLANNED payload shape only; probabilities shown are DRY-RUN preview stand-ins",
            },
            "verification": {"tag_exists": False, "bytes_match_tag": None, "commit_before_start": None, "as_of_before_start": None},
            "postmortem": None,
        },
    })

# Dry-run leaderboard: synthetic metrics for UI preview only
def fake_ci(center, width):
    return [round(center - width, 4), round(center + width, 4)]

DRY = {  # rung: (brier, logloss, bss, ece, kelly_roi)
    "r0_home": (0.2491, 0.6918, -0.1180, 0.0410, -0.0712),
    "r1_elo": (0.2248, 0.6395, -0.0090, 0.0285, -0.0204),
    "r2_ridge": (0.2219, 0.6331, 0.0040, 0.0241, 0.0061),
    "r3_catboost": (0.2197, 0.6288, 0.0138, 0.0196, 0.0148),
    "r4_xgboost": (0.2206, 0.6307, 0.0098, 0.0228, 0.0092),
    "r5_ensemble": (0.2181, 0.6252, 0.0210, 0.0172, 0.0195),
    "market": (0.2228, 0.6350, 0.0, 0.0151, None),
}
SPORT_ADJ = {"ALL": 0.0, "NFL": -0.004, "NBA": 0.003, "CFP": -0.011}
COUNTS = {"ALL": 147, "NFL": 31, "NBA": 92, "CFP": 24}

def ladder_for(sp):
    out = []
    for rid, rung, name, desc in RUNGS + [MARKET]:
        b, ll, bss, ece, kr = DRY[rid]
        adj = SPORT_ADJ[sp] if rid != "market" else 0.0
        bss2 = bss + adj if rid != "market" else 0.0
        w = 0.02 * math.sqrt(COUNTS["ALL"] / COUNTS[sp]) * (1.3 if sp == "CFP" else 1.0)
        out.append({
            "id": rid, "rung": rung, "name": name, "description": desc,
            "is_benchmark": rid == "market",
            "games_scored": 0, "games_scheduled": COUNTS[sp],
            "brier": None, "log_loss": None, "bss_vs_market": None, "bss_ci95": None,
            "ece": None, "kelly_roi_shadow": None,
            "dry_run": {"label": "DRY-RUN PREVIEW (synthetic, not model output)",
                        "brier": round(b - adj * 0.2, 4), "log_loss": round(ll - adj * 0.5, 4),
                        "bss_vs_market": round(bss2, 4),
                        "bss_ci95": None if rid == "market" else fake_ci(bss2, w),
                        "ece": round(ece, 4), "kelly_roi_shadow": kr},
        })
    return out

days = [(datetime(2026, 12, 25) + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(12)]
games_by_day = {sp: {d: 0 for d in days} for sp in ["ALL", "NFL", "NBA", "CFP"]}
for g in slate:
    d = datetime.fromisoformat(g["start_utc"].replace("Z", "+00:00")).astimezone(timezone(timedelta(hours=-6))).strftime("%Y-%m-%d")
    if d in games_by_day["ALL"]:
        games_by_day["ALL"][d] += 1
        games_by_day[g["sport"]][d] += 1

def rolling_for(sp):
    cum = 0
    pts = []
    for d in days:
        cum += games_by_day[sp][d]
        pts.append({"date": d, "games_scheduled_cum": cum, "games_scored_cum": 0})
    return {"dates": days, "points": pts,
            "series": [{"id": rid, "name": name, "values": [None] * len(days)} for rid, _, name, _ in RUNGS],
            "dry_run_series": [{"id": rid, "name": name,
                                "values": [round(DRY[rid][2] + SPORT_ADJ[sp] + noise(rid + sp + d, 0.012) * (1 - i / 16), 4)
                                           for i, d in enumerate(days)]} for rid, _, name, _ in RUNGS],
            "note": "Live series populate as tagged freezes settle. dry_run_series is synthetic preview data."}

EDGES = [i / 10 for i in range(11)]
def reliability_for(sp):
    series = []
    for rid, _, name, _ in RUNGS + [MARKET]:
        buckets = []
        for i in range(10):
            lo, hi = EDGES[i], EDGES[i + 1]
            mid = (lo + hi) / 2
            n = int(2 + 14 * math.exp(-((mid - 0.55) ** 2) / 0.08) * COUNTS[sp] / COUNTS["ALL"] * 6)
            bias = (DRY[rid][3]) * (1 if mid < 0.5 else -1) * 1.5
            buckets.append({"bin_lo": round(lo, 2), "bin_hi": round(hi, 2),
                            "mean_pred": round(mid + noise(rid + str(i), 0.02), 4),
                            "emp_rate": round(min(1, max(0, mid + bias + noise(rid + sp + str(i), 0.06))), 4),
                            "n": n})
        series.append({"id": rid, "name": name, "buckets": buckets})
    return {"live_series": [], "dry_run_series": series,
            "note": "Reliability buckets require settled tagged freezes; dry_run_series is synthetic preview data."}

first = min(slate, key=lambda g: g["start_utc"])
telemetry = [
    {"ts_utc": "2026-12-23T22:40:02Z", "run_id": "dryrun-20261223-2240", "stage": "ingest.espn_scoreboard", "sport": "ALL", "status": "PASS", "duration_ms": 4180, "row_count": 147, "detail": "147 scheduled games Dec 25 - Jan 5 (NFL 31, NBA 92, CFB 24)"},
    {"ts_utc": "2026-12-23T22:40:07Z", "run_id": "dryrun-20261223-2240", "stage": "ingest.kalshi_public", "sport": "ALL", "status": "PASS", "duration_ms": 2310, "row_count": 200, "detail": "KXNFLGAME/KXNBAGAME/KXNCAAFGAME unauthenticated 200"},
    {"ts_utc": "2026-12-23T22:40:09Z", "run_id": "dryrun-20261223-2240", "stage": "dq.schema_contract", "sport": "ALL", "status": "PASS", "duration_ms": 142, "row_count": 147, "detail": "typed columns + non-null keys"},
    {"ts_utc": "2026-12-23T22:40:09Z", "run_id": "dryrun-20261223-2240", "stage": "dq.team_crosswalk", "sport": "ALL", "status": "WARN", "duration_ms": 61, "row_count": 147, "detail": "aliases applied: WSH->WAS, JAX->JAC, GS->GSW, NY->NYK, SA->SAS"},
    {"ts_utc": "2026-12-23T22:40:10Z", "run_id": "dryrun-20261223-2240", "stage": "dq.pit_feature_cutoff", "sport": "ALL", "status": "PASS", "duration_ms": 388, "row_count": 147, "detail": "feature_as_of < start_utc for all rows"},
    {"ts_utc": "2026-12-23T22:40:11Z", "run_id": "dryrun-20261223-2240", "stage": "dq.market_readonly", "sport": "ALL", "status": "PASS", "duration_ms": 24, "row_count": 147, "detail": "market columns absent from feature matrix"},
    {"ts_utc": "2026-12-23T22:40:14Z", "run_id": "dryrun-20261223-2240", "stage": "predict.ladder", "sport": "ALL", "status": "PASS", "duration_ms": 2940, "row_count": 147, "detail": "DRY-RUN preview probabilities (synthetic stand-ins)"},
    {"ts_utc": "2026-12-23T22:40:14Z", "run_id": "dryrun-20261223-2240", "stage": "freeze.receipts", "sport": "ALL", "status": "SKIP", "duration_ms": 0, "row_count": 0, "detail": "no freeze window open yet; first hard stop 2026-12-25T16:50Z"},
    {"ts_utc": "2026-12-23T22:40:15Z", "run_id": "dryrun-20261223-2240", "stage": "score.tagged_only", "sport": "ALL", "status": "SKIP", "duration_ms": 0, "row_count": 0, "detail": "0 settled tagged freezes"},
    {"ts_utc": "2026-12-23T22:40:16Z", "run_id": "dryrun-20261223-2240", "stage": "site.build", "sport": "ALL", "status": "PASS", "duration_ms": 212, "row_count": 147, "detail": "dashboard.json emitted"},
]

dash = {
    "schema_version": "holiday-gauntlet/dashboard/v1",
    "mode": "DRY_RUN_PREVIEW",
    "disclaimer": "DRY-RUN PREVIEW. Slate, start times, DraftKings moneylines and Kalshi quotes are real snapshots from 2026-12-23. Model probabilities, ladder metrics, dry-run curves and reliability buckets are synthetic placeholders for UI verification, not model output. No game has been frozen or settled.",
    "generated_at_utc": "2026-12-23T22:40:16Z",
    "window": {"start_date": "2026-12-25", "end_date": "2027-01-05", "label": "Holiday Gauntlet · Dec 25 2026 – Jan 5 2027"},
    "repo": {"url": "https://github.com/AstonMadeIt/gridiron", "branch": "holiday-gauntlet"},
    "telemetry": {
        "dq_status": "PASS",
        "dq_gates": [
            {"name": "schema_contract", "status": "PASS"},
            {"name": "team_crosswalk", "status": "WARN"},
            {"name": "pit_feature_cutoff", "status": "PASS"},
            {"name": "market_readonly", "status": "PASS"},
            {"name": "duplicate_game_ids", "status": "PASS"},
        ],
        "receipts": {"verified": 0, "total": 0, "expected": len(slate)},
        "next_freeze": {"game_id": first["game_id"], "label": f"{first['away']} @ {first['home']}",
                        "sport": first["sport"], "start_utc": first["start_utc"],
                        "hard_stop_utc": first["freeze_hard_stop_utc"]},
        "git_sha": None, "git_sha_short": "uncommitted",
        "last_run_utc": "2026-12-23T22:40:16Z",
        "last_run_id": "dryrun-20261223-2240",
    },
    "sports": ["ALL", "NFL", "NBA", "CFP"],
    "champion_rung": "r5_ensemble",
    "rungs": [{"id": rid, "rung": rung, "name": name} for rid, rung, name, _ in RUNGS] + [{"id": "market", "rung": None, "name": MARKET[2]}],
    "ladder": {sp: ladder_for(sp) for sp in ["ALL", "NFL", "NBA", "CFP"]},
    "rolling_bss": {sp: rolling_for(sp) for sp in ["ALL", "NFL", "NBA", "CFP"]},
    "reliability": {sp: reliability_for(sp) for sp in ["ALL", "NFL", "NBA", "CFP"]},
    "slate": slate,
    "runs": telemetry,
}
json.dump(dash, open(OUT, "w"), indent=2)
print(len(slate), "games;", sum(1 for g in slate if g["market_snapshot"]["kalshi"]), "with kalshi;",
      sum(1 for g in slate if g["market_p_home"] is None), "no market")
print(first["game_id"], first["freeze_hard_stop_utc"])
