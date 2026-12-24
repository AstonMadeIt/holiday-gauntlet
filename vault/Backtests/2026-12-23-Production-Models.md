---
title: "Production models by sport"
type: backtest
date: 2026-12-23
tags: [backtest, holiday-gauntlet]
---
# Production models by sport

Up: [[Holiday Gauntlet Home]] · Related: [[Backtests/2026-12-23-Walk-Forward-Baseline]], [[ADRs/ADR-001 Zero-Leakage PIT Invariant]]

Ensembles, walk-forward and out of sample. Model Brier covers every game; BSS and the market row cover games with a closing line.

| sport | version | role | games | Brier | log-loss | ECE | BSS vs market |
|---|---|---|---|---|---|---|---|
| NFL | v1 | **production** | 1,358 | 0.2204 | 0.6304 | 0.0249 | -4.84% |
| NFL | v2b_full | not promoted | 1,358 | 0.2202 | 0.6303 | 0.0210 | -4.74% |
| NFL | market | benchmark | 1,358 | 0.2102 | 0.6076 | 0.0200 | ref |
| NBA | v1 | **production** | 4,400 | 0.2122 | 0.6124 | 0.0205 | -5.97% |
| NBA | v2b_full | shadow challenger | 4,400 | 0.2108 | 0.6093 | 0.0201 | -5.30% |
| NBA | market | benchmark | 4,400 | 0.2002 | 0.5837 | 0.0156 | ref |
| CFP | v1 | replaced | 2,395 | 0.1918 | 0.5643 | 0.0186 | -8.17% |
| CFP | v2b_full | **production** | 2,395 | 0.1839 | 0.5429 | 0.0262 | -4.06% |
| CFP | market | benchmark | 2,303 | 0.1825 | 0.5405 | 0.0173 | ref |
| NCAAM | v1 | replaced | 19,467 | 0.1830 | 0.5415 | 0.0143 | -6.28% |
| NCAAM | v2b_full | **production** | 19,467 | 0.1770 | 0.5233 | 0.0161 | -2.87% |
| NCAAM | market | benchmark | 18,982 | 0.1763 | 0.5219 | 0.0067 | ref |

## Why

- **NFL: v1.** v2b - v1 Brier -0.00022 [-0.00194, +0.00158]. v2b_full failed the pre-registered rule: its interval against v1 includes zero.
- **NBA: v1.** v2b - v1 Brier -0.00135 [-0.00234, -0.00027]. v2b_full passed narrowly and its gain faded over the latest two seasons, so it stays a shadow challenger.
- **CFP: v2b_full.** v2b - v1 Brier -0.00784 [-0.01184, -0.00403]. v2b_full passed the pre-registered rule. Most of the gain is early-season; expect less in bowls.
- **NCAAM: v2b_full.** v2b - v1 Brier -0.00599 [-0.00701, -0.00502]. v2b_full passed the pre-registered rule, improved in every season and in the Dec 20 to Jan 10 window.

**No version beats the closing market**, and none adds information to it that these tests could detect.

Rules and full tables: `artifacts/backtest/V2_PREREG.md`, `NCAAM_PREREG.md`, `V2_ABLATION.md`, `v2/NCAAM_TABLES.md`. The policy itself is `src/production.py`.

<!-- gauntlet-sync:cb10c01304d438b051734d66ab8f659767e6b7619ed557e9c2bf966d854235d3 -->
