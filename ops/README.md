# Holiday Gauntlet operations

Receipted, fail-closed job runner and outside watchdog for the Holiday Gauntlet slate.
Stdlib-only Python, run from this repo (`ops/`). Design: `agent-lab/docs/decisions/ADR-0005-control-plane.md`.

## Pieces

| Piece | File | What it does |
|---|---|---|
| Job wrapper | `ops/run_job.py` | Lock per job, shared pause flag, timeout, retries, write-once receipt read back, DLQ on final failure, atomic heartbeat |
| Job catalog | `ops/jobs.json` | `missed-freeze`, `freeze-window`, `settle-score`, `site-build`, `vault-sync` (commands, timeout, attempts, cadence) |
| Missed freeze | `ops/missed_freeze.py` | Writes `ops/missed-freeze/<game_id>.json` for games past T−10m with no freeze; never back-fills, never touches `freeze/` |
| Freeze window | `ops/freeze_window.py` + `ops/freeze_cycle.py` + `ops/jobs/freeze_window.sh` | Plan from tags (untagged file is never frozen); freeze only due games; dry run unless `HG_FREEZE_OFFICIAL=1` |
| Frozen state | `ops/frozen.py` | Frozen = matching `freeze/<game_id>` tag created before T-10m (remote tag check when requested) |
| Freeze publish | `ops/freeze_publish.py` | Commit official freeze files, create annotated tags, push, verify tags/commit on GitHub (never force) |
| Machine identity | `ops/identity.py` | Fail-closed non-admin identity guard (SSH deploy key or non-admin machine user); see `ops/IDENTITY.md` |
| State publisher | `ops/publish_state.py` | Copies receipts/heartbeats into the `ops-state` branch only (never `main`); push requires `--push` or `HG_OPS_PUBLISH=1` |
| Watchdog | `ops/watchdog.py` + `.github/workflows/ops-watchdog.yml` | Runs in GitHub Actions every 15 min; checks unaccounted games and stale/failing/paused jobs; opens/comments/closes one `maintenance` issue (alarm hygiene) |
| Schedules | `ops/schedule/` | Renders launchd plists from `ops/jobs.json`; `install.sh --print` is read-only, `--apply` writes to `~/Library/LaunchAgents` and loads |

## Kill switch (R29)

Every job checks the shared crew flag `$AGENT_LAB_STATE/bots.paused` (default `~/.agent-lab/bots.paused`).
`just bots-off` writes that flag; the next tick writes a `paused` receipt and does not run the command.
If the flag exists but cannot be read, the job **fails** with a receipt and lands in `ops/dlq/` (R11 fail closed).

## Receipts, state, and what is committed

- `ops/receipts/<job>/<stamp>.json` — write-once receipts (committed as evidence).
- `ops/missed-freeze/<game_id>.json` — MISSED_FREEZE receipts (committed).
- `ops/dlq/<job>__<stamp>.json` — dead letters for final failures (committed).
- `ops/state/` — heartbeats, locks, logs (gitignored; heartbeats published to `ops-state` branch).

## Run locally

```bash
python3 ops/run_job.py status
python3 ops/run_job.py run missed-freeze          # [WRITE] receipts under ops/
python3 ops/freeze_window.py                      # read-only freeze-window plan
python3 ops/watchdog.py --no-state-branch         # read-only local findings
bash ops/schedule/install.sh --print              # read-only: render plists
bash ops/schedule/install.sh --apply              # [WRITE] install LaunchAgents on the mini
```

## What is deliberately NOT automated yet

- Official freezes still require `HG_FREEZE_OFFICIAL=1` plus the machine identity in `ops/IDENTITY.md`
  (deploy key or non-admin machine user). `freeze_cycle` now commits, tags, pushes and verifies the
  freeze tag; the launchd schedule still has to be installed on the mini and proven by a dry-run day.
- `settle-score`, `site-build`, `vault-sync` change repo files; committing them to `main` stays a
  reviewed PR step until the settler branch/PR route is wired.
