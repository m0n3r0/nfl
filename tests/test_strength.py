"""Small, offline regression tests for the forward-only forecasting state."""

import pandas as pd
import pytest

from src import strength


def _games():
    return pd.DataFrame([
        ("a", 2025, 18, "REG", "BUF", "MIA", 32, 16, "Home"),
        ("b", 2025, 19, "WC", "MIA", "BUF", 10, 21, "Home"),
        ("c", 2026, 1, "REG", "BUF", "MIA", None, None, "Home"),
    ], columns=["game_id", "season", "week", "game_type", "home_team", "away_team",
                "home_score", "away_score", "location"])


def _passers():
    return pd.DataFrame([
        ("a", "BUF", "p1", "First QB", 28, 2, 9, 4),
        ("a", "BUF", "p2", "Second QB", 1, 0, -2, -20),
        ("b", "BUF", "p2", "Second QB", 18, 2, -5, -3),
        ("c", "BUF", "p3", "Unplayed QB", 40, 1, 200, 10),
    ], columns=strength.QB_COLS)


def test_scores_and_qb_are_strictly_prior_and_unplayed_games_do_not_update():
    states = strength.snapshots(_games(), _passers())
    assert states[2025, 18].strength.eq(0).all()
    assert states[2025, 18].qb_name.isna().all()
    before = states[2025, 19].set_index("team").loc["BUF"]
    assert before.strength > 0
    assert before.qb_name == "First QB"
    assert before.qb_epa == pytest.approx(9 / (150 + 30))
    after = states[2025, 20].set_index("team").loc["BUF"]
    assert after.strength > before.strength
    assert after.qb_name == "Second QB"
    assert after.qb_epa == pytest.approx(-7 / (150 + 21))
    preseason = states[2026, 1].set_index("team").loc["BUF"]
    assert 0 < preseason.strength < after.strength
    assert after.qb_epa < preseason.qb_epa < 0
    pd.testing.assert_frame_equal(states[2026, 1], states[2026, 2])


def test_changing_target_week_scores_or_player_lines_never_changes_its_forecast_inputs():
    games, qbs = _games(), _passers()
    first = strength.snapshots(games, qbs)
    games.loc[1, "home_score"] = 49
    qbs.loc[2, "passing_epa"] = 35
    second = strength.snapshots(games, qbs)
    pd.testing.assert_frame_equal(first[2025, 19], second[2025, 19])
    assert not first[2025, 20].equals(second[2025, 20])


def test_neutral_equal_margin_has_no_home_adjustment():
    games = _games().iloc[:1].copy()
    games.loc[0, ["game_type", "away_score"]] = ["SB", 32]
    assert strength.snapshots(games, _passers())[2025, 19].strength.eq(0).all()
    games.loc[0, "game_type"] = "REG"
    assert strength.snapshots(games, _passers())[2025, 19].strength.ne(0).all()


def test_asof_names_the_missing_season_instead_of_raising_max_value_error(monkeypatch):
    monkeypatch.setattr(strength, "_history", lambda seasons, versions: {})
    monkeypatch.setattr(strength.ingest, "RAW_DIR", __import__("pathlib").Path("/nonexistent-raw"))
    with pytest.raises(KeyError, match=r"no strength snapshots for season 2026"):
        strength.asof(2026, 1)
