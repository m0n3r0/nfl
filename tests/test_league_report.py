"""Hermetic tests for tools/league_report.py WAF handling."""

import contextlib
import json
import sys
import types

import pytest

sys.path.insert(0, "tools")

import league_report  # noqa: E402
from yahoo.league import LeagueReadError, LeagueWafBlocked  # noqa: E402


class FakeClient:
    def __init__(self):
        self.urls = []

    def navigate(self, url, expected, timeout=25):
        assert expected(url)
        self.urls.append(url)
        return url


@pytest.fixture
def harness(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["league_report.py"])
    monkeypatch.setattr(league_report, "find_team_target", lambda endpoint: object())
    # Default: the scoreboard section is absent. The real reader raises
    # LeagueReadError when nothing parses (it never returns empty), so the
    # stub mirrors that; tests that care override with their own stub.
    def no_scoreboard(client):
        raise LeagueReadError("no scoreboard in fixture")
    monkeypatch.setattr(league_report, "scoreboard", no_scoreboard)
    # Default: no logos in the fixture. The real path evaluates on the page
    # and downloads from CDNs; tests that care override these stubs.
    monkeypatch.setattr(league_report, "team_logos", lambda client: {})
    monkeypatch.setattr(league_report, "sync_logos", lambda logos: {})
    monkeypatch.setattr(league_report, "my_roster", lambda client: ())
    client = FakeClient()

    @contextlib.contextmanager
    def ctx(target, endpoint, timeout):
        yield client
    monkeypatch.setattr(league_report, "CdpClient", ctx)
    return client


def test_waf_block_reports_status_and_skips_restore(harness, monkeypatch, capsys):
    def blocked(client):
        raise LeagueWafBlocked("denied")
    monkeypatch.setattr(league_report, "standings", blocked)

    assert league_report.main() == 2
    out = json.loads(capsys.readouterr().out)
    assert out == {"status": "waf_blocked"}
    assert harness.urls == []  # restore skipped: no extra request into the block


def test_green_run_reports_and_restores(harness, monkeypatch, capsys):
    monkeypatch.setattr(league_report, "standings", lambda client: ())
    monkeypatch.setattr(league_report, "matchup",
                        lambda client: types.SimpleNamespace(as_dict=lambda: {"week": 1}))

    assert league_report.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"standings": [], "matchup": {"week": 1}}
    assert harness.urls == [f"{league_report.BASE}{league_report.TEAM_PATH}"]


def test_out_failure_still_prints_report_and_exits_0(harness, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(sys, "argv", ["league_report.py", "--out", str(tmp_path / "x.json")])
    monkeypatch.setattr(league_report, "standings", lambda client: ())
    monkeypatch.setattr(league_report, "matchup",
                        lambda client: types.SimpleNamespace(as_dict=lambda: {"week": 1}))

    def explode(path, report):
        raise OSError("disk full")
    monkeypatch.setattr(league_report, "write_report", explode)

    assert league_report.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"standings": [], "matchup": {"week": 1}}


def test_waf_block_is_not_persisted_over_good_snapshot(harness, monkeypatch, capsys, tmp_path):
    out_path = tmp_path / "league.json"
    out_path.write_text('{"standings": [{"team": "Good Data"}]}', encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["league_report.py", "--out", str(out_path)])

    def blocked(client):
        raise LeagueWafBlocked("denied")
    monkeypatch.setattr(league_report, "standings", blocked)

    assert league_report.main() == 2
    assert json.loads(capsys.readouterr().out) == {"status": "waf_blocked"}
    assert "Good Data" in out_path.read_text()  # previous snapshot untouched


def test_waf_block_skips_audit_too(harness, monkeypatch, capsys, tmp_path):
    audit_path = tmp_path / "league.jsonl"
    monkeypatch.setattr(sys, "argv", ["league_report.py", "--audit", str(audit_path)])

    def blocked(client):
        raise LeagueWafBlocked("denied")
    monkeypatch.setattr(league_report, "standings", blocked)

    assert league_report.main() == 2
    assert not audit_path.exists()  # throttle stubs never enter the history


def test_roster_failure_degrades_to_rosterless_report(harness, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["league_report.py", "--opponent-roster"])
    monkeypatch.setattr(league_report, "standings", lambda client: ())
    monkeypatch.setattr(league_report, "matchup",
                        lambda client: types.SimpleNamespace(as_dict=lambda: {"week": 1}))

    def explode(client):
        raise LeagueReadError("markup changed")
    monkeypatch.setattr(league_report, "opponent_team_id", explode)

    assert league_report.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"standings": [], "matchup": {"week": 1}}  # no roster keys, no crash


def test_roster_phase_waf_still_exits_2_and_skips_restore(harness, monkeypatch, capsys, tmp_path):
    out_path = tmp_path / "league.json"
    out_path.write_text('{"standings": [{"team": "Good Data"}]}', encoding="utf-8")
    audit_path = tmp_path / "league.jsonl"
    monkeypatch.setattr(sys, "argv", ["league_report.py", "--opponent-roster",
                                      "--out", str(out_path), "--audit", str(audit_path)])
    monkeypatch.setattr(league_report, "standings", lambda client: ())
    monkeypatch.setattr(league_report, "matchup",
                        lambda client: types.SimpleNamespace(as_dict=lambda: {"week": 1}))

    def blocked(client):
        raise LeagueWafBlocked("denied")
    monkeypatch.setattr(league_report, "opponent_team_id", blocked)

    assert league_report.main() == 2  # never downgraded to a roster-less green run
    assert json.loads(capsys.readouterr().out) == {"status": "waf_blocked"}
    assert harness.urls == []  # no restore navigation into the active block
    assert "Good Data" in out_path.read_text()
    assert not audit_path.exists()


def _green_stubs(monkeypatch):
    monkeypatch.setattr(league_report, "standings", lambda client: ())
    monkeypatch.setattr(league_report, "matchup",
                        lambda client: types.SimpleNamespace(as_dict=lambda: {"week": 1}))


def test_all_rosters_excludes_own_team(harness, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv",
                        ["league_report.py", "--all-rosters", "--roster-delay", "0"])
    _green_stubs(monkeypatch)
    from yahoo.team import TEAM_ID
    monkeypatch.setattr(league_report, "team_ids",
                        lambda client: {"Team Alpha": "3", "Shiba Innu": TEAM_ID,
                                        "Team Beta": "4"})
    called_with = []
    monkeypatch.setattr(league_report, "opponent_roster",
                        lambda client, tid: called_with.append(tid) or [{"name": f"Player {tid}"}])

    assert league_report.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["rosters"] == {"Team Alpha": [{"name": "Player 3"}],
                              "Team Beta": [{"name": "Player 4"}]}
    assert TEAM_ID not in called_with  # ours is never read


def test_all_rosters_default_pacing_is_10s(harness, monkeypatch, capsys):
    """WAF pacing defaults to 10s between team pages (was 3s, too aggressive
    now that game-day windows do full reads as well as the nightly one)."""
    monkeypatch.setattr(sys, "argv", ["league_report.py", "--all-rosters"])
    _green_stubs(monkeypatch)
    monkeypatch.setattr(league_report, "team_ids",
                        lambda client: {"A": "3", "B": "4", "C": "5"})
    monkeypatch.setattr(league_report, "opponent_roster",
                        lambda client, tid: [{"name": f"Player {tid}"}])
    sleeps = []
    monkeypatch.setattr(league_report.time, "sleep", lambda seconds: sleeps.append(seconds))

    assert league_report.main() == 0
    capsys.readouterr()
    assert sleeps.count(10.0) == 2  # between 3 opponent reads
    assert 3.0 not in sleeps


def test_all_rosters_reads_ids_before_leaving_standings_page(harness, monkeypatch, capsys):
    """team_ids only works on the standings page; the order is load-bearing."""
    monkeypatch.setattr(sys, "argv",
                        ["league_report.py", "--all-rosters", "--roster-delay", "0"])
    calls = []
    monkeypatch.setattr(league_report, "standings",
                        lambda client: calls.append("standings") or ())
    monkeypatch.setattr(league_report, "team_ids",
                        lambda client: calls.append("team_ids") or {"Team Alpha": "3"})
    monkeypatch.setattr(league_report, "matchup",
                        lambda client: calls.append("matchup") or
                        types.SimpleNamespace(as_dict=lambda: {"week": 1}))
    monkeypatch.setattr(league_report, "opponent_roster",
                        lambda client, tid: [{"name": "Player 3"}])

    assert league_report.main() == 0
    assert calls == ["standings", "team_ids", "matchup"]


def test_all_rosters_per_team_failure_degrades(harness, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv",
                        ["league_report.py", "--all-rosters", "--roster-delay", "0"])
    _green_stubs(monkeypatch)
    monkeypatch.setattr(league_report, "team_ids",
                        lambda client: {"Team Alpha": "3", "Team Beta": "4"})

    def flaky(client, tid):
        if tid == "3":
            raise LeagueReadError("markup changed")
        return [{"name": "Player 4"}]
    monkeypatch.setattr(league_report, "opponent_roster", flaky)

    assert league_report.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["rosters"] == {"Team Beta": [{"name": "Player 4"}]}


def test_all_rosters_waf_keeps_full_contract(harness, monkeypatch, capsys, tmp_path):
    out_path = tmp_path / "league.json"
    monkeypatch.setattr(sys, "argv", ["league_report.py", "--all-rosters",
                                      "--roster-delay", "0", "--out", str(out_path)])
    _green_stubs(monkeypatch)
    monkeypatch.setattr(league_report, "team_ids",
                        lambda client: {"Team Alpha": "3"})

    def blocked(client, tid):
        raise LeagueWafBlocked("denied")
    monkeypatch.setattr(league_report, "opponent_roster", blocked)

    assert league_report.main() == 2
    assert json.loads(capsys.readouterr().out) == {"status": "waf_blocked"}
    assert harness.urls == []  # no restore navigation into the block
    assert not out_path.exists()


def test_scoreboard_rides_standings_page_and_lands_in_report(harness, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(league_report, "standings",
                        lambda client: calls.append("standings") or ())
    monkeypatch.setattr(league_report, "scoreboard",
                        lambda client: calls.append("scoreboard") or
                        [types.SimpleNamespace(as_dict=lambda: {"week": 1, "team1": "A"})])
    monkeypatch.setattr(league_report, "matchup",
                        lambda client: calls.append("matchup") or
                        types.SimpleNamespace(as_dict=lambda: {"week": 1}))

    assert league_report.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["scoreboard"] == [{"week": 1, "team1": "A"}]
    # Load-bearing order: scoreboard evaluates on the page standings() loaded,
    # before matchup() navigates away.
    assert calls == ["standings", "scoreboard", "matchup"]


def test_scoreboard_failure_degrades_but_waf_still_aborts(harness, monkeypatch, capsys):
    _green_stubs(monkeypatch)

    def explode(client):
        raise LeagueReadError("markup changed")
    monkeypatch.setattr(league_report, "scoreboard", explode)

    assert league_report.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert "scoreboard" not in out  # bonus read fails soft, core stands

    from yahoo.cdp import CdpError

    def hiccup(client):
        raise CdpError("websocket dropped")
    monkeypatch.setattr(league_report, "scoreboard", hiccup)

    assert league_report.main() == 0  # a CDP hiccup on the free read degrades too
    assert "scoreboard" not in json.loads(capsys.readouterr().out)

    def blocked(client):
        raise LeagueWafBlocked("denied")
    monkeypatch.setattr(league_report, "scoreboard", blocked)

    assert league_report.main() == 2  # a block is never downgraded to a warning
    assert json.loads(capsys.readouterr().out) == {"status": "waf_blocked"}


def test_light_run_merges_out_and_keeps_prior_rosters(harness, monkeypatch, capsys, tmp_path):
    out_path = tmp_path / "league.json"
    out_path.write_text(json.dumps({
        "captured_at": "2026-09-13T12:19:00+00:00",
        "standings": [{"team": "Team Alpha", "points_for": 10.5}],
        "rosters": {"Team Alpha": [{"name": "Player 3"}]},
        "opponent_team_id": "3",
        "opponent_roster": [{"name": "Player 3"}],
    }), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["league_report.py", "--light", "--out", str(out_path)])
    _green_stubs(monkeypatch)
    monkeypatch.setattr(league_report, "team_ids",
                        lambda client: (_ for _ in ()).throw(AssertionError("light reads no ids")))
    monkeypatch.setattr(league_report, "opponent_roster",
                        lambda client, tid: (_ for _ in ()).throw(AssertionError("light reads no rosters")))

    assert league_report.main() == 0
    persisted = json.loads(out_path.read_text())
    assert persisted["rosters"] == {"Team Alpha": [{"name": "Player 3"}]}  # survives
    assert persisted["opponent_roster"] == [{"name": "Player 3"}]
    assert persisted["matchup"] == {"week": 1}  # refreshed
    assert persisted["captured_at"] != "2026-09-13T12:19:00+00:00"  # re-stamped


def test_light_conflicts_with_roster_flags(harness, monkeypatch, capsys):
    for flag in ("--all-rosters", "--opponent-roster"):
        monkeypatch.setattr(sys, "argv", ["league_report.py", "--light", flag])
        with pytest.raises(SystemExit):
            league_report.main()
        assert "--light" in capsys.readouterr().err


def test_light_merge_tolerates_corrupt_and_stub_snapshots(harness, monkeypatch, capsys, tmp_path):
    out_path = tmp_path / "league.json"
    monkeypatch.setattr(sys, "argv", ["league_report.py", "--light", "--out", str(out_path)])
    _green_stubs(monkeypatch)

    out_path.write_text("{not json", encoding="utf-8")  # corrupt
    assert league_report.main() == 0
    persisted = json.loads(out_path.read_text())  # plain write, still valid JSON
    assert persisted["matchup"] == {"week": 1}

    out_path.write_text(json.dumps({"status": "waf_blocked",
                                    "captured_at": "2026-09-13T00:00:00+00:00"}),
                        encoding="utf-8")  # leftover stub (written by hand, say)
    assert league_report.main() == 0
    persisted = json.loads(out_path.read_text())
    assert "status" not in persisted  # a healthy merge never carries the stub flag
    assert persisted["captured_at"] != "2026-09-13T00:00:00+00:00"


# --- artifact writers (moved from test_web.py when Flask stopped serving
# the fantasy pages; nfl-webd reads these artifacts natively) ---

def test_write_report_sequential_writes_and_no_tmp_residue(tmp_path):
    out = tmp_path / "league.json"
    league_report.write_report(str(out), {"standings": [{"team": "First"}]})
    league_report.write_report(str(out), {"standings": [{"team": "Second"}]})
    persisted = json.loads(out.read_text())
    assert persisted["standings"] == [{"team": "Second"}]
    assert list(tmp_path.glob("*.tmp")) == []  # unique tmp files cleaned up


def test_league_report_write_report_atomic(tmp_path):
    out = tmp_path / "sub" / "league-report.json"
    league_report.write_report(str(out), {"standings": []})
    persisted = json.loads(out.read_text())
    assert persisted["standings"] == []
    assert "captured_at" in persisted  # persisted copy is timestamped
    assert not (tmp_path / "sub" / "league-report.json.tmp").exists()


def test_append_audit_appends_stamped_lines(tmp_path):
    out = tmp_path / "sub" / "league.jsonl"
    league_report.append_audit(str(out), {"standings": []})
    league_report.append_audit(str(out), {"standings": [{"team": "X"}]})
    lines = out.read_text().splitlines()
    assert len(lines) == 2
    first, second = (json.loads(l) for l in lines)
    assert first["standings"] == [] and "captured_at" in first
    assert second["standings"] == [{"team": "X"}]


def test_update_roster_replaces_one_team_and_preserves_captured_at(tmp_path):
    path = tmp_path / "league-report.json"
    roster_a = [{"name": "Old A", "team": "SF", "position": "QB",
                 "slot": "BN", "injury_status": "", "proj": 1.0}]
    roster_b = [{"name": "Old B", "team": "MIN", "position": "QB",
                 "slot": "QB", "injury_status": "", "proj": 2.0}]
    report = {
        "captured_at": "2026-12-14T00:00:00+00:00",
        "scoreboard": [{"team1": "A", "team2": "B",
                        "score1": 1.0, "score2": 2.0}],
        "rosters": {"A": roster_a, "B": roster_b},
    }
    path.write_text(json.dumps(report))

    fresh = [{"name": "New A", "team": "SF", "position": "QB",
              "slot": "QB", "injury_status": "Q", "proj": 20.5}]
    assert league_report.update_roster(path, "A", fresh) is True

    updated = json.loads(path.read_text())
    assert updated["captured_at"] == report["captured_at"]
    assert updated["rosters"]["A"] == [{
        "name": "New A", "team": "SF", "position": "QB", "slot": "QB",
        "injury_status": "Q", "proj": 20.5,
    }]
    assert updated["rosters"]["B"] == roster_b
    assert updated["rosters_updated_at"] > report["captured_at"]


def test_update_roster_without_rosters_map_is_noop(tmp_path):
    path = tmp_path / "league-report.json"
    path.write_text(json.dumps({"captured_at": "2026-12-14T00:00:00+00:00"}))
    assert league_report.update_roster(
        path, "A", [{"name": "X", "team": "SF", "position": "QB",
                     "slot": "QB", "injury_status": "", "proj": 1.0}]) is False
    assert json.loads(path.read_text()) == {"captured_at": "2026-12-14T00:00:00+00:00"}
