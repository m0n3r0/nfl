"""Hermetic unit tests for src/playoffs.py (standings, latest results, Big Game simulation)."""

import pandas as pd
import pytest

from src import playoffs


def _synthetic_ratings() -> pd.DataFrame:
    rows = []
    for i, team in enumerate(sorted(playoffs.TEAM_INFO)):
        # Give SF and BUF strong positive EPA, others graduated
        off = 0.25 if team in ("SF", "BUF") else (-0.10 + (i % 8) * 0.03)
        deff = -0.10 if team in ("SF", "BUF") else (0.05 - (i % 6) * 0.02)
        rows.append({
            "team": team,
            "off_plays": 600,
            "off_epa_per_play": off,
            "def_epa_allowed_per_play": deff,
            "off_rz_td_rate": 0.65 if team in ("SF", "BUF") else 0.50,
            "off_3d_epa_per_play": off,
            "off_pass_epa": off * 350,
            "off_rush_epa": off * 250,
        })
    return pd.DataFrame(rows)


def _synthetic_schedule() -> pd.DataFrame:
    """Small synthetic schedule with played and unplayed games across divisions."""
    games = []
    teams = sorted(playoffs.TEAM_INFO)
    # 2 played weeks + 1 unplayed week so every team has games
    for wk in (1, 2, 3):
        for i in range(0, len(teams), 2):
            ht, at = teams[i], teams[i + 1]
            if wk <= 2:
                # Favor SF and BUF so they lead standings
                if ht in ("SF", "BUF"):
                    hs, as_ = 31, 14
                elif at in ("SF", "BUF"):
                    hs, as_ = 10, 28
                else:
                    hs, as_ = (24, 17) if (i + wk) % 2 == 0 else (13, 20)
            else:
                hs, as_ = None, None
            games.append({
                "season": 2026,
                "game_type": "REG",
                "week": wk,
                "gameday": f"2026-09-{10 + wk * 7:02d}",
                "home_team": ht,
                "away_team": at,
                "home_score": hs,
                "away_score": as_,
                "spread_line": None,
                "home_rest": 7,
                "away_rest": 7,
            })
    return pd.DataFrame(games)


def test_team_records_and_recent_tracks_scores_and_streaks():
    sched = _synthetic_schedule()
    recs = playoffs.team_records_and_recent(sched, recent_n=5)
    assert len(recs) == 32
    assert recs["SF"]["wins"] == 2 and recs["SF"]["losses"] == 0
    assert recs["SF"]["record"] == "2-0"
    assert recs["SF"]["streak"] == "W2"
    assert recs["SF"]["point_diff"] > 0
    assert len(recs["SF"]["recent_games"]) == 2
    assert recs["SF"]["last_game"]["week"] == 2
    assert recs["SF"]["last_game"]["result"] == "W"


def test_neutral_matchup_prob_is_exact_complement():
    rt = _synthetic_ratings().set_index("team")
    p_ab = playoffs.matchup_win_prob("BUF", "SF", rt, bundle=None, neutral=True)
    p_ba = playoffs.matchup_win_prob("SF", "BUF", rt, bundle=None, neutral=True)
    assert abs((p_ab + p_ba) - 1.0) < 1e-9
    p_dom = playoffs.matchup_win_prob("SF", "ARI", rt, bundle=None, neutral=True)
    assert p_dom > 0.5


def test_predict_big_game_simulation_invariants():
    sched = _synthetic_schedule()
    ratings = _synthetic_ratings()
    bg = playoffs.predict_big_game(
        season=2026, n_sims=400, seed=7, games=sched, ratings=ratings, bundle=None
    )
    assert bg["season"] == 2026
    assert bg["as_of_week"] == 2
    assert bg["games_played"] == 32
    assert bg["games_remaining"] == 16
    assert len(bg["teams"]) == 32

    # Conference finalist odds sum to ~100% per conference; champion odds sum to ~100%
    afc_final = sum(t["make_big_game_pct"] for t in bg["teams"] if t["conference"] == "AFC")
    nfc_final = sum(t["make_big_game_pct"] for t in bg["teams"] if t["conference"] == "NFC")
    total_win = sum(t["win_big_game_pct"] for t in bg["teams"])
    assert 98.0 <= afc_final <= 102.0
    assert 98.0 <= nfc_final <= 102.0
    assert 98.0 <= total_win <= 102.0

    # Projected matchup has valid AFC vs NFC teams and neutral probs summing to 100%
    pm = bg["projected_matchup"]
    assert pm is not None
    assert playoffs.TEAM_INFO[pm["afc_team"]][0] == "AFC"
    assert playoffs.TEAM_INFO[pm["nfc_team"]][0] == "NFC"
    assert abs((pm["afc_win_prob"] + pm["nfc_win_prob"]) - 100.0) <= 0.2

    # Deterministic given same seed
    bg2 = playoffs.predict_big_game(
        season=2026, n_sims=400, seed=7, games=sched, ratings=ratings, bundle=None
    )
    assert bg["predicted_winner"]["team"] == bg2["predicted_winner"]["team"]
    assert bg["predicted_winner"]["win_big_game_pct"] == bg2["predicted_winner"]["win_big_game_pct"]
