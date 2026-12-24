---
title: "Walk-forward baseline, 2026-12-23"
type: backtest
date: 2026-12-23
games: 8153
tags: [backtest, walk-forward, holiday-gauntlet]
---

# Walk-forward baseline, 2026-12-23

Up: [[Holiday Gauntlet Home]] · Related: [[ADRs/ADR-001 Zero-Leakage PIT Invariant]], [[ADRs/ADR-002 Read-Only Market Benchmark]]

Strict walk-forward out-of-sample evaluation on **8,153 historical games** (NBA 4,400, CFP 2,395, NFL 1,358). Each prediction uses only games completed before its as-of time (T-10 min). BSS is computed on games with a closing market line.

## NBA

| rung | priced games | Brier | log-loss | ECE (all games) | BSS vs market | Brier diff (95% CI, clustered) | shadow Kelly ROI |
|---|---|---|---|---|---|---|---|
| R0 Home | 4400 | 0.2482 | 0.6895 | 0.0152 | -23.95% | +0.0480 (+0.0425, +0.0537) | -16.14% |
| R1 Elo | 4400 | 0.2135 | 0.6153 | 0.0398 | -6.65% | +0.0133 (+0.0106, +0.0163) | -13.35% |
| R2 Ridge | 4400 | 0.2118 | 0.6115 | 0.0115 | -5.80% | +0.0116 (+0.0089, +0.0144) | -12.84% |
| R3 CatBoost | 4400 | 0.2137 | 0.6158 | 0.0188 | -6.72% | +0.0134 (+0.0107, +0.0164) | -16.07% |
| R4 XGBoost | 4400 | 0.2147 | 0.6190 | 0.0197 | -7.23% | +0.0145 (+0.0117, +0.0175) | -18.16% |
| R5 Ensemble | 4400 | 0.2122 | 0.6124 | 0.0205 | -5.97% | +0.0120 (+0.0094, +0.0148) | -15.64% |
| **Market** | 4400 | 0.2002 | 0.5837 | 0.0156 | ref | — | — |

## CFP

| rung | priced games | Brier | log-loss | ECE (all games) | BSS vs market | Brier diff (95% CI, clustered) | shadow Kelly ROI |
|---|---|---|---|---|---|---|---|
| R0 Home | 2303 | 0.2435 | 0.6802 | 0.0160 | -33.43% | +0.0610 (+0.0525, +0.0696) | -9.03% |
| R1 Elo | 2303 | 0.1984 | 0.5805 | 0.0198 | -8.69% | +0.0159 (+0.0104, +0.0219) | -6.26% |
| R2 Ridge | 2303 | 0.1983 | 0.5806 | 0.0204 | -8.63% | +0.0158 (+0.0103, +0.0218) | -8.63% |
| R3 CatBoost | 2303 | 0.1998 | 0.5853 | 0.0130 | -9.47% | +0.0173 (+0.0119, +0.0229) | -8.97% |
| R4 XGBoost | 2303 | 0.2000 | 0.5850 | 0.0143 | -9.58% | +0.0175 (+0.0120, +0.0232) | -12.48% |
| R5 Ensemble | 2303 | 0.1974 | 0.5785 | 0.0186 | -8.17% | +0.0149 (+0.0097, +0.0206) | -8.03% |
| **Market** | 2303 | 0.1825 | 0.5405 | 0.0173 | ref | — | — |

## NFL

| rung | priced games | Brier | log-loss | ECE (all games) | BSS vs market | Brier diff (95% CI, clustered) | shadow Kelly ROI |
|---|---|---|---|---|---|---|---|
| R0 Home | 1358 | 0.2479 | 0.6890 | 0.0101 | -17.92% | +0.0377 (+0.0297, +0.0452) | -10.35% |
| R1 Elo | 1358 | 0.2209 | 0.6313 | 0.0307 | -5.08% | +0.0107 (+0.0059, +0.0159) | -8.96% |
| R2 Ridge | 1358 | 0.2209 | 0.6317 | 0.0271 | -5.07% | +0.0107 (+0.0058, +0.0155) | -10.95% |
| R3 CatBoost | 1358 | 0.2225 | 0.6355 | 0.0173 | -5.83% | +0.0123 (+0.0073, +0.0173) | -13.76% |
| R4 XGBoost | 1358 | 0.2225 | 0.6345 | 0.0128 | -5.84% | +0.0123 (+0.0071, +0.0172) | -11.60% |
| R5 Ensemble | 1358 | 0.2204 | 0.6304 | 0.0249 | -4.84% | +0.0102 (+0.0056, +0.0148) | -11.99% |
| **Market** | 1358 | 0.2102 | 0.6076 | 0.0200 | ref | — | — |

## Honest read

**No model beats the closing market yet.** Every rung has negative BSS in every sport, and the ensemble's clustered CI excludes zero everywhere.

- **NBA**: best rung R2 Ridge at -5.80% BSS vs market.
- **CFP**: best rung R5 Ensemble at -8.17% BSS vs market.
- **NFL**: best rung R5 Ensemble at -4.84% BSS vs market.

- CatBoost and XGBoost do not beat Ridge on Brier in any sport: with ~22 numeric PIT features and a few thousand games per sport, boosted trees add variance, not signal.
- The ensemble is best or near-best in each sport, as expected from averaging.
- The gap to the market is largely information the model does not have: injuries, lineups, QB status, rest/motivation (see [[Blindspots/Registry]]).
- Shadow Kelly is a paper diagnostic at vig-inclusive prices, never a wager.

<!-- gauntlet-sync:a7f52f84608fff08ae7b26b6cd9b8fcadfac135611c9627fa10bcc3f88df65ad -->
