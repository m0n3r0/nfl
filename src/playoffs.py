"""NFL playoff and Super Bowl probabilities, computed offline.

Sample only the unfinished regular season. For each seed draw integrate all
paths through both reseeded conferences and the neutral-site championship.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from . import bracket, features, ingest, model, strength
from .config import SCHEDULE_SEASON

# Canonical 32-team NFL structure using nflverse abbreviations.
TEAM_INFO: dict[str, tuple[str, str, str]] = {
    # AFC East
    "BUF": ("AFC", "East", "Buffalo Bills"),
    "MIA": ("AFC", "East", "Miami Dolphins"),
    "NE": ("AFC", "East", "New England Patriots"),
    "NYJ": ("AFC", "East", "New York Jets"),
    # AFC North
    "BAL": ("AFC", "North", "Baltimore Ravens"),
    "CIN": ("AFC", "North", "Cincinnati Bengals"),
    "CLE": ("AFC", "North", "Cleveland Browns"),
    "PIT": ("AFC", "North", "Pittsburgh Steelers"),
    # AFC South
    "HOU": ("AFC", "South", "Houston Texans"),
    "IND": ("AFC", "South", "Indianapolis Colts"),
    "JAX": ("AFC", "South", "Jacksonville Jaguars"),
    "TEN": ("AFC", "South", "Tennessee Titans"),
    # AFC West
    "DEN": ("AFC", "West", "Denver Broncos"),
    "KC": ("AFC", "West", "Kansas City Chiefs"),
    "LAC": ("AFC", "West", "Los Angeles Chargers"),
    "LV": ("AFC", "West", "Las Vegas Raiders"),
    # NFC East
    "DAL": ("NFC", "East", "Dallas Cowboys"),
    "NYG": ("NFC", "East", "New York Giants"),
    "PHI": ("NFC", "East", "Philadelphia Eagles"),
    "WAS": ("NFC", "East", "Washington Commanders"),
    # NFC North
    "CHI": ("NFC", "North", "Chicago Bears"),
    "DET": ("NFC", "North", "Detroit Lions"),
    "GB": ("NFC", "North", "Green Bay Packers"),
    "MIN": ("NFC", "North", "Minnesota Vikings"),
    # NFC South
    "ATL": ("NFC", "South", "Atlanta Falcons"),
    "CAR": ("NFC", "South", "Carolina Panthers"),
    "NO": ("NFC", "South", "New Orleans Saints"),
    "TB": ("NFC", "South", "Tampa Bay Buccaneers"),
    # NFC West
    "ARI": ("NFC", "West", "Arizona Cardinals"),
    "LA": ("NFC", "West", "Los Angeles Rams"),
    "SEA": ("NFC", "West", "Seattle Seahawks"),
    "SF": ("NFC", "West", "San Francisco 49ers"),
}

CONFERENCES = ("AFC", "NFC")


def _format_record(wins: int, losses: int, ties: int) -> str:
    return f"{wins}-{losses}-{ties}" if ties else f"{wins}-{losses}"


def team_records_and_recent(games: pd.DataFrame, recent_n: int = 5) -> dict[str, dict]:
    """Regular-season W-L-T standings, scoring, streak, and latest results."""
    reg = games[games.game_type == "REG"] if "game_type" in games else games
    played = reg.dropna(subset=["home_score", "away_score"]).sort_values(
        ["week", "gameday"] if "gameday" in reg else ["week"]
    )
    stats: dict[str, dict] = {}
    for team, (conf, div, name) in TEAM_INFO.items():
        stats[team] = {
            "team": team, "name": name, "conference": conf, "division": div,
            "wins": 0, "losses": 0, "ties": 0, "pf": 0, "pa": 0,
            "div_wins": 0, "div_losses": 0, "conf_wins": 0, "conf_losses": 0,
            "all_games": [],
        }
    for g in played.to_dict("records"):
        h, a = g["home_team"], g["away_team"]
        if h not in stats or a not in stats:
            continue
        hs, aws = int(g["home_score"]), int(g["away_score"])
        for team, opp, scored, allowed, site in ((h, a, hs, aws, "vs"), (a, h, aws, hs, "@")):
            s = stats[team]
            key = "wins" if scored > allowed else "losses" if scored < allowed else "ties"
            s[key] += 1
            if key != "ties" and s["conference"] == stats[opp]["conference"]:
                s[f"conf_{key}"] += 1
                if s["division"] == stats[opp]["division"]:
                    s[f"div_{key}"] += 1
            s["pf"] += scored
            s["pa"] += allowed
            s["all_games"].append({
                "week": int(g["week"]), "gameday": str(g["gameday"]) if pd.notna(g.get("gameday")) else None,
                "opponent": opp, "home_away": site, "team_score": scored, "opp_score": allowed,
                "result": {"wins": "W", "losses": "L", "ties": "T"}[key],
            })
    for s in stats.values():
        gp = s["wins"] + s["losses"] + s["ties"]
        s["games_played"] = gp
        s["win_pct"] = round((s["wins"] + 0.5 * s["ties"]) / gp, 4) if gp else 0.0
        s["point_diff"] = s["pf"] - s["pa"]
        s["record"] = _format_record(s["wins"], s["losses"], s["ties"])
        all_g = s.pop("all_games")
        s["last_game"] = all_g[-1] if all_g else None
        s["recent_games"] = all_g[-recent_n:]
        run = 0
        for item in reversed(all_g):
            if item["result"] != all_g[-1]["result"]:
                break
            run += 1
        s["streak"] = f"{all_g[-1]['result']}{run}" if all_g else "—"
    return stats


def matchup_win_prob(team_a: str, team_b: str, rt: pd.DataFrame, bundle: dict | None,
                     neutral: bool = False, spread: float | None = None,
                     home_rest: float = 7.0, away_rest: float = 7.0) -> float:
    """Win probability for team A, the home side unless neutral is true."""
    feats = features.game_feature_row(rt, team_a, team_b, home_rest, away_rest, neutral)
    if feats is None:
        return 0.5
    if bundle is None:
        return model._linear_fallback(feats["off_epa_diff"] + feats["def_epa_diff"])
    if not neutral and spread is not None and pd.notna(spread):
        feats["spread"] = spread
        est, cols = bundle["with_spread"], bundle["features_with_spread"]
    else:
        est, cols = bundle["no_spread"], bundle["features"]
    return float(est.predict_proba(np.array([[feats[c] for c in cols]]))[0, 1])


def _prob_matrices(teams, rt, bundle):
    """Equal rest at home, neutral, and the No. 1 seed's extra week off."""
    n = len(teams)
    home = np.full((n, n), 0.5)
    if bundle is None:
        for i, a in enumerate(teams):
            for j, b in enumerate(teams):
                if i != j:
                    home[i, j] = matchup_win_prob(a, b, rt, None)
        return home, home.copy(), home.copy()
    missing = set(teams) - set(rt.index)
    if missing:
        raise ValueError(f"missing team ratings for bracket: {sorted(missing)}")
    cols = bundle["features"]
    rows = []
    for a in teams:
        for b in teams:
            feats = features.game_feature_row(rt, a, b)
            assert feats is not None  # full field checked above
            rows.append([feats[c] for c in cols])
    x = np.asarray(rows, dtype=float)

    def probabilities():
        p = bundle["no_spread"].predict_proba(x)[:, 1].reshape(n, n)
        np.fill_diagonal(p, 0.5)
        return p

    home = probabilities()
    x[:, cols.index("home_field")] = 0
    neutral = probabilities()
    x[:, cols.index("home_field")] = 1
    x[:, cols.index("rest_diff")] = 7
    return home, neutral, probabilities()


def _playoff_results(post, index, home, neutral, bye):
    """Lock each known elimination. Teams cannot meet twice in the playoffs."""
    final = None
    eliminated = []
    for g in post.to_dict("records"):
        h, a = g["home_team"], g["away_team"]
        if h not in index or a not in index:
            continue
        i, j = index[h], index[a]
        if pd.isna(g["home_score"]) or pd.isna(g["away_score"]):
            if strength.neutral_site(g):
                home[i, j] = bye[i, j] = neutral[i, j]
            continue
        if g["home_score"] == g["away_score"]:
            raise ValueError("playoff games cannot finish tied")
        p = float(g["home_score"] > g["away_score"])
        if g["game_type"] == "SB" or int(g["week"]) == 22:
            neutral[i, j], neutral[j, i] = p, 1 - p
            final = {"home": h, "away": a, "home_score": int(g["home_score"]),
                     "away_score": int(g["away_score"]), "winner": h if p else a}
        else:
            home[i, j] = bye[i, j] = p
            home[j, i] = bye[j, i] = 1 - p
            eliminated.append(j if p else i)
    return final, eliminated


def _matchup(afc, nfc, pct, p, records, rt, bundle):
    favored = afc if p >= 0.5 else nfc
    row = {"afc_team": afc, "afc_name": TEAM_INFO[afc][2], "afc_record": records[afc]["record"],
           "nfc_team": nfc, "nfc_name": TEAM_INFO[nfc][2], "nfc_record": records[nfc]["record"],
           "matchup_pct": round(float(pct), 2), "afc_win_prob": round(float(p * 100), 1),
           "nfc_win_prob": round(float((1 - p) * 100), 1), "favored": favored,
           "favored_name": TEAM_INFO[favored][2]}
    if bundle is not None:
        feats = features.game_feature_row(rt, afc, nfc, neutral=True)
        assert feats is not None
        est = bundle["no_spread"]
        margin = float(est.predict([[feats[c] for c in bundle["features"]]])[0])
        row.update({
            "afc_margin": round(margin, 1), "margin": round(abs(margin), 1),
            "afc_range80": [round(margin - est.error80, 1), round(margin + est.error80, 1)],
            "afc_points": model.margin_breakdown(est, feats),
            "afc_qb": rt.at[afc, "qb_name"], "nfc_qb": rt.at[nfc, "qb_name"],
        })
    return row


def predict_big_game(
    season: int = SCHEDULE_SEASON,
    n_sims: int = 5000,
    seed: int = 42,
    games: pd.DataFrame | None = None,
    ratings: pd.DataFrame | None = None,
    bundle: dict | None = None,
    as_of_week: int | None = None,
) -> dict:
    """Forecast the title at a fixed information cutoff (0 = preseason).

    Never import future postseason pairings, lines or scores into a replay.
    The latest cutoff can be a partial week and advances through the playoffs.
    """
    if n_sims <= 0:
        raise ValueError("n_sims must be positive")
    if games is None:
        games = ingest.forecast_games(season=season)
    if "game_type" not in games:
        games = games.assign(game_type="REG")
    games = games[games.game_type.isin(strength.GAME_TYPES)]
    if "season" in games:
        games = games[games.season == season]
    reg = games[games.game_type == "REG"].copy()
    post = games[games.game_type != "REG"]
    if as_of_week is not None:
        reg.loc[reg.week > as_of_week, ["home_score", "away_score"]] = np.nan
        post = post[post.week <= as_of_week]
    played = reg.dropna(subset=["home_score", "away_score"])
    post_finals = post.dropna(subset=["home_score", "away_score"])
    finals = pd.concat([played, post_finals], ignore_index=True)
    if as_of_week is None:
        as_of_week = int(finals.week.max()) if not finals.empty else 0
    if ratings is None:
        # Week 19 ratings include week 18; weeks 20+ include earlier rounds.
        ratings = features.forecast_ratings(season, as_of_week + 1)
        if bundle is None:
            bundle = model.forecast_bundle(season)
    if bundle and any(s >= season for s in bundle.get("seasons", [])):
        raise ValueError("playoff fit must predate the forecast season")
    rt = ratings.set_index("team") if not ratings.empty else pd.DataFrame()
    teams = sorted(TEAM_INFO)
    records = team_records_and_recent(reg)
    home, neutral, bye = _prob_matrices(teams, rt, bundle)
    standings = bracket.Standings(teams, TEAM_INFO, reg, home, neutral, n_sims, np.random.default_rng(seed))
    final, eliminated = _playoff_results(post, standings.index, home, neutral, bye)
    seeds = [standings.seeds(c) for c in CONFERENCES]
    afc, nfc = [bracket.conference_odds(s, home, bye) for s in seeds]
    if eliminated and np.any((afc + nfc)[:, eliminated] > 1e-10):
        raise ValueError("published playoff results conflict with reconstructed seeds")
    # Average the conditional joint distributions, not the product of two
    # unconditional marginals: the two conferences can share schedule draws.
    matchups = afc.T @ nfc / n_sims
    finalist = matchups.sum(axis=0) + matchups.sum(axis=1)
    champion = (matchups * neutral).sum(axis=1) + (matchups * (1 - neutral)).sum(axis=0)
    if final and not np.isclose(champion[standings.index[final["winner"]]], 1):
        raise ValueError("published champion conflicts with reconstructed bracket")
    field = np.vstack(seeds)
    playoffs = np.bincount(field.ravel(), minlength=len(teams)) / n_sims
    divisions = np.bincount(field[:, :4].ravel(), minlength=len(teams)) / n_sims
    byes = np.bincount(field[:, 0], minlength=len(teams)) / n_sims
    projections = standings.wins.mean(axis=0)

    def pct(p):
        return round(float(p) * 100, 1)

    team_rows = []
    for i in sorted(range(len(teams)), key=lambda k: (-champion[k], -finalist[k], -playoffs[k])):
        t = teams[i]
        r = rt.loc[t] if t in rt.index else {}
        off, defense = float(r.get("off_epa_per_play", 0)), float(r.get("def_epa_allowed_per_play", 0))
        team_rows.append({
            **records[t], "proj_wins": round(float(projections[i]), 1),
            "off_epa": round(off, 3), "def_epa": round(defense, 3), "net_epa": round(off - defense, 3),
            "strength": round(float(r["strength"]), 2) if "strength" in r else None,
            "qb_name": r.get("qb_name"),
            "qb_epa": round(float(r["qb_epa"]), 3) if r.get("qb_name") else None,
            "qb_cpoe": round(float(r["qb_cpoe"]), 2) if r.get("qb_name") else None,
            "make_playoffs_pct": pct(playoffs[i]), "win_div_pct": pct(divisions[i]),
            "bye_pct": pct(byes[i]), "make_big_game_pct": pct(finalist[i]),
            "win_big_game_pct": pct(champion[i]),
        })
    top_matchups = []
    for flat in np.argsort(-matchups.ravel())[:8]:
        i, j = np.unravel_index(flat, matchups.shape)
        if matchups[i, j] <= 0:
            break
        top_matchups.append(_matchup(teams[i], teams[j], 100 * matchups[i, j], neutral[i, j],
                                     records, rt, bundle if not final else None))
    favorites = [max((r for r in team_rows if r["conference"] == conf),
                     key=lambda r: finalist[standings.index[r["team"]]]) for conf in CONFERENCES]
    week_total = int((games.week == as_of_week).sum())
    week_finals = int((finals.week == as_of_week).sum())
    return {
        "season": season, "as_of_week": as_of_week,
        "week_finals": week_finals, "week_total": week_total, "week_complete": week_finals == week_total,
        "last_final": str(finals.gameday.max()) if not finals.empty and "gameday" in finals else None,
        "games_played": len(finals), "games_remaining": len(reg) - len(played),
        "postseason_played": len(post_finals), "final": final,
        "n_sims": int(n_sims), "uses_spreads": False,
        "model_variant": model.MODEL_VERSION if bundle else "fallback_linear",
        "fit_seasons": bundle.get("seasons", []) if bundle else [],
        "n_train": bundle.get("n_train") if bundle else None,
        "predicted_winner": team_rows[0], "afc_favorite": favorites[0], "nfc_favorite": favorites[1],
        "projected_matchup": top_matchups[0] if top_matchups else None, "top_matchups": top_matchups,
        "dark_horses": _dark_horses(team_rows) if not final else [], "teams": team_rows,
    }


def _dark_horses(team_rows):
    """Bubble and efficient teams outside the top three in title odds."""
    contenders = []
    for rank, r in enumerate(team_rows[3:], start=4):
        po, win, epa = r["make_playoffs_pct"], r["win_big_game_pct"], r["net_epa"]
        if po < 25 or win <= 0 or (win < 1 and epa < 0.06):
            continue
        conditional = round(100 * win / po, 1)
        reasons = [f"{conditional}% title chance if qualified"]
        if epa >= 0.06:
            reasons.append(f"Net EPA {epa:+.3f}")
        if po < 65:
            reasons.append("On the playoff bubble")
        score = epa * 40 + win * 0.6 + r["point_diff"] / 100
        contenders.append((score, {"rank": rank, "cond_win_pct": conditional,
                                   "reason": " · ".join(reasons),
                                   **{k: r[k] for k in ("team", "name", "conference", "record", "point_diff",
                                                        "net_epa", "make_playoffs_pct", "make_big_game_pct",
                                                        "win_big_game_pct")}}))
    return [d for _, d in sorted(contenders, key=lambda x: -x[0])[:5]]


def attach_preseason_comparison(current: dict, preseason: dict) -> dict:
    """Attach preseason (Week 0) odds and biggest risers/fallers onto a current Big Game forecast."""
    pre_by_team = {
        r["team"]: (idx + 1, r)
        for idx, r in enumerate(preseason.get("teams", []))
    }
    deltas = []
    for row in current.get("teams", []):
        pre_entry = pre_by_team.get(row["team"])
        if pre_entry is not None:
            pre_rank, pre_r = pre_entry
            pre_win = float(pre_r.get("win_big_game_pct", 0.0))
            pre_make = float(pre_r.get("make_big_game_pct", 0.0))
            delta = round(float(row.get("win_big_game_pct", 0.0)) - pre_win, 1)
            row["preseason_rank"] = pre_rank
            row["preseason_win_pct"] = pre_win
            row["preseason_make_pct"] = pre_make
            row["win_pct_delta"] = delta
            deltas.append({
                "team": row["team"], "name": row["name"], "record": row["record"],
                "preseason_win_pct": pre_win, "current_win_pct": float(row.get("win_big_game_pct", 0.0)),
                "win_pct_delta": delta,
            })
    risers = sorted([d for d in deltas if d["win_pct_delta"] > 0], key=lambda d: -d["win_pct_delta"])[:4]
    fallers = sorted([d for d in deltas if d["win_pct_delta"] < 0], key=lambda d: d["win_pct_delta"])[:4]
    current["preseason"] = {
        "as_of_week": preseason.get("as_of_week", 0),
        "games_played": preseason.get("games_played", 0),
        "games_remaining": preseason.get("games_remaining", 272),
        "predicted_winner": preseason.get("predicted_winner"),
        "afc_favorite": preseason.get("afc_favorite"),
        "nfc_favorite": preseason.get("nfc_favorite"),
        "projected_matchup": preseason.get("projected_matchup"),
        "biggest_risers": risers, "biggest_fallers": fallers,
    }
    return current
