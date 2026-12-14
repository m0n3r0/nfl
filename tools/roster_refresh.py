#!/usr/bin/env python3
"""Launchd-friendly full league snapshot (all 10 rosters + scoreboard).

The user crontab's game-day entries historically ran --light (no roster
reads), so the live poller kept using a stale lineup and its totals drifted
from Yahoo. This job runs the same full --all-rosters read on the intended
game-day windows (Mon/Tue/Fri 02:00-13:59 host time) every 30 minutes,
independent of the crontab. It is flock-protected so it cannot overlap a
manual/full run, and it leaves captured_at semantics alone: the report's
scoreboard timestamp is refreshed by the full read itself.
"""

from __future__ import annotations

import fcntl
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "logs" / "league-report.lock"
# Game-day windows from tools/crontab.template (host zone = JST).
GAME_DAYS = {0, 1, 4}  # Mon, Tue, Fri
WINDOW_START, WINDOW_END = 2, 13


def in_game_day_window(now: datetime) -> bool:
    return now.weekday() in GAME_DAYS and WINDOW_START <= now.hour <= WINDOW_END


def main() -> int:
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "w", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("league_report already running; skipping", flush=True)
            return 0
        if not in_game_day_window(datetime.now()):
            print("outside game-day window; skipping", flush=True)
            return 0
        cmd = [
            sys.executable,
            str(ROOT / "tools" / "league_report.py"),
            "--all-rosters",
            "--roster-delay", "10",
            "--out", "logs/league-report.json",
            "--audit", "logs/league-report.jsonl",
        ]
        print("running full roster refresh:", " ".join(cmd), flush=True)
        result = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
        if result.returncode == 0:
            try:
                payload = json.loads((ROOT / "logs" / "league-report.json")
                                    .read_text(encoding="utf-8"))
                print(f"full refresh ok: captured_at={payload.get('captured_at')} "
                      f"teams={len(payload.get('rosters') or {})}", flush=True)
            except (OSError, ValueError):
                print("full refresh ok", flush=True)
        if result.returncode != 0:
            if result.stderr:
                print(result.stderr.strip()[-2000:], flush=True)
            if result.stdout:
                print(result.stdout.strip()[-1000:], flush=True)
        return result.returncode


if __name__ == "__main__":
    sys.exit(main())