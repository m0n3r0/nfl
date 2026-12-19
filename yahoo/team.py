"""Read-only authoritative Yahoo team state for FD nation.

This module deliberately exposes no mutations. It reads the authenticated team
page through loopback CDP and validates league, team, and player identities
before returning a snapshot.
"""

from __future__ import annotations

import re
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from typing import Any, Protocol
from urllib.parse import urlparse

from .cdp import CdpClient, CdpError, Target, list_targets, select_target

LEAGUE_ID = "1329011"
TEAM_ID = "2"
TEAM_NAME = "Shiba Innu"
TEAM_PATH = f"/f1/{LEAGUE_ID}/{TEAM_ID}"
# Zero-padded manager route used by the operator tools' auth probes.
MANAGER_TEAM_PATH = f"/f1/{LEAGUE_ID}/team/002"
YAHOO_FANTASY_HOST = "football.fantasysports.yahoo.com"
BASE = f"https://{YAHOO_FANTASY_HOST}"  # canonical host for every Yahoo reader
TEAM_URL = f"{BASE}{TEAM_PATH}"
EXPECTED_ACTIVE_SLOTS = Counter({"QB": 1, "RB": 2, "WR": 2, "TE": 1, "W/R/T": 1, "K": 1, "DEF": 1, "BN": 6})
INJURED_RESERVE_SLOTS = {"IR", "IL"}


class TeamReadError(CdpError):
    """The team page did not satisfy a read-only identity or roster invariant."""


class ReadClient(Protocol):
    """Minimal CDP surface needed by the read-only team reader."""

    def evaluate(self, expression: str) -> Any:
        """Evaluate a JavaScript expression and return its value."""


@dataclass(frozen=True)
class RosterPlayer:
    """One Yahoo roster row keyed by Yahoo's player ID."""

    yahoo_id: str
    name: str
    team: str
    position: str
    slot: str
    injury_status: str
    game: str
    locked: bool = False
    image: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TeamSnapshot:
    """Validated current state of the authorized fantasy team."""

    league_id: str
    team_id: str
    team_name: str
    record: str
    week: int
    opponent: str
    waiver_priority: int
    roster: tuple[RosterPlayer, ...]

    def as_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["roster"] = [player.as_dict() for player in self.roster]
        return value


def is_team_url(url: str) -> bool:
    """Return whether a URL is exactly the authorized team route."""
    parsed = urlparse(url)
    return parsed.scheme == "https" and parsed.hostname == YAHOO_FANTASY_HOST and parsed.path.rstrip("/") == TEAM_PATH


def is_team_target(target: Target) -> bool:
    """Return whether a target is the exact authorized Yahoo team origin/route."""
    return is_team_url(target.url)


def _is_fantasy_host(target: Target) -> bool:
    """Return whether a target sits anywhere on the Yahoo fantasy host."""
    parsed = urlparse(target.url)
    return parsed.scheme == "https" and parsed.hostname == YAHOO_FANTASY_HOST


def find_team_target(endpoint: str = "http://127.0.0.1:9222") -> Target:
    """Return the league tab on the authorized team route, healing drift.

    Exactly one tab already on the team route returns unchanged — and two
    exact matches still fail closed, the anchor itself is never ambiguous.
    When no tab is on the route but at least one page target sits on the
    fantasy host, the FIRST such tab is navigated back (one page load —
    cheaper than a dead cron run) and returned. With no fantasy-host tab at
    all the original error stands: a sports.yahoo.com article is never a
    candidate, and the failure is the session-liveness signal.
    """
    try:
        return select_target(is_team_target, endpoint)
    except CdpError as exc:
        if "found 0" not in str(exc):
            raise  # 2+ exact matches: ambiguity on the anchor stays fatal
        anchor_error = exc
    candidates = [t for t in list_targets(endpoint)
                  if t.type == "page" and _is_fantasy_host(t)]
    if not candidates:
        raise anchor_error
    target = candidates[0]
    with CdpClient(target, endpoint, timeout=25) as client:
        client.navigate(TEAM_URL, is_team_url, 25)
    recovered = select_target(is_team_target, endpoint)  # fresh target, exact route
    print(f"note: league tab drifted to {target.url}; navigated the first "
          f"fantasy tab back to {TEAM_PATH}", file=sys.stderr)
    return recovered


def _parse_payload(payload: Any) -> TeamSnapshot:
    if not isinstance(payload, dict):
        raise TeamReadError("team page returned a non-object snapshot")
    identity = payload.get("identity")
    if not isinstance(identity, dict) or not all(identity.get(key) for key in ("signedIn", "league", "team", "path")):
        raise TeamReadError("authenticated FD nation/team identity check failed")

    rows = payload.get("roster")
    if not isinstance(rows, list):
        raise TeamReadError("team roster payload is missing")
    roster = []
    for row in rows:
        if not isinstance(row, dict):
            raise TeamReadError("team roster contains a non-object row")
        required = ("yahoo_id", "name", "team", "position", "slot")
        if not all(str(row.get(key) or "").strip() for key in required):
            raise TeamReadError("team roster row is missing identity or slot data")
        roster.append(RosterPlayer(
            yahoo_id=str(row["yahoo_id"]),
            name=str(row["name"]).strip(),
            team=str(row["team"]).upper(),
            position=str(row["position"]).upper(),
            slot=str(row["slot"]).upper(),
            injury_status=str(row.get("injury_status") or "").upper(),
            game=str(row.get("game") or "").strip(),
            locked=bool(row.get("locked")),
            image=str(row.get("image") or ""),
        ))
    if not 15 <= len(roster) <= 17:
        raise TeamReadError(f"expected 15-17 roster players including IR, found {len(roster)}")
    ids = [player.yahoo_id for player in roster]
    if len(ids) != len(set(ids)):
        raise TeamReadError("team roster contains duplicate Yahoo player IDs")
    slots = Counter(player.slot for player in roster)
    injured_reserve = sum(slots.pop(slot, 0) for slot in INJURED_RESERVE_SLOTS)
    if slots != EXPECTED_ACTIVE_SLOTS or injured_reserve > 2:
        raise TeamReadError(f"unexpected lineup slots: {dict(slots)}")

    summary = payload.get("summary")
    if not isinstance(summary, dict):
        raise TeamReadError("team summary payload is missing")
    record = str(summary.get("record") or "")
    matchup = str(summary.get("matchup") or "")
    waiver = str(summary.get("waiver") or "")
    week_match = re.search(r"Week\s+(\d+)\s+vs\s+(.+)", matchup, re.I)
    waiver_match = re.search(r"(\d+)(?:st|nd|rd|th)", waiver, re.I)
    if not re.fullmatch(r"\d+-\d+-\d+", record) or not week_match or not waiver_match:
        raise TeamReadError("team record, matchup, or waiver priority could not be parsed")

    return TeamSnapshot(
        league_id=LEAGUE_ID,
        team_id=TEAM_ID,
        team_name=str(summary.get("team_name") or "").strip(),
        record=record,
        week=int(week_match.group(1)),
        opponent=week_match.group(2).strip(),
        waiver_priority=int(waiver_match.group(1)),
        roster=tuple(roster),
    )


class YahooTeamReader:
    """Read the exact authorized team page without modifying Yahoo state."""

    def __init__(self, client: ReadClient):
        self.client = client

    def snapshot(self) -> TeamSnapshot:
        payload = self.client.evaluate(
            r'''(() => {
              const path = location.pathname.replace(/\/$/, '');
              const body = document.body?.innerText || '';
              const SLOT_RE = /^(QB|RB|WR|TE|W\/R\/T|K|DEF|BN|IR)$/;
              const scope = document.querySelector('section.ysf-rosterswap-manager') || document;
              const roster = [...scope.querySelectorAll('tr')]
                .filter(row => row.querySelector('.ysf-player-name'))
                .map(row => {
                const link = row.querySelector('.ysf-player-name a[data-ys-playerid]');
                const playerCell = row.querySelector('td.player');
                const playerText = playerCell?.innerText || '';
                const teamPos = playerText.match(/\b([A-Za-z]{2,3})\s+-\s+(QB|RB|WR|TE|K|DEF)\b/i);
                const select = row.querySelector('select');
                const editable = !!select && !select.disabled;
                const firstCell = row.querySelector('td')?.innerText?.trim() || '';
                const slot = select?.selectedOptions?.[0]?.value
                  || row.querySelector('.pos-label')?.dataset?.pos
                  || (SLOT_RE.test(firstCell) ? firstCell : '');
                const status = row.querySelector('.ysf-player-status')?.innerText?.trim() || '';
                const game = row.querySelector('.ysf-game-status a')?.innerText?.trim() || '';
                const name = link?.title || link?.innerText?.trim() || '';
                // Yahoo's large roster headshot is the cutout image; the row
                // can also carry a smaller "Photo of ..." variant, so pick the
                // largest nfl_cutout image (or the one whose alt matches).
                const headshots = [...row.querySelectorAll('img[src*="nfl_cutout/players_l/"]')]
                  .sort((a, b) => (b.naturalWidth || 0) - (a.naturalWidth || 0));
                const head = headshots.find(i => i.alt === name) || headshots[0];
                return {
                  yahoo_id: link?.dataset?.ysPlayerid || select?.name || '',
                  name,
                  team: teamPos?.[1] || '', position: teamPos?.[2] || '',
                  slot, injury_status: status, game, locked: !editable,
                  image: head ? (head.currentSrc || head.src) : '',
                };
              }).filter(row => row.yahoo_id || row.name);
              const matchup = body.match(/Week\s+\d+\s+vs\s+[^\n]+/i)?.[0] || '';
              const record = body.match(/\b\d+-\d+-\d+\b/)?.[0] || '';
              const waiver = body.match(/Waiver Priority:\s*\d+(?:st|nd|rd|th)/i)?.[0] || '';
              return {
                identity: {
                  signedIn: !/Sign in to Yahoo/i.test(body),
                  league: (body.indexOf('FD nation') >= 0 || body.indexOf('ID#' + LEAGUE_ID) >= 0),
                  team: new RegExp(TEAM_NAME, 'i').test(body),
                  path: path === TEAM_PATH,
                },
                summary: {team_name: TEAM_NAME, record, matchup, waiver}, roster,
              };
            })()'''
        )
        return _parse_payload(payload)
