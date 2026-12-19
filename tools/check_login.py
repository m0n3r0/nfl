#!/usr/bin/env python3
"""Report whether the headless browser is signed in to the Yahoo team page.

Uses the strict loopback CDP client (yahoo.cdp) — no raw websocket handshake,
no Origin header, typed errors, and a deadline. Exit 0 when authenticated,
1 when the browser/tab is unreachable or ambiguous, 2 when signed out,
3 when Yahoo's WAF is throttling (session fine; do not re-login).
"""
from __future__ import annotations

import json
import sys

from yahoo.cdp import CdpClient, CdpError, list_targets
from yahoo.team import MANAGER_TEAM_PATH, is_team_target

PROBE = f"""(function() {{
  return fetch({MANAGER_TEAM_PATH!r}, {{credentials: 'same-origin'}})
    .then(function(r) {{
      return r.text().then(function(html) {{
        return {{status: r.status,
                team_page_has_doge: /Doge/i.test(html),
                denied: /Request denied/i.test(html));
      }});
    }})
    .catch(function(e) {{ return {{status: 0, team_page_has_doge: false,
                                 denied: false, error: String(e)}}; }};
}})()"""


def main() -> int:
    try:
        pages = [t for t in list_targets() if t.type == "page"]
    except CdpError as exc:
        print(f"CDP unreachable: {exc}", file=sys.stderr)
        return 1

    yahoo_pages = [t for t in pages if "fantasysports" in t.url]
    if not yahoo_pages:
        print("NO YAHOO TAB: open a fantasysports.yahoo.com page in the CDP browser first")
        return 1
    # Prefer the authorized team tab, but any Yahoo page works: the probe is a
    # same-origin fetch, so the answer is the same from the league page.
    team_pages = [t for t in yahoo_pages if is_team_target(t)]
    target = (team_pages or yahoo_pages)[0]
    if len(team_pages) > 1:
        print(f"WARNING: {len(team_pages)} team tabs open; probing the first")

    try:
        with CdpClient(target, timeout=15) as client:
            markers = client.evaluate(PROBE)
    except (CdpError, OSError) as exc:
        print(f"CDP error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(markers, indent=1, sort_keys=True))
    if markers.get("denied"):
        print("RESULT: WAF block (session is fine; back off, do NOT re-login)")
        return 3
    if markers.get("status") == 200 and markers.get("team_page_has_doge"):
        print("RESULT: SIGNED_IN")
        return 0
    print("RESULT: NOT SIGNED_IN")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())