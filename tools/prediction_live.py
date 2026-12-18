"""Shared NFL forecast worker. Web visitors can only queue one fixed marker.

Run with --loop under launchd or --once for a manual check. Poll a fresh
local ESPN feed when possible, never expose the fantasy payload. Final
scores drive the bracket immediately; play/player updates follow separately.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import requests

# The launchd entry point is a script inside tools/, not a package install.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import features, ingest, strength
from src.config import SCHEDULE_SEASON
from tools import live_points
from tools import predictions_report as report

REQUEST = ".forecast-request"
STATUS = "prediction-status.json"
LIVE_SECONDS = 60
VISIT_COOLDOWN = 30
IDLE_SECONDS = 900
TEAM_CODES = {"LAR": "LA", "WSH": "WAS"}


def _time(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds")


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def local_board(now: float) -> tuple[list[dict], str] | None:
    feed = _read(live_points.ARTIFACT)
    try:
        captured = datetime.fromisoformat(feed["captured_at"])
        if not 0 <= now - captured.timestamp() < 45:
            return None
        events = list(feed["games"].values())
        required = {"id", "state", "teams", "confirmed_final"}
        if events and all(isinstance(e, dict) and required.issubset(e) for e in events):
            return events, captured.isoformat()
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    return None


def scoreboard() -> tuple[list[dict], str]:
    # The fantasy poller sleeps for up to 15 minutes between windows. A new
    # visitor should not have to wait for it or cause another boxscore sweep.
    cached = local_board(time.time())
    if cached:
        return cached
    response = requests.get(f"{live_points.ESPN}/scoreboard", timeout=(4, 8))
    response.raise_for_status()
    events = [live_points.event_meta(e) for e in response.json()["events"]]
    return events, _time(time.time())


def reconcile_scores(events: list[dict]) -> tuple[list[dict], bool]:
    """Join by verified event ID AND season, stage, home and away teams.

    Keep unresolved finals across scoreboard rollover and process restarts.
    Clock changes and ESPN's in-game probabilities are display-only. Never
    grade a pregame prediction until both scores are final.
    """
    schedule = ingest.load_schedule(season=SCHEDULE_SEASON)
    by_id = {str(int(g["espn"])): g for g in schedule.dropna(subset=["espn"]).to_dict("records")}
    unfinished = set(schedule.loc[schedule.home_score.isna() & schedule.away_score.isna(), "game_id"])
    old = ingest.pending_finals()
    pending = {k: v for k, v in old.items() if k in unfinished}
    live = []
    for event in events:
        game = by_id.get(str(event.get("id")))
        if not game or game["game_id"] not in unfinished or event.get("season") != SCHEDULE_SEASON:
            continue
        if event.get("season_type") != (2 if game["game_type"] == "REG" else 3):
            continue
        teams = {TEAM_CODES.get(t, t): info for t, info in event.get("teams", {}).items()}
        ht, at = game["home_team"], game["away_team"]
        if (set(teams) != {ht, at} or teams[ht].get("home") is not True
                or teams[at].get("home") is not False):
            continue
        scores = [str(teams[t].get("score")) for t in (ht, at)]
        if not all(v.isdecimal() and len(v) <= 3 for v in scores):
            continue
        hs, aws = map(int, scores)
        row = {"home_team": ht, "away_team": at, "home_score": hs, "away_score": aws}
        gid = game["game_id"]
        if event.get("state") == "post" and event.get("confirmed_final") is True:
            if game["game_type"] == "REG" or hs != aws:
                pending[gid] = row
        elif event.get("state") == "in":
            # A review can put a game back on the field.
            pending.pop(gid, None)
            prob = event.get("espn_home_prob")
            if not isinstance(prob, (int, float)) or isinstance(prob, bool) or not 0 <= prob <= 1:
                prob = None
            live.append({**row, "game_id": gid, "detail": str(event.get("detail") or "In progress")[:48],
                         "espn_home_prob": prob})
    if pending != old:
        report.write_json(ingest.finals_path(), pending)
    return live, pending != old


def _validate(path: Path, source: str, previous: Path) -> None:
    """A 200 response need not be a complete, current CSV. Reject regressions."""
    cols = {
        "schedule": {"espn", "game_type", "home_team", "away_team", "home_score", "away_score", "spread_line"},
        "plays": {"play_type", *features.OFFENSE_COLS},
        "players": {"position", *strength.QB_COLS},
    }[source] | {"game_id", "season", "week"}
    if not cols.issubset(pd.read_csv(path, nrows=0).columns):
        raise ValueError("missing required columns")

    def game_ids(file):
        keys = ["season", "game_id"]
        if source == "schedule":
            keys.extend(["game_type", "home_score", "away_score"])
        df = pd.read_csv(file, usecols=keys, low_memory=False)
        if source == "schedule":
            season = df.loc[df.season == SCHEDULE_SEASON]
            if season.game_id.isna().any() or season.game_id.duplicated().any():
                raise ValueError("invalid game identifiers")
            played = set(df.dropna(subset=["home_score", "away_score"]).game_id)
            return played, int((season.game_type == "REG").sum())
        return set(df.game_id), int((df.season == SCHEDULE_SEASON).sum())

    new, current_size = game_ids(path)
    if not current_size:
        raise ValueError("no current-season games")
    if previous.exists():
        old, prior_size = game_ids(previous)
        if not old.issubset(new) or (source == "schedule" and current_size < prior_size):
            raise ValueError("release dropped previously published games")


def revalidate(source: str, url: str, dest: Path, previous: dict) -> tuple[dict, bool]:
    """Conditional GET and digest verification. 304 or byte-identical -> no writes to CSV."""
    local = report.digest(dest)
    headers = {}
    if local != "missing" and local == previous.get("digest"):
        if previous.get("etag"):
            headers["If-None-Match"] = previous["etag"]
        elif previous.get("modified"):
            headers["If-Modified-Since"] = previous["modified"]
    part = dest.with_name(f".{dest.name}.live.{os.getpid()}")
    with requests.get(url, headers=headers, stream=True, timeout=(5, 15)) as response:
        if response.status_code == 304 and headers:
            return previous, False
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("unexpected release response")
        try:
            with part.open("wb") as fh:
                for chunk in response.iter_content(1 << 17):
                    fh.write(chunk)
            size = response.headers.get("Content-Length")
            if size and not response.headers.get("Content-Encoding") and part.stat().st_size != int(size):
                raise ValueError("incomplete release download")
            new = report.digest(part)
            if local != new:
                _validate(part, source, dest)
                part.replace(dest)
            return {"digest": new, "etag": response.headers.get("ETag"),
                    "modified": response.headers.get("Last-Modified")}, local != new
        finally:
            part.unlink(missing_ok=True)


def releases(out: Path) -> tuple[list[str], list[str]]:
    validators = out / ".forecast-validators.json"
    saved = _read(validators)
    pbp = f"play_by_play_{SCHEDULE_SEASON}.csv"
    feeds = {
        "schedule": (ingest._url("games"), ingest._dest_path("games")),
        "plays": (f"{ingest._RELEASE_BASE}/pbp/{pbp}", ingest.RAW_DIR / pbp),
        "players": (ingest._url("player_week_stats", SCHEDULE_SEASON),
                    ingest._dest_path("player_week_stats", SCHEDULE_SEASON)),
    }
    changed, failed = [], []
    with ThreadPoolExecutor(max_workers=len(feeds)) as pool:
        jobs = {key: pool.submit(revalidate, key, url, dest, saved.get(key, {}))
                for key, (url, dest) in feeds.items()}
        for key, job in jobs.items():
            try:
                saved[key], replaced = job.result()
                if replaced:
                    changed.append(key)
            except (OSError, requests.RequestException, ValueError) as exc:
                # No upstream URLs, signed redirects or exceptions in the public status.
                print(f"{key} refresh failed: {type(exc).__name__}", file=sys.stderr, flush=True)
                failed.append(key)
    report.write_json(validators, saved)
    return changed, failed


def check(out: Path = report.WEB_DIR, trigger: str = "manual") -> dict:
    """Check all feeds once. Publish scores and finals independently of slow releases."""
    with report.report_lock(out):
        (out / REQUEST).unlink(missing_ok=True)
        path = out / STATUS
        status = _read(path)
        started = time.time()
        status.update(phase="checking", trigger=trigger, started_at=_time(started),
                      changes=[], failed=[], rebuilt=False)
        report.write_json(path, status)
        events = []
        try:
            try:
                events, captured = scoreboard()
                live, new_final = reconcile_scores(events)
                status.update(live=live, scoreboard_at=captured)
                if new_final:
                    status["changes"].append("finals")
                    status["phase"] = "updating"
                report.write_json(path, status)
            except (OSError, requests.RequestException, KeyError, TypeError, ValueError) as exc:
                print(f"scoreboard refresh failed: {type(exc).__name__}", file=sys.stderr, flush=True)
                status["failed"].append("scoreboard")
                new_final = False
            if new_final:
                # Do not wait for the large play-by-play file to publish/download.
                status["rebuilt"] = report.publish_forecast(out)
                status["phase"] = "checking"
                report.write_json(path, status)
            changed, failed = releases(out)
            status["changes"].extend(changed)
            status["failed"].extend(failed)
            if "schedule" in changed:
                status["live"], _ = reconcile_scores(events)
            # Also detect local corrections from other scheduled jobs, missing
            # artifacts and unfinished rebuilds, even when all feeds return 304.
            forecast = _read(out / "predictions.json")
            if (forecast.get("input_keys") != report.forecast_keys() or not forecast.get("big_game")
                    or not forecast.get("predictions")):
                status["phase"] = "updating"
                report.write_json(path, status)
                status["rebuilt"] |= report.publish_forecast(out)
                forecast = _read(out / "predictions.json")
            status["forecast_at"] = forecast["generated_at"]
            status["provisional_finals"] = forecast["season_summary"].get("provisional_finals", 0)
        except Exception as exc:  # noqa: BLE001 - keep the last good forecast, retry next cycle
            import traceback
            traceback.print_exception(exc)
            status["failed"].append("forecast")
        end = time.time()
        if not status["failed"]:
            status["last_success_at"] = _time(end)
        # Detect an upcoming kickoff even if the separate points agent is down.
        delay = min(IDLE_SECONDS, live_points._next_window(events))
        if (any(e.get("state") == "in" for e in events) or status.get("live")
                or status.get("provisional_finals") or status["failed"]):
            delay = min(delay, LIVE_SECONDS)
        next_at = max(end + 2, started + delay)
        status.update(phase="delayed" if status["failed"] else "ready", checked_at=_time(end),
                      next_check_at=_time(next_at))
        report.write_json(path, status)
        print(f"{status['checked_at']} {trigger} {status['phase']} live={len(status.get('live', []))} "
              f"changed={status['changes']} rebuilt={status['rebuilt']} next={status['next_check_at']}", flush=True)
        return status


def transitions(events: list[dict]) -> tuple:
    """Only wake between minute ticks for kickoff, a final or score correction."""
    return tuple(sorted((str(e["id"]), e["state"],
                         tuple(sorted((k, v.get("score")) for k, v in e["teams"].items()))
                         if e.get("confirmed_final") else ())
                        for e in events if e.get("state") == "in" or e.get("confirmed_final")))


def loop(out: Path = report.WEB_DIR) -> None:
    marker = out / REQUEST
    due = last = 0.0
    last_stamp, previous = None, None
    while True:
        reason = None
        now = time.time()
        try:
            stamp = live_points.ARTIFACT.stat().st_mtime_ns
        except FileNotFoundError:
            stamp = None
        if stamp != last_stamp:
            last_stamp = stamp
            board = local_board(now)
            if board:
                state = transitions(board[0])
                if state != previous and (state or previous):
                    reason = "game"
                previous = state
        if marker.exists():
            # One marker across *all* clients; a warm check satisfies a burst.
            marker.unlink(missing_ok=True)
            if now - last >= VISIT_COOLDOWN:
                reason = reason or "visit"
        if reason or now >= due:
            result = check(out, reason or ("timer" if last else "startup"))
            last = time.time()
            due = datetime.fromisoformat(result["next_check_at"]).timestamp()
        time.sleep(1)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--loop", action="store_true")
    args = parser.parse_args()
    if args.loop:
        loop()
        return 0
    return int(bool(check()["failed"]))


if __name__ == "__main__":
    raise SystemExit(main())
