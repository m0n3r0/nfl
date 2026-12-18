"""Render checks for the launchd agent templates (browser + web + roster)."""

import sys

import pytest

sys.path.insert(0, "tools")

import install_launchd  # noqa: E402


def test_browser_template_renders_repo_root():
    plist = install_launchd.render("browser")
    assert plist["Label"] == "com.fdnation.browser"
    args = plist["ProgramArguments"]
    assert any(a.endswith("tools/preflight.py") for a in args)
    assert all("@REPO_ROOT@" not in a for a in args)


def test_web_template_renders_axum_front_door():
    plist = install_launchd.render("web")
    assert plist["Label"] == "com.fdnation.web"
    assert plist["KeepAlive"] is True
    (program,) = plist["ProgramArguments"]
    assert program.endswith("rust/target/release/nfl-webd")
    assert "@REPO_ROOT@" not in program
    env = plist["EnvironmentVariables"]
    assert env["NFL_WEBD_BIND"] == "127.0.0.1:5000"
    assert "NFL_WEBD_BACKEND" not in env  # no upstream anymore
    assert "@REPO_ROOT@" not in env["NFL_WEBD_ROOT"]
    assert plist["StandardOutPath"].endswith("logs/web.log")


def test_predreport_template_renders_calendar_producer():
    plist = install_launchd.render("predreport")
    assert plist["Label"] == "com.fdnation.predreport"
    assert plist["RunAtLoad"] is True
    python, script, flag = plist["ProgramArguments"]
    assert python.endswith(".venv/bin/python")
    assert script.endswith("tools/predictions_report.py")
    assert flag == "--refresh"
    assert "@REPO_ROOT@" not in script
    cal = plist["StartCalendarInterval"]
    assert {"Hour": 6, "Minute": 12} in cal          # daily
    assert {"Weekday": 3, "Hour": 21, "Minute": 5} in cal  # post-refresh Wed
    assert plist["StandardOutPath"].endswith("logs/predictions-report.log")


def test_predlive_template_is_a_single_supervised_worker():
    plist = install_launchd.render("predlive")
    assert plist["Label"] == "com.fdnation.predlive"
    assert plist["KeepAlive"] and plist["RunAtLoad"]
    python, script, flag = plist["ProgramArguments"]
    assert python.endswith(".venv/bin/python")
    assert script.endswith("/tools/prediction_live.py") and flag == "--loop"
    assert "@REPO_ROOT@" not in script
    assert plist["ThrottleInterval"] >= 10


def test_unknown_agent_rejected():
    with pytest.raises(ValueError, match="unknown agent"):
        install_launchd.render("nope")


def test_livepoints_template_renders_loop_poller():
    plist = install_launchd.render("livepoints")
    assert plist["Label"] == "com.fdnation.livepoints"
    assert plist["KeepAlive"] is True
    python, script, flag = plist["ProgramArguments"]
    assert python.endswith(".venv/bin/python")
    assert script.endswith("tools/live_points.py")
    assert flag == "--loop"
    assert "@REPO_ROOT@" not in script
    assert plist["StandardOutPath"].endswith("logs/live-points.log")


def test_league_roster_template_renders_full_refresh_loop():
    plist = install_launchd.render("league-roster")
    assert plist["Label"] == "com.fdnation.league-roster"
    assert plist["StartInterval"] == 1800
    python, script = plist["ProgramArguments"]
    assert python.endswith(".venv/bin/python")
    assert script.endswith("tools/roster_refresh.py")
    assert "@REPO_ROOT@" not in script
    assert plist["StandardOutPath"].endswith("logs/roster-refresh.log")


def test_install_reloads_with_bootout_and_bootstrap(monkeypatch, tmp_path):
    calls = []

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(args, **kwargs):
        calls.append(args)
        return Result()

    monkeypatch.setattr(install_launchd.subprocess, "run", fake_run)
    monkeypatch.setattr(install_launchd.os, "getuid", lambda: 501)
    monkeypatch.setattr(
        install_launchd, "dest_path",
        lambda agent: tmp_path / f"{agent}.plist",
    )

    dest = install_launchd.install("league-roster", load=True)

    assert calls[0] == [
        "launchctl", "bootout", "gui/501/com.fdnation.league-roster"
    ]
    assert calls[1][:2] == ["launchctl", "bootstrap"]
    assert calls[1][2:] == ["gui/501", str(dest)]
    assert all(call[:2] != ["launchctl", "unload"] for call in calls)
    assert dest.exists()
