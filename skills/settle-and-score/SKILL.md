---
name: settle-and-score
description: Post-game settlement protocol for Holiday Gauntlet — score only Git-tagged freezes read via git show, update Brier, log-loss, BSS vs market with paired bootstrap CIs, ECE and shadow Kelly, then rebuild the static site.
---

# Settle and score — tagged-only protocol

## Purpose
Turn final results into verified scores without ever trusting mutable working-tree files.

## Invariants touched
I3 (provenance), I5 (deterministic math), I6 (tagged-only scoring), I7 (replay).

## Procedure

### 1. Collect finals
- Pull final scores from ESPN per-day scoreboards for games whose `start_utc` has passed and that have a tag `freeze/<game_id>`.
- Only `STATUS_FINAL` counts. Postponed/cancelled → `VOID` with reason. Suspended/in-progress → leave `FROZEN`.
- Overtime counts; ties (possible in NFL) are resolved by the documented rule in the scorer (exclude as VOID unless specified otherwise) and logged.

### 2. Verify each receipt before scoring
```bash
git fetch --tags
git tag -l 'freeze/<game_id>'
git show "freeze/<game_id>:freeze/<game_id>.json" > /tmp/<game_id>.receipt.json
cmp /tmp/<game_id>.receipt.json freeze/<game_id>.json && echo BYTES_MATCH
```
Checks: tag exists; tagged bytes == working tree == HEAD; tag commit time < `start_utc`; `as_of_utc < start_utc`.
Any failure → exclude the game from scoring, mark verification FAIL, report as incident. Do not "fix" the receipt.

### 2b. Run the scorer
```bash
uv run --locked python -m src.score_v2 --fetch    # reads ESPN finals for every freeze, saves scores/results.csv
uv run --locked python -m src.score_v2 --results scores/results.csv   # CSV/JSON: game_id, home_score, away_score[, status]
```
`src/score_v2.py` performs the verification above itself and writes `scores/settlements.jsonl` and `scores/summary.json`.

### 3. Score from tagged bytes
Use `/tmp/<game_id>.receipt.json` (the tagged content) as the only source of predictions and frozen market probabilities.
Per rung and for the market, per sport and ALL:
- Brier, log-loss (clipped to [1e-6, 1−1e-6])
- BSS vs market on games with a frozen market quote
- 95% paired bootstrap CI for BSS (fixed seed, resample count recorded)
- ECE (10 fixed-width bins) and reliability buckets with counts
- Shadow 0.25× Kelly ROI (paper ledger; frozen market price as odds)
- Rolling cumulative BSS by CT game date

### 4. Write outputs
- `scores/` per-game and aggregate tables, including the list of excluded games with reasons (untagged, verification failed, VOID, no market quote).
- Rebuilt by `src/build_site` into `site/data/dashboard.json` fields: ladder, rolling_bss, reliability, slate statuses/results, receipt verification flags, telemetry receipts `verified/total`.
- Append `logs/runs.jsonl` entries for `settle.results`, `score.tagged_only`, `site.build`.

### 5. Rebuild and sanity-check the site
```bash
uv run --locked python -m src.build_site
python3 -m json.tool site/data/dashboard.json > /dev/null
node --check site/app.js
uv run --locked pytest -q
```
Spot-check: scored game count equals verified settled tagged receipts; market benchmark BSS displays as reference 0; live results appear in the Live Scorecard, while the ladder stays labelled as backtest.

### 6. Commit (publishing only if authorized)
Commit scores and site outputs with a message listing games settled. Never touch `freeze/`.

## Report
Games settled, scored, excluded (with reasons), headline metrics with CIs per scope, verification failures, files changed, push/deploy status.
