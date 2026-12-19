"""Tests for the greedy lineup optimizer (issue #22: previously untested)."""

from __future__ import annotations

import pandas as pd
import pytest

from src.lineup import LINEUP_TEMPLATE, lineup_total, optimize_lineup


def ranked(*rows: tuple[str, str, float]) -> pd.DataFrame:
    """rows: (player_id, position, points) -> a scored table like scoring produces."""
    return pd.DataFrame([
        {"player_id": pid, "player_display_name": f"Player {pid}", "position": pos,
         "recent_team": "TB", "fantasy_points": points}
        for pid, pos, points in rows
    ])


def test_fills_the_standard_template_best_available():
    pool = ranked(
        ("p1", "QB", 25), ("p2", "QB", 10),
        ("p3", "RB", 30), ("p4", "RB", 20), ("p5", "RB", 5),
        ("p6", "WR", 28), ("p7", "WR", 15), ("p8", "WR", 12),
        ("p9", "TE", 22), ("p10", "K", 12), ("p11", "DEF", 15),
    )
    lineup = optimize_lineup(pool)

    assert {slot: len(picks) for slot, picks in lineup.items()} == {
        slot: spec["n"] for slot, spec in LINEUP_TEMPLATE.items()
    }
    assert [p["player"] for p in lineup["QB"]] == ["Player p1"]
    assert [p["player"] for p in lineup["RB"]] == ["Player p3", "Player p4"]
    assert [p["player"] for p in lineup["WR"]] == ["Player p6", "Player p7"]
    assert [p["player"] for p in lineup["TE"]] == ["Player p9"]
    # FLEX takes the best remaining skill player (TE p9 is used; WR p8 / RB p5 remain)
    assert {p["player"] for p in lineup["FLEX"]} & {"Player p8", "Player p5"}
    assert [p["player"] for p in lineup["K"]] == ["Player p10"]
    assert [p["player"] for p in lineup["DEF"]] == ["Player p11"]
    assert lineup_total(lineup) == sum(p["points"] for picks in lineup.values() for p in picks)


def test_never_reuses_a_player_across_slots():
    pool = ranked(
        ("p1", "QB", 30), ("p2", "RB", 29), ("p3", "RB", 28),
        ("p4", "WR", 27), ("p5", "TE", 26), ("p6", "K", 20), ("p7", "DEF", 19),
    )
    lineup = optimize_lineup(pool)
    names = [p["player"] for picks in lineup.values() for p in picks]
    assert len(names) == len(set(names))
    assert set(names) == {f"Player {pid}" for pid in pool["player_id"]}


def test_flex_can_be_a_rb_wr_or_te_and_skills_only():
    pool = ranked(
        ("p1", "QB", 40), ("p2", "RB", 35), ("p3", "RB", 34),
        ("p4", "WR", 33), ("p5", "WR", 32), ("p6", "WR", 31),
        ("p7", "TE", 30), ("p8", "K", 10), ("p9", "DEF", 10),
    )
    lineup = optimize_lineup(pool)
    flex_positions = {p["position"] for p in lineup["FLEX"]}
    assert flex_positions <= {"RB", "WR", "TE"}
    assert len(lineup["FLEX"]) == 1
    # The flex carries the best skill player not already starting.
    started = {p["player"] for slot in ("RB", "WR", "TE") for p in lineup[slot]}
    assert lineup["FLEX"][0]["player"] not in started


def test_zero_scoring_kickers_and_defense_leave_slots_empty_not_fabricated():
    # The nflverse player table scores K/DEF as 0; the optimizer must not
    # pretend those are startable picks.
    pool = ranked(
        ("p1", "QB", 20), ("p2", "RB", 15), ("p3", "WR", 14),
        ("p4", "TE", 13), ("p5", "K", 0), ("p6", "DEF", 0),
    )
    lineup = optimize_lineup(pool)
    assert lineup["K"] == []
    assert lineup["DEF"] == []


def test_short_pool_leaves_missing_slots_empty():
    pool = ranked(("p1", "QB", 20), ("p2", "RB", 15))
    lineup = optimize_lineup(pool)
    assert len(lineup["QB"]) == 1
    assert len(lineup["RB"]) == 1
    assert lineup["WR"] == []
    assert lineup["TE"] == []
    assert lineup["FLEX"] == []


def test_ties_are_deterministic():
    pool = ranked(
        ("p1", "QB", 20), ("p2", "QB", 20), ("p3", "RB", 18), ("p4", "RB", 18),
        ("p5", "WR", 17), ("p6", "WR", 17), ("p7", "TE", 16),
        ("p8", "K", 10), ("p9", "DEF", 10),
    )
    first = optimize_lineup(pool)
    second = optimize_lineup(pool)
    assert first == second
    # The lower player_id wins an exact tie (documented ordering).
    assert [p["player"] for p in first["QB"]] == ["Player p1"]


def test_missing_points_column_raises():
    with pytest.raises(KeyError, match="fantasy_points"):
        optimize_lineup(pd.DataFrame([{"player_id": "1", "position": "QB"}]))
