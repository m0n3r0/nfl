#!/usr/bin/env python3
"""Login a headless Chromium browser to Yahoo Fantasy, driven over CDP on 9222.

Use this on the fresh Mac profile (or any browser launched with
--remote-debugging-port=9222). The Yahoo session is persisted in the browser
profile, so later headless launches with the same --user-data-dir stay logged
in and this script just reports "already logged in".

All traffic goes through yahoo.cdp (loopback-only endpoint and websocket, typed
errors, timeouts); no raw websocket handshake and no Origin header, so the
browser does not need --remote-allow-origins=*.

Credentials (never written to disk):
  - env vars YAHOO_USER / YAHOO_PASSWORD (also read from a .env next to the repo
    or cwd, same loader the draft driver uses), or
  - interactive prompts on stdin.

CAVEAT (honest): if Yahoo serves an interactive captcha ("enter the letters",
"verify you're human") in headless mode, no pure-automation path is safe;
fall back to the re-login paths in docs/TEAM_OPERATOR.md (one manual headful
login via Screen Sharing when captcha/2FA blocks automation).

Safe: this script only fills the login form on login.yahoo.com; it never clicks
inside the live league/draft page.
"""
from __future__ import annotations

import getpass
import os
import random
import sys
import time

from yahoo.cdp import CdpClient, CdpError, list_targets
from yahoo.team import LEAGUE_ID, MANAGER_TEAM_PATH

CDP = os.environ.get("CDP", "http://127.0.0.1:9222")
LEAGUE = LEAGUE_ID
LEAGUE_URL = f"https://football.fantasysports.yahoo.com/f1/{LEAGUE}/draftanalysis"
MANAGER_URL = f"https://football.fantasysports.yahoo.com{MANAGER_TEAM_PATH}"
LOGIN_URL = "https://login.yahoo.com/"


def _load_dotenv():
    for path in (os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"),
                 os.path.join(os.getcwd(), ".env")):
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8-sig") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    if k.strip() and k.strip() not in os.environ:
                        os.environ[k.strip()] = v.strip().strip('"').strip("'")
            return


_load_dotenv()


class Tab:
    """One page target driven through the strict loopback CDP client."""

    def __init__(self, target, url: str = LEAGUE_URL, timeout: float = 30):
        self.client = CdpClient(target, CDP, timeout=timeout)
        self.nav(url, wait=1)

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> "Tab":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def ev(self, expression: str, await_promise: bool = True):
        return self.client.evaluate(expression)

    def nav(self, url: str, wait: float = 7) -> None:
        self.client.call("Page.navigate", {"url": url})
        time.sleep(wait)

    def has(self, css: str) -> bool:
        return bool(self.ev(f"document.querySelector({css!r}) !== null"))

    def wait_for(self, css: str, timeout: float = 15.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.has(css):
                return True
            time.sleep(0.6)
        return False

    def signed_in(self) -> bool:
        """Definitive same-origin check (mirrors tools/check_login.py): a
        protected team page must return 200 AND contain the manager name.
        Only meaningful on the football.fantasysports.yahoo.com origin."""
        expr = f"""(function() {{
            return fetch({MANAGER_URL!r}, {{credentials: 'same-origin'}})
              .then(function(r) {{ if (r.status !== 200) return false; return r.text(); }})
              .then(function(h) {{ return /Doge/i.test(h); }})
              .catch(function() {{ return false; }});
        }})()"""
        return bool(self.ev(expr, await_promise=True))

    def rect_of(self, css: str) -> dict | None:
        return self.ev("""(function() {
            var el = document.querySelector(%r);
            if (!el) return null;
            var r = el.getBoundingClientRect();
            return {x: Math.round(r.x + r.width/2), y: Math.round(r.y + r.height/2)};
        })()""" % css)

    def type_text(self, css: str, text: str) -> bool:
        if not self.wait_for(css, 15):
            return False
        self.ev("""(function(){var el=document.querySelector(%r); el.scrollIntoView({block:'center'});
            el.focus(); el.click(); return !!el;})()""" % css)
        time.sleep(0.3)
        self.client.call("Input.insertText", {"text": text})
        time.sleep(0.4)
        return True

    def _mouse_click(self, x: int, y: int) -> bool:
        for _ in range(6):
            self.client.call("Input.dispatchMouseEvent", {
                "type": "mouseMoved",
                "x": x + random.randint(-2, 2),
                "y": y + random.randint(-2, 2)})
            time.sleep(random.uniform(0.01, 0.03))
        time.sleep(random.uniform(0.05, 0.15))
        self.client.call("Input.dispatchMouseEvent",
                         {"type": "mousePressed", "x": x, "y": y,
                          "button": "left", "clickCount": 1})
        time.sleep(random.uniform(0.04, 0.1))
        self.client.call("Input.dispatchMouseEvent",
                         {"type": "mouseReleased", "x": x, "y": y,
                          "button": "left", "clickCount": 1})
        time.sleep(random.uniform(0.2, 0.6))
        return True

    def click_center(self, css: str) -> bool:
        pt = self.rect_of(css)
        if not pt:
            return False
        return self._mouse_click(pt["x"], pt["y"])

    def click_label(self, *labels: str) -> bool:
        """Click the first button/submit/link/[role=button] whose text matches."""
        expr = """(function() {
            var want = %r;
            var els = document.querySelectorAll('button, input[type=submit], a[role=button], [role=button]');
            for (var i = 0; i < els.length; i++) {
                var t = ((els[i].innerText || els[i].value) || '').trim().toLowerCase();
                for (var w = 0; w < want.length; w++) {
                    if (t === want[w] || t.indexOf(want[w]) >= 0) {
                        var r = els[i].getBoundingClientRect();
                        return {x: Math.round(r.x + r.width/2), y: Math.round(r.y + r.height/2)};
                    }
                }
            }
            return null;
        })()""" % [label.lower() for label in labels]
        pt = self.ev(expr)
        if not pt:
            return False
        return self._mouse_click(pt["x"], pt["y"])

    def body_tail(self, n: int = 30) -> str:
        body = self.ev("document.body ? document.body.innerText : ''") or ""
        lines = [line.strip() for line in body.splitlines() if line.strip()]
        return "\n".join(lines[-n:]) or "(empty page)"


def _creds():
    user = os.environ.get("YAHOO_USER")
    pwd = os.environ.get("YAHOO_PASSWORD")
    if not user:
        user = input("Yahoo email: ").strip()
    if not pwd:
        pwd = getpass.getpass("Yahoo password: ")
    return user, pwd


def main() -> None:
    pages = [t for t in list_targets(CDP) if t.type == "page"]
    if not pages:
        print("NO TABS: is the headless browser running with --remote-debugging-port=9222?")
        sys.exit(1)
    target = next((t for t in pages if "fantasysports" in t.url), pages[0])
    try:
        tab = Tab(target)
    except (CdpError, OSError) as exc:
        print(f"CDP connect failed: {exc}")
        sys.exit(1)

    print("[1] checking existing session on the league page ...")
    if tab.signed_in():
        print("ALREADY_LOGGED_IN: no login needed (profile carries the session).")
        return

    user, pwd = _creds()

    print("[2] navigating to login.yahoo.com ...")
    tab.nav(LOGIN_URL, wait=6)
    if not tab.wait_for("#login-username"):
        print("NO_USERNAME_FIELD. Page says:\n" + tab.body_tail())
        sys.exit(2)

    print("[3] typing email ...")
    tab.type_text("#login-username", user)
    if not (tab.click_label("next", "continue") or tab.click_center("#btn-next")):
        tab.click_center("input[type=submit]")

    if not tab.wait_for("#login-passwd"):
        print("NO_PASSWORD_FIELD. Page says:\n" + tab.body_tail())
        sys.exit(2)

    print("[4] typing password ...")
    tab.type_text("#login-passwd", pwd)
    if not (tab.click_label("sign in", "login", "submit") or tab.click_center("#btn-submit")):
        tab.click_center("input[type=submit]")

    print("[5] waiting through possible 2FA / trust screens ...")
    for _ in range(8):
        time.sleep(4)
        current = tab.ev("location.href") or ""
        if "fantasysports" not in current:
            # Still inside the auth flow: answer trust/continue prompts only here
            # (never risk an accidental click on the league page).
            if tab.click_label("continue", "yes", "verify"):
                print("    answered a trust/continue prompt")
                continue
        tab.nav(LEAGUE_URL, wait=6)
        if tab.signed_in():
            print("LOGGED_IN_OK: league tab is authentic (profile now persists session).")
            return
        tab.nav(LOGIN_URL, wait=4)
        if tab.wait_for("#otp-code", timeout=3) or tab.wait_for("input[name*=otp]", timeout=3):
            print("[6] 2FA code prompt detected — enter the code Yahoo sent you:")
            code = input("2FA code: ").strip()
            if tab.wait_for("#otp-code", timeout=4):
                tab.type_text("#otp-code", code)
            else:
                for css in ("input[name*=otp]", "#verification-code", "input[maxlength]"):
                    if tab.has(css):
                        tab.type_text(css, code)
                        break
            tab.click_label("verify", "continue", "submit", "next")
            continue
        tail = tab.body_tail(40).lower()
        if any(key in tail for key in ("captcha", "are you human", "enter the letters")):
            print("CAPTCHA_BLOCKED: Yahoo served an interactive challenge to headless mode.")
            print("Do one manual headful login via Screen Sharing (see docs/TEAM_OPERATOR.md),\n"
                  "then relaunch with that profile.")
            sys.exit(3)

    print("LOGIN_UNCERTAIN after retries. Last page:\n" + tab.body_tail(40))
    sys.exit(4)


if __name__ == "__main__":
    main()