"""Hybrid forecast integration tests, isolated from the real poller and data."""
import json
from datetime import datetime

import pandas as pd
import pytest

from src import ingest
from tools import live_points
from tools import prediction_live as pl
from tools import predictions_report as report


@pytest.fixture()
def web(tmp_path, monkeypatch):
    raw = tmp_path / "raw"
    raw.mkdir()
    monkeypatch.setattr(ingest, "RAW_DIR", raw)
    monkeypatch.setattr(live_points, "ARTIFACT", tmp_path / "unused.json")
    schedule = pd.DataFrame([{
        "game_id": "2026_15_ATL_WAS", "season": 2026, "week": 15, "game_type": "REG",
        "espn": 17, "home_team": "WAS", "away_team": "ATL", "home_score": None,
        "away_score": None, "spread_line": 2.5,
    }])
    schedule.to_csv(raw / "games.csv", index=False)
    out = tmp_path / "web"
    out.mkdir()
    return out


def event(state="post", score="24"):
    e = live_points.event_meta({
        "id": "17", "season": {"year": 2026, "type": 2}, "competitions": [{
            "status": {"type": {"state": state, "completed": state == "post", "name": "STATUS_FINAL"}},
            "competitors": [
                {"homeAway": "home", "team": {"abbreviation": "WSH"}, "score": score},
                {"homeAway": "away", "team": {"abbreviation": "ATL"}, "score": "14"},
            ],
        }],
    })
    return e


def test_explicit_final_updates_only_the_forecast_and_survives_week_rollover(web):
    source = ingest.RAW_DIR / "games.csv"
    prior = source.read_bytes()
    assert pl.reconcile_scores([event()]) == ([], True)
    assert pl.reconcile_scores([event()]) == ([], False)
    assert pl.reconcile_scores([]) == ([], False)
    sched = ingest.forecast_games(2026)
    assert (sched.home_score[0], sched.away_score[0]) == (24, 14)
    assert sched.provisional[0] and ingest.forecast_games().home_score[0] == 24
    assert source.read_bytes() == prior
    # A correction changes the input once. Then nflverse wins, even if the
    # current scoreboard still has its old score.
    assert pl.reconcile_scores([event(score="27")]) == ([], True)
    assert ingest.forecast_games().home_score[0] == 27
    official = ingest.load("games").assign(home_score=30, away_score=14)
    official.to_csv(source, index=False)
    assert ingest.forecast_games().home_score[0] == 30
    assert pl.reconcile_scores([event()]) == ([], True)
    assert not ingest.pending_finals()


@pytest.mark.parametrize("changes", [
    {"state": "pre"}, {"confirmed_final": False}, {"id": "99"}, {"season": 2025},
    {"season_type": 3}, {"teams": {}},
])
def test_unverified_or_mismatched_events_cannot_enter_standings(web, changes):
    assert pl.reconcile_scores([{**event(), **changes}]) == ([], False)
    assert ingest.forecast_games().home_score.isna().all()


def test_live_in_game_scores_and_probability_are_not_final_labels(web):
    game = event("in")
    game.update(espn_home_prob=0.81, private="not for the web")
    live, changed = pl.reconcile_scores([game])
    assert not changed and len(live) == 1
    assert live[0]["espn_home_prob"] == 0.81 and live[0]["home_team"] == "WAS"
    assert "private" not in live[0]
    assert ingest.forecast_games().home_score.isna().all()
    assert pl.transitions([game]) == pl.transitions([event("in", "28")])
    assert pl.transitions([game]) != pl.transitions([event()])
    assert pl.transitions([event()]) != pl.transitions([event(score="30")])
    assert pl.reconcile_scores([event()])[1]
    # Officials can put time back on the clock.
    assert pl.reconcile_scores([game])[1] and not ingest.pending_finals()


def test_public_view_is_not_the_fantasy_payload_and_stale_feed_is_ignored(web):
    report.write_json(live_points.ARTIFACT, {"captured_at": pl._time(1000), "games": {"17": event("in")},
                                            "my_team": "private", "players": {"x": {}}})
    assert pl.local_board(1020) == ([event("in")], pl._time(1000))
    assert pl.local_board(1200) is None
    assert pl.local_board(900) is None


def test_scoreboard_active_cadence_and_no_rebuild_for_clock_updates(web, monkeypatch):
    keys = report.forecast_keys()
    old = {"input_keys": keys, "generated_at": "old", "big_game": {"season": 2026},
           "predictions": [{"week": 15}], "season_summary": {}}
    report.write_json(web / "predictions.json", old)
    monkeypatch.setattr(pl, "scoreboard", lambda: ([event("in")], pl._time(500)))
    monkeypatch.setattr(pl, "releases", lambda root: ([], []))
    monkeypatch.setattr(report, "publish_forecast", lambda root: pytest.fail("clock tick ran model"))
    (web / pl.REQUEST).touch()
    status = pl.check(web, "visit")
    assert not (web / pl.REQUEST).exists()
    assert status["live"][0]["home_score"] == 24 and not status["rebuilt"]
    assert status["phase"] == "ready" and status["forecast_at"] == "old"
    delta = datetime.fromisoformat(status["next_check_at"]) - datetime.fromisoformat(status["started_at"])
    assert delta.total_seconds() == 60
    assert json.loads((web / "predictions.json").read_text()) == old


def test_final_is_published_before_downloads_and_failure_preserves_last_success(web, monkeypatch):
    report.write_json(web / pl.STATUS, {"last_success_at": "previous"})
    monkeypatch.setattr(pl, "scoreboard", lambda: ([event()], pl._time(500)))
    order = []

    def publish(path):
        order.append("publish")
        assert ingest.forecast_games().home_score[0] == 24
        report.write_json(path / "predictions.json", {
            "generated_at": "new", "input_keys": report.forecast_keys(), "big_game": {"season": 2026},
            "predictions": [{"week": 15}], "season_summary": {"provisional_finals": 1},
        })
        return True

    def failed_releases(path):
        order.append("download")
        return [], ["plays"]

    monkeypatch.setattr(report, "publish_forecast", publish)
    monkeypatch.setattr(pl, "releases", failed_releases)
    status = pl.check(web)
    assert order == ["publish", "download"]
    assert status["phase"] == "delayed" and status["last_success_at"] == "previous"
    assert status["forecast_at"] == "new" and status["provisional_finals"] == 1
    assert status["failed"] == ["plays"] and status["rebuilt"]


def test_published_forecast_survives_bad_feed_and_retries(web, monkeypatch):
    report.write_json(web / "predictions.json", {"generated_at": "old"})
    monkeypatch.setattr(pl, "scoreboard", lambda: ([], pl._time(500)))
    monkeypatch.setattr(pl, "releases", lambda root: ([], []))

    def fail(path):
        raise RuntimeError("never expose upstream details")

    monkeypatch.setattr(report, "publish_forecast", fail)
    result = pl.check(web)
    assert result["phase"] == "delayed" and "forecast" in result["failed"]
    assert "upstream details" not in (web / pl.STATUS).read_text()
    assert json.loads((web / "predictions.json").read_text()) == {"generated_at": "old"}


def test_conditional_get_304_identical_bytes_and_bad_csv_do_not_replace_source(web, monkeypatch):
    dest = ingest.RAW_DIR / "games.csv"
    prev = {"etag": "tag1", "digest": report.digest(dest)}
    before = dest.stat().st_mtime_ns
    sent = []

    class Response:
        status_code = 304
        data = dest.read_bytes()

        def __init__(self):
            self.headers = {"ETag": "tag2"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            return None

        def iter_content(self, size):
            assert self.status_code != 304
            yield self.data

    response = Response()
    monkeypatch.setattr(pl.requests, "get", lambda url, **kw: sent.append(kw["headers"]) or response)
    assert pl.revalidate("schedule", "fixture", dest, prev) == (prev, False)
    assert sent == [{"If-None-Match": "tag1"}]
    response.status_code = 200
    meta, changed = pl.revalidate("schedule", "fixture", dest, prev)
    assert not changed and meta["etag"] == "tag2"
    response.data = b"<html>error</html>"
    with pytest.raises(ValueError, match="missing required columns"):
        pl.revalidate("schedule", "fixture", dest, meta)
    assert dest.stat().st_mtime_ns == before
    assert not list(dest.parent.glob("*.live.*"))
    # A different local writer invalidates the remote validator.
    dest.write_bytes(Response.data + b"\n")
    with pytest.raises(ValueError):
        pl.revalidate("schedule", "fixture", dest, meta)
    assert sent[-1] == {}
    # A legitimate data correction replaces the file, even at the same size.
    response.data = Response.data.replace(b"2.5", b"3.5")
    meta, changed = pl.revalidate("schedule", "fixture", dest, meta)
    assert changed and meta["digest"] == report.digest(dest)
    assert ingest.load_schedule().spread_line.tolist() == [3.5]


def test_incomplete_schedule_rejected_even_if_the_known_finals_are_present(web):
    previous = ingest.RAW_DIR / "games.csv"
    data = ingest.load_schedule()
    recent = data.assign(game_id="2026_14_HOU_ATL", home_score=27, away_score=24)
    pd.concat([data, recent]).to_csv(previous, index=False)
    truncated = web / "truncated.csv"
    recent.to_csv(truncated, index=False)
    with pytest.raises(ValueError, match="dropped"):
        pl._validate(truncated, "schedule", previous)
