// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! The hub owns how long the local model server keeps a model loaded
//! (v0.2.106, owner ruling 2026-11-11: "the hub manages unloading"; ported to
//! llama.cpp's `llama-server` router in v0.2.111, review round 2 L1-H2).
//!
//! ## Mechanism
//!
//! * **The server's own timer is the fail-safe.** The router preset gives
//!   every model `sleep-idle-seconds` = `caller_keep_alive` of
//!   `vco_lib/ollama_model_lifetime.toml` (45 min) — longer than any idle time
//!   the hub accepts (30 min at most), so the server never releases a model
//!   first while the hub runs, and a model still releases its memory on its
//!   own when the hub is down.
//! * **The hub decides.** Every few seconds (a quarter of the idle time,
//!   5–30 s) this task reads the router's `GET /models`: a model whose status
//!   is `loaded` or `loading` holds memory. For a `loaded` model it also reads
//!   `GET /slots?model=<name>`: each slot's `id_task` and `is_processing`. A
//!   task id that changed between two readings means the model served a
//!   request; a slot processing, or a model still loading, is busy. When no
//!   request used a model for the idle time from Preferences
//!   (`app_state[ollama.idle_unload]`, 10 min when unset) the hub unloads it
//!   with `POST /models/unload` and logs it.
//! * **Reading never loads.** `/models` lists what the router knows; `/slots`
//!   is asked ONLY of a `loaded` model (for any other status the router would
//!   load the model to answer). The service probes (`/v1/models`,
//!   `vct_launcher_core::services::service_status::health_path`) load nothing.
//! * **No evidence, no unload.** A loaded model whose slots cannot be read is
//!   counted as used now: the hub never unloads what it cannot see is idle.
//! * **The heal request is independent.** The query-path heal marker is
//!   handed to the Python health CLI on every tick, whatever the model reading
//!   says — an unreachable or unreadable server is exactly when it matters.
//!
//! What it cannot see: a single request that runs longer than the idle time
//! with no other slot activity is seen as busy (`is_processing`), never idle.

use std::collections::{HashMap, VecDeque};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use axum::{
    extract::State,
    http::StatusCode,
    response::IntoResponse,
    routing::{get, post},
    Json, Router,
};
use serde::{Deserialize, Serialize};
use tokio::process::Command;

use vct_launcher_core::process::CommandExt as _;
use vct_launcher_core::services::ollama_lifetime as lt;
use vct_launcher_core::services::service_endpoints;

use super::modules_api::LauncherDbHandle;
use crate::http_error::error_response;

/// After asking the server to unload a model, wait this long before asking again.
pub const UNLOAD_RETRY_MS: i64 = 60_000;
pub const MIN_POLL_SECS: u64 = 5;
pub const MAX_POLL_SECS: u64 = 30;
const RECENT_UNLOADS_CAP: usize = 20;
const LIST_TIMEOUT: Duration = Duration::from_secs(5);
const UNLOAD_TIMEOUT: Duration = Duration::from_secs(30);

// llama-server router routes (build b13119). The model listing and the unload
// MUST MATCH `vco_lib/local_model_server/llamacpp.py` `MODELS_PATH` and
// `vco_lib/local_model_server/health.py` `SLOTS_PATH` / `UNLOAD_PATH`.
const MODELS_PATH: &str = "/models";
const SLOTS_PATH: &str = "/slots";
const UNLOAD_PATH: &str = "/models/unload";
/// The router's statuses for a model that holds, or is taking, memory.
const STATUS_LOADED: &str = "loaded";
const STATUS_LOADING: &str = "loading";

/// How often the hub reads the model listing for a given idle time.
pub fn poll_secs(idle_secs: u64) -> u64 {
    (idle_secs / 4).clamp(MIN_POLL_SECS, MAX_POLL_SECS)
}

// ─── Router wire shapes ─────────────────────────────────────────────────

/// One slot's progress evidence: `(slot id, id_task, is_processing)`.
pub type SlotSig = (i64, i64, bool);

/// One model the router lists, with its slots when it is loaded.
#[derive(Debug, Clone, PartialEq)]
pub struct RouterModel {
    pub name: String,
    /// `status.value` of `GET /models` (`loaded`, `loading`, `sleeping`,
    /// `unloaded`, …).
    pub status: String,
    /// The slots of a LOADED model (`None`: not loaded, or unreadable).
    pub slots: Option<Vec<SlotSig>>,
}

impl RouterModel {
    fn resident(&self) -> bool {
        self.status == STATUS_LOADED || self.status == STATUS_LOADING
    }
}

/// `(name, status)` for every entry of a `GET /models` body.
pub fn parse_models(body: &serde_json::Value) -> Option<Vec<(String, String)>> {
    let data = body.get("data")?.as_array()?;
    Some(
        data.iter()
            .filter_map(|e| {
                let name = e.get("id")?.as_str()?.to_string();
                let status = e.get("status");
                let value = status
                    .and_then(|s| s.get("value").and_then(|v| v.as_str()).or_else(|| s.as_str()))
                    .unwrap_or("")
                    .to_string();
                Some((name, value))
            })
            .collect(),
    )
}

/// The slot signatures of a `GET /slots?model=` body.
pub fn parse_slots(body: &serde_json::Value) -> Option<Vec<SlotSig>> {
    Some(
        body.as_array()?
            .iter()
            .map(|s| {
                (
                    s.get("id").and_then(|v| v.as_i64()).unwrap_or(-1),
                    s.get("id_task").and_then(|v| v.as_i64()).unwrap_or(-1),
                    s.get("is_processing").and_then(|v| v.as_bool()).unwrap_or(false),
                )
            })
            .collect(),
    )
}

fn iso(ms: i64) -> Option<String> {
    chrono::DateTime::from_timestamp_millis(ms)
        .map(|d| d.to_rfc3339_opts(chrono::SecondsFormat::Secs, true))
}

pub fn now_ms() -> i64 {
    chrono::Utc::now().timestamp_millis()
}

// ─── The pure decision ──────────────────────────────────────────────────

/// Who decides when a resident model goes.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Holder {
    /// Idle-tracked by the hub: unloaded after the idle time.
    Hub,
    /// Loading, or a slot is processing a request: never unloaded now.
    Busy,
}

#[derive(Debug, Clone)]
struct Track {
    status: String,
    slots: Option<Vec<SlotSig>>,
    /// The last reading could not see the slots: no evidence of idleness.
    unseen: bool,
    last_use_ms: i64,
    holder: Holder,
    unload_requested_ms: Option<i64>,
}

/// What the Services card shows for one resident model.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct ModelView {
    pub name: String,
    /// The router's status (`loaded` / `loading`).
    pub status: String,
    pub holder: Holder,
    /// When a request last used it, as far as the hub can tell.
    pub last_use: Option<String>,
    /// When the hub will unload it (`holder == hub` only).
    pub unload_at: Option<String>,
    pub unload_requested: bool,
}

#[derive(Debug, Default)]
pub struct Tracker {
    tracks: HashMap<String, Track>,
}

impl Tracker {
    /// Fold one router reading in. Only resident models are tracked; a
    /// model that stopped being resident is forgotten.
    pub fn observe(&mut self, models: &[RouterModel], now: i64) {
        self.tracks.retain(|name, _| models.iter().any(|m| &m.name == name && m.resident()));
        for m in models.iter().filter(|m| m.resident()) {
            let processing = m.slots.as_ref().map(|s| s.iter().any(|x| x.2)).unwrap_or(false);
            let busy = m.status == STATUS_LOADING || processing;
            // A loaded model whose slots could not be read: no evidence it is
            // idle, so it counts as used now (never unload what cannot be seen).
            let unseen = m.status == STATUS_LOADED && m.slots.is_none();
            let holder = if busy { Holder::Busy } else { Holder::Hub };
            match self.tracks.get_mut(&m.name) {
                None => {
                    // First sight (a new load, or the hub just started): the
                    // last use is not knowable, so count it as now — the hub
                    // never unloads a model sooner than the idle time after
                    // it first sees it.
                    self.tracks.insert(
                        m.name.clone(),
                        Track {
                            status: m.status.clone(),
                            slots: m.slots.clone(),
                            unseen,
                            last_use_ms: now,
                            holder,
                            unload_requested_ms: None,
                        },
                    );
                }
                Some(t) => {
                    // A new task id (or slot set) means a request was served.
                    let used = t.slots != m.slots || t.status != m.status;
                    t.status = m.status.clone();
                    t.slots = m.slots.clone();
                    t.unseen = unseen;
                    if used {
                        t.unload_requested_ms = None;
                    }
                    if busy || unseen || used || t.holder == Holder::Busy {
                        t.last_use_ms = now;
                    }
                    t.holder = holder;
                }
            }
        }
    }

    /// Models the hub should unload now.
    pub fn due(&self, now: i64, idle_ms: i64) -> Vec<String> {
        let mut out: Vec<String> = self
            .tracks
            .iter()
            .filter(|(_, t)| {
                t.holder == Holder::Hub
                    && t.status == STATUS_LOADED
                    && !t.unseen
                    && now - t.last_use_ms >= idle_ms
                    && t.unload_requested_ms.map(|r| now - r >= UNLOAD_RETRY_MS).unwrap_or(true)
            })
            .map(|(n, _)| n.clone())
            .collect();
        out.sort();
        out
    }

    pub fn mark_unload_requested(&mut self, name: &str, now: i64) {
        if let Some(t) = self.tracks.get_mut(name) {
            t.unload_requested_ms = Some(now);
        }
    }

    pub fn views(&self, idle_ms: i64) -> Vec<ModelView> {
        let mut out: Vec<ModelView> = self
            .tracks
            .iter()
            .map(|(name, t)| ModelView {
                name: name.clone(),
                status: t.status.clone(),
                holder: t.holder,
                last_use: iso(t.last_use_ms),
                unload_at: (t.holder == Holder::Hub).then(|| iso(t.last_use_ms + idle_ms)).flatten(),
                unload_requested: t.unload_requested_ms.is_some(),
            })
            .collect();
        out.sort_by(|a, b| a.name.cmp(&b.name));
        out
    }
}

// ─── Shared state + I/O ─────────────────────────────────────────────────

#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct UnloadEvent {
    pub model: String,
    pub at: Option<String>,
    /// `"idle"` (the hub's timer) or `"manual"` (Services → Unload now).
    pub reason: String,
    pub ok: bool,
    pub error: Option<String>,
}

#[derive(Debug, Default)]
pub struct LifetimeState {
    tracker: Tracker,
    reachable: Option<bool>,
    last_error: Option<String>,
    last_poll_ms: Option<i64>,
    recent_unloads: VecDeque<UnloadEvent>,
}

impl LifetimeState {
    fn record(&mut self, ev: UnloadEvent) {
        self.recent_unloads.push_front(ev);
        self.recent_unloads.truncate(RECENT_UNLOADS_CAP);
    }
}

#[derive(Clone, Default)]
pub struct LifetimeHandle(pub Arc<Mutex<LifetimeState>>);

impl LifetimeHandle {
    fn lock(&self) -> std::sync::MutexGuard<'_, LifetimeState> {
        self.0.lock().unwrap_or_else(|p| p.into_inner())
    }
}

/// Router state: the launcher DB (idle time, Ollama URL) and the tracker.
#[derive(Clone)]
pub struct OllamaLifetimeApi {
    pub db: LauncherDbHandle,
    pub life: LifetimeHandle,
    /// `None` in production: the Ollama URL is this machine's
    /// `service_endpoints` row. Tests pin a fake server here.
    pub ollama_url: Option<String>,
}

impl OllamaLifetimeApi {
    pub fn new(db: LauncherDbHandle) -> Self {
        Self { db, life: LifetimeHandle::default(), ollama_url: None }
    }

    fn base_url(&self) -> String {
        self.ollama_url
            .clone()
            .unwrap_or_else(|| service_endpoints::machine_ollama_url(&self.db.0))
            .trim_end_matches('/')
            .to_string()
    }

    fn idle(&self) -> lt::IdleSetting {
        lt::idle_from_db(&self.db.0)
    }
}

async fn get_json(base: &str, path: &str) -> Result<serde_json::Value, String> {
    let url = format!("{base}{path}");
    let client = vct_launcher_core::services::loopback_http::client_for(&url, LIST_TIMEOUT)?;
    let resp = client.get(&url).send().await.map_err(|e| format!("GET {url}: {e}"))?;
    if !resp.status().is_success() {
        return Err(format!("GET {url}: HTTP {}", resp.status().as_u16()));
    }
    resp.json::<serde_json::Value>()
        .await
        .map_err(|e| format!("GET {url}: unreadable reply: {e}"))
}

/// The router's models, each LOADED one with its slots. `/slots` is never
/// asked of a model that is not loaded (the router would load it to answer);
/// an unreadable slot view is `None` — no evidence, never "idle".
pub async fn fetch_models(base: &str) -> Result<Vec<RouterModel>, String> {
    let body = get_json(base, MODELS_PATH).await?;
    let listed = parse_models(&body)
        .ok_or_else(|| format!("GET {base}{MODELS_PATH}: not a model listing"))?;
    let mut out = Vec::with_capacity(listed.len());
    for (name, status) in listed {
        let slots = if status == STATUS_LOADED {
            let query = format!("{SLOTS_PATH}?model={}", urlencoding_component(&name));
            get_json(base, &query).await.ok().as_ref().and_then(parse_slots)
        } else {
            None
        };
        out.push(RouterModel { name, status, slots });
    }
    Ok(out)
}

/// Percent-encode a model name for a query value (RFC 3986 unreserved kept).
fn urlencoding_component(raw: &str) -> String {
    raw.bytes()
        .map(|b| match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'.' | b'_' | b'~' => (b as char).to_string(),
            _ => format!("%{b:02X}"),
        })
        .collect()
}

/// Unload `model` through the router (`POST /models/unload`): its child
/// exits and its memory is released. A model the router reports as not
/// running is already unloaded — not a failure.
pub async fn send_unload(base: &str, model: &str) -> Result<(), String> {
    let url = format!("{base}{UNLOAD_PATH}");
    let client = vct_launcher_core::services::loopback_http::client_for(&url, UNLOAD_TIMEOUT)?;
    let resp = client
        .post(&url)
        .json(&serde_json::json!({ "model": model }))
        .send()
        .await
        .map_err(|e| format!("POST {url}: {e}"))?;
    if !resp.status().is_success() {
        let code = resp.status().as_u16();
        let body = resp.text().await.unwrap_or_default();
        if code == 400 && body.contains("not running") {
            return Ok(());
        }
        return Err(format!("POST {url}: HTTP {code} {}", body.trim()));
    }
    Ok(())
}

// MUST MATCH vco_lib.ollama_pull.OLLAMA_HEAL_MARKER_REL. Rust only checks for
// the marker; the functional probe and every heal decision stay in Python (A).
const OLLAMA_HEALTH_MARKER_REL: &str = "state/ollama-heal.request";
// The Python verb may run a cold-load probe (180 s), unload the resident
// models, probe again and restart the container: bound it generously (owner
// rule: timeouts are very long by design; dev-GPU speed must not set them).
const OLLAMA_HEALTH_TIMEOUT: Duration = Duration::from_secs(1200);
static OLLAMA_HEALTH_IN_FLIGHT: AtomicBool = AtomicBool::new(false);

fn ollama_health_should_run(marker: bool, watcher: bool, paused: bool) -> bool {
    marker && watcher && !paused
}

fn ollama_health_command(python: &Path, root: &Path) -> Command {
    let mut cmd = Command::new(python).silent();
    cmd.arg("-m")
        .arg("vco_lib.ollama_pull")
        .arg("ollama-health")
        .arg("--consume-marker")
        .arg("--json")
        .current_dir(root)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        // A timed-out probe must not outlive its in-flight guard: without
        // this the child keeps running orphaned while the next tick starts a
        // second one.
        .kill_on_drop(true);
    cmd
}

struct OllamaHealthInFlight;

impl Drop for OllamaHealthInFlight {
    fn drop(&mut self) {
        OLLAMA_HEALTH_IN_FLIGHT.store(false, Ordering::SeqCst);
    }
}

/// Consume the query-written marker through the ONE Python health/heal CLI.
/// No probe or restart decision is mirrored in Rust. The atomic guard keeps a
/// cold model load plus a possible restart from spawning overlapping children.
fn spawn_ollama_health(api: &OllamaLifetimeApi) {
    let marker = vct_launcher_core::paths::vct_root_dir().join(OLLAMA_HEALTH_MARKER_REL);
    if !ollama_health_should_run(
        marker.exists(),
        crate::infra_watchdog::watcher_enabled(&api.db),
        crate::infra_watchdog::is_service_paused("ollama"),
    ) {
        return;
    }
    if OLLAMA_HEALTH_IN_FLIGHT.swap(true, Ordering::SeqCst) {
        return;
    }
    let _in_flight = OllamaHealthInFlight;
    let Some(python) = vct_launcher_core::python_resolve::resolve_python_for_vco_lib() else {
        tracing::warn!("[vct-hub] ollama health: no Python for vco_lib; marker left for the next tick");
        return;
    };
    let Some(root) = vct_launcher_core::orchestrator_manifest::orchestrator_install_root() else {
        tracing::warn!("[vct-hub] ollama health: no orchestrator root; marker left for the next tick");
        return;
    };
    tokio::spawn(async move {
        let _in_flight = _in_flight;
        let result = tokio::time::timeout(
            OLLAMA_HEALTH_TIMEOUT,
            ollama_health_command(&python, &root).output(),
        )
        .await;
        match result {
            Ok(Ok(out)) if out.status.success() => tracing::info!(
                "[vct-hub] ollama health: {}",
                String::from_utf8_lossy(&out.stdout).trim()
            ),
            Ok(Ok(out)) => tracing::warn!(
                "[vct-hub] ollama health CLI failed: {}",
                String::from_utf8_lossy(&out.stderr).trim()
            ),
            Ok(Err(e)) => tracing::warn!("[vct-hub] ollama health CLI could not run: {e}"),
            Err(_) => tracing::warn!("[vct-hub] ollama health CLI timed out"),
        }
    });
}

/// One reading + the unloads it makes due, then the heal-marker step.
/// Returns the poll interval to sleep before the next one. Never fails: an
/// unreachable server is recorded and retried next tick.
pub async fn tick(api: &OllamaLifetimeApi, now: i64) -> u64 {
    tick_with_health(api, now, spawn_ollama_health).await
}

async fn tick_with_health<F>(api: &OllamaLifetimeApi, now: i64, health: F) -> u64
where
    F: FnOnce(&OllamaLifetimeApi) + Send,
{
    let idle = api.idle();
    let poll = poll_secs(idle.secs);
    unload_idle(api, now, idle.secs).await;
    // The heal request does not depend on the model reading: an unreachable
    // or unreadable server is exactly when a queued request matters (L1-H2).
    health(api);
    poll
}

/// Read the router and unload what the idle time made due.
async fn unload_idle(api: &OllamaLifetimeApi, now: i64, idle_secs: u64) {
    let idle_ms = (idle_secs * 1000) as i64;
    let base = api.base_url();
    let models = match fetch_models(&base).await {
        Ok(m) => m,
        Err(e) => {
            let mut st = api.life.lock();
            if st.reachable != Some(false) {
                tracing::debug!("[vct-hub] local model lifetime: the local model server is not readable ({e}); retrying");
            }
            st.reachable = Some(false);
            st.last_error = Some(e);
            st.last_poll_ms = Some(now);
            return;
        }
    };
    let due = {
        let mut st = api.life.lock();
        st.reachable = Some(true);
        st.last_error = None;
        st.last_poll_ms = Some(now);
        st.tracker.observe(&models, now);
        let due = st.tracker.due(now, idle_ms);
        for name in &due {
            st.tracker.mark_unload_requested(name, now);
        }
        due
    };
    for model in due {
        let result = send_unload(&base, &model).await;
        match &result {
            Ok(()) => tracing::info!(
                model = %model,
                idle = %lt::format_secs(idle_secs),
                "[vct-hub] local model lifetime: unloaded {model} — no request used it for {} \
                 (Preferences → Ollama model unloading)",
                lt::format_secs(idle_secs)
            ),
            Err(e) => tracing::warn!(
                model = %model,
                "[vct-hub] local model lifetime: could not unload {model}: {e}; retrying in {}s",
                UNLOAD_RETRY_MS / 1000
            ),
        }
        api.life.lock().record(UnloadEvent {
            model,
            at: iso(now),
            reason: "idle".into(),
            ok: result.is_ok(),
            error: result.err(),
        });
    }
}

/// Start the unloader. Runs for the hub's lifetime; every failure is soft.
pub fn spawn_ollama_lifetime(api: OllamaLifetimeApi) {
    tracing::info!(
        caller_keep_alive = %lt::format_secs(lt::table().caller_keep_alive_secs),
        "[vct-hub] local model lifetime: the hub unloads idle local models (idle time: \
         Preferences → Ollama model unloading)"
    );
    tokio::spawn(async move {
        loop {
            let poll = tick(&api, now_ms()).await;
            tokio::time::sleep(Duration::from_secs(poll)).await;
        }
    });
}

// ─── Routes ─────────────────────────────────────────────────────────────

pub fn router() -> Router<OllamaLifetimeApi> {
    Router::new()
        .route("/ollama/models", get(get_models))
        .route("/ollama/models/unload", post(post_unload))
}

#[derive(Debug, Serialize)]
pub struct ModelsStatus {
    pub reachable: bool,
    pub error: Option<String>,
    pub idle_secs: u64,
    pub idle: String,
    pub idle_stored_invalid: bool,
    pub caller_keep_alive: String,
    pub poll_secs: u64,
    pub models: Vec<ModelView>,
    pub recent_unloads: Vec<UnloadEvent>,
}

async fn get_models(State(api): State<OllamaLifetimeApi>) -> impl IntoResponse {
    let idle = api.idle();
    let poll = poll_secs(idle.secs);
    let now = now_ms();
    // A fresh reading, folded into the same tracker the unloader uses, so
    // the card never shows a stale list. Reading the router loads nothing.
    let fetched = fetch_models(&api.base_url()).await;
    let mut st = api.life.lock();
    let (reachable, error) = match fetched {
        Ok(models) => {
            st.tracker.observe(&models, now);
            (true, None)
        }
        Err(e) => (false, Some(e)),
    };
    Json(ModelsStatus {
        reachable,
        error,
        idle_secs: idle.secs,
        idle: lt::format_secs(idle.secs),
        idle_stored_invalid: idle.stored_invalid,
        caller_keep_alive: lt::format_secs(lt::table().caller_keep_alive_secs),
        poll_secs: poll,
        models: if reachable { st.tracker.views((idle.secs * 1000) as i64) } else { Vec::new() },
        recent_unloads: st.recent_unloads.iter().cloned().collect(),
    })
}

#[derive(Debug, Deserialize)]
struct UnloadRequest {
    model: String,
}

async fn post_unload(
    State(api): State<OllamaLifetimeApi>,
    Json(req): Json<UnloadRequest>,
) -> impl IntoResponse {
    let model = req.model.trim().to_string();
    if model.is_empty() {
        return error_response(StatusCode::BAD_REQUEST, "model_required", "name the model to unload");
    }
    let now = now_ms();
    api.life.lock().tracker.mark_unload_requested(&model, now);
    let result = send_unload(&api.base_url(), &model).await;
    match &result {
        Ok(()) => tracing::info!(model = %model, "[vct-hub] local model lifetime: unloaded {model} on request (Services → Unload now)"),
        Err(e) => tracing::warn!(model = %model, "[vct-hub] local model lifetime: Unload now failed for {model}: {e}"),
    }
    api.life.lock().record(UnloadEvent {
        model: model.clone(),
        at: iso(now),
        reason: "manual".into(),
        ok: result.is_ok(),
        error: result.as_ref().err().cloned(),
    });
    match result {
        Ok(()) => Json(serde_json::json!({ "ok": true, "model": model })).into_response(),
        Err(e) => error_response(
            StatusCode::BAD_GATEWAY,
            "ollama_unload_failed",
            format!("the local model server did not unload {model}: {e}"),
        ),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::routing::{get as aget, post as apost};

    const MIN: i64 = 60_000;

    fn loaded(name: &str, task: i64) -> RouterModel {
        RouterModel { name: name.into(), status: STATUS_LOADED.into(), slots: Some(vec![(0, task, false)]) }
    }

    #[test]
    fn poll_interval_follows_the_idle_time() {
        assert_eq!(poll_secs(0), MIN_POLL_SECS);
        assert_eq!(poll_secs(120), 30);
        assert_eq!(poll_secs(60), 15);
        assert_eq!(poll_secs(1800), MAX_POLL_SECS);
    }

    /// The core claim: a model is unloaded after the idle time since its
    /// last served task, not before.
    #[test]
    fn unloads_after_idle_not_before() {
        let idle = 10 * MIN;
        let mut t = Tracker::default();
        let t0 = 1_800_000_000_000;
        t.observe(&[loaded("qwen", 1)], t0); // first sight
        t.observe(&[loaded("qwen", 2)], t0 + 5 * MIN); // a task at t0+5m
        t.observe(&[loaded("qwen", 2)], t0 + 10 * MIN);
        assert!(t.due(t0 + 14 * MIN, idle).is_empty(), "9 min idle is not 10");
        assert_eq!(t.due(t0 + 15 * MIN, idle), vec!["qwen".to_string()]);
        let v = &t.views(idle)[0];
        assert_eq!((v.holder, v.status.as_str()), (Holder::Hub, "loaded"));
        assert_eq!(v.last_use, iso(t0 + 5 * MIN));
    }

    /// A model serving tasks keeps being refreshed and is never due.
    #[test]
    fn keeps_a_model_in_use() {
        let idle = 2 * MIN;
        let mut t = Tracker::default();
        let t0 = 1_800_000_000_000;
        for i in 0..20 {
            let now = t0 + i * 30_000;
            t.observe(&[loaded("qwen", i)], now);
            assert!(t.due(now, idle).is_empty(), "a new task every 30 s, never idle (step {i})");
        }
    }

    /// First sight (hub restart) never unloads before a full idle time.
    #[test]
    fn first_sight_counts_as_now() {
        let mut t = Tracker::default();
        let t0 = 1_800_000_000_000;
        t.observe(&[loaded("m", 9)], t0);
        assert!(t.due(t0 + 9 * MIN, 10 * MIN).is_empty());
        assert_eq!(t.due(t0 + 10 * MIN, 10 * MIN).len(), 1);
    }

    /// A processing slot, a loading model and an unreadable slot view are
    /// never idle; asleep / unloaded models are not tracked at all.
    #[test]
    fn busy_unseen_and_non_resident_models_are_never_due() {
        let mut t = Tracker::default();
        let t0 = 1_800_000_000_000;
        let models = [
            RouterModel { name: "working".into(), status: STATUS_LOADED.into(), slots: Some(vec![(0, 1, true)]) },
            RouterModel { name: "coming".into(), status: STATUS_LOADING.into(), slots: None },
            RouterModel { name: "unseen".into(), status: STATUS_LOADED.into(), slots: None },
            RouterModel { name: "asleep".into(), status: "sleeping".into(), slots: None },
        ];
        for i in 0..5 {
            t.observe(&models, t0 + i * 10 * MIN);
        }
        assert!(t.due(t0 + 100 * MIN, 0).is_empty());
        let names: Vec<String> = t.views(0).into_iter().map(|v| v.name).collect();
        assert_eq!(names, vec!["coming".to_string(), "unseen".to_string(), "working".to_string()]);
        assert_eq!(t.views(0)[0].holder, Holder::Busy);
    }

    #[test]
    fn a_failed_unload_is_retried_after_a_minute() {
        let mut t = Tracker::default();
        let t0 = 1_800_000_000_000;
        t.observe(&[loaded("m", 1)], t0);
        t.mark_unload_requested("m", t0 + 10 * MIN);
        assert!(t.due(t0 + 10 * MIN + 30_000, 10 * MIN).is_empty());
        assert_eq!(t.due(t0 + 11 * MIN, 10 * MIN).len(), 1);
    }

    #[test]
    fn a_model_no_longer_resident_is_forgotten() {
        let mut t = Tracker::default();
        let t0 = 1_800_000_000_000;
        t.observe(&[loaded("m", 1)], t0);
        t.observe(&[RouterModel { name: "m".into(), status: "unloaded".into(), slots: None }], t0 + MIN);
        assert!(t.views(0).is_empty());
    }

    /// The wire parsers read build b13119's shapes (status object, slots list).
    #[test]
    fn the_router_bodies_parse() {
        let models = serde_json::json!({ "data": [
            { "id": "a", "owned_by": "llamacpp", "status": { "value": "loaded" } },
            { "id": "b", "owned_by": "llamacpp", "status": { "value": "unloaded", "failed": true, "exit_code": 1 } }
        ] });
        assert_eq!(
            parse_models(&models),
            Some(vec![("a".to_string(), "loaded".to_string()), ("b".to_string(), "unloaded".to_string())])
        );
        assert_eq!(parse_models(&serde_json::json!({ "models": [] })), None);
        let slots = serde_json::json!([{ "id": 0, "id_task": 3, "is_processing": false, "n_ctx": 2048 }]);
        assert_eq!(parse_slots(&slots), Some(vec![(0, 3, false)]));
        assert_eq!(urlencoding_component("a b/c:d"), "a%20b%2Fc%3Ad");
    }

    fn api_for(base: &str) -> OllamaLifetimeApi {
        let db = vct_launcher_core::db::Db::open_in_memory().unwrap();
        OllamaLifetimeApi {
            db: LauncherDbHandle(Arc::new(db)),
            life: LifetimeHandle::default(),
            ollama_url: Some(base.to_string()),
        }
    }

    /// Fail-safe: the server down → nothing breaks, nothing is unloaded, the
    /// status says unreachable. (With the hub down entirely, the preset's
    /// `sleep-idle-seconds` releases a model on its own.)
    #[tokio::test]
    async fn an_unreachable_server_is_reported_not_fatal() {
        let api = api_for("http://127.0.0.1:9");
        assert_eq!(tick(&api, now_ms()).await, poll_secs(600));
        let st = api.life.lock();
        assert_eq!(st.reachable, Some(false));
        assert!(st.last_error.is_some());
    }

    /// The hub's service probe for Ollama must not load a model.
    #[test]
    fn the_ollama_health_probe_does_not_load_a_model() {
        use vct_launcher_core::services::service_endpoints::CoreService;
        let path = vct_launcher_core::services::service_status::health_path(CoreService::Ollama);
        assert!(
            ![
                "/api/generate",
                "/api/embed",
                "/api/embeddings",
                "/api/chat",
                "/v1/embeddings",
                "/v1/chat/completions",
                "/models/load"
            ]
            .contains(&path),
            "{path} would load a model just to probe"
        );
    }

    #[test]
    fn functional_health_marker_honours_the_shared_gates() {
        assert!(ollama_health_should_run(true, true, false));
        assert!(!ollama_health_should_run(false, true, false), "no marker, no subprocess");
        assert!(!ollama_health_should_run(true, false, false), "user disabled auto-restart");
        assert!(!ollama_health_should_run(true, true, true), "shared pause marker");
    }

    #[test]
    fn functional_health_uses_the_python_ssot_cli() {
        let cmd = ollama_health_command(std::path::Path::new("/venv/python"), std::path::Path::new("/repo"));
        let args: Vec<String> = cmd.as_std().get_args().map(|a| a.to_string_lossy().into_owned()).collect();
        assert_eq!(args, ["-m", "vco_lib.ollama_pull", "ollama-health", "--consume-marker", "--json"]);
        assert_eq!(cmd.as_std().get_current_dir(), Some(std::path::Path::new("/repo")));
    }

    #[cfg(target_os = "linux")]
    #[tokio::test]
    async fn a_timed_out_health_child_is_killed_not_orphaned() {
        use std::os::unix::fs::PermissionsExt;
        // The SAME builder the hub spawns with, pointed at a long sleeper: when
        // the timeout drops the output future, the child must be gone.
        let dir = tempfile::tempdir().unwrap();
        let pid_file = dir.path().join("pid");
        let script = dir.path().join("sleeper.sh");
        std::fs::write(&script, format!("#!/bin/sh\necho $$ > '{}'\nexec sleep 30\n", pid_file.display())).unwrap();
        std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();
        let mut cmd = ollama_health_command(&script, dir.path());
        let timed_out = tokio::time::timeout(Duration::from_millis(1500), cmd.output()).await;
        assert!(timed_out.is_err(), "the sleeper must outlive the short timeout");
        let pid: i32 = std::fs::read_to_string(&pid_file).unwrap().trim().parse().unwrap();
        let mut alive = true;
        for _ in 0..50 {
            // Gone, or a zombie (killed, waiting for tokio's orphan reaper).
            let stat = std::fs::read_to_string(format!("/proc/{pid}/stat")).unwrap_or_default();
            let state = stat.rsplit(") ").next().and_then(|rest| rest.chars().next());
            if stat.is_empty() || state == Some('Z') {
                alive = false;
                break;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        if alive {
            unsafe { libc::kill(pid, libc::SIGKILL) };
        }
        assert!(!alive, "the timed-out health child {pid} is still running");
    }

    #[tokio::test]
    async fn tick_invokes_the_functional_health_consumer_once() {
        let fake = FakeRouter::default();
        let base = spawn_router(fake).await;
        let api = api_for(&base);
        let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let seen = calls.clone();
        tick_with_health(&api, now_ms(), move |_| {
            seen.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        })
        .await;
        assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 1);
    }

    // ── Against a fake llama-server router (v0.2.111 review round 2, L1-H2) ─

    /// One router model: `(status, id_task, is_processing)` — the shape
    /// build b13119 answers on `GET /models` and `GET /slots?model=`.
    #[derive(Clone, Default)]
    struct FakeRouter {
        models: Arc<Mutex<Vec<(String, String, i64, bool)>>>,
        unloads: Arc<Mutex<Vec<serde_json::Value>>>,
        slot_reads: Arc<Mutex<Vec<String>>>,
        fail_unload: Arc<Mutex<bool>>,
    }

    impl FakeRouter {
        fn set(&self, models: &[(&str, &str, i64, bool)]) {
            *self.models.lock().unwrap() =
                models.iter().map(|(n, s, t, p)| (n.to_string(), s.to_string(), *t, *p)).collect();
        }
        fn status_of(&self, name: &str) -> Option<String> {
            self.models.lock().unwrap().iter().find(|m| m.0 == name).map(|m| m.1.clone())
        }
    }

    async fn spawn_router(fake: FakeRouter) -> String {
        use axum::extract::Query;
        let (f1, f2, f3) = (fake.clone(), fake.clone(), fake.clone());
        let app = Router::new()
            .route(
                "/models",
                aget(move || {
                    let f = f1.clone();
                    async move {
                        let data: Vec<serde_json::Value> = f
                            .models
                            .lock()
                            .unwrap()
                            .iter()
                            .map(|(n, s, _, _)| serde_json::json!({
                                "id": n, "object": "model", "owned_by": "llamacpp",
                                "status": { "value": s }
                            }))
                            .collect();
                        Json(serde_json::json!({ "object": "list", "data": data }))
                    }
                }),
            )
            .route(
                "/slots",
                aget(move |Query(q): Query<HashMap<String, String>>| {
                    let f = f2.clone();
                    async move {
                        let name = q.get("model").cloned().unwrap_or_default();
                        f.slot_reads.lock().unwrap().push(name.clone());
                        let found = f.models.lock().unwrap().iter().find(|m| m.0 == name).cloned();
                        match found {
                            Some((_, s, t, p)) if s == "loaded" => Json(serde_json::json!([
                                { "id": 0, "id_task": t, "is_processing": p }
                            ]))
                            .into_response(),
                            // The router answers this by LOADING the model.
                            _ => (StatusCode::INTERNAL_SERVER_ERROR, "would load").into_response(),
                        }
                    }
                }),
            )
            .route(
                "/models/unload",
                apost(move |Json(body): Json<serde_json::Value>| {
                    let f = f3.clone();
                    async move {
                        if *f.fail_unload.lock().unwrap() {
                            return (StatusCode::INTERNAL_SERVER_ERROR, "boom").into_response();
                        }
                        let name = body["model"].as_str().unwrap_or("").to_string();
                        let mut models = f.models.lock().unwrap();
                        match models.iter_mut().find(|m| m.0 == name) {
                            Some(m) if m.1 == "loaded" || m.1 == "loading" => {
                                m.1 = "unloaded".into();
                                f.unloads.lock().unwrap().push(body);
                                Json(serde_json::json!({ "success": true })).into_response()
                            }
                            _ => (
                                StatusCode::BAD_REQUEST,
                                Json(serde_json::json!({ "error": {
                                    "code": 400, "message": "model is not running",
                                    "type": "invalid_request_error" } })),
                            )
                                .into_response(),
                        }
                    }
                }),
            );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        format!("http://{addr}")
    }

    /// The core claim on llama-server: a model whose slots show no new task
    /// for the idle time is unloaded through the router; a used one stays.
    #[tokio::test]
    async fn the_router_unloads_the_idle_model_and_keeps_the_used_one() {
        let fake = FakeRouter::default();
        let base = spawn_router(fake.clone()).await;
        let api = api_for(&base);
        api.db.0.app_state_set(lt::IDLE_APP_STATE_KEY, "2m").unwrap();
        let t0 = now_ms();
        fake.set(&[("idle-model", "loaded", 3, false), ("busy-model", "loaded", 3, false)]);
        assert_eq!(tick(&api, t0).await, 30, "2 min idle → 30 s poll");
        assert!(fake.unloads.lock().unwrap().is_empty(), "first sight never unloads");
        // busy-model served a request (a new task id); idle-model did not.
        fake.set(&[("idle-model", "loaded", 3, false), ("busy-model", "loaded", 7, false)]);
        tick(&api, t0 + MIN).await;
        // 2.5 min after idle-model's last task; 1.5 min after busy-model's.
        tick(&api, t0 + 2 * MIN + 30_000).await;
        assert_eq!(fake.unloads.lock().unwrap().clone(), vec![serde_json::json!({ "model": "idle-model" })]);
        assert_eq!(fake.status_of("busy-model").as_deref(), Some("loaded"));
        let ev = api.life.lock().recent_unloads[0].clone();
        assert_eq!((ev.model.as_str(), ev.reason.as_str(), ev.ok), ("idle-model", "idle", true));
    }

    /// Unset preference = 10 minutes on the router too.
    #[tokio::test]
    async fn the_router_follows_the_ten_minute_default() {
        let fake = FakeRouter::default();
        let base = spawn_router(fake.clone()).await;
        let api = api_for(&base);
        let t0 = now_ms();
        fake.set(&[("m", "loaded", 1, false)]);
        tick(&api, t0).await;
        tick(&api, t0 + 9 * MIN).await;
        assert!(fake.unloads.lock().unwrap().is_empty());
        tick(&api, t0 + 10 * MIN).await;
        assert_eq!(fake.unloads.lock().unwrap().len(), 1);
    }

    /// A request in flight or a load in progress is never idle, and a model
    /// that is not loaded is never asked for its slots (that would load it).
    #[tokio::test]
    async fn a_processing_or_loading_model_is_never_unloaded_or_woken() {
        let fake = FakeRouter::default();
        let base = spawn_router(fake.clone()).await;
        let api = api_for(&base);
        api.db.0.app_state_set(lt::IDLE_APP_STATE_KEY, "0").unwrap();
        let t0 = now_ms();
        fake.set(&[
            ("working", "loaded", 4, true),
            ("coming", "loading", 0, false),
            ("asleep", "sleeping", 0, false),
            ("gone", "unloaded", 0, false),
        ]);
        tick(&api, t0).await;
        tick(&api, t0 + 2 * MIN).await;
        assert!(fake.unloads.lock().unwrap().is_empty());
        assert!(fake.slot_reads.lock().unwrap().iter().all(|n| n == "working"));
        let names: Vec<String> = api.life.lock().tracker.views(0).into_iter().map(|v| v.name).collect();
        assert_eq!(names, vec!["coming".to_string(), "working".to_string()], "only resident models are listed");
    }

    /// L1-H2: the heal marker is consumed whatever the residency read says —
    /// a listing the hub cannot read never starves the health consumer.
    #[tokio::test]
    async fn the_heal_step_runs_even_when_the_model_listing_fails() {
        let api = api_for("http://127.0.0.1:9");
        let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let seen = calls.clone();
        tick_with_health(&api, now_ms(), move |_| {
            seen.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        })
        .await;
        assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 1);
        assert_eq!(api.life.lock().reachable, Some(false));
    }

    #[tokio::test]
    async fn a_failed_router_unload_is_logged_and_retried() {
        let fake = FakeRouter::default();
        *fake.fail_unload.lock().unwrap() = true;
        let base = spawn_router(fake.clone()).await;
        let api = api_for(&base);
        api.db.0.app_state_set(lt::IDLE_APP_STATE_KEY, "0").unwrap();
        let t0 = now_ms();
        fake.set(&[("m", "loaded", 1, false)]);
        tick(&api, t0).await;
        let ev = api.life.lock().recent_unloads.front().cloned().unwrap();
        assert!(!ev.ok && ev.error.is_some());
        tick(&api, t0 + 10_000).await;
        assert_eq!(api.life.lock().recent_unloads.len(), 1, "no retry within a minute");
        tick(&api, t0 + 61_000).await;
        assert_eq!(api.life.lock().recent_unloads.len(), 2, "retried after a minute");
    }

    /// Services → Unload now goes through the router; a model that already
    /// stopped counts as unloaded, not as a failure.
    #[tokio::test]
    async fn the_routes_report_and_unload_through_the_router() {
        let fake = FakeRouter::default();
        let base = spawn_router(fake.clone()).await;
        let api = api_for(&base);
        fake.set(&[("qwen", "loaded", 2, false)]);
        let app = router().with_state(api.clone());
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let client = reqwest::Client::new();
        let status: serde_json::Value = client
            .get(format!("http://{addr}/ollama/models"))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(status["reachable"], true);
        assert_eq!(status["idle"], "10m");
        assert_eq!(status["models"][0]["name"], "qwen");
        assert_eq!(status["models"][0]["holder"], "hub");
        assert!(status["models"][0]["unload_at"].is_string());
        for _ in 0..2 {
            let resp = client
                .post(format!("http://{addr}/ollama/models/unload"))
                .json(&serde_json::json!({ "model": "qwen" }))
                .send()
                .await
                .unwrap();
            assert!(resp.status().is_success(), "the second unload finds it already stopped");
        }
        assert_eq!(fake.unloads.lock().unwrap().clone(), vec![serde_json::json!({ "model": "qwen" })]);
        assert_eq!(api.life.lock().recent_unloads[0].reason, "manual");
    }
}
