"""Pregame NFL margins and win probabilities, evaluated in season order.

Coefficients and the margin error distribution are frozen before the forecast
season. Team and QB inputs, not the fit, advance as each week finishes. Weekly
picks may use a published spread; simulated brackets never do.
"""

from __future__ import annotations

import re
import warnings
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.special import ndtr

from . import features, ingest, strength
from .config import PBP_SEASONS, SCHEDULE_SEASON

MODEL_PATH = features.PROCESSED / "win_prob_model.joblib"
MODEL_VERSION = "state_margin_v1"
_MODEL_CACHE: dict[str, dict | None] = {}
_BUNDLE_REQUIRED_KEYS = ("no_spread", "with_spread", "features", "features_with_spread")


def _feature_cols():
    return list(features.FEATURE_COLS)


def build_frame(seasons, refresh: bool = False) -> pd.DataFrame:
    mf = features.build_model_frame(seasons, refresh=refresh)
    # The independent fit also learns from finals with no published line.
    return mf.dropna(subset=_feature_cols() + ["margin", "home_win"]) if not mf.empty else mf


@dataclass
class MarginModel:
    """Regularized point differential with a Gaussian game-error model."""

    coef: np.ndarray
    sigma: float
    error80: float

    @classmethod
    def fit(cls, data: pd.DataFrame, cols: list[str]) -> MarginModel:
        from sklearn.linear_model import Ridge

        if data.empty:
            raise ValueError(f"no training rows for {cols}")
        x = data[cols].to_numpy(dtype=float)
        y = data["margin"].to_numpy(dtype=float)
        prior = np.zeros(len(cols))
        if "spread" in cols:
            # nflverse: positive spread means the home team is favored. Fit
            # conservative *corrections* instead of counting home field twice.
            prior[cols.index("spread")] = 1.0
            penalty = 4.0
        else:
            prior[cols.index("strength_diff")] = 1.0
            prior[cols.index("home_field")] = 2.0
            penalty = 1.0
        # RMS scaling, no centering or intercept. This preserves the exact
        # neutral-site identity P(A beats B) = 1 - P(B beats A).
        scale = np.sqrt(np.mean(x**2, axis=0))
        scale[scale == 0] = 1.0
        reg = Ridge(alpha=penalty * len(y), fit_intercept=False)
        reg.fit(x / scale, y - x @ prior)
        coef = prior + reg.coef_ / scale
        errors = y - x @ coef
        return cls(coef, max(1e-6, float(np.sqrt(np.mean(errors**2)))),
                   float(np.quantile(np.abs(errors), 0.80)))

    def predict(self, x):
        return np.asarray(x) @ self.coef

    def predict_proba(self, x):
        p = ndtr(self.predict(x) / self.sigma)
        return np.column_stack((1 - p, p))


def _fit(data: pd.DataFrame) -> dict:
    cols = _feature_cols()
    lined = data.dropna(subset=["spread"])
    return {
        "version": MODEL_VERSION,
        "no_spread": MarginModel.fit(data, cols),
        "with_spread": MarginModel.fit(lined, cols + ["spread"]),
        "features": cols, "features_with_spread": cols + ["spread"],
        "seasons": sorted(int(s) for s in data.season.unique()),
        "n_train": len(data), "n_train_with_spread": len(lined),
    }


def train_and_persist(seasons=None, path=MODEL_PATH, refresh: bool = False) -> dict:
    """Fit both variants. By default **no** target-season labels are used."""
    import joblib
    import sklearn
    if seasons is None:
        seasons = tuple(s for s in PBP_SEASONS if s < SCHEDULE_SEASON)
    data = build_frame(tuple(seasons), refresh=refresh)
    if data.empty:
        raise RuntimeError(f"no training rows for seasons {seasons}")
    bundle = _fit(data)
    bundle["sklearn_version"] = sklearn.__version__
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".joblib.part")
    joblib.dump(bundle, tmp)
    tmp.replace(path)
    bundle["path"] = str(path)
    _MODEL_CACHE[str(path.resolve())] = bundle
    return bundle


def _validate_bundle(bundle: object, path) -> dict | None:
    """Reject wrong-shape bundles and flag sklearn version skew."""
    if not isinstance(bundle, dict) or not all(k in bundle for k in _BUNDLE_REQUIRED_KEYS):
        warnings.warn(f"model artifact {path} is not a valid bundle; "
                      f"falling back to the linear formula", stacklevel=2)
        return None
    for name in ("no_spread", "with_spread"):
        if not hasattr(bundle[name], "predict_proba"):
            warnings.warn(f"model artifact {path} estimator {name!r} has no "
                          f"predict_proba; falling back to the linear formula",
                          stacklevel=2)
            return None
    trained_with = bundle.get("sklearn_version")
    if trained_with is not None:
        import sklearn
        if trained_with != sklearn.__version__:
            warnings.warn(
                f"model artifact {path} was trained with sklearn "
                f"{trained_with} but the runtime is {sklearn.__version__}; "
                f"cross-version pickles can produce invalid results. "
                f"Re-run train_and_persist() to rebuild it.",
                stacklevel=2,
            )
    return bundle


def _replay_load_warnings(caught, path) -> None:
    """Re-emit unpickling warnings, collapsing repeated version-skew notices."""
    skewed_from = set()
    for w in caught:
        if w.category.__name__ == "InconsistentVersionWarning":
            m = re.search(r"from version ([\w.]+)", str(w.message))
            skewed_from.add(m.group(1) if m else "?")
        else:
            warnings.warn(w.message, w.category, stacklevel=2)
    if skewed_from:
        import sklearn
        warnings.warn(
            f"model artifact {path} was pickled under sklearn "
            f"{'/'.join(sorted(skewed_from))} but the runtime is "
            f"{sklearn.__version__}; cross-version pickles can produce invalid "
            f"results. Re-run train_and_persist() to rebuild it.",
            stacklevel=2,
        )


def load_model(path=MODEL_PATH):
    """Return the persisted bundle, or None if it has not been trained yet."""
    key = str(Path(path).resolve())
    if key in _MODEL_CACHE:
        return _MODEL_CACHE[key]
    import joblib
    if not Path(path).exists():
        return None
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            raw = joblib.load(path)
    except Exception as exc:  # noqa: BLE001 - any incompatible pickle must trigger a rebuild
        warnings.warn(f"model artifact {path} could not be loaded: {exc}", stacklevel=2)
        bundle = None
    else:
        _replay_load_warnings(caught, path)
        bundle = _validate_bundle(raw, path)
    _MODEL_CACHE[key] = bundle
    return bundle


def forecast_bundle(season=SCHEDULE_SEASON, auto_train=True):
    """Never replay a season with a legacy or in-sample fit, even from disk."""
    seasons = tuple(s for s in PBP_SEASONS if s < season)
    bundle = load_model()
    if (bundle and bundle.get("version") == MODEL_VERSION
            and bundle.get("features") == _feature_cols()
            and bundle.get("seasons") == list(seasons)):
        return bundle
    if not auto_train or not seasons:
        return None
    if season == SCHEDULE_SEASON:
        return train_and_persist()
    # A historical replay must not overwrite the current CLI artifact.
    return _fit(build_frame(seasons))


def _metrics(y_true, proba):
    from sklearn.metrics import accuracy_score, brier_score_loss, log_loss
    pred = (proba >= 0.5).astype(int)
    return {
        "accuracy": round(float(accuracy_score(y_true, pred)), 4),
        "correct": int(np.sum(pred == y_true)),
        "log_loss": round(float(log_loss(y_true, proba, labels=[0, 1])), 4),
        "brier": round(float(brier_score_loss(y_true, proba)), 4),
    }


def _replay(train, test):
    """A single fit and scoring path shared by the holdout and every CV fold."""
    if train.empty or test.empty or train.season.max() >= test.season.min():
        raise ValueError("need nonempty training seasons strictly before test seasons")
    fit = _fit(train)
    # Compare both variants on exactly the same decisions.
    out = test.dropna(subset=["spread"]).copy()
    for name, key in (("no_spread", "features"), ("with_spread", "features_with_spread")):
        x = out[fit[key]].to_numpy(dtype=float)
        out[name] = fit[name].predict_proba(x)[:, 1]
        out[f"{name}_error"] = abs(fit[name].predict(x) - out.margin)
        out[f"{name}_covered"] = out[f"{name}_error"] <= fit[name].error80
    return out


def _comparison(out):
    favorites = out[out.spread != 0]
    vegas = (favorites.spread > 0).eq(favorites.home_win)
    report = {"n_test": len(out), "n_favorites": len(favorites),
              "vegas_baseline_accuracy": round(float(vegas.mean()), 4) if len(vegas) else None}
    for name in ("no_spread", "with_spread"):
        report[f"model_{name}"] = {
            **_metrics(out.home_win.to_numpy(), out[name].to_numpy()),
            "margin_mae": round(float(out[f"{name}_error"].mean()), 2),
            "coverage80": round(float(out[f"{name}_covered"].mean()), 4),
        }
    return report


def train_and_evaluate(train_seasons, test_seasons, refresh: bool = False) -> dict:
    """Strict season holdout; also expose the regular-only comparable subset."""
    data = build_frame(tuple(train_seasons) + tuple(test_seasons), refresh=refresh)
    train = data[data.season.isin(train_seasons)]
    out = _replay(train, data[data.season.isin(test_seasons)])
    report = {"n_train": len(train), "test_seasons": list(test_seasons), **_comparison(out)}
    regular = out[out.game_type == "REG"]
    if not regular.empty:
        report["regular"] = _comparison(regular)
    return report


def time_series_cv(seasons, refresh: bool = False) -> dict:
    """Expanding season windows. Pool out-of-season playoff predictions, not
    training-game predictions or averages of tiny round percentages.
    """
    data = build_frame(seasons, refresh=refresh)
    folds, postseason = [], []
    for season in sorted(seasons)[1:]:
        train, test = data[data.season < season], data[data.season == season]
        if len(train) < 50 or test.empty:
            continue
        out = _replay(train, test)
        if out.empty:
            continue
        score = _comparison(out)
        folds.append({"test_season": season, "n": len(out), **score["model_with_spread"],
                      "model_no_spread": score["model_no_spread"],
                      "vegas_baseline_accuracy": score["vegas_baseline_accuracy"]})
        postseason.append(out[out.game_type != "REG"])
    result = {"folds": folds, "mean_accuracy": round(float(np.mean([r["accuracy"] for r in folds])), 4)
              if folds else None}
    post = pd.concat(postseason) if postseason else pd.DataFrame()
    if not post.empty:
        result["postseason"] = {
            "seasons": sorted(int(s) for s in post.season.unique()),
            **_comparison(post),
            "rounds": [{"round": code, **_comparison(rows)}
                       for code, rows in post.groupby("game_type", sort=False)],
            "super_bowls": [{
                "season": int(g["season"]), "home": g["home_team"], "away": g["away_team"],
                "home_pct": round(g["no_spread"] * 100, 1),
                "pick": g["home_team"] if g["no_spread"] >= 0.5 else g["away_team"],
                "winner": g["home_team"] if g["home_win"] else g["away_team"],
            } for g in post[post.game_type == "SB"].to_dict("records")],
        }
    return result


def market_probability(home, away) -> float | None:
    """Normalize both American moneylines to remove the overround (Lopez et al.)."""
    if pd.isna(home) or pd.isna(away) or not home or not away:
        return None

    def implied(odds):
        return 100 / (100 + odds) if odds > 0 else -odds / (100 - odds)

    h, a = implied(home), implied(away)
    return h / (h + a)


def _linear_fallback(epa_diff: float) -> float:
    """Only for explicit offline use without a fitted model."""
    return float(np.clip(0.5 + 1.2 * epa_diff, 0.05, 0.95))


def margin_breakdown(est: MarginModel, feats: dict) -> dict:
    """Neutral no-line matchup attribution, in points for the first team."""
    parts = {k: float(feats[k] * w) for k, w in zip(_feature_cols(), est.coef)}
    return {"schedule": round(parts["strength_diff"], 2),
            "quarterback": round(parts["qb_epa_diff"] + parts["qb_cpoe_diff"], 2),
            "efficiency": round(parts["off_epa_diff"] + parts["def_epa_diff"] + parts["success_diff"], 2)}


def predict_2026(week: int | None = None, auto_train: bool = True) -> pd.DataFrame:
    """Predict the schedule at each game's pre-week cutoff, never in-sample.

    The historical lines are nflverse's latest records, not archived quotes
    from the date the dashboard was generated. Unlined games use no_spread.
    """
    sched = ingest.forecast_games(season=SCHEDULE_SEASON)
    if "game_type" in sched:
        sched = sched[sched.game_type.isin(strength.GAME_TYPES)]
    if week is not None:
        sched = sched[sched["week"] == week]
    if sched.empty:
        return pd.DataFrame()

    bundle = forecast_bundle(auto_train=auto_train)
    rows = []
    skipped_weeks = []
    unrated_games = []
    for _, group in sched.groupby("week"):
        wk = int(group.week.iloc[0])
        ratings = features.forecast_ratings(SCHEDULE_SEASON, wk, refresh=False)
        if ratings is None or ratings.empty:
            skipped_weeks.append(wk)
            continue
        rt = ratings.set_index("team")
        for g in group.to_dict("records"):
            ht, at = g["home_team"], g["away_team"]
            neutral = strength.neutral_site(g)
            feats = features.game_feature_row(rt, ht, at, g.get("home_rest", 7),
                                              g.get("away_rest", 7), neutral)
            if feats is None:
                unrated_games.append(f"{at}@{ht}")
                continue
            h, a = rt.loc[ht], rt.loc[at]
            epa_diff = ((h["off_epa_per_play"] - a["off_epa_per_play"])
                        - (h["def_epa_allowed_per_play"] - a["def_epa_allowed_per_play"]))
            spread = g.get("spread_line", np.nan)
            market = market_probability(g.get("home_moneyline"), g.get("away_moneyline"))
            if bundle is not None:
                x = [[feats[c] for c in bundle["features"]]]
                independent = float(bundle["no_spread"].predict_proba(x)[0, 1])
                used = "no_spread"
                if pd.notna(spread):
                    used = "with_spread"
                    x[0].append(float(spread))
                est = bundle[used]
                prob = float(est.predict_proba(x)[0, 1])
                margin = round(float(est.predict(x)[0]), 1)
            else:
                used, margin = "fallback_linear", None
                prob = independent = _linear_fallback(epa_diff)

            hs, aws = g.get("home_score", np.nan), g.get("away_score", np.nan)
            played = bool(pd.notna(hs) and pd.notna(aws))
            decided = played and hs != aws
            gd = g.get("gameday")
            rows.append({
                "game_id": g.get("game_id"), "provisional": bool(g.get("provisional", False)),
                "week": wk, "game_type": g.get("game_type", "REG"), "neutral": neutral,
                "gameday": str(gd) if pd.notna(gd) else None,
                "home_team": ht, "away_team": at, "home_qb": h.get("qb_name"), "away_qb": a.get("qb_name"),
                "home_win_prob": round(prob, 5), "home_margin": margin,
                "pick": ht if prob >= 0.5 else at,
                "no_spread_prob": round(independent, 5),
                "epa_win_prob": round(independent, 5),  # legacy API alias
                "market_prob": round(market, 5) if market is not None else None,
                "model_edge": round(independent - prob, 5) if pd.notna(spread) else 0.0,
                "market_edge": round(independent - market, 5) if market is not None else None,
                "rest_diff": feats["rest_diff"], "strength_diff": round(float(feats["strength_diff"]), 2),
                "epa_diff": round(float(epa_diff), 3),
                "spread": None if pd.isna(spread) else float(spread),
                "model": used, "played": played,
                "home_score": int(hs) if played else None, "away_score": int(aws) if played else None,
                "correct": bool((prob >= 0.5) == (hs > aws)) if decided else None,
                "no_spread_correct": bool((independent >= 0.5) == (hs > aws)) if decided else None,
            })

    if skipped_weeks and not rows:
        raise RuntimeError(f"No leakage-free team ratings for {SCHEDULE_SEASON} week(s) {sorted(skipped_weeks)}")
    if skipped_weeks:
        warnings.warn(f"skipped {SCHEDULE_SEASON} week(s) {sorted(skipped_weeks)}: no prior PBP", stacklevel=2)
    if unrated_games:
        warnings.warn(f"{len(unrated_games)} game(s) skipped ({', '.join(unrated_games[:6])}): "
                      "one or both teams have no prior play-by-play", stacklevel=2)
    out = pd.DataFrame(rows)
    if not out.empty:
        out = out.astype({"home_score": "Int64", "away_score": "Int64"})
        out = out.sort_values(["played", "week", "gameday"], kind="stable").reset_index(drop=True)
    return out
