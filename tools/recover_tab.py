#!/usr/bin/env python3
"""Recover a dead Yahoo tab: navigate to the league page and report what is there.

Strict CDP only (yahoo.cdp): no raw websocket, no Origin header, typed errors.
Dumps the URL/title plus the signed-in marker and any Doge/draft lines so an
operator can see whether the session survived without leaking the roster.
"""
from __future__ import annotations

import json
import sys

from yahoo.cdp import CdpClient, CdpError, list_targets
from yahoo.team import LEAGUE_ID

LEAGUE_URL = f"https://football.fantasysports.yahoo.com/f1/{LEAGUE_ID}/draftanalysis"
REPORT = r"""(function() {
  var b = document.body.innerText || '';
  return {
    url: location.href,
    title: document.title.slice(0, 60),
    signed_in: /sign out/i.test(b),
    doge: (b.match(/[^\n]*Doge[^\n]*/gi) || []).slice(0, 4),
    draft_lines: (b.match(/[^\n]*[Dd]raft[^\n]*/gi) || []).slice(0, 10)
  };
})()"""


def main() -> int:
    try:
        pages = [t for t in list_targets() if t.type == "page"]
    except CdpError as exc:
        print(f"CDP unreachable: {exc}", file=sys.stderr)
        return 1
    if not pages:
        print("NO TABS: is the CDP browser running?")
        return 1
    target = next((t for t in pages if "fantasysports" in t.url), pages[0])
    try:
        with CdpClient(target, timeout=30) as client:
            client.navigate(LEAGUE_URL, lambda url: "/draftanalysis" in url, 30)
            report = client.evaluate(REPORT)
    except (CdpError, OSError) as exc:
        print(f"CDP error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(report, indent=1, sort_keys=True, default=str))
    if not report.get("signed_in"):
        print("NOTE: not signed in — run tools/login_yahoo.py (may need a manual 2FA/captcha login).")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())