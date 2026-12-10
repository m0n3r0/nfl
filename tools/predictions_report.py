#!/usr/bin/env python3
"""Precompute the prediction-engine web artifacts — the FD nation method.

The Python engine (src/) does the thinking OFFLINE; nfl-webd serves the
analytics pages natively from these JSON files, exactly like the fantasy
pages read logs/*.json. Nothing is computed in the request path, and the
Flask web backend is gone.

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
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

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


# The two most recent completed seasons are the honest holdout: training on
# everything strictly earlier, testing on the latest data. PBP_SEASONS already
# carries the available seasons, so this never goes stale when a new season
# publishes (the old hardcoded (2022,2023)/(2024,2025) ignored 2026 entirely).
EVAL_TEST_SEASONS = tuple(PBP_SEASONS[-2:])
EVAL_TRAIN_SEASONS = tuple(PBP_SEASONS[:-2])


def records(df: pd.DataFrame) -> list:
    """DataFrame -> JSON-safe records (numpy scalars + NaN handled by pandas)."""
    return json.loads(df.to_json(orient="records"))


def _jsonable(obj):
    """Best-effort numpy-scalar coercion for plain dict payloads."""
    return json.loads(json.dumps(obj, default=lambda o: o.item() if hasattr(o, "item") else str(o)))


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{int(time.time() * 1000)}")
    tmp.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")
    tmp.replace(path)


def seasons_all() -> list:
    return sorted(set(list(PBP_SEASONS) + [STATS_SEASON]))


def build_all(out: Path = ROOT / "data" / "web", refresh: bool = False) -> dict:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).isoformat()
    summary: dict = {"generated_at": now, "sections": [], "errors": {}}

    if refresh:
        # Pull the latest schedule (with game scores/spreads) and in-season PBP
        # so predictions and Big Game simulations reflect the latest week.
        try:
            ingest.download("games", refresh=True)
            ingest.download_asset("pbp", f"play_by_play_{SCHEDULE_SEASON}.csv", refresh=True)
        except Exception as exc:
            summary["errors"]["refresh"] = f"{type(exc).__name__}: {exc}"
            print(f"FAIL  refresh: {exc}", file=sys.stderr, flush=True)

    def section(name: str, fn):
        try:
            fn()
            summary["sections"].append(name)
            print(f"  ok  {name}", flush=True)
        except Exception as exc:  # fail-soft: one section never blocks the rest
            summary["errors"][name] = f"{type(exc).__name__}: {exc}"
            print(f"FAIL  {name}: {exc}", file=sys.stderr, flush=True)

    # Shared inputs, computed ONCE (this is the ~3s the Flask routes paid
    # per request).
    try:
        c = corpus.build(preset=league_preset())
        proj = projections.project_players(c)
    except Exception as exc:
        summary["errors"]["corpus"] = f"{type(exc).__name__}: {exc}"
        print(f"FAIL corpus: {exc}", file=sys.stderr)
        return summary

    evaluation: dict = {}

    def _dashboard():
        nonlocal evaluation
        ev = model.train_and_evaluate(EVAL_TRAIN_SEASONS, EVAL_TEST_SEASONS)
        cv = model.time_series_cv(PBP_SEASONS)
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
                "n_test": ev["n_test"],
                "cv_mean": cv["mean_accuracy"],
                "cv_folds": cv["folds"],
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
        # The served model must reflect the latest published data. The nightly
        # producer is the ONLY place that trains offline; the web never trains.
        # Re-fitting is ~1s over 1,231 rows, so do it on every artifact build
        # rather than trusting an artifact whose data may be a week old.
        bundle = model.train_and_persist()
        preds = model.predict_2026(week=None)
        pred_rows = records(preds)

        # In-season accuracy summary on completed non-tie games so far.
        decided = [r for r in pred_rows if r.get("correct") is not None]
        correct_n = sum(1 for r in decided if r["correct"])
        season_summary = {
            "games_total": len(pred_rows),
            "games_played": sum(1 for r in pred_rows if r.get("played")),
            "games_decided": len(decided),
            "model_correct": correct_n,
            "model_accuracy": round(correct_n / len(decided), 4) if decided else None,
        }

        bundle_ok = bundle if isinstance(bundle, dict) and "no_spread" in bundle else None
        big_game = playoffs.predict_big_game(
            season=SCHEDULE_SEASON,
            n_sims=5000,
            seed=42,
            bundle=bundle_ok,
        )
        latest_as_of = int(big_game.get("as_of_week", 0)) if isinstance(big_game, dict) else 0
        big_game_by_week: dict[str, dict] = {}
        big_game_timeline: list[dict] = []
        try:
            preseason_bg = playoffs.predict_big_game(
                season=SCHEDULE_SEASON,
                n_sims=2000,
                seed=42,
                bundle=bundle_ok,
                as_of_week=0,
            )
            big_game = playoffs.attach_preseason_comparison(big_game, preseason_bg)
            big_game_by_week["0"] = playoffs.attach_preseason_comparison(dict(preseason_bg), preseason_bg)
            for wk in range(1, latest_as_of):
                wk_bg = playoffs.predict_big_game(
                    season=SCHEDULE_SEASON,
                    n_sims=2000,
                    seed=42,
                    bundle=bundle_ok,
                    as_of_week=wk,
                )
                big_game_by_week[str(wk)] = playoffs.attach_preseason_comparison(wk_bg, preseason_bg)
            big_game_by_week[str(latest_as_of)] = big_game
            for wk in range(0, latest_as_of + 1):
                snap = big_game_by_week.get(str(wk))
                if not snap or not snap.get("predicted_winner"):
                    continue
                pw = snap["predicted_winner"]
                pm = snap.get("projected_matchup") or {}
                big_game_timeline.append({
                    "as_of_week": wk,
                    "label": "Pre" if wk == 0 else f"W{wk}",
                    "favorite": pw["team"],
                    "favorite_name": pw["name"],
                    "win_pct": pw["win_big_game_pct"],
                    "afc_team": pm.get("afc_team"),
                    "nfc_team": pm.get("nfc_team"),
                    "matchup_pct": pm.get("matchup_pct"),
                })
        except Exception:
            big_game_by_week[str(latest_as_of)] = big_game

        # Upset Watch: upcoming unplayed games ranked by surprise potential
        # (EPA model vs Vegas spread disagreement, rest advantage, or coin-flip variance).
        upset_watch: list[dict] = []
        for r in pred_rows:
            if r.get("played"):
                continue
            p_mkt = r.get("home_win_prob")
            p_epa = r.get("epa_win_prob", p_mkt)
            if p_mkt is None or p_epa is None:
                continue
            spread = r.get("spread")
            rest_diff = float(r.get("rest_diff") or 0.0)
            # Determine market favorite vs underdog (from spread when available, else model).
            if spread is not None and spread != 0:
                home_is_fav = float(spread) > 0
            else:
                home_is_fav = float(p_mkt) >= 0.5
            fav = r["home_team"] if home_is_fav else r["away_team"]
            dog = r["away_team"] if home_is_fav else r["home_team"]
            dog_mkt = (1.0 - float(p_mkt)) if home_is_fav else float(p_mkt)
            dog_epa = (1.0 - float(p_epa)) if home_is_fav else float(p_epa)
            edge = round((dog_epa - dog_mkt) * 100.0, 1)
            dog_rest_edge = (-rest_diff) if home_is_fav else rest_diff
            reasons = []
            if dog_epa >= 0.5 and dog_mkt < 0.5:
                reasons.append("EPA model flips pick to underdog")
            elif edge >= 5.0:
                reasons.append(f"EPA model +{edge}% higher on underdog than Vegas")
            if dog_rest_edge >= 3.0:
                reasons.append(f"Underdog has +{int(dog_rest_edge)}d rest edge")
            if 0.38 <= dog_epa <= 0.62 and not reasons:
                reasons.append("High-variance coin-flip EPA matchup")
            if not reasons:
                continue
            # Score prioritizes model-vs-market disagreement, then flip, then rest edge.
            score = max(0.0, edge) + (8.0 if dog_epa >= 0.5 and dog_mkt < 0.5 else 0.0) + max(0.0, dog_rest_edge)
            upset_watch.append({
                "week": r["week"],
                "gameday": r.get("gameday"),
                "away_team": r["away_team"],
                "home_team": r["home_team"],
                "favorite": fav,
                "underdog": dog,
                "spread": spread,
                "dog_mkt_pct": round(dog_mkt * 100.0, 1),
                "dog_epa_pct": round(dog_epa * 100.0, 1),
                "edge_pct": edge,
                "dog_rest_edge": int(dog_rest_edge),
                "reason": " · ".join(reasons),
                "score": round(score, 2),
            })
        upset_watch.sort(key=lambda x: (-x["score"], x["week"]))
        upset_watch = upset_watch[:8]

        write_json(out / "predictions.json", {
            "generated_at": now,
            "season": SCHEDULE_SEASON,
            "weeks": list(range(1, 19)),
            "season_summary": season_summary,
            "big_game": _jsonable(big_game),
            "big_game_by_week": _jsonable(big_game_by_week),
            "big_game_timeline": _jsonable(big_game_timeline),
            "upset_watch": _jsonable(upset_watch),
            "predictions": pred_rows,
        })

    def _ratings():
        table: dict = {}
        latest_week = 1
        try:
            g_cur = ingest.load_schedule(season=SCHEDULE_SEASON)
            played_cur = g_cur.dropna(subset=["home_score", "away_score"])
            if not played_cur.empty:
                latest_week = min(18, int(played_cur["week"].max()) + 1)
        except Exception:
            latest_week = 1

        for season in seasons_all():
            for week in range(1, 19):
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
        except Exception:
            pass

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
                        help="re-download games.csv and current-season PBP before building")
    args = parser.parse_args()
    print(f"building prediction-engine artifacts -> {args.out}", flush=True)
    summary = build_all(Path(args.out), refresh=args.refresh)
    print(json.dumps(summary, indent=2))
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())