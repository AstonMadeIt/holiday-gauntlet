---
title: "ADR-001 Zero-Leakage PIT Invariant"
type: adr
status: accepted
date: 2026-12-23
tags: [adr, holiday-gauntlet]
---
# ADR-001 Zero-Leakage PIT Invariant

Up: [[Holiday Gauntlet Home]]

## Context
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
Honest, usually humbling numbers: see [[Backtests/2026-12-23-Walk-Forward-Baseline]].

<!-- gauntlet-sync:207cb77d734a7ec840e8d1b7045c4cfb9b9f74d9682cc5e4ad7eda3b38154786 -->
