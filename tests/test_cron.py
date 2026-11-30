"""Exercise the thin cron launcher without touching Yahoo or the user's crontab."""

import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LEAGUE_OUTPUT = ("--out", "logs/league-report.json", "--audit", "logs/league-report.jsonl")
FULL_ROSTER_ARGS = ("--all-rosters", "--roster-delay", "10", *LEAGUE_OUTPUT)


def test_template_preserves_all_original_schedules_and_arguments():
    entries = []
    for line in (ROOT / "tools/crontab.template").read_text().splitlines():
        if not line or not line[0].isdigit():
            continue
        minute, hour, day, month, weekdays, command = line.split(None, 5)
        argv = shlex.split(command)
        assert argv[:2] == ["/bin/sh", "$NFL_CRON"]
        entries.append((minute, hour, day, month, weekdays, tuple(argv[2:])))

    # Only combine the identical Tue/Fri refresh entries; do not broaden their
    # hours to Monday's window or change the lineup/waiver flags.
    assert len(entries) == 8
    expanded = {
        (" ".join((minute, hour, day, month, weekday)), argv)
        for minute, hour, day, month, weekdays, argv in entries
        for weekday in weekdays.split(",")
    }
    assert expanded == {
        ("24 8,20 * * *", ("team_operator.py",)),
        ("47 23 * * 0", ("team_operator.py", "--apply")),
        ("23 1 * * 1", ("team_operator.py", "--apply")),
        ("11 20 * * 3", ("team_operator.py", "--waiver-scan", "--refresh-data", "--jev", "5")),
        ("19 21 * * *", ("league_report.py", "--all-rosters", *LEAGUE_OUTPUT)),
        ("5,35 8-13 * * 5", ("league_report.py", *FULL_ROSTER_ARGS)),
        ("5,35 2-13 * * 1", ("league_report.py", *FULL_ROSTER_ARGS)),
        ("5,35 8-13 * * 2", ("league_report.py", *FULL_ROSTER_ARGS)),
        ("37 9 * * 0", ("profile_backup.py",)),
    }


@pytest.fixture
def cron_repo(tmp_path):
    root = tmp_path / "repo with spaces"
    (root / "tools").mkdir(parents=True)
    (root / ".venv/bin").mkdir(parents=True)
    (root / ".venv/bin/python").symlink_to(sys.executable)
    shutil.copyfile(ROOT / "tools/cron.sh", root / "tools/cron.sh")
    stub = (
        "import json, os, sys\n"
        "print(json.dumps({'cwd': os.getcwd(), 'argv': sys.argv}))\n"
        "print('stderr marker', file=sys.stderr)\n"
        "sys.exit(int(os.environ.get('TEST_EXIT', '0')))\n"
    )
    for script in ("team_operator.py", "league_report.py", "profile_backup.py"):
        (root / "tools" / script).write_text(stub)
    return root


def run_launcher(root, *args, exit_code=0):
    # Cron-like minimal environment, unrelated cwd, repo path containing spaces.
    return subprocess.run(
        ["/bin/sh", str(root / "tools/cron.sh"), *args], cwd=root.parent,
        env={"PATH": "/usr/bin:/bin", "HOME": str(root.parent), "TEST_EXIT": str(exit_code)},
        capture_output=True, text=True, timeout=10,
    )


@pytest.mark.parametrize("script,args,log", [
    ("team_operator.py", (), "team-operator"),
    ("team_operator.py", ("--apply",), "team-operator"),
    ("team_operator.py", ("--waiver-scan", "--refresh-data", "--jev", "5"), "team-operator"),
    ("league_report.py", ("--all-rosters", *LEAGUE_OUTPUT), "league-report"),
    ("league_report.py", ("--light", *LEAGUE_OUTPUT), "league-report"),
    ("league_report.py", FULL_ROSTER_ARGS, "league-report"),
    ("profile_backup.py", (), "profile-backup"),
    ("league_report.py", ("--out", "logs/path with spaces.json"), "league-report"),
])
def test_launcher_preserves_arguments_cwd_and_log_destination(cron_repo, script, args, log):
    result = run_launcher(cron_repo, script, *args)

    assert result.returncode == 0, result.stderr
    assert result.stdout == result.stderr == ""
    output = (cron_repo / "logs" / f"{log}-cron.log").read_text()
    assert "stderr marker" in output
    record = next(json.loads(line) for line in output.splitlines() if line.startswith("{"))
    assert record == {"cwd": str(cron_repo), "argv": [str(cron_repo / "tools" / script), *args]}


def test_launcher_appends_and_preserves_failure_exit_code(cron_repo):
    assert run_launcher(cron_repo, "team_operator.py").returncode == 0
    path = cron_repo / "logs/team-operator-cron.log"
    before = path.read_text()

    result = run_launcher(cron_repo, "team_operator.py", exit_code=7)

    assert result.returncode == 7
    after = path.read_text()
    assert after.startswith(before)
    assert after.count("stderr marker") == 2


@pytest.mark.parametrize("args", [(), ("unknown.py",), ("../cli.py",)])
def test_launcher_rejects_missing_or_unapproved_script(cron_repo, args):
    result = run_launcher(cron_repo, *args)

    assert result.returncode == 2
    assert "Usage:" in result.stderr
    assert not (cron_repo / "logs").exists()
