"""Checks on the actual NFL seeding logic and conditional round probabilities."""

import numpy as np
import pandas as pd
import pytest

from src import bracket, ingest
from src.playoffs import TEAM_INFO


def test_equal_teams_bye_and_reseeding():
    seeds = np.arange(7)[None, :]
    home = np.full((7, 7), 0.5)
    dist = bracket.conference_odds(seeds, home, home)
    assert dist[0, 0] == pytest.approx(0.25)
    np.testing.assert_allclose(dist[0, 1:], np.full(6, 0.125))
    home = np.ones((7, 7))
    home[1, 6] = 0  # #7 upsets #2; #1 must get #7, not #5
    home[0, 6] = 0
    assert bracket.conference_odds(seeds, home, home)[0, 2] == pytest.approx(1)


def test_head_to_head_beats_conference_record_and_ties_count_half():
    teams = sorted(TEAM_INFO)
    games = pd.DataFrame([
        {"home_team": "BUF", "away_team": "MIA", "home_score": 17, "away_score": 14},
        {"home_team": "MIA", "away_team": "NE", "home_score": 40, "away_score": 0},
        {"home_team": "BUF", "away_team": "KC", "home_score": 0, "away_score": 14},
        {"home_team": "NYJ", "away_team": "NE", "home_score": 7, "away_score": 7},
    ])
    p = np.full((32, 32), 0.5)
    standings = bracket.Standings(teams, TEAM_INFO, games, p, p, 1, np.random.default_rng(41))
    assert standings.wins[0, teams.index("NYJ")] == 0.5
    assert standings._best(0, [teams.index("MIA"), teams.index("BUF")], True) == teams.index("BUF")


@pytest.mark.slow
@pytest.mark.parametrize("season", (2022, 2023, 2024, 2025))
def test_reconstruct_known_brackets_without_playoff_inputs(season):
    teams = sorted(TEAM_INFO)
    games = ingest.load_schedule(season)
    p = np.full((32, 32), 0.5)
    table = bracket.Standings(teams, TEAM_INFO, games[games.game_type == "REG"],
                              p, p, 1, np.random.default_rng(42))
    pairs = set()
    for conference in ("AFC", "NFC"):
        seeds = table.seeds(conference)[0]
        pairs.update((teams[seeds[i]], teams[seeds[7 - i]]) for i in (1, 2, 3))
    wc = games[games.game_type == "WC"]
    assert pairs == set(zip(wc.home_team, wc.away_team))
