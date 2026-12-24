# v2 ablation: results

> Model Brier, log-loss and ECE below cover every game. BSS, the market row and differences from the market cover priced
> games only, so BSS does not follow from the two Briers. Same-games figures: `production/priced_metrics.json`.

Rules were committed in [V2_PREREG.md](V2_PREREG.md) (`3c12cc6`) before any v2 model was fitted. Every row below scores the
same 8,153 out-of-sample games as v1, and v1 was rerun and reproduced to within 1e-9. Full tables with every rung are in
[v2/V2_TABLES.md](v2/V2_TABLES.md).

## Verdict

| | NBA | CFB | NFL |
|---|---|---|---|
| **v2b_full vs v1, Brier** | -0.00135 [-0.00234, -0.00027] | -0.00784 [-0.01184, -0.00403] | -0.00022 [-0.00194, +0.00158] |
| Passes the pre-registered rule | **yes, narrowly** | **yes** | **no** |
| Recommendation | run as a shadow challenger first | promote | keep v1 |
| Beats the market | no | no | no |
| Adds information to the market | not detected | not detected | not detected |

## Production status (decided Dec 23, 2026)

| sport | freezes with | v2b_full is |
|---|---|---|
| CFB | **v2b_full** | promoted |
| NCAAM | **v2b_full** | promoted; see [v2/NCAAM_TABLES.md](v2/NCAAM_TABLES.md) |
| NBA | v1 | a shadow challenger: reported, never frozen as the official model |
| NFL | v1 | not promoted |

The NBA result passed the rule, but the gain faded to -0.00023 [-0.00181, +0.00141] over the latest two seasons, so v1 stays
the default. The policy lives in `src/production.py` and every new receipt records the version it used. The eight Dec 23
freezes were made with v1 in both NBA and CFB, and are scored as v1.

## Ensembles

ECE is calibration error. BSS and the last column use priced games only (NBA 4,400, CFB 2,303, NFL 1,358).

| sport | arm | Brier | log-loss | ECE | BSS vs market | Brier - market [95% CI] |
|---|---|---|---|---|---|---|
| NBA | v1 | 0.2122 | 0.6124 | 0.0205 | -5.97% | +0.0120 [+0.0094, +0.0148] |
| NBA | v2a margin only | 0.2118 | 0.6113 | 0.0232 | -5.77% | +0.0115 [+0.0089, +0.0143] |
| NBA | **v2b full** | 0.2108 | 0.6093 | 0.0201 | -5.30% | +0.0106 [+0.0080, +0.0134] |
| NBA | *market* | 0.2002 | 0.5837 | 0.0156 | | |
| CFB | v1 | 0.1918 | 0.5643 | 0.0186 | -8.17% | +0.0149 [+0.0097, +0.0206] |
| CFB | v2a margin only | 0.1912 | 0.5626 | 0.0252 | -7.96% | +0.0145 [+0.0091, +0.0204] |
| CFB | **v2b full** | 0.1839 | 0.5429 | 0.0262 | -4.06% | +0.0074 [+0.0043, +0.0106] |
| CFB | *market* | 0.1825 | 0.5405 | 0.0173 | | |
| NFL | v1 | 0.2204 | 0.6304 | 0.0249 | -4.84% | +0.0102 [+0.0056, +0.0148] |
| NFL | v2a margin only | 0.2201 | 0.6299 | 0.0236 | -4.69% | +0.0099 [+0.0053, +0.0145] |
| NFL | **v2b full** | 0.2202 | 0.6303 | 0.0210 | -4.74% | +0.0100 [+0.0053, +0.0146] |
| NFL | *market* | 0.2102 | 0.6076 | 0.0200 | | |

The CFB Brier column covers all 2,395 games for the models but only the 2,303 priced games for the market, so those two
numbers are not directly comparable. The last column is.

## What each component contributed

Paired Brier differences; negative is better.

| component | NBA | CFB | NFL |
|---|---|---|---|
| margin target alone (v2a vs v1) | -0.00041 [-0.00092, +0.00010] | -0.00058 [-0.00145, +0.00032] | -0.00031 [-0.00111, +0.00055] |
| sport efficiency block (d3 vs v2a) | **-0.00095 [-0.00178, -0.00010]** | **-0.00702 [-0.01053, -0.00386]** | -0.00063 [-0.00208, +0.00071] |
| margin-residual Elo alone (d2 vs v2a) | -0.00023 [-0.00070, +0.00026] | **-0.00360 [-0.00564, -0.00171]** | +0.00053 [-0.00036, +0.00137] |
| margin-residual Elo on top of efficiency (v2b vs d3, post hoc) | +0.00002 [-0.00039, +0.00043] | -0.00024 [-0.00107, +0.00054] | +0.00073 [-0.00016, +0.00158] |

* **CFB opponent-adjusted ratings: earned.** This is where the improvement is. The Brier gain is similar in 2024, 2025 and
  2026 (-0.0085, -0.0070, -0.0081).
* **NBA Four Factors and venue splits: earned narrowly.** See the warning below.
* **NFL EPA: not earned.** The estimate leans the right way, but the interval includes zero.
* **Margin target: not earned alone in any sport.** It helps NBA once v2 features are present (-0.00068 [-0.00126, -0.00012]).
* **Margin-residual Elo: redundant.** It helps CFB alone but adds nothing measurable once the efficiency block is present.

## Market-orthogonal beta (ensembles)

Beta uses all priced games. The blend columns are strictly walk-forward, after a 300-game warm-up.

| sport | arm | beta [95% CI] | scored games | Brier blend - market [95% CI] | same, beta held in [0, 1] |
|---|---|---|---|---|---|
| NBA | v1 | -0.101 [-0.252, +0.034] | 3,969 | +0.00015 [-0.00031, +0.00063] | 0 (blend is the market) |
| NBA | v2a | -0.102 [-0.254, +0.038] | 3,969 | +0.00018 [-0.00028, +0.00067] | 0 (blend is the market) |
| NBA | v2b | -0.077 [-0.237, +0.069] | 3,969 | +0.00014 [-0.00019, +0.00049] | 0 (blend is the market) |
| CFB | v1 | +0.034 [-0.126, +0.184] | 1,979 | +0.00038 [-0.00010, +0.00089] | +0.00001 [-0.00028, +0.00028] |
| CFB | v2a | +0.047 [-0.109, +0.195] | 1,979 | +0.00039 [-0.00014, +0.00093] | -0.00001 [-0.00034, +0.00031] |
| CFB | v2b | +0.043 [-0.147, +0.224] | 1,979 | +0.00020 [-0.00016, +0.00054] | +0.00008 [-0.00021, +0.00037] |
| NFL | v1 | -0.049 [-0.301, +0.210] | 1,044 | +0.00022 [-0.00040, +0.00083] | 0 (blend is the market) |
| NFL | v2a | -0.050 [-0.319, +0.208] | 1,044 | +0.00024 [-0.00054, +0.00104] | 0 (blend is the market) |
| NFL | v2b | -0.102 [-0.392, +0.177] | 1,044 | +0.00013 [-0.00063, +0.00093] | 0 (blend is the market) |

No rung in any arm has a beta interval above zero, and no blend beats the market out of sample. In NBA and NFL the fitted
ensemble beta was negative in every block, so the constrained blend sets it to zero and simply returns the market. The
intervals are wide: this rules out a large weight, not a small one.

## Read these before promoting anything

1. **The NBA gain has faded.** By season it is -0.0027, -0.0015, -0.0001, -0.0005. Over the latest two seasons (1,760 games)
   it is -0.00023 [-0.00181, +0.00141]. The rule passes on the pooled sample, mostly because of 2024 and 2025.
2. **The CFB gain is mostly early-season.** For weeks 0-3 Brier goes from 0.1793 to 0.1558 (442 games). For weeks 8-11 it goes
   from 0.2013 to 0.1999. That fits a better preseason prior. In 106 postseason games it goes from 0.2162 to 0.2112, too few
   to be sure, so do not expect the full gain in bowls.
3. **CFB calibration error rose** from 0.0186 to 0.0262 even though Brier and log-loss improved.
4. **These games are not untouched.** v1 was scored on them first, and v2 was designed after seeing v1 lose. Live games are
   the clean test.
5. **NFL EPA is a retrospective vintage.** nflverse fits its EPA model on many seasons, then applies it to old plays. The
   plays are point-in-time; the yardstick is not. NFL did not pass anyway.

## Leakage checks

* Future-perturbation tests cover every v2 column in every sport, bit for bit, with a control that each column does move
  after the cutoff. They also run on the real history.
* One-off audit: 92 real test rows (40 NBA, 40 NFL, 12 CFB) were rebuilt with all later results and unpublished stats
  deleted. All 92 matched bit for bit.
* Six deliberate bugs were injected and all six were caught: stats visible at the final whistle, results visible at tip-off,
  results visible before the start, updates before snapshots at ties, beta seeing its own block, and beta using `<=`.
* Box scores and play-by-play become visible 12 hours after a game's estimated finish.
* `vegas_wp` is not used for the NFL garbage-time filter, because it contains the closing spread.

## Reproduce

    uv run python -m src.fetch_nfl_epa            # optional: rebuild data/nfl_team_epa.parquet
    uv run python -m src.ablation_v2              # about 20 minutes on 8 cores
    uv run python -m src.ablation_v2 --score-only # tables only
