"""Hermetic tests for tools/preflight.py auth-probe interpretation."""

import sys

sys.path.insert(0, "tools")

import preflight  # noqa: E402
from yahoo.cdp import Target  # noqa: E402


def _team_target(tid: str = "t1") -> Target:
    return Target(id=tid, type="page", title="FD nation",
                  url="https://football.fantasysports.yahoo.com/f1/1329011/2",
                  websocket_url=f"ws://127.0.0.1:9222/devtools/page/{tid}")


def test_wait_for_team_tab_returns_immediately_when_present(monkeypatch):
    calls = []
    monkeypatch.setattr(preflight, "list_targets",
                        lambda endpoint: calls.append(1) or [_team_target()])
    assert len(preflight._wait_for_team_tab("http://cdp", timeout=1)) == 1
    assert len(calls) == 1


def test_wait_for_team_tab_polls_until_startup_tab_lands(monkeypatch):
    pages = iter([[], [], [_team_target()]])
    monkeypatch.setattr(preflight, "list_targets",
                        lambda endpoint: next(pages, [_team_target()]))
    matches = preflight._wait_for_team_tab("http://cdp", timeout=2)
    assert len(matches) == 1


def test_wait_for_team_tab_times_out_with_no_match(monkeypatch):
    monkeypatch.setattr(preflight, "list_targets", lambda endpoint: [])
    assert preflight._wait_for_team_tab("http://cdp", timeout=0.01) == []


class _FakeClient:
    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def evaluate(self, *args, **kwargs):
        return {"status": 200, "doge": True, "denied": False}


def _stub_preflight_env(monkeypatch, matches):
    monkeypatch.setattr(preflight, "cdp_alive", lambda *a, **k: True)
    monkeypatch.setattr(preflight, "_wait_for_team_tab", lambda *a, **k: matches)
    monkeypatch.setattr(preflight, "_wait_ready", lambda *a, **k: True)
    monkeypatch.setattr(preflight, "CdpClient", _FakeClient)
    created = []
    monkeypatch.setattr(preflight, "_new_tab",
                        lambda endpoint, url: created.append(url) or "new-id")
    return created


def test_preflight_reuses_late_team_tab_without_opening_another(monkeypatch):
    created = _stub_preflight_env(monkeypatch, [_team_target()])
    report = preflight.preflight()
    assert created == []
    assert report["team_tab"] is True
    assert "team_tab_ambiguous" not in report


def test_preflight_flags_ambiguity_without_adding_a_third_tab(monkeypatch):
    created = _stub_preflight_env(monkeypatch, [_team_target("a"), _team_target("b")])
    report = preflight.preflight()
    assert created == []
    assert report["team_tab_ambiguous"] is True


def test_preflight_still_creates_tab_when_wait_finds_none(monkeypatch):
    created = _stub_preflight_env(monkeypatch, [])
    refreshed = {"new-id": _team_target("new-id")}
    monkeypatch.setattr(preflight, "list_targets", lambda endpoint: list(refreshed.values()))
    report = preflight.preflight()
    assert len(created) == 1
    assert report["team_tab"] is True


def test_probe_authed_when_200_and_doge():
    flags = preflight._probe_flags({"status": 200, "doge": True, "denied": False})
    assert flags == {"waf_blocked": False, "auth": True}


def test_probe_waf_block_is_not_a_logout():
    flags = preflight._probe_flags({"status": 200, "doge": True, "denied": True})
    assert flags["waf_blocked"] is True
    assert flags["auth"] is False


def test_probe_status_999_means_waf_block():
    flags = preflight._probe_flags({"status": 999, "doge": False})
    assert flags["waf_blocked"] is True
    assert flags["auth"] is False


def test_probe_unreachable_is_neither_blocked_nor_authed():
    assert preflight._probe_flags({"status": 0, "doge": False, "error": "netdown"}) == \
        {"waf_blocked": False, "auth": False}
    assert preflight._probe_flags(None) == {"waf_blocked": False, "auth": False}


def test_main_exits_3_on_waf_block(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["preflight.py"])
    monkeypatch.setattr(preflight, "preflight",
                        lambda endpoint, url: {"cdp": True, "team_tab": True,
                                               "auth": False, "waf_blocked": True})
    assert preflight.main() == 3
