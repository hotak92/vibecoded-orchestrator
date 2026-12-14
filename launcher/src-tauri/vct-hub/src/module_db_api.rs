// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! Module-owned DB access endpoints (v0.2.31).
//!
//! Routes (all under `/api/v1`):
//!
//! ```text
//! GET    /modules/{module_id}/db/projects/{project_id}/rows/{table}/{key}
//!        ?fields=col1,col2
//! POST   /modules/{module_id}/db/projects/{project_id}/rows/{table}
//!        body: {"key": "...", "fields": {"col": "value", ...}}
//! PATCH  /modules/{module_id}/db/projects/{project_id}/rows/{table}/{key}
//!        body: {"fields": {"col": "new_value", ...}}
//! DELETE /modules/{module_id}/db/projects/{project_id}/rows/{table}/{key}
//! GET    /modules/{module_id}/db/projects/{project_id}/rows/{table}
//!        ?fields=col1,col2 &limit=N
//!
//! POST   /modules/{module_id}/token/refresh
//!        body: empty; auth: current near-expiry token; response:
//!        {"token": "<new-secret>", "expires_at": <unix-ms>}
//! ```
//!
//! ### Authorization
//!
//! Every route requires `Authorization: Bearer <module-access-token>`,
//! issued by the launcher (`commands::module_db::get_or_issue_module_token`)
//! and stored in `module_access_tokens` (launcher.db, migration 019).
//! The token is scoped to a specific (module_id, project_id) pair —
//! routes whose URL paths name a different module / project than the
//! token's claimed scope return 401 / 403.
//!
//! ### Namespace enforcement
//!
//! The `{table}` path segment MUST start with the module's declared
//! namespace prefix (looked up from `module_db_migrations.namespace`).
//! Anything else — including pre-existing launcher-owned tables —
//! returns 403. Defense-in-depth against an authenticated module
//! trying to read / mutate launcher state directly through this
//! surface.
//!
//! ### Soft-fail
//!
//! Errors return structured JSON envelopes matching the rest of the
//! hub's API surface (`{"error":{"code":"...","message":"..."}}`).
//! SQL injection is prevented by parameterized queries; column-name
//! identifiers (which can't be bound) are validated against the
//! pattern `[a-z_][a-z0-9_]*` before interpolation.

use std::collections::HashMap;
use std::sync::Arc;

use axum::{
    body::Body,
    extract::{Path, Query, Request, State},
    http::StatusCode,
    middleware::Next,
    response::{IntoResponse, Response},
    routing::{get, post},
    Json, Router,
};
use chrono::Utc;
use rusqlite::{params, types::Value as SqlValue};
use serde::{Deserialize, Serialize};

use vct_launcher_core::db::Db;
use vct_launcher_core::services::boot_token;

use super::modules_api::LauncherDbHandle;

/// Default refresh-token TTL: 1 hour, matching the launcher's
/// `get_or_issue_module_token` initial-issue TTL. v0.2.32 swaps both
/// surfaces to JWT-signed claims; the row-replace mechanism stays.
const REFRESH_TTL_MS: i64 = 60 * 60 * 1000;

pub fn router() -> Router<LauncherDbHandle> {
    Router::new()
        // CRUD on a single keyed row.
        .route(
            "/modules/{module_id}/db/projects/{project_id}/rows/{table}/{key}",
            get(get_row).patch(patch_row).delete(delete_row),
        )
        // POST creates / upserts; LIST scans the table (paginated).
        .route(
            "/modules/{module_id}/db/projects/{project_id}/rows/{table}",
            post(insert_row).get(list_rows),
        )
        // Token refresh.
        .route("/modules/{module_id}/token/refresh", post(refresh_token))
        // v0.2.60: module-scoped RL events read (training container reads
        // its own corpus from launcher.db with its module token).
        .route(
            "/modules/{module_id}/projects/{project_id}/rl/events",
            get(list_module_rl_events),
        )
        // v0.2.61 (RL config-readback): module-scoped per-project config read.
        // A module reads its OWN per-project module_settings (the RL container
        // reads its 3 toggle flags here) with the identity token — it must NOT
        // use the launcher-public /projects/{id}/config (hub.token-gated, which
        // the container doesn't hold) AND must NOT see the full ProjectConfig
        // (cross-project access lists / service URLs). This returns ONLY the
        // module's own module_settings map — least-privilege.
        .route(
            "/modules/{module_id}/projects/{project_id}/config",
            get(list_module_project_config),
        )
        // All crud, token, rl/events, and config routes get the bearer-scope check.
        .layer(axum::middleware::from_fn(require_module_scope))
}

// ─── Error envelope ─────────────────────────────────────────────────────

fn err(status: StatusCode, code: &str, message: impl Into<String>) -> Response {
    (
        status,
        Json(serde_json::json!({
            "error": { "code": code, "message": message.into() }
        })),
    )
        .into_response()
}

// ─── Bearer-scope middleware ────────────────────────────────────────────

/// Stash the resolved module scope into request extensions so the route
/// handlers can pull it without re-parsing the Authorization header.
///
/// `project_id` is populated for diagnostic logging in future versions
/// (the v0.2.31 routes already have the project_id in their URL path,
/// so handlers don't need to consult the extension). `#[allow(dead_code)]`
/// while consumers are still being wired.
#[derive(Clone, Debug)]
struct ModuleScope {
    module_id: String,
    // v0.2.60: now read by `list_module_rl_events` to PIN the events query
    // to the token's granted project (never a client-supplied pid).
    project_id: String,
}

/// Per-(module, project) bearer-token validator. Pulls the token from
/// `Authorization: Bearer <secret>`, the URL's (module_id, project_id),
/// and authorizes via EITHER of two coexisting credential paths:
///
///   1. **DB path** (`module_access_tokens`, since v0.2.31): a
///      per-(module, project) secret issued by the launcher. Mismatched
///      module_id → 401; mismatched project_id → 403; expired → 401.
///
///   2. **Ephemeral identity path** (Option H, v0.2.61): a per-MODULE
///      token minted at container spawn by `module_identity` and held in
///      the hub's in-memory set. `resolve_module(&bearer)` returns the
///      owning module_id. This proves IDENTITY ("I am module X"); the
///      SCOPE is the URL's `{project_id}` (D-B auto-grant: a module reads
///      ANY of its own per-project data — accept the URL project_id).
///      No DB row, no per-project secret, no expiry: validity == set
///      membership (the supervisor re-mints at every (re)spawn).
///
/// The two paths are tried independently: a bearer matching EITHER
/// authorizes; matching NEITHER → 401. On the ephemeral path a
/// module-mismatch (token owns X, URL says Y) → 401. We try the DB path
/// first to preserve every existing CRUD/refresh behavior unchanged,
/// then fall back to the ephemeral path.
///
/// The hub-wide `require_auth` in `auth.rs` exempts these routes (it
/// accepts hub.token, which containers deliberately don't have — a
/// different trust boundary) and hands the bearer down to us. We are the
/// authoritative gate for module-token-bearing requests.
async fn require_module_scope(req: Request<Body>, next: Next) -> Response {
    // Pull the bearer.
    let bearer = req
        .headers()
        .get(axum::http::header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
        .and_then(|s| s.strip_prefix("Bearer ").map(|t| t.trim().to_string()));

    let bearer = match bearer {
        Some(b) if !b.is_empty() => b,
        _ => {
            return err(
                StatusCode::UNAUTHORIZED,
                "missing_bearer",
                "missing or empty Authorization: Bearer <token>",
            )
        }
    };

    // Parse the URL path: extract module_id + (optional) project_id.
    // The token-refresh route doesn't include project_id in the URL;
    // for that route we accept any scope owned by the bearer.
    let path = req.uri().path().to_string();
    let (module_id_from_url, project_id_from_url) = match parse_module_path(&path) {
        Some(t) => t,
        None => {
            return err(
                StatusCode::BAD_REQUEST,
                "bad_path",
                "could not parse module / project from URL",
            )
        }
    };

    // v0.2.61 (Option H B3 + CONFIRM-3): the ephemeral identity path is
    // authorized for a NARROW set of same-module-same-pid capabilities:
    //   * GET on the rl/events read route (read its own training corpus), AND
    //   * the module's OWN db/rows routes (write/read its own `{namespace}_*`
    //     status rows — the real RL container upserts rl_state /
    //     rl_weights_state / rl_global_weights_state here). NOT arbitrary /db/
    //     CRUD on another module: the `owner == module_id_from_url` check above
    //     + the downstream `validate_table_name` namespace gate confine it to
    //     this module's tables, and the URL pid bounds the project.
    // Capture the route-kind now so the ephemeral arm below can enforce it.
    let method = req.method().clone();
    let is_rl_events_read = method == axum::http::Method::GET && is_rl_events_read_path(&path);
    let is_own_db_rows = is_db_rows_path(&path);
    // v0.2.61 (RL config-readback): GET on the module's own per-project config
    // route — returns only the module's own module_settings map (least
    // privilege), so the RL container can read its toggle flags with the
    // identity token without the hub.token-gated /projects/{id}/config.
    let is_module_config_read = method == axum::http::Method::GET && is_module_config_path(&path);
    let ephemeral_allowed = is_rl_events_read || is_own_db_rows || is_module_config_read;

    // Look up the token row.
    let launcher_db = match req.extensions().get::<LauncherDbHandle>().cloned() {
        Some(h) => h,
        None => {
            tracing::error!("[module_db_api] LauncherDbHandle missing from request extensions");
            return err(
                StatusCode::INTERNAL_SERVER_ERROR,
                "no_db_state",
                "launcher db handle missing",
            );
        }
    };

    // ── Credential path 1: DB-backed per-(module, project) token ──────
    let scope: ModuleScope = match lookup_token(&launcher_db.0, &bearer) {
        Ok(Some(row)) => {
            // Module scope check.
            if row.module_id != module_id_from_url {
                return err(
                    StatusCode::UNAUTHORIZED,
                    "module_mismatch",
                    "token does not authorize this module",
                );
            }
            // Project scope check (when URL carries project_id).
            if let Some(pid) = project_id_from_url.as_ref() {
                if &row.project_id != pid {
                    return err(
                        StatusCode::FORBIDDEN,
                        "project_out_of_scope",
                        "token does not authorize this project",
                    );
                }
            }
            // Expiry check.
            let now = Utc::now().timestamp_millis();
            if row.expires_at_ms <= now {
                return err(
                    StatusCode::UNAUTHORIZED,
                    "token_expired",
                    "token has expired; refresh via POST /modules/{module_id}/token/refresh",
                );
            }
            ModuleScope {
                module_id: row.module_id.clone(),
                project_id: row.project_id.clone(),
            }
        }
        Ok(None) => {
            // ── Credential path 2: ephemeral module-identity token ────
            // The DB had no matching row; this bearer may instead be the
            // per-MODULE identity token minted at container spawn.
            match crate::module_identity::resolve_module(&bearer) {
                Some(owner) => {
                    // The token proves "I am module <owner>". It must
                    // match the module named in the URL.
                    if owner != module_id_from_url {
                        return err(
                            StatusCode::UNAUTHORIZED,
                            "module_mismatch",
                            "token does not authorize this module",
                        );
                    }
                    // v0.2.61 (Option H B3 + CONFIRM-3): LEAST PRIVILEGE. The
                    // ephemeral identity token (a 3rd-party GLOBAL container's
                    // credential) authorizes a NARROW set, all scoped to THIS
                    // module + the URL pid:
                    //   * GET rl/events (read its own training corpus), and
                    //   * its OWN db/rows routes (read/write its own
                    //     `{namespace}_*` rows — the RL container upserts
                    //     rl_state / rl_weights_state / rl_global_weights_state
                    //     here; without this they'd 401 and the dashboard would
                    //     show "no model" permanently).
                    // It must NOT reach any OTHER route (e.g. token/refresh) and
                    // — via the `owner == module_id_from_url` check above +
                    // `validate_table_name`'s namespace-prefix gate downstream —
                    // cannot touch another module's tables or escape the URL
                    // pid. A per-(module,project) DB token (path 1) remains the
                    // path for anything outside this same-module-same-pid set.
                    if !ephemeral_allowed {
                        return err(
                            StatusCode::FORBIDDEN,
                            "ephemeral_scope",
                            "module-identity token authorizes only GET \
                             /modules/{id}/projects/{pid}/rl/events and this \
                             module's own /db/projects/{pid}/rows/* routes",
                        );
                    }
                    // SCOPE: the project named in the URL. The
                    // token-refresh route carries no project_id; the
                    // identity path doesn't serve token refresh (there's
                    // no DB row to rotate), so a None here means the
                    // refresh handler will fail its own scope check.
                    // D-B: auto-grant open; per-project gate is a future
                    // tightening (a module reads any of its own
                    // per-project data with one identity token).
                    let project_id = project_id_from_url.clone().unwrap_or_default();
                    ModuleScope {
                        module_id: owner,
                        project_id,
                    }
                }
                None => {
                    return err(
                        StatusCode::UNAUTHORIZED,
                        "invalid_token",
                        "bearer token not recognized",
                    );
                }
            }
        }
        Err(e) => {
            tracing::error!(error = %e, "[module_db_api] token lookup error");
            return err(
                StatusCode::INTERNAL_SERVER_ERROR,
                "db_error",
                "token lookup failed",
            );
        }
    };

    // Stash the verified scope for the route handler.
    let mut req = req;
    req.extensions_mut().insert(scope);
    // Stash the raw bearer so token-refresh can find the current row
    // to replace (DB path only; the ephemeral path has no DB row).
    req.extensions_mut().insert(BearerToken(bearer));

    next.run(req).await
}

/// Helper: parse `/api/v1/modules/{module_id}/db/projects/{project_id}/...`
/// or `/api/v1/modules/{module_id}/token/refresh`. Returns
/// `(module_id, Some(project_id))` for the db routes and
/// `(module_id, None)` for token-refresh.
fn parse_module_path(path: &str) -> Option<(String, Option<String>)> {
    // Strip leading "/api/v1/" if present (axum normalises this away
    // before the middleware sees it usually, but we're defensive).
    let p = path.trim_start_matches("/api/v1").trim_start_matches('/');
    let parts: Vec<&str> = p.split('/').collect();
    // "modules", "{module_id}", "db", "projects", "{project_id}", ...
    // OR "modules", "{module_id}", "token", "refresh"
    // OR "modules", "{module_id}", "projects", "{project_id}", "rl", "events"
    //    (v0.2.60: module-scoped RL events read — the RL training container
    //    reads its own corpus from launcher.db with its module token,
    //    scoped to the granted project. Same (module_id, project_id) gate as
    //    the /db/projects routes; no host hub.token in the container.)
    if parts.len() >= 2 && parts[0] == "modules" {
        let module_id = parts[1].to_string();
        if parts.len() >= 5 && parts[2] == "db" && parts[3] == "projects" {
            return Some((module_id, Some(parts[4].to_string())));
        }
        if parts.len() >= 6 && parts[2] == "projects" && parts[4] == "rl" && parts[5] == "events" {
            return Some((module_id, Some(parts[3].to_string())));
        }
        // v0.2.61 (RL config-readback): module-scoped per-project config read
        // — "modules", "{module_id}", "projects", "{project_id}", "config".
        // Same (module_id, project_id) scope gate as the rl/events route.
        if parts.len() >= 5 && parts[2] == "projects" && parts[4] == "config" {
            return Some((module_id, Some(parts[3].to_string())));
        }
        if parts.len() >= 4 && parts[2] == "token" && parts[3] == "refresh" {
            return Some((module_id, None));
        }
    }
    None
}

/// True iff `path` is EXACTLY the module-scoped RL-events read route
/// (`/modules/{id}/projects/{pid}/rl/events`), with no extra trailing
/// segments. (v0.2.61, Option H B3.) Exact-shape match (not a prefix) so a
/// future `/rl/events/<x>` sub-route can't silently inherit the grant.
fn is_rl_events_read_path(path: &str) -> bool {
    let p = path.trim_start_matches("/api/v1").trim_start_matches('/');
    let parts: Vec<&str> = p.split('/').filter(|s| !s.is_empty()).collect();
    parts.len() == 6
        && parts[0] == "modules"
        && parts[2] == "projects"
        && parts[4] == "rl"
        && parts[5] == "events"
}

/// True iff `path` is a module-scoped DB-rows route
/// (`/modules/{id}/db/projects/{pid}/rows/{table}` or `.../rows/{table}/{key}`).
/// (v0.2.61, Option H — CONFIRM-3 widening.)
///
/// The ephemeral identity token is authorized for these routes ON ITS OWN
/// MODULE'S rows for the URL pid it presents (see `require_module_scope`): the
/// real RL container writes its own `rl_state` / `rl_weights_state` /
/// `rl_global_weights_state` status rows here with the identity token. This is
/// still least-privilege — the module writing its OWN `{namespace}_*` rows for
/// the project it's acting on. The earlier same-module check
/// (`owner == module_id_from_url`) + the downstream `validate_table_name`
/// namespace-prefix gate prevent it from touching ANOTHER module's tables;
/// the URL pid bounds the project. Exact 6/7-segment shapes only.
fn is_db_rows_path(path: &str) -> bool {
    let p = path.trim_start_matches("/api/v1").trim_start_matches('/');
    let parts: Vec<&str> = p.split('/').filter(|s| !s.is_empty()).collect();
    // [modules, {id}, db, projects, {pid}, rows, {table}]            = 7
    // [modules, {id}, db, projects, {pid}, rows, {table}, {key}]     = 8
    (parts.len() == 7 || parts.len() == 8)
        && parts[0] == "modules"
        && parts[2] == "db"
        && parts[3] == "projects"
        && parts[5] == "rows"
}

/// True iff `path` is EXACTLY the module-scoped per-project config route
/// (`/modules/{id}/projects/{pid}/config`). (v0.2.61 RL config-readback.)
/// The ephemeral identity token is authorized for GET here — it returns ONLY
/// the module's own module_settings map (least-privilege; NOT the full
/// hub.token-gated ProjectConfig). Exact 5-segment shape only.
fn is_module_config_path(path: &str) -> bool {
    let p = path.trim_start_matches("/api/v1").trim_start_matches('/');
    let parts: Vec<&str> = p.split('/').filter(|s| !s.is_empty()).collect();
    parts.len() == 5 && parts[0] == "modules" && parts[2] == "projects" && parts[4] == "config"
}

#[derive(Clone, Debug)]
struct BearerToken(String);

#[derive(Debug)]
struct TokenRow {
    module_id: String,
    project_id: String,
    expires_at_ms: i64,
}

fn lookup_token(db: &Arc<Db>, bearer: &str) -> Result<Option<TokenRow>, String> {
    let guard = db.lock();
    let row = guard
        .query_row(
            "SELECT module_id, project_id, expires_at \
             FROM module_access_tokens \
             WHERE token_secret = ?1",
            params![bearer],
            |row| {
                Ok(TokenRow {
                    module_id: row.get(0)?,
                    project_id: row.get(1)?,
                    expires_at_ms: row.get(2)?,
                })
            },
        )
        .ok();
    Ok(row)
}

// ─── Namespace + table validation ───────────────────────────────────────

/// Look up the module's declared namespace prefix from
/// `module_db_migrations` (denormalised column written by the apply
/// mechanism). Returns the namespace string (e.g. "rl") or None when
/// the module hasn't applied any migrations yet — in which case all
/// table writes are refused.
fn module_namespace(db: &Db, module_id: &str) -> Result<Option<String>, String> {
    let guard = db.lock();
    let ns = guard
        .query_row(
            "SELECT namespace FROM module_db_migrations \
             WHERE module_id = ?1 LIMIT 1",
            params![module_id],
            |row| row.get::<_, String>(0),
        )
        .ok();
    Ok(ns)
}

/// Validate a table name supplied via URL path. Two checks:
/// (1) ASCII identifier shape (`[a-z_][a-z0-9_]*`) — prevents SQL
///     injection via dotted / quoted / backtick names.
/// (2) Prefix matches the module's declared namespace + `_`.
fn validate_table_name(table: &str, namespace: &str) -> Result<(), String> {
    if table.is_empty() {
        return Err("table name empty".into());
    }
    let bytes = table.as_bytes();
    let first_ok = bytes
        .first()
        .map(|c| c.is_ascii_lowercase() || *c == b'_')
        .unwrap_or(false);
    if !first_ok {
        return Err(format!(
            "table name '{}' must match [a-z_][a-z0-9_]*",
            table
        ));
    }
    let rest_ok = bytes
        .iter()
        .skip(1)
        .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'_');
    if !rest_ok {
        return Err(format!(
            "table name '{}' must match [a-z_][a-z0-9_]*",
            table
        ));
    }

    let prefix = format!("{}_", namespace);
    if !table.starts_with(&prefix) {
        return Err(format!(
            "table '{}' is outside module's namespace '{}'",
            table, prefix
        ));
    }
    Ok(())
}

/// Validate a column-name identifier (used by `?fields=` projection and
/// POST/PATCH field keys). SQL-identifier shape, no quotes / dots / spaces.
fn validate_column_name(col: &str) -> Result<(), String> {
    if col.is_empty() {
        return Err("column name empty".into());
    }
    let bytes = col.as_bytes();
    let first_ok = bytes
        .first()
        .map(|c| c.is_ascii_lowercase() || *c == b'_')
        .unwrap_or(false);
    if !first_ok {
        return Err(format!("column name '{}' must match [a-z_][a-z0-9_]*", col));
    }
    let rest_ok = bytes
        .iter()
        .skip(1)
        .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'_');
    if !rest_ok {
        return Err(format!("column name '{}' must match [a-z_][a-z0-9_]*", col));
    }
    Ok(())
}

/// Parse `?fields=col1,col2` into a validated list of column names.
fn parse_fields_param(q: &HashMap<String, String>) -> Result<Option<Vec<String>>, String> {
    match q.get("fields") {
        None => Ok(None),
        Some(v) if v.trim().is_empty() => Ok(None),
        Some(v) => {
            let cols: Vec<&str> = v
                .split(',')
                .map(|s| s.trim())
                .filter(|s| !s.is_empty())
                .collect();
            for c in &cols {
                validate_column_name(c)?;
            }
            Ok(Some(cols.into_iter().map(|s| s.to_string()).collect()))
        }
    }
}

fn parse_limit_param(q: &HashMap<String, String>) -> Result<usize, String> {
    match q.get("limit") {
        None => Ok(100),
        Some(v) => v
            .parse::<usize>()
            .map_err(|_| format!("invalid limit: {}", v))
            .map(|n| n.clamp(1, 1000)),
    }
}

// ─── Row coercion helpers ───────────────────────────────────────────────

/// SQLite row → JSON object, projecting the column list `cols` (or all
/// declared columns when `cols == None`).
fn sql_row_to_json(
    row: &rusqlite::Row<'_>,
    column_names: &[String],
) -> rusqlite::Result<serde_json::Value> {
    let mut obj = serde_json::Map::new();
    for (i, name) in column_names.iter().enumerate() {
        let v: SqlValue = row.get(i)?;
        obj.insert(name.clone(), sql_value_to_json(v));
    }
    Ok(serde_json::Value::Object(obj))
}

fn sql_value_to_json(v: SqlValue) -> serde_json::Value {
    match v {
        SqlValue::Null => serde_json::Value::Null,
        SqlValue::Integer(i) => serde_json::Value::from(i),
        SqlValue::Real(f) => serde_json::json!(f),
        SqlValue::Text(s) => serde_json::Value::String(s),
        SqlValue::Blob(b) => serde_json::Value::String(hex::encode(b)),
    }
}

fn json_value_to_sql(v: &serde_json::Value) -> rusqlite::types::Value {
    use serde_json::Value as J;
    match v {
        J::Null => SqlValue::Null,
        J::Bool(b) => SqlValue::Integer(if *b { 1 } else { 0 }),
        J::Number(n) => {
            if let Some(i) = n.as_i64() {
                SqlValue::Integer(i)
            } else if let Some(f) = n.as_f64() {
                SqlValue::Real(f)
            } else {
                SqlValue::Text(n.to_string())
            }
        }
        J::String(s) => SqlValue::Text(s.clone()),
        // Arrays / objects: serialize back to a JSON string. The
        // module's schema is expected to declare these as TEXT.
        other => SqlValue::Text(other.to_string()),
    }
}

// ─── Handlers ───────────────────────────────────────────────────────────

#[derive(Deserialize)]
struct InsertReq {
    /// Primary-key value (string for simplicity at v0.2.31).
    key: String,
    /// Column → value map. Must include the table's PK column.
    fields: HashMap<String, serde_json::Value>,
}

#[derive(Deserialize)]
struct PatchReq {
    /// Column → new-value map.
    fields: HashMap<String, serde_json::Value>,
}

/// `GET .../rows/{table}/{key}` — fetch a single keyed row.
///
/// The "key" segment matches a column declared by SQL convention as
/// PRIMARY KEY. v0.2.31 simplification: we look up the PK column name
/// from `sqlite_master` (PRAGMA table_info) and match against the
/// supplied key. v0.2.32+ may add support for composite PKs by
/// extending the URL surface.
async fn get_row(
    State(h): State<LauncherDbHandle>,
    Path((module_id, project_id, table, key)): Path<(String, String, String, String)>,
    Query(q): Query<HashMap<String, String>>,
) -> Response {
    let ns = match module_namespace(&h.0, &module_id) {
        Ok(Some(ns)) => ns,
        Ok(None) => {
            return err(
                StatusCode::NOT_FOUND,
                "no_migrations_applied",
                "module has no migrations applied",
            )
        }
        Err(e) => return err(StatusCode::INTERNAL_SERVER_ERROR, "db_error", e),
    };
    if let Err(e) = validate_table_name(&table, &ns) {
        return err(StatusCode::FORBIDDEN, "namespace_violation", e);
    }

    let cols = match parse_fields_param(&q) {
        Ok(c) => c,
        Err(e) => return err(StatusCode::BAD_REQUEST, "bad_fields", e),
    };

    let pk = match resolve_pk_column(&h.0, &table) {
        Ok(Some(c)) => c,
        Ok(None) => {
            return err(
                StatusCode::NOT_FOUND,
                "table_not_found",
                format!("table '{}' has no PK or doesn't exist", table),
            )
        }
        Err(e) => return err(StatusCode::INTERNAL_SERVER_ERROR, "db_error", e),
    };

    let column_list = match cols.as_deref() {
        Some(c) => c.join(", "),
        None => "*".into(),
    };
    let sql = format!(
        "SELECT {} FROM {} WHERE {} = ?1 AND project_id = ?2",
        column_list, table, pk
    );

    // Resolve column names BEFORE taking the main lock — `resolve_all_columns`
    // itself acquires the same mutex, so doing it while holding it would
    // deadlock.
    let column_names: Vec<String> = match &cols {
        Some(c) => c.clone(),
        None => match resolve_all_columns(&h.0, &table) {
            Ok(c) => c,
            Err(e) => return err(StatusCode::INTERNAL_SERVER_ERROR, "db_error", e),
        },
    };

    let guard = h.0.lock();
    let mut stmt = match guard.prepare(&sql) {
        Ok(s) => s,
        Err(e) => return err(StatusCode::BAD_REQUEST, "sql_prepare_failed", e.to_string()),
    };

    let mut rows = match stmt.query(params![&key, &project_id]) {
        Ok(r) => r,
        Err(e) => {
            return err(
                StatusCode::INTERNAL_SERVER_ERROR,
                "query_failed",
                e.to_string(),
            )
        }
    };
    match rows.next() {
        Ok(Some(r)) => {
            let json = match sql_row_to_json(r, &column_names) {
                Ok(j) => j,
                Err(e) => {
                    return err(
                        StatusCode::INTERNAL_SERVER_ERROR,
                        "row_decode_failed",
                        e.to_string(),
                    )
                }
            };
            Json(json).into_response()
        }
        Ok(None) => err(
            StatusCode::NOT_FOUND,
            "row_not_found",
            format!("no row with key '{}'", key),
        ),
        Err(e) => err(
            StatusCode::INTERNAL_SERVER_ERROR,
            "query_failed",
            e.to_string(),
        ),
    }
}

/// `GET .../rows/{table}` — list rows, optionally projected + limited.
async fn list_rows(
    State(h): State<LauncherDbHandle>,
    Path((module_id, project_id, table)): Path<(String, String, String)>,
    Query(q): Query<HashMap<String, String>>,
) -> Response {
    let ns = match module_namespace(&h.0, &module_id) {
        Ok(Some(ns)) => ns,
        Ok(None) => {
            return err(
                StatusCode::NOT_FOUND,
                "no_migrations_applied",
                "module has no migrations applied",
            )
        }
        Err(e) => return err(StatusCode::INTERNAL_SERVER_ERROR, "db_error", e),
    };
    if let Err(e) = validate_table_name(&table, &ns) {
        return err(StatusCode::FORBIDDEN, "namespace_violation", e);
    }

    let cols = match parse_fields_param(&q) {
        Ok(c) => c,
        Err(e) => return err(StatusCode::BAD_REQUEST, "bad_fields", e),
    };
    let limit = match parse_limit_param(&q) {
        Ok(n) => n,
        Err(e) => return err(StatusCode::BAD_REQUEST, "bad_limit", e),
    };

    let column_list = match cols.as_deref() {
        Some(c) => c.join(", "),
        None => "*".into(),
    };
    let sql = format!(
        "SELECT {} FROM {} WHERE project_id = ?1 LIMIT ?2",
        column_list, table
    );

    // Resolve column names BEFORE taking the main lock (deadlock guard).
    let column_names: Vec<String> = match &cols {
        Some(c) => c.clone(),
        None => match resolve_all_columns(&h.0, &table) {
            Ok(c) => c,
            Err(e) => return err(StatusCode::INTERNAL_SERVER_ERROR, "db_error", e),
        },
    };

    let guard = h.0.lock();
    let mut stmt = match guard.prepare(&sql) {
        Ok(s) => s,
        Err(e) => return err(StatusCode::BAD_REQUEST, "sql_prepare_failed", e.to_string()),
    };
    let mut rows = match stmt.query(params![&project_id, limit as i64]) {
        Ok(r) => r,
        Err(e) => {
            return err(
                StatusCode::INTERNAL_SERVER_ERROR,
                "query_failed",
                e.to_string(),
            )
        }
    };
    let mut out = Vec::new();
    loop {
        match rows.next() {
            Ok(Some(r)) => match sql_row_to_json(r, &column_names) {
                Ok(j) => out.push(j),
                Err(e) => {
                    return err(
                        StatusCode::INTERNAL_SERVER_ERROR,
                        "row_decode_failed",
                        e.to_string(),
                    )
                }
            },
            Ok(None) => break,
            Err(e) => {
                return err(
                    StatusCode::INTERNAL_SERVER_ERROR,
                    "query_failed",
                    e.to_string(),
                )
            }
        }
    }

    Json(serde_json::json!({ "rows": out, "count": out.len() })).into_response()
}

/// `POST .../rows/{table}` — insert (upsert on PK conflict).
async fn insert_row(
    State(h): State<LauncherDbHandle>,
    Path((module_id, project_id, table)): Path<(String, String, String)>,
    Json(body): Json<InsertReq>,
) -> Response {
    let ns = match module_namespace(&h.0, &module_id) {
        Ok(Some(ns)) => ns,
        Ok(None) => {
            return err(
                StatusCode::NOT_FOUND,
                "no_migrations_applied",
                "module has no migrations applied",
            )
        }
        Err(e) => return err(StatusCode::INTERNAL_SERVER_ERROR, "db_error", e),
    };
    if let Err(e) = validate_table_name(&table, &ns) {
        return err(StatusCode::FORBIDDEN, "namespace_violation", e);
    }

    let pk = match resolve_pk_column(&h.0, &table) {
        Ok(Some(c)) => c,
        Ok(None) => {
            return err(
                StatusCode::NOT_FOUND,
                "table_not_found",
                format!("table '{}' has no PK", table),
            )
        }
        Err(e) => return err(StatusCode::INTERNAL_SERVER_ERROR, "db_error", e),
    };

    // Validate every field name.
    let mut fields: HashMap<String, serde_json::Value> = body.fields;
    for (col, _) in &fields {
        if let Err(e) = validate_column_name(col) {
            return err(StatusCode::BAD_REQUEST, "bad_column", e);
        }
    }
    // Force the PK + project_id fields in case the caller omitted them
    // (project_id is auto-injected from URL scope; PK from `key`).
    fields.insert(pk.clone(), serde_json::Value::String(body.key.clone()));
    fields.insert(
        "project_id".to_string(),
        serde_json::Value::String(project_id.clone()),
    );

    let cols: Vec<String> = fields.keys().cloned().collect();
    let placeholders: Vec<String> = (1..=cols.len()).map(|i| format!("?{}", i)).collect();
    let sql = format!(
        "INSERT OR REPLACE INTO {} ({}) VALUES ({})",
        table,
        cols.join(", "),
        placeholders.join(", "),
    );

    let values: Vec<SqlValue> = cols
        .iter()
        .map(|c| json_value_to_sql(fields.get(c).unwrap_or(&serde_json::Value::Null)))
        .collect();

    let guard = h.0.lock();
    let value_refs: Vec<&dyn rusqlite::ToSql> =
        values.iter().map(|v| v as &dyn rusqlite::ToSql).collect();
    match guard.execute(&sql, rusqlite::params_from_iter(value_refs.iter().copied())) {
        Ok(n) => Json(serde_json::json!({ "ok": true, "rows_affected": n })).into_response(),
        Err(e) => err(StatusCode::BAD_REQUEST, "insert_failed", e.to_string()),
    }
}

/// `PATCH .../rows/{table}/{key}` — update specified fields on a row.
async fn patch_row(
    State(h): State<LauncherDbHandle>,
    Path((module_id, project_id, table, key)): Path<(String, String, String, String)>,
    Json(body): Json<PatchReq>,
) -> Response {
    let ns = match module_namespace(&h.0, &module_id) {
        Ok(Some(ns)) => ns,
        Ok(None) => {
            return err(
                StatusCode::NOT_FOUND,
                "no_migrations_applied",
                "module has no migrations applied",
            )
        }
        Err(e) => return err(StatusCode::INTERNAL_SERVER_ERROR, "db_error", e),
    };
    if let Err(e) = validate_table_name(&table, &ns) {
        return err(StatusCode::FORBIDDEN, "namespace_violation", e);
    }

    if body.fields.is_empty() {
        return err(
            StatusCode::BAD_REQUEST,
            "no_fields",
            "PATCH requires at least one field",
        );
    }
    for (col, _) in &body.fields {
        if let Err(e) = validate_column_name(col) {
            return err(StatusCode::BAD_REQUEST, "bad_column", e);
        }
    }

    let pk = match resolve_pk_column(&h.0, &table) {
        Ok(Some(c)) => c,
        Ok(None) => {
            return err(
                StatusCode::NOT_FOUND,
                "table_not_found",
                format!("table '{}' has no PK", table),
            )
        }
        Err(e) => return err(StatusCode::INTERNAL_SERVER_ERROR, "db_error", e),
    };

    let cols: Vec<&String> = body.fields.keys().collect();
    let set_clause: Vec<String> = cols
        .iter()
        .enumerate()
        .map(|(i, c)| format!("{} = ?{}", c, i + 1))
        .collect();
    let pk_idx = cols.len() + 1;
    let project_idx = cols.len() + 2;
    let sql = format!(
        "UPDATE {} SET {} WHERE {} = ?{} AND project_id = ?{}",
        table,
        set_clause.join(", "),
        pk,
        pk_idx,
        project_idx,
    );

    let mut values: Vec<SqlValue> = cols
        .iter()
        .map(|c| json_value_to_sql(body.fields.get(*c).unwrap_or(&serde_json::Value::Null)))
        .collect();
    values.push(SqlValue::Text(key.clone()));
    values.push(SqlValue::Text(project_id.clone()));

    let guard = h.0.lock();
    let value_refs: Vec<&dyn rusqlite::ToSql> =
        values.iter().map(|v| v as &dyn rusqlite::ToSql).collect();
    match guard.execute(&sql, rusqlite::params_from_iter(value_refs.iter().copied())) {
        Ok(n) if n == 0 => err(StatusCode::NOT_FOUND, "row_not_found", "no matching row"),
        Ok(n) => Json(serde_json::json!({ "ok": true, "rows_affected": n })).into_response(),
        Err(e) => err(StatusCode::BAD_REQUEST, "update_failed", e.to_string()),
    }
}

/// `DELETE .../rows/{table}/{key}`
async fn delete_row(
    State(h): State<LauncherDbHandle>,
    Path((module_id, project_id, table, key)): Path<(String, String, String, String)>,
) -> Response {
    let ns = match module_namespace(&h.0, &module_id) {
        Ok(Some(ns)) => ns,
        Ok(None) => {
            return err(
                StatusCode::NOT_FOUND,
                "no_migrations_applied",
                "module has no migrations applied",
            )
        }
        Err(e) => return err(StatusCode::INTERNAL_SERVER_ERROR, "db_error", e),
    };
    if let Err(e) = validate_table_name(&table, &ns) {
        return err(StatusCode::FORBIDDEN, "namespace_violation", e);
    }

    let pk = match resolve_pk_column(&h.0, &table) {
        Ok(Some(c)) => c,
        Ok(None) => {
            return err(
                StatusCode::NOT_FOUND,
                "table_not_found",
                format!("table '{}' has no PK", table),
            )
        }
        Err(e) => return err(StatusCode::INTERNAL_SERVER_ERROR, "db_error", e),
    };

    let sql = format!(
        "DELETE FROM {} WHERE {} = ?1 AND project_id = ?2",
        table, pk
    );
    let guard = h.0.lock();
    match guard.execute(&sql, params![&key, &project_id]) {
        Ok(n) if n == 0 => err(StatusCode::NOT_FOUND, "row_not_found", "no matching row"),
        Ok(n) => Json(serde_json::json!({ "ok": true, "rows_affected": n })).into_response(),
        Err(e) => err(StatusCode::BAD_REQUEST, "delete_failed", e.to_string()),
    }
}

// ─── Module-scoped RL events read (v0.2.60) ─────────────────────────────

/// Query params for the module-scoped RL events read. Mirrors the
/// hub.token-gated `rl_events_api::ListEventsQuery` MINUS `project_id`:
/// the project is pinned to the token's scope (see handler), never taken
/// from the client, so a module token can only ever read events for the
/// project it was granted.
#[derive(Debug, Deserialize)]
struct ModuleRlEventsQuery {
    event_type: Option<String>,
    since_ms: Option<i64>,
    until_ms: Option<i64>,
    limit: Option<u32>,
    /// MCPREAD-05 keyset cursor — see `rl_events_api::ListEventsQuery`.
    before_ts: Option<i64>,
    before_id: Option<i64>,
}

/// `GET /modules/{module_id}/projects/{project_id}/rl/events`
///
/// v0.2.60: lets the RL training container read its OWN event corpus from
/// `launcher.db` using its module-scoped token (the container has no
/// host `hub.token` — different trust boundary, see `require_module_scope`
/// doc). The `require_module_scope` middleware already validated the
/// bearer maps to a `(module_id, project_id)` row matching the URL (wrong
/// module → 401, wrong project → 403, expired → 401).
///
/// SECURITY: the `project_id` filter passed to the DB is taken from the
/// token-validated `ModuleScope` extension, NOT from the URL path or any
/// query param. The middleware 403s a URL/path mismatch, but the handler
/// must not trust a client-supplied project either — so we pin to the
/// scope. Returns the SAME `RlEventOut` shape as the dashboard route
/// (`payload_json` verbatim).
async fn list_module_rl_events(
    State(h): State<LauncherDbHandle>,
    Path((module_id, project_id)): Path<(String, String)>,
    Query(q): Query<ModuleRlEventsQuery>,
    req: Request<Body>,
) -> Response {
    let scope = match req.extensions().get::<ModuleScope>().cloned() {
        Some(s) => s,
        None => {
            return err(
                StatusCode::INTERNAL_SERVER_ERROR,
                "no_scope",
                "scope extension missing",
            )
        }
    };
    // Defense in depth: the middleware already enforced these, but re-check
    // so the handler never reads events for a project the token doesn't
    // authorize even if the route were ever mounted without the layer.
    if scope.module_id != module_id {
        return err(
            StatusCode::UNAUTHORIZED,
            "scope_mismatch",
            "token does not authorize this module",
        );
    }
    if scope.project_id != project_id {
        return err(
            StatusCode::FORBIDDEN,
            "scope_mismatch",
            "token does not authorize this project",
        );
    }

    let limit = q.limit.unwrap_or(500).min(10_000);
    // PIN to the token's project_id — never a client-supplied value.
    // RL-14 (v0.2.75): this is a TRAINING-data read (the RL container's
    // corpus fetch) — quarantined rows are unconditionally excluded; the
    // module route deliberately exposes NO include_quarantined escape hatch
    // (poisoned rows must never re-enter training silently).
    let before = match (q.before_ts, q.before_id) {
        (Some(t), Some(i)) => Some((t, i)),
        _ => None,
    };
    // MCPREAD-05: newest first, keyset-paged, and bounded in BYTES as well as
    // rows, so one page never costs the hub or the container more than
    // `RL_EVENTS_PAGE_MAX_BYTES` of payload.
    match h.0.list_rl_events_page(
        Some(scope.project_id.as_str()),
        q.event_type.as_deref(),
        q.since_ms,
        q.until_ms,
        before,
        limit,
        Some(super::rl_events_api::RL_EVENTS_PAGE_MAX_BYTES),
        false,
    ) {
        Ok(rows) => {
            let out: Vec<super::rl_events_api::RlEventOut> = rows
                .into_iter()
                .map(super::rl_events_api::RlEventOut::from)
                .collect();
            (StatusCode::OK, Json(out)).into_response()
        }
        Err(e) => err(
            StatusCode::INTERNAL_SERVER_ERROR,
            "query_failed",
            e.to_string(),
        ),
    }
}

/// `GET /modules/{module_id}/projects/{project_id}/config` — v0.2.61 RL
/// config-readback. A module reads its OWN per-project `module_settings` with
/// the ephemeral identity token (the RL container reads its 3 toggle flags —
/// rl_use_global / rl_online_training_disabled / rl_global_training_source_flag
/// — here). Returns ONLY the module's own settings map as a flat JSON object
/// (`{<setting_key>: <value>, ...}`), NOT the launcher's full ProjectConfig
/// (which carries cross-project access lists + service URLs — out of scope for a
/// 3rd-party container; least-privilege, consistent with B3/CONFIRM-3). Absent
/// flags are simply absent from the map; the container defaults them to false.
async fn list_module_project_config(
    State(h): State<LauncherDbHandle>,
    Path((module_id, project_id)): Path<(String, String)>,
    req: Request<Body>,
) -> Response {
    let scope = match req.extensions().get::<ModuleScope>().cloned() {
        Some(s) => s,
        None => {
            return err(
                StatusCode::INTERNAL_SERVER_ERROR,
                "no_scope",
                "scope extension missing",
            )
        }
    };
    // Defense in depth (middleware already enforced these).
    if scope.module_id != module_id {
        return err(
            StatusCode::UNAUTHORIZED,
            "scope_mismatch",
            "token does not authorize this module",
        );
    }
    if scope.project_id != project_id {
        return err(
            StatusCode::FORBIDDEN,
            "scope_mismatch",
            "token does not authorize this project",
        );
    }
    // PIN the read to the token's (module, project) — never client-supplied.
    match h
        .0
        .list_module_settings(&scope.project_id, &scope.module_id)
    {
        Ok(rows) => {
            let map: serde_json::Map<String, serde_json::Value> = rows.into_iter().collect();
            (StatusCode::OK, Json(serde_json::Value::Object(map))).into_response()
        }
        Err(e) => err(
            StatusCode::INTERNAL_SERVER_ERROR,
            "query_failed",
            e.to_string(),
        ),
    }
}

// ─── Token refresh ──────────────────────────────────────────────────────

#[derive(Serialize)]
struct RefreshResp {
    token: String,
    expires_at: i64,
}

/// `POST /modules/{module_id}/token/refresh`
///
/// Auth: current near-expiry token in `Authorization: Bearer ...`. The
/// scope middleware already validated (1) the bearer maps to a row
/// (2) the row's module_id matches the URL (3) the row hasn't expired.
/// Here we generate a fresh secret, UPDATE the row, and return the new
/// value. The OLD token immediately stops working.
async fn refresh_token(
    State(h): State<LauncherDbHandle>,
    Path(module_id): Path<String>,
    req: Request<Body>,
) -> Response {
    // Pull the verified bearer + scope from request extensions.
    let bearer = match req.extensions().get::<BearerToken>().cloned() {
        Some(b) => b.0,
        None => {
            return err(
                StatusCode::INTERNAL_SERVER_ERROR,
                "no_scope",
                "scope extension missing",
            )
        }
    };
    let scope = match req.extensions().get::<ModuleScope>().cloned() {
        Some(s) => s,
        None => {
            return err(
                StatusCode::INTERNAL_SERVER_ERROR,
                "no_scope",
                "scope extension missing",
            )
        }
    };
    if scope.module_id != module_id {
        return err(
            StatusCode::FORBIDDEN,
            "scope_mismatch",
            "token does not authorize this module",
        );
    }

    let new_secret = match generate_token_hex() {
        Ok(s) => s,
        Err(e) => return err(StatusCode::INTERNAL_SERVER_ERROR, "rng", e),
    };
    let now = Utc::now().timestamp_millis();
    let expires_at = now + REFRESH_TTL_MS;

    let guard = h.0.lock();
    // UPDATE keyed by the OLD secret — both that the old secret is
    // currently valid for this (module, project) AND that the row is
    // atomically swapped (no second-process race). On miss → 401.
    let affected = match guard.execute(
        "UPDATE module_access_tokens SET token_secret = ?1, issued_at = ?2, expires_at = ?3 \
         WHERE token_secret = ?4 AND module_id = ?5",
        params![&new_secret, now, expires_at, &bearer, &module_id],
    ) {
        Ok(n) => n,
        Err(e) => return err(StatusCode::INTERNAL_SERVER_ERROR, "db_error", e.to_string()),
    };
    if affected == 0 {
        return err(
            StatusCode::UNAUTHORIZED,
            "refresh_failed",
            "token no longer valid",
        );
    }
    drop(guard);

    Json(RefreshResp {
        token: new_secret,
        expires_at,
    })
    .into_response()
}

/// Generate a fresh module-access-token secret (32 OS-CSPRNG bytes,
/// 64 lowercase hex chars). Delegates to `boot_token::generate_token`
/// so every token surface in the workspace shares one implementation
/// (Track I modularity follow-up — this was a byte-identical copy).
fn generate_token_hex() -> Result<String, String> {
    boot_token::generate_token()
}

// ─── PK / column resolution via PRAGMA table_info ───────────────────────

fn resolve_pk_column(db: &Db, table: &str) -> Result<Option<String>, String> {
    // PRAGMA table_info() is safe to interpolate the table name into:
    // we've already validated the table name as `[a-z_][a-z0-9_]*`,
    // and PRAGMAs don't accept bound parameters.
    let sql = format!("PRAGMA table_info({})", table);
    let guard = db.lock();
    let mut stmt = guard
        .prepare(&sql)
        .map_err(|e| format!("prepare PRAGMA: {}", e))?;
    let mut rows = stmt.query([]).map_err(|e| format!("query PRAGMA: {}", e))?;
    while let Some(row) = rows.next().map_err(|e| format!("next row: {}", e))? {
        // table_info columns: cid, name, type, notnull, dflt_value, pk
        let name: String = row.get(1).map_err(|e| format!("read name: {}", e))?;
        let pk: i64 = row.get(5).map_err(|e| format!("read pk: {}", e))?;
        if pk > 0 {
            return Ok(Some(name));
        }
    }
    Ok(None)
}

fn resolve_all_columns(db: &Db, table: &str) -> Result<Vec<String>, String> {
    let sql = format!("PRAGMA table_info({})", table);
    let guard = db.lock();
    let mut stmt = guard
        .prepare(&sql)
        .map_err(|e| format!("prepare PRAGMA: {}", e))?;
    let mut rows = stmt.query([]).map_err(|e| format!("query PRAGMA: {}", e))?;
    let mut out = Vec::new();
    while let Some(row) = rows.next().map_err(|e| format!("next row: {}", e))? {
        let name: String = row.get(1).map_err(|e| format!("read name: {}", e))?;
        out.push(name);
    }
    Ok(out)
}

// ─── Tests ──────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_module_path_db_route() {
        let p = "/api/v1/modules/vct-rl-reranker/db/projects/abc-123/rows/rl_state/key1";
        assert_eq!(
            parse_module_path(p),
            Some(("vct-rl-reranker".into(), Some("abc-123".into())))
        );
    }

    #[test]
    fn parse_module_path_token_refresh() {
        let p = "/api/v1/modules/vct-rl-reranker/token/refresh";
        assert_eq!(parse_module_path(p), Some(("vct-rl-reranker".into(), None)));
    }

    #[test]
    fn parse_module_path_rl_events_route() {
        // v0.2.60: the module-scoped RL events read resolves to
        // (module_id, Some(project_id)) — same scope shape as /db/projects,
        // so it goes through require_module_scope with the same gate.
        let p = "/api/v1/modules/vct-rl-reranker/projects/abc-123/rl/events";
        assert_eq!(
            parse_module_path(p),
            Some(("vct-rl-reranker".into(), Some("abc-123".into())))
        );
        // With query string (axum usually strips it before the middleware,
        // but parse is path-only anyway).
        let p2 = "/api/v1/modules/vct-rl-reranker/projects/abc-123/rl/events?event_type=retrieval&limit=50";
        // path with query is not split here; the router/middleware passes the
        // path component. Assert the bare path resolves; query handling is the
        // handler's Query extractor, not parse_module_path's job.
        assert_eq!(
            parse_module_path(p2.split('?').next().unwrap()),
            Some(("vct-rl-reranker".into(), Some("abc-123".into())))
        );
    }

    #[test]
    fn parse_module_path_rl_events_wrong_shape_is_none() {
        // Missing the trailing rl/events → not our route.
        assert_eq!(parse_module_path("/api/v1/modules/m/projects/p"), None);
        // rl without events → not matched.
        assert_eq!(parse_module_path("/api/v1/modules/m/projects/p/rl"), None);
    }

    #[test]
    fn parse_module_path_garbage() {
        assert_eq!(parse_module_path("/api/v1/health"), None);
        assert_eq!(parse_module_path("/api/v1/modules"), None);
    }

    #[test]
    fn validate_table_name_accepts_namespaced() {
        assert!(validate_table_name("rl_state", "rl").is_ok());
        assert!(validate_table_name("rl_training_runs", "rl").is_ok());
    }

    #[test]
    fn validate_table_name_rejects_non_namespaced() {
        let e = validate_table_name("projects", "rl").unwrap_err();
        assert!(e.contains("outside module's namespace"));
    }

    #[test]
    fn validate_table_name_rejects_sql_injection() {
        assert!(validate_table_name("rl_state; DROP TABLE projects", "rl").is_err());
        assert!(validate_table_name("rl_state'", "rl").is_err());
        assert!(validate_table_name(r#""rl_state""#, "rl").is_err());
    }

    #[test]
    fn validate_column_name_accepts_normal_identifier() {
        assert!(validate_column_name("project_id").is_ok());
        assert!(validate_column_name("col1").is_ok());
        assert!(validate_column_name("_internal").is_ok());
    }

    #[test]
    fn validate_column_name_rejects_garbage() {
        assert!(validate_column_name("col;DROP").is_err());
        assert!(validate_column_name("col name").is_err());
        assert!(validate_column_name("col-name").is_err());
        assert!(validate_column_name("Col").is_err()); // uppercase
        assert!(validate_column_name("").is_err());
    }

    #[test]
    fn parse_fields_param_accepts_csv() {
        let mut q = HashMap::new();
        q.insert("fields".to_string(), "col1,col2,col3".to_string());
        let cols = parse_fields_param(&q).expect("parse ok");
        assert_eq!(
            cols.unwrap(),
            vec!["col1".to_string(), "col2".to_string(), "col3".to_string()]
        );
    }

    #[test]
    fn parse_fields_param_rejects_injection() {
        let mut q = HashMap::new();
        q.insert("fields".to_string(), "col1; DROP TABLE".to_string());
        let result = parse_fields_param(&q);
        assert!(result.is_err());
    }

    #[test]
    fn parse_fields_param_handles_missing_and_empty() {
        let q = HashMap::new();
        assert!(parse_fields_param(&q).unwrap().is_none());

        let mut q = HashMap::new();
        q.insert("fields".to_string(), "".to_string());
        assert!(parse_fields_param(&q).unwrap().is_none());
    }

    #[test]
    fn parse_limit_param_clamps() {
        let q = HashMap::new();
        assert_eq!(parse_limit_param(&q).unwrap(), 100); // default

        let mut q = HashMap::new();
        q.insert("limit".to_string(), "50".to_string());
        assert_eq!(parse_limit_param(&q).unwrap(), 50);

        let mut q = HashMap::new();
        q.insert("limit".to_string(), "5000".to_string());
        assert_eq!(parse_limit_param(&q).unwrap(), 1000); // clamped

        let mut q = HashMap::new();
        q.insert("limit".to_string(), "0".to_string());
        assert_eq!(parse_limit_param(&q).unwrap(), 1); // clamped low
    }

    #[test]
    fn token_hex_shape() {
        let t = generate_token_hex().unwrap();
        assert_eq!(t.len(), 64);
        assert!(t
            .chars()
            .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()));
    }

    #[test]
    fn sql_value_to_json_round_trip_basic_shapes() {
        assert_eq!(sql_value_to_json(SqlValue::Null), serde_json::Value::Null);
        assert_eq!(
            sql_value_to_json(SqlValue::Integer(42)),
            serde_json::Value::from(42)
        );
        assert_eq!(
            sql_value_to_json(SqlValue::Text("hello".into())),
            serde_json::Value::String("hello".into())
        );
    }
}

// ─── Integration tests ──────────────────────────────────────────────────
//
// End-to-end hub tests: spin up a real Router, seed a (module, project,
// token, rl_state-shaped table) fixture, exercise the routes through
// reqwest. Pattern matches `modules_api::tests::spawn_modules_api_hub`.

#[cfg(test)]
mod integration_tests {
    use super::*;

    use axum::Router;

    /// Spin up a router wired with both `module_db_api::router()` AND the
    /// `LauncherDbHandle` extension that `require_module_scope` consults.
    /// Returns `(base_url, db_handle, module_id, project_id, token)`.
    async fn spawn(
        module_id: &str,
        project_id: &str,
        namespace: &str,
    ) -> (String, LauncherDbHandle, String) {
        let db = Db::open_in_memory().expect("in-memory db");
        let handle = LauncherDbHandle(Arc::new(db));

        // Seed a row in `module_db_migrations` so the namespace lookup
        // succeeds. Apply pass DDL is mocked by raw INSERT — the goal
        // is to exercise the hub routes, not the apply mechanism (that's
        // covered in vct_launcher_core tests).
        {
            let guard = handle.0.lock();
            let now = chrono::Utc::now().timestamp_millis();
            guard
                .execute(
                    "INSERT INTO module_db_migrations \
                        (module_id, filename, sha256, namespace, applied_at) \
                     VALUES (?1, '0001_test.sql', 'deadbeef', ?2, ?3)",
                    rusqlite::params![module_id, namespace, now],
                )
                .unwrap();

            // Create a real table the routes can operate on. Hand-shaped
            // — the apply mechanism would normally do this; we skip it
            // for test isolation.
            let create = format!(
                "CREATE TABLE {ns}_state (
                    project_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT,
                    PRIMARY KEY (key)
                )",
                ns = namespace,
            );
            guard.execute(&create, []).unwrap();
        }

        // Issue a real token.
        let token = generate_token_hex().expect("rng");
        let now = chrono::Utc::now().timestamp_millis();
        let expires_at = now + REFRESH_TTL_MS;
        {
            let guard = handle.0.lock();
            guard
                .execute(
                    "INSERT INTO module_access_tokens \
                        (module_id, project_id, token_secret, issued_at, expires_at) \
                     VALUES (?1, ?2, ?3, ?4, ?5)",
                    rusqlite::params![module_id, project_id, &token, now, expires_at],
                )
                .unwrap();
        }

        // Build a minimal router (no hub-wide auth — we want to exercise
        // the module-scope middleware in isolation).
        let app: Router = Router::new()
            .nest("/api/v1", router().with_state(handle.clone()))
            .layer(axum::Extension(handle.clone()));

        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind");
        let addr = listener.local_addr().expect("local_addr");
        tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });

        (format!("http://{}/api/v1", addr), handle, token)
    }

    fn auth_header(token: &str) -> reqwest::header::HeaderMap {
        let mut headers = reqwest::header::HeaderMap::new();
        headers.insert(
            reqwest::header::AUTHORIZATION,
            format!("Bearer {}", token).parse().unwrap(),
        );
        headers
    }

    #[tokio::test]
    async fn get_row_returns_404_for_missing_key() {
        let (base, _h, token) = spawn("test-mod", "proj1", "rl").await;
        let client = reqwest::Client::new();
        let resp = client
            .get(format!(
                "{}/modules/test-mod/db/projects/proj1/rows/rl_state/nonexistent",
                base
            ))
            .headers(auth_header(&token))
            .send()
            .await
            .expect("hub reachable");
        assert_eq!(resp.status(), 404);
    }

    #[tokio::test]
    async fn post_then_get_round_trip() {
        let (base, _h, token) = spawn("test-mod", "proj1", "rl").await;
        let client = reqwest::Client::new();

        let resp = client
            .post(format!(
                "{}/modules/test-mod/db/projects/proj1/rows/rl_state",
                base
            ))
            .headers(auth_header(&token))
            .json(&serde_json::json!({
                "key": "k1",
                "fields": { "value": "hello-world" }
            }))
            .send()
            .await
            .unwrap();
        assert_eq!(
            resp.status(),
            200,
            "POST failed: {}",
            resp.text().await.unwrap()
        );

        let resp = client
            .get(format!(
                "{}/modules/test-mod/db/projects/proj1/rows/rl_state/k1",
                base
            ))
            .headers(auth_header(&token))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.unwrap();
        assert_eq!(body["value"], "hello-world");
        assert_eq!(body["key"], "k1");
    }

    #[tokio::test]
    async fn patch_updates_specified_fields() {
        let (base, _h, token) = spawn("test-mod", "proj1", "rl").await;
        let client = reqwest::Client::new();

        client
            .post(format!(
                "{}/modules/test-mod/db/projects/proj1/rows/rl_state",
                base
            ))
            .headers(auth_header(&token))
            .json(&serde_json::json!({
                "key": "k1",
                "fields": { "value": "v1" }
            }))
            .send()
            .await
            .unwrap();

        let resp = client
            .patch(format!(
                "{}/modules/test-mod/db/projects/proj1/rows/rl_state/k1",
                base
            ))
            .headers(auth_header(&token))
            .json(&serde_json::json!({ "fields": { "value": "v2" } }))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);

        let resp = client
            .get(format!(
                "{}/modules/test-mod/db/projects/proj1/rows/rl_state/k1",
                base
            ))
            .headers(auth_header(&token))
            .send()
            .await
            .unwrap();
        let body: serde_json::Value = resp.json().await.unwrap();
        assert_eq!(body["value"], "v2");
    }

    #[tokio::test]
    async fn delete_removes_row() {
        let (base, _h, token) = spawn("test-mod", "proj1", "rl").await;
        let client = reqwest::Client::new();

        client
            .post(format!(
                "{}/modules/test-mod/db/projects/proj1/rows/rl_state",
                base
            ))
            .headers(auth_header(&token))
            .json(&serde_json::json!({
                "key": "k1",
                "fields": { "value": "hi" }
            }))
            .send()
            .await
            .unwrap();

        let resp = client
            .delete(format!(
                "{}/modules/test-mod/db/projects/proj1/rows/rl_state/k1",
                base
            ))
            .headers(auth_header(&token))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);

        let resp = client
            .get(format!(
                "{}/modules/test-mod/db/projects/proj1/rows/rl_state/k1",
                base
            ))
            .headers(auth_header(&token))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 404);
    }

    #[tokio::test]
    async fn auth_missing_returns_401() {
        let (base, _h, _token) = spawn("test-mod", "proj1", "rl").await;
        let resp = reqwest::get(format!(
            "{}/modules/test-mod/db/projects/proj1/rows/rl_state/key1",
            base
        ))
        .await
        .unwrap();
        assert_eq!(resp.status(), 401);
    }

    #[tokio::test]
    async fn auth_wrong_module_returns_401() {
        // Token issued for test-mod; request hits other-mod.
        let (base, _h, token) = spawn("test-mod", "proj1", "rl").await;

        // Seed migration for other-mod so the route doesn't 404 on
        // "no_migrations_applied" before the auth check.
        {
            let guard = _h.0.lock();
            guard
                .execute(
                    "INSERT INTO module_db_migrations \
                        (module_id, filename, sha256, namespace, applied_at) \
                     VALUES ('other-mod', '0001.sql', 'abc', 'foo', 0)",
                    [],
                )
                .unwrap();
        }

        let client = reqwest::Client::new();
        let resp = client
            .get(format!(
                "{}/modules/other-mod/db/projects/proj1/rows/foo_x/k1",
                base
            ))
            .headers(auth_header(&token))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 401);
    }

    #[tokio::test]
    async fn auth_wrong_project_returns_403() {
        // Token scope = (test-mod, proj1); request hits proj2.
        let (base, _h, token) = spawn("test-mod", "proj1", "rl").await;
        let client = reqwest::Client::new();
        let resp = client
            .get(format!(
                "{}/modules/test-mod/db/projects/proj2/rows/rl_state/k1",
                base
            ))
            .headers(auth_header(&token))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 403);
    }

    #[tokio::test]
    async fn projection_returns_only_requested_columns() {
        let (base, _h, token) = spawn("test-mod", "proj1", "rl").await;
        let client = reqwest::Client::new();
        client
            .post(format!(
                "{}/modules/test-mod/db/projects/proj1/rows/rl_state",
                base
            ))
            .headers(auth_header(&token))
            .json(&serde_json::json!({
                "key": "k1",
                "fields": { "value": "v1" }
            }))
            .send()
            .await
            .unwrap();

        let resp = client
            .get(format!(
                "{}/modules/test-mod/db/projects/proj1/rows/rl_state/k1?fields=value",
                base
            ))
            .headers(auth_header(&token))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.unwrap();
        assert_eq!(body["value"], "v1");
        // The projected response should NOT include other columns.
        assert!(
            body.get("key").is_none() || body["key"].is_null(),
            "projected response must omit non-requested columns; got: {}",
            body
        );
    }

    #[tokio::test]
    async fn projection_rejects_invalid_column_name() {
        let (base, _h, token) = spawn("test-mod", "proj1", "rl").await;
        let client = reqwest::Client::new();
        let resp = client
            .get(format!(
                "{}/modules/test-mod/db/projects/proj1/rows/rl_state/k1?fields=col1;DROP%20TABLE",
                base
            ))
            .headers(auth_header(&token))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 400);
    }

    #[tokio::test]
    async fn refresh_token_issues_new_secret_invalidates_old() {
        let (base, _h, token) = spawn("test-mod", "proj1", "rl").await;
        let client = reqwest::Client::new();

        let resp = client
            .post(format!("{}/modules/test-mod/token/refresh", base))
            .headers(auth_header(&token))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.unwrap();
        let new_token = body["token"].as_str().expect("new token").to_string();
        assert_ne!(new_token, token, "refresh must yield a different token");

        // Old token must now fail (UPDATE keyed by old secret already
        // replaced the row).
        let resp = client
            .get(format!(
                "{}/modules/test-mod/db/projects/proj1/rows/rl_state/anything",
                base
            ))
            .headers(auth_header(&token))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 401);

        // New token works.
        let resp = client
            .get(format!(
                "{}/modules/test-mod/db/projects/proj1/rows/rl_state/anything",
                base
            ))
            .headers(auth_header(&new_token))
            .send()
            .await
            .unwrap();
        // 404 is fine — the row doesn't exist; but NOT 401 (auth ok).
        assert_eq!(resp.status(), 404);
    }

    #[tokio::test]
    async fn refresh_token_rejects_invalid_bearer() {
        let (base, _h, _token) = spawn("test-mod", "proj1", "rl").await;
        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/modules/test-mod/token/refresh", base))
            .headers(auth_header("not-a-real-token"))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 401);
    }

    #[tokio::test]
    async fn list_rows_returns_all_for_project() {
        let (base, _h, token) = spawn("test-mod", "proj1", "rl").await;
        let client = reqwest::Client::new();
        for k in ["k1", "k2", "k3"] {
            client
                .post(format!(
                    "{}/modules/test-mod/db/projects/proj1/rows/rl_state",
                    base
                ))
                .headers(auth_header(&token))
                .json(&serde_json::json!({
                    "key": k,
                    "fields": { "value": format!("v-{}", k) }
                }))
                .send()
                .await
                .unwrap();
        }

        let resp = client
            .get(format!(
                "{}/modules/test-mod/db/projects/proj1/rows/rl_state",
                base
            ))
            .headers(auth_header(&token))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);
        let body: serde_json::Value = resp.json().await.unwrap();
        assert_eq!(body["count"].as_u64().unwrap(), 3);
    }

    #[tokio::test]
    async fn cross_namespace_write_rejected_with_403() {
        let (base, _h, token) = spawn("test-mod", "proj1", "rl").await;
        let client = reqwest::Client::new();
        // Try to POST to a non-namespaced table.
        let resp = client
            .post(format!(
                "{}/modules/test-mod/db/projects/proj1/rows/projects",
                base
            ))
            .headers(auth_header(&token))
            .json(&serde_json::json!({ "key": "k1", "fields": {} }))
            .send()
            .await
            .unwrap();
        assert_eq!(resp.status(), 403);
    }

    // ── Option H (v0.2.61): ephemeral module-identity credential path ──
    //
    // These tests mint tokens into the process-global
    // `module_identity::MODULE_IDENTITY_TOKENS` map, so they must NOT run
    // concurrently with each other (one test's mint could collide with
    // another's resolve). The whole hub-test invocation runs
    // `--test-threads=1` per the dispatch, but we also take an explicit
    // lock so the intent survives a future parallel run and so each test
    // cleans up its own module after itself.
    static IDENTITY_TEST_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

    #[tokio::test]
    async fn ephemeral_token_validates_for_own_module_rl_events() {
        let _g = IDENTITY_TEST_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        // spawn() seeds module migrations + a DB token; we ignore the DB
        // token and authenticate with a freshly-minted IDENTITY token,
        // proving the ephemeral path authorizes when the DB path misses.
        let (base, _h, _db_token) = spawn("test-mod", "proj1", "rl").await;
        let ident = crate::module_identity::mint_and_register("test-mod").expect("mint");

        // Seed one rl_event for proj1 so the read returns a row.
        // rl_events.project_id is a FK to projects.id, so seed a project
        // row first.
        {
            let now = chrono::Utc::now().timestamp_millis();
            {
                let guard = _h.0.lock();
                guard
                    .execute(
                        "INSERT INTO projects \
                            (id, name, folder_path, host, slug, created_at, updated_at) \
                         VALUES ('proj1', 'Proj One', '/tmp/proj1', 'base', 'proj1', ?1, ?1)",
                        rusqlite::params![now],
                    )
                    .expect("seed project row");
            }
            _h.0.insert_rl_event(
                "retrieval",
                3,
                now,
                Some("proj1"),
                Some("Proj One"),
                "task-1",
                Some("code"),
                Some("qwen3"),
                Some(1024),
                Some("qwen3-embedding:0.6b"),
                r#"{"k":"v"}"#,
            )
            .expect("seed rl_event");
        }

        let client = reqwest::Client::new();
        let resp = client
            .get(format!(
                "{}/modules/test-mod/projects/proj1/rl/events",
                base
            ))
            .headers(auth_header(&ident))
            .send()
            .await
            .expect("hub reachable");
        let status = resp.status();
        let body = resp.text().await.unwrap();
        assert_eq!(
            status, 200,
            "ephemeral token must authorize rl/events; body: {}",
            body
        );
        let parsed: serde_json::Value = serde_json::from_str(&body).unwrap();
        assert_eq!(
            parsed.as_array().map(|a| a.len()),
            Some(1),
            "one event for proj1"
        );

        crate::module_identity::revoke("test-mod");
    }

    #[tokio::test]
    async fn ephemeral_token_rejected_on_other_module_url() {
        let _g = IDENTITY_TEST_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        // Mint an identity token for module X, hit a module-Y URL → 401.
        // The 401 fires inside require_module_scope (module-mismatch on the
        // ephemeral path) BEFORE any handler/namespace logic, so module-y
        // needs no migration seeded.
        let (base, _h, _db_token) = spawn("module-x", "proj1", "rl").await;
        let ident = crate::module_identity::mint_and_register("module-x").expect("mint");

        let client = reqwest::Client::new();
        let resp = client
            .get(format!(
                "{}/modules/module-y/projects/proj1/rl/events",
                base
            ))
            .headers(auth_header(&ident))
            .send()
            .await
            .expect("hub reachable");
        assert_eq!(
            resp.status(),
            401,
            "identity token for module-x must not authorize a module-y URL"
        );

        crate::module_identity::revoke("module-x");
    }

    #[tokio::test]
    async fn unknown_bearer_rejected_with_401() {
        let _g = IDENTITY_TEST_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        // A bearer that matches NEITHER a DB token NOR the identity set.
        let (base, _h, _db_token) = spawn("test-mod", "proj1", "rl").await;
        let client = reqwest::Client::new();
        let resp = client
            .get(format!(
                "{}/modules/test-mod/projects/proj1/rl/events",
                base
            ))
            .headers(auth_header("not-a-db-token-and-not-an-identity-token"))
            .send()
            .await
            .expect("hub reachable");
        assert_eq!(
            resp.status(),
            401,
            "unknown bearer must 401 (neither path matches)"
        );
    }

    #[tokio::test]
    async fn db_token_path_still_authorizes_with_identity_path_present() {
        let _g = IDENTITY_TEST_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        // Regression guard: the DB credential path must keep working even
        // with the ephemeral path wired in. We present the DB-issued token
        // (NOT an identity token) on a CRUD route and expect success.
        let (base, _h, db_token) = spawn("test-mod", "proj1", "rl").await;
        // Also mint an identity token for the same module to prove the two
        // paths coexist without the identity path shadowing the DB path.
        let _ident = crate::module_identity::mint_and_register("test-mod").expect("mint");

        let client = reqwest::Client::new();
        // POST via the DB token (exercises the DB path end-to-end).
        let resp = client
            .post(format!(
                "{}/modules/test-mod/db/projects/proj1/rows/rl_state",
                base
            ))
            .headers(auth_header(&db_token))
            .json(&serde_json::json!({ "key": "k1", "fields": { "value": "v1" } }))
            .send()
            .await
            .unwrap();
        assert_eq!(
            resp.status(),
            200,
            "DB-token CRUD must still authorize with identity path present: {}",
            resp.text().await.unwrap()
        );

        crate::module_identity::revoke("test-mod");
    }

    // ─── v0.2.61 (Option H B3): ephemeral-token least privilege ──────────

    #[tokio::test]
    async fn ephemeral_token_authorizes_own_module_db_rows_write() {
        let _g = IDENTITY_TEST_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        // v0.2.61 CONFIRM-3: the ephemeral IDENTITY token authorizes the
        // module writing its OWN `{namespace}_*` rows for the URL pid (the real
        // RL container upserts rl_state/rl_weights_state/rl_global_weights_state
        // this way). A POST to its own /db/.../rows must SUCCEED (200) — earlier
        // B3 over-tightened this to 403, which would have 401'd the container's
        // status writes → permanent "no model" dashboard. The namespace +
        // same-module + URL-pid gates keep it least-privilege.
        let (base, _h, _db_token) = spawn("test-mod", "proj1", "rl").await;
        let ident = crate::module_identity::mint_and_register("test-mod").expect("mint");

        let client = reqwest::Client::new();
        let resp = client
            .post(format!(
                "{}/modules/test-mod/db/projects/proj1/rows/rl_state",
                base
            ))
            .headers(auth_header(&ident))
            .json(&serde_json::json!({ "key": "k1", "fields": { "value": "v1" } }))
            .send()
            .await
            .expect("hub reachable");
        let status = resp.status();
        let body = resp.text().await.unwrap();
        assert_eq!(
            status, 200,
            "ephemeral token must authorize its OWN module's db/rows write; body: {}",
            body
        );

        crate::module_identity::revoke("test-mod");
    }

    #[tokio::test]
    async fn ephemeral_token_rejected_on_other_module_db_rows() {
        let _g = IDENTITY_TEST_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        // CONFIRM-3 security boundary: the db/rows widening is SAME-MODULE only.
        // An identity token for module-x hitting module-y's db/rows must 401
        // (module_mismatch) — it can never write ANOTHER module's namespace.
        let (base, _h, _db_token) = spawn("module-x", "proj1", "rl").await;
        let ident = crate::module_identity::mint_and_register("module-x").expect("mint");

        let client = reqwest::Client::new();
        let resp = client
            .post(format!(
                "{}/modules/module-y/db/projects/proj1/rows/rl_state",
                base
            ))
            .headers(auth_header(&ident))
            .json(&serde_json::json!({ "key": "k1", "fields": { "value": "v1" } }))
            .send()
            .await
            .expect("hub reachable");
        assert_eq!(
            resp.status(),
            401,
            "identity token for module-x must NOT write module-y's db/rows"
        );

        crate::module_identity::revoke("module-x");
    }

    #[tokio::test]
    async fn ephemeral_token_rejected_on_token_refresh() {
        let _g = IDENTITY_TEST_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        // The widening is rl/events + db/rows ONLY. A non-db, non-rl/events
        // module route (token/refresh) must still 403 ephemeral_scope — the
        // identity path has no DB row to rotate.
        let (base, _h, _db_token) = spawn("test-mod", "proj1", "rl").await;
        let ident = crate::module_identity::mint_and_register("test-mod").expect("mint");

        let client = reqwest::Client::new();
        let resp = client
            .post(format!("{}/modules/test-mod/token/refresh", base))
            .headers(auth_header(&ident))
            .send()
            .await
            .expect("hub reachable");
        let status = resp.status();
        let body = resp.text().await.unwrap();
        assert_eq!(
            status, 403,
            "token/refresh must 403 for an ephemeral token; body: {}",
            body
        );
        assert!(
            body.contains("ephemeral_scope"),
            "403 must carry ephemeral_scope; body: {}",
            body
        );

        crate::module_identity::revoke("test-mod");
    }

    #[tokio::test]
    async fn ephemeral_token_rejected_on_delete_rl_events() {
        let _g = IDENTITY_TEST_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        // B3 regression: the ephemeral token is GET-only even on the rl/events
        // path shape. A non-GET method on that route must NOT slip through.
        // (DELETE isn't a registered method there, so this also confirms the
        // gate rejects BEFORE routing — 403 ephemeral_scope, not 405.)
        let (base, _h, _db_token) = spawn("test-mod", "proj1", "rl").await;
        let ident = crate::module_identity::mint_and_register("test-mod").expect("mint");

        let client = reqwest::Client::new();
        let resp = client
            .delete(format!(
                "{}/modules/test-mod/projects/proj1/rl/events",
                base
            ))
            .headers(auth_header(&ident))
            .send()
            .await
            .expect("hub reachable");
        assert_eq!(
            resp.status(),
            403,
            "ephemeral token must be GET-only; a non-GET rl/events must 403"
        );

        crate::module_identity::revoke("test-mod");
    }

    #[test]
    fn is_rl_events_read_path_exact_shape_only() {
        // Unit guard for the B3 route matcher: ONLY the exact 6-segment
        // rl/events shape matches; db routes + deeper paths do not.
        assert!(is_rl_events_read_path(
            "/api/v1/modules/m/projects/p/rl/events"
        ));
        assert!(is_rl_events_read_path("modules/m/projects/p/rl/events"));
        // db CRUD route — must NOT match.
        assert!(!is_rl_events_read_path(
            "/api/v1/modules/m/db/projects/p/rows/t"
        ));
        // deeper path under rl/events — must NOT match (no prefix inheritance).
        assert!(!is_rl_events_read_path(
            "/api/v1/modules/m/projects/p/rl/events/extra"
        ));
        // token route — must NOT match.
        assert!(!is_rl_events_read_path("/api/v1/modules/m/token/refresh"));
    }

    #[test]
    fn is_db_rows_path_exact_shapes_only() {
        // v0.2.61 CONFIRM-3 matcher: only the 7-segment (insert/list) and
        // 8-segment (get/patch/delete by key) db/rows shapes match.
        assert!(is_db_rows_path("/api/v1/modules/m/db/projects/p/rows/t")); // 7
        assert!(is_db_rows_path("/api/v1/modules/m/db/projects/p/rows/t/k")); // 8
        assert!(is_db_rows_path("modules/m/db/projects/p/rows/t"));
        // rl/events — must NOT match (that's the other matcher).
        assert!(!is_db_rows_path("/api/v1/modules/m/projects/p/rl/events"));
        // token route — must NOT match.
        assert!(!is_db_rows_path("/api/v1/modules/m/token/refresh"));
        // db without the rows tail — must NOT match.
        assert!(!is_db_rows_path("/api/v1/modules/m/db/projects/p"));
        // too deep — must NOT match (no prefix inheritance past {key}).
        assert!(!is_db_rows_path(
            "/api/v1/modules/m/db/projects/p/rows/t/k/extra"
        ));
    }

    #[test]
    fn is_module_config_path_exact_shape_only() {
        // v0.2.61 RL config-readback matcher: only the exact 5-segment
        // /modules/{id}/projects/{pid}/config shape matches.
        assert!(is_module_config_path("/api/v1/modules/m/projects/p/config"));
        assert!(is_module_config_path("modules/m/projects/p/config"));
        // rl/events / db / token — must NOT match.
        assert!(!is_module_config_path(
            "/api/v1/modules/m/projects/p/rl/events"
        ));
        assert!(!is_module_config_path(
            "/api/v1/modules/m/db/projects/p/rows/t"
        ));
        assert!(!is_module_config_path("/api/v1/modules/m/token/refresh"));
        // deeper path under config — must NOT match (no prefix inheritance).
        assert!(!is_module_config_path(
            "/api/v1/modules/m/projects/p/config/x"
        ));
    }

    #[tokio::test]
    async fn ephemeral_token_reads_own_module_config() {
        let _g = IDENTITY_TEST_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        // v0.2.61 RL config-readback: the ephemeral identity token GETs its
        // OWN per-project module_settings map (the RL container reads its
        // toggle flags this way). Returns 200 + a flat JSON object of the
        // module's own settings; absent flags are simply absent (container
        // defaults them false).
        let (base, _h, _db_token) = spawn("test-mod", "proj1", "rl").await;
        let ident = crate::module_identity::mint_and_register("test-mod").expect("mint");
        // module_settings has a FK to projects.id — seed the project row first
        // (spawn() doesn't create it; mirrors the rl/events test).
        {
            let now = chrono::Utc::now().timestamp_millis();
            let guard = _h.0.lock();
            guard
                .execute(
                    "INSERT INTO projects \
                        (id, name, folder_path, host, slug, created_at, updated_at) \
                     VALUES ('proj1', 'Proj One', '/tmp/proj1', 'base', 'proj1', ?1, ?1)",
                    rusqlite::params![now],
                )
                .expect("seed project row");
        }
        // Seed one flag for this (project, module).
        _h.0.set_setting(
            "proj1",
            "test-mod",
            "rl_use_global",
            &serde_json::json!(true),
        )
        .expect("seed setting");

        let client = reqwest::Client::new();
        let resp = client
            .get(format!("{}/modules/test-mod/projects/proj1/config", base))
            .headers(auth_header(&ident))
            .send()
            .await
            .expect("hub reachable");
        let status = resp.status();
        let body = resp.text().await.unwrap();
        assert_eq!(
            status, 200,
            "ephemeral token must read its own config; body: {}",
            body
        );
        let parsed: serde_json::Value = serde_json::from_str(&body).unwrap();
        assert_eq!(
            parsed.get("rl_use_global").and_then(|v| v.as_bool()),
            Some(true),
            "config readback must return the seeded flag; body: {}",
            body
        );

        crate::module_identity::revoke("test-mod");
    }

    #[tokio::test]
    async fn ephemeral_token_rejected_on_other_module_config() {
        let _g = IDENTITY_TEST_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        // Security boundary: the config route is SAME-MODULE only. An identity
        // token for module-x hitting module-y's config must 401.
        let (base, _h, _db_token) = spawn("module-x", "proj1", "rl").await;
        let ident = crate::module_identity::mint_and_register("module-x").expect("mint");

        let client = reqwest::Client::new();
        let resp = client
            .get(format!("{}/modules/module-y/projects/proj1/config", base))
            .headers(auth_header(&ident))
            .send()
            .await
            .expect("hub reachable");
        assert_eq!(
            resp.status(),
            401,
            "identity token for module-x must NOT read module-y's config"
        );

        crate::module_identity::revoke("module-x");
    }
}
