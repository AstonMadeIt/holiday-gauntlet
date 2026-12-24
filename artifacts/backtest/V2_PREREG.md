# v2 ablation: rules fixed before the first run

Committed before any v2 model was fitted to real games. Feature code had been run on real data only to check
ranges and missing values.

## Question
Do a margin target and richer point-in-time features beat the v1 ensemble on the same 8,153 out-of-sample games
(NBA 4,400, CFB 2,395, NFL 1,358), and does any model add information to the closing market?

## Arms
| arm | features | target | Elo in blend |
|---|---|---|---|
| v1_baseline | v1 | win/loss | v1 Elo |
| v2a_margin_only | v1 | margin | v1 Elo |
| **v2b_full** (primary) | v1 + all v2 | margin | margin-residual Elo |
| d1_v2feat_binary | v1 + all v2 | win/loss | margin-residual Elo |
| d2_margin_plus_mre | v1 + margin-residual Elo | margin | margin-residual Elo |
| d3_margin_plus_eff | v1 + sport efficiency block | margin | v1 Elo |

The d arms only attribute the result to its parts. All arms share v1's training rows, refit dates, folds and blend
rule. Margin models reuse v1 hyperparameters, with L2 penalties and minimum child weight multiplied by 4 because a
squared-error Hessian is 1 and a log-loss Hessian is at most 1/4. Constants are in `src/features_v2.py` and
`src/ladder_v2.py`. **Nothing will be tuned after seeing results.**

Probabilities from margins use a logistic link fitted out of fold. A Normal CDF version is a sensitivity check only.

## Promotion rule
Per sport, on the ensemble: promote if the paired Brier difference has a 95% cluster-bootstrap interval entirely
below zero **and** log-loss also improves. Clusters are days for NBA and weeks for football, with 2,000 draws.
Intervals at the Bonferroni level for three sports are reported too. Anything else is not promoted, whatever its
point estimate.

## Market-orthogonal beta
`logit(blend) = logit(market) + beta * (logit(model) - logit(market))`, fitted by log-loss on games finished before
each block opened, starting once 300 priced games exist. Evidence of real information needs both a beta interval
above zero and an out-of-sample Brier interval (blend - market) below zero. The primary rung is the v2b ensemble.
A joint fit with a free market slope and intercept checks that beta is not just correcting market calibration.

## Known limit
These test games were already used to score v1, and the v2 ideas were chosen after seeing v1 lose to the market. The
live holiday games are the only untouched test.
