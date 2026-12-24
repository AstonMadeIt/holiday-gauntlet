# Holiday Gauntlet — Architecture

**Receipted, zero-leakage, multi-sport live forecasting benchmark.**
NFL Weeks 16–17 · NBA · CFP / bowl games — **Dec 25, 2026 → Jan 5, 2027** (147 scheduled games at the Dec 23 snapshot: NFL 31, NBA 92, CFB bowls 24).

The design goal is simple to state and hard to fake: *every probability shown publicly was committed before the game started, can be re-derived from tagged bytes, and is scored with proper scoring rules against a frozen, de-vigged market.* Everything else — UI, agents, post-mortems — is subordinate to that claim.

---

## 1. System at a glance

```
          ┌────────────── free public feeds ($0) ──────────────┐
          │ ESPN scoreboards (per-day ?dates=YYYYMMDD)          │
          │   └─ DraftKings moneylines (pre-game only)          │
          │ Kalshi public markets: KXNFLGAME / KXNBAGAME /       │
          │   KXNCAAFGAME (unauthenticated; yes_bid/ask_dollars) │
          │ Historical: nflverse + sportsdataverse Parquet      │
          └───────────────────────┬────────────────────────────┘
                                  ▼
   ingest ──► normalize + team_xref ──► DQ GATES (circuit breaker)
                                  ▼
                 point-in-time feature store (`src/features.py`, Polars; DuckDB DQ gates)
                                  ▼
        model ladder  R0 Home → R1 Elo → R2 Ridge → R3 CatBoost → R4 XGBoost → R5 Ensemble
                                  ▼
      FREEZE (T−10m hard stop): predictions + market snapshot + provenance  ──► freeze/<game_id>.json
                                  ▼
                   atomic commit + annotated Git tag  freeze/<game_id>  ──► push
                                  ▼
      game played ──► SETTLE & SCORE (tagged freezes only; git show <tag>:<path>)
                                  ▼
          Brier · Log-loss · BSS vs Market · paired bootstrap CI · ECE · shadow Kelly
                                  ▼
         src/build_site.py ──► site/ (ui_kit assets + site/data/dashboard.json) ──► GitHub Pages
                                  ▼
         morning post-mortem agent (bounded, read-only on numbers) ──► Obsidian vault cluster
```

Telemetry for every stage is appended as one JSON object per line to `logs/runs.jsonl` (`ts_utc, run_id, stage, sport, status, duration_ms, row_count, detail`).

---

## 2. Invariants

These are non-negotiable. A change that weakens any of them is a breaking change and needs an ADR in the vault.

### I1 — Zero-leakage point-in-time (PIT) contract
- Every feature row carries `feature_as_of_utc`; it must satisfy `feature_as_of_utc < start_utc` for the game it describes.
- Ratings (Elo, efficiency) update **strictly after** a game is final. A game's own result, box score, or in-game state never enters its own features.
- Training for a freeze at time *t* uses only games with `final_utc < t`. Walk-forward only; no random K-fold across time.
- Calibration (Platt / isotonic) and ensemble weights are fit **out-of-fold** on earlier folds only.
- Enforced by tests: **future-perturbation** — mutate every input dated ≥ cutoff, recompute features/predictions for games before the cutoff, assert bit-identical outputs. Plus explicit cutoff assertions in the DQ gates.

### I2 — Market is a read-only benchmark
- Market prices (Kalshi mid, DraftKings moneyline) are snapshotted into the freeze for comparison only.
- Market columns must never appear in the model feature matrix. DQ gate `market_readonly` checks the feature schema for market-derived columns.
- Devig: two-sided implied probabilities normalized to sum to 1. Kalshi: mid of yes bid/ask per side, normalized across the two sides when both are listed. DraftKings is the fallback when Kalshi is not yet listed (NBA lists ~3–4 days out). The source used is recorded per game (`market_source`).

### I3 — Atomic freeze + Git tag provenance
- **Hard stop: T−10 minutes before `start_utc`.** After the hard stop no freeze may be written for that game; a missed freeze is recorded as `MISSED_FREEZE`, never back-filled.
- The freeze writes `freeze/<game_id>.json` containing: game identity, `start_utc`, `hard_stop_utc`, `as_of_utc`, `git_sha` of the code, model artifact hashes, feature snapshot hash, every rung's `P(home)`, the market snapshot, DQ gate results, and blindspot flags.
- The file is committed and an annotated tag `freeze/<game_id>` is created on that commit, then pushed. One game, one receipt, one tag.
- Provenance checks (CI, site, replay): tagged bytes == committed bytes == working tree; tag commit time < `start_utc`; `as_of_utc < start_utc`.
- Receipts are append-only. Editing a tagged receipt is detectable (CI fails) and is treated as an incident.

### I4 — DQ circuit breaker
- Gates run before every freeze: `schema_contract`, `team_crosswalk` (ESPN ↔ Kalshi codes, e.g. WSH→WAS, JAX→JAC, GS→GSW, NY→NYK, SA→SAS), `pit_feature_cutoff`, `market_readonly`, `duplicate_game_ids`, schedule sanity (start time not moved past freeze).
- Any **FAIL** halts the freeze for affected games and is logged. A missing prediction is acceptable; a silent wrong prediction is not. **WARN** proceeds but is surfaced on the site telemetry strip and in the receipt.

### I5 — Deterministic math, bounded post-game agents
- Code and SQL own every number: features, predictions, freezes, scores, CIs, dashboard JSON.
- LLMs/agents may only act **after** settlement, and only to write narrative: post-mortems, blindspot hypotheses, ADRs in the Obsidian vault. They never modify `freeze/`, scores, model artifacts, or `dashboard.json` metrics.
- Any number quoted in a post-mortem must be copied from deterministic outputs and cite the receipt.

### I6 — Tagged-only scoring
- The scorer reads predictions **only** via `git show freeze/<game_id>:freeze/<game_id>.json`. Untagged or unverifiable receipts are excluded and counted separately.
- Results come from final box scores; postponed/cancelled games are `VOID` and excluded with a logged reason.

### I7 — One-command full replay
- A fresh clone can rebuild features, re-verify every receipt against its tag, recompute all scores and regenerate the site with one documented command (see §7). Replay must reproduce published metrics exactly.

---

## 3. Model ladder

All rungs consume the same frozen PIT feature table and are frozen together in the same receipt.

| Rung | Model | Notes |
|---|---|---|
| R0 | Home baseline | Smoothed sport-level home win rate (shrunk toward 0.55, prior strength 50); separate smoothed rate at neutral sites (shrunk toward 0.5) |
| R1 | Dynamic Elo | Updated post-game only; per-sport K, home advantage, season regression |
| R2 | Ridge logistic | L2 logistic regression on numeric PIT features only: Elo difference, rolling 5/10/20-game point differential, offensive and defensive efficiency (NBA points per 100 possessions, CFB yards per play, NFL points scored/allowed) and Elo-adjusted margin, rest days, back-to-back, 3-in-4, season games played, neutral site. No categorical features |
| R3 | CatBoost (calibrated) | Depth-4 CatBoost on the same numeric PIT feature table (no categoricals); Platt, or isotonic when it wins on a held-out slice of out-of-fold predictions |
| R4 | XGBoost (calibrated) | Depth-3 XGBoost on the same numeric PIT feature table; Platt, or isotonic when it wins on a held-out slice of out-of-fold predictions |
| R5 | Ensemble blend | Convex combination of R1–R4 weighted by inverse out-of-fold Brier; default champion |
| MKT | Market | Live: de-vigged pre-game Kalshi mid frozen at T−10m (DK Shin fallback). Backtest: historical de-vigged closing sportsbook lines. Benchmark only |

Sports are modeled separately where the data-generating process differs (home advantage, pace, neutral sites) but scored on one common ladder so cross-sport comparisons are honest.

---

## 4. Scoring

For outcome \(y \in \{0,1\}\) (home win) and probability \(p\):

- **Brier** \(= \frac{1}{n}\sum (p_i - y_i)^2\)
- **Log-loss** \(= -\frac{1}{n}\sum [y_i \ln p_i + (1-y_i)\ln(1-p_i)]\), with \(p\) clipped to \([10^{-6}, 1-10^{-6}]\)
- **Brier Skill Score vs Market** \(= 1 - \frac{B_{\text{model}}}{B_{\text{market}}}\), computed on the subset of games where a frozen market quote exists
- **95% CI**: paired bootstrap over games (resample game indices jointly for model and market), percentile interval; default 10,000 resamples with fixed seed, recorded in the output
- **ECE**: expected calibration error over fixed-width probability bins (10 bins), also shown as the reliability diagram with dot area ∝ bucket count
- **Shadow 0.25× Kelly ROI**: paper ledger only, using the frozen market price as the offered odds; never a wager, reported to show economic magnitude of edges

Small samples are the norm early in the window. CIs are always displayed; no claim of beating the market is made unless the CI excludes zero.

---

## 5. Data contracts & storage

| Path | Contents | Writer |
|---|---|---|
| freeze `input_sha256` / `raw_sha256` | SHA-256 of the ESPN and Kalshi inputs used by each freeze | `src/freeze_v2.py` |
| `data/hist/*.parquet`, `data/odds/*.parquet`, `data/nfl_games.csv` | Saved historical schedules, box scores and odds (local cache; `data/hist/` gitignored) | `src/refresh.py` |
| `data/holiday_slate.csv` | Dec 23 2026 – Jan 5 2027 slate snapshot (618 games; `modelled` is false for the 70 NCAAM games against non-D-I teams) | feed check |
| `artifacts/backtest/` | Walk-forward predictions (Parquet), metrics (JSON), `SUMMARY.md` | `src/ladder.py` |
| `artifacts/dry_run/<date>/<run_id>/` | Dry-run preview freezes (`mode: dry_run`), never scored | `src/freeze_v2.py` |
| `src/team_xref.py`, `src/_cfb_teams.py` | ESPN ↔ Kalshi ↔ canonical team codes | code |
| `freeze/<game_id>.json` + `freeze/<game_id>.receipt.json` | Official receipts (append-only, tagged `freeze/<game_id>`) | `src/freeze_v2.py --official` |
| `scores/settlements.jsonl`, `scores/summary.json` | Per-game and aggregate scores from tagged receipts | `src/score_v2.py` |
| `logs/runs.jsonl` | Stage telemetry | all stages |
| `site/data/dashboard.json` | UI contract (schema `holiday-gauntlet/dashboard/v1`) | `src/build_site.py` |
| `ui_kit/site_assets/` | Static console: `index.html`, `style.css`, `app.js` | UI |
| `ui_kit/sample_dashboard.json` | DRY-RUN preview payload for UI verification | UI |
| `vault/` (Obsidian) | Home index, ADRs, backtest baseline, blindspot registry, slate notes; post-mortems added later | `src/vault_sync_v2.py` / post-mortem agent |

### Dashboard contract (`holiday-gauntlet/dashboard/v1`)
Top-level keys consumed by `app.js`:
- `schema_version`, `mode` (`LIVE`, `PRE_FREEZE` or `DRY_RUN_PREVIEW`), `metrics_basis`, `disclaimer`, `generated_at_utc`, `window`, `repo {url, branch}`, `champion_rung`, `rungs[]`
- `telemetry {dq_status, dq_gates[], receipts {verified,total,expected}, next_freeze {game_id,label,sport,start_utc,hard_stop_utc}, git_sha, git_sha_short, last_run_utc}`
- `models [{sport, production, shadow, v1, v2b_full, market, ci95}]` and `live {scored, games, scopes}`
- `ladder {ALL|NFL|NBA|CFP|NCAAM: [{id, rung, name, is_benchmark, games_scored, games_scheduled, brier, log_loss, bss_vs_market, bss_ci95, ece, kelly_roi_shadow, dry_run?}]}`
- `rolling_bss {scope: {dates[], points[{date,games_scored_cum,games_scheduled_cum}], series[{id,name,values[]}], dry_run_series?[]}}`
- `reliability {scope: {live_series[{id,name,buckets[{bin_lo,bin_hi,mean_pred,emp_rate,n}]}], dry_run_series?[]}}`
- `slate[]`: `{game_id, sport, away, home, neutral_site, event_name, start_utc, freeze_hard_stop_utc, status: PENDING|FROZEN|LIVE|SETTLED|VOID|MISSED_FREEZE, predictions{}, champion_p_home, market_p_home, market_source, edge, market_snapshot, blindspots[{code,severity,note}], result, receipt{state, tag, tag_url, commit, sha256, as_of_utc, start_utc, provenance_ok, freeze_json, verification{tag_exists,bytes_match_tag,commit_before_start,as_of_before_start}, postmortem{title,summary,tags,vault_path,url}}}`
- `runs[]`: entries mirrored from `logs/runs.jsonl`

`dry_run` / `dry_run_series` blocks are only rendered (clearly labeled DRY-RUN) while no live scored games exist. Before any holiday game settles, `src/build_site.py` fills the primary ladder, rolling BSS and reliability fields with the **real walk-forward backtest** and sets `metrics_basis: "walk_forward_backtest"`, which the console labels as backtest. Slate probabilities from dry-run previews carry `preview: true` and receipt state `DRY_RUN_PREVIEW`.


### Pipeline modules

| Module | Role | Command |
|---|---|---|
| `src/production.py` | Model version per sport (v1: NFL, NBA; v2b_full: CFB, NCAAM) and its backtest record | `uv run --locked python -m src.production` |
| `src/refresh.py` | Refresh current-season NBA/CFB/NCAAM/NFL results from free public sources (atomic swap) | `uv run --locked python -m src.refresh` |
| `src/features.py` | Strict PIT feature builder (snapshot/update event queue) | library |
| `src/team_xref.py` | ESPN ↔ Kalshi team crosswalk | library |
| `src/market.py` | Kalshi/DraftKings snapshots, de-vig (multiplicative, power, Shin), historical lines | library |
| `src/dq.py` | DuckDB schema/DQ contracts and circuit breaker | library |
| `src/ladder.py` | Home → Elo → Ridge → CatBoost → XGBoost → Ensemble; walk-forward backtest and scoring rules | `uv run --locked python -m src.ladder --sports nba cfb nfl` |
| `src/freeze_v2.py` | Atomic freeze + SHA-256 receipt; dry run by default, `--official` writes `freeze/` | `uv run --locked python -m src.freeze_v2 --date 2026-12-25 [--official]` |
| `src/score_v2.py` | Tagged-only settlement scorer (`git show freeze/<game_id>:freeze/<game_id>.json`) | `uv run --locked python -m src.score_v2 --results <csv|json>` |
| `src/build_site.py` | Builds `site/` and `site/data/dashboard.json` | `uv run --locked python -m src.build_site` |
| `src/vault_sync_v2.py` | Generates the `vault/` Obsidian cluster (`--vault` for an external vault with `.obsidian/`) | `uv run --locked python -m src.vault_sync_v2` |
| `src/telemetry.py` | Canonical JSON, SHA-256, git/code hashes, `logs/runs.jsonl` stage logger | library |

---

## 6. Static console & deployment

- Zero-framework, zero-CDN: plain HTML/CSS/JS, system fonts, hand-rolled inline SVG charts. All data from one `data/dashboard.json` fetch; target first render well under 100 ms after JSON load.
- Dark-first with persisted light toggle; telemetry strip (DQ gates, receipts verified, next freeze hard stop countdown in CT and ET, pinned Git SHA, last run UTC/CT); sport switcher; ladder with CI sparklines; rolling BSS vs market; reliability diagram; slate with receipt drawer; telemetry feed.
- `.github/workflows/ci.yml`: `uv sync --locked`, ruff, `pytest` (incl. leakage & DQ tests), receipt-vs-tag verification, UI asset parse checks.
- `.github/workflows/pages.yml`: builds via `src/build_site.py`, verifies `site/index.html` and `site/data/dashboard.json`, deploys to GitHub Pages on push to `main` / `holiday-gauntlet` or manual dispatch.

---

## 7. Replay

```bash
git clone --tags https://github.com/AstonMadeIt/holiday-gauntlet && cd holiday-gauntlet
uv sync --locked
uv run --locked pytest -q                          # DQ + leakage + future-perturbation + tagged-scorer tests
uv run --locked python -m src.ladder --sports nba cfb nfl   # optional: re-run the walk-forward backtest
uv run --locked python -m src.score_v2 --results scores/results.csv   # tagged-only scoring (after games settle)
uv run --locked python -m src.build_site            # site/ + site/data/dashboard.json
uv run --locked python -m src.vault_sync_v2         # vault/ Obsidian cluster
python3 -m http.server -d site 8000
```
Exact stage entrypoints are defined by the pipeline modules under `src/`; the invariant is that scoring inputs come from tagged receipts and the outputs are deterministic.

---

## 8. Threats to validity (stated openly)
- **Sample size**: 548 modelled games, 379 of them NCAAM, still give wide CIs; per-sport CFP (30) is descriptive only.
- **Market timing**: the benchmark is the price frozen at T−10m, not the true close; late scratches after freeze affect both model and market.
- **Feed gaps**: DraftKings odds vanish from ESPN once games are final — hence freezing at T−10m. Kalshi NBA listing horizon requires daily re-polling.
- **Motivation effects**: Week 17–18 resting starters and bowl opt-outs are registered blindspots, not hidden.
