// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! The hub owns how long the local model server keeps a model loaded
//! (v0.2.106, owner ruling 2026-11-11: "the hub manages unloading"; ported to
//! llama.cpp's `llama-server` router in v0.2.111, review round 2 L1-H2).
//!
//! ## Mechanism
//!
//! * **The hub is the only one that unloads for idleness.** The router preset
//!   turns the server's own timer off (`sleep-idle-seconds = -1`). Measured
//!   on build b13119 (2026-12-13): that timer runs in each model's child
//!   whatever the hub does, and when it fires the child releases its weights
//!   (about 2 GB of VRAM for the KG embedder) — it would unload a model the
//!   user put on the Keep loaded list, or any model with "Never" picked. While
//!   the hub is not running, nothing unloads a model.
//! * **The hub decides.** Every few seconds (a quarter of the idle time,
//!   5–30 s; every 30 s when the idle time is "never") this task reads the
//!   router's `GET /models`: a model whose status is `loaded` or `loading`
//!   holds memory. For a `loaded` model it also reads `GET /slots?model=<name>`:
//!   each slot's `id_task` and `is_processing`. A task id that changed between
//!   two readings means the model served a request; a slot processing, or a
//!   model still loading, is busy. When no request used a model for the idle
//!   time from Preferences (`app_state[local_models.idle_unload]`, 10 min when
//!   unset; `never` = never) the hub unloads it with `POST /models/unload`
//!   and logs it.
//! * **The Keep loaded list wins.** A model on
//!   `app_state[local_models.keep_loaded]` (Preferences → Keep loaded; VCO
//!   model ids, mapped to the router's names through VCO's model table —
//!   `vct_launcher_core::services::local_models_keep_loaded`) is never
//!   unloaded for being idle, and is asked to load (`POST /models/load`) ONCE
//!   each time the server comes up, so it is really resident (a listed model
//!   the hub finds already resident counts as that one load). One request:
//!   the router also unloads on its own when a new model needs a slot
//!   (`--models-max`, its idle LRU goes first — measured), and asking again
//!   would only make two models evict each other. "Unload now" (Services)
//!   is the user's own request and is honoured: the model then stays unloaded
//!   until the server or the hub restarts.
//! * **A load that fails is said once.** The router records a failed start as
//!   `status.failed`; the hub logs it and shows it (Services), and does not
//!   ask again until the server comes back up.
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
//! * **A restart needs positive evidence.** The hub takes the server as
//!   restarted — every model unloaded, each listed model asked to load once
//!   more — only after a reading found nothing listening (the connection
//!   refused, reset or closed before any answer). A reading that timed out
//!   (a busy server) or answered an error is not a restart: the models the
//!   user unloaded by hand, or the router evicted, stay as they are.
//!
//! What it cannot see: a single request that runs longer than the idle time
//! with no other slot activity is seen as busy (`is_processing`), never idle;
//! and a server restart shorter than one poll interval (5–30 s) — the listed
//! models are then loaded by their first request, and are never unloaded.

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
use vct_launcher_core::services::local_models_keep_loaded as keep;
use vct_launcher_core::services::local_models_lifetime as lt;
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
const LOAD_TIMEOUT: Duration = Duration::from_secs(30);

// llama-server router routes (build b13119). The model listing and the unload
// MUST MATCH `vco_lib/local_model_server/llamacpp.py` `MODELS_PATH` and
// `vco_lib/local_model_server/health.py` `SLOTS_PATH` / `UNLOAD_PATH`.
const MODELS_PATH: &str = "/models";
const SLOTS_PATH: &str = "/slots";
const UNLOAD_PATH: &str = "/models/unload";
const LOAD_PATH: &str = "/models/load";
/// The router's statuses for a model that holds, or is taking, memory.
const STATUS_LOADED: &str = "loaded";
const STATUS_LOADING: &str = "loading";

/// How often the hub reads the model listing for a given idle time.
pub fn poll_secs(idle_secs: u64) -> u64 {
    (idle_secs / 4).clamp(MIN_POLL_SECS, MAX_POLL_SECS)
}

/// The poll interval for an idle setting: a quarter of the idle time; the
/// maximum when the hub never unloads (it still loads the Keep loaded models
/// and refreshes the Services card).
pub fn poll_for(idle: &lt::IdleSetting) -> u64 {
    idle.secs.map(poll_secs).unwrap_or(MAX_POLL_SECS)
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
                    .and_then(|s| {
                        s.get("value")
                            .and_then(|v| v.as_str())
                            .or_else(|| s.as_str())
                    })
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
                    s.get("is_processing")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false),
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
    /// On the Keep loaded list: the hub never unloads it for being idle.
    KeepLoaded,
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
    /// The router names on the Keep loaded list (`set_keep_loaded`).
    keep: Vec<String>,
}

impl Tracker {
    /// The Keep loaded list, as the router names its models.
    pub fn set_keep_loaded(&mut self, served_names: &[String]) {
        self.keep = served_names.to_vec();
    }

    /// The holder the Services card shows: a listed model is `KeepLoaded`
    /// unless it is busy right now.
    fn holder_of(&self, name: &str, holder: Holder) -> Holder {
        if holder == Holder::Hub && self.keep.iter().any(|k| k.as_str() == name) {
            Holder::KeepLoaded
        } else {
            holder
        }
    }

    /// Fold one router reading in. Only resident models are tracked; a
    /// model that stopped being resident is forgotten.
    pub fn observe(&mut self, models: &[RouterModel], now: i64) {
        self.tracks
            .retain(|name, _| models.iter().any(|m| &m.name == name && m.resident()));
        for m in models.iter().filter(|m| m.resident()) {
            let processing = m
                .slots
                .as_ref()
                .map(|s| s.iter().any(|x| x.2))
                .unwrap_or(false);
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
            .filter(|(name, t)| {
                t.holder == Holder::Hub
                    && !self.keep.iter().any(|k| k.as_str() == name.as_str())
                    && t.status == STATUS_LOADED
                    && !t.unseen
                    && now - t.last_use_ms >= idle_ms
                    && t.unload_requested_ms
                        .map(|r| now - r >= UNLOAD_RETRY_MS)
                        .unwrap_or(true)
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
            .map(|(name, t)| {
                let holder = self.holder_of(name, t.holder);
                ModelView {
                    name: name.clone(),
                    status: t.status.clone(),
                    holder,
                    last_use: iso(t.last_use_ms),
                    unload_at: (holder == Holder::Hub)
                        .then(|| iso(t.last_use_ms + idle_ms))
                        .flatten(),
                    unload_requested: t.unload_requested_ms.is_some(),
                }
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

/// A Keep loaded model the server could not load (the Services card shows it).
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct LoadEvent {
    pub model: String,
    pub at: Option<String>,
    pub error: String,
}

/// What the Keep loaded step remembers between two readings.
#[derive(Debug, Default)]
struct KeepStep {
    /// Listed models already loaded once since the server was last seen
    /// down — asked by the hub, found resident, or unloaded by the user's
    /// "Unload now" — so the hub never asks for them again (see the module doc).
    requested: Vec<String>,
    /// Listed models whose failed start was already reported.
    failed: Vec<String>,
    /// The list the previous reading saw (`None` before the first one): an
    /// entry added since is a new one.
    listed: Option<Vec<String>>,
    /// A reading since the last good one proved the server gone (a refused
    /// or reset connection: [`ReadError::server_gone`]). The next good
    /// reading is then a restarted server, which starts with every model
    /// unloaded. A reading that only timed out or answered an error leaves
    /// this false: a busy server did not restart, and taking it for one would
    /// load back the models the user unloaded by hand or the router evicted
    /// (review round 3, B1-L1).
    seen_gone: bool,
}

#[derive(Debug, Default)]
pub struct LifetimeState {
    tracker: Tracker,
    reachable: Option<bool>,
    last_error: Option<String>,
    last_poll_ms: Option<i64>,
    recent_unloads: VecDeque<UnloadEvent>,
    recent_load_failures: VecDeque<LoadEvent>,
    keep_step: KeepStep,
}

impl LifetimeState {
    fn record(&mut self, ev: UnloadEvent) {
        self.recent_unloads.push_front(ev);
        self.recent_unloads.truncate(RECENT_UNLOADS_CAP);
    }

    fn record_load_failure(&mut self, ev: LoadEvent) {
        self.recent_load_failures.push_front(ev);
        self.recent_load_failures.truncate(RECENT_UNLOADS_CAP);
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
        Self {
            db,
            life: LifetimeHandle::default(),
            ollama_url: None,
        }
    }

    fn base_url(&self) -> String {
        self.ollama_url
            .clone()
            .unwrap_or_else(|| service_endpoints::machine_local_models_url(&self.db.0))
            .trim_end_matches('/')
            .to_string()
    }

    fn idle(&self) -> lt::IdleSetting {
        lt::idle_from_db(&self.db.0)
    }

    fn keep_loaded(&self) -> keep::KeepLoadedSetting {
        keep::from_db(&self.db.0)
    }

    fn endpoint_row(&self) -> Option<vct_launcher_core::db::service_endpoints::ServiceEndpointRow> {
        service_endpoints::machine_row(&self.db.0, service_endpoints::CoreService::LocalModels)
    }
}

/// A reading that failed, and whether the failure is positive evidence that
/// no server is listening any more.
#[derive(Debug, Clone, PartialEq)]
pub struct ReadError {
    pub message: String,
    /// True only when the request never reached a server: the connection was
    /// refused, reset or closed before any answer (nothing listens on the
    /// port — the server is stopped or restarting). A reading that timed out
    /// (a busy server), answered an HTTP error or an unreadable body (a
    /// server that is there) is NOT that evidence. See [`server_gone`].
    pub server_gone: bool,
}

impl std::fmt::Display for ReadError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message)
    }
}

/// Whether a failed send proves the server is gone (see [`ReadError`]): a
/// transport failure that is not a timeout. Pure over the two facts reqwest
/// reports, so both arms are unit-tested.
pub fn server_gone(is_timeout: bool, is_transport: bool) -> bool {
    is_transport && !is_timeout
}

async fn get_json(
    base: &str,
    path: &str,
    row: Option<&vct_launcher_core::db::service_endpoints::ServiceEndpointRow>,
) -> Result<serde_json::Value, ReadError> {
    let url = format!("{base}{path}");
    let answered = |message: String| ReadError {
        message,
        server_gone: false,
    };
    let client = vct_launcher_core::services::loopback_http::client_for(&url, LIST_TIMEOUT)
        .map_err(answered)?;
    // v0.2.111 NETX: every route but /health needs the server's key; no
    // readable key is an error naming the fix, never an unauthenticated call.
    let request = vct_launcher_core::services::local_models_key::authorize_for_row(
        client.get(&url),
        &url,
        row,
    )
    .map_err(answered)?;
    let resp = request.send().await.map_err(|e| ReadError {
        message: format!("GET {url}: {e}"),
        server_gone: server_gone(e.is_timeout(), e.is_connect() || e.is_request()),
    })?;
    if !resp.status().is_success() {
        return Err(answered(format!(
            "GET {url}: HTTP {}",
            resp.status().as_u16()
        )));
    }
    resp.json::<serde_json::Value>()
        .await
        .map_err(|e| answered(format!("GET {url}: unreadable reply: {e}")))
}

/// Percent-encode a model name for a query value (RFC 3986 unreserved kept).
fn urlencoding_component(raw: &str) -> String {
    raw.bytes()
        .map(|b| match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'.' | b'_' | b'~' => {
                (b as char).to_string()
            }
            _ => format!("%{b:02X}"),
        })
        .collect()
}

/// One reading of the router: its models, each LOADED one with its slots, and
/// the ones whose last start it records as failed. `/slots` is never asked of
/// a model that is not loaded (the router would load it to answer — measured:
/// it wakes a sleeping one too); an unreadable slot view is `None` — no
/// evidence, never "idle".
pub async fn fetch_listing(
    base: &str,
    row: Option<&vct_launcher_core::db::service_endpoints::ServiceEndpointRow>,
) -> Result<Listing, ReadError> {
    let body = get_json(base, MODELS_PATH, row).await?;
    let listed = parse_models(&body).ok_or_else(|| ReadError {
        message: format!("GET {base}{MODELS_PATH}: not a model listing"),
        server_gone: false,
    })?;
    let mut models = Vec::with_capacity(listed.len());
    for (name, status) in listed {
        let slots = if status == STATUS_LOADED {
            let query = format!("{SLOTS_PATH}?model={}", urlencoding_component(&name));
            get_json(base, &query, row)
                .await
                .ok()
                .as_ref()
                .and_then(parse_slots)
        } else {
            None
        };
        models.push(RouterModel {
            name,
            status,
            slots,
        });
    }
    Ok(Listing {
        models,
        failed: parse_failed_models(&body).unwrap_or_default(),
    })
}

/// What one `GET /models` reading holds.
#[derive(Debug, Default)]
pub struct Listing {
    pub models: Vec<RouterModel>,
    /// The models whose `status.failed` is true.
    pub failed: Vec<String>,
}

/// The names a `GET /models` body marks as failed, in its order.
pub fn parse_failed_models(body: &serde_json::Value) -> Option<Vec<String>> {
    let data = body.get("data")?.as_array()?;
    Some(
        data.iter()
            .filter(|e| {
                e.get("status")
                    .and_then(|s| s.get("failed"))
                    .and_then(|v| v.as_bool())
                    == Some(true)
            })
            .filter_map(|e| e.get("id")?.as_str().map(str::to_string))
            .collect(),
    )
}

/// The router's models, each LOADED one with its slots (see [`fetch_listing`]).
pub async fn fetch_models(
    base: &str,
    row: Option<&vct_launcher_core::db::service_endpoints::ServiceEndpointRow>,
) -> Result<Vec<RouterModel>, String> {
    fetch_listing(base, row)
        .await
        .map(|l| l.models)
        .map_err(|e| e.message)
}

/// Ask the router to load `model` (`POST /models/load`). The load itself is
/// asynchronous: the router answers at once and the model's status becomes
/// `loading`. A model that is already loaded, loading or asleep answers
/// "already running" — not a failure.
pub async fn send_load(
    base: &str,
    model: &str,
    row: Option<&vct_launcher_core::db::service_endpoints::ServiceEndpointRow>,
) -> Result<(), String> {
    let url = format!("{base}{LOAD_PATH}");
    let client = vct_launcher_core::services::loopback_http::client_for(&url, LOAD_TIMEOUT)?;
    // v0.2.111 NETX: the server's key (see `get_json`).
    let resp = vct_launcher_core::services::local_models_key::authorize_for_row(
        client.post(&url),
        &url,
        row,
    )?
    .json(&serde_json::json!({ "model": model }))
    .send()
    .await
    .map_err(|e| format!("POST {url}: {e}"))?;
    if !resp.status().is_success() {
        let code = resp.status().as_u16();
        let body = resp.text().await.unwrap_or_default();
        if code == 400 && body.contains("already running") {
            return Ok(());
        }
        return Err(format!("POST {url}: HTTP {code} {}", body.trim()));
    }
    Ok(())
}

/// Unload `model` through the router (`POST /models/unload`): its child
/// exits and its memory is released. A model the router reports as not
/// running is already unloaded — not a failure.
pub async fn send_unload(
    base: &str,
    model: &str,
    row: Option<&vct_launcher_core::db::service_endpoints::ServiceEndpointRow>,
) -> Result<(), String> {
    let url = format!("{base}{UNLOAD_PATH}");
    let client = vct_launcher_core::services::loopback_http::client_for(&url, UNLOAD_TIMEOUT)?;
    // v0.2.111 NETX: the server's key (see `get_json`).
    let resp = vct_launcher_core::services::local_models_key::authorize_for_row(
        client.post(&url),
        &url,
        row,
    )?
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

// MUST MATCH vco_lib.local_models_ops.OLLAMA_HEAL_MARKER_REL. Rust only checks for
// the marker; the functional probe and every heal decision stay in Python (A).
const OLLAMA_HEALTH_MARKER_REL: &str = "state/local-models-heal.request";
// The Python verb may run a cold-load probe (180 s), unload the resident
// models, probe again and restart the container: bound it generously (owner
// rule: timeouts are very long by design; dev-GPU speed must not set them).
const OLLAMA_HEALTH_TIMEOUT: Duration = Duration::from_secs(1200);
static OLLAMA_HEALTH_IN_FLIGHT: AtomicBool = AtomicBool::new(false);

fn ollama_health_should_run(marker: bool, watcher: bool, paused: bool) -> bool {
    marker && watcher && !paused
}

/// The shared watchdog pause marker of the local model server, by its
/// service key (the shared helper maps it to the marker file name).
fn local_models_paused() -> bool {
    crate::infra_watchdog::is_service_paused(service_endpoints::CoreService::LocalModels.name())
}

fn ollama_health_command(python: &Path, root: &Path) -> Command {
    let mut cmd = Command::new(python).silent();
    cmd.arg("-m")
        .arg("vco_lib.local_models_ops")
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
        local_models_paused(),
    ) {
        return;
    }
    if OLLAMA_HEALTH_IN_FLIGHT.swap(true, Ordering::SeqCst) {
        return;
    }
    let _in_flight = OllamaHealthInFlight;
    let Some(python) = vct_launcher_core::python_resolve::resolve_python_for_vco_lib() else {
        tracing::warn!(
            "[vct-hub] ollama health: no Python for vco_lib; marker left for the next tick"
        );
        return;
    };
    let Some(root) = vct_launcher_core::orchestrator_manifest::orchestrator_install_root() else {
        tracing::warn!(
            "[vct-hub] ollama health: no orchestrator root; marker left for the next tick"
        );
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
    let poll = reconcile(api, now).await;
    // The heal request does not depend on the model reading: an unreachable
    // or unreadable server is exactly when a queued request matters (L1-H2).
    health(api);
    poll
}

/// One reading, then what it makes the hub do: load the Keep loaded models
/// that are not resident (once each), report a load the server records as
/// failed (once), unload what the idle time made due. Returns the poll
/// interval to sleep before the next one. Never fails: an unreachable server
/// is recorded and retried next tick.
async fn reconcile(api: &OllamaLifetimeApi, now: i64) -> u64 {
    let idle = api.idle();
    let poll = poll_for(&idle);
    let keep_names = api.keep_loaded().served_names();
    let base = api.base_url();
    let row = api.endpoint_row();
    let listing = match fetch_listing(&base, row.as_ref()).await {
        Ok(l) => l,
        Err(e) => {
            let mut st = api.life.lock();
            if st.reachable != Some(false) {
                tracing::debug!("[vct-hub] local model lifetime: the local model server is not readable ({e}); retrying");
            }
            st.reachable = Some(false);
            st.last_poll_ms = Some(now);
            if e.server_gone {
                st.keep_step.seen_gone = true;
            }
            st.last_error = Some(e.message);
            return poll;
        }
    };
    let (due, to_load, newly_failed) = {
        let mut st = api.life.lock();
        st.reachable = Some(true);
        st.last_error = None;
        st.last_poll_ms = Some(now);
        if st.keep_step.seen_gone {
            // The server was gone (nothing listened) and answers again: a
            // restarted server, every model starts unloaded.
            st.keep_step.requested.clear();
            st.keep_step.failed.clear();
            st.keep_step.seen_gone = false;
        }
        for name in &keep_names {
            if st
                .keep_step
                .listed
                .as_ref()
                .is_some_and(|l| !l.contains(name))
            {
                // Added to the list since the last reading: a new entry.
                st.keep_step.requested.retain(|r| r != name);
                st.keep_step.failed.retain(|r| r != name);
            }
        }
        st.keep_step.listed = Some(keep_names.clone());
        let to_load: Vec<String> = keep_names
            .iter()
            .filter(|n| {
                !listing.models.iter().any(|m| &m.name == *n && m.resident())
                    && !st.keep_step.requested.contains(*n)
            })
            .cloned()
            .collect();
        st.keep_step.requested.extend(to_load.iter().cloned());
        // A listed model already resident counts as its one load: when it
        // later leaves memory (Unload now, or the router making room for
        // another model) it is not asked for again.
        for name in &keep_names {
            if listing
                .models
                .iter()
                .any(|m| &m.name == name && m.resident())
                && !st.keep_step.requested.contains(name)
            {
                st.keep_step.requested.push(name.clone());
            }
        }
        let newly_failed: Vec<String> = keep_names
            .iter()
            .filter(|n| listing.failed.contains(*n) && !st.keep_step.failed.contains(*n))
            .cloned()
            .collect();
        st.keep_step.failed.extend(newly_failed.iter().cloned());
        st.tracker.set_keep_loaded(&keep_names);
        st.tracker.observe(&listing.models, now);
        let due = match idle.secs {
            Some(secs) => st.tracker.due(now, (secs * 1000) as i64),
            None => Vec::new(),
        };
        for name in &due {
            st.tracker.mark_unload_requested(name, now);
        }
        (due, to_load, newly_failed)
    };
    for model in newly_failed {
        tracing::warn!(
            model = %model,
            "[vct-hub] local model lifetime: the server could not load {model}, which is on the Keep \
             loaded list (Preferences → Ollama model unloading). It is not asked again until the \
             server restarts"
        );
        api.life.lock().record_load_failure(LoadEvent {
            model,
            at: iso(now),
            error:
                "the local model server records its last start as failed (a missing or unreadable \
                    model file)"
                    .into(),
        });
    }
    for model in to_load {
        match send_load(&base, &model, row.as_ref()).await {
            Ok(()) => tracing::info!(
                model = %model,
                "[vct-hub] local model lifetime: loading {model} — it is on the Keep loaded list \
                 (Preferences → Ollama model unloading)"
            ),
            Err(e) => {
                tracing::warn!(
                    model = %model,
                    "[vct-hub] local model lifetime: could not ask the server to load {model} (Keep \
                     loaded list): {e}; not asked again until the server restarts"
                );
                api.life.lock().record_load_failure(LoadEvent {
                    model,
                    at: iso(now),
                    error: e,
                });
            }
        }
    }
    for model in due {
        let result = send_unload(&base, &model, row.as_ref()).await;
        match &result {
            Ok(()) => tracing::info!(
                model = %model,
                idle = %lt::format_idle(idle.secs),
                "[vct-hub] local model lifetime: unloaded {model} — no request used it for {} \
                 (Preferences → Ollama model unloading)",
                lt::format_idle(idle.secs)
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
    poll
}

/// Start the unloader. Runs for the hub's lifetime; every failure is soft.
pub fn spawn_local_models_lifetime(api: OllamaLifetimeApi) {
    tracing::info!(
        "[vct-hub] local model lifetime: the hub is the one that unloads idle local models (idle \
         time and the Keep loaded list: Preferences → Ollama model unloading); the server's own \
         idle timer is off"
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
    /// `None` = never (the hub unloads nothing for being idle).
    pub idle_secs: Option<u64>,
    pub idle: String,
    pub idle_stored_invalid: bool,
    /// The Keep loaded list, as the router names its models.
    pub keep_loaded: Vec<String>,
    pub poll_secs: u64,
    pub models: Vec<ModelView>,
    pub recent_unloads: Vec<UnloadEvent>,
    /// Listed models the server could not load (newest first).
    pub recent_load_failures: Vec<LoadEvent>,
}

async fn get_models(State(api): State<OllamaLifetimeApi>) -> impl IntoResponse {
    let idle = api.idle();
    let poll = poll_for(&idle);
    let keep_names = api.keep_loaded().served_names();
    let now = now_ms();
    // A fresh reading, folded into the same tracker the unloader uses, so
    // the card never shows a stale list. Reading the router loads nothing.
    let row = api.endpoint_row();
    let fetched = fetch_models(&api.base_url(), row.as_ref()).await;
    let mut st = api.life.lock();
    let (reachable, error) = match fetched {
        Ok(models) => {
            st.tracker.set_keep_loaded(&keep_names);
            st.tracker.observe(&models, now);
            (true, None)
        }
        Err(e) => (false, Some(e)),
    };
    Json(ModelsStatus {
        reachable,
        error,
        idle_secs: idle.secs,
        idle: lt::format_idle(idle.secs),
        idle_stored_invalid: idle.stored_invalid,
        keep_loaded: keep_names,
        poll_secs: poll,
        models: if reachable {
            st.tracker
                .views(idle.secs.map(|s| (s * 1000) as i64).unwrap_or(0))
        } else {
            Vec::new()
        },
        recent_unloads: st.recent_unloads.iter().cloned().collect(),
        recent_load_failures: st.recent_load_failures.iter().cloned().collect(),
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
        return error_response(
            StatusCode::BAD_REQUEST,
            "model_required",
            "name the model to unload",
        );
    }
    let now = now_ms();
    {
        let mut st = api.life.lock();
        st.tracker.mark_unload_requested(&model, now);
        // The user's own unload is honoured for a Keep loaded model too: the
        // hub does not load it back until the server comes up again.
        if !st.keep_step.requested.contains(&model) {
            st.keep_step.requested.push(model.clone());
        }
    }
    let row = api.endpoint_row();
    let result = send_unload(&api.base_url(), &model, row.as_ref()).await;
    match &result {
        Ok(()) => {
            tracing::info!(model = %model, "[vct-hub] local model lifetime: unloaded {model} on request (Services → Unload now)")
        }
        Err(e) => {
            tracing::warn!(model = %model, "[vct-hub] local model lifetime: Unload now failed for {model}: {e}")
        }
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
        RouterModel {
            name: name.into(),
            status: STATUS_LOADED.into(),
            slots: Some(vec![(0, task, false)]),
        }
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
        assert!(
            t.due(t0 + 14 * MIN, idle).is_empty(),
            "9 min idle is not 10"
        );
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
            assert!(
                t.due(now, idle).is_empty(),
                "a new task every 30 s, never idle (step {i})"
            );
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
            RouterModel {
                name: "working".into(),
                status: STATUS_LOADED.into(),
                slots: Some(vec![(0, 1, true)]),
            },
            RouterModel {
                name: "coming".into(),
                status: STATUS_LOADING.into(),
                slots: None,
            },
            RouterModel {
                name: "unseen".into(),
                status: STATUS_LOADED.into(),
                slots: None,
            },
            RouterModel {
                name: "asleep".into(),
                status: "sleeping".into(),
                slots: None,
            },
        ];
        for i in 0..5 {
            t.observe(&models, t0 + i * 10 * MIN);
        }
        assert!(t.due(t0 + 100 * MIN, 0).is_empty());
        let names: Vec<String> = t.views(0).into_iter().map(|v| v.name).collect();
        assert_eq!(
            names,
            vec![
                "coming".to_string(),
                "unseen".to_string(),
                "working".to_string()
            ]
        );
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
        t.observe(
            &[RouterModel {
                name: "m".into(),
                status: "unloaded".into(),
                slots: None,
            }],
            t0 + MIN,
        );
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
            Some(vec![
                ("a".to_string(), "loaded".to_string()),
                ("b".to_string(), "unloaded".to_string())
            ])
        );
        assert_eq!(parse_models(&serde_json::json!({ "models": [] })), None);
        let slots =
            serde_json::json!([{ "id": 0, "id_task": 3, "is_processing": false, "n_ctx": 2048 }]);
        assert_eq!(parse_slots(&slots), Some(vec![(0, 3, false)]));
        assert_eq!(urlencoding_component("a b/c:d"), "a%20b%2Fc%3Ad");
    }

    /// v0.2.111 NETX: the key every test router demands — the one
    /// process-wide test key (`test_env::install_local_models_test_key`).
    fn install_test_key() -> &'static str {
        vct_launcher_core::test_env::install_local_models_test_key()
    }

    /// The fake router answers like b13043 with a key file: 401 without
    /// `Authorization: Bearer <key>` (only `/health` is public).
    async fn require_test_key(
        req: axum::extract::Request,
        next: axum::middleware::Next,
    ) -> axum::response::Response {
        let ok = req.uri().path() == "/health"
            || req
                .headers()
                .get(axum::http::header::AUTHORIZATION)
                .and_then(|v| v.to_str().ok())
                == Some(format!("Bearer {}", install_test_key()).as_str());
        if ok {
            next.run(req).await
        } else {
            (StatusCode::UNAUTHORIZED, "Invalid API Key").into_response()
        }
    }

    fn seed_own_row(db: &vct_launcher_core::db::Db, base: &str) {
        use vct_launcher_core::db::service_endpoints::{EndpointMode, ServiceEndpointRow};

        let url = reqwest::Url::parse(base).unwrap();
        let mut row = ServiceEndpointRow::new(
            "local_models",
            EndpointMode::VcoManaged,
            url.host_str().unwrap(),
            url.port_or_known_default().unwrap(),
        );
        row.scheme = url.scheme().to_string();
        db.service_endpoint_seed_for_tests(&row).unwrap();
    }

    fn api_for(base: &str) -> OllamaLifetimeApi {
        install_test_key();
        let db = vct_launcher_core::db::Db::open_in_memory().unwrap();
        seed_own_row(&db, base);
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
        let path =
            vct_launcher_core::services::service_status::health_path(CoreService::LocalModels);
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
        assert!(
            !ollama_health_should_run(false, true, false),
            "no marker, no subprocess"
        );
        assert!(
            !ollama_health_should_run(true, false, false),
            "user disabled auto-restart"
        );
        assert!(
            !ollama_health_should_run(true, true, true),
            "shared pause marker"
        );
    }

    /// The health gate sees both a marker the launcher's Stop writes (the
    /// shared writer, by service key) and one left on disk before v0.2.111.
    #[test]
    #[serial_test::serial]
    fn functional_health_gate_reads_the_launcher_written_and_the_kept_marker() {
        use vct_launcher_core::services::watchdog_pause;
        let _g = vct_launcher_core::test_env::state_dir_guard();
        assert!(!local_models_paused());
        watchdog_pause::create_pause_marker(service_endpoints::CoreService::LocalModels.name())
            .unwrap();
        assert!(local_models_paused(), "a Stop after the update");
        watchdog_pause::remove_pause_marker(service_endpoints::CoreService::LocalModels.name())
            .unwrap();
        assert!(!local_models_paused());
        std::fs::create_dir_all(watchdog_pause::pause_dir()).unwrap();
        std::fs::write(watchdog_pause::pause_dir().join("ollama"), b"").unwrap();
        assert!(local_models_paused(), "a marker written before the update");
    }

    #[test]
    fn functional_health_uses_the_python_ssot_cli() {
        let cmd = ollama_health_command(
            std::path::Path::new("/venv/python"),
            std::path::Path::new("/repo"),
        );
        let args: Vec<String> = cmd
            .as_std()
            .get_args()
            .map(|a| a.to_string_lossy().into_owned())
            .collect();
        assert_eq!(
            args,
            [
                "-m",
                "vco_lib.local_models_ops",
                "ollama-health",
                "--consume-marker",
                "--json"
            ]
        );
        assert_eq!(
            cmd.as_std().get_current_dir(),
            Some(std::path::Path::new("/repo"))
        );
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
        std::fs::write(
            &script,
            format!(
                "#!/bin/sh\necho $$ > '{}'\nexec sleep 30\n",
                pid_file.display()
            ),
        )
        .unwrap();
        std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();
        let mut cmd = ollama_health_command(&script, dir.path());
        let timed_out = tokio::time::timeout(Duration::from_millis(1500), cmd.output()).await;
        assert!(
            timed_out.is_err(),
            "the sleeper must outlive the short timeout"
        );
        let pid: i32 = std::fs::read_to_string(&pid_file)
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        let mut alive = true;
        for _ in 0..50 {
            // Gone, or a zombie (killed, waiting for tokio's orphan reaper).
            let stat = std::fs::read_to_string(format!("/proc/{pid}/stat")).unwrap_or_default();
            let state = stat
                .rsplit(") ")
                .next()
                .and_then(|rest| rest.chars().next());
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
        /// Every `POST /models/load` body, in order.
        loads: Arc<Mutex<Vec<serde_json::Value>>>,
        /// Models whose start fails (the router lists them `unloaded` with
        /// `status.failed`, as build b13119 does).
        fail_load_for: Arc<Mutex<Vec<String>>>,
        /// When set, `GET /models` answers this HTTP status instead of the
        /// listing (a server that is there but failing).
        models_error: Arc<Mutex<Option<u16>>>,
    }

    impl FakeRouter {
        fn set(&self, models: &[(&str, &str, i64, bool)]) {
            *self.models.lock().unwrap() = models
                .iter()
                .map(|(n, s, t, p)| (n.to_string(), s.to_string(), *t, *p))
                .collect();
        }
        fn status_of(&self, name: &str) -> Option<String> {
            self.models
                .lock()
                .unwrap()
                .iter()
                .find(|m| m.0 == name)
                .map(|m| m.1.clone())
        }
    }

    async fn spawn_router(fake: FakeRouter) -> String {
        use axum::extract::Query;
        let (f1, f2, f3, f4) = (fake.clone(), fake.clone(), fake.clone(), fake.clone());
        let app = Router::new()
            .route(
                "/models",
                aget(move || {
                    let f = f1.clone();
                    async move {
                        if let Some(code) = *f.models_error.lock().unwrap() {
                            return (StatusCode::from_u16(code).unwrap(), "busy").into_response();
                        }
                        let data: Vec<serde_json::Value> = f
                            .models
                            .lock()
                            .unwrap()
                            .iter()
                            .map(|(n, s, _, _)| serde_json::json!({
                                "id": n, "object": "model", "owned_by": "llamacpp",
                                "status": if f.fail_load_for.lock().unwrap().contains(n) {
                                    serde_json::json!({ "value": s, "failed": true, "exit_code": 1 })
                                } else {
                                    serde_json::json!({ "value": s })
                                }
                            }))
                            .collect();
                        Json(serde_json::json!({ "object": "list", "data": data })).into_response()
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
            )
            .route(
                "/models/load",
                apost(move |Json(body): Json<serde_json::Value>| {
                    let f = f4.clone();
                    async move {
                        let name = body["model"].as_str().unwrap_or("").to_string();
                        f.loads.lock().unwrap().push(body.clone());
                        let mut models = f.models.lock().unwrap();
                        match models.iter_mut().find(|m| m.0 == name) {
                            None => (
                                StatusCode::NOT_FOUND,
                                Json(serde_json::json!({ "error": {
                                    "message": "File Not Found", "type": "not_found_error", "code": 404 } })),
                            )
                                .into_response(),
                            Some(m) if m.1 != "unloaded" => (
                                StatusCode::BAD_REQUEST,
                                Json(serde_json::json!({ "error": {
                                    "code": 400, "message": "model is already running",
                                    "type": "invalid_request_error" } })),
                            )
                                .into_response(),
                            // As build b13119: the answer comes at once; the
                            // start then fails, or the model reads `loading`.
                            Some(m) => {
                                let fails = f.fail_load_for.lock().unwrap().contains(&name);
                                m.1 = if fails { "unloaded".into() } else { "loading".into() };
                                m.2 = 0;
                                Json(serde_json::json!({ "success": true })).into_response()
                            }
                        }
                    }
                }),
            )
            .layer(axum::middleware::from_fn(require_test_key));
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
        api.db
            .0
            .app_state_set(lt::IDLE_APP_STATE_KEY, "2m")
            .unwrap();
        let t0 = now_ms();
        fake.set(&[
            ("idle-model", "loaded", 3, false),
            ("busy-model", "loaded", 3, false),
        ]);
        assert_eq!(tick(&api, t0).await, 30, "2 min idle → 30 s poll");
        assert!(
            fake.unloads.lock().unwrap().is_empty(),
            "first sight never unloads"
        );
        // busy-model served a request (a new task id); idle-model did not.
        fake.set(&[
            ("idle-model", "loaded", 3, false),
            ("busy-model", "loaded", 7, false),
        ]);
        tick(&api, t0 + MIN).await;
        // 2.5 min after idle-model's last task; 1.5 min after busy-model's.
        tick(&api, t0 + 2 * MIN + 30_000).await;
        assert_eq!(
            fake.unloads.lock().unwrap().clone(),
            vec![serde_json::json!({ "model": "idle-model" })]
        );
        assert_eq!(fake.status_of("busy-model").as_deref(), Some("loaded"));
        let ev = api.life.lock().recent_unloads[0].clone();
        assert_eq!(
            (ev.model.as_str(), ev.reason.as_str(), ev.ok),
            ("idle-model", "idle", true)
        );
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
        assert!(fake
            .slot_reads
            .lock()
            .unwrap()
            .iter()
            .all(|n| n == "working"));
        let names: Vec<String> = api
            .life
            .lock()
            .tracker
            .views(0)
            .into_iter()
            .map(|v| v.name)
            .collect();
        assert_eq!(
            names,
            vec!["coming".to_string(), "working".to_string()],
            "only resident models are listed"
        );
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
        assert_eq!(
            api.life.lock().recent_unloads.len(),
            1,
            "no retry within a minute"
        );
        tick(&api, t0 + 61_000).await;
        assert_eq!(
            api.life.lock().recent_unloads.len(),
            2,
            "retried after a minute"
        );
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
            assert!(
                resp.status().is_success(),
                "the second unload finds it already stopped"
            );
        }
        assert_eq!(
            fake.unloads.lock().unwrap().clone(),
            vec![serde_json::json!({ "model": "qwen" })]
        );
        assert_eq!(api.life.lock().recent_unloads[0].reason, "manual");
    }

    // ── Keep loaded (v0.2.111, owner 2026-12-11: "it is the keep-alive") ──

    /// The list as it is stored: `app_state[local_models.keep_loaded]`, a
    /// JSON array of VCO model ids. The router names the KG embedder
    /// `qwen3-embedding-0.6b` (the table's `served_as` for that id).
    const KEEP_KEY: &str = "local_models.keep_loaded";
    const QWEN_ID: &str = "qwen3-embedding:0.6b";
    const QWEN: &str = "qwen3-embedding-0.6b";
    const JINA_ID: &str = "unclemusclez/jina-embeddings-v2-base-code:latest";
    const JINA: &str = "jina-embeddings-v2-base-code";

    fn keep(api: &OllamaLifetimeApi, ids: &[&str]) {
        api.db
            .0
            .app_state_set(KEEP_KEY, &serde_json::to_string(ids).unwrap())
            .unwrap();
    }

    fn loads(fake: &FakeRouter) -> Vec<String> {
        fake.loads
            .lock()
            .unwrap()
            .iter()
            .map(|b| b["model"].as_str().unwrap_or("").to_string())
            .collect()
    }

    fn holder_of(api: &OllamaLifetimeApi, name: &str) -> serde_json::Value {
        let views = api.life.lock().tracker.views(0);
        serde_json::to_value(
            &views
                .iter()
                .find(|v| v.name == name)
                .expect("tracked")
                .holder,
        )
        .unwrap()
    }

    /// The promise: a listed model is never unloaded for being idle, however
    /// short the idle time and however long it sits unused; other models still go.
    #[tokio::test]
    async fn a_listed_model_is_never_unloaded_for_being_idle() {
        let fake = FakeRouter::default();
        let base = spawn_router(fake.clone()).await;
        let api = api_for(&base);
        keep(&api, &[QWEN_ID]);
        api.db.0.app_state_set(lt::IDLE_APP_STATE_KEY, "0").unwrap();
        let t0 = now_ms();
        fake.set(&[
            (QWEN, "loaded", 1, false),
            ("other-model", "loaded", 1, false),
        ]);
        tick(&api, t0).await;
        assert_eq!(holder_of(&api, "other-model"), "hub");
        tick(&api, t0 + 5 * MIN).await;
        tick(&api, t0 + 6 * 60 * MIN).await;
        assert_eq!(
            fake.unloads.lock().unwrap().clone(),
            vec![serde_json::json!({ "model": "other-model" })],
            "only the unlisted model is unloaded"
        );
        assert_eq!(fake.status_of(QWEN).as_deref(), Some("loaded"));
        assert_eq!(holder_of(&api, QWEN), "keep_loaded");
        let views = api.life.lock().tracker.views(0);
        assert!(
            views
                .iter()
                .find(|v| v.name == QWEN)
                .unwrap()
                .unload_at
                .is_none(),
            "a listed model has no unload time"
        );
        assert!(
            fake.loads.lock().unwrap().is_empty(),
            "a listed model that is already resident is not asked to load"
        );
    }

    /// The idle time "never" (Preferences) is what happens: nothing is
    /// unloaded, however long it sits unused.
    #[tokio::test]
    async fn the_never_setting_unloads_nothing() {
        let fake = FakeRouter::default();
        let base = spawn_router(fake.clone()).await;
        let api = api_for(&base);
        api.db
            .0
            .app_state_set(lt::IDLE_APP_STATE_KEY, "never")
            .unwrap();
        let t0 = now_ms();
        fake.set(&[("m", "loaded", 1, false), ("n", "loaded", 4, false)]);
        assert_eq!(
            tick(&api, t0).await,
            MAX_POLL_SECS,
            "never polls at the maximum interval"
        );
        tick(&api, t0 + 30 * MIN).await;
        tick(&api, t0 + 48 * 60 * MIN).await;
        assert!(fake.unloads.lock().unwrap().is_empty());
        assert_eq!(
            (
                fake.status_of("m").as_deref(),
                fake.status_of("n").as_deref()
            ),
            (Some("loaded"), Some("loaded"))
        );
        assert!(!api.life.lock().tracker.views(0).is_empty());
    }

    /// A listed model is asked to load once when the server is up — once,
    /// not on every tick.
    #[tokio::test]
    async fn a_listed_model_is_loaded_once_when_the_server_is_up() {
        let fake = FakeRouter::default();
        let base = spawn_router(fake.clone()).await;
        let api = api_for(&base);
        keep(&api, &[JINA_ID, QWEN_ID]);
        let t0 = now_ms();
        fake.set(&[
            (QWEN, "unloaded", 0, false),
            (JINA, "unloaded", 0, false),
            ("other-model", "unloaded", 0, false),
        ]);
        tick(&api, t0).await;
        assert_eq!(
            loads(&fake),
            vec![JINA.to_string(), QWEN.to_string()],
            "only the listed models, once each"
        );
        // The loads complete; the models then sit idle far past the idle time.
        fake.set(&[
            (QWEN, "loaded", 0, false),
            (JINA, "loaded", 0, false),
            ("other-model", "unloaded", 0, false),
        ]);
        for step in [5_000, 30_000, 5 * MIN, 30 * MIN, 3 * 60 * MIN] {
            tick(&api, t0 + step).await;
        }
        assert_eq!(loads(&fake).len(), 2, "asked once, not again");
        assert!(fake.unloads.lock().unwrap().is_empty());
        assert_eq!(
            fake.slot_reads
                .lock()
                .unwrap()
                .iter()
                .filter(|n| n.as_str() == "other-model")
                .count(),
            0
        );
    }

    /// "Unload now" is the user's own request and is honoured; the hub does
    /// not load the model straight back.
    #[tokio::test]
    async fn unload_now_is_honoured_for_a_listed_model() {
        let fake = FakeRouter::default();
        let base = spawn_router(fake.clone()).await;
        let api = api_for(&base);
        keep(&api, &[QWEN_ID]);
        let t0 = now_ms();
        fake.set(&[(QWEN, "unloaded", 0, false)]);
        tick(&api, t0).await;
        fake.set(&[(QWEN, "loaded", 0, false)]);
        tick(&api, t0 + MIN).await;
        let row = api.endpoint_row();
        send_unload(&base, QWEN, row.as_ref()).await.unwrap();
        assert_eq!(fake.status_of(QWEN).as_deref(), Some("unloaded"));
        tick(&api, t0 + 2 * MIN).await;
        tick(&api, t0 + 20 * MIN).await;
        assert_eq!(loads(&fake).len(), 1, "not loaded back");
        assert_eq!(
            fake.unloads.lock().unwrap().len(),
            1,
            "the one unload asked for"
        );
    }

    /// Services -> "Unload now" through the hub's own route.
    async fn unload_now(api: &OllamaLifetimeApi, model: &str) {
        let app = router().with_state(api.clone());
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let resp = reqwest::Client::new()
            .post(format!("http://{addr}/ollama/models/unload"))
            .json(&serde_json::json!({ "model": model }))
            .send()
            .await
            .unwrap();
        assert!(resp.status().is_success(), "{}", resp.status());
    }

    /// A listed model the hub first sees already resident (the hub started
    /// after the server, or a request loaded it first) counts as loaded once:
    /// when it later leaves memory — "Unload now", or the router making room
    /// for another model — the hub does not load it straight back.
    #[tokio::test]
    async fn a_listed_model_found_resident_is_not_loaded_back_after_it_leaves() {
        let fake = FakeRouter::default();
        let base = spawn_router(fake.clone()).await;
        let api = api_for(&base);
        keep(&api, &[QWEN_ID, JINA_ID]);
        let t0 = now_ms();
        fake.set(&[(QWEN, "loaded", 1, false), (JINA, "loaded", 1, false)]);
        tick(&api, t0).await;
        assert!(loads(&fake).is_empty(), "already resident: nothing to load");
        // Services -> Unload now for one, the router's eviction for the other.
        unload_now(&api, QWEN).await;
        fake.set(&[(QWEN, "unloaded", 0, false), (JINA, "unloaded", 0, false)]);
        tick(&api, t0 + MIN).await;
        tick(&api, t0 + 20 * MIN).await;
        assert!(
            loads(&fake).is_empty(),
            "neither is loaded back: {:?}",
            loads(&fake)
        );
    }

    /// Unload now before the hub's first reading: honoured too.
    #[tokio::test]
    async fn unload_now_before_the_first_reading_is_not_undone() {
        let fake = FakeRouter::default();
        let base = spawn_router(fake.clone()).await;
        let api = api_for(&base);
        keep(&api, &[QWEN_ID]);
        fake.set(&[(QWEN, "loaded", 1, false)]);
        unload_now(&api, QWEN).await;
        tick(&api, now_ms()).await;
        assert!(
            loads(&fake).is_empty(),
            "the user's unload is not undone: {:?}",
            loads(&fake)
        );
    }

    /// A server that was down and answers again starts with every model
    /// unloaded: each listed model is asked once more.
    #[tokio::test]
    async fn a_listed_model_is_asked_again_after_the_server_comes_back() {
        let fake = FakeRouter::default();
        let base = spawn_router(fake.clone()).await;
        let api = api_for(&base);
        keep(&api, &[QWEN_ID]);
        let t0 = now_ms();
        fake.set(&[(QWEN, "unloaded", 0, false)]);
        tick(&api, t0).await;
        assert_eq!(loads(&fake).len(), 1);
        // The same tracker, pointed at a server that is down.
        let down = pointed_at(&api, "http://127.0.0.1:9");
        tick(&down, t0 + MIN).await;
        assert_eq!(api.life.lock().reachable, Some(false));
        // Back up, with every model unloaded as a restarted server starts.
        fake.set(&[(QWEN, "unloaded", 0, false)]);
        tick(&api, t0 + 2 * MIN).await;
        assert_eq!(loads(&fake).len(), 2, "asked again once the server is back");
        tick(&api, t0 + 3 * MIN).await;
        assert_eq!(loads(&fake).len(), 2);
    }

    /// A listener that accepts every connection and never answers: a server
    /// so busy that the reading times out.
    async fn spawn_silent_server() -> String {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            let mut held = Vec::new();
            while let Ok((sock, _)) = listener.accept().await {
                held.push(sock);
            }
        });
        format!("http://{addr}")
    }

    fn pointed_at(api: &OllamaLifetimeApi, base: &str) -> OllamaLifetimeApi {
        let db = vct_launcher_core::db::Db::open_in_memory().unwrap();
        seed_own_row(&db, base);
        OllamaLifetimeApi {
            db: LauncherDbHandle(Arc::new(db)),
            life: api.life.clone(),
            ollama_url: Some(base.into()),
        }
    }

    /// Review round 3 (B1-L1): one failed reading that is not evidence of a
    /// restart — a timeout on a busy server, or an HTTP error from a server
    /// that is there — must not undo the user's "Unload now" (nor a router
    /// eviction): the next good reading loads nothing back.
    #[tokio::test]
    async fn a_timed_out_or_failing_reading_is_not_a_restart() {
        let fake = FakeRouter::default();
        let base = spawn_router(fake.clone()).await;
        let api = api_for(&base);
        keep(&api, &[QWEN_ID, JINA_ID]);
        let t0 = now_ms();
        fake.set(&[(QWEN, "unloaded", 0, false), (JINA, "unloaded", 0, false)]);
        tick(&api, t0).await;
        assert_eq!(loads(&fake).len(), 2);
        fake.set(&[(QWEN, "loaded", 1, false), (JINA, "loaded", 1, false)]);
        tick(&api, t0 + MIN).await;
        // The user unloads one by hand; the router evicts the other.
        unload_now(&api, QWEN).await;
        fake.set(&[(QWEN, "unloaded", 0, false), (JINA, "unloaded", 0, false)]);
        // A reading that times out (a busy server) ...
        let silent = spawn_silent_server().await;
        tick(&pointed_at(&api, &silent), t0 + 2 * MIN).await;
        assert_eq!(api.life.lock().reachable, Some(false));
        tick(&api, t0 + 3 * MIN).await;
        assert_eq!(
            loads(&fake).len(),
            2,
            "a timeout is not a restart: {:?}",
            loads(&fake)
        );
        // ... and a reading the server answers with an error.
        *fake.models_error.lock().unwrap() = Some(503);
        tick(&api, t0 + 4 * MIN).await;
        assert_eq!(api.life.lock().reachable, Some(false));
        *fake.models_error.lock().unwrap() = None;
        tick(&api, t0 + 5 * MIN).await;
        assert_eq!(
            loads(&fake).len(),
            2,
            "an HTTP error is not a restart: {:?}",
            loads(&fake)
        );
        // A refused connection is: then each listed model is asked once more.
        tick(&pointed_at(&api, "http://127.0.0.1:9"), t0 + 6 * MIN).await;
        tick(&api, t0 + 7 * MIN).await;
        assert_eq!(loads(&fake).len(), 4, "{:?}", loads(&fake));
    }

    /// Which failed send counts as "nothing listens": a transport failure
    /// that is not a timeout.
    #[test]
    fn only_a_transport_failure_that_is_not_a_timeout_proves_the_server_gone() {
        assert!(server_gone(false, true));
        assert!(!server_gone(true, true), "a timeout is a busy server");
        assert!(!server_gone(false, false));
        assert!(!server_gone(true, false));
    }

    /// A model added to the list is asked to load; the others are not asked again.
    #[tokio::test]
    async fn a_model_added_to_the_list_is_asked_once() {
        let fake = FakeRouter::default();
        let base = spawn_router(fake.clone()).await;
        let api = api_for(&base);
        keep(&api, &[QWEN_ID]);
        let t0 = now_ms();
        fake.set(&[(QWEN, "unloaded", 0, false), (JINA, "unloaded", 0, false)]);
        tick(&api, t0).await;
        keep(&api, &[QWEN_ID, JINA_ID]);
        tick(&api, t0 + MIN).await;
        assert_eq!(loads(&fake), vec![QWEN.to_string(), JINA.to_string()]);
        tick(&api, t0 + 2 * MIN).await;
        assert_eq!(loads(&fake).len(), 2);
    }

    /// A load the server cannot do (a missing or unreadable file) is reported
    /// once — never a request loop, one log line, one entry for the card.
    #[tokio::test]
    async fn a_load_failure_for_a_listed_model_is_reported_once_not_looped() {
        let fake = FakeRouter::default();
        *fake.fail_load_for.lock().unwrap() = vec!["qwen3.5-9b".to_string()];
        let base = spawn_router(fake.clone()).await;
        let api = api_for(&base);
        keep(&api, &["qwen3.5:9b"]);
        let t0 = now_ms();
        fake.set(&[("qwen3.5-9b", "unloaded", 0, false)]);
        for step in [0, 30_000, MIN, 5 * MIN, 30 * MIN, 4 * 60 * MIN] {
            tick(&api, t0 + step).await;
        }
        assert_eq!(loads(&fake).len(), 1, "asked once");
        assert!(fake.unloads.lock().unwrap().is_empty());
        let app = router().with_state(api.clone());
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let status: serde_json::Value = reqwest::Client::new()
            .get(format!("http://{addr}/ollama/models"))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(
            status["recent_load_failures"].as_array().map(Vec::len),
            Some(1),
            "{status}"
        );
        assert_eq!(status["recent_load_failures"][0]["model"], "qwen3.5-9b");
    }

    /// The router's own failed-start record (`status.failed`) is read from the listing.
    #[test]
    fn the_failed_starts_parse() {
        let body = serde_json::json!({ "data": [
            { "id": "a", "status": { "value": "unloaded", "failed": true, "exit_code": 1 } },
            { "id": "b", "status": { "value": "loaded" } },
            { "id": "c", "status": "unloaded" }
        ] });
        assert_eq!(parse_failed_models(&body), Some(vec!["a".to_string()]));
        assert_eq!(
            parse_failed_models(&serde_json::json!({ "data": [] })),
            Some(vec![])
        );
        assert_eq!(parse_failed_models(&serde_json::json!({})), None);
    }

    /// Services sees the list, the "never" setting and who holds what.
    #[tokio::test]
    async fn the_status_route_reports_the_list_and_the_never_setting() {
        let fake = FakeRouter::default();
        let base = spawn_router(fake.clone()).await;
        let api = api_for(&base);
        keep(&api, &[QWEN_ID]);
        api.db
            .0
            .app_state_set(lt::IDLE_APP_STATE_KEY, "never")
            .unwrap();
        fake.set(&[(QWEN, "loaded", 2, false)]);
        let app = router().with_state(api.clone());
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let status: serde_json::Value = reqwest::Client::new()
            .get(format!("http://{addr}/ollama/models"))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(
            status["keep_loaded"],
            serde_json::json!(["qwen3-embedding-0.6b"])
        );
        assert_eq!(status["models"][0]["holder"], "keep_loaded");
        assert!(status["models"][0]["unload_at"].is_null());
        assert_eq!(status["idle"], "never");
        assert!(status["idle_secs"].is_null());
        assert_eq!(status["poll_secs"], MAX_POLL_SECS);
    }

    /// The hub and the launcher share the two Preferences keys and read the
    /// same model table (the constant, not a copy of it, is what the hub uses).
    #[test]
    fn the_keys_and_the_table_are_the_shared_ones() {
        use vct_launcher_core::services::local_models_keep_loaded as keep;
        assert_eq!(keep::APP_STATE_KEY, KEEP_KEY);
        assert_eq!(keep::registry_model(QWEN_ID).unwrap().served_as, QWEN);
        let api = api_for("http://127.0.0.1:9");
        keep(&api, &[QWEN_ID]);
        assert_eq!(
            keep::from_db(&api.db.0).served_names(),
            vec![QWEN.to_string()]
        );
        assert_eq!(keep::resolve(None).served_names(), Vec::<String>::new());
    }
}
