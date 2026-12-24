# NCAAM backtest: rules fixed before the first model fit

Committed before any model was fitted to real NCAA men's basketball games. Until now, feature code has been run on
real data only to check ranges and missing values. The market benchmark has been scored alone, to check data quality.

## Question
Do opponent-adjusted ratings, Four Factors and a margin target beat a standard Elo and rolling-margin ensemble on D-I
men's basketball, and does any model add information to the closing market?

## Sample
* Seasons are named by the year they end. 2023 is training only. **Out of sample: 2024, 2025, 2026, and 2027 to
  Dec 22, 2026.**
* Scored games: both teams are D-I that season. This is 19,467 games (5,726 / 5,764 / 5,752 / 2,225). Moneylines exist
  for 18,982 of them (97.5%). A model is compared with the market only on priced games.
* Games against lower divisions update ratings but are never scored. All such opponents share one low-rated node.
* Cancelled, postponed and forfeited games are dropped.
* D-I status and conference come from that season's published schedule, never from a later season.

## Timing
Each row is frozen 10 minutes before tip-off. Results become visible at tip-off + 3.5 hours, and box scores 12 hours
after that. Models refit every 30 days on games finished before the block's first freeze. Prices are never inputs.

## Arms
| arm | features | target | Elo in blend |
|---|---|---|---|
| v1_baseline | v1: Elo, venue, rest, rolling margin and points | win/loss | v1 Elo |
| v2a_margin_only | v1 | margin | v1 Elo |
| **v2b_full** (primary) | v1 + ratings + Four Factors + margin-residual Elo | margin | margin-residual Elo |
| d1_v2feat_binary | same as v2b | win/loss | margin-residual Elo |
| d2_margin_plus_ratings | v1 + SRS, efficiency, tempo, conference | margin | v1 Elo |
| d3_margin_plus_factors | v1 + Four Factors, 3PA rate, venue splits | margin | v1 Elo |

The d arms only attribute the result to its parts. Learners, hyperparameters, folds and blend rule are the ones already
used for the other sports. New constants are in `src/features.py`, `src/features_v2.py`, `src/features_ncaam.py`
and `src/ladder_v2.py`. They are conventional values and none was searched. **Nothing will be tuned after seeing results.**

## Decision rule
On the ensembles, using a paired Brier difference with 2,000 bootstrap draws that resample whole days:

1. **Pass:** the v2b - v1 interval (95%) is entirely below zero, and log-loss also improves.
2. **Promote** needs all three: a pass; the same interval below zero on seasons 2026 and 2027 together; and a
   negative point estimate for games from Dec 20 to Jan 10. The NBA gain faded in recent seasons, hence this extra test.
3. A pass that misses either extra condition means **shadow only**. No pass means **keep v1**.

Week clusters are reported as a sensitivity check.

## Market-orthogonal beta
`logit(blend) = logit(market) + beta * (logit(model) - logit(market))`, fitted on games finished before each block
opened, once 300 priced games exist. Evidence of information beyond the market needs **both** a beta interval above zero
and an out-of-sample Brier interval (blend - market) below zero. The primary rung is the v2b ensemble. Slices by season
and phase are descriptive and cannot establish an edge.

## Slices to report
By season; November, Dec 1-19, Dec 20-Jan 10, Jan 11-Feb, Mar-Apr; conference and non-conference.

## Leakage audit (all must hold, or the result is void)
* 24 real cutoffs, 12 of them from Dec 20-Jan 10: delete later games, unfinished results and unpublished box scores,
  rebuild, and match every earlier row bit for bit.
* Two real test blocks refitted from truncated data must reproduce their first predictions exactly.
* Six injected leaks must all be caught, and a control without a leak must stay clean.

## Known limits
ESPN's archive does not timestamp its prices, so "closing" means the last pre-game line it kept. Injuries, transfers and
returning minutes are not modelled. The method was chosen after it worked on CFB.
