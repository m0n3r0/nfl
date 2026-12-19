"""Forward-only team and passer ratings for NFL game forecasts.

The score filter is an adaptation of Glickman & Stern (1998), not their
posterior fit. Parameters are fixed priors in points, never estimated from the
season being replayed. See docs/NFL_FORECAST.md for assumptions and sources.
"""

from __future__ import annotations

from functools import lru_cache

import numpy as np
import pandas as pd

from . import ingest
from .config import PBP_SEASONS

POST_ROUNDS = ("WC", "DIV", "CON", "SB")
GAME_TYPES = ("REG", "POST", *POST_ROUNDS)
QB_COLS = ("game_id", "team", "player_id", "player_display_name", "attempts",
           "sacks_suffered", "passing_epa", "passing_cpoe")


def neutral_site(game) -> bool:
    return game.get("game_type") == "SB" or game.get("location") == "Neutral"


class _ScoreFilter:
    """Linear Gaussian team strengths; observations are home scoring margins."""

    def __init__(self, teams):
        self.index = {team: i for i, team in enumerate(teams)}
        self.mean = np.zeros(len(teams))
        self.cov = np.eye(len(teams)) * 5.0**2

    def advance(self, offseason=False):
        # Personnel changes between seasons make old results less informative.
        retain, innovation = (0.65, 4.0) if offseason else (0.99, 1.0)
        self.mean *= retain
        self.cov *= retain**2
        self.cov.flat[::len(self.mean) + 1] += innovation**2

    def update(self, game):
        i, j = self.index[game["home_team"]], self.index[game["away_team"]]
        margin = game["home_score"] - game["away_score"]
        expected = self.mean[i] - self.mean[j] + (0 if neutral_site(game) else 2.0)
        # Kalman update for design vector e_home - e_away. The covariance
        # propagates opponent strength, including indirect schedule effects.
        cross = self.cov[:, i] - self.cov[:, j]
        gain = cross / (13.0**2 + cross[i] - cross[j])
        self.mean += gain * (margin - expected)
        self.cov -= np.outer(gain, cross)


def snapshots(games: pd.DataFrame, passers: pd.DataFrame) -> dict[tuple[int, int], pd.DataFrame]:
    """Pregame states keyed by (season, week), also one after the final week.

    A team's last leading passer is a proxy, not a claim about its next
    starter. Never read the target game's retrospectively filled ``*_qb_id``.
    A player's history follows his ID across trades. Only final games update
    the filter or the player totals, *after* the entire week's snapshot.
    """
    teams = sorted(set(games.home_team) | set(games.away_team))
    scores = _ScoreFilter(teams)
    by_game = {}
    for row in passers.sort_values(["game_id", "player_id"]).to_dict("records"):
        if row["attempts"] + row["sacks_suffered"] > 0:
            by_game.setdefault(row["game_id"], []).append(row)

    # [passing EPA, dropbacks, attempt-weighted CPOE, eligible attempts]
    totals = {}
    leaders = {}
    history = {}
    for _, season_games in games.groupby("season", sort=True):
        season = int(season_games.season.iloc[0])
        if history:
            scores.advance(offseason=True)
            for line in totals.values():
                line *= 0.5
        finals = season_games.dropna(subset=["home_score", "away_score"])
        for week in range(1, int(season_games.week.max()) + 2):
            rows = []
            for team, strength in zip(teams, scores.mean):
                qb = leaders.get(team)
                epa, db, cpoe, att = totals[qb["player_id"]] if qb else (0, 0, 0, 0)
                # Shrink sparse rates toward zero rather than treating a short
                # relief appearance like a season of quarterback play.
                rows.append({"team": team, "strength": float(strength),
                             "qb_name": qb["player_display_name"] if qb else None,
                             "qb_epa": epa / (db + 150), "qb_cpoe": cpoe / (att + 150)})
            history[season, week] = pd.DataFrame(rows)
            played = finals[finals.week == week]
            if played.empty:
                continue
            for game in played.sort_values("game_id").to_dict("records"):
                scores.update(game)
                usage = {}
                for qb in by_game.get(game["game_id"], []):
                    db = qb["attempts"] + qb["sacks_suffered"]
                    line = totals.setdefault(qb["player_id"], np.zeros(4))
                    if pd.notna(qb["passing_epa"]):
                        line[:2] += (qb["passing_epa"], db)
                    if pd.notna(qb["passing_cpoe"]):
                        line[2:] += (qb["passing_cpoe"] * qb["attempts"], qb["attempts"])
                    if db > usage.get(qb["team"], 0):
                        leaders[qb["team"]] = qb
                        usage[qb["team"]] = db
            scores.advance()
    return history


@lru_cache(maxsize=len(PBP_SEASONS))
def _history(seasons, source_versions):
    games = ingest.forecast_games()
    games = games[games.season.isin(seasons) & games.game_type.isin(GAME_TYPES)]
    frames = []
    for season in games.dropna(subset=["home_score", "away_score"]).season.unique():
        weekly = ingest.load("player_week_stats", stats_season=int(season))
        frames.append(weekly.loc[weekly.position == "QB", list(QB_COLS)])
    passers = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=QB_COLS)
    return snapshots(games, passers)


def asof(season: int, week: int) -> pd.DataFrame:
    """Reuse a forward pass until a schedule or player feed is replaced."""
    seasons = tuple(s for s in PBP_SEASONS if s <= season)
    paths = [ingest.RAW_DIR / "games.csv", ingest.finals_path(),
             *(ingest.RAW_DIR / f"player_week_stats_{s}.csv" for s in seasons)]
    versions = tuple(p.stat().st_mtime_ns if p.exists() else None for p in paths)
    states = _history(seasons, versions)
    # The last known snapshot is also the projection for unscheduled rounds.
    # An empty history (or a season with no rows) must not surface as a bare
    # ValueError from max(); name the missing season instead.
    season_weeks = sorted(w for s, w in states if s == season)
    if not season_weeks:
        raise KeyError(
            f"no strength snapshots for season {season}; "
            f"available seasons: {sorted({s for s, _ in states})}"
        )
    last = max(season_weeks)
    return states[season, min(week, last)]
