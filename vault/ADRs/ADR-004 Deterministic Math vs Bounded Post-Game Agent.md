---
title: "ADR-004 Deterministic Math vs Bounded Post-Game Agent"
type: adr
status: accepted
date: 2026-12-23
tags: [adr, holiday-gauntlet]
---
# ADR-004 Deterministic Math vs Bounded Post-Game Agent

Up: [[Holiday Gauntlet Home]]

## Context
LLM agents are useful for reading context and writing explanations, and dangerous when they can touch
numbers.

## Decision
- Code owns every number: features, fits, freezes, scores, CIs, `site/data/dashboard.json`, and the
  generated notes in this vault.
- Agents act only **after** settlement and only as narrators: post-mortems, miss taxonomy, blindspot
  proposals and ADR drafts (see `skills/morning-postmortem/SKILL.md`).
- Agents never modify `freeze/`, tags, `scores/`, model artifacts or dashboard metrics. Any number quoted
  in a narrative must be copied from a tagged receipt or `scores/` and cite it.

## Consequences
Narrative can be wrong without corrupting the benchmark; the benchmark stays reproducible.

<!-- gauntlet-sync:6657059787e56b60fe97fc04643f190af93568f9da2806b33f0869e87c49625d -->
