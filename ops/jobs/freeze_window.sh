#!/usr/bin/env bash
# Freeze-window job: plan from tags (an untagged file is never frozen), freeze only due games
# (bounded by --within-minutes and --game-ids), and in official mode commit, tag, push and verify
# each freeze/<game_id> tag on GitHub. Dry run unless HG_FREEZE_OFFICIAL=1 AND a non-admin machine
# identity is configured (HG_OPS_MACHINE_LOGIN; see ops/IDENTITY.md).
set -euo pipefail
cd "$(dirname "$0")/../.."
exec python3 ops/freeze_cycle.py --within-minutes "${HG_FREEZE_WINDOW_MINUTES:-30}"
