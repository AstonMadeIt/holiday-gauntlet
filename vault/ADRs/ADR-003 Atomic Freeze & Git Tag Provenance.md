---
title: "ADR-003 Atomic Freeze & Git Tag Provenance"
type: adr
status: accepted
date: 2026-12-23
tags: [adr, holiday-gauntlet]
---
# ADR-003 Atomic Freeze & Git Tag Provenance

Up: [[Holiday Gauntlet Home]]

## Context
Local clocks can be wrong and files can be edited. Public proof needs content addressing and a public
timestamp.

## Decision
- `src/freeze_v2.py` writes one canonical JSON per game, published with `os.link` (fails if the name
  exists), so a freeze is never overwritten or seen half-written. The deadline
  `now < start_utc - 10 min` is checked before work and again right before the link.
- Official freezes live at `freeze/<game_id>.json` with `freeze/<game_id>.receipt.json` (SHA-256, bytes).
- Each freeze is committed and annotated-tagged `freeze/<game_id>`; pushing the tag makes the time public.
- `src/score_v2.py` scores **only** `git show freeze/<game_id>:freeze/<game_id>.json`, requiring tag bytes ==
  working tree == HEAD, receipt SHA-256 match, `frozen_at_utc < start_utc - 10 min`, `as_of_utc < start_utc`
  and tag commit time `< start_utc`.
- Dry runs go to `artifacts/dry_run/<date>/<run_id>/`, carry `mode: dry_run`, and are never scored.
- A missed freeze is recorded as missed, never back-filled.

## Consequences
Anyone can clone the repo with tags and re-verify every published probability.

<!-- gauntlet-sync:c2d10202545367b2a6190e46a5b8f50b2cfd437ec95fce2c9a0bd88a9cb66974 -->
