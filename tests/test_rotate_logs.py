"""Tests for tools/rotate_logs.py (issue #18: logs were never capped)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "rotate_logs.py"


def _run(logs: Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--logs-dir", str(logs), *extra],
        capture_output=True, text=True,
    )


def test_rotates_oversized_log_and_keeps_one_copy(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    big = logs / "web.log"
    big.write_text("x" * 1000)

    result = _run(logs, "--max-bytes", "100", "--keep", "3")

    assert result.returncode == 0, result.stderr
    assert big.stat().st_size == 0  # truncated in place, fd stays valid
    assert (logs / "web.log.1").read_text() == "x" * 1000
    assert not (logs / "web.log.2").exists()


def test_leaves_small_logs_and_jsonl_alone(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    small = logs / "team-operator.log"
    small.write_text("small")
    audit = logs / "team-operator.jsonl"
    audit.write_text("y" * 5000)

    result = _run(logs, "--max-bytes", "100")

    assert result.returncode == 0
    assert small.read_text() == "small"
    assert audit.stat().st_size == 5000  # JSONL audit trail is not rotated


def test_shifts_copies_up_to_keep(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    big = logs / "live-points.log"
    big.write_text("new")
    for index in range(1, 4):
        (logs / f"live-points.log.{index}").write_text(f"old{index}")

    result = _run(logs, "--max-bytes", "1", "--keep", "3")

    assert result.returncode == 0, result.stderr
    assert (logs / "live-points.log.1").read_text() == "new"
    assert (logs / "live-points.log.2").read_text() == "old1"
    assert (logs / "live-points.log.3").read_text() == "old2"
    assert not (logs / "live-points.log.4").exists()


def test_dry_run_reports_without_changing(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    big = logs / "web.log"
    big.write_text("x" * 500)

    result = _run(logs, "--max-bytes", "100", "--dry-run")

    assert result.returncode == 0
    assert "web.log" in result.stdout
    assert big.stat().st_size == 500
    assert not (logs / "web.log.1").exists()
