# AGENTS.md — Operating rules for agents on Holiday Gauntlet

Applies to every coding/analyst agent working in this repo (Grok Bot, OpenCode, T3 Code, CI bots, humans pairing with them). Read `ARCHITECTURE.md` first; its invariants I1–I7 are binding.

## Prime directive
The public claim is: **every probability was frozen before the game, is verifiable from a Git tag, and is scored against a frozen market.** Never do anything that weakens, obscures, or retroactively edits that claim.

## Hard rules
1. **Never write, edit, rename, or delete anything in `freeze/` after it is tagged.** Never move, delete, or re-create a `freeze/*` tag. Never force-push.
2. **Never back-fill a missed freeze.** After the T−10m hard stop the game is `MISSED_FREEZE`. Record it; do not repair it.
3. **Never put market data into features.** Market prices are benchmark-only (I2).
4. **Never use information timestamped at or after a game's start** for that game's features, predictions, or freeze (I1).
5. **Never let an LLM produce or adjust a probability, score, CI, or metric.** Agents narrate; code computes (I5).
6. **Never score from untagged files.** Scoring reads `git show freeze/<game_id>:freeze/<game_id>.json` only (I6).
7. **DQ FAIL means stop** for the affected games. Do not bypass, downgrade, or comment out a gate to make a run pass (I4).
8. **Do not publish, push, or deploy** unless the operator asked for it in this session. Prepare commits locally and report.
9. **Label previews honestly.** Synthetic or dry-run values must carry `DRY_RUN_PREVIEW` / `preview` markers end-to-end.

## Skills (runbooks)
| Skill | When | Writes |
|---|---|---|
| [`skills/freeze-slate`](skills/freeze-slate/SKILL.md) | Before each game's T−10m hard stop | `freeze/<game_id>.json`, commit, tag, push (if authorized), `logs/runs.jsonl` |
| [`skills/settle-and-score`](skills/settle-and-score/SKILL.md) | After games go final | `scores/`, `site/`, `logs/runs.jsonl` |
| [`skills/morning-postmortem`](skills/morning-postmortem/SKILL.md) | Morning after settlement | Obsidian vault notes, blindspot registry proposals |
| [`skills/dq-audit`](skills/dq-audit/SKILL.md) | Daily, before freezes, after pipeline changes | audit report, `logs/runs.jsonl` |

## Standard commands
```bash
uv sync --locked
uv run --locked pytest -q
uv run --locked ruff check .
uv run --locked python -m src.build_site
uv run --locked python -m src.vault_sync_v2
git tag -l 'freeze/*'
git show 'freeze/<game_id>:freeze/<game_id>.json'
```

## Logging
Append one JSON object per stage to `logs/runs.jsonl`:
```json
{"started_at_utc":"2026-12-25T16:49:12Z","run_id":"freeze-20261225-1649","stage":"freeze.receipt","sport":"NBA","status":"PASS","duration_ms":812,"row_count":1,"detail":"nba-401909097 tagged freeze/nba-401909097"}
```
Pipeline stages written by `src/telemetry.py` use `status` ∈ `ok | error`; the site maps these to `PASS | FAIL`. Never log secrets.

## Time
Store and compare in UTC. Report to humans in CT and ET. Hard stop = `start_utc − 10 minutes`.

## Handoff format
End every run with: what ran, gates and results, receipts created/verified (with tags), anything skipped and why, files changed, and whether anything needs operator approval (push/deploy).
