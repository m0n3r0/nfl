"""Live fantasy scoring engine — exact FD nation (Yahoo) weights.

Computes fantasy points from ESPN's free boxscore / scoringPlays JSON under
the authoritative Yahoo league settings captured in data/league-scoring.json
(the single source of truth — never hand-tune weights here).

Accuracy contract: outputs must match Yahoo's own fantasy points. Validated
against Yahoo's week-10 finals for all 15 roster players (see
tests/test_live_scoring.py). Any drift is a bug, not a rounding nuance.

Stdlib only — used by the cron/launchd poller and the tests, no pandas.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCORING_PATH = ROOT / "data" / "league-scoring.json"

_SUFFIXES = {"sr", "jr", "ii", "iii", "iv", "v"}


def load_scoring(path: Path = SCORING_PATH) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def norm_name(name: str) -> str:
    """Normalize a player name for ESPN<->Yahoo matching (suffixes, case)."""
    tokens = re.sub(r"[^a-z0-9 ]", " ", str(name).lower()).split()
    while tokens and tokens[-1] in _SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


def _num(value: str) -> float:
    """ESPN stat cell -> number ('249' -> 249, '23/33' -> 23, '-' -> 0)."""
    m = re.match(r"^-?\d+(\.\d+)?", str(value).strip())
    return float(m.group(0)) if m else 0.0


def _team_id_from_ref(ref: str) -> str | None:
    """Extract the ESPN team id from a teamParticipants $ref URL."""
    m = re.search(r"/teams/(\d+)", ref or "")
    return m.group(1) if m else None


def _count_block_kicks(summary: dict, scores: dict) -> dict[str, int]:
    """Count blocked kicks/punts per defense from the full drive play log.

    ESPN's `scoringPlays` omits blocked kicks that produce no points (a
    blocked PAT or punt). The drives[current|previous].plays list carries
    them, with the defending team in teamParticipants[].team.$ref. Yahoo
    scores a blocked kick 2 to the defense, so the DEF engine needs this
    count — without it CLE/SEA were 2 points low in week 14.
    """
    team_ids: dict[str, str] = {}
    for comp in summary.get("header", {}).get("competitions", [])[:1]:
        for side in comp.get("competitors", []):
            team = side.get("team") or {}
            tid = str(team.get("id") or "")
            if tid:
                team_ids[tid] = team.get("abbreviation") or ""
    counts = {abbr: 0 for abbr in scores}
    drives = summary.get("drives") or {}
    if isinstance(drives, dict):
        lists = [v for k, v in drives.items()
                 if k in ("current", "previous") and isinstance(v, list)]
    elif isinstance(drives, list):
        lists = [drives]
    else:
        lists = []
    for drive_list in lists:
        for drive in drive_list:
            if not isinstance(drive, dict):
                continue
            for play in drive.get("plays", []) or []:
                if not isinstance(play, dict):
                    continue
                ptype_raw = play.get("type") or {}
                ptype = (ptype_raw.get("text", "") if isinstance(ptype_raw, dict)
                         else str(ptype_raw))
                pa = play.get("pointAfterAttempt") or {}
                pa_text = pa.get("text", "") if isinstance(pa, dict) else ""
                text = play.get("text") or ""
                ptype_l = ptype.lower()
                pa_l = pa_text.lower()
                text_l = text.lower()
                # Actual blocked kick/punt only. Do not treat "Illegal Block
                # Above the Waist" penalties on a punt as a blocked kick.
                blocked = (
                    ptype_l in {"blocked punt", "blocked field goal",
                                "blocked extra point", "blocked kick",
                                "blocked pat"}
                    or pa_l.strip().startswith("blocked")
                    or re.search(r"\b(?:is|was|are) blocked\b", text_l)
                    and any(k in text_l for k in
                            ("punt", "field goal", "extra point", " pat"))
                    or any(k in text_l for k in
                           ("blocked kick", "blocked punt",
                            "blocked field goal", "blocked pat"))
                )
                if not blocked:
                    continue
                abbr = ""
                for part in play.get("teamParticipants", []) or []:
                    if not isinstance(part, dict):
                        continue
                    if str(part.get("type", "")).lower() != "defense":
                        continue
                    ref = ((part.get("team") or {}).get("$ref") or "")
                    abbr = team_ids.get(_team_id_from_ref(ref) or "", "")
                    if abbr:
                        break
                if not abbr:
                    text = play.get("text") or ""
                    m = re.search(r"RECOVERED by ([A-Z]{2,3})-[A-Z]", text)
                    if m:
                        abbr = m.group(1).upper()
                if not abbr:
                    text = play.get("text") or ""
                    m = re.search(r"blocked (?:by )?([A-Z]{2,3})-[A-Z]", text)
                    if m:
                        abbr = m.group(1).upper()
                if abbr in counts:
                    counts[abbr] += 1
    return counts


def parse_game(summary: dict) -> dict:
    """Flatten one ESPN summary into player stat lines + team context.

    Returns {
      players: {norm_name: {display, team, cats: {category: {label: str}}}},
      team_stats: {abbr: {name: displayValue}},
      scores: {abbr: int},            # current/final team scores
      scoring_plays: [raw plays],
      teams: {abbr: displayName},
    }
    """
    players: dict[str, dict] = {}
    for group in summary.get("boxscore", {}).get("players", []):
        abbr = group.get("team", {}).get("abbreviation", "")
        for cat in group.get("statistics", []):
            labels = cat.get("labels", [])
            for athlete in cat.get("athletes", []):
                name = athlete.get("athlete", {}).get("displayName", "")
                if not name:
                    continue
                key = norm_name(name)
                entry = players.setdefault(
                    key, {"display": name, "team": abbr, "cats": {}})
                entry["cats"][cat.get("name", "")] = dict(
                    zip(labels, athlete.get("stats", [])))
    team_stats = {
        t.get("team", {}).get("abbreviation", ""): {
            s.get("name"): s.get("displayValue")
            for s in t.get("statistics", [])}
        for t in summary.get("boxscore", {}).get("teams", [])}
    scores, teams = {}, {}
    comps = summary.get("header", {}).get("competitions", [])
    for c in comps[:1]:
        for side in c.get("competitors", []):
            abbr = side.get("team", {}).get("abbreviation", "")
            teams[abbr] = side.get("team", {}).get("displayName", "")
            try:
                scores[abbr] = int(side.get("score", "0"))
            except (TypeError, ValueError):
                scores[abbr] = 0
    return {"players": players, "team_stats": team_stats, "scores": scores,
            "scoring_plays": summary.get("scoringPlays", []),
            "block_kicks": _count_block_kicks(summary, scores),
            "teams": teams}


def _cat(cats: dict, category: str, label: str) -> float:
    return _num(cats.get(category, {}).get(label, "0"))


def offense_points(cats: dict, scoring: dict, *, two_pt: int = 0,
                   off_fumble_return_td: int = 0) -> float:
    """One player's offensive fantasy points under the Yahoo weights."""
    o = scoring["offense"]
    pts = 0.0
    pts += _cat(cats, "passing", "YDS") / o["passing_yards_per_point"]
    pts += _cat(cats, "passing", "TD") * o["passing_td"]
    pts += _cat(cats, "passing", "INT") * o["interceptions"]
    pts += _cat(cats, "rushing", "YDS") / o["rushing_yards_per_point"]
    pts += _cat(cats, "rushing", "TD") * o["rushing_td"]
    pts += _cat(cats, "receiving", "REC") * o["receptions"]
    pts += _cat(cats, "receiving", "YDS") / o["receiving_yards_per_point"]
    pts += _cat(cats, "receiving", "TD") * o["receiving_td"]
    pts += _cat(cats, "fumbles", "LOST") * o["fumbles_lost"]
    pts += (_cat(cats, "kickReturns", "TD")
            + _cat(cats, "puntReturns", "TD")) * o["return_td"]
    pts += two_pt * o["two_point_conversions"]
    pts += off_fumble_return_td * o["offensive_fumble_return_td"]
    return pts


def fg_tier_points(distance: float, scoring: dict) -> float:
    k = scoring["kicker"]
    if distance < 20:
        return k["fg_0_19"]
    if distance < 30:
        return k["fg_20_29"]
    if distance < 40:
        return k["fg_30_39"]
    if distance < 50:
        return k["fg_40_49"]
    return k["fg_50_plus"]


def kicker_points(cats: dict, made_fg_distances: list[float],
                  scoring: dict) -> float:
    """Kicker: FG tiers from scoring plays (boxscore lacks distances) + XPs.

    This league has no miss penalties (no such row in the Yahoo settings).
    """
    pts = sum(fg_tier_points(d, scoring) for d in made_fg_distances)
    xp = cats.get("kicking", {}).get("XP", "0/0")
    made = _num(str(xp).split("/")[0])
    return pts + made * scoring["kicker"]["xp_made"]


_DEF_TD_TYPES = {
    "Interception Return Touchdown", "Fumble Return Touchdown",
    "Sack Opp Fumble Recovery", "Defensive Touchdown",
}
_BLOCK_TYPES = {"Blocked Field Goal", "Blocked Punt", "Blocked Extra Point"}
# Points scored by the opponent's DEF/ST are NOT charged to our DEF's
# points-allowed tier (Yahoo rule): the defense wasn't on the field for a
# pick-six, return TD, safety or defensive XP return. ESPN's raw final
# score includes them, so `defensive_points_allowed` subtracts them.
_NON_OFFENSE_SCORE_TYPES = {
    "Interception Return Touchdown", "Fumble Return Touchdown",
    "Sack Opp Fumble Recovery", "Defensive Touchdown",
    "Kickoff Return Touchdown", "Punt Return Touchdown",
    "Safety", "Extra Point Returned", "Two-Point Return",
    "Blocked Field Goal", "Blocked Punt", "Blocked Extra Point",
}


def _type_base(ttype: str) -> str:
    """ESPN appends ' Touchdown' to blocked-kick returns (e.g. 'Blocked
    Field Goal Touchdown'); the scoring sets use the base type. Match both so
    a blocked-kick TD is both excluded from points allowed and credited to the
    DEF as a TD (regression: SF@LAC LAC 21 included a 6-point blocked-FG
    return TD, which cost SF the 14-20 tier and denied LAC the TD)."""
    suffix = " Touchdown"
    return ttype[: -len(suffix)] if ttype.endswith(suffix) else ttype


def defensive_points_allowed(abbr: str, game: dict) -> int:
    """Points charged to a DEF's points-allowed tier (Yahoo's rule).

    Yahoo counts only points scored by the opposing OFFENSE. ESPN's
    `scores` is the raw final (e.g. MIN allowed 35 in a game where SF
    returned an interception for a TD); the 7 non-offensive points are
    removed so the tier uses 28. Per-play point deltas come from the
    cumulative `awayScore`/`homeScore` on scoringPlays (XP folded in).
    Plays without cumulative scores (synthetic fixtures) are skipped.
    """
    opp = next((a for a in game["scores"] if a != abbr), None)
    if opp is None:
        return 0
    raw = game["scores"].get(opp, 0)
    prev_away = prev_home = 0
    excluded = 0.0
    for play in game.get("scoring_plays") or []:
        away = play.get("awayScore") or 0
        home = play.get("homeScore") or 0
        if not away and not home:
            continue  # synthetic/older fixture: no cumulative data
        d_away, d_home = away - prev_away, home - prev_home
        prev_away, prev_home = away, home
        ttype = (play.get("type") or {}).get("text", "")
        tm = (play.get("team") or {}).get("abbreviation")
        canonical = _type_base(ttype)
        if tm == opp and (ttype in _NON_OFFENSE_SCORE_TYPES
                          or canonical in _NON_OFFENSE_SCORE_TYPES):
            excluded += max(d_away, d_home)
    return max(int(raw - excluded), 0)


def _team_sacks(value: object) -> int | None:
    """Parse ESPN's team `sacksYardsLost` (e.g. "1-10") into a sack count."""
    if value is None:
        return None
    head = str(value).split("-", 1)[0].strip()
    try:
        return int(head)
    except ValueError:
        return None


def def_points(abbr: str, game: dict, scoring: dict) -> float:
    """Team DEF/ST points: boxscore aggregates + scoring-play events.

    Sacks/INTs come from the defensive stat lines, except that sacks are
    read from the opponent's team-level `sacksYardsLost`: ESPN sometimes
    omits them from every player row (week-12 CHI@DET) while Yahoo scores
    the team total. INTs/fumble recoveries/TDs/safeties/blocks come from the
    authoritative event/stat sources — avoid double counting stat-column TDs.
    Return TDs count for the DEF unit regardless of who returned them.
    Points allowed EXCLUDES opponent DEF/ST scores (pick-sixes, return TDs,
    safeties) per Yahoo — see defensive_points_allowed.
    """
    d = scoring["def"]
    others = [a for a in game["scores"] if a != abbr]
    opp = others[0] if others else None
    pts = 0.0
    sacks = ints = ret_td = 0.0
    for p in game["players"].values():
        if p["team"] != abbr:
            continue
        sacks += _cat(p["cats"], "defensive", "SACKS")
        ints += _cat(p["cats"], "interceptions", "INT")
        ret_td += (_cat(p["cats"], "kickReturns", "TD")
                   + _cat(p["cats"], "puntReturns", "TD"))
    if opp:
        # ESPN's per-player defensive boxscore can omit sacks entirely:
        # week-12 CHI@DET shows 0 for every Bears player while DET's team
        # line is 1-10 and Yahoo credits the sack. The opponent's team stat
        # is the aggregate Yahoo scores off; fall back to the player sum
        # for fixtures that lack it.
        team_sacks = _team_sacks(game["team_stats"].get(opp, {}).get("sacksYardsLost"))
        if team_sacks is not None:
            sacks = float(team_sacks)
    pts += sacks * d["sack"] + ints * d["interception"] + ret_td * d["return_td"]
    if opp:
        fum_lost = _num(game["team_stats"].get(opp, {}).get("fumblesLost", "0"))
        pts += fum_lost * d["fumble_recovery"]
        allowed = defensive_points_allowed(abbr, game)
        for lo, hi, value in d["points_allowed_tiers"]:
            if allowed >= lo and (hi is None or allowed <= hi):
                pts += value
                break
    # Blocked kicks/punts are not in scoringPlays (they score no points), so
    # count them from the drive log (see _count_block_kicks). When we have
    # that log, it is authoritative and the scoring-play loop must not add
    # the same block twice.
    blocks = game.get("block_kicks", {}).get(abbr, 0)
    if blocks:
        pts += blocks * d["block_kick"]
    for play in game["scoring_plays"]:
        if play.get("team", {}).get("abbreviation") != abbr:
            continue
        ttype = play.get("type", {}).get("text", "")
        canonical = _type_base(ttype)
        # A blocked kick returned for a TD is a defensive TD, not a 2-point
        # block; ESPN spells the type "Blocked <kick> Touchdown".
        blocked_td = canonical in _BLOCK_TYPES and ttype != canonical
        if (ttype in _DEF_TD_TYPES or canonical in _DEF_TD_TYPES
                or blocked_td):
            pts += d["td"]
        elif ttype == "Safety":
            pts += d["safety"]
        elif (ttype in _BLOCK_TYPES or canonical in _BLOCK_TYPES) and not blocks:
            pts += d["block_kick"]
        elif ttype == "Extra Point Returned":
            pts += d["xp_returned"]
    return pts


def play_extras(game: dict) -> dict:
    """Attribute scoring-play events the boxscore doesn't carry.

    Returns {two_pt: {norm_name: count}, fg: {norm_name: [distances]},
             off_fumble_return_td: {norm_name: count}}.
    """
    two_pt: dict[str, int] = {}
    fg: dict[str, list] = {}
    off_fum_td: dict[str, int] = {}
    for play in game["scoring_plays"]:
        text = play.get("text", "")
        ttype = play.get("type", {}).get("text", "")
        # ESPN embeds successful 2-point conversions in the parent TD's
        # parenthetical: "(Brock Purdy Pass to Christian McCaffrey for
        # Two-Point Conversion)" / "(Dak Prescott Run for Two-Point
        # Conversion)". Failed attempts say "Failed" — never count them.
        if "Failed" not in text:
            m = re.search(r"\((.+?) Pass to (.+?) for Two-Point Conversion\)", text)
            if m:
                for name in (m.group(1), m.group(2)):
                    key = norm_name(name)
                    two_pt[key] = two_pt.get(key, 0) + 1
            else:
                m = re.search(r"\((.+?) (?:Run|Rush) for Two-Point Conversion\)", text)
                if m:
                    key = norm_name(m.group(1))
                    two_pt[key] = two_pt.get(key, 0) + 1
        if "Two-Point" in ttype or "Two Point" in ttype:
            # "A pass to B for 2 points" -> both; "A rush for 2 points" -> A
            m = re.match(r"(.+?) pass to (.+?) for 2 points", text)
            if m:
                for name in (m.group(1), m.group(2)):
                    key = norm_name(name)
                    two_pt[key] = two_pt.get(key, 0) + 1
            else:
                m = re.match(r"(.+?) (?:rush|run) for 2 points", text)
                if m:
                    key = norm_name(m.group(1))
                    two_pt[key] = two_pt.get(key, 0) + 1
        elif ttype == "Field Goal Good":
            m = re.match(r"(.+?) (\d+) Yd Field Goal", text)
            if m:
                fg.setdefault(norm_name(m.group(1)), []).append(float(m.group(2)))
        elif ttype == "Fumble Return Touchdown":
            # offensive player returning a fumble for a TD (rare); defensive
            # ones are credited to the DEF unit via def_points instead.
            m = re.match(r"(.+?) \d+ Yd Fumble Return", text)
            if m:
                key = norm_name(m.group(1))
                off_fum_td[key] = off_fum_td.get(key, 0) + 1
    return {"two_pt": two_pt, "fg": fg, "off_fumble_return_td": off_fum_td}


def compute_game(summary: dict, scoring: dict) -> dict:
    """All fantasy points for one game: {norm_name | 'DEF:<abbr>': points}.

    Values rounded to 2 decimals exactly as Yahoo displays them.
    """
    game = parse_game(summary)
    extras = play_extras(game)
    out: dict[str, float] = {}
    for key, p in game["players"].items():
        cats = p["cats"]
        if "kicking" in cats:
            pts = kicker_points(cats, extras["fg"].get(key, []), scoring)
        else:
            pts = offense_points(
                cats, scoring,
                two_pt=extras["two_pt"].get(key, 0),
                off_fumble_return_td=extras["off_fumble_return_td"].get(key, 0))
        out[key] = round(pts, 2)
    for abbr in game["scores"]:
        out[f"DEF:{abbr}"] = round(def_points(abbr, game, scoring), 2)
    return out


def def_key_for(yahoo_def_name: str, yahoo_team_abbr: str,
                teams: dict[str, str]) -> str | None:
    """Match a Yahoo DEF entry ('Steelers', 'Pit') to an ESPN team abbr."""
    target = norm_name(yahoo_def_name)
    for abbr, display in teams.items():
        if norm_name(display).endswith(target):
            return f"DEF:{abbr}"
    alias = {"was": "WSH", "jax": "JAX", "cin": "CIN", "pit": "PIT",
             "bal": "BAL", "chi": "CHI", "ne": "NE", "no": "NO", "gb": "GB",
             "sf": "SF", "nyj": "NYJ", "nyg": "NYG", "lar": "LAR", "la": "LAR"}
    abbr = alias.get(str(yahoo_team_abbr).lower(), str(yahoo_team_abbr).upper())
    return f"DEF:{abbr}" if abbr in teams else None
