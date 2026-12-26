#!/usr/bin/env bash
# Run a job command; if tracked outputs changed, commit them on a fresh ops/<name>-<stamp> branch,
# push that branch, open a PR for the owner, and return the checkout to clean main (review #4).
# Never pushes main, never merges, never force-pushes.
set -euo pipefail
cd "$(dirname "$0")/../.."
name="${1:?usage: ops/jobs/outputs_to_pr.sh <name> <command...>}"
shift
"$@"
paths=(scores site vault logs/runs.jsonl)
if [ -z "$(git status --porcelain -- "${paths[@]}")" ]; then
  echo "ops-outputs: $name produced no tracked changes"
  exit 0
fi
ts="$(date -u +%Y%m%dT%H%M%SZ)"
branch="ops/${name}-${ts}"
git checkout -q -b "$branch"
git add -- "${paths[@]}"
git -c user.name="${HG_GIT_AUTHOR_NAME:-holiday-gauntlet-ops}" \
    -c user.email="${HG_GIT_AUTHOR_EMAIL:-ops@holiday-gauntlet.local}" \
    commit -q -m "${name} outputs (${ts})"
git push -q origin "HEAD:refs/heads/${branch}"
gh pr create --base main --head "$branch" \
  --title "${name} outputs (${ts})" \
  --body "Automated ${name} update from scheduled job. Owner reviews and merges; the worker never merges or pushes main."
git checkout -q main
git reset -q --hard origin/main
