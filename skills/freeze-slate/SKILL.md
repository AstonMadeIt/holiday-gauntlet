---
name: freeze-slate
description: Pre-game freeze and verification protocol for Holiday Gauntlet — T-10m hard stop, DQ gates, Kalshi/DraftKings market snapshot, atomic commit + Git tag, and receipt verification. Use before any game in the Dec 25 2026 – Jan 5 2027 slate is frozen.
---

# Freeze slate — pre-game receipt protocol

## Purpose
Create one immutable, Git-tagged receipt per game containing every ladder rung's `P(home)` and the pre-game market snapshot, provably written before the game starts.

## Invariants touched
I1 (PIT), I2 (market read-only), I3 (atomic freeze + tag), I4 (DQ circuit breaker).

## Timing
- **Hard stop = `start_utc − 10 min`.** Target freeze window: T−30m to T−10m.
- If wall clock ≥ hard stop and no receipt exists: **do not freeze.** Log `MISSED_FREEZE`, report it, stop for that game.
- Start times can move. Re-read the schedule immediately before freezing; use the latest published `start_utc` and record it in the receipt.

## Preconditions
- Working tree clean for `freeze/` (`git status --porcelain freeze/` empty).
- On the operating branch (`main`), up to date with remote if pushes are authorized.
- `uv sync --locked` done; `uv run --locked pytest -q` green today.

## Procedure

### 1. Identify games due
List games with `hard_stop_utc` inside the next operating window and no existing `freeze/<game_id>.json` or tag `freeze/<game_id>`.
```bash
git fetch --tags
git tag -l 'freeze/*'
```

### 2. Refresh inputs (point-in-time)
- Refresh current-season results: `uv run --locked python -m src.refresh` (official freezes halt if an earlier game has no result).
- Pull the day's ESPN scoreboard per sport with single-day `?dates=YYYYMMDD` (date-range queries return 400).
- Pull Kalshi public markets for `KXNFLGAME`, `KXNBAGAME`, `KXNCAAFGAME`, `KXNCAAMBGAME`; map teams through `team_xref` (WSH→WAS, JAX→JAC, GS→GSW, NY→NYK, SA→SAS, …).
- Persist raw snapshots with capture timestamps under `data/raw/`.
- Build PIT features with cutoff = now; confirm `feature_as_of_utc < start_utc`.

### 3. DQ gates (circuit breaker)
Run all gates for the due games: `schema_contract`, `team_crosswalk`, `pit_feature_cutoff`, `market_readonly`, `duplicate_game_ids`, start-time sanity.
- **FAIL** → do not freeze affected games; log FAIL with detail; report.
- **WARN** → proceed; record the warning in the receipt and telemetry.
- Missing market quote is a WARN (`NO_MARKET_QUOTE`), not a reason to skip the model freeze; the game is excluded from market-relative scoring.

### 4. Market snapshot (benchmark only)
For each game record: Kalshi ticker(s), yes bid/ask per side, mid, de-vigged `p_home`; DraftKings moneylines and de-vigged `p_home` when present; `market_source` actually used (Kalshi preferred, DK fallback); capture timestamp. Never feed these into features.

### 5. Predict
Run the ladder R0–R5 on the frozen feature table. Record model artifact hashes and the feature snapshot hash. Probabilities must be finite and in (0, 1).

### 6. Write receipt
Run the freeze (dry run by default; `--official` writes `freeze/<game_id>.json` + `freeze/<game_id>.receipt.json`):
```bash
uv run --locked python -m src.freeze_v2 --date 2026-12-25                 # dry run -> artifacts/dry_run/<date>/<run_id>/
uv run --locked python -m src.freeze_v2 --date 2026-12-25 --official      # official -> freeze/ (requires --source live, the default)
```
Each freeze (schema `holiday-gauntlet/freeze/v2`) contains at least:
`game_id, sport, away, home, neutral_site, start_utc, hard_stop_utc, as_of_utc, git_sha, model_versions, feature_snapshot_sha256, predictions{r0..r5}, champion_rung, market{kalshi, draftkings, market_source}, dq_gates, blindspots, tag`.
Check `as_of_utc < hard_stop_utc < start_utc` before committing.

### 7. Atomic commit + tag
```bash
git add freeze/<game_id>.json freeze/<game_id>.receipt.json
git commit -m "freeze(<game_id>): <AWAY> @ <HOME> as_of <as_of_utc>"
git tag -a "freeze/<game_id>" -m "receipt <game_id> sha256=$(sha256sum freeze/<game_id>.json | cut -d' ' -f1)"
```
Push commit and tag **only if the operator authorized publishing**:
```bash
git push origin HEAD && git push origin "freeze/<game_id>"
```
If the hard stop passes between writing and tagging, do not tag; report the incident.

### 8. Verify receipt
```bash
git show "freeze/<game_id>:freeze/<game_id>.json" | cmp - freeze/<game_id>.json && echo BYTES_MATCH
git log -1 --format=%cI "freeze/<game_id>^{commit}"   # must be < start_utc
```
Confirm `as_of_utc < start_utc`. Any failure → report; never rewrite the receipt.

### 9. Log + rebuild site
Append stage entries to `logs/runs.jsonl`. Rebuild the site (`uv run --locked python -m src.build_site`) so frozen games show `FROZEN` with receipt links.

## Abort conditions
- Any DQ FAIL on the game.
- Clock ≥ hard stop.
- Dirty `freeze/` tree or existing tag for the game.
- Non-finite or out-of-range probability.

## Report
Games due, frozen (with tags and sha256), skipped/missed with reasons, gate results, whether commit/tag were pushed.
