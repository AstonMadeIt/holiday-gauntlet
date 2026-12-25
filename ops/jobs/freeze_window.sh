#!/usr/bin/env bash
# Freeze-window job: ask ops/freeze_window.py whether a game is inside its T-30m..T-10m window,
# then run src.freeze_v2 for the due date. Dry run unless HG_FREEZE_OFFICIAL=1 AND the operator has
# authorized official freezes on this machine. Never tags or pushes; the operator/skill does that.
set -euo pipefail
cd "$(dirname "$0")/../.."

plan="$(python3 ops/freeze_window.py --within-minutes "${HG_FREEZE_WINDOW_MINUTES:-30}")"
echo "$plan"
action="$(printf '%s' "$plan" | python3 -c 'import json,sys; print(json.load(sys.stdin)["action"])')"
if [ "$action" != "freeze" ]; then
  echo "freeze-window: no game due; skipping"
  exit 0
fi

dates="$(printf '%s' "$plan" | python3 -c 'import json,sys; print(" ".join(json.load(sys.stdin)["dates"]))')"
for date in $dates; do
  echo "freeze-window: date $date"
  if [ "${HG_FREEZE_OFFICIAL:-0}" = "1" ]; then
    echo "freeze-window: OFFICIAL mode (HG_FREEZE_OFFICIAL=1)"
    uv run --locked python -m src.freeze_v2 --date "$date" --official
  else
    echo "freeze-window: dry-run mode (set HG_FREEZE_OFFICIAL=1 to write official freezes)"
    uv run --locked python -m src.freeze_v2 --date "$date"
  fi
done
