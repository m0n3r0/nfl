#!/usr/bin/env python3
"""Publish prediction and analytics artifacts for nfl-webd.

The live worker calls publish_forecast on new data; the calendar job also
refreshes the expensive fantasy tables and backtests. Both writers share a
lock, input fingerprints and atomic publication. The web never trains.

Artifacts (data/web/, git-ignored):
  dashboard.json      top projections + honest model evaluation
  players.json        full projection board (nfl-webd filters q/pos)
  players/<pid>.json  per-player season history + projection
  predictions.json    2026 win probabilities (all computable weeks)
  ratings.json        as-of team ratings for every (season, week) combo
  strategy.json       per-team situation splits for every PBP season
  sos.json            2026 strength-of-schedule ranking
  modelcard.json      evaluation + time-series CV (/api/modelcard payload)

Refresh: the com.fdnation.predreport launchd agent (daily 06:12 JST and
Wed 21:05 after the waiver run's --refresh-data), or manually:

    python tools/predictions_report.py [--out DIR]

Fail-soft per section: one broken section never blocks the others; the
summary lists errors and the exit code is 1 when any section failed.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
import os
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

from src import analysis, corpus, features, ingest, model, playoffs, projections  # noqa: E402
from src.config import (  # noqa: E402
    PBP_SEASONS,
    SCHEDULE_SEASON,
    STATS_SEASON,
    league_preset,
)

# The two most recent seasons (including season to date) are the holdout: train on
# everything strictly earlier, testing on the latest data. PBP_SEASONS already
# carries the available seasons, so this never goes stale when a new season
# publishes (the old hardcoded (2022,2023)/(2024,2025) ignored 2026 entirely).
EVAL_TEST_SEASONS = tuple(PBP_SEASONS[-2:])
EVAL_TRAIN_SEASONS = tuple(PBP_SEASONS[:-2])
SIMULATIONS = 5000
WEB_DIR = ROOT / "data" / "web"


def records(df: pd.DataFrame) -> list:
    """DataFrame -> JSON-safe records (numpy scalars + NaN handled by pandas)."""
    text = df.to_json(orient="records")
    assert text is not None  # no destination file was supplied
    return json.loads(text)


def _jsonable(obj):
    """Best-effort numpy-scalar coercion for plain dict payloads."""
    return json.loads(json.dumps(obj, default=lambda o: o.item() if hasattr(o, "item") else str(o)))


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, separators=(",", ":"), allow_nan=False) + "\n")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def report_lock(out: Path):
    """Serialize raw-data refresh, scoring and publication across launchd jobs."""
    out.mkdir(parents=True, exist_ok=True)
    with (out / ".forecast.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@lru_cache(maxsize=48)
def _digest(path: Path, mtime_ns: int, inode: int, size: int) -> str:
    # The live loop stats files, not hundreds of MB of CSV, on a cache hit.
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def digest(path: Path) -> str:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return "missing"
    return _digest(path, stat.st_mtime_ns, stat.st_ino, stat.st_size)


def forecast_keys() -> dict:
    """Content, never download time, determines whether the model must run."""
    files = ["games.csv", *(f"{stem}_{year}.csv" for year in PBP_SEASONS
                            for stem in ("play_by_play", "player_week_stats"))]
    inputs = [model.MODEL_VERSION, SCHEDULE_SEASON, SIMULATIONS,
              *(digest(ingest.RAW_DIR / f) for f in files)]
    return {"base": hashlib.sha256(json.dumps(inputs).encode()).hexdigest(),
            "finals": digest(ingest.finals_path())}


def seasons_all() -> list:
    return sorted(set(list(PBP_SEASONS) + [STATS_SEASON]))


def forecast_coverage() -> dict:
    """Count matching final-game IDs, not just the highest week in each feed."""
    games = ingest.forecast_games(season=SCHEDULE_SEASON)
    ids = set(games.dropna(subset=["home_score", "away_score"]).game_id)
    plays = pd.read_csv(ingest.download_asset("pbp", f"play_by_play_{SCHEDULE_SEASON}.csv"),
                        usecols=["game_id", "play_type", "epa"])
    pbp_ids = set(plays.loc[plays.play_type.isin(["pass", "run"]) & plays.epa.notna(), "game_id"])
    weekly = ingest.load("player_week_stats", stats_season=SCHEDULE_SEASON)
    weekly = weekly[weekly.game_id.isin(ids)]
    qbs = weekly[(weekly.position == "QB") & (weekly.attempts + weekly.sacks_suffered > 0)]
    return {"finals": len(ids), "pbp_games": len(pbp_ids & ids),
            "player_games": int(weekly.game_id.nunique()), "players": int(weekly.player_id.nunique()),
            "qb_games": int(qbs.game_id.nunique()), "qbs": int(qbs.player_id.nunique()),
            "complete": ids <= pbp_ids and ids <= set(qbs.game_id)}


def upset_candidates(predictions: list[dict]) -> list[dict]:
    """Compare independent picks only with real, normalized two-sided quotes."""
    rows: list[dict] = []
    for game in predictions:
        market, independent = game.get("market_prob"), game.get("no_spread_prob")
        if game.get("played") or market in (None, 0.5) or independent is None:
            continue
        home_fav = market > 0.5
        dog_market = 1 - market if home_fav else market
        dog_model = 1 - independent if home_fav else independent
        gap = round((dog_model - dog_market) * 100, 1)
        if gap < 5 and dog_model < 0.5:
            continue
        rows.append({"week": game["week"], "gameday": game.get("gameday"),
                     "away_team": game["away_team"], "home_team": game["home_team"],
                     "favorite": game["home_team"] if home_fav else game["away_team"],
                     "underdog": game["away_team"] if home_fav else game["home_team"],
                     "spread": game.get("spread"), "dog_mkt_pct": round(dog_market * 100, 1),
                     "dog_epa_pct": round(dog_model * 100, 1), "edge_pct": gap,
                     "reason": "Independent favorite" if dog_model > 0.5 else "Closer than the market"})
    return sorted(rows, key=lambda r: (-r["edge_pct"], r["week"]))[:8]


def add_bracket_replays(cv: dict) -> None:
    """Separate choosing the champion before the playoffs from predicting a
    known Super Bowl pairing. Only look up the actual winner *after* replay.
    """
    for final in cv.get("postseason", {}).get("super_bowls", []):
        replay = playoffs.predict_big_game(season=final["season"], as_of_week=18,
                                           n_sims=SIMULATIONS, seed=42)
        favorite = replay["predicted_winner"]
        winner = next(t for t in replay["teams"] if t["team"] == final["winner"])
        final["after_week_18"] = {"favorite": favorite["team"],
                                  "favorite_pct": favorite["win_big_game_pct"],
                                  "winner_pct": winner["win_big_game_pct"]}


def publish_forecast(out: Path, *, refresh_failed: bool = False) -> bool:
    """Change-gated publication. Call inside report_lock; leave the last good
    file untouched if scoring fails or a different writer replaces inputs.
    """
    path = out / "predictions.json"
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = {}
    keys = forecast_keys()
    if old.get("input_keys") == keys and old.get("big_game") and old.get("predictions"):
        return False
    # A new final needs a new score-filter state, not a new prior-season fit.
    scores_only = old.get("input_keys", {}).get("base") == keys["base"]
    bundle = model.forecast_bundle() if scores_only else model.train_and_persist()
    pred_rows = records(model.predict_2026(week=None))
    if not pred_rows:
        raise RuntimeError("no predictions; keeping last forecast")
    decided = [r for r in pred_rows if r.get("correct") is not None]
    correct_n = sum(1 for r in decided if r["correct"])
    independent = [r for r in decided if r.get("no_spread_correct") is not None]
    no_line_hits = sum(r["no_spread_correct"] for r in independent)
    lined = [r for r in decided if r.get("spread") not in (0, None)]
    summary = {
        "games_total": len(pred_rows),
        "games_played": sum(1 for r in pred_rows if r.get("played")),
        "games_decided": len(decided),
        "model_correct": correct_n,
        "model_accuracy": round(correct_n / len(decided), 4) if decided else None,
        "independent_correct": no_line_hits,
        "independent_accuracy": round(no_line_hits / len(independent), 4) if independent else None,
        "favorite_games": len(lined),
        "favorite_agreement": sum((g["pick"] == g["home_team"]) == (g["spread"] > 0) for g in lined),
        "next_week": min((r["week"] for r in pred_rows if not r.get("played")), default=None),
        "coverage": forecast_coverage(),
        "provisional_finals": sum(bool(g.get("provisional")) for g in pred_rows),
        "refresh_failed": refresh_failed,
    }

    def simulate(cutoff=None):
        return playoffs.predict_big_game(season=SCHEDULE_SEASON, n_sims=SIMULATIONS,
                                         seed=42, bundle=bundle, as_of_week=cutoff)

    big_game = simulate()
    latest = int(big_game.get("as_of_week", 0))
    # Score corrections can invalidate more than just the current week.
    first_changed = min((r["week"] for r in pred_rows + old.get("predictions", [])
                         if r.get("provisional")), default=latest) if scores_only else 0
    snapshots, timeline = {}, []
    for wk in range(latest + 1):
        cached = old.get("big_game_by_week", {}).get(str(wk)) if wk < first_changed else None
        if wk == latest:
            snap = big_game
        else:
            snap = cached or simulate(wk)
        if wk and not cached:
            playoffs.attach_preseason_comparison(snap, snapshots["0"])
        snapshots[str(wk)] = snap
        pw = snap["predicted_winner"]
        pm = snap.get("projected_matchup") or {}
        timeline.append({
            "as_of_week": wk, "label": "Pre" if wk == 0 else f"W{wk}",
            "favorite": pw["team"], "favorite_name": pw["name"], "win_pct": pw["win_big_game_pct"],
            "afc_team": pm.get("afc_team"), "nfc_team": pm.get("nfc_team"),
            "matchup_pct": pm.get("matchup_pct"),
        })
    if forecast_keys() != keys:
        raise RuntimeError("forecast inputs changed during scoring; retry required")
    now = datetime.now(timezone.utc).isoformat()
    for snap in snapshots.values():
        snap.setdefault("generated_at", now)
    big_game["provisional_finals"] = summary["provisional_finals"]
    write_json(path, {
        "generated_at": now, "input_keys": keys, "season": SCHEDULE_SEASON,
        "weeks": sorted(set(range(1, 19)) | {r["week"] for r in pred_rows}),
        "season_summary": summary, "big_game": _jsonable(big_game),
        "big_game_by_week": _jsonable(snapshots), "big_game_timeline": _jsonable(timeline),
        "upset_watch": upset_candidates(pred_rows), "predictions": pred_rows,
    })
    return True


def build_all(out: Path = WEB_DIR, refresh: bool = False) -> dict:
    with report_lock(Path(out)):
        return _build_all(Path(out), refresh)


def _build_all(out: Path, refresh: bool) -> dict:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).isoformat()
    summary: dict = {"generated_at": now, "sections": [], "errors": {}}

    if refresh:
        # The QB history is a distinct feed; don't wait for the fantasy job.
        try:
            ingest.download("games", refresh=True)
            ingest.download_asset("pbp", f"play_by_play_{SCHEDULE_SEASON}.csv", refresh=True)
            ingest.download("player_week_stats", stats_season=SCHEDULE_SEASON, refresh=True)
        except Exception as exc:  # noqa: BLE001 - serve cached data with an explicit refresh warning
            summary["errors"]["refresh"] = f"{type(exc).__name__}: {exc}"
            print(f"FAIL  refresh: {exc}", file=sys.stderr, flush=True)

    def section(name: str, fn):
        try:
            fn()
            summary["sections"].append(name)
            print(f"  ok  {name}", flush=True)
        except Exception as exc:  # noqa: BLE001 - isolate failures at each artifact boundary
            summary["errors"][name] = f"{type(exc).__name__}: {exc}"
            print(f"FAIL  {name}: {exc}", file=sys.stderr, flush=True)

    # Shared inputs, computed ONCE (this is the ~3s the Flask routes paid
    # per request).
    try:
        c = corpus.build(preset=league_preset())
        proj = projections.project_players(c)
    except Exception as exc:  # noqa: BLE001 - top-level report must return a failed summary
        summary["errors"]["corpus"] = f"{type(exc).__name__}: {exc}"
        print(f"FAIL corpus: {exc}", file=sys.stderr)
        return summary

    evaluation: dict = {}

    def _dashboard():
        nonlocal evaluation
        ev = model.train_and_evaluate(EVAL_TRAIN_SEASONS, EVAL_TEST_SEASONS)
        cv = model.time_series_cv(PBP_SEASONS)
        add_bracket_replays(cv)
        evaluation = {"evaluation": ev, "cv": cv}
        write_json(out / "dashboard.json", {
            "generated_at": now,
            "season": SCHEDULE_SEASON,
            "stats_season": STATS_SEASON,
            "pbp_seasons": list(PBP_SEASONS),
            "projections": records(proj.head(15)),
            "backtest": {
                "train_seasons": list(EVAL_TRAIN_SEASONS),
                "test_seasons": list(EVAL_TEST_SEASONS),
                "model_no_spread": ev["model_no_spread"],
                "model_with_spread": ev["model_with_spread"],
                "vegas": ev["vegas_baseline_accuracy"],
                "n_favorites": ev.get("n_favorites", ev["n_test"]),
                "n_train": ev.get("n_train"),
                "n_test": ev["n_test"],
                "cv_mean": cv["mean_accuracy"],
                "cv_folds": cv["folds"],
                "postseason": cv.get("postseason"),
            },
        })

    def _modelcard():
        if not evaluation:
            raise RuntimeError("dashboard section did not produce the evaluation")
        write_json(out / "modelcard.json", {"generated_at": now, **_jsonable(evaluation)})

    def _players():
        write_json(out / "players.json", {
            "generated_at": now,
            "players": records(proj),
            "positions": ["QB", "RB", "WR", "TE"],
        })
        hist = c["weekly_history"]
        proj_by_id = {r["player_id"]: r for r in records(proj)}
        pdir = out / "players"
        pdir.mkdir(parents=True, exist_ok=True)
        for pid, ph in hist.groupby("player_id"):
            agg = (
                ph.groupby("season")
                .agg(games=("week", "nunique"), ppg=("fantasy_points", "mean"))
                .round(2).reset_index()
            )
            write_json(pdir / f"{pid}.json", {
                "generated_at": now,
                "pid": pid,
                "name": ph["player_display_name"].iloc[0],
                "pos": ph["position"].iloc[0],
                "history": records(agg),
                "projection": proj_by_id.get(pid),
            })

    def _predictions():
        publish_forecast(out, refresh_failed="refresh" in summary["errors"])

    def _ratings():
        table: dict = {}
        latest_week = 1
        try:
            g_cur = ingest.load_schedule(season=SCHEDULE_SEASON)
            played_cur = g_cur.dropna(subset=["home_score", "away_score"])
            if not played_cur.empty:
                latest_week = int(played_cur["week"].max()) + 1
        except (OSError, KeyError, ValueError) as exc:
            print(f"WARN  ratings: cannot determine latest week: {exc}", file=sys.stderr)

        for season in seasons_all():
            last = max(18, latest_week) if season == SCHEDULE_SEASON else 23
            for week in range(1, last + 1):
                rt = features.team_ratings_asof(season, week, refresh=False)
                if rt is None or rt.empty:
                    table[f"{season}-{week}"] = []
                else:
                    rt = rt.copy()
                    # Backfill derived per-play columns if loaded from older caches.
                    if "off_pass_epa_pp" not in rt.columns and {"off_pass_epa", "off_plays"} <= set(rt.columns):
                        rt["off_pass_epa_pp"] = rt["off_pass_epa"] / rt["off_plays"]
                    if "off_rush_epa_pp" not in rt.columns and {"off_rush_epa", "off_plays"} <= set(rt.columns):
                        rt["off_rush_epa_pp"] = rt["off_rush_epa"] / rt["off_plays"]
                    if "net_epa_per_play" not in rt.columns and {"off_epa_per_play", "def_epa_allowed_per_play"} <= set(rt.columns):
                        rt["net_epa_per_play"] = rt["off_epa_per_play"] - rt["def_epa_allowed_per_play"]
                    sort_col = "net_epa_per_play" if "net_epa_per_play" in rt.columns else "off_epa_per_play"
                    rt = rt.sort_values(sort_col, ascending=False)
                    table[f"{season}-{week}"] = records(rt.fillna(0).round(3))
        write_json(out / "ratings.json", {
            "generated_at": now,
            "seasons": seasons_all(),
            "latest_week": latest_week,
            "ratings": table,
        })

    def _strategy():
        table: dict = {}
        league_avg: dict = {}
        all_teams_set: set[str] = set()
        for season in seasons_all():
            pbp = ingest.load_pbp(season)
            teams = sorted(pbp["posteam"].dropna().unique())
            all_teams_set.update(teams)
            per_team = {t: features.strategy_breakdown(pbp, t) for t in teams}
            table[str(season)] = per_team
            # Season league averages for comparison context.
            valid = [v for v in per_team.values() if isinstance(v, dict) and isinstance(v.get("overall"), dict)]
            if valid:
                def _avg(vals):
                    nums = [float(x) for x in vals if x is not None]
                    return round(sum(nums) / len(nums), 3) if nums else None
                league_avg[str(season)] = {
                    "epa_per_play": _avg(v["overall"].get("epa_per_play") for v in valid),
                    "success_rate": _avg(v["overall"].get("success_rate") for v in valid),
                    "pass_rate": _avg(v.get("pass_rate") for v in valid),
                    "shotgun_rate": _avg(v.get("shotgun_rate") for v in valid),
                }
        team_list = [
            {"team": t, "name": playoffs.TEAM_INFO[t][2] if t in playoffs.TEAM_INFO else t}
            for t in sorted(all_teams_set)
        ]
        write_json(out / "strategy.json", {
            "generated_at": now,
            "seasons": seasons_all(),
            "teams": team_list,
            "league_avg": league_avg,
            "strategy": table,
        })

    def _sos():
        sos_df = analysis.sos_ranking(c).copy()
        # Enrich with team metadata, tier, and remaining-schedule stretch view.
        rem_by_team: dict[str, list[dict]] = {}
        rem_sos_by_team: dict[str, float] = {}
        try:
            g_cur = ingest.load_schedule(season=SCHEDULE_SEASON)
            unplayed = g_cur[g_cur["home_score"].isna() | g_cur["away_score"].isna()].sort_values("week")
            td_map = {}
            if isinstance(c, dict) and "team_defense" in c and not c["team_defense"].empty:
                td_map = dict(zip(c["team_defense"]["team"], c["team_defense"]["def_sos_factor"]))
            for _, g in unplayed.iterrows():
                wk = int(g["week"])
                ht, at = g["home_team"], g["away_team"]
                rem_by_team.setdefault(ht, []).append({"week": wk, "home_away": "vs", "opponent": at})
                rem_by_team.setdefault(at, []).append({"week": wk, "home_away": "@", "opponent": ht})
            for t, opps in rem_by_team.items():
                vals = [float(td_map[o["opponent"]]) for o in opps if o["opponent"] in td_map]
                if vals:
                    rem_sos_by_team[t] = round(sum(vals) / len(vals), 3)
        except (OSError, KeyError, ValueError) as exc:
            print(f"WARN  sos: missing remaining schedule: {exc}", file=sys.stderr)

        enriched = []
        n_rows = len(sos_df)
        for row in records(sos_df):
            t = row["team"]
            rank = int(row["rank"])
            info = playoffs.TEAM_INFO.get(t)
            tier = "Easy" if rank <= max(1, n_rows // 3) else ("Tough" if rank > (2 * n_rows) // 3 else "Average")
            enriched.append({
                **row,
                "name": info[2] if info else t,
                "conference": info[0] if info else "",
                "division": info[1] if info else "",
                "tier": tier,
                "remaining_sos": rem_sos_by_team.get(t),
                "remaining_opponents": rem_by_team.get(t, []),
            })
        write_json(out / "sos.json", {
            "generated_at": now,
            "season": SCHEDULE_SEASON,
            "sos": enriched,
        })

    section("dashboard", _dashboard)
    section("modelcard", _modelcard)
    section("players", _players)
    section("predictions", _predictions)
    section("ratings", _ratings)
    section("strategy", _strategy)
    section("sos", _sos)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", default=str(ROOT / "data" / "web"),
                        help="artifact directory (default: data/web)")
    parser.add_argument("--refresh", action="store_true",
                        help="refresh schedules, play-by-play and weekly player stats before building")
    args = parser.parse_args()
    print(f"building prediction-engine artifacts -> {args.out}", flush=True)
    summary = build_all(Path(args.out), refresh=args.refresh)
    print(json.dumps(summary, indent=2))
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())