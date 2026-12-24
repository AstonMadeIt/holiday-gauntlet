---
name: dq-audit
description: Data-quality audit protocol for Holiday Gauntlet — schema contracts, ESPN/Kalshi team crosswalk coverage, point-in-time cutoff checks, market read-only enforcement, receipt integrity, and future-perturbation leakage tests. Use daily, before freeze windows, and after any pipeline change.
---

# DQ audit — schema, crosswalk, leakage

## Purpose
Prove the pipeline's inputs and timing are sound before anything is frozen, and prove no future information leaks into predictions.

## Invariants touched
I1 (PIT), I2 (market read-only), I3 (receipt integrity), I4 (DQ circuit breaker).

## When
- Daily before the first freeze window.
- After any change to ingest, crosswalk, features, models, freeze, or scoring code.
- After any upstream feed anomaly (missing odds, rescheduled games, new team codes).

## Checks

### 1. Environment & tests
```bash
uv sync --locked
uv run --locked ruff check .
uv run --locked pytest -q
```
Any failure → audit FAIL.

### 2. Schema contract
- Required columns present with expected types for games, features, market snapshots, receipts.
- Keys non-null; `game_id` unique; `start_utc` parseable UTC; sport ∈ {NFL, NBA, CFP, NCAAM}.
- Probabilities finite and in (0, 1); counts reconcile: slate rows == scheduled games per sport.

### 3. Team crosswalk
- Every ESPN team code in the slate maps to a canonical code; every Kalshi market side maps back.
- Known aliases: WSH→WAS, JAX→JAC, GS→GSW, NY→NYK, SA→SAS, NO→NOP (and any newly observed).
- Unmapped codes → FAIL for affected games (never silently drop or guess).
- Kalshi event matching uses the ET game date in the ticker (`26DEC25`); late games after midnight UTC belong to the prior ET date.

### 4. Point-in-time cutoffs
- `feature_as_of_utc < start_utc` for every feature row.
- Ratings/aggregates for a game exclude that game and anything later.
- Training rows for a freeze have `final_utc < freeze as_of`.

### 5. Market read-only
- Feature matrix contains no market-derived columns (names or lineage).
- Market snapshot timestamps ≤ freeze `as_of_utc`.

### 6. Future-perturbation leakage test
1. Choose cutoff times across the historical window.
2. Compute features and predictions for all games starting before each cutoff; store hashes.
3. Perturb every input record timestamped at/after the cutoff (shuffle scores, alter stats, change market prices, add fake future games).
4. Recompute; assert features and predictions for pre-cutoff games are **bit-identical**.
5. Also perturb market prices only and confirm model predictions are unchanged (market read-only).
Any difference → FAIL, treat as leakage incident.

### 7. Receipt integrity
- Every `freeze/<game_id>.json` with tag `freeze/<game_id>`: tagged bytes == working tree == HEAD; tag commit time < `start_utc`; `as_of_utc < start_utc`.
- No receipt written after its hard stop.
- CI runs the same check (`.github/workflows/ci.yml`).

### 8. Telemetry
- `logs/runs.jsonl` lines parse as JSON with required fields; latest run's gate statuses match the dashboard telemetry strip.

## Output
Write an audit summary (PASS/WARN/FAIL per check, affected game_ids, evidence) and append `dq.audit` entries to `logs/runs.jsonl`. Do not modify data to make a check pass; report and stop.

## Report
Overall status, per-check table, failures with affected games, recommended owner action.
