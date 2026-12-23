---
title: "Blindspot registry"
type: blindspots
date: 2026-12-23
tags: [blindspots, holiday-gauntlet]
---
# Blindspot registry

Up: [[Holiday Gauntlet Home]] · Related: [[ADRs/ADR-002 Read-Only Market Benchmark]]

Blindspots are known reasons a forecast may be wrong. They are written into each freeze by `src/freeze_v2.py::blindspots`, shown on the site, and read by people and post-mortems. They are **never** model inputs.

| flag | scope | meaning |
|---|---|---|
| `injuries_and_lineups_not_modelled` | all | No injury/lineup feed enters the model; late scratches are unseen. |
| `quarterback_changes_not_modelled` | NFL | Starting QB changes are not modelled. |
| `late_season_resting_starters_risk` | NFL | Week 17-18 teams with seeding locked may rest starters. |
| `opt_outs_and_transfers_not_modelled` | CFP | Bowl opt-outs and portal transfers are not modelled. |
| `neutral_site` | CFP | Neutral site: no home edge; bowl environments differ from regular season. |
| `pending_prior_games` | all | Earlier games not yet final at feature time. |
| `stale_results` | all | An earlier game has no result; official freezes halt until `src.refresh`. |
| `early_season` | all | Fewer than 5 games played this season. |
| `market_snapshot_stale` | all | Market snapshot older than 30 minutes at freeze time. |
| `model_market_gap_over_10pp` | all | Ensemble and market differ by more than 10 points. |
| `markets_disagree_over_3pp` | all | Kalshi and DraftKings differ by more than 3 points. |
| `kalshi_missing / sportsbook_missing / no_market_benchmark` | all | Benchmark coverage gaps. |

## Proposals

_Post-mortems append proposals here; adoption requires a deterministic test._

<!-- gauntlet-sync:9b56d788b1cf5e9353f74026395f120cef632f854a9a28582a787328b3b92592 -->
