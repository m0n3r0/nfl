"""Probability model tests with no downloaded data or fitted artifact."""

import numpy as np
import pandas as pd
import pytest

from src import features, model


def _frame():
    rng = np.random.default_rng(4)
    x = pd.DataFrame(rng.normal(size=(80, len(features.FEATURE_COLS))), columns=features.FEATURE_COLS)
    x["season"] = np.repeat([2024, 2025], 40)
    x["week"] = 1
    x["game_type"] = "REG"
    x["margin"] = np.where(x.strength_diff > 0, 10, -7)
    x["home_win"] = (x.margin > 0).astype(int)
    x["spread"] = rng.normal(size=len(x))
    return x


def test_neutral_symmetry_and_fitted_margin():
    est = model._fit(_frame())["no_spread"]
    x = np.ones((1, len(features.FEATURE_COLS)))
    x[:, features.FEATURE_COLS.index("home_field")] = 0
    assert est.predict(x)[0] == pytest.approx(-est.predict(-x)[0])
    assert est.predict_proba(x)[0, 1] + est.predict_proba(-x)[0, 1] == pytest.approx(1)
    assert est.predict_proba(x * 0)[0, 1] == pytest.approx(0.5)
    assert est.error80 > 0


def test_moneyline_normalization_and_missing_lines():
    assert model.market_probability(-150, 130) == pytest.approx(0.6 / (0.6 + 100 / 230))
    assert model.market_probability(-110, -110) == 0.5
    assert model.market_probability(None, 100) is None
    assert model.market_probability(-200, np.nan) is None


def test_frozen_fit_is_strictly_prior_and_refuses_contaminated_artifact(monkeypatch, tmp_path):
    seen = []

    def build(seasons, refresh=False):
        seen.extend(seasons)
        return _frame()

    monkeypatch.setattr(model, "build_frame", build)
    fit = model.train_and_persist(path=tmp_path / "test.joblib")
    assert seen and max(seen) < model.SCHEDULE_SEASON
    fit["seasons"] = [*seen, model.SCHEDULE_SEASON]
    monkeypatch.setattr(model, "load_model", lambda: fit)
    assert model.forecast_bundle(auto_train=False) is None


def test_holdout_never_trains_on_the_target_and_keeps_unlined_finals():
    data = _frame()
    data.loc[0, "spread"] = np.nan
    fit = model._fit(data)
    assert fit["n_train"] == len(data)
    assert fit["n_train_with_spread"] == len(data) - 1
    with pytest.raises(ValueError, match="strictly before"):
        model._replay(data, data)
    train, test = data[data.season == 2024], data[data.season == 2025]
    out = model._replay(train, test)
    changed = model._replay(train, test.assign(margin=-test.margin, home_win=1-test.home_win))
    for key in ("with_spread", "no_spread"):
        np.testing.assert_allclose(out[key], changed[key])


def test_all_postseason_rounds_count_and_super_bowl_is_neutral(monkeypatch):
    games = pd.DataFrame([
        {"season": 2099, "week": w, "game_type": code, "home_team": "A", "away_team": "B",
         "home_score": 21, "away_score": 14, "spread_line": 3}
        for w, code in enumerate(("REG", "WC", "DIV", "CON", "SB", "POST", "PRE"), 18)
    ])
    monkeypatch.setattr(features.ingest, "load", lambda name: games)
    rt = pd.DataFrame({"team": ["A", "B"], "off_plays": [150, 300],
                       "off_epa_per_play": [0.1, 0.2], "def_epa_allowed_per_play": [0.1, 0.1]})
    monkeypatch.setattr(features, "forecast_ratings", lambda *a, **kw: rt)
    out = features.build_model_frame([2099]).set_index("game_type")
    assert set(out.index) == {"REG", "WC", "DIV", "CON", "SB", "POST"}
    assert out.loc["SB", "home_field"] == 0 and out.loc["DIV", "home_field"] == 1
    assert out.margin.eq(7).all()
