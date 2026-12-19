#!/usr/bin/env python3
"""Render and install FD nation LaunchAgents.

Reads tools/launchd/com.fdnation.<agent>.plist.template, substitutes the
actual repo root, writes ~/Library/LaunchAgents/com.fdnation.<agent>.plist,
and loads it with launchctl (macOS only). Idempotent.

Agents:
  browser      browser keepalive (preflight chain)
  web          nfl-webd (Rust/axum, jra-van-re method) on 127.0.0.1:5000:
               ALL pages native — fantasy + prediction-engine analytics
               from local artifacts. Build first: cd rust && cargo build --release
  livepoints   ESPN live-points poller (tools/live_points.py --loop)
  league-roster  full --all-rosters refresh every 30 min on game days
               (Mon/Tue/Fri 02:00-13:59) via tools/roster_refresh.py; the
               crontab game-day entries historically used --light (no
               roster reads), which left the live lineup stale.
  predreport   prediction-engine artifact producer (tools/predictions_report.py):
               daily 06:12 JST + Wed 21:05, writes data/web/*.json that the
               analytics pages read. Replaces the old Flask web backend.
  predlive     hybrid forecast updates on visits, kickoffs, finals and a
               60-second live clock (tools/prediction_live.py --loop)
"""

from __future__ import annotations

import argparse
import os
import plistlib
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENTS = ("browser", "web", "livepoints", "league-roster", "predreport",
            "predlive", "logrotate")


def template_path(agent: str, repo_root: Path = ROOT) -> Path:
    if agent not in AGENTS:
        raise ValueError(f"unknown agent {agent!r} (choose from {', '.join(AGENTS)})")
    return repo_root / "tools" / "launchd" / f"com.fdnation.{agent}.plist.template"


def dest_path(agent: str) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"com.fdnation.{agent}.plist"


def render(agent: str = "browser", repo_root: Path = ROOT) -> dict:
    """Render an agent's plist template for repo_root and return the plist object."""
    text = template_path(agent, repo_root).read_text(encoding="utf-8").replace(
        "@REPO_ROOT@", str(repo_root))
    return plistlib.loads(text.encode())


def _reload(agent: str, dest: Path) -> None:
    """Reload a LaunchAgent with the modern bootout/bootstrap pair.

    The old ``launchctl unload``/``load`` pair is deprecated and can fail with
    EIO on jobs that are not loaded (or already loaded), which made re-runs
    print a scary error even though the install succeeded. bootout is a
    no-op-ish when the job is absent; bootstrap validates the plist and fails
    loudly if it is malformed.
    """
    label = f"com.fdnation.{agent}"
    domain = f"gui/{os.getuid()}"

    def run(args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["launchctl", *args], capture_output=True,
                              text=True, check=False)

    run(["bootout", f"{domain}/{label}"])
    result = run(["bootstrap", domain, str(dest)])
    if result.returncode != 0:
        # It may still be loaded from an older installer; retry once.
        run(["bootout", f"{domain}/{label}"])
        result = run(["bootstrap", domain, str(dest)])
    if result.returncode != 0:
        raise RuntimeError(f"launchctl bootstrap failed: {result.stderr.strip()}")


def install(agent: str = "browser", load: bool = True) -> Path:
    """Write the rendered plist and (re)load it with launchctl."""
    rendered = render(agent)
    dest = dest_path(agent)
    dest.parent.mkdir(parents=True, exist_ok=True)
    # mkstemp + os.replace: a killed install must not leave a truncated plist
    # that launchctl then refuses to load.
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.",
                                   suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(plistlib.dumps(rendered))
        os.replace(tmp_name, dest)
    finally:
        Path(tmp_name).unlink(missing_ok=True)
    if load:
        _reload(agent, dest)
    return dest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--agent", choices=AGENTS, default="browser")
    parser.add_argument("--no-load", action="store_true", help="write the plist without loading it")
    args = parser.parse_args()
    if sys.platform != "darwin":
        print("launchd agents are macOS-only", file=sys.stderr)
        return 2
    try:
        dest = install(args.agent, load=not args.no_load)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"installed {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
