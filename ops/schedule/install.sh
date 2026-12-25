#!/usr/bin/env bash
# Install the holiday-gauntlet ops schedules as macOS LaunchAgents on this machine.
#   ops/schedule/install.sh --print   # read-only: render and list the plists
#   ops/schedule/install.sh --apply   # [WRITE] copy to ~/Library/LaunchAgents and load
# The runner honors the shared kill switch: ~/.agent-lab/bots.paused (just bots-off).
set -euo pipefail
cd "$(dirname "$0")/../.."
mode="${1:---print}"
root="$(pwd)"
python3 ops/schedule/render.py --root "$root"
agent_dir="$HOME/Library/LaunchAgents"
case "$mode" in
  --print)
    echo "dry run: plists rendered; rerun with --apply to install into $agent_dir"
    ;;
  --apply)
    mkdir -p "$agent_dir" "$HOME/Library/Logs/holiday-gauntlet"
    for f in ops/schedule/generated/*.plist; do
      dest="$agent_dir/$(basename "$f")"
      cp "$f" "$dest"
      launchctl bootout "gui/$(id -u)" "$dest" 2>/dev/null || true
      launchctl bootstrap "gui/$(id -u)" "$dest"
      echo "[WRITE] loaded $dest"
    done
    echo "verify: launchctl list | grep com.holidaygauntlet.ops"
    ;;
  *)
    echo "usage: ops/schedule/install.sh [--print|--apply]" >&2
    exit 2
    ;;
esac
