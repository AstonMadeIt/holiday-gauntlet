# Holiday Gauntlet command surface. Read-only recipes are unlabelled; anything that writes says [WRITE].

default:
    @just --list

# show shared pause flag and the latest job heartbeats
crew-status:
    python3 ops/run_job.py status

# [WRITE] stop every scheduled ops job through the shared pause flag (R29)
bots-off:
    mkdir -p "$${AGENT_LAB_STATE:-$$HOME/.agent-lab}" && date -u +%FT%TZ > "$${AGENT_LAB_STATE:-$$HOME/.agent-lab}/bots.paused" && echo "[WRITE] pause flag created"

# [WRITE] remove the shared pause flag
bots-on:
    rm -f "$${AGENT_LAB_STATE:-$$HOME/.agent-lab}/bots.paused" && echo "[WRITE] pause flag removed"

# [WRITE] run one job from ops/jobs.json through the receipted wrapper
ops-run job:
    python3 ops/run_job.py run {{job}}

# [WRITE] record MISSED_FREEZE receipts for games past their hard stop
missed-freeze:
    python3 ops/run_job.py run missed-freeze

# print the freeze-window plan and the launchd plists (read-only)
schedule-print:
    python3 ops/freeze_window.py
    bash ops/schedule/install.sh --print

# [WRITE] render and install LaunchAgents on this machine
schedule-apply:
    bash ops/schedule/install.sh --apply

# run the outside watchdog logic locally (read-only)
watchdog:
    python3 ops/watchdog.py --no-state-branch
