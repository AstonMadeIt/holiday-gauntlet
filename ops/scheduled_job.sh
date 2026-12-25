#!/usr/bin/env bash
# One scheduled tick (review #4): start from current origin/main, run one job through the receipted
# wrapper, write runtime receipts under gitignored ops/state/, then publish state to ops-state.
# Exit code is the runner's (0 ok/paused/locked, 1 failed). Fails closed on dirty/non-main checkout.
set -uo pipefail
cd "$(dirname "$0")/.."
root="$(pwd)"
job="${1:?usage: ops/scheduled_job.sh <job>}"
git fetch -q origin main || { echo "ops: git fetch origin main failed" >&2; exit 1; }
branch="$(git rev-parse --abbrev-ref HEAD)"
if [ "$branch" != "main" ]; then
  echo "ops: refusing to run from branch '$branch'; scheduled jobs require main" >&2
  exit 1
fi
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "ops: tracked working tree is dirty; refusing to overwrite (route outputs through a PR)" >&2
  exit 1
fi
git reset -q --hard origin/main || { echo "ops: reset to origin/main failed" >&2; exit 1; }
mkdir -p "$root/ops/state/receipts" "$root/ops/state/dlq" "$root/ops/state/missed-freeze"
python3 ops/run_job.py --root "$root" run "$job" \
  --receipts-dir "$root/ops/state/receipts" \
  --dlq-dir "$root/ops/state/dlq" \
  --state-dir "$root/ops/state"
status=$?
python3 ops/publish_state.py --root "$root" || echo "ops: publish_state failed; receipts remain locally" >&2
exit "$status"
