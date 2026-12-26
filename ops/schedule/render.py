#!/usr/bin/env python3
"""Render macOS launchd plists for the ops jobs from ops/jobs.json (no side effects).

    python3 ops/schedule/render.py [--root DIR] [--out DIR] [--publish-state]

Writes one plist per job into ``--out`` (default: stdout is not used; files go to
``ops/schedule/generated/<job>.plist``). ``ops/schedule/install.sh`` copies them to
``~/Library/LaunchAgents`` only when run with ``--apply``.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from xml.sax.saxutils import escape

DEFAULT_ROOT = Path(__file__).resolve().parent.parent.parent


def render_plist(root: Path, job: str, cfg: dict) -> str:
    label = f"com.holidaygauntlet.ops.{job}"
    interval = int(cfg.get("launchd_interval_seconds") or int(cfg.get("every_minutes", 60)) * 60)
    env = {
        "PATH": f"/opt/homebrew/bin:/usr/local/bin:{Path.home() / '.local/bin'}:/usr/bin:/bin",
        "HG_OPS_PUBLISH": cfg.get("publish_state", "1"),
        "HG_OPS_MACHINE_LOGIN": cfg.get("machine_login", "deploy-key:holiday-gauntlet-ops"),
        "HG_OPS_DEPLOY_KEY": str(Path.home() / ".ssh" / "holiday_gauntlet_ops"),
        "HG_GIT_AUTHOR_NAME": "holiday-gauntlet-ops",
        "HG_GIT_AUTHOR_EMAIL": "ops@holiday-gauntlet.local",
    }
    env.update({str(k): str(v) for k, v in (cfg.get("env") or {}).items()})
    env_xml = "\n".join(
        f"      <key>{escape(k)}</key>\n      <string>{escape(str(v))}</string>" for k, v in env.items())
    log_dir = "~/Library/Logs/holiday-gauntlet"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>{escape(label)}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>{escape(str(root / "ops" / "scheduled_job.sh"))}</string>
    <string>{escape(job)}</string>
  </array>
  <key>WorkingDirectory</key>
  <string>{escape(str(root))}</string>
  <key>StartInterval</key>
  <integer>{interval}</integer>
  <key>RunAtLoad</key>
  <false/>
  <key>EnvironmentVariables</key>
  <dict>
{env_xml}
  </dict>
  <key>StandardOutPath</key>
  <string>{escape(log_dir)}/{escape(job)}.out.log</string>
  <key>StandardErrorPath</key>
  <string>{escape(log_dir)}/{escape(job)}.err.log</string>
</dict>
</plist>
"""


def render_all(root: Path, out_dir: Path) -> list[Path]:
    jobs = json.loads((root / "ops" / "jobs.json").read_text(encoding="utf-8"))["jobs"]
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for job, cfg in sorted(jobs.items()):
        path = out_dir / f"{job}.plist"
        path.write_text(render_plist(root, job, cfg), encoding="utf-8")
        written.append(path)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    out = args.out or root / "ops" / "schedule" / "generated"
    try:
        paths = render_all(root, out)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for p in paths:
        print(p)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
