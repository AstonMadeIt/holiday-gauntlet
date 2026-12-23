# Holiday Gauntlet

**Receipted, zero-leakage, multi-sport forecasting benchmark for the 2026 holiday slate.**
NFL · NBA · CFP / bowl games, **Dec 25, 2026 → Jan 5, 2027** (147 scheduled games: NFL 31, NBA 92, CFB bowls 24).

Live console: **https://astonmadeit.github.io/holiday-gauntlet/**

Every probability shown for a holiday game is frozen before the game starts (hard stop T−10 min), published as
`freeze/<game_id>.json` with a SHA-256 receipt, committed and annotated-tagged `freeze/<game_id>`, then scored only
from the tagged bytes against a market snapshot frozen at the same moment. The market is a read-only benchmark,
never a feature.

## Status (Dec 23, 2026)

- Walk-forward backtest complete on **8,153 historical games** (below).
- Dry-run previews generated for Christmas Day (8 games) and Dec 26 (15 games), labelled `DRY_RUN_PREVIEW`.
- **No official freezes yet.** The first official freeze is due before the first Christmas Day hard stop
  (NBA SA @ NY, 10:50 AM CT / 11:50 AM ET on Dec 25).

## Walk-forward baseline (out of sample, vs historical closing lines)

| Rung | NBA (4,400) Brier / log-loss / BSS | CFB (2,395) Brier / log-loss / BSS | NFL (1,358) Brier / log-loss / BSS |
|---|---|---|---|
| R0 Home | .2482 / .6895 / −24.0% | .2416 / .6763 / −33.4% | .2479 / .6890 / −17.9% |
| R1 Elo | .2135 / .6153 / −6.7% | .1928 / .5663 / −8.7% | .2209 / .6313 / −5.1% |
| R2 Ridge | **.2118** / .6115 / −5.8% | .1926 / .5662 / −8.6% | .2209 / .6317 / −5.1% |
| R3 CatBoost | .2137 / .6158 / −6.7% | .1942 / .5714 / −9.5% | .2225 / .6355 / −5.8% |
| R4 XGBoost | .2147 / .6190 / −7.2% | .1942 / .5702 / −9.6% | .2225 / .6345 / −5.8% |
| R5 Ensemble | .2122 / .6124 / **−6.0%** | **.1918** / .5643 / **−8.2%** | **.2204** / .6304 / **−4.8%** |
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
| Model ladder | `src.ladder` | Home → Elo → Ridge → CatBoost → XGBoost → Ensemble |
| Freeze | `src.freeze_v2` | `freeze/<game_id>.json` + `.receipt.json` (official) or `artifacts/dry_run/…` |
| Settle & score | `src.score_v2` | `scores/settlements.jsonl`, `scores/summary.json` from tagged bytes only |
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
  Slates/2026-12-25-Christmas-Preview.md
```

To sync into an existing vault: `uv run --locked python -m src.vault_sync_v2 --vault /path/to/vault` (the target must
contain `.obsidian/`). Notes carry a `<!-- gauntlet-sync:<sha256> -->` marker; hand-edited notes are never overwritten.

## Data sources (free, no API keys)

nflverse (`data/nfl_games.csv`), sportsdataverse-data release Parquet files (NBA, CFB), ESPN public scoreboards
(DraftKings moneylines pre-game), Kalshi public market data (`KXNFLGAME`, `KXNBAGAME`, `KXNCAAFGAME`).
Historical closing lines are used only as the backtest benchmark.
