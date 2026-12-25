# Holiday Gauntlet

**Receipted, zero-leakage, multi-sport forecasting benchmark for the 2026 holiday slate.**
NFL · NBA · CFP / bowl games · NCAA D-I men's basketball, **Dec 23, 2026 → Jan 5, 2027** (618 scheduled games:
NFL 32, NBA 107, CFB bowls 30, NCAAM 449, of which 379 are D-I against D-I and modelled).

Live console: **https://astonmadeit.github.io/holiday-gauntlet/**

Every probability shown for a holiday game is frozen before the game starts (hard stop T−10 min), published as
`freeze/<game_id>.json` with a SHA-256 receipt, committed and annotated-tagged `freeze/<game_id>`, then scored only
from the tagged bytes against a market snapshot frozen at the same moment. The market is a read-only benchmark,
never a feature.

## Status (Dec 23, 2026)

- Walk-forward backtests complete on **27,620 historical games** in four sports (below).
- **8 official freezes** published for Dec 23 (7 NBA, 1 CFB bowl), all made with v1 before the v2 promotion. Settled
  results are in [`scores/`](scores/) and on the console.
- CFB and NCAAM freeze with v2b_full from Dec 24. Dry-run previews are labelled `DRY_RUN_PREVIEW`.

## Production models

Each sport freezes with the version that earned it under rules registered before the backtest ran
([`V2_PREREG.md`](artifacts/backtest/V2_PREREG.md), [`NCAAM_PREREG.md`](artifacts/backtest/NCAAM_PREREG.md)). Every
receipt records its `model_version`. Ensembles, walk-forward and out of sample:

| Sport | Version | Role | Priced games | Brier | Market Brier | Log-loss | ECE | BSS vs market |
|---|---|---|---|---|---|---|---|---|
| NFL | **v1** | production | 1,358 | .2204 | .2102 | .6304 | .0249 | −4.84% |
| NFL | v2b_full | not promoted | 1,358 | .2202 | .2102 | .6303 | .0210 | −4.74% |
| NBA | **v1** | production | 4,400 | .2122 | .2002 | .6124 | .0205 | −5.97% |
| NBA | v2b_full | shadow challenger | 4,400 | .2108 | .2002 | .6093 | .0201 | −5.30% |
| CFB | v1 | replaced | 2,303 | .1974 | .1825 | .5785 | .0167 | −8.17% |
| CFB | **v2b_full** | production | 2,303 | .1899 | .1825 | .5592 | .0270 | −4.06% |
| NCAAM | v1 | replaced | 18,982 | .1874 | .1763 | .5531 | .0129 | −6.28% |
| NCAAM | **v2b_full** | production | 18,982 | .1814 | .1763 | .5356 | .0161 | −2.87% |

Every column covers the same games, those with a closing line, so BSS = 1 − Brier / market Brier. The registered
promotion rule used all games, and its reports show all-game Briers beside priced-only BSS (`src/priced_metrics.py`).

- **v2b_full** predicts the margin, then converts it to a probability. It adds opponent-adjusted ratings (CFB: SRS with
  conference and division priors; NCAAM: SRS, KenPom-style efficiency and tempo, Four Factors and venue splits).
- **NFL stays on v1**: v2b_full failed the rule (−0.00022 Brier, 95% CI −0.00194 to +0.00158).
- **NBA stays on v1**: v2b_full passed narrowly, but the gain faded over the latest two seasons. It is reported as a
  shadow challenger and is never frozen as the official model.
- **CFB caveat**: most of the gain is early-season, and calibration error rose. Expect less in bowls.
- NCAAM covers D-I against D-I only. Holiday games against lower-division teams are listed as `OUT_OF_SCOPE`, because
  the backtest never scored such games.

**No model beats the closing market.** Full tables: [`V2_ABLATION.md`](artifacts/backtest/V2_ABLATION.md),
[`NCAAM_TABLES.md`](artifacts/backtest/v2/NCAAM_TABLES.md).

## Live Cockpit

The first tab of the console: live win probability, fee-aware Kalshi edge, a what-if slider, and a Quant / Plain English
switch. `src/live_collector.py` polls ESPN and Kalshi, appends to a local DuckLake (`state/`, gitignored) and writes
`site/data/live.json`.

```bash
uv run --locked python -m src.live_collector --date 2026-12-24 --loop 60 --export-site            # this machine only
uv run --locked python -m src.live_collector --date 2026-12-24 --loop 60 --export-site --publish  # and the public page
```

`--publish` pushes one small file to the `live-data` branch, which the page reads every minute; `main` is not touched and
the site is not redeployed. The live model is a Gaussian random walk with fixed sigmas. It has no backtest yet.

## v1 walk-forward baseline (out of sample, vs historical closing lines)

| Rung | NBA (4,400) Brier / log-loss / BSS | CFB (2,303 priced) Brier / log-loss / BSS | NFL (1,358) Brier / log-loss / BSS |
|---|---|---|---|
| R0 Home | .2482 / .6895 / −24.0% | .2435 / .6802 / −33.4% | .2479 / .6890 / −17.9% |
| R1 Elo | .2135 / .6153 / −6.7% | .1984 / .5805 / −8.7% | .2209 / .6313 / −5.1% |
| R2 Ridge | **.2118** / .6115 / −5.8% | .1983 / .5806 / −8.6% | .2209 / .6317 / −5.1% |
| R3 CatBoost | .2137 / .6158 / −6.7% | .1998 / .5853 / −9.5% | .2225 / .6355 / −5.8% |
| R4 XGBoost | .2147 / .6190 / −7.2% | .2000 / .5850 / −9.6% | .2225 / .6345 / −5.8% |
| R5 Ensemble | .2122 / .6124 / **−6.0%** | .1974 / .5785 / **−8.2%** | **.2204** / .6304 / **−4.8%** |
| Market | .2002 / .5837 / ref | .1825 / .5405 / ref | .2102 / .6076 / ref |

**No model beats the closing market yet.** Every rung is behind the market in every sport, and the 95% CIs
exclude zero. CatBoost and XGBoost do not beat Ridge on Brier in any sport. That is the honest starting point the
live holiday run is measured against. Full tables: [`artifacts/backtest/SUMMARY.md`](artifacts/backtest/SUMMARY.md).

## One-command replay

```bash
git clone --tags https://github.com/AstonMadeIt/holiday-gauntlet && cd holiday-gauntlet
uv sync --locked
uv run --locked pytest -q                 # DQ, leakage / future-perturbation, tagged-scorer tests
uv run --locked python -m src.build_site  # rebuilds site/ from committed artifacts
uv run --locked python -m src.vault_sync_v2
python3 -m http.server -d site 8000       # open http://localhost:8000
```

Re-running the backtest itself needs the historical Parquet files (`data/hist/`, gitignored because they are
re-downloadable); `uv run --locked python -m src.refresh` fetches current-season files.

## Pipeline

| Stage | Module | Output |
|---|---|---|
| Refresh results | `src.refresh` | `data/hist/*.parquet`, `data/nfl_games.csv` |
| PIT features | `src.features` | feature rows with `as_of_utc = start_utc − 10 min` |
| Market snapshots | `src.market` | Kalshi mid / DraftKings, de-vigged, read-only |
| DQ gates | `src.dq` | DuckDB contracts; FAIL halts the freeze |
| Model ladder | `src.ladder` (v1), `src.ladder_v2` (v2b_full) | Home → Elo → Ridge → CatBoost → XGBoost → Ensemble |
| Model policy | `src.production` | version per sport, and `artifacts/backtest/production/` |
| Freeze | `src.freeze_v2` | `freeze/<game_id>.json` + `.receipt.json` (official) or `artifacts/dry_run/…` |
| Settle & score | `src.score_v2` | `scores/settlements.jsonl`, `scores/summary.json` from tagged bytes only (`--fetch` reads ESPN finals) |
| Site | `src.build_site` | `site/` + `site/data/dashboard.json` |
| Vault | `src.vault_sync_v2` | `vault/` Obsidian cluster |

## Architecture highlights

- **Zero-leakage PIT features.** One time-ordered event queue: snapshots read team state, updates fold in results
  only after completion. Features: Elo difference, rolling 5/10/20-game point differential, offensive/defensive
  efficiency and Elo-adjusted margin, rest, back-to-back, 3-in-4, neutral site. Future-perturbation tests enforce it.
- **Calibrated ladder.** CatBoost and XGBoost are calibrated out-of-fold (Platt, or isotonic when it wins on a
  held-out slice); the ensemble weights rungs by inverse out-of-fold Brier.
- **Atomic freeze + Git tag provenance.** `os.link` publishes each freeze exactly once; deadlines are checked before
  and immediately before publishing. Missed freezes are recorded, never back-filled.
- **Tagged-only scoring.** `src.score_v2` reads `git show freeze/<game_id>:freeze/<game_id>.json`, checks SHA-256,
  byte equality with the working tree and HEAD, `frozen_at_utc < start_utc − 10 min`, and tag commit time < start.
- **Proper scoring rules.** Brier, log-loss, BSS vs market with paired bootstrap CIs, ECE and reliability buckets.
- **Deterministic math, bounded agents.** Agents only write post-mortems after settlement; see [`AGENTS.md`](AGENTS.md)
  and [`skills/`](skills/).
- **Static console.** Zero-framework HTML/CSS/JS with inline SVG charts, deployed by GitHub Actions to Pages.

Details and invariants I1–I7: [`ARCHITECTURE.md`](ARCHITECTURE.md).

## Obsidian vault

Open the `vault/` folder as an Obsidian vault, starting at `Holiday Gauntlet Home.md`.

```
vault/
  Holiday Gauntlet Home.md
  ADRs/
    ADR-001 Zero-Leakage PIT Invariant.md
    ADR-002 Read-Only Market Benchmark.md
    ADR-003 Atomic Freeze & Git Tag Provenance.md
    ADR-004 Deterministic Math vs Bounded Post-Game Agent.md
  Backtests/2026-12-23-Walk-Forward-Baseline.md
  Blindspots/Registry.md
  Backtests/2026-12-23-Production-Models.md
  Slates/2026-12-23-Official-Freezes.md
  Slates/2026-12-25-Christmas-Preview.md
```

To sync into an existing vault: `uv run --locked python -m src.vault_sync_v2 --vault /path/to/vault` (the target must
contain `.obsidian/`). Notes carry a `<!-- gauntlet-sync:<sha256> -->` marker; hand-edited notes are never overwritten.

## Data sources (free, no API keys)

nflverse (`data/nfl_games.csv`), sportsdataverse-data release Parquet files (NBA, CFB, NCAAM), ESPN public scoreboards
(DraftKings moneylines pre-game), Kalshi public market data (`KXNFLGAME`, `KXNBAGAME`, `KXNCAAFGAME`, `KXNCAAMBGAME`).
Historical closing lines are used only as the backtest benchmark.

## Operations

Receipted job runner, missed-freeze receipts, launchd schedules and the GitHub-Actions outside watchdog live in [`ops/README.md`](ops/README.md). `just bots-off` writes the shared pause flag that stops every job.
