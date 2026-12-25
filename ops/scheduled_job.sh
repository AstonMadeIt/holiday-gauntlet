#!/usr/bin/env bash
# One scheduled tick: run one job through the receipted wrapper, then publish state receipts to
# the ops-state branch (never main). Exit code is the runner's (0 ok/paused/locked, 1 failed).
set -uo pipefail
cd "$(dirname "$0")/.."
job="${1:?usage: ops/scheduled_job.sh <job>}"
python3 ops/run_job.py run "$job"
status=$?
python3 ops/publish_state.py || echo "ops: publish_state failed; receipts remain locally" >&2
exit "$status"
