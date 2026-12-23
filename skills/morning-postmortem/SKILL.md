---
name: morning-postmortem
description: Bounded post-game analyst protocol for Holiday Gauntlet — reads settled misses, tagged receipts, box scores and blindspots, then writes backlinked Obsidian vault notes and blindspot proposals. Narrative only; never modifies probabilities, receipts, scores, or dashboard metrics.
---

# Morning post-mortem — bounded analyst protocol

## Purpose
Explain *why* the model and the market disagreed or missed, in a linked research notebook, without touching any number that the benchmark publishes.

## Boundary (read this twice)
**Allowed to read:** tagged receipts (`git show freeze/<game_id>:...`), `scores/`, `site/data/dashboard.json`, final box scores, public injury/news reports, `logs/runs.jsonl`, existing vault notes.
**Allowed to write:** Obsidian vault notes (post-mortems, daily summaries, blindspot proposals, ADR drafts), and its own log lines in `logs/runs.jsonl` with stage `postmortem.*`.
**Forbidden:** editing `freeze/`, tags, `scores/`, model artifacts, features, `site/data/dashboard.json`, `site/`, or any probability/metric anywhere. If a number looks wrong, write an incident note and flag it for a human; do not correct it.

## Procedure

### 1. Select the day's settled games
From `scores/`, take games settled since the last post-mortem. Rank by:
- absolute model error difference: `(p_champion − y)^2 − (p_market − y)^2` (where the model lost most to the market)
- largest |champion − market| edge
- any game with blindspot flags or DQ WARN

Analyze the top misses (default: up to 5) plus any incident.

### 2. Gather context
For each selected game: frozen ladder predictions and market snapshot from the **tagged** receipt, final score, box score, and publicly reported pre-game news (injuries, rest, weather) with source links and timestamps. Note whether news broke **before or after** the freeze — only pre-freeze information is a fair model critique of inputs; post-freeze news is variance/information the freeze could not have.

### 3. Classify the miss
Assign one primary category (and optional secondary):
`INJURY_SHOCK`, `REST_OR_MOTIVATION` (Week 17–18 rest, bowl opt-outs), `BACK_TO_BACK_TRAVEL`, `NEUTRAL_SITE`, `PACE_OR_EFFICIENCY_SHIFT`, `MARKET_MOVED_LATE`, `SMALL_SAMPLE_VARIANCE`, `DATA_OR_PIPELINE` (possible bug — escalate), `OTHER`.

### 4. Write notes
Vault layout (create if missing):
```
vault/                                  # generated skeleton: uv run --locked python -m src.vault_sync_v2
  Holiday Gauntlet Home.md              # index
  ADRs/ADR-00N <title>.md
  Backtests/2026-12-23-Walk-Forward-Baseline.md
  Blindspots/Registry.md
  Slates/YYYY-MM-DD-<slug>.md
  Postmortems/YYYY-MM-DD/<game_id>.md   # written by this protocol
  Postmortems/YYYY-MM-DD/Daily.md
```
Generated notes carry a `<!-- gauntlet-sync:<sha256> -->` marker; `src.vault_sync_v2` never overwrites a note whose marker no longer matches (hand edits are preserved). Link new notes back to `[[Holiday Gauntlet Home]]`.
Per-game note front-matter:
```yaml
---
game_id: nfl-401873141
sport: NFL
date_ct: 2026-12-25
receipt_tag: freeze/nfl-401873141
receipt_sha256: <from receipt>
category: REST_OR_MOTIVATION
tags: [postmortem, nfl, rest_or_motivation]
---
```
Body: what was frozen (numbers copied verbatim from the tagged receipt, cited), what happened, market vs model, context with sources, category rationale, hypothesis for future features (**proposal only**; it must be tested by the deterministic pipeline before any adoption).

Backlinks: link each game note to the daily note, relevant blindspot entries, and ADRs (`[[...]]`). Daily note links every settled game and summarizes patterns.

### 5. Blindspot proposals
If a recurring pattern appears, append a **proposal** to the blindspot registry note with evidence links. Changes to the code blindspot registry are made by a human/engineering change with tests, not by this protocol.

### 6. Link back to the site (optional, engineering step)
If post-mortem links should appear in the receipt drawer, that happens through the deterministic site build reading vault metadata — never by hand-editing `dashboard.json`.

### 7. Verify boundary held
```bash
git status --porcelain freeze/ scores/ data/ site/ src/   # must be empty
git tag -l 'freeze/*' | wc -l                              # unchanged
```
Log `postmortem.write` with counts.

## Report
Games reviewed, categories assigned, notes written (paths), blindspot proposals, suspected pipeline issues escalated, boundary check result.
