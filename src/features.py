"""Pregame features from play-by-play, game results and passer history.

* Team efficiency is computed from play-by-play, not season-total summaries,
  so we can derive situation splits (3rd down, red zone, pass vs run).
* Ratings are computed **as-of** a (season, week) window using only PRIOR games
  in that season (no future leakage). A game in week W uses team ratings built
  from weeks 1..W-1 of the same season; week 1 uses the prior completed season.
* Results are cached to data/processed/ as gzipped CSV so the web UI and model
  are fast and fully reproducible.

Outputs:
  * team_ratings_asof(season, week) -> DataFrame of per-team offensive/defensive
    efficiency metrics "as of" that week.
  * build_model_frame(seasons) -> labeled game rows with leakage-safe features
    for the win-probability model.
"""

from __future__ import annotations

import warnings
from pathlib import Path

import pandas as pd

from . import ingest, strength
from .config import PBP_SEASONS

PROCESSED = ingest.RAW_DIR.parent / "processed"
PROCESSED.mkdir(parents=True, exist_ok=True)


# ---------- raw play filtering ----------
OFFENSE_COLS = ("game_id", "season", "week", "posteam", "defteam", "epa",
                "success", "down", "ydstogo", "yardline_100", "rush", "pass",
                "touchdown", "interception", "fumble", "sack", "qb_scramble",
                "shotgun", "no_huddle")


def _offense_plays(pbp: pd.DataFrame) -> pd.DataFrame:
    """Keep real offensive plays (pass/rush) with valid EPA, tagged by team."""
    p = pbp.copy()
    p = p[p["play_type"].isin(["pass", "run"])]
    p = p[p["epa"].notna()]
    # posteam = team with possession (offense); defteam = opponent
    return p[list(OFFENSE_COLS)]


def _team_efficiency_from_plays(plays: pd.DataFrame) -> pd.DataFrame:
    """Aggregate a set of offensive plays into per-team efficiency metrics.

    Offense metrics are grouped by `posteam`; defense metrics by `defteam`
    (EPA allowed per play, success rate allowed, red-zone TD rate allowed).
    """
    # Precompute situation flags on the same-indexed frame so groupby lambdas
    # can align by index without re-indexing plays.
    p = plays.copy()
    p["is_pass"] = (p["pass"] == 1).astype(float)
    p["is_rush"] = (p["rush"] == 1).astype(float)
    p["is_rz"] = (p["yardline_100"] <= 20).astype(float)
    p["is_3d"] = (p["down"] == 3).astype(float)
    p["is_td"] = (p["touchdown"] == 1).astype(float)

    off = p.groupby("posteam").agg(
        off_plays=("epa", "size"),
        off_epa=("epa", "sum"),
        off_success=("success", "mean"),
        off_pass_epa=("epa", lambda s: s[p.loc[s.index, "is_pass"] == 1].sum()),
        off_rush_epa=("epa", lambda s: s[p.loc[s.index, "is_rush"] == 1].sum()),
        off_rz_td=("is_td", lambda s: s[p.loc[s.index, "is_rz"] == 1].sum()),
        off_rz_plays=("is_rz", lambda s: s[p.loc[s.index, "is_rz"] == 1].sum()),
        off_3d_epa=("epa", lambda s: s[p.loc[s.index, "is_3d"] == 1].sum()),
        off_3d_plays=("is_3d", lambda s: s[p.loc[s.index, "is_3d"] == 1].sum()),
    ).reset_index().rename(columns={"posteam": "team"})

    deff = p.groupby("defteam").agg(
        def_plays=("epa", "size"),
        def_epa_allowed=("epa", "sum"),
        def_success_allowed=("success", "mean"),
        def_pass_epa_allowed=("epa", lambda s: s[p.loc[s.index, "is_pass"] == 1].sum()),
        def_rush_epa_allowed=("epa", lambda s: s[p.loc[s.index, "is_rush"] == 1].sum()),
        def_rz_td_allowed=("is_td", lambda s: s[p.loc[s.index, "is_rz"] == 1].sum()),
        def_rz_plays_allowed=("is_rz", lambda s: s[p.loc[s.index, "is_rz"] == 1].sum()),
        def_3d_epa_allowed=("epa", lambda s: s[p.loc[s.index, "is_3d"] == 1].sum()),
        def_3d_plays_allowed=("is_3d", lambda s: s[p.loc[s.index, "is_3d"] == 1].sum()),
    ).reset_index().rename(columns={"defteam": "team"})

    out = off.merge(deff, on="team", how="outer")
    # per-play rates
    out["off_epa_per_play"] = out["off_epa"] / out["off_plays"]
    out["def_epa_allowed_per_play"] = out["def_epa_allowed"] / out["def_plays"]
    out["net_epa_per_play"] = out["off_epa_per_play"] - out["def_epa_allowed_per_play"]
    out["off_pass_epa_pp"] = out["off_pass_epa"] / out["off_plays"]
    out["off_rush_epa_pp"] = out["off_rush_epa"] / out["off_plays"]
    out["off_rz_td_rate"] = (out["off_rz_td"] / out["off_rz_plays"]).fillna(0)
    out["def_rz_td_rate_allowed"] = (out["def_rz_td_allowed"] / out["def_rz_plays_allowed"]).fillna(0)
    out["off_3d_epa_per_play"] = out["off_3d_epa"] / out["off_3d_plays"]
    out["def_3d_epa_allowed_per_play"] = out["def_3d_epa_allowed"] / out["def_3d_plays_allowed"]
    return out


def prior_season(season: int) -> int | None:
    """Most recent season we have PBP for that is STRICTLY before `season`.

    Returns None when no such season exists (e.g. season=2022, the first year we
    have play-by-play for). Callers MUST treat None as "no leakage-free prior"
    and drop the game -- never substitute a newer season, which would leak
    future results into the training features. See issue #17.

    This is deliberately a separate pure function (no PBP load) so the leakage
    rule can be unit-tested without downloading ~95 MB per season.
    """
    priors = [s for s in PBP_SEASONS if s < season]
    return max(priors) if priors else None


# ---------- model feature columns ----------
# Defined here (not in model.py) because features.py is the lower layer: model.py
# imports features, so the canonical column list has to live on this side for both
# the training frame and the inference frame to use it.
FEATURE_COLS = ["home_field", "rest_diff", "strength_diff", "qb_epa_diff",
                "qb_cpoe_diff", "off_epa_diff", "def_epa_diff", "success_diff"]
DEFAULT_REST = 7


def game_feature_row(rt: pd.DataFrame, home_team: str, away_team: str,
                     home_rest=DEFAULT_REST, away_rest=DEFAULT_REST,
                     neutral: bool = False) -> dict | None:
    """Shared by training, weekly picks and the bracket. On a neutral field
    every entry changes sign on swapping the teams. Damp early-season rates
    with 240 plays of zero differential (roughly four games per team).
    """
    if home_team not in rt.index or away_team not in rt.index:
        return None
    h, a = rt.loc[home_team], rt.loc[away_team]
    hw = h["off_plays"] / (h["off_plays"] + 240)
    aw = a["off_plays"] / (a["off_plays"] + 240)
    if pd.isna(home_rest) or pd.isna(away_rest):
        home_rest = away_rest = DEFAULT_REST
    return {
        "home_field": float(not neutral),
        "rest_diff": float(home_rest) - float(away_rest),
        "strength_diff": h.get("strength", 0) - a.get("strength", 0),
        "qb_epa_diff": h.get("qb_epa", 0) - a.get("qb_epa", 0),
        "qb_cpoe_diff": h.get("qb_cpoe", 0) - a.get("qb_cpoe", 0),
        "off_epa_diff": hw * h["off_epa_per_play"] - aw * a["off_epa_per_play"],
        "def_epa_diff": aw * a["def_epa_allowed_per_play"] - hw * h["def_epa_allowed_per_play"],
        "success_diff": (hw * (h.get("off_success", 0) - h.get("def_success_allowed", 0))
                         - aw * (a.get("off_success", 0) - a.get("def_success_allowed", 0))),
    }


_WARNED_MISSING_SEASONS: set[int] = set()
# At most one season of plays, shared across consecutive as-of windows.
_RATINGS_CACHE = {}


def _load_pbp_or_empty(season: int) -> pd.DataFrame | None:
    """Load a season of play-by-play, or None if we know we do not have it.

    Seasons outside PBP_SEASONS (e.g. 2027 before it kicks off) have no published
    play-by-play, and nflverse answers with a 404. That is a legitimate "no data"
    state, not an error: a caller asking for as-of ratings in a season that has
    not started should get an empty result, not an unhandled HTTPError.

    The membership check happens BEFORE any network call. Without it, a
    full-season prediction asked for 17 unrated weeks and made 17 doomed HTTP
    requests, which made `/predictions` unusably slow.

    A season we DO claim to have (in PBP_SEASONS) propagates its errors --
    swallowing a real download failure there would silently drop training rows.
    """
    if season not in PBP_SEASONS:
        # Warn once per season: callers ask week by week, so without this a
        # full-season prediction would emit the same warning 17 times.
        if season not in _WARNED_MISSING_SEASONS:
            _WARNED_MISSING_SEASONS.add(season)
            warnings.warn(
                f"no play-by-play for {season}: not in PBP_SEASONS="
                f"{list(PBP_SEASONS)}, so this season is treated as unrated.",
                stacklevel=2,
            )
        return None
    path = ingest.RAW_DIR / f"play_by_play_{season}.csv"
    key = (path, path.stat().st_mtime_ns if path.exists() else None)
    if key not in _RATINGS_CACHE:
        _RATINGS_CACHE.clear()
        _RATINGS_CACHE[key] = ingest.load_pbp(season)
    return _RATINGS_CACHE[key]


def _pbp_source_newer(season: int, week: int, cache: Path) -> bool:
    """True when a fresh PBP download makes this as-of cache stale.

    The nightly report calls team_ratings_asof(..., refresh=False) for every
    (season, week). Without this check, a week-1 stub cached in September stays
    in place after the full-season PBP publishes: 2026 ratings kept only 4
    teams and every later week was scored on that stub. mtime comparison is
    cheap (one stat per call, memoized via the cache dict in the caller) and
    needs no new state file.
    """
    src_season = season if week > 1 else prior_season(season)
    if src_season is None:
        return False
    pbp = ingest.RAW_DIR / f"play_by_play_{src_season}.csv"
    try:
        return pbp.stat().st_mtime > cache.stat().st_mtime
    except OSError:
        return False


def team_ratings_asof(season: int, week: int, refresh: bool = False) -> pd.DataFrame:
    """Per-team efficiency 'as of' (season, week): uses weeks 1..week-1.

    Week 1 uses the most recent **strictly-prior** season's full-year efficiency.
    Returns an EMPTY DataFrame when no strictly-prior season exists (e.g. 2022
    week 1), so callers drop those games instead of rating them on future data.
    Also returns empty when the season's play-by-play is not published yet.

    Cached to data/processed/team_ratings_{season}_w{week}.csv.gz. The empty
    case is deliberately NOT cached.
    """
    if week < 1:
        raise ValueError(f"week must be >= 1, got {week}")

    if week == 1 and prior_season(season) is None:
        return pd.DataFrame()
    cache = PROCESSED / f"team_ratings_{season}_w{week}.csv.gz"
    if cache.exists() and not refresh and not _pbp_source_newer(season, week, cache):
        return pd.read_csv(cache, low_memory=False)

    if week > 1:
        pbp = _load_pbp_or_empty(season)
        if pbp is None:
            return pd.DataFrame()
        pbp = pbp[pbp["week"] < week]
        plays = _offense_plays(pbp)
        ratings = _team_efficiency_from_plays(plays)
    else:
        # Preseason prior: the most recent STRICTLY-prior season.
        #
        # This used to be max([s for s in PBP_SEASONS if s < season] + [STATS_SEASON]).
        # Because STATS_SEASON (2026) is the newest season in PBP_SEASONS, that
        # max() returned 2026 for EVERY season <= 2026 -- so a 2022 week-1 game was
        # rated on full-year 2026 efficiency. Concretely, the 2022_w1 and 2024_w1
        # caches were byte-identical: the same 2026 data labelled two different
        # seasons. That leaks up to four years of future results into BOTH the
        # train split (2022-23) and the test split (2024-25). See issue #17.
        prev = prior_season(season)
        if prev is None:
            # No leakage-free prior exists. Returning empty (rather than reaching
            # forward to STATS_SEASON) means build_model_frame() drops the game.
            return pd.DataFrame()
        pbp = _load_pbp_or_empty(prev)
        if pbp is None:
            return pd.DataFrame()
        plays = _offense_plays(pbp)
        ratings = _team_efficiency_from_plays(plays)
    ratings.to_csv(cache, index=False, compression="gzip")
    return ratings


def forecast_ratings(season: int, week: int, refresh: bool = False) -> pd.DataFrame:
    """Join all predictors at the same cutoff. Never cache a joined table on
    disk: a schedule or player correction need not coincide with a PBP update.
    """
    rt = team_ratings_asof(season, week, refresh=refresh)
    if rt.empty or season not in PBP_SEASONS:
        return rt
    state = strength.asof(season, week)
    # A Thursday opener should not turn 30 teams into coin flips in the
    # bracket. Preserve the preseason PBP prior until a team has played.
    if week > 1 and len(rt) < len(state) and prior_season(season) is not None:
        prior = team_ratings_asof(season, 1)
        rt = pd.concat([rt, prior[~prior.team.isin(rt.team)]], ignore_index=True)
    return rt.merge(state, on="team", validate="one_to_one")


def build_model_frame(seasons, refresh: bool = False) -> pd.DataFrame:
    """Labeled game rows with leakage-safe features (home-team perspective).

    Each row uses only earlier weeks, including for the NFL's WC/DIV/CON/SB
    game codes. The signed margin is the regression target; home_win grades it.
    """
    games = ingest.forecast_games()
    games = games[games["game_type"].isin(strength.GAME_TYPES)]
    games = games[games["season"].isin(seasons)]
    # Unplayed games (scores not published yet) carry NaN scores, and NaN > NaN
    # is False -- left in, they would be labelled home losses below, and those
    # with a published spread_line survive the dropna in model.build_frame.
    # Drop them first, mirroring corpus.build_team_defense.
    games = games.dropna(subset=["home_score", "away_score"])
    # Ties (home_score == away_score) are rare but well-formed, so dropna() won't
    # catch them -- left as-is they encode a tie as a home loss. Drop them instead
    # of mislabelling. See issue #28.
    games = games[games["home_score"] != games["away_score"]]

    rows = []
    for _, group in games.groupby(["season", "week"]):
        season, week = int(group.season.iloc[0]), int(group.week.iloc[0])
        ratings = forecast_ratings(season, week, refresh=refresh)
        if ratings.empty:
            continue
        rt = ratings.set_index("team")
        for g in group.to_dict("records"):
            ht, at = g["home_team"], g["away_team"]
            feats = game_feature_row(rt, ht, at, g.get("home_rest", DEFAULT_REST),
                                     g.get("away_rest", DEFAULT_REST), strength.neutral_site(g))
            if feats is None:
                continue
            margin = g["home_score"] - g["away_score"]
            rows.append({
                "season": season, "week": week, "game_type": g["game_type"],
                "home_team": ht, "away_team": at, **feats,
                "spread": g.get("spread_line"), "margin": margin, "home_win": int(margin > 0),
            })
    return pd.DataFrame(rows)


def strategy_breakdown(pbp: pd.DataFrame, team: str) -> dict:
    """Situation-level splits for one team (game-strategy analysis)."""
    p = _offense_plays(pbp)
    p = p[p["posteam"] == team]
    if p.empty:
        return {}
    def agg(df):
        # Empty split → None (JSON null); NaN would make strategy.json invalid.
        if df.empty:
            return None
        return {
            "epa_per_play": round(df["epa"].mean(), 3),
            "success_rate": round(df["success"].mean(), 3),
            "n": len(df),
        }
    rz = p[p["yardline_100"] <= 20]
    third = p[p["down"] == 3]
    passp = p[p["pass"] == 1]
    rushp = p[p["rush"] == 1]
    return {
        "overall": agg(p),
        "red_zone": agg(rz),
        "third_down": agg(third),
        "pass": agg(passp),
        "rush": agg(rushp),
        "pass_rate": round(len(passp) / len(p), 3),
        "shotgun_rate": round((p["shotgun"] == 1).mean(), 3),
    }
