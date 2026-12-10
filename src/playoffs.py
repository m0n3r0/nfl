"""2026 NFL Playoff & Big Game (Super Bowl) prediction engine.

Combines actual 2026 regular-season results so far with the calibrated
win-probability model (src/model.py) and latest as-of play-by-play team
efficiency ratings (src/features.py) to run a Monte Carlo simulation of:
  1. All remaining regular-season games,
  2. AFC and NFC division winners + Wild Card seeding (14-team bracket),
  3. Wild Card, Divisional, and Conference Championship rounds (higher seed hosts),
  4. The 2026 Big Game (neutral-site symmetrized win probability).

All computation runs offline (via tools/predictions_report.py or CLI); the
web layer only reads the resulting JSON artifact.
"""

from __future__ import annotations

from collections import Counter

import numpy as np
import pandas as pd

from . import features, ingest, model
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
DIVISIONS = ("East", "North", "South", "West")


def _format_record(w: int, l: int, t: int) -> str:
    return f"{w}-{l}-{t}" if t else f"{w}-{l}"


def team_records_and_recent(
    games: pd.DataFrame,
    recent_n: int = 5,
) -> dict[str, dict]:
    """Compute current W-L-T standings, scoring, streak, and latest game results."""
    reg = games.copy()
    if "game_type" in reg.columns:
        reg = reg[reg["game_type"] == "REG"]
    played = reg.dropna(subset=["home_score", "away_score"]).sort_values(
        ["week", "gameday"] if "gameday" in reg.columns else ["week"]
    )

    stats: dict[str, dict] = {}
    for team, (conf, div, name) in TEAM_INFO.items():
        stats[team] = {
            "team": team,
            "name": name,
            "conference": conf,
            "division": div,
            "wins": 0,
            "losses": 0,
            "ties": 0,
            "pf": 0,
            "pa": 0,
            "div_wins": 0,
            "div_losses": 0,
            "conf_wins": 0,
            "conf_losses": 0,
            "all_games": [],
        }

    for _, g in played.iterrows():
        ht, at = g["home_team"], g["away_team"]
        if ht not in stats or at not in stats:
            continue
        hs, as_ = int(g["home_score"]), int(g["away_score"])
        wk = int(g["week"])
        gameday = str(g["gameday"]) if "gameday" in g and pd.notna(g["gameday"]) else None

        same_conf = stats[ht]["conference"] == stats[at]["conference"]
        same_div = same_conf and (stats[ht]["division"] == stats[at]["division"])

        if hs > as_:
            h_res, a_res = "W", "L"
            stats[ht]["wins"] += 1
            stats[at]["losses"] += 1
            if same_conf:
                stats[ht]["conf_wins"] += 1
                stats[at]["conf_losses"] += 1
            if same_div:
                stats[ht]["div_wins"] += 1
                stats[at]["div_losses"] += 1
        elif as_ > hs:
            h_res, a_res = "L", "W"
            stats[at]["wins"] += 1
            stats[ht]["losses"] += 1
            if same_conf:
                stats[at]["conf_wins"] += 1
                stats[ht]["conf_losses"] += 1
            if same_div:
                stats[at]["div_wins"] += 1
                stats[ht]["div_losses"] += 1
        else:
            h_res, a_res = "T", "T"
            stats[ht]["ties"] += 1
            stats[at]["ties"] += 1

        stats[ht]["pf"] += hs
        stats[ht]["pa"] += as_
        stats[at]["pf"] += as_
        stats[at]["pa"] += hs

        stats[ht]["all_games"].append({
            "week": wk,
            "gameday": gameday,
            "opponent": at,
            "home_away": "vs",
            "team_score": hs,
            "opp_score": as_,
            "result": h_res,
        })
        stats[at]["all_games"].append({
            "week": wk,
            "gameday": gameday,
            "opponent": ht,
            "home_away": "@",
            "team_score": as_,
            "opp_score": hs,
            "result": a_res,
        })

    for team, s in stats.items():
        gp = s["wins"] + s["losses"] + s["ties"]
        s["games_played"] = gp
        s["win_pct"] = round((s["wins"] + 0.5 * s["ties"]) / gp, 4) if gp else 0.0
        s["point_diff"] = s["pf"] - s["pa"]
        s["record"] = _format_record(s["wins"], s["losses"], s["ties"])

        # Current streak (e.g. "W3", "L2", "T1", or "—")
        all_g = s.pop("all_games")
        if all_g:
            last_r = all_g[-1]["result"]
            run = 0
            for item in reversed(all_g):
                if item["result"] == last_r:
                    run += 1
                else:
                    break
            s["streak"] = f"{last_r}{run}"
            s["last_game"] = all_g[-1]
        else:
            s["streak"] = "—"
            s["last_game"] = None
        s["recent_games"] = all_g[-recent_n:]

    return stats


def _single_game_prob(
    home: str,
    away: str,
    rt: pd.DataFrame,
    bundle: dict | None,
    spread: float | None = None,
    home_rest: float = 7.0,
    away_rest: float = 7.0,
) -> float:
    """Home win probability for one game using the trained model."""
    feats = features.game_feature_row(rt, home, away, home_rest, away_rest)
    if feats is None:
        return 0.5
    epa_diff = (
        (feats["home_off_epa_pp"] - feats["away_off_epa_pp"])
        - (feats["home_def_epa_pp"] - feats["away_def_epa_pp"])
    )
    if bundle is not None and spread is not None and pd.notna(spread):
        est = bundle["with_spread"]
        cols = bundle["features_with_spread"]
        x = dict(feats, spread=float(spread))
        return float(est.predict_proba(np.array([[x[c] for c in cols]], dtype=float))[:, 1][0])
    if bundle is not None:
        est = bundle["no_spread"]
        cols = bundle["features"]
        return float(est.predict_proba(np.array([[feats[c] for c in cols]], dtype=float))[:, 1][0])
    return model._linear_fallback(epa_diff)


def matchup_win_prob(
    team_a: str,
    team_b: str,
    rt: pd.DataFrame,
    bundle: dict | None,
    neutral: bool = False,
    spread: float | None = None,
    home_rest: float = 7.0,
    away_rest: float = 7.0,
) -> float:
    """Win probability for team_a over team_b (home=team_a unless neutral=True).

    For neutral-site games (such as the Super Bowl), symmetrizes home and away
    model evaluations so home-field advantage cancels out exactly.
    """
    p_ab = _single_game_prob(
        team_a, team_b, rt, bundle,
        spread=None if neutral else spread,
        home_rest=home_rest, away_rest=away_rest,
    )
    if not neutral:
        return p_ab
    p_ba = _single_game_prob(
        team_b, team_a, rt, bundle,
        spread=None, home_rest=away_rest, away_rest=home_rest,
    )
    return float(0.5 * (p_ab + (1.0 - p_ba)))


def _build_prob_matrices(
    teams: list[str],
    rt: pd.DataFrame,
    bundle: dict | None,
) -> tuple[np.ndarray, np.ndarray]:
    """Precompute N×N home-field and neutral-site win probability matrices."""
    n = len(teams)
    p_home = np.full((n, n), 0.5, dtype=float)
    if bundle is not None and rt is not None and not rt.empty:
        est = bundle["no_spread"]
        cols = bundle["features"]
        rows = []
        pairs = []
        for i, ht in enumerate(teams):
            for j, at in enumerate(teams):
                if i == j:
                    continue
                feats = features.game_feature_row(rt, ht, at, 7.0, 7.0)
                if feats is not None:
                    rows.append([feats[c] for c in cols])
                    pairs.append((i, j))
        if rows:
            probs = est.predict_proba(np.array(rows, dtype=float))[:, 1]
            for (i, j), prob in zip(pairs, probs):
                p_home[i, j] = float(prob)
    else:
        for i, ht in enumerate(teams):
            for j, at in enumerate(teams):
                if i != j:
                    p_home[i, j] = _single_game_prob(ht, at, rt, None)

    p_neutral = 0.5 * (p_home + (1.0 - p_home.T))
    np.fill_diagonal(p_neutral, 0.5)
    return p_home, p_neutral


def _seed_conference(
    conf_indices: list[int],
    div_groups: dict[str, list[int]],
    wins_eq: np.ndarray,
    tiebreak_score: np.ndarray,
) -> list[int]:
    """Return the 7 playoff team indices [seed1..seed7] for one conference."""
    div_winners = []
    for div_teams in div_groups.values():
        best = max(div_teams, key=lambda idx: (wins_eq[idx], tiebreak_score[idx]))
        div_winners.append(best)
    div_winners.sort(key=lambda idx: (wins_eq[idx], tiebreak_score[idx]), reverse=True)

    winner_set = set(div_winners)
    wildcards = [idx for idx in conf_indices if idx not in winner_set]
    wildcards.sort(key=lambda idx: (wins_eq[idx], tiebreak_score[idx]), reverse=True)
    return div_winners + wildcards[:3]


def _sim_conference_bracket(
    seeds: list[int],
    p_home: np.ndarray,
    rng: np.random.Generator,
) -> int:
    """Simulate a 7-team NFL conference bracket; return the champion's index."""
    # Wild Card: #1 has bye; #2 hosts #7, #3 hosts #6, #4 hosts #5
    wc_pairs = [(1, 6), (2, 5), (3, 4)]  # 0-based seed positions
    wc_winners: list[tuple[int, int]] = []  # (seed_rank, team_idx)
    for hi_pos, lo_pos in wc_pairs:
        hi, lo = seeds[hi_pos], seeds[lo_pos]
        if rng.random() < p_home[hi, lo]:
            wc_winners.append((hi_pos, hi))
        else:
            wc_winners.append((lo_pos, lo))

    # Divisional: #1 hosts lowest remaining seed (largest seed_rank); other two play
    wc_winners.sort(key=lambda x: x[0])
    lowest_pos, lowest_team = wc_winners[-1]
    mid_hi_pos, mid_hi_team = wc_winners[0]
    mid_lo_pos, mid_lo_team = wc_winners[1]

    div1_winner = (0, seeds[0]) if rng.random() < p_home[seeds[0], lowest_team] else (lowest_pos, lowest_team)
    div2_winner = (mid_hi_pos, mid_hi_team) if rng.random() < p_home[mid_hi_team, mid_lo_team] else (mid_lo_pos, mid_lo_team)

    # Conference Championship: higher seed (smaller seed_rank) hosts
    if div1_winner[0] < div2_winner[0]:
        hi_team, lo_team = div1_winner[1], div2_winner[1]
    else:
        hi_team, lo_team = div2_winner[1], div1_winner[1]

    return hi_team if rng.random() < p_home[hi_team, lo_team] else lo_team


def predict_big_game(
    season: int = SCHEDULE_SEASON,
    n_sims: int = 5000,
    seed: int = 42,
    games: pd.DataFrame | None = None,
    ratings: pd.DataFrame | None = None,
    bundle: dict | None = None,
    as_of_week: int | None = None,
) -> dict:
    """Simulate the rest of the season, playoffs, and 2026 Big Game.

    Uses actual completed game results so far (or through `as_of_week` when
    specified; `as_of_week=0` runs a pure preseason simulation using only
    prior-season ratings and 0 played games), then runs `n_sims` Monte Carlo
    simulations using the trained calibrated win-probability model.
    """
    if games is None:
        games = ingest.load_schedule(season=season)
    reg = games[games["game_type"] == "REG"].copy() if "game_type" in games.columns else games.copy()
    if as_of_week is not None:
        mask_future = reg["week"] > int(as_of_week)
        reg.loc[mask_future, ["home_score", "away_score"]] = np.nan
    played = reg.dropna(subset=["home_score", "away_score"])
    unplayed = reg[reg["home_score"].isna() | reg["away_score"].isna()]

    resolved_week = int(as_of_week) if as_of_week is not None else (int(played["week"].max()) if not played.empty else 0)
    rating_week = min(18, resolved_week + 1) if resolved_week >= 1 else 1
    as_of_week = resolved_week

    if ratings is None:
        ratings = features.team_ratings_asof(season, rating_week, refresh=False)
    rt = ratings.set_index("team") if ratings is not None and not ratings.empty else pd.DataFrame()

    if bundle is None:
        bundle = model.load_model()

    records = team_records_and_recent(reg, recent_n=5)
    teams = sorted(TEAM_INFO.keys())
    idx_of = {t: i for i, t in enumerate(teams)}
    n_teams = len(teams)

    # Pairwise playoff win probability matrices (home-field & neutral-site).
    p_home, p_neutral = _build_prob_matrices(teams, rt, bundle)

    # Base wins (win=1.0, tie=0.5) and static tiebreak prior (point_diff + net EPA).
    base_wins = np.array([records[t]["wins"] + 0.5 * records[t]["ties"] for t in teams], dtype=float)
    net_epa = np.zeros(n_teams, dtype=float)
    off_epa = np.zeros(n_teams, dtype=float)
    def_epa = np.zeros(n_teams, dtype=float)
    for i, t in enumerate(teams):
        if not rt.empty and t in rt.index:
            off_epa[i] = float(rt.loc[t, "off_epa_per_play"])
            def_epa[i] = float(rt.loc[t, "def_epa_allowed_per_play"])
            net_epa[i] = off_epa[i] - def_epa[i]
    base_tb = np.array([records[t]["point_diff"] for t in teams], dtype=float) * 0.01 + net_epa

    # Remaining regular-season schedule matchups & precomputed win probabilities.
    rem_home = []
    rem_away = []
    rem_prob = []
    for _, g in unplayed.iterrows():
        ht, at = g["home_team"], g["away_team"]
        if ht not in idx_of or at not in idx_of:
            continue
        spread = g.get("spread_line")
        hr = g.get("home_rest", 7.0)
        ar = g.get("away_rest", 7.0)
        hr = 7.0 if pd.isna(hr) else float(hr)
        ar = 7.0 if pd.isna(ar) else float(ar)
        p = _single_game_prob(ht, at, rt, bundle, spread=spread, home_rest=hr, away_rest=ar)
        rem_home.append(idx_of[ht])
        rem_away.append(idx_of[at])
        rem_prob.append(p)
    rem_home_arr = np.array(rem_home, dtype=int)
    rem_away_arr = np.array(rem_away, dtype=int)
    rem_prob_arr = np.array(rem_prob, dtype=float)

    # Pre-index conference and division membership.
    conf_indices: dict[str, list[int]] = {c: [] for c in CONFERENCES}
    conf_divs: dict[str, dict[str, list[int]]] = {
        c: {d: [] for d in DIVISIONS} for c in CONFERENCES
    }
    for i, t in enumerate(teams):
        c, d, _ = TEAM_INFO[t]
        conf_indices[c].append(i)
        conf_divs[c][d].append(i)

    # Monte Carlo simulation accumulators.
    rng = np.random.default_rng(seed)
    total_wins = np.zeros(n_teams, dtype=float)
    playoff_ct = np.zeros(n_teams, dtype=int)
    div_ct = np.zeros(n_teams, dtype=int)
    bye_ct = np.zeros(n_teams, dtype=int)
    finalist_ct = np.zeros(n_teams, dtype=int)
    champ_ct = np.zeros(n_teams, dtype=int)
    matchup_ct: Counter[tuple[int, int]] = Counter()

    # Vectorize the remaining regular-season draws up front.
    n_rem = len(rem_prob_arr)
    if n_rem > 0:
        reg_draws = rng.random((n_sims, n_rem)) < rem_prob_arr[None, :]
    else:
        reg_draws = np.empty((n_sims, 0), dtype=bool)

    for s in range(n_sims):
        sim_wins = base_wins.copy()
        if n_rem > 0:
            home_won = reg_draws[s]
            np.add.at(sim_wins, rem_home_arr[home_won], 1.0)
            np.add.at(sim_wins, rem_away_arr[~home_won], 1.0)
        total_wins += sim_wins

        # Tiny random tiebreak jitter for exact ties in simulated seasons.
        tb = base_tb + rng.uniform(-1e-4, 1e-4, size=n_teams)

        afc_seeds = _seed_conference(conf_indices["AFC"], conf_divs["AFC"], sim_wins, tb)
        nfc_seeds = _seed_conference(conf_indices["NFC"], conf_divs["NFC"], sim_wins, tb)

        for seeds in (afc_seeds, nfc_seeds):
            bye_ct[seeds[0]] += 1
            for k in range(4):
                div_ct[seeds[k]] += 1
            for t_idx in seeds:
                playoff_ct[t_idx] += 1

        afc_champ = _sim_conference_bracket(afc_seeds, p_home, rng)
        nfc_champ = _sim_conference_bracket(nfc_seeds, p_home, rng)
        finalist_ct[afc_champ] += 1
        finalist_ct[nfc_champ] += 1
        matchup_ct[(afc_champ, nfc_champ)] += 1

        # Big Game: neutral site!
        winner = afc_champ if rng.random() < p_neutral[afc_champ, nfc_champ] else nfc_champ
        champ_ct[winner] += 1

    # Assemble team rows.
    team_rows = []
    for i, t in enumerate(teams):
        rec = records[t]
        team_rows.append({
            "team": t,
            "name": rec["name"],
            "conference": rec["conference"],
            "division": rec["division"],
            "wins": rec["wins"],
            "losses": rec["losses"],
            "ties": rec["ties"],
            "record": rec["record"],
            "win_pct": rec["win_pct"],
            "pf": rec["pf"],
            "pa": rec["pa"],
            "point_diff": rec["point_diff"],
            "streak": rec["streak"],
            "proj_wins": round(float(total_wins[i] / n_sims), 1),
            "off_epa": round(float(off_epa[i]), 3),
            "def_epa": round(float(def_epa[i]), 3),
            "net_epa": round(float(net_epa[i]), 3),
            "make_playoffs_pct": round(float(playoff_ct[i] * 100.0 / n_sims), 1),
            "win_div_pct": round(float(div_ct[i] * 100.0 / n_sims), 1),
            "bye_pct": round(float(bye_ct[i] * 100.0 / n_sims), 1),
            "make_big_game_pct": round(float(finalist_ct[i] * 100.0 / n_sims), 1),
            "win_big_game_pct": round(float(champ_ct[i] * 100.0 / n_sims), 1),
            "last_game": rec["last_game"],
            "recent_games": rec["recent_games"],
        })

    team_rows.sort(
        key=lambda r: (
            r["win_big_game_pct"],
            r["make_big_game_pct"],
            r["make_playoffs_pct"],
            r["proj_wins"],
            r["net_epa"],
        ),
        reverse=True,
    )

    # Top Big Game matchups.
    top_matchups = []
    for (afc_i, nfc_i), cnt in matchup_ct.most_common(8):
        afc_t, nfc_t = teams[afc_i], teams[nfc_i]
        afc_p = float(p_neutral[afc_i, nfc_i])
        nfc_p = 1.0 - afc_p
        top_matchups.append({
            "afc_team": afc_t,
            "afc_name": TEAM_INFO[afc_t][2],
            "afc_record": records[afc_t]["record"],
            "nfc_team": nfc_t,
            "nfc_name": TEAM_INFO[nfc_t][2],
            "nfc_record": records[nfc_t]["record"],
            "matchup_pct": round(cnt * 100.0 / n_sims, 1),
            "afc_win_prob": round(afc_p * 100.0, 1),
            "nfc_win_prob": round(nfc_p * 100.0, 1),
            "favored": afc_t if afc_p >= 0.5 else nfc_t,
            "favored_name": TEAM_INFO[afc_t][2] if afc_p >= 0.5 else TEAM_INFO[nfc_t][2],
        })

    afc_teams = [r for r in team_rows if r["conference"] == "AFC"]
    nfc_teams = [r for r in team_rows if r["conference"] == "NFC"]
    afc_fav = max(afc_teams, key=lambda r: (r["make_big_game_pct"], r["win_big_game_pct"]))
    nfc_fav = max(nfc_teams, key=lambda r: (r["make_big_game_pct"], r["win_big_game_pct"]))
    predicted_winner = team_rows[0]

    # Dark horse contenders: non-top-3 favorites with real playoff odds (>=25%)
    # and strong underlying efficiency (Net EPA > 0.05) or notable title upside (>=1%).
    # Ranked by a blend of Net EPA strength + title probability so dangerous
    # lower-record/bubble teams (high EPA despite fewer wins) surface clearly.
    dark_horses: list[tuple[float, dict]] = []
    for rank, r in enumerate(team_rows[3:], start=4):
        po_pct = float(r["make_playoffs_pct"])
        win_pct = float(r["win_big_game_pct"])
        make_pct = float(r["make_big_game_pct"])
        epa = float(r["net_epa"])
        pd_val = int(r["point_diff"])
        if po_pct < 25.0:
            continue
        if win_pct < 1.0 and epa < 0.06:
            continue
        # Conditional Big Game win % given they make the playoffs.
        cond_win = round((win_pct / max(po_pct, 1.0)) * 100.0, 1)
        reasons = []
        if epa >= 0.10:
            reasons.append(f"Elite Net EPA ({epa:+.3f}) outpaces record ({r['record']})")
        elif epa >= 0.06:
            reasons.append(f"Strong Net EPA ({epa:+.3f}) & {pd_val:+d} PD")
        if po_pct < 65.0 and epa >= 0.07:
            reasons.append(f"Dangerous bubble team ({po_pct}% PO)")
        elif make_pct >= 10.0:
            reasons.append(f"{make_pct}% chance to crash the Big Game")
        if not reasons:
            reasons.append(f"{make_pct}% Big Game odds ({cond_win}% if in playoffs)")
        dh_score = epa * 40.0 + win_pct * 0.6 + (pd_val / 100.0)
        dark_horses.append((dh_score, {
            "rank": rank,
            "team": r["team"],
            "name": r["name"],
            "conference": r["conference"],
            "record": r["record"],
            "point_diff": pd_val,
            "net_epa": epa,
            "make_playoffs_pct": po_pct,
            "make_big_game_pct": make_pct,
            "win_big_game_pct": win_pct,
            "cond_win_pct": cond_win,
            "reason": " · ".join(reasons),
        }))
    dark_horses.sort(key=lambda x: -x[0])
    dark_horses_out = [d for _, d in dark_horses[:5]]

    return {
        "season": season,
        "as_of_week": as_of_week,
        "games_played": int(len(played)),
        "games_remaining": int(len(unplayed)),
        "n_sims": int(n_sims),
        "model_variant": "calibrated_no_spread_neutral" if bundle is not None else "fallback_linear",
        "predicted_winner": predicted_winner,
        "afc_favorite": afc_fav,
        "nfc_favorite": nfc_fav,
        "projected_matchup": top_matchups[0] if top_matchups else None,
        "top_matchups": top_matchups,
        "dark_horses": dark_horses_out,
        "teams": team_rows,
    }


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
                "team": row["team"],
                "name": row["name"],
                "record": row["record"],
                "preseason_win_pct": pre_win,
                "current_win_pct": float(row.get("win_big_game_pct", 0.0)),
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
        "biggest_risers": risers,
        "biggest_fallers": fallers,
    }
    return current
