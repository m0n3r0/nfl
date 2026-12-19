# Ops scheduling: cron vs launchd

Two schedulers write the same artifacts. This is the authoritative split —
when adding a job, pick exactly one row and do not register it in the other.

## Authoritative scheduler per job

| Job | Scheduler | Cadence | Writes | Overlap handling |
| --- | --- | --- | --- | --- |
| `tools/team_operator.py` (check/advise) | cron (`tools/crontab.template`) | 08:20, 20:24 daily | audit line `logs/team-operator.jsonl` | `flock` on `logs/.team-operator.lock` (exit 3 if already running) |
| `tools/team_operator.py --apply` | cron | Sun 23:47, Mon 01:23 | same + Yahoo lineup edits | same flock; `--apply` never retries a POST |
| `tools/team_operator.py --waiver-scan --refresh-data --jev 5` | cron | Wed 20:11 | audit line + optional JEV notes | same flock; WAF block is a distinct status, not a crash |
| `tools/league_report.py --all-rosters` | cron | 21:19 daily; Tue/Fri and Mon 02:05, 05:35 windows | `logs/league-report.json` + `.jsonl` | atomic replace; light runs merge to keep rosters |
| `tools/roster_refresh.py` | launchd (`com.fdnation.league-roster`) | every 30 min | patches `rosters` in `league-report.json` | best-effort patch; a concurrent full report wins and the next full run corrects any gap. Not a substitute for `--all-rosters`. |
| `tools/predictions_report.py --refresh` | launchd (`com.fdnation.predreport`) | 06:12 daily, Wed 21:05 | `data/web/*.json` | `report_lock` serializes publish; never writes the league report |
| `tools/live_points.py --loop` | launchd (`com.fdnation.livepoints`) | continuous (2s poll) | `logs/live-points.json` (tmp+rename) | single loop; the Rust `/ws` watcher only reads |
| `tools/prediction_live.py --loop` | launchd (`com.fdnation.predlive`) | continuous | `data/web/prediction-status.json` + queue file | single loop |
| `tools/preflight.py` (browser keepalive/heal) | launchd (`com.fdnation.browser`) | at load + catch-up | launches browser, restores profile | read-only wrt Yahoo state |
| `rust/target/release/nfl-webd` | launchd (`com.fdnation.web`) | at load | none (reads artifacts) | serves `127.0.0.1:5000` |
| `tools/rotate_logs.py` | launchd (`com.fdnation.logrotate`) 04:05 + every cron run | daily / per job | rotates `logs/*.log` | size-capped, keeps 3 copies; JSONL untouched |

Rules:

1. **One owner per job.** If a job appears in both `tools/crontab.template`
   and a `tools/launchd/*.plist.template`, one of them is wrong — remove it
   from the less authoritative one (cron for batch league ops, launchd for
   long-running loops and launch-only agents).
2. **Long-running loops are launchd-only.** cron entries are per-invocation;
   a loop under cron would respawn on every tick.
3. **Batch league ops are cron-only.** launchd would add a second scheduler
   with different failure semantics (launchd restarts, cron logs).
4. **Overlapping writes are safe only if atomic.** Every artifact write is
   `mkstemp` + `os.replace` (or an in-place truncate for logs held open by a
   long-running process). A reader never sees a partial file.
5. **Overlapping *runs* need a lock.** `team_operator` uses `flock`;
   `predictions_report` uses `report_lock`. A missing lock is a bug, not a
   scheduling preference.
6. **Exit codes are contracts.** `team_operator` returns 2 for any non-`ok`
   status (including `roster_sync_failed`), 3 for a lock contention, and 2 for
   WAF-blocked runs are distinguished inside the report/status — cron only
   logs, so the audit line is what alerts.

## Log rotation

`logs/*.log` (team-operator, league-report, live-points, web,
predictions-report, profile-backup, preflight, logrotate) are capped by
`tools/rotate_logs.py`:

- invoked by every `tools/cron.sh` run before the job appends, and by the
  daily `com.fdnation.logrotate` launchd agent (04:05);
- rotates when a log reaches 5 MiB (configurable), keeping 3 copies, and
  truncates in place so processes holding the fd keep writing;
- leaves `*.jsonl` audit logs alone — the web layer reads them as a series
  and the history is the audit trail.

Rotate manually:

```sh
.venv/bin/python tools/rotate_logs.py --dry-run               # show what would rotate
.venv/bin/python tools/rotate_logs.py --max-bytes 1000000 --keep 5
```

## Install / verify

```sh
# launchd agents (renders @REPO_ROOT@ and loads with launchctl)
.venv/bin/python tools/install_launchd.py --agent logrotate
.venv/bin/python tools/install_launchd.py --agent web

# cron block: paste the BEGIN/END block from tools/crontab.template into crontab -e
crontab -l | grep -A2 'FD NATION NFL'
```

Both schedulers must be enabled exactly once; `launchctl list | grep fdnation`
and `crontab -l` are the two authoritative lists.
