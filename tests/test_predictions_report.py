"""Hermetic tests for tools/predictions_report.py — the offline artifact
producer behind the native Rust analytics pages (FD nation method)."""

import json

import pandas as pd
import pytest

from tools import predictions_report as pr


@pytest.fixture()
def fake_engine(monkeypatch):
    hist = pd.DataFrame({
        "player_id": ["p1", "p1", "p2"],
        "player_display_name": ["Alpha QB", "Alpha QB", "Beta RB"],
        "position": ["QB", "QB", "RB"],
        "season": [2024, 2025, 2025],
        "week": [1, 1, 2],
        "fantasy_points": [20.0, 24.0, 12.5],
    })
    proj = pd.DataFrame({
        "player_id": ["p1", "p2"],
        "player_display_name": ["Alpha QB", "Beta RB"],
        "position": ["QB", "RB"],
        "rank": [1, 2],
        "proj_ppg": [22.0, 12.5],
        "proj_total": [374.0, 212.5],
        "last_team": ["BUF", "DET"],
        "games": [17, 17],
        "baseline_ppg": [21.0, 12.0],
        "role_share": [0.6, 0.55],
        "team_sos": [0.1, -0.2],
    })
    monkeypatch.setattr(pr.corpus, "build", lambda preset=None: {"weekly_history": hist})
    monkeypatch.setattr(pr.projections, "project_players", lambda c: proj)
    monkeypatch.setattr(pr.model, "train_and_evaluate", lambda a, b: {
        "model_no_spread": {"accuracy": 0.612, "log_loss": 0.654, "brier": 0.231},
        "model_with_spread": {"accuracy": 0.68, "log_loss": 0.616, "brier": 0.214},
        "vegas_baseline_accuracy": 0.684, "n_test": 544,
    })
    monkeypatch.setattr(pr.model, "time_series_cv", lambda seasons: {
        "mean_accuracy": 0.663,
        "folds": [{"test_season": 2024, "accuracy": 0.695}],
    })
    monkeypatch.setattr(pr.model, "train_and_persist", lambda: {"n_train": 1000})
    monkeypatch.setattr(pr, "forecast_keys", lambda: {"base": "fixture", "finals": "missing"})
    monkeypatch.setattr(pr, "forecast_coverage", lambda: {"finals": 1, "complete": True})
    monkeypatch.setattr(pr.ingest, "load_schedule", lambda season: pd.DataFrame({
        "week": [1], "home_team": ["BUF"], "away_team": ["KC"], "home_score": [27], "away_score": [20],
    }))
    monkeypatch.setattr(pr.model, "predict_2026", lambda week=None: pd.DataFrame({
        "week": [1], "gameday": ["2026-09-10"], "home_team": ["BUF"], "away_team": ["KC"],
        "home_win_prob": [0.62], "epa_diff": [0.08], "spread": [None],
        "model": ["no_spread"], "played": [True], "home_score": [27], "away_score": [20],
        "correct": [True],
    }))
    monkeypatch.setattr(pr.playoffs, "predict_big_game", lambda **kwargs: {
        "season": 2026, "as_of_week": 13, "games_played": 193, "games_remaining": 79,
        "n_sims": 5000, "model_variant": "calibrated_no_spread_neutral",
        "predicted_winner": {"team": "SF", "name": "San Francisco 49ers", "record": "11-1",
                             "win_big_game_pct": 23.6, "make_big_game_pct": 42.7},
        "afc_favorite": {"team": "BUF", "name": "Buffalo Bills", "record": "10-2",
                         "win_big_game_pct": 13.7, "make_big_game_pct": 26.4},
        "nfc_favorite": {"team": "SF", "name": "San Francisco 49ers", "record": "11-1",
                         "win_big_game_pct": 23.6, "make_big_game_pct": 42.7},
        "projected_matchup": {"afc_team": "BUF", "afc_name": "Buffalo Bills", "afc_record": "10-2",
                              "nfc_team": "SF", "nfc_name": "San Francisco 49ers", "nfc_record": "11-1",
                              "matchup_pct": 11.1, "afc_win_prob": 45.2, "nfc_win_prob": 54.8,
                              "favored": "SF", "favored_name": "San Francisco 49ers"},
        "top_matchups": [],
        "teams": [],
    })

    def ratings(season, week, refresh=False):
        if season == 2022 and week == 1:
            return pd.DataFrame()  # no strictly-prior season
        return pd.DataFrame({"team": ["BUF"], "off_epa_per_play": [0.12],
                             "def_epa_allowed_per_play": [None]})
    monkeypatch.setattr(pr.features, "team_ratings_asof", ratings)
    monkeypatch.setattr(pr.ingest, "load_pbp",
                        lambda season: pd.DataFrame({"posteam": ["BUF", "KC"]}))
    monkeypatch.setattr(pr.features, "strategy_breakdown",
                        lambda pbp, team: {"overall": {"epa_per_play": 0.1,
                                                       "success_rate": 0.45, "n": 100}})
    monkeypatch.setattr(pr.analysis, "sos_ranking",
                        lambda c: pd.DataFrame({"rank": [1], "team": ["BUF"], "sos": [0.3]}))
    return hist


def test_eval_split_uses_latest_seasons():
    """The holdout must track PBP_SEASONS, not hardcode 2024/2025."""
    assert pr.EVAL_TEST_SEASONS == tuple(pr.PBP_SEASONS[-2:])
    assert pr.EVAL_TRAIN_SEASONS == tuple(pr.PBP_SEASONS[:-2])
    assert set(pr.EVAL_TRAIN_SEASONS).isdisjoint(pr.EVAL_TEST_SEASONS)


def test_build_all_writes_every_artifact(tmp_path, fake_engine):
    summary = pr.build_all(tmp_path)
    assert summary["errors"] == {}
    assert set(summary["sections"]) == {
        "dashboard", "modelcard", "players", "predictions", "ratings", "strategy", "sos"}
    for name in ("dashboard.json", "players.json", "predictions.json",
                 "ratings.json", "strategy.json", "sos.json", "modelcard.json"):
        payload = json.loads((tmp_path / name).read_text())  # valid JSON, no NaN
        assert payload["generated_at"]


def test_unchanged_refresh_skips_model_and_preserves_publication(tmp_path, fake_engine, monkeypatch):
    assert pr.publish_forecast(tmp_path)
    path = tmp_path / "predictions.json"
    old = path.stat().st_mtime_ns
    monkeypatch.setattr(pr.model, "train_and_persist", lambda: pytest.fail("refit"))
    monkeypatch.setattr(pr.playoffs, "predict_big_game", lambda **kw: pytest.fail("simulated"))
    assert pr.publish_forecast(tmp_path) is False
    assert path.stat().st_mtime_ns == old


def test_score_only_update_reuses_prior_weeks_and_refit_is_not_needed(tmp_path, fake_engine, monkeypatch):
    pr.publish_forecast(tmp_path)
    old = json.loads((tmp_path / "predictions.json").read_text())
    monkeypatch.setattr(pr, "forecast_keys", lambda: {"base": "fixture", "finals": "changed"})
    monkeypatch.setattr(pr.model, "train_and_persist", lambda: pytest.fail("refit"))
    monkeypatch.setattr(pr.model, "forecast_bundle", lambda: {})
    calls = []
    simulate = pr.playoffs.predict_big_game

    def track(**kw):
        calls.append(kw["as_of_week"])
        return simulate(**kw)

    monkeypatch.setattr(pr.playoffs, "predict_big_game", track)
    assert pr.publish_forecast(tmp_path)
    current = json.loads((tmp_path / "predictions.json").read_text())
    assert calls == [None]
    assert current["big_game_by_week"]["12"] == old["big_game_by_week"]["12"]
    assert current["big_game"] == current["big_game_by_week"]["13"]


def test_refresh_error_does_not_replace_last_good_snapshot(tmp_path, fake_engine, monkeypatch):
    pr.publish_forecast(tmp_path)
    path = tmp_path / "predictions.json"
    prior = path.read_bytes()
    monkeypatch.setattr(pr, "forecast_keys", lambda: {"base": "updated"})
    monkeypatch.setattr(pr.model, "predict_2026", lambda week: pd.DataFrame())
    with pytest.raises(RuntimeError, match="keeping last forecast"):
        pr.publish_forecast(tmp_path)
    assert path.read_bytes() == prior


def test_dashboard_and_modelcard_shapes(tmp_path, fake_engine):
    pr.build_all(tmp_path)
    d = json.loads((tmp_path / "dashboard.json").read_text())
    assert d["projections"][0]["player_display_name"] == "Alpha QB"
    assert d["backtest"]["vegas"] == 0.684
    assert d["backtest"]["cv_folds"][0]["test_season"] == 2024
    mc = json.loads((tmp_path / "modelcard.json").read_text())
    assert mc["evaluation"]["n_test"] == 544
    assert mc["cv"]["mean_accuracy"] == 0.663


def test_player_files_history_and_projection(tmp_path, fake_engine):
    pr.build_all(tmp_path)
    p1 = json.loads((tmp_path / "players" / "p1.json").read_text())
    assert p1["name"] == "Alpha QB" and p1["pos"] == "QB"
    assert [h["season"] for h in p1["history"]] == [2024, 2025]
    assert p1["history"][0]["ppg"] == 20.0
    assert p1["projection"]["proj_ppg"] == 22.0
    p2 = json.loads((tmp_path / "players" / "p2.json").read_text())
    assert p2["projection"]["proj_total"] == 212.5


def test_ratings_empty_week1_2022_and_nan_filled(tmp_path, fake_engine):
    pr.build_all(tmp_path)
    r = json.loads((tmp_path / "ratings.json").read_text())
    assert r["ratings"]["2022-1"] == []          # honest empty, not fabricated
    row = r["ratings"]["2025-3"][0]
    assert row["def_epa_allowed_per_play"] == 0  # fillna(0) like the Flask page
    assert r["seasons"] == sorted(set(r["seasons"]))


def test_strategy_all_teams_and_seasons(tmp_path, fake_engine):
    pr.build_all(tmp_path)
    s = json.loads((tmp_path / "strategy.json").read_text())
    for season in s["seasons"]:
        assert set(s["strategy"][str(season)]) == {"BUF", "KC"}


def test_section_failure_is_fail_soft(tmp_path, fake_engine, monkeypatch):
    def boom(week=None):
        raise RuntimeError("model unavailable")
    monkeypatch.setattr(pr.model, "predict_2026", boom)
    summary = pr.build_all(tmp_path)
    assert "predictions" in summary["errors"]
    assert not (tmp_path / "predictions.json").exists()
    # the other sections still landed
    assert (tmp_path / "players.json").exists()
    assert (tmp_path / "sos.json").exists()


def test_predictions_null_spread_stays_null(tmp_path, fake_engine):
    pr.build_all(tmp_path)
    p = json.loads((tmp_path / "predictions.json").read_text())
    assert p["predictions"][0]["spread"] is None
    assert p["weeks"] == list(range(1, 19))
    assert p["big_game"]["predicted_winner"]["team"] == "SF"
    assert p["season_summary"]["model_correct"] == 1
    assert p["season_summary"]["model_accuracy"] == 1.0
    assert p["season_summary"]["coverage"]["complete"]
    assert len(p["big_game_timeline"]) == 14
    assert p["big_game_by_week"]["13"] == p["big_game"]


def test_upset_watch_needs_real_moneylines_and_ignores_spread_model():
    # Even a huge model disagreement isn't a market comparison without a quote.
    row = {"week": 15, "home_team": "ATL", "away_team": "NO", "no_spread_prob": 0.41,
           "home_win_prob": 0.80, "spread": 2.5, "played": False}
    assert not pr.upset_candidates([row, dict(row, market_prob=0.5)])
    quoted = dict(row, market_prob=0.61)
    out = pr.upset_candidates([quoted, dict(quoted, played=True)])
    assert len(out) == 1
    assert out[0]["underdog"] == "NO" and out[0]["dog_mkt_pct"] == 39.0
    assert out[0]["edge_pct"] == 20.0


def test_refresh_includes_weekly_player_feed(tmp_path, fake_engine, monkeypatch):
    calls = []
    monkeypatch.setattr(pr.ingest, "download", lambda name, **kw: calls.append((name, kw)))
    monkeypatch.setattr(pr.ingest, "download_asset", lambda tag, name, **kw: calls.append((tag, kw)))
    pr.build_all(tmp_path, refresh=True)
    assert [c[0] for c in calls] == ["games", "pbp", "player_week_stats"]
    assert all(kw["refresh"] for _, kw in calls)


def test_bracket_check_precedes_playoffs_and_separates_winner_from_favorite(monkeypatch):
    def replay(season, as_of_week, n_sims, seed):
        assert season == 2025 and as_of_week == 18
        rows = [{"team": "SF", "win_big_game_pct": 20.0}, {"team": "BUF", "win_big_game_pct": 10.0}]
        return {"teams": rows, "predicted_winner": rows[0]}
    monkeypatch.setattr(pr.playoffs, "predict_big_game", replay)
    sb = {"season": 2025, "winner": "BUF"}
    pr.add_bracket_replays({"postseason": {"super_bowls": [sb]}})
    assert sb["after_week_18"] == {"favorite": "SF", "favorite_pct": 20.0, "winner_pct": 10.0}