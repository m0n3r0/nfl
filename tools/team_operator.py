#!/usr/bin/env python3
"""In-season FD nation team operator: check -> monitor -> advise -> adjust -> report.

Run manually or via cron. Read-only by default: prints one JSON report and
appends one durable audit line to logs/team-operator.jsonl. --apply submits
the recommended lineup moves through the verified operator (lineup only;
waiver claims always remain a human decision -- the report just ranks targets).
Players pinned in the web UI (/team, stored in data/pins.json) are never
moved, starter or bench; a corrupt pin file aborts the run (pins_error).
An flock prevents overlapping cron/manual runs.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for entry in (str(ROOT), str(ROOT / "tools")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from src import corpus as corpus_mod, ingest, jev, pins as pins_mod, projections, schedule as sched  # noqa: E402
from src.config import league_preset  # noqa: E402
from yahoo.browser import BrowserError  # noqa: E402
from yahoo.cdp import CdpClient, CdpError  # noqa: E402
from yahoo.league import LeagueWafBlocked, matchup, my_roster  # noqa: E402
from yahoo.lineup import LineupError, YahooLineupOperator  # noqa: E402
from yahoo.recommend import apply_schedule_locks, monitor_report, propose_lineup  # noqa: E402
from yahoo.team import BASE, TEAM_PATH, YahooTeamReader, find_team_target  # noqa: E402
from yahoo.wire import WireScanBlocked, rank_targets, scan_available  # noqa: E402

import league_report  # noqa: E402  # tools/league_report.py
import preflight as preflight_mod  # noqa: E402  # tools/preflight.py

AUDIT_LOG = ROOT / "logs" / "team-operator.jsonl"
LOCK_PATH = ROOT / "logs" / "team-operator.lock"


def _audit(record: dict) -> None:
    AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(AUDIT_LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def sync_roster_after_move(report: dict, team: str, rows: list,
                           path: Path | None = None) -> bool:
    """Persist the post-move roster into the live league report.

    Returns False and records roster_sync_error when the report cannot be
    updated (missing/corrupt file or no `rosters` map). Reporting ok here
    would hide that the web/poller keep showing the pre-move roster.
    """
    path = path or (ROOT / "logs" / "league-report.json")
    try:
        if league_report.update_roster(path, team, rows):
            report["roster_synced"] = True
            return True
        report["roster_sync_error"] = "league-report.json has no rosters map"
        print("warning: roster sync skipped (no rosters map)", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        report["roster_sync_error"] = str(exc)
        print(f"warning: roster sync failed: {exc}", file=sys.stderr)
    return False


def run(args) -> dict:
    report: dict = {"time": datetime.now(timezone.utc).isoformat()}
    try:
        health = preflight_mod.preflight(endpoint=args.endpoint)
    except (BrowserError, CdpError) as exc:
        report.update({"status": "preflight_failed", "error": str(exc)})
        return report
    report["preflight"] = health
    if health.get("waf_blocked"):
        report["status"] = "waf_blocked"
        return report
    if not (health.get("cdp") and health.get("team_tab") and health.get("auth")):
        report["status"] = "preflight_failed"
        return report

    # Manual pins (web UI /team -> data/pins.json). Fail-closed: a corrupt
    # pin file aborts the run before any Yahoo navigation, so --apply can
    # never trample a manually set lineup it cannot verify.
    try:
        pinned = pins_mod.pinned_ids()
    except pins_mod.PinsError as exc:
        report.update({"status": "pins_error", "error": str(exc)})
        return report

    if args.refresh_data:
        try:
            ingest.collect_corpus(refresh=True)
        except ingest.CorpusError as exc:
            report.update({"status": "corpus_error", "error": str(exc)})
            return report

    target = find_team_target(args.endpoint)
    with CdpClient(target, args.endpoint, timeout=25) as client:
        snapshot = YahooTeamReader(client).snapshot()
        if args.apply and args.week is not None and args.week != snapshot.week:
            report.update({"status": "week_mismatch", "yahoo_week": snapshot.week,
                           "requested_week": args.week})
            return report
        corp = corpus_mod.build(preset=league_preset())
        week = args.week if args.week is not None else snapshot.week
        proj = projections.project_for_week(corp, week)
        snapshot, lock_warnings = apply_schedule_locks(
            snapshot, sched.locked_teams(corp["schedule_2026"], week))
        proposal = propose_lineup(snapshot, proj, week, pinned=pinned)

        report.update({
            "week": week,
            "record": snapshot.record,
            "waiver_priority": snapshot.waiver_priority,
            "pinned": sorted(pinned),
            "lock_warnings": list(lock_warnings),
            "monitor": monitor_report(snapshot, proj, week),
            "proposal": proposal.as_dict(),
        })
        blocked = False
        try:
            report["matchup"] = matchup(client).as_dict()
        except LeagueWafBlocked:
            blocked = True
        except Exception as exc:  # decorative context; never abort the run
            report["matchup_error"] = str(exc)
        finally:
            # After a WAF block even one navigation can extend the throttle;
            # the tab is restored by the next green run instead.
            if not blocked:
                try:  # best-effort restore; never mask an earlier failure
                    client.navigate(f"{BASE}{TEAM_PATH}",
                                    lambda url: url.rstrip("/").endswith(TEAM_PATH), 25)
                except CdpError as exc:
                    print(f"warning: tab restore failed: {exc}", file=sys.stderr)
        if blocked:
            report["status"] = "waf_blocked"  # abort: never continue into a block
            return report

        if args.waiver_scan:
            scan_blocked = False
            try:
                available = scan_available(client, week)
                targets, skipped = rank_targets(available, proj)
                report["wire"] = {"scanned": len(available), "skipped": skipped,
                                  "targets": targets[: args.top]}
            except WireScanBlocked as exc:
                scan_blocked = True
                report["wire_error"] = str(exc)
            finally:
                if not scan_blocked:  # see above: no requests into a WAF block
                    try:  # best-effort restore; never mask an earlier failure
                        client.navigate(f"{BASE}{TEAM_PATH}",
                                        lambda url: url.rstrip("/").endswith(TEAM_PATH), 25)
                    except CdpError as exc:
                        print(f"warning: tab restore failed: {exc}", file=sys.stderr)
            if scan_blocked:
                report["status"] = "waf_blocked"  # distinct from a crash
                return report

        if args.jev:
            # Advisory layer: never changes status, never blocks --apply.
            try:
                proj_by_yid = {p["yahoo_id"]: p["proj_week"]
                               for p in report["proposal"]["plan"]}
                with jev.connect() as jev_client:
                    injured = [
                        {"name": p.name, "position": p.position, "team": p.team,
                         "slot": p.slot, "injury_status": p.injury_status,
                         "proj_week": proj_by_yid.get(p.yahoo_id)}
                        for p in snapshot.roster if p.injury_status
                    ]
                    if injured:
                        failures = jev.review_injured_players(injured, week,
                                                              client=jev_client)
                        report["jev_injuries"] = injured
                        if failures:
                            report["jev_injury_failures"] = len(failures)
                    if "wire" in report:
                        failures = jev.review_waiver_targets(
                            report["wire"]["targets"][: args.jev], week,
                            client=jev_client)
                        if failures:
                            report["jev_wire_failures"] = len(failures)
            except jev.JevError as exc:
                report["jev_error"] = str(exc)

        roster_sync_failed = False
        if args.apply and proposal.moves:
            try:
                receipt = YahooLineupOperator(client).apply(proposal.moves)
                report["applied"] = receipt.as_dict()
                # Persist the new slots immediately: re-read our roster and
                # patch logs/league-report.json so the live poller/web do not
                # keep using the pre-move roster until the next full run.
                try:
                    client.navigate(
                        f"{BASE}{TEAM_PATH}",
                        lambda url: url.rstrip("/").endswith(TEAM_PATH), 25)
                    time.sleep(2)
                    fresh = list(my_roster(client))
                    roster_sync_failed = not sync_roster_after_move(
                        report, snapshot.team_name, fresh)
                except Exception as exc:  # noqa: BLE001
                    # The lineup is applied; a late roster sync must not
                    # roll the run back. The next full --all-rosters run
                    # (and the nightly one) recovers the report.
                    roster_sync_failed = True
                    report["roster_sync_error"] = str(exc)
                    print(f"warning: roster sync failed: {exc}",
                          file=sys.stderr)
            except LineupError as exc:
                report["status"] = "lineup_halted"
                report["error"] = str(exc)
                return report

    report["status"] = "roster_sync_failed" if roster_sync_failed else "ok"
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--week", type=int, default=None)
    parser.add_argument("--apply", action="store_true",
                        help="submit recommended lineup moves (default: report only)")
    parser.add_argument("--waiver-scan", action="store_true",
                        help="also scan and rank the wire (slow, ~1 min)")
    parser.add_argument("--top", type=int, default=10)
    parser.add_argument("--jev", type=int, default=0, metavar="N",
                        help="advisory Jev review: injury triage for tagged roster "
                             "players plus the top N wire targets (never blocks --apply)")
    parser.add_argument("--refresh-data", action="store_true",
                        help="re-download nflverse data first")
    parser.add_argument("--endpoint", default="http://127.0.0.1:9222")
    args = parser.parse_args()

    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK_PATH, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            report = {"time": datetime.now(timezone.utc).isoformat(),
                      "status": "already_running"}
            _audit(report)
            print(json.dumps(report))
            return 3
        try:
            report = run(args)
        except Exception as exc:  # a crashed run still leaves an audit trace
            report = {"time": datetime.now(timezone.utc).isoformat(),
                      "status": "error", "error": str(exc)}

    _audit(report)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report.get("status") == "ok" else 2


if __name__ == "__main__":
    raise SystemExit(main())
