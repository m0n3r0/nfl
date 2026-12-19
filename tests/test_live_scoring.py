"""Accuracy gate: live scoring must match Yahoo exactly.

Golden fixtures are real ESPN week-10 summaries (trimmed) + Yahoo's own
final points for our week-10 roster, captured 2026-11-20. The engine was
validated 15/15 against these before going live; this suite freezes that.
Synthetic cases cover events week 10 didn't contain (safeties, blocks,
return TDs, failed 2pt, DEF points-allowed tiers).
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.live_scoring import (  # noqa: E402
    _count_block_kicks, compute_game, def_key_for, def_points,
    defensive_points_allowed, fg_tier_points, load_scoring, norm_name,
    offense_points, parse_game, play_extras,
)

FIX = Path(__file__).parent / "fixtures" / "live_scoring"
GAMES = ["sf-dal", "car-no", "min-gb", "jax-ten", "pit-cin", "was-nyg",
         "buf-nyj", "lac-bal"]


@pytest.fixture(scope="module")
def scoring():
    return load_scoring()


@pytest.fixture(scope="module")
def computed(scoring):
    out = {}
    for slug in GAMES:
        summary = json.loads((FIX / f"{slug}.json").read_text())
        out[slug] = (compute_game(summary, scoring), parse_game(summary))
    return out


def test_week10_matches_yahoo_for_every_roster_player(computed):
    """THE requirement: computed points == Yahoo's own finals, all 15."""
    finals = json.loads((FIX / "yahoo-week10-finals.json").read_text())
    checked = 0
    for r in finals["rows"]:
        if r["fanPts"] in ("Bye", ""):
            continue
        yahoo = float(r["fanPts"])
        key = norm_name(r["name"])
        found = None
        if r["position"] == "DEF":
            for pts, g in computed.values():
                k = def_key_for(r["name"], r["team"], g["teams"])
                if k and k in pts:
                    found = pts[k]
                    break
        else:
            for pts, _g in computed.values():
                if key in pts:
                    found = pts[key]
                    break
        if found is None:
            assert yahoo == 0.0, f"{r['name']} missing from ESPN boxscores"
            found = 0.0  # DNP (IR / inactive)
        assert found == pytest.approx(yahoo, abs=0.005), (
            f"{r['name']}: yahoo {yahoo} != computed {found}")
        checked += 1
    assert checked == 15


def test_two_point_conversion_credits_passer_and_receiver(computed):
    pts, _ = computed["sf-dal"]
    # Purdy->McCaffrey 2pt after the 66-yd TD: both +2 (Yahoo 31.66/44.30)
    assert pts["brock purdy"] == 31.66
    assert pts["christian mccaffrey"] == 44.30


def test_failed_two_point_never_counts(computed):
    pts, _ = computed["sf-dal"]
    # Prescott: 343/25 + 5*4 - 1 + 7/10 = 33.42, +2 for his SUCCESSFUL
    # 2pt run after the Lamb TD; the FAILED 2pt pass after the Pickens TD
    # must not count -> 35.42.
    assert pts["dak prescott"] == 35.42


def test_def_includes_points_allowed_tier_and_events(computed):
    pts, _ = computed["pit-cin"]
    assert pts["DEF:PIT"] == -3.0  # Yahoo's Steelers final


def test_kicker_fg_tiers_from_scoring_plays(computed):
    pts, _ = computed["buf-nyj"]
    assert pts["jason sanders"] == 14.0  # Yahoo's Sanders final


def test_norm_name_strips_suffixes_and_punctuation():
    assert norm_name("Deebo Samuel Sr.") == norm_name("Deebo Samuel")
    assert norm_name("Amon-Ra St. Brown") == "amon ra st brown"
    assert norm_name("Christian McCaffrey") == "christian mccaffrey"


def test_def_key_matches_mascot_and_alias():
    teams = {"PIT": "Pittsburgh Steelers", "WSH": "Washington Commanders"}
    assert def_key_for("Steelers", "Pit", teams) == "DEF:PIT"
    assert def_key_for("Commanders", "Was", teams) == "DEF:WSH"
    assert def_key_for("Bears", "Chi", teams) is None  # not in this game


def test_fg_tier_boundaries(scoring):
    assert fg_tier_points(19, scoring) == 3
    assert fg_tier_points(20, scoring) == 3
    assert fg_tier_points(39, scoring) == 3
    assert fg_tier_points(40, scoring) == 4
    assert fg_tier_points(49, scoring) == 4
    assert fg_tier_points(50, scoring) == 5
    assert fg_tier_points(63, scoring) == 5


def _game(players=None, team_stats=None, scores=None, plays=None,
          block_kicks=None):
    return {"players": players or {}, "team_stats": team_stats or {},
            "scores": scores or {"A": 0, "B": 0},
            "scoring_plays": plays or [],
            "block_kicks": block_kicks or {},
            "teams": {"A": "Team A", "B": "Team B"}}


def test_def_pick_six_excluded_from_points_allowed(scoring):
    """Week-11 MIN@SF: SF's pick-six (7 pts) is not charged to MIN's DEF.

    Yahoo gave the Vikings DEF 0 (allowed 28 -> -1 tier + 1 sack = 0),
    not -3 (raw 35 -> -4 tier + 1 sack). Regression for the 2026-11-24
    Otto-matic Win! -3.0 reconciliation delta.
    """
    g = json.loads((FIX / "min-sf-week11.json").read_text())
    assert defensive_points_allowed("MIN", g) == 28
    assert def_points("MIN", g, scoring) == 0.0


def test_def_safety_block_and_return_td(scoring):
    plays = [
        {"text": "Safety", "type": {"text": "Safety"},
         "team": {"abbreviation": "A"}},
        {"text": "Blocked Punt", "type": {"text": "Blocked Punt"},
         "team": {"abbreviation": "A"}},
    ]
    players = {"returner": {"display": "Returner", "team": "A", "cats": {
        "puntReturns": {"TD": "1"}}}}
    g = _game(players=players, scores={"A": 10, "B": 24}, plays=plays)
    # return TD 6 + safety 2 + block 2 + points allowed 21-27 -> 0
    assert def_points("A", g, scoring) == 10.0


def test_def_sacks_use_opponent_team_stat_when_player_boxscore_omits_them(scoring):
    """Week-12 CHI@DET: ESPN lists 0 sacks for every Bears player, but DET's
    team line is 1-10 and Yahoo credits CHI with 1 sack (PA 33 -> -1,
    INT 1 -> +2, sack 1 -> +1 = 2.00). Never ship the 1.00 again."""
    players = {"defender": {"display": "Defender", "team": "A", "cats": {
        "defensive": {"SACKS": "0"}, "interceptions": {"INT": "1"}}}}
    plays = [
        {"type": {"text": "Rushing Touchdown"}, "text": "TD",
         "team": {"abbreviation": "B"}, "awayScore": 0, "homeScore": 10},
        {"type": {"text": "Rushing Touchdown"}, "text": "TD",
         "team": {"abbreviation": "A"}, "awayScore": 10, "homeScore": 10},
        {"type": {"text": "Safety"}, "text": "Safety",
         "team": {"abbreviation": "B"}, "awayScore": 10, "homeScore": 12},
    ]
    g = _game(players=players, scores={"A": 39, "B": 35}, plays=plays,
              team_stats={"B": {"sacksYardsLost": "1-10", "fumblesLost": "0"}})
    assert defensive_points_allowed("A", g) == 33
    assert def_points("A", g, scoring) == 2.0


def test_def_team_sack_stat_overrides_player_sum(scoring):
    players = {"defender": {"display": "Defender", "team": "A", "cats": {
        "defensive": {"SACKS": "2"}}}}
    g = _game(players=players, team_stats={"B": {"sacksYardsLost": "3-20"}},
              scores={"A": 10, "B": 6})
    # 3 sacks (team stat) -> 3, not the 2 summed from the player row.
    assert def_points("A", g, scoring) == 10.0


def test_def_malformed_team_sack_stat_falls_back_to_players(scoring):
    players = {"defender": {"display": "Defender", "team": "A", "cats": {
        "defensive": {"SACKS": "2"}}}}
    g = _game(players=players, team_stats={"B": {"sacksYardsLost": "n/a"}},
              scores={"A": 10, "B": 6})
    assert def_points("A", g, scoring) == 9.0


def test_def_fumble_recovery_and_int(scoring):
    players = {"defender": {"display": "Defender", "team": "A", "cats": {
        "defensive": {"SACKS": "2"}, "interceptions": {"INT": "1"}}}}
    g = _game(players=players,
              team_stats={"B": {"fumblesLost": "1"}},
              scores={"A": 17, "B": 6})
    # sacks 2*1 + INT 2 + fum rec 2 + allowed 1-6 -> 7
    assert def_points("A", g, scoring) == 13.0


def test_offense_fumbles_returns_and_2pt(scoring):
    cats = {"passing": {"YDS": "250", "TD": "2", "INT": "1"},
            "rushing": {"YDS": "30", "TD": "1"},
            "receiving": {"REC": "4", "YDS": "40", "TD": "1"},
            "fumbles": {"LOST": "1"},
            "kickReturns": {"TD": "1"}}
    # 10 + 8 - 1 + 3 + 6 + 2 + 4 + 6 - 2 + 6 + 2(2pt) = 44
    assert offense_points(cats, scoring, two_pt=1) == 44.0


def test_play_extras_failed_conversion_ignored():
    g = _game(plays=[
        {"text": "X 1 Yd pass from Y (Two-Point Pass Conversion Failed)",
         "type": {"text": "Passing Touchdown"}, "team": {"abbreviation": "A"}},
        {"text": "X 1 Yd pass from Y (Y Pass to X for Two-Point Conversion)",
         "type": {"text": "Passing Touchdown"}, "team": {"abbreviation": "A"}},
        {"text": "Z 2 Yd Rush (Z Run for Two-Point Conversion)",
         "type": {"text": "Rushing Touchdown"}, "team": {"abbreviation": "A"}},
    ])
    extras = play_extras(g)
    assert extras["two_pt"] == {"y": 1, "x": 1, "z": 1}


def test_count_block_kicks_ignores_illegal_block_penalty():
    """Only real blocked kicks/punts score for the DEF; an 'Illegal Block
    Above the Waist' penalty on a punt is not a blocked kick (regression:
    the first detector counted MIN's punt penalty as a block)."""
    summary = {
        "header": {"competitions": [{"competitors": [
            {"team": {"id": "5", "abbreviation": "CLE"}},
            {"team": {"id": "1", "abbreviation": "ATL"}},
            {"team": {"id": "26", "abbreviation": "SEA"}},
            {"team": {"id": "19", "abbreviation": "NYG"}},
            {"team": {"id": "16", "abbreviation": "MIN"}},
        ]}]},
        "drives": {"previous": [{"plays": [
            {"type": {"text": "Blocked Punt"},
             "text": "J.Stout punt is BLOCKED by I.Charles, "
                     "RECOVERED by SEA-I.Charles at NYG 32",
             "teamParticipants": [
                 {"type": "defense", "team": {"$ref": "https://x/teams/26/"}},
                 {"type": "offense", "team": {"$ref": "https://x/teams/19/"}},
             ]},
            {"type": {"text": "Punt"},
             "text": "M.Wishnowsky punts 46 yards to MIN 19. PENALTY on "
                     "MIN-B.Murphy, Illegal Block Above the Waist, 9 yards",
             "teamParticipants": [
                 {"type": "offense", "team": {"$ref": "https://x/teams/17/"}},
                 {"type": "defense", "team": {"$ref": "https://x/teams/16/"}},
             ]},
            {"type": "Passing Touchdown",
             "text": "Touchdown. J.Moody extra point is Blocked (S.Kamara). "
                     "A.Huntington recovered the blocked kick.",
             "pointAfterAttempt": {"text": "Blocked PAT"},
             "teamParticipants": [
                 {"type": "offense", "team": {"$ref": "https://x/teams/1/"}},
                 {"type": "defense", "team": {"$ref": "https://x/teams/5/"}},
             ]},
        ]}]},
    }
    scores = {"CLE": 0, "ATL": 0, "SEA": 0, "NYG": 0, "MIN": 0}
    assert _count_block_kicks(summary, scores) == {
        "CLE": 1, "ATL": 0, "SEA": 1, "NYG": 0, "MIN": 0,
    }


def test_def_points_includes_block_kick_from_drive_log(scoring):
    players = {"defender": {"display": "Defender", "team": "A",
                           "cats": {"defensive": {"SACKS": "1"}}}}
    g = _game(players=players,
              team_stats={"B": {"sacksYardsLost": "1-10", "fumblesLost": "0"}},
              scores={"A": 27, "B": 13},
              block_kicks={"A": 1, "B": 0})
    # 1 sack + 1 block kick + PA 13 tier (4) = 7
    assert def_points("A", g, scoring) == 7.0


def test_def_blocked_kick_td_credited_and_excluded_from_points_allowed(scoring):
    """Regression: ESPN spells a blocked-kick return TD 'Blocked Field Goal
    Touchdown'. The old sets only had the bare 'Blocked Field Goal', so the
    6-point TD was neither credited to the scoring DEF nor excluded from the
    opponent's points-allowed tier.

    SF@LAC week 15: LAC's 21 included a 6-point blocked-FG return TD, so SF's
    allowed should be 15 (14-20 tier, +1) not 21 (21-27 tier, 0) -- SF DEF
    was 8.00 vs Yahoo 9.00 -- and LAC's DEF was missing the +6 TD.
    """
    def game(with_blocked_td: bool):
        plays = [
            {"text": "TD", "type": {"text": "Passing Touchdown"},
             "team": {"abbreviation": "A"}, "awayScore": 7, "homeScore": 0},
            {"text": "TD", "type": {"text": "Rushing Touchdown"},
             "team": {"abbreviation": "B"}, "awayScore": 7, "homeScore": 7},
            {"text": "2PT", "type": {"text": "Two-Point Conversion"},
             "team": {"abbreviation": "A"}, "awayScore": 9, "homeScore": 7},
            {"text": "FG", "type": {"text": "Field Goal"},
             "team": {"abbreviation": "A"}, "awayScore": 12, "homeScore": 7},
            {"text": "FG", "type": {"text": "Field Goal"},
             "team": {"abbreviation": "A"}, "awayScore": 15, "homeScore": 7},
        ]
        if with_blocked_td:
            plays.append({
                "text": "Donte Jackson 54 Yd Return of Blocked Field Goal",
                "type": {"text": "Blocked Field Goal Touchdown"},
                "team": {"abbreviation": "A"}, "awayScore": 21, "homeScore": 7,
            })
        players = {
            "a1": {"display": "A1", "team": "A", "cats": {"defensive": {"SACKS": "2"}}},
            "b1": {"display": "B1", "team": "B", "cats": {"defensive": {"SACKS": "1"}}},
        }
        return _game(
            players=players,
            team_stats={
                "A": {"sacksYardsLost": "1-5", "fumblesLost": "0"},
                "B": {"sacksYardsLost": "2-10", "fumblesLost": "0"},
            },
            scores={"A": 21 if with_blocked_td else 15, "B": 7},
            plays=plays,
        )

    # The blocked-kick TD is not charged to B's points allowed (21 - 6 = 15).
    assert defensive_points_allowed("B", game(True)) == 15
    # B: 1 sack + tier 14-20 (1) = 2. A: 2 sacks + tier 7-13 (4) + blocked TD 6.
    assert def_points("B", game(True), scoring) == 2.0
    assert def_points("A", game(True), scoring) == 12.0

    # Control: without the blocked-kick TD, A gets no TD credit and B's
    # allowed is the raw 15.
    assert defensive_points_allowed("B", game(False)) == 15
    assert def_points("A", game(False), scoring) == 6.0
