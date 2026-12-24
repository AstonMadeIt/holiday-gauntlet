"""Generate the shareable Obsidian vault cluster for Holiday Gauntlet.

By default notes are written to `<repo>/vault/`. `--vault /path/to/external/vault` writes the same
cluster into an existing Obsidian vault; the target must contain a `.obsidian/` directory (guard),
and `.obsidian/` itself is never read or modified.

Every generated note carries YAML frontmatter, Obsidian `[[wikilinks]]` and a trailing
`<!-- gauntlet-sync:<sha256> -->` marker over the note body. A note whose current content no longer
matches its marker was edited by hand and is left untouched (reported as skipped).

All numbers are copied from deterministic artifacts (`artifacts/backtest/*`, dry-run previews);
this module never computes a published metric differently from `src.ladder`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

from src import paths, production
from src.build_site import SPORT_LABEL, load_dry_runs, load_official, load_settlements, load_slate
from src.score_v2 import model_label
from src.telemetry import RunLogger

MARKER = re.compile(r"\n<!-- gauntlet-sync:([0-9a-f]{64}) -->\n?\Z")
HOME = "Holiday Gauntlet Home"
SPORTS = ("nba", "cfb", "nfl")
"""Sports in the v1 walk-forward baseline note. The production note covers all four."""
RUNG_ORDER = ("home", "elo", "ridge", "catboost", "xgboost", "ensemble")
RUNG_LABEL = {"home": "R0 Home", "elo": "R1 Elo", "ridge": "R2 Ridge", "catboost": "R3 CatBoost",
              "xgboost": "R4 XGBoost", "ensemble": "R5 Ensemble", "market": "Market"}


def _body_hash(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()


def seal(body: str) -> str:
    body = body.rstrip("\n") + "\n"
    return f"{body}\n<!-- gauntlet-sync:{_body_hash(body)} -->\n"


def untouched_or_generated(path: Path) -> bool:
    """True if the file is missing or still exactly as this sync last wrote it."""
    if not path.exists():
        return True
    text = path.read_text()
    m = MARKER.search(text)
    return m is not None and _body_hash(text[: m.start()]) == m.group(1)


def frontmatter(**fields: Any) -> str:
    lines = ["---"]
    for k, v in fields.items():
        if isinstance(v, list):
            lines.append(f"{k}: [{', '.join(str(x) for x in v)}]")
        else:
            lines.append(f"{k}: {v}")
    return "\n".join([*lines, "---", ""])


def link(target: str, alias: str | None = None) -> str:
    return f"[[{target}|{alias}]]" if alias else f"[[{target}]]"


def load_metrics(root: Path) -> dict[str, dict[str, Any]]:
    return {s: json.loads((root / "artifacts" / "backtest" / f"{s}_metrics.json").read_text()) for s in SPORTS
            if (root / "artifacts" / "backtest" / f"{s}_metrics.json").exists()}


def metrics_table(m: dict[str, Any]) -> str:
    rows = ["| rung | priced games | Brier | log-loss | ECE (all games) | BSS vs market | "
            "Brier diff (95% CI, clustered) | shadow Kelly ROI |",
            "|---|---|---|---|---|---|---|---|"]
    for rung in RUNG_ORDER:
        r = m["rungs"][rung]
        vm = r["vs_market"]
        lo, hi = vm["ci95_clustered"]
        rows.append(f"| {RUNG_LABEL[rung]} | {m['games_with_market']} | {vm['brier']:.4f} | {vm['log_loss']:.4f} | "
                    f"{r['ece']:.4f} | "
                    f"{vm['bss']:+.2%} | {vm['brier_diff']:+.4f} ({lo:+.4f}, {hi:+.4f}) | "
                    f"{r['shadow_kelly_quarter']['roi']:+.2%} |")
    mk = m["market"]
    rows.append(f"| **Market** | {m['games_with_market']} | {mk['brier']:.4f} | {mk['log_loss']:.4f} | {mk['ece']:.4f} "
                "| ref | — | — |")
    return "\n".join(rows)


def christmas_rows(root: Path) -> list[dict[str, Any]]:
    dry = load_dry_runs(root)
    slate = {f"{r['sport']}-{r['espn_event_id']}": r for r in load_slate(root)}
    out: list[dict[str, Any]] = []
    for gid, row in slate.items():
        if row["start_ct"][:10] != "2026-12-25" or gid not in dry:
            continue
        d = dry[gid]["doc"]
        m = d["market_snapshot"]
        out.append({"game_id": gid, "sport": SPORT_LABEL[d["sport"]], "away": d["away"], "home": d["home"],
                    "start_utc": d["start_utc"], "p": d["p_home"],
                    "kalshi": (m.get("kalshi") or {}).get("p_home"), "dk": m.get("dk_p_home_shin"),
                    "market": m.get("p_home_devig"),
                    "sha256": hashlib.sha256(dry[gid]["path"].read_bytes()).hexdigest(),
                    "path": dry[gid]["path"].relative_to(root).as_posix(), "flags": d.get("blindspot_flags", [])})
    return sorted(out, key=lambda r: (r["start_utc"], r["game_id"]))


def production_note(root: Path) -> str:
    """Model version per sport, with the numbers that decided it. Everything is copied from the ablation metrics."""
    cards = production.model_cards(root)
    rows = ["| sport | version | role | games | Brier | log-loss | ECE | BSS vs market |",
            "|---|---|---|---|---|---|---|---|"]
    for c in cards:
        for v in ("v1", "v2b_full"):
            role = "**production**" if v == c["production"] else "shadow challenger" if v == c["shadow"] else (
                "replaced" if v == "v1" else "not promoted")
            m = c[v]
            rows.append(f"| {SPORT_LABEL[c['sport']]} | {v} | {role} | {c['games']:,} | {m['brier']:.4f} | "
                        f"{m['log_loss']:.4f} | {m['ece']:.4f} | {m['bss']:+.2%} |")
        k = c["market"]
        rows.append(f"| {SPORT_LABEL[c['sport']]} | market | benchmark | {c['games']:,} | "
                    f"{k['brier']:.4f} | {k['log_loss']:.4f} | {k['ece']:.4f} | ref |")
    why = [f"- **{SPORT_LABEL[c['sport']]}: {c['production']}.** v2b - v1 Brier {c['v2b_minus_v1_brier']:+.5f} "
           f"[{c['ci95'][0]:+.5f}, {c['ci95'][1]:+.5f}]. {c['reason']}" for c in cards]
    return ("# Production models by sport\n\n"
            f"Up: {link(HOME)} · Related: {link('Backtests/2026-12-23-Walk-Forward-Baseline')}, "
            f"{link('ADRs/ADR-001 Zero-Leakage PIT Invariant')}\n\n"
            "Ensembles, walk-forward and out of sample. Every row covers the same games: those with a "
            "closing line.\n\n" + "\n".join(rows) + "\n\n## Why\n\n" + "\n".join(why) +
            "\n\n**No version beats the closing market**, and none adds information to it that these "
            "tests could detect.\n\n"
            "Rules and full tables: `artifacts/backtest/V2_PREREG.md`, `NCAAM_PREREG.md`, `V2_ABLATION.md`, "
            "`v2/NCAAM_TABLES.md`. The policy itself is `src/production.py`.\n")


def freeze_note(root: Path, day: str) -> tuple[str, int, int]:
    """Official freezes whose Eastern date is ``day``, with settlements where they exist."""
    settled = load_settlements(root)
    dates = {f"{r['sport']}-{r['espn_event_id']}": r["espn_query_date_et"] for r in load_slate(root)}
    docs = sorted((o["doc"] for g, o in load_official(root).items() if dates.get(g) == day),
                  key=lambda d: (d["start_utc"], d["game_id"]))
    rows = ["| game | model | Ensemble | Kalshi | DK (Shin) | final | Ensemble Brier | market Brier |",
            "|---|---|---|---|---|---|---|---|"]
    done = []
    for d in docs:
        m, s = d["market_snapshot"], settled.get(d["game_id"])
        tail = "not settled | — | — |"
        if s:
            done.append(s)
            res, sc = s["result"], s["scores"]
            bench = f"{sc['market']['brier']:.4f}" if "market" in sc else "—"
            tail = (f"{d['away']} {res['away_score']:.0f}, {d['home']} {res['home_score']:.0f} | "
                    f"{sc['r5_ensemble']['brier']:.4f} | {bench} |")
        rows.append(f"| {SPORT_LABEL[d['sport']]} {d['away']} @ {d['home']} | {model_label(d)} | "
                    f"{pct(d['p_home']['ensemble'])} | {pct((m.get('kalshi') or {}).get('p_home'))} | "
                    f"{pct(m.get('dk_p_home_shin'))} | {tail}")
    summary = json.loads((root / "scores" / "summary.json").read_text()) if done else {}
    total = ""
    if done and len(done) == summary["scored"]:
        a = summary["scopes"]["ALL"]
        e, k = a["rungs"]["r5_ensemble"], a["rungs"]["market"]
        total = (f"\n**{len(done)} of {len(docs)} settled.** Ensemble Brier {e['brier']:.4f}, "
                 f"log-loss {e['log_loss']:.4f}. Market Brier {k['brier']:.4f}, log-loss {k['log_loss']:.4f}. "
                 "A sample this small cannot show skill either way.\n")
    tags = "\n".join(f"- `freeze/{d['game_id']}` frozen {d['frozen_at_utc'][:19]}Z" for d in docs)
    return (f"# Official freezes, {day}\n\nUp: {link(HOME)} · Related: "
            f"{link('ADRs/ADR-003 Atomic Freeze & Git Tag Provenance')}, {link('Blindspots/Registry')}\n\n"
            "Home win probability as frozen, then the result scored from the tagged bytes.\n\n" + "\n".join(rows) + "\n"
            + total + f"\n## Tags\n\n{tags}\n", len(docs), len(done))


def pct(x: float | None) -> str:
    return "—" if x is None else f"{x:.1%}"


# --- notes ------------------------------------------------------------------------------------------

ADRS = {
    "ADR-001 Zero-Leakage PIT Invariant": (
        """## Context
A forecasting benchmark is only meaningful if every prediction could have been made before the game.
Backtests that leak future results look impressive and mean nothing.

## Decision
- Features are produced by one time-ordered event queue (`src/features.py`): a *snapshot* at
  `as_of_utc = start_utc - 10 min` reads team state; an *update* folds in a result at `completed_at`.
  At equal timestamps snapshots run first, so a row only sees games with `completed_at < as_of_utc`.
- `completed_at` is a conservative upper bound (start + generous game length).
- Training for any prediction uses only games completed before its `as_of_utc` (walk-forward; refits on a
  fixed per-sport cadence). Calibration and blend weights are fit on earlier out-of-fold predictions only.
- `tests/test_leakage.py` perturbs every input at or after a cutoff and requires bit-identical features and
  predictions before it.

## Consequences
Honest, usually humbling numbers: see """ + link("Backtests/2026-12-23-Walk-Forward-Baseline") + """.
"""),
    "ADR-002 Read-Only Market Benchmark": (
        """## Context
The market aggregates information (injuries, lineups, motivation) that public box-score history lacks.
Beating it is the hard bar; using it as a feature would make the comparison meaningless.

## Decision
- Market prices are snapshotted into each freeze for comparison only and marked `read_only: true`.
- Feature columns are checked against forbidden name fragments (`market`, `odds`, `moneyline`, `devig`,
  `kalshi`, `dk_`, `ml_`, `spread`, ...) by `assert_feature_columns` in `src/features.py`.
- Live benchmark: de-vigged Kalshi mid at freeze time, DraftKings (Shin de-vig) as fallback.
- Backtest benchmark: historical closing sportsbook lines, de-vigged.
- BSS vs market is reported with paired bootstrap 95% CIs; no claim of beating the market unless the CI
  excludes zero.

## Consequences
The ladder is judged against the strongest public baseline, not against a coin flip.
"""),
    "ADR-003 Atomic Freeze & Git Tag Provenance": (
        """## Context
Local clocks can be wrong and files can be edited. Public proof needs content addressing and a public
timestamp.

## Decision
- `src/freeze_v2.py` writes one canonical JSON per game, published with `os.link` (fails if the name
  exists), so a freeze is never overwritten or seen half-written. The deadline
  `now < start_utc - 10 min` is checked before work and again right before the link.
- Official freezes live at `freeze/<game_id>.json` with `freeze/<game_id>.receipt.json` (SHA-256, bytes).
- Each freeze is committed and annotated-tagged `freeze/<game_id>`; pushing the tag makes the time public.
- `src/score_v2.py` scores **only** `git show freeze/<game_id>:freeze/<game_id>.json`, requiring tag bytes ==
  working tree == HEAD, receipt SHA-256 match, `frozen_at_utc < start_utc - 10 min`, `as_of_utc < start_utc`
  and tag commit time `< start_utc`.
- Dry runs go to `artifacts/dry_run/<date>/<run_id>/`, carry `mode: dry_run`, and are never scored.
- A missed freeze is recorded as missed, never back-filled.

## Consequences
Anyone can clone the repo with tags and re-verify every published probability.
"""),
    "ADR-004 Deterministic Math vs Bounded Post-Game Agent": (
        """## Context
LLM agents are useful for reading context and writing explanations, and dangerous when they can touch
numbers.

## Decision
- Code owns every number: features, fits, freezes, scores, CIs, `site/data/dashboard.json`, and the
  generated notes in this vault.
- Agents act only **after** settlement and only as narrators: post-mortems, miss taxonomy, blindspot
  proposals and ADR drafts (see `skills/morning-postmortem/SKILL.md`).
- Agents never modify `freeze/`, tags, `scores/`, model artifacts or dashboard metrics. Any number quoted
  in a narrative must be copied from a tagged receipt or `scores/` and cite it.

## Consequences
Narrative can be wrong without corrupting the benchmark; the benchmark stays reproducible.
"""),
}

BLINDSPOTS = [
    ("injuries_and_lineups_not_modelled", "all", "No injury/lineup feed enters the model; late scratches are unseen."),
    ("quarterback_changes_not_modelled", "NFL", "Starting QB changes are not modelled."),
    ("late_season_resting_starters_risk", "NFL", "Week 17-18 teams with seeding locked may rest starters."),
    ("opt_outs_and_transfers_not_modelled", "CFP", "Bowl opt-outs and portal transfers are not modelled."),
    ("neutral_site", "CFP", "Neutral site: no home edge; bowl environments differ from regular season."),
    ("pending_prior_games", "all", "Earlier games not yet final at feature time."),
    ("stale_results", "all", "An earlier game has no result; official freezes halt until `src.refresh`."),
    ("early_season", "all", "Fewer than 5 games played this season."),
    ("market_snapshot_stale", "all", "Market snapshot older than 30 minutes at freeze time."),
    ("model_market_gap_over_10pp", "all", "Ensemble and market differ by more than 10 points."),
    ("markets_disagree_over_3pp", "all", "Kalshi and DraftKings differ by more than 3 points."),
    ("kalshi_missing / sportsbook_missing / no_market_benchmark", "all", "Benchmark coverage gaps."),
]


def build_notes(root: Path) -> dict[str, str]:
    metrics = load_metrics(root)
    xmas = christmas_rows(root)
    notes: dict[str, str] = {}
    total = sum(m["games"] for m in metrics.values())
    generated = "2026-12-23"

    for name, body in ADRS.items():
        notes[f"ADRs/{name}.md"] = frontmatter(
            title=f'"{name}"', type="adr", status="accepted", date="2026-12-23", tags=["adr", "holiday-gauntlet"],
        ) + f"# {name}\n\nUp: {link(HOME)}\n\n{body}"

    bt = "Backtests/2026-12-23-Walk-Forward-Baseline"
    parts = [frontmatter(title='"Walk-forward baseline, 2026-12-23"', type="backtest", date="2026-12-23",
                         games=total, tags=["backtest", "walk-forward", "holiday-gauntlet"]),
             "# Walk-forward baseline, 2026-12-23\n",
             f"Up: {link(HOME)} · Related: {link('ADRs/ADR-001 Zero-Leakage PIT Invariant')}, "
             f"{link('ADRs/ADR-002 Read-Only Market Benchmark')}\n",
             f"Strict walk-forward out-of-sample evaluation on **{total:,} historical games** "
             f"({', '.join(f'{SPORT_LABEL[s]} {m["games"]:,}' for s, m in metrics.items())}). "  # noqa: E501
             "Each prediction uses only games completed before its as-of time (T-10 min). BSS is computed on "
             "games with a closing market line.\n"]
    for s, m in metrics.items():
        parts.append(f"## {SPORT_LABEL[s]}\n\n{metrics_table(m)}\n")
    losers = []
    for s, m in metrics.items():
        best = max(RUNG_ORDER, key=lambda r: m["rungs"][r]["vs_market"]["bss"])
        losers.append(f"- **{SPORT_LABEL[s]}**: best rung {RUNG_LABEL[best]} at "
                      f"{m['rungs'][best]['vs_market']['bss']:+.2%} BSS vs market.")
    parts.append("## Honest read\n\n**No model beats the closing market yet.** Every rung has negative BSS in every "
                 "sport, and the ensemble's clustered CI excludes zero everywhere.\n\n" + "\n".join(losers) +
                 "\n\n- CatBoost and XGBoost do not beat Ridge on Brier in any sport: with ~22 numeric PIT features "
                 "and a few thousand games per sport, boosted trees add variance, not signal.\n"
                 "- The ensemble is best or near-best in each sport, as expected from averaging.\n"
                 "- The gap to the market is largely information the model does not have: injuries, lineups, QB "
                 f"status, rest/motivation (see {link('Blindspots/Registry')}).\n"
                 "- Shadow Kelly is a paper diagnostic at vig-inclusive prices, never a wager.\n")
    notes[f"{bt}.md"] = "\n".join(parts)

    rows = ["| flag | scope | meaning |", "|---|---|---|", *[f"| `{c}` | {s} | {d} |" for c, s, d in BLINDSPOTS]]
    notes["Blindspots/Registry.md"] = frontmatter(
        title='"Blindspot registry"', type="blindspots", date="2026-12-23", tags=["blindspots", "holiday-gauntlet"],
    ) + ("# Blindspot registry\n\n"
         f"Up: {link(HOME)} · Related: {link('ADRs/ADR-002 Read-Only Market Benchmark')}\n\n"
         "Blindspots are known reasons a forecast may be wrong. They are written into each freeze by "
         "`src/freeze_v2.py::blindspots`, shown on the site, and read by people and post-mortems. They are "
         "**never** model inputs.\n\n" + "\n".join(rows) +
         "\n\n## Proposals\n\n_Post-mortems append proposals here; adoption requires a deterministic test._\n")

    sl = "Slates/2026-12-25-Christmas-Preview"
    lines = ["| game | start (UTC) | R0 | R1 Elo | R2 Ridge | R3 CatBoost | R4 XGBoost | R5 Ensemble | Kalshi |"
             " DK (Shin) |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for r in xmas:
        p = r["p"]
        lines.append(f"| {r['sport']} {r['away']} @ {r['home']} | {r['start_utc'][:16].replace('T', ' ')} | "
                     + " | ".join(pct(p[k]) for k in RUNG_ORDER) + f" | {pct(r['kalshi'])} | {pct(r['dk'])} |")
    receipts = [f"- `{r['game_id']}` · `{r['path']}` · sha256 `{r['sha256']}`" for r in xmas]
    notes[f"{sl}.md"] = frontmatter(
        title='"Christmas Day preview, 2026-12-25"', type="slate", date="2026-12-25", mode="DRY_RUN_PREVIEW",
        games=len(xmas), tags=["slate", "dry-run-preview", "holiday-gauntlet"],
    ) + ("# Christmas Day preview, 2026-12-25\n\n"
         f"Up: {link(HOME)} · Related: {link(bt)}, {link('Blindspots/Registry')}, "
         f"{link('ADRs/ADR-003 Atomic Freeze & Git Tag Provenance')}\n\n"
         "> [!warning] DRY_RUN_PREVIEW\n"
         "> These are dry-run freezes: real ladder output and real Kalshi / DraftKings quotes captured on "
         "Dec 23, 2026. They are **not** official receipts and are not git-tagged. The official freezes are "
         "written at T-10 min before each start.\n\n"
         "Home win probability.\n\n" + "\n".join(lines) + "\n\n## Preview files\n\n" + "\n".join(receipts) + "\n")

    prod = "Backtests/2026-12-23-Production-Models"
    notes[f"{prod}.md"] = frontmatter(
        title='"Production models by sport"', type="backtest", date="2026-12-23", tags=["backtest", "holiday-gauntlet"],
    ) + production_note(root)
    slates = []
    dates = {f"{r['sport']}-{r['espn_event_id']}": r["espn_query_date_et"] for r in load_slate(root)}
    for day in sorted({dates[g] for g in load_official(root) if g in dates}):
        body, n, done = freeze_note(root, day)
        slates.append(f"Slates/{day}-Official-Freezes")
        notes[f"{slates[-1]}.md"] = frontmatter(
            title=f'"Official freezes, {day}"', type="slate", date=day, mode="OFFICIAL", games=n, settled=done,
            tags=["slate", "freeze", "settlement", "holiday-gauntlet"]) + body

    idx = [f"- {link('ADRs/' + n)}" for n in ADRS]
    notes[f"{HOME}.md"] = frontmatter(
        title='"Holiday Gauntlet Home"', type="index", generated=generated, tags=["holiday-gauntlet", "index"],
    ) + ("# Holiday Gauntlet Home\n\n"
         "Receipted, zero-leakage, multi-sport forecasting benchmark: NFL, NBA, CFP bowls and "
         "NCAA D-I men's basketball, Dec 23 2026 - Jan 5 2027.\n\n"
         "- Live console: [astonmadeit.github.io/holiday-gauntlet](https://astonmadeit.github.io/holiday-gauntlet/)\n"
         "- Code: [AstonMadeIt/holiday-gauntlet](https://github.com/AstonMadeIt/holiday-gauntlet)\n"
         "- Telemetry: `logs/runs.jsonl` · Dashboard data: `site/data/dashboard.json`\n\n"
         "## Decisions\n\n" + "\n".join(idx) + "\n\n"
         f"## Evidence\n\n- {link(bt)} ({total:,} historical games)\n- {link(prod)}\n- {link(sl)}\n"
         + "".join(f"- {link(x)}\n" for x in slates) +
         f"- {link('Blindspots/Registry')}\n\n"
         "## Folders\n\n- `ADRs/` architecture decision records\n- `Backtests/` walk-forward evaluations\n"
         "- `Slates/` per-day slate notes\n- `Blindspots/` registry and proposals\n"
         "- `Postmortems/` written by the bounded morning analyst after settlement\n")
    return notes


def resolve_target(root: Path, vault: Path | None) -> Path:
    if vault is None:
        return root / "vault"
    vault = vault.expanduser().resolve()
    if not (vault / ".obsidian").is_dir():
        raise SystemExit(f"{vault} is not an Obsidian vault (no .obsidian/ directory); refusing to write")
    return vault


def sync(root: Path, target: Path) -> dict[str, list[str]]:
    report: dict[str, list[str]] = {"written": [], "unchanged": [], "skipped_hand_edited": []}
    for rel, body in build_notes(root).items():
        path = target / rel
        if ".obsidian" in path.relative_to(target).parts:
            raise RuntimeError("refusing to write inside .obsidian")
        content = seal(body)
        if not untouched_or_generated(path):
            report["skipped_hand_edited"].append(rel)
            continue
        if path.exists() and path.read_text() == content:
            report["unchanged"].append(rel)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        report["written"].append(rel)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate the Obsidian vault cluster")
    parser.add_argument("--vault", type=Path, default=None, help="external Obsidian vault (must contain .obsidian/)")
    parser.add_argument("--root", type=Path, default=paths.ROOT)
    args = parser.parse_args()
    target = resolve_target(args.root, args.vault)
    logger = RunLogger(args.root / "logs" / "runs.jsonl")
    with logger.stage("vault.sync", extra_target=str(target)) as rec:
        report = sync(args.root, target)
        rec.row_count = len(report["written"]) + len(report["unchanged"])
        rec.extra = {k: len(v) for k, v in report.items()}
    print(json.dumps({"target": str(target), **report}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
