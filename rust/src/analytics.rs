//! Native analytics pages. One bounded signal on a visit asks the shared
//! worker to revalidate. Clients poll a small status file, never the model.

use std::collections::HashMap;
use std::fs;
use std::time::UNIX_EPOCH;

use axum::{
    extract::{Path, Query, State},
    http::{header, HeaderValue, StatusCode},
    response::{IntoResponse, Response},
    Json,
};
use serde_json::{json, Value};

use crate::{artifacts, pages, safe_segment, AppState};

fn no_store(mut response: Response) -> Response {
    response
        .headers_mut()
        .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    response
}

/// No untrusted paths, commands or per-client queues. The worker applies a
/// second, time-based cooldown and also runs without any visitors.
fn request_refresh(st: &AppState) {
    let path = st.cfg.root.join("data/web/.forecast-request");
    if let Err(e) = fs::File::create_new(path) {
        if e.kind() != std::io::ErrorKind::AlreadyExists {
            tracing::warn!("could not queue forecast check: {e}");
        }
    }
}

async fn web_artifact(st: &AppState, name: &str) -> Option<Value> {
    // Off the async runtime: reading/parsing data/web artifacts is disk I/O.
    artifacts::read_web_artifact_async(&st.cfg.root, name).await
}

async fn refresh_info(st: &AppState) -> Value {
    let root = &st.cfg.root;
    let web = root.join("data/web");
    // Atomic renames change this token. No need to parse the whole season
    // whenever a browser asks whether a new forecast is available.
    let revision = |file: &str| {
        fs::metadata(web.join(file))
            .and_then(|m| m.modified())
            .ok()
            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_nanos().to_string())
            .unwrap_or_default()
    };
    let mut info = artifacts::read_web_artifact_async(root, "prediction-status.json").await
        .filter(Value::is_object)
        .unwrap_or_else(|| json!({"phase":"offline", "live":[]}));
    let now = chrono::Utc::now();
    let busy = matches!(info["phase"].as_str(), Some("checking" | "updating"));
    let deadline = if busy { "started_at" } else { "next_check_at" };
    let stale = info[deadline]
        .as_str()
        .and_then(|s| chrono::DateTime::parse_from_rfc3339(s).ok())
        .is_none_or(|t| now.timestamp() > t.timestamp() + if busy { 120 } else { 75 });
    let queued = fs::metadata(web.join(".forecast-request")).ok();
    let stalled = queued
        .as_ref()
        .and_then(|m| m.modified().ok())
        .and_then(|t| t.elapsed().ok())
        .is_some_and(|age| age.as_secs() > 90);
    info["stale"] = json!(stale || stalled);
    info["pending"] = json!(queued.is_some());
    info["revision"] = json!(revision("predictions.json"));
    info["dashboard_revision"] = json!(revision("dashboard.json"));
    info
}

/// Read only; status polling itself must never wake a data pull.
pub async fn prediction_status(State(st): State<AppState>) -> Response {
    no_store(Json(refresh_info(&st).await).into_response())
}

async fn missing(st: &AppState, page: &str) -> Response {
    let mut context = json!({"page": page});
    if matches!(page, "Win Predictions" | "Dashboard") {
        context["refresh"] = refresh_info(&st).await;
    }
    no_store(pages::render(st, "analytics_missing.html", context))
}

fn arr(v: Option<&Value>) -> Vec<Value> {
    v.and_then(Value::as_array).cloned().unwrap_or_default()
}

/// /dashboard — top projections + the honest model evaluation + Big Game summary.
pub async fn dashboard(State(st): State<AppState>) -> Response {
    request_refresh(&st);
    let refresh = refresh_info(&st).await;
    match web_artifact(&st, "dashboard.json").await {
        Some(mut a) => {
            if let Some(obj) = a.as_object_mut() {
                obj.insert("refresh".to_owned(), refresh);
                if let Some(predictions) =
                    web_artifact(&st, "predictions.json").await
                {
                    for field in ["big_game", "season_summary"] {
                        if let Some(current) = predictions.get(field) {
                            obj.insert(field.to_owned(), current.clone());
                        }
                    }
                }
            }
            no_store(pages::render(&st, "dashboard.html", a))
        }
        None => missing(&st, "Dashboard").await,
    }
}

/// /players?q=&pos= — search/filter the precomputed projection board.
pub async fn players(
    State(st): State<AppState>,
    Query(params): Query<HashMap<String, String>>,
) -> Response {
    let Some(a) = web_artifact(&st, "players.json").await else {
        return missing(&st, "Players").await;
    };
    let q = params
        .get("q")
        .map(|s| s.trim().to_uppercase())
        .unwrap_or_default();
    let pos = params
        .get("pos")
        .map(|s| s.trim().to_uppercase())
        .unwrap_or_default();
    let mut rows = arr(a.get("players"));
    if !q.is_empty() {
        rows.retain(|p| {
            p.get("player_display_name")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_uppercase()
                .contains(&q)
        });
    }
    if !pos.is_empty() {
        rows.retain(|p| p.get("position").and_then(Value::as_str) == Some(pos.as_str()));
    }
    rows.truncate(200);
    let ctx = json!({
        "players": rows, "q": q, "pos": pos,
        "positions": a.get("positions").cloned().unwrap_or(json!(["QB", "RB", "WR", "TE"])),
    });
    pages::render(&st, "players.html", ctx)
}

/// /player/<pid> — per-player history + projection from its own artifact.
pub async fn player_detail(State(st): State<AppState>, Path(pid): Path<String>) -> Response {
    if !safe_segment(&pid, 32) {
        return (StatusCode::NOT_FOUND, "player not found").into_response();
    }
    match web_artifact(&st, &format!("players/{pid}.json")).await {
        Some(a) => pages::render(&st, "player.html", a),
        None => (StatusCode::NOT_FOUND, "player not found").into_response(),
    }
}

/// The HTML page and its JSON link must select the same snapshot, including W0.
fn snapshot<'a>(a: &'a Value, requested: Option<&String>) -> Option<&'a Value> {
    let latest = a.get("big_game").filter(|v| !v.is_null());
    let Some(requested) = requested else {
        return latest;
    };
    let week = requested.trim().parse::<u64>().ok()?;
    if latest.and_then(|v| v["as_of_week"].as_u64()) == Some(week) {
        return latest;
    }
    a.get("big_game_by_week")?
        .get(week.to_string())
        .filter(|v| !v.is_null())
}

/// /predictions?week=N&conf=AFC|NFC&as_of=W — Big Game forecast (week-by-week), upset watch, & weekly win probabilities.
pub async fn predictions(
    State(st): State<AppState>,
    Query(params): Query<HashMap<String, String>>,
) -> Response {
    let refresh = refresh_info(&st).await;
    let Some(a) = web_artifact(&st, "predictions.json").await else {
        request_refresh(&st);
        return missing(&st, "Win Predictions").await;
    };
    let selected = snapshot(&a, params.get("as_of"));
    let big_game = selected.unwrap_or(&a["big_game"]);
    let latest_as_of = a["big_game"]["as_of_week"].as_i64();
    let as_of = big_game["as_of_week"].as_i64();
    let replay = as_of != latest_as_of;
    if !replay {
        request_refresh(&st);
    }
    let mut weeks = arr(a.get("weeks"));
    let mut rows = arr(a.get("predictions"));
    if replay {
        weeks.retain(|w| w.as_i64() <= as_of);
        rows.retain(|g| g["week"].as_i64() <= as_of && g["played"] == true);
    }
    // Default to the next slate. An explicit empty value is "all weeks".
    let week = match params.get("week") {
        Some(v) => v.trim().parse::<i64>().ok(),
        None if replay => as_of,
        None => a["season_summary"]["next_week"].as_i64(),
    }
    .filter(|w| weeks.iter().any(|v| v.as_i64() == Some(*w)));
    let conf = params
        .get("conf")
        .map(|s| s.trim().to_uppercase())
        .filter(|s| s == "AFC" || s == "NFC")
        .unwrap_or_default();
    if let Some(w) = week {
        rows.retain(|g| g.get("week").and_then(Value::as_i64) == Some(w));
    }
    let mut bg_teams = arr(big_game.get("teams"));
    if !conf.is_empty() {
        bg_teams.retain(|t| t.get("conference").and_then(Value::as_str) == Some(conf.as_str()));
    }
    let ctx = json!({
        "predictions": rows, "week": week, "conf": conf,
        "as_of": as_of, "latest_as_of": latest_as_of,
        "weeks": weeks, "replay": replay, "refresh": refresh,
        "unknown_snapshot": params.contains_key("as_of") && selected.is_none(),
        "all_weeks": params.get("week").is_some_and(|w| w.is_empty()),
        "season": a.get("season").cloned().unwrap_or(Value::Null),
        "season_summary": if replay { None } else { a.get("season_summary") },
        "big_game": big_game,
        "big_game_teams": bg_teams,
        "big_game_timeline": arr(a.get("big_game_timeline")),
        "upset_watch": if replay { vec![] } else { arr(a.get("upset_watch")) },
    });
    no_store(pages::render(&st, "predictions.html", ctx))
}

/// /ratings?season=&week= — as-of team ratings for the requested combo.
pub async fn ratings(
    State(st): State<AppState>,
    Query(params): Query<HashMap<String, String>>,
) -> Response {
    let Some(a) = web_artifact(&st, "ratings.json").await else {
        return missing(&st, "Team Ratings").await;
    };
    let seasons = arr(a.get("seasons"));
    let default_season = seasons.last().and_then(Value::as_i64).unwrap_or(2026);
    let season: i64 = params
        .get("season")
        .and_then(|s| s.trim().parse().ok())
        .unwrap_or(default_season);
    let default_week = if season == default_season {
        a.get("latest_week").and_then(Value::as_i64).unwrap_or(1)
    } else {
        1
    };
    let week: i64 = params
        .get("week")
        .and_then(|s| s.trim().parse().ok())
        .unwrap_or(default_week);
    let max_week = if season == default_season {
        a["latest_week"].as_i64().unwrap_or(18).max(18)
    } else {
        23
    };
    let rows = arr(a
        .get("ratings")
        .and_then(|t| t.get(format!("{season}-{week}"))));
    let earliest = seasons.first().and_then(Value::as_i64).unwrap_or(season);
    let notice = if rows.is_empty() {
        json!(format!(
            "No ratings for {season} week {week}: week 1 needs play-by-play from a \
             season before {season}, and {earliest} is the earliest available."
        ))
    } else {
        Value::Null
    };
    // Highlight leaders for the top summary tiles.
    let best_off = rows
        .iter()
        .max_by(|x, y| {
            let a = x
                .get("off_epa_per_play")
                .and_then(Value::as_f64)
                .unwrap_or(f64::NEG_INFINITY);
            let b = y
                .get("off_epa_per_play")
                .and_then(Value::as_f64)
                .unwrap_or(f64::NEG_INFINITY);
            a.total_cmp(&b)
        })
        .cloned()
        .unwrap_or(Value::Null);
    let best_def = rows
        .iter()
        .min_by(|x, y| {
            let a = x
                .get("def_epa_allowed_per_play")
                .and_then(Value::as_f64)
                .unwrap_or(f64::INFINITY);
            let b = y
                .get("def_epa_allowed_per_play")
                .and_then(Value::as_f64)
                .unwrap_or(f64::INFINITY);
            a.total_cmp(&b)
        })
        .cloned()
        .unwrap_or(Value::Null);
    let best_net = rows.first().cloned().unwrap_or(Value::Null);
    let ctx = json!({
        "ratings": rows, "season": season, "week": week, "max_week": max_week,
        "seasons": seasons, "notice": notice,
        "best_net": best_net, "best_off": best_off, "best_def": best_def,
    });
    pages::render(&st, "ratings.html", ctx)
}

/// /strategy?team=&season= — situation splits for one team.
pub async fn strategy(
    State(st): State<AppState>,
    Query(params): Query<HashMap<String, String>>,
) -> Response {
    let Some(a) = web_artifact(&st, "strategy.json").await else {
        return missing(&st, "Game Strategy").await;
    };
    let team = params
        .get("team")
        .map(|s| s.trim().to_uppercase())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "BUF".to_string());
    let seasons = arr(a.get("seasons"));
    let default_season = seasons.last().and_then(Value::as_i64).unwrap_or(2026);
    let season: i64 = params
        .get("season")
        .and_then(|s| s.trim().parse().ok())
        .unwrap_or(default_season);
    let breakdown = a
        .get("strategy")
        .and_then(|t| t.get(season.to_string()))
        .and_then(|t| t.get(&team))
        .cloned()
        .unwrap_or(Value::Null);
    let league_avg = a
        .get("league_avg")
        .and_then(|t| t.get(season.to_string()))
        .cloned()
        .unwrap_or(Value::Null);
    let teams = arr(a.get("teams"));
    let ctx = json!({
        "team": team, "season": season, "breakdown": breakdown,
        "seasons": seasons, "teams": teams, "league_avg": league_avg,
    });
    pages::render(&st, "strategy.html", ctx)
}

/// /sos — 2026 strength-of-schedule ranking.
pub async fn sos(State(st): State<AppState>) -> Response {
    match web_artifact(&st, "sos.json").await {
        Some(mut a) => {
            if let Some(obj) = a.as_object_mut() {
                let rows = arr(obj.get("sos"));
                let easiest = rows.first().cloned().unwrap_or(Value::Null);
                let toughest = rows.last().cloned().unwrap_or(Value::Null);
                let easiest_rem = rows
                    .iter()
                    .filter(|r| r.get("remaining_sos").and_then(Value::as_f64).is_some())
                    .max_by(|x, y| {
                        let a = x
                            .get("remaining_sos")
                            .and_then(Value::as_f64)
                            .unwrap_or(f64::NEG_INFINITY);
                        let b = y
                            .get("remaining_sos")
                            .and_then(Value::as_f64)
                            .unwrap_or(f64::NEG_INFINITY);
                        a.total_cmp(&b)
                    })
                    .cloned()
                    .unwrap_or(Value::Null);
                obj.insert("easiest".to_string(), easiest);
                obj.insert("toughest".to_string(), toughest);
                obj.insert("easiest_rem".to_string(), easiest_rem);
            }
            pages::render(&st, "sos.html", a)
        }
        None => missing(&st, "Strength of Schedule").await,
    }
}

/// /api/predictions?week=N — the records as JSON.
pub async fn api_predictions(
    State(st): State<AppState>,
    Query(params): Query<HashMap<String, String>>,
) -> Response {
    request_refresh(&st);
    let Some(a) = web_artifact(&st, "predictions.json").await else {
        return (
            StatusCode::NOT_FOUND,
            Json(json!({"error": "predictions artifact not built yet"})),
        )
            .into_response();
    };
    let week: Option<i64> = params.get("week").and_then(|s| s.trim().parse().ok());
    let mut rows = arr(a.get("predictions"));
    if let Some(w) = week {
        rows.retain(|g| g.get("week").and_then(Value::as_i64) == Some(w));
    }
    no_store(Json(Value::Array(rows)).into_response())
}

/// /api/big-game?as_of=W — selected playoff simulation as JSON.
pub async fn api_big_game(
    State(st): State<AppState>,
    Query(params): Query<HashMap<String, String>>,
) -> Response {
    if !params.contains_key("as_of") {
        request_refresh(&st);
    }
    match web_artifact(&st, "predictions.json").await
        .and_then(|a| snapshot(&a, params.get("as_of")).cloned())
    {
        Some(bg) => no_store(Json(bg).into_response()),
        None => (
            StatusCode::NOT_FOUND,
            Json(json!({"error": "forecast snapshot unavailable"})),
        )
            .into_response(),
    }
}

/// /api/modelcard — evaluation + CV as JSON.
pub async fn api_modelcard(State(st): State<AppState>) -> Response {
    match web_artifact(&st, "modelcard.json").await {
        Some(a) => Json(json!({
            "evaluation": a.get("evaluation").cloned().unwrap_or(Value::Null),
            "cv": a.get("cv").cloned().unwrap_or(Value::Null),
        }))
        .into_response(),
        None => (
            StatusCode::NOT_FOUND,
            Json(json!({"error": "modelcard artifact not built yet"})),
        )
            .into_response(),
    }
}
