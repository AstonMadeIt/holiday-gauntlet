---
title: "ADR-002 Read-Only Market Benchmark"
type: adr
status: accepted
date: 2026-12-23
tags: [adr, holiday-gauntlet]
---
# ADR-002 Read-Only Market Benchmark

Up: [[Holiday Gauntlet Home]]

## Context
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

<!-- gauntlet-sync:d96a208060345f75350f811a27a80a550f24eaa91b973806710ba71fc824df8a -->
