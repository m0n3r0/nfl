#!/bin/sh
# Thin launcher for the existing cron tools: repo cwd, virtualenv, append-only logs.
set -eu

case "${1-}" in
    team_operator.py) log=team-operator ;;
    league_report.py) log=league-report ;;
    profile_backup.py) log=profile-backup ;;
    *)
        printf 'Usage: %s {team_operator.py|league_report.py|profile_backup.py} [args...]\n' "$0" >&2
        exit 2
        ;;
esac
script=$1
shift

ROOT=$(CDPATH= cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"
mkdir -p logs
# Cap log growth before the job appends (also runs for manual cron.sh uses).
"$ROOT/.venv/bin/python" "$ROOT/tools/rotate_logs.py" >/dev/null 2>&1 || true
exec "$ROOT/.venv/bin/python" "$ROOT/tools/$script" "$@" >> "logs/$log-cron.log" 2>&1
