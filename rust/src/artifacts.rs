//! Local artifact readers (originally ported from the retired Flask
//! backend's _read_operator_runs / _read_league_report / _read_league_history).
//! The web layer reads LOCAL artifacts only; live Yahoo reads belong to the
//! WAF-aware cron jobs.

use std::path::Path;

use crate::pins;

use serde_json::{json, Map, Value};

/// Parse the operator audit log, newest first; non-dict/broken lines skipped.
/// Normalizes proposal.moves/plan at the artifact boundary so templates
/// never see a non-list (a corrupted record must not 500 the page).
/// Invalid UTF-8 is replaced, not fatal (parity with the old Python reader).
///
/// The parse/normalize is shared with the cached path used by handlers so
/// both always agree on the record shape.
pub fn read_operator_runs(root: &Path, limit: usize) -> Vec<Value> {
    let path = root.join("logs/team-operator.jsonl");
    let bytes = match std::fs::read(&path) {
        Ok(b) => b,
        Err(_) => return Vec::new(),
    };
    let text = String::from_utf8_lossy(&bytes);
    let mut records: Vec<Value> = text
        .lines()
        .filter_map(|line| serde_json::from_str::<Value>(line).ok())
        .filter(Value::is_object)
        .collect();
    for record in records.iter_mut() {
        normalize_record(record);
    }
    records.reverse();
    records.truncate(limit);
    records
}

/// Latest persisted league snapshot, or None when absent/invalid.
pub fn read_league_report(root: &Path) -> Option<Value> {
    let text = std::fs::read_to_string(root.join("logs/league-report.json")).ok()?;
    let report: Value = serde_json::from_str(&text).ok()?;
    report.is_object().then_some(report)
}

/// The season's nightly league snapshots, oldest first.
pub fn read_league_history(root: &Path) -> Vec<Value> {
    let Ok(bytes) = std::fs::read(root.join("logs/league-report.jsonl")) else {
        return Vec::new();
    };
    let text = String::from_utf8_lossy(&bytes);
    text.lines()
        .filter_map(|l| serde_json::from_str::<Value>(l).ok())
        .filter(Value::is_object)
        .collect()
}

/// Team logo manifest (data/logos.json, written by tools/logo_sync.py via
/// cron). Maps team name -> {id, url, file, fetched_at}; None when absent
/// or invalid — logos are decorative, never fatal.
pub fn read_logo_manifest(root: &Path) -> Option<Value> {
    let text = std::fs::read_to_string(root.join("data/logos.json")).ok()?;
    let manifest: Value = serde_json::from_str(&text).ok()?;
    manifest.is_object().then_some(manifest)
}

/// Raw text of the current live-points artifact (None when absent).
/// The single read path for the HTTP endpoint, the WebSocket initial push,
/// and the parsed artifact reader below — atomic renames make it safe.
pub fn read_live_points_text(root: &Path) -> Option<String> {
    std::fs::read_to_string(root.join("logs/live-points.json")).ok()
}

/// Live points artifact (logs/live-points.json, written by the ESPN poller).
/// None when absent/invalid — pages fall back to snapshot data.
pub fn read_live_points(root: &Path) -> Option<Value> {
    serde_json::from_str(&read_live_points_text(root)?).ok()
}

/// A completed week's archived finals (logs/live-points-week-<N>.json,
/// written by the poller once every game of the week is final).
pub fn read_live_points_week(root: &Path, week: i64) -> Option<Value> {
    let path = root.join(format!("logs/live-points-week-{week}.json"));
    let text = std::fs::read_to_string(path).ok()?;
    serde_json::from_str(&text).ok()
}

/// Prediction-engine web artifact (data/web/<name>, written OFFLINE by
/// tools/predictions_report.py — the FD nation method for analytics).
pub fn read_web_artifact(root: &Path, name: &str) -> Option<Value> {
    let text = std::fs::read_to_string(root.join("data/web").join(name)).ok()?;
    serde_json::from_str(&text).ok()
}

/// JSON value -> display string the way Python str() would for the artifact
/// fields we slice (captured_at): strings verbatim, null -> "", else JSON.
pub fn as_display_string(v: Option<&Value>) -> String {
    match v {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Null) | None => String::new(),
        Some(other) => other.to_string(),
    }
}

// --- Cached artifact reads -------------------------------------------------
// Handlers used to re-parse the whole JSONL on every request (issues #16/#17).
// Both logs are append-only and replaced atomically, so a (len, mtime)
// signature is a cheap invalidation key; the parsed records are kept in memory
// and served from there until the file changes. Reads still happen on a
// blocking thread by the caller (spawn_blocking) so the async runtime is not
// stalled.

use std::sync::{Arc, Mutex, OnceLock};

#[derive(Default)]
struct JsonlCache {
    signature: Option<(u64, u64)>,
    records: Option<Arc<Vec<Value>>>,
}

fn history_cache() -> &'static Mutex<JsonlCache> {
    static CACHE: OnceLock<Mutex<JsonlCache>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(JsonlCache::default()))
}

fn runs_cache() -> &'static Mutex<JsonlCache> {
    static CACHE: OnceLock<Mutex<JsonlCache>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(JsonlCache::default()))
}

fn file_signature(path: &Path) -> Option<(u64, u64)> {
    let meta = std::fs::metadata(path).ok()?;
    let mtime = meta.modified().ok()?;
    let epoch = mtime.duration_since(std::time::UNIX_EPOCH).ok()?;
    Some((meta.len(),
          epoch.as_secs().wrapping_mul(1_000_000_000) + epoch.subsec_nanos() as u64))
}

fn parse_jsonl(path: &Path) -> Arc<Vec<Value>> {
    let Ok(bytes) = std::fs::read(path) else {
        return Arc::new(Vec::new());
    };
    let text = String::from_utf8_lossy(&bytes);
    Arc::new(
        text.lines()
            .filter_map(|line| serde_json::from_str::<Value>(line).ok())
            .filter(Value::is_object)
            .collect(),
    )
}

fn cached_jsonl(
    path: &Path,
    cache: &'static Mutex<JsonlCache>,
    parse: fn(&Path) -> Arc<Vec<Value>>,
) -> Arc<Vec<Value>> {
    let signature = file_signature(path);
    let mut guard = cache.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    if guard.signature == signature {
        if let Some(records) = &guard.records {
            return Arc::clone(records);
        }
    }
    let records = parse(path);
    guard.signature = signature;
    guard.records = Some(Arc::clone(&records));
    records
}

/// The season's nightly league snapshots, oldest first (cached by size+mtime).
pub fn read_league_history_cached(root: &Path) -> Arc<Vec<Value>> {
    cached_jsonl(
        &root.join("logs/league-report.jsonl"),
        history_cache(),
        parse_jsonl,
    )
}

/// Normalize one operator-audit record the same way the public reader does.
fn normalize_record(record: &mut Value) {
    let Some(proposal) = record.get_mut("proposal").and_then(Value::as_object_mut) else {
        return;
    };
    if !proposal.get("moves").map(Value::is_array).unwrap_or(false) {
        proposal.insert("moves".into(), Value::Array(Vec::new()));
    }
    if !matches!(proposal.get("plan"), Some(Value::Array(_)) | Some(Value::Null) | None) {
        proposal.insert("plan".into(), Value::Null);
    }
}

fn parse_operator_runs(path: &Path) -> Arc<Vec<Value>> {
    let records = parse_jsonl(path);
    let mut normalized: Vec<Value> = Vec::with_capacity(records.len());
    for record in records.iter() {
        let mut record = record.clone();
        normalize_record(&mut record);
        normalized.push(record);
    }
    Arc::new(normalized)
}

/// Newest operator-audit runs, normalized (cached; invalidate on size+mtime).
pub fn read_operator_runs_cached(root: &Path, limit: usize) -> Vec<Value> {
    let records = cached_jsonl(
        &root.join("logs/team-operator.jsonl"),
        runs_cache(),
        parse_operator_runs,
    );
    records.iter().rev().take(limit).cloned().collect()
}

/// Team logo manifest mapped to served paths (decorative; never fatal).
pub fn logo_map(root: &Path, manifest: Option<&Value>) -> Map<String, Value> {
    let mut out = Map::new();
    let Some(obj) = manifest.and_then(Value::as_object) else {
        return out;
    };
    for (name, entry) in obj {
        let Some(file) = entry.get("file").and_then(Value::as_str) else {
            continue;
        };
        if root.join("data/logos").join(file).is_file() {
            out.insert(name.clone(), json!(format!("/logos/{file}")));
        }
    }
    out
}

/// Run a blocking closure on the blocking pool and await its result.
/// Use this for any filesystem/JSON work inside an async handler.
pub async fn blocking<T: Send + 'static>(
    work: impl FnOnce() -> T + Send + 'static,
) -> Option<T> {
    tokio::task::spawn_blocking(work).await.ok()
}

/// Async wrapper around read_web_artifact for handlers (issue #16).
pub async fn read_web_artifact_async(root: &Path, name: &str) -> Option<Value> {
    let root = root.to_path_buf();
    let name = name.to_string();
    blocking(move || read_web_artifact(&root, &name))
        .await
        .flatten()
}

/// Everything a page needs from disk, read once per request.
pub struct Snapshot {
    pub league_report: Option<Value>,
    pub history: Arc<Vec<Value>>,
    pub runs: Vec<Value>,
    pub logos: Map<String, Value>,
    pub pins: Result<pins::Pins, pins::PinsError>,
}

/// Full artifact snapshot for one request. Callers must run this on a blocking
/// thread (see pages::load_snapshot) — it performs the file I/O.
pub fn load_snapshot(root: &Path) -> Snapshot {
    Snapshot {
        league_report: read_league_report(root),
        history: read_league_history_cached(root),
        runs: read_operator_runs_cached(root, 200),
        logos: logo_map(root, read_logo_manifest(root).as_ref()),
        pins: pins::load_pins(&pins::pins_path(root)),
    }
}
