# Holiday Gauntlet operations

Receipted, fail-closed job runner and outside watchdog for the Holiday Gauntlet slate.
Stdlib-only Python, run from this repo (`ops/`). Design: `agent-lab/docs/decisions/ADR-0005-control-plane.md`.

## Pieces

| Piece | File | What it does |
|---|---|---|
| Job wrapper | `ops/run_job.py` | Lock per job, shared pause flag, timeout, retries, write-once receipt read back, DLQ on final failure, atomic heartbeat |
| Job catalog | `ops/jobs.json` | `missed-freeze`, `freeze-window`, `live-collector`, `settle-score`, `site-build`, `vault-sync` (commands, timeout, attempts, cadence) |
| Missed freeze | `ops/missed_freeze.py` | Writes `ops/missed-freeze/<game_id>.json` for games past T−10m with no freeze; never back-fills, never touches `freeze/` |
| Freeze window | `ops/freeze_window.py` + `ops/freeze_cycle.py` + `ops/jobs/freeze_window.sh` | Plan from tags (untagged file is never frozen); freeze only due games; dry run unless `HG_FREEZE_OFFICIAL=1` |
| Frozen state | `ops/frozen.py` | Frozen = matching `freeze/<game_id>` tag created before T-10m (remote tag check when requested) |
| Freeze publish | `ops/freeze_publish.py` | Commit official freeze files, create annotated tags, push, verify tags/commit on GitHub (never force) |
| Machine identity | `ops/identity.py` | Fail-closed non-admin identity guard (SSH deploy key or non-admin machine user); see `ops/IDENTITY.md` |
| State publisher | `ops/publish_state.py` | Copies runtime receipts/missed-freeze/DLQ/heartbeats from gitignored `ops/state/` into the `ops-state` branch only (never `main`); push requires `--push` or `HG_OPS_PUBLISH=1` |
| Scheduled tick | `ops/scheduled_job.sh` + `ops/jobs/outputs_to_pr.sh` | Starts from `origin/main` (refuses dirty/non-main), runs one job via the receipted wrapper from `ops/state/`, publishes state; settle/site/vault outputs land on a fresh `ops/<name>-<stamp>` branch + PR (never `main`) |
| Live collector | `ops/live_job.py` | Every minute while a slate game is in its `start-6h..start+6h` window: one collector poll publishing `live.json` to `live-data` via the deploy key; no-op outside windows |
| Phone alerts | `ops/alerts.py` | Watchdog `--alert` POSTs JSON to `HG_ALERT_WEBHOOK_URL` (optional Bearer `HG_ALERT_WEBHOOK_TOKEN`) on a new/changed finding set; repeats suppressed by issue comment fingerprint; delivery errors fail the workflow |
| Watchdog | `ops/watchdog.py` + `.github/workflows/ops-watchdog.yml` | Runs in GitHub Actions every 15 min; reads missed-freeze receipts from both `main` and `ops-state`; checks unaccounted games and stale/failing/paused jobs; opens/comments/closes one `maintenance` issue (alarm hygiene); optional webhook alert |
| Slate auditor | `ops/slate_audit.py` | Read-only: for a Central-time date, classifies every modelled game as `OK`, `NOT_MERGED`, `MISSED`, `UNACCOUNTED`, `INVALID` or `PENDING`; prints a table and counts; exits nonzero on `NOT_MERGED`/`UNACCOUNTED`/`INVALID` |
| Schedules | `ops/schedule/` | Renders launchd plists from `ops/jobs.json`; `install.sh --print` is read-only, `--apply` writes to `~/Library/LaunchAgents` and loads |

## Kill switch (R29)

Every job checks the shared crew flag `$AGENT_LAB_STATE/bots.paused` (default `~/.agent-lab/bots.paused`).
`just bots-off` writes that flag; the next tick writes a `paused` receipt and does not run the command.
If the flag exists but cannot be read, the job **fails** with a receipt and lands in `ops/dlq/` (R11 fail closed).

## Receipts, state, and what is committed

- `ops/receipts/<job>/<stamp>.json` — write-once receipts (committed as evidence).
- `ops/missed-freeze/<game_id>.json` — MISSED_FREEZE receipts (committed).
- `ops/dlq/<job>__<stamp>.json` — dead letters for final failures (committed).
- `ops/state/` — heartbeat, locks, logs and runtime receipts/missed-freeze/DLQ (gitignored; published to the `ops-state` branch under their canonical `ops/receipts`, `ops/missed-freeze`, `ops/dlq` and `ops/state/heartbeats.json` paths).

## Phone alerts

`ops/alerts.py` POSTs `{"title","text","priority":"high"}` JSON to `HG_ALERT_WEBHOOK_URL` (an optional
`HG_ALERT_WEBHOOK_TOKEN` is sent as `Authorization: Bearer`). The URL is never printed or receipted.

Owner setup (once): add repository secrets `HG_ALERT_WEBHOOK_URL` (and optionally
`HG_ALERT_WEBHOOK_TOKEN`) in GitHub → Settings → Secrets and variables → Actions. Use a relay or
webhook that forwards to your phone (e.g. an ntfy/Pushover relay). Until it is set, the workflow runs
the issue-only watchdog and prints that the phone channel is unconfigured. GitHub mobile
notifications for the `maintenance` issue are the fallback.

Tamper test: `HG_ALERT_WEBHOOK_URL=... python3 ops/alerts.py --title test --body "watchdog path"
→ expect HTTP 2xx; a bad URL or HTTP error exits 1. To prove the outside path, stop the Mac / unload
launchd mid-window and confirm a `STALE_JOB` or `NO_OPS_STATE` alert reaches the phone within the
watchdog cadence (15 min cron + grace).

## Run locally

```bash
python3 ops/run_job.py status
python3 ops/run_job.py run missed-freeze          # [WRITE] receipts under ops/
python3 ops/freeze_window.py                      # read-only freeze-window plan
python3 ops/watchdog.py --no-state-branch         # read-only local findings
python3 ops/slate_audit.py --date 2026-12-25      # read-only slate audit for a Central-time date
bash ops/schedule/install.sh --print              # read-only: render plists
bash ops/schedule/install.sh --apply              # [WRITE] install LaunchAgents on the mini
```

## What is deliberately NOT automated yet

- Official freezes still require `HG_FREEZE_OFFICIAL=1` plus the machine identity in `ops/IDENTITY.md`
  (deploy key or non-admin machine user). `freeze_cycle` now commits, tags, pushes and verifies the
  freeze tag; the launchd schedule still has to be installed on the mini and proven by a dry-run day.
- `settle-score`, `site-build`, `vault-sync` now land on fresh PR branches (`outputs_to_pr.sh`) and
  the worker never merges or pushes `main`; the owner still reviews and merges those PRs.
- LaunchAgents are rendered but not installed on the mini by this repo; `schedule-apply` is an owner
  action, followed by a full dry-run day before official freezes are enabled.
- Proof of tag arrival time: `.github/workflows/freeze-tag-arrival.yml` records a
  `freeze-tag-arrival` check run with GitHub's server `created_at` for each `freeze/*` tag push
  (success only if arrival < T-10m); `python3 ops/tag_arrival.py --tag freeze/<game_id>` reads it.
  The workflow only activates after merge to `main`, and the scorer does not require the check run yet.
