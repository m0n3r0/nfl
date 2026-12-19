#!/usr/bin/env python3
"""Cap the size of logs/*.log — cron and launchd append forever.

Rotates in place (copy to .1, shift .1/.2/.3, truncate the original) so
long-running processes holding the log file open keep writing to the same
inode and nothing is lost. JSONL audit logs are intentionally left alone:
the web layer reads them as a series and the history is the audit trail.

Safe to run concurrently and repeatedly; files under the cap are untouched.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LOGS = ROOT / "logs"


def rotate(path: Path, max_bytes: int, keep: int) -> bool:
    """Rotate one log if it is at/over max_bytes. Returns True if rotated."""
    try:
        if path.stat().st_size < max_bytes:
            return False
        data = path.read_bytes()
    except OSError:
        return False

    # Shift .keep-1 -> .keep, ... .1 -> .2, then the live log -> .1.
    for index in range(keep - 1, 0, -1):
        older = path.with_name(f"{path.name}.{index}")
        newer = path.with_name(f"{path.name}.{index + 1}")
        if older.exists():
            os.replace(older, newer)
    if path.with_name(f"{path.name}.1").exists():
        path.with_name(f"{path.name}.1").unlink(missing_ok=True)
    path.with_name(f"{path.name}.1").write_bytes(data)
    # Truncate in place: launchd/cron hold the fd open and keep appending.
    path.write_bytes(b"")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--logs-dir", default=str(DEFAULT_LOGS))
    parser.add_argument("--max-bytes", type=int, default=5 * 1024 * 1024,
                        help="rotate a log once it reaches this size (default 5 MiB)")
    parser.add_argument("--keep", type=int, default=3, help="old copies to keep")
    parser.add_argument("--dry-run", action="store_true",
                        help="report what would be rotated without changing anything")
    args = parser.parse_args()

    logs = Path(args.logs_dir)
    if not logs.is_dir():
        print(f"no logs directory: {logs}", file=sys.stderr)
        return 2

    if args.dry_run:
        would = [p.name for p in sorted(logs.glob("*.log"))
                 if p.stat().st_size >= args.max_bytes]
        print("would rotate: " + (", ".join(would) if would else "nothing"))
        return 0

    rotated = 0
    # *.log only: rotated copies (*.log.1, ...) never match.
    for path in sorted(logs.glob("*.log")):
        try:
            if rotate(path, args.max_bytes, max(1, args.keep)):
                rotated += 1
                print(f"rotated {path.name}")
        except OSError as exc:
            print(f"warning: could not rotate {path}: {exc}", file=sys.stderr)
    print(f"logrotate: {rotated} rotated, cap {args.max_bytes} bytes, keep {args.keep}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())