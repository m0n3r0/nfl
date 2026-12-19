"""Tests for the 2026 projection corpus, projections, and analysis.

These run against the real cached nflverse corpus, so they double as a smoke
test that the pipeline assembles and produces sane numbers. Ensure
`python cli.py corpus` (or the relevant ingest) has populated data/raw first.
"""

import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import corpus, projections, analysis  # noqa: E402
from src.config import STATS_SEASON, league_preset  # noqa: E402

# Runs against the real cached nflverse corpus -> slow. CI nightly, not every push.
# See issue #25.
pytestmark = pytest.mark.slow


def _corpus():
    # Build with the league's scoring preset (FP_SCORING), not a hardcoded one.
    return corpus.build(preset=league_preset())


def test_corpus_assembles():
    c = _corpus()
    assert c["weekly_history"].shape[0] > 50000
    assert c["schedule_2026"]["week"].max() >= 17  # full 2026 regular season
    assert c["depth_roles"].shape[0] > 1000
    # team defense has one row per team
    assert c["team_defense"].shape[0] >= 30


def test_projections_sane():
    c = _corpus()
    proj = projections.project_players(c)
    # no duplicate player rows after dedup
    assert proj["player_id"].is_unique
    # top projection is positive and within a believable range
    top = proj.iloc[0]
    assert 5 < top["proj_ppg"] < 40
    assert top["proj_total"] > 0
    # role_share is in (0, 1]
    assert (proj["role_share"] > 0).all()
    assert (proj["role_share"] <= 1.0).all()


def test_matchups_week1():
    c = _corpus()
    board = analysis.weekly_matchups(c, week=1, preset=league_preset(), top_n=10)
    assert board.shape[0] == 10
    assert "opponent" in board.columns
    assert (board["proj_week"] > 0).all()


def test_bye_week_zeroes_and_excludes():
    c = _corpus()
    sched = c["schedule_2026"]
    bye_week = 6  # 2026 regular-season bye weeks span 5-11, 13, 14
    playing = set(sched[sched["week"] == bye_week]["team"])
    assert 22 <= len(playing) <= 30  # sanity: real bye week, not a full slate

    proj = projections.project_for_week(c, week=bye_week)
    assert proj.loc[~proj["last_team"].isin(playing), "on_bye"].all()
    assert (proj.loc[proj["on_bye"], "proj_week"] == 0.0).all()
    assert (proj.loc[~proj["on_bye"], "proj_week"] > 0.0).any()

    board = analysis.weekly_matchups(c, week=bye_week, preset=league_preset(), top_n=50)
    assert board["last_team"].isin(playing).all()


def test_consistency_skill_only():
    c = _corpus()
    cons = analysis.consistency(c, preset=league_preset())
    # punters etc. excluded
    assert not cons["position"].isin(["P", "K", "LS"]).any()
    # CV is finite and positive
    assert (cons["cv"] > 0).all()


if __name__ == "__main__":
    test_corpus_assembles()
    test_projections_sane()
    test_matchups_week1()
    test_consistency_skill_only()
    print("All projection tests passed.")


def test_analysis_rejects_a_preset_that_does_not_match_the_corpus():
    """Issue #23: the preset used to be ignored silently."""
    c = _corpus()
    with pytest.raises(ValueError, match="rebuild the corpus"):
        analysis.consistency(c, preset="ppr")
    with pytest.raises(ValueError, match="rebuild the corpus"):
        analysis.weekly_matchups(c, week=1, preset="half-ppr")
