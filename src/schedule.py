"""NFL week and kickoff awareness for the 2026 schedule.

nflverse gametimes are US Eastern local wall-clock; every kickoff here is
converted to a timezone-aware UTC timestamp so the rest of the system (this
box runs JST) can reason about "who plays when" and "who is already locked"
without caring about the local timezone.
"""

from __future__ import annotations

from zoneinfo import ZoneInfo

import pandas as pd

EASTERN = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")


def kickoff_utc(gameday: object, gametime: object) -> pd.Timestamp:
    """Convert an nflverse gameday ("2026-09-10") + gametime ("20:15", ET) to UTC.

    Returns NaT when either value is missing, so unscheduled rows never
    fabricate a lock time.
    """
    if pd.isna(gameday) or pd.isna(gametime):
        return pd.NaT
    local = pd.Timestamp(f"{gameday} {gametime}", tz=EASTERN)
    return local.tz_convert(UTC)


def with_kickoffs(schedule: pd.DataFrame) -> pd.DataFrame:
    """Return the schedule with a kickoff_utc column added."""
    out = schedule.copy()
    out["kickoff_utc"] = [kickoff_utc(day, time) for day, time in zip(out["gameday"], out["gametime"])]
    return out


def _regular_season(schedule: pd.DataFrame) -> pd.DataFrame:
    if "game_type" in schedule.columns:
        return schedule[schedule["game_type"] == "REG"]
    return schedule


def current_week(schedule: pd.DataFrame, now: pd.Timestamp | None = None) -> int:
    """Return the regular-season week currently in progress (or next up).

    The smallest REG week containing a game whose kickoff is still ahead of
    `now`: before Thursday kickoff resolves to this week; once the week's
    final game kicks off (e.g. Monday night), it already resolves to the
    next. Once every game has been played, the last REG week.
    """
    now = now or pd.Timestamp.now(tz=UTC)
    if now.tzinfo is None:
        now = now.tz_localize(UTC)
    reg = _regular_season(with_kickoffs(schedule))
    future = reg[reg["kickoff_utc"] > now]
    if future.empty:
        return int(reg["week"].max())
    return int(future["week"].min())


def _one_row_per_team(schedule: pd.DataFrame) -> pd.DataFrame:
    """Normalize a schedule frame to one row per (team, game).

    Accepts an exploded frame with a ``team`` column (what
    corpus.build_schedule_2026 returns and what callers have always passed)
    or a raw nflverse games frame with home_team/away_team. Anything else
    raises ValueError instead of failing later inside dict(zip(...)).
    """
    if "team" in schedule.columns:
        missing = {"week", "gameday", "gametime"} - set(schedule.columns)
        if missing:
            raise ValueError(f"exploded schedule is missing columns: {sorted(missing)}")
        return schedule
    if {"home_team", "away_team", "gameday", "gametime"} <= set(schedule.columns):
        rows = []
        for row in schedule.itertuples(index=False):
            data = row._asdict()
            for team, opponent, home in (
                (data["home_team"], data["away_team"], True),
                (data["away_team"], data["home_team"], False),
            ):
                entry = {key: data[key] for key in
                         ("week", "game_id", "game_type", "gameday", "gametime")
                         if key in data}
                entry.update(team=team, opponent=opponent, home=home)
                rows.append(entry)
        return pd.DataFrame(rows)
    raise ValueError(
        "schedule needs either a 'team' column (one row per team-game) or "
        "home_team/away_team (nflverse games frame)"
    )


def lock_times(schedule: pd.DataFrame, week: int) -> dict[str, pd.Timestamp]:
    """Return team -> kickoff_utc for every team playing in `week`.

    Accepts either an exploded frame (one row per team-game, e.g.
    corpus.build_schedule_2026) or a raw nflverse games frame with
    home_team/away_team; both are normalized first. Teams on bye simply have
    no entry; missing gametimes never appear. Raises ValueError when the
    frame has neither shape rather than KeyError-ing on a missing 'team'.
    """
    games = with_kickoffs(_one_row_per_team(schedule))
    games = games[(games["week"] == week) & games["kickoff_utc"].notna()]
    return dict(zip(games["team"], games["kickoff_utc"]))


def locked_teams(schedule: pd.DataFrame, week: int, now: pd.Timestamp | None = None) -> set[str]:
    """Return the teams whose week-`week` game has already kicked off."""
    now = now or pd.Timestamp.now(tz=UTC)
    if now.tzinfo is None:
        now = now.tz_localize(UTC)
    return {team for team, kickoff in lock_times(schedule, week).items() if kickoff <= now}


def earliest_kickoff(schedule: pd.DataFrame, week: int, now: pd.Timestamp | None = None) -> pd.Timestamp | None:
    """Return the first still-future kickoff of the week (cron lineup deadline)."""
    now = now or pd.Timestamp.now(tz=UTC)
    if now.tzinfo is None:
        now = now.tz_localize(UTC)
    future = [kickoff for kickoff in lock_times(schedule, week).values() if kickoff > now]
    return min(future) if future else None
