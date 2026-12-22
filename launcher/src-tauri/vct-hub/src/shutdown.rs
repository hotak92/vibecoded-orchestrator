// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

//! The hub's ONE in-process shutdown trigger.
//!
//! Two callers set it and nothing else decides that the hub shuts down:
//!
//! * the signal path — `wait_for_shutdown_signal()` in `main.rs` (SIGTERM /
//!   SIGINT on Unix, Ctrl-C on Windows);
//! * `POST /api/v1/internal/shutdown` ([`router`]), the request `vct-hub
//!   --stop` sends on Windows, where the hub is spawned detached and no
//!   console signal can reach it.
//!
//! Both set THIS trigger; `main.rs` waits on it and then runs the one
//! graceful sequence (in-flight native local model server action finishes
//! within its own budget, `local_models_native::shutdown` stops the hub's
//! child, the keychain closes, the lockfile is released, exit 0). The
//! sequence has a single caller, so a signal and a request arriving together
//! cannot run it twice.
//!
//! Once the trigger is set the hub starts no new native local model server
//! action: Start and Restart answer 503 (`lifecycle_api`), and the
//! supervisor's loop stops ticking. In-flight HTTP requests are not cut off
//! by the trigger itself — the server keeps serving until the sequence's
//! final `exit(0)`.
//!
//! The acknowledgement of the shutdown route itself is the one response that
//! may not be written before that exit (the sequence can finish in
//! microseconds when the hub holds no child). `lifecycle::stop` therefore
//! treats a request that was sent but not answered as accepted: it waits for
//! the exit it would wait for after a 202 anyway.

use std::sync::{Arc, OnceLock};

use axum::{
    extract::State,
    http::StatusCode,
    routing::post,
    Router,
};
use tokio::sync::watch;

/// A flag the hub's main task can wait on. `Clone` shares the same flag.
#[derive(Clone)]
pub struct ShutdownTrigger(Arc<Inner>);

struct Inner {
    flagged: watch::Sender<bool>,
    observed: watch::Receiver<bool>,
}

impl ShutdownTrigger {
    pub fn new() -> Self {
        let (flagged, observed) = watch::channel(false);
        Self(Arc::new(Inner { flagged, observed }))
    }

    /// Set the trigger. Idempotent; wakes every waiter.
    pub fn request(&self) {
        // `send` errs only when no receiver is left; this trigger keeps its
        // own, and a second request that changes nothing errs nowhere.
        let _ = self.0.flagged.send(true);
    }

    /// Has the trigger been set?
    pub fn is_requested(&self) -> bool {
        *self.0.observed.borrow()
    }

    /// Resolve once the trigger is set — immediately when it already is.
    pub async fn wait(&self) {
        let mut observed = self.0.observed.clone();
        let _ = observed.wait_for(|flagged| *flagged).await;
    }
}

impl Default for ShutdownTrigger {
    fn default() -> Self {
        Self::new()
    }
}

static TRIGGER: OnceLock<ShutdownTrigger> = OnceLock::new();

/// The hub process's trigger: the one `main.rs` waits on, the route sets and
/// the native gate reads.
pub fn trigger() -> &'static ShutdownTrigger {
    TRIGGER.get_or_init(ShutdownTrigger::new)
}

/// [`ShutdownTrigger::is_requested`] on the hub process's trigger.
pub fn is_requested() -> bool {
    trigger().is_requested()
}

/// The shutdown route's path under the hub's `/api/v1` nest.
pub const SHUTDOWN_ROUTE: &str = "/internal/shutdown";

/// `POST /api/v1/internal/shutdown` — sets `trigger` and answers 202.
///
/// Mounted by `server::start_hub_server` INSIDE the hub-wide auth layer, so
/// the existing `auth::require_auth` gate applies unchanged: the route is
/// not a per-project route, so only the GLOBAL `hub.token` is accepted —
/// a project-scoped `hub.token.<id>` and a missing or wrong bearer get the
/// same 401 every other `/api/v1/*` route gives, and the trigger stays
/// unset. Only `post` is registered, so any other method is the router's
/// own 405. The body is empty: the acknowledgement IS the 202.
pub fn router(trigger: ShutdownTrigger) -> Router {
    Router::new()
        .route(SHUTDOWN_ROUTE, post(shutdown))
        .with_state(trigger)
}

async fn shutdown(State(trigger): State<ShutdownTrigger>) -> StatusCode {
    trigger.request();
    StatusCode::ACCEPTED
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_new_trigger_is_not_requested_and_request_sets_it_once_for_every_clone() {
        let trigger = ShutdownTrigger::new();
        let clone = trigger.clone();
        assert!(!trigger.is_requested());
        assert!(!clone.is_requested());
        clone.request();
        assert!(trigger.is_requested());
        trigger.request();
        assert!(clone.is_requested());
    }

    #[tokio::test]
    async fn wait_returns_at_once_when_the_trigger_is_already_set() {
        let trigger = ShutdownTrigger::new();
        trigger.request();
        // No sleep and no timeout: a wait that did not resolve would hang
        // the test.
        trigger.wait().await;
    }

    #[tokio::test]
    async fn wait_is_woken_by_a_request_made_while_waiting() {
        let trigger = ShutdownTrigger::new();
        let waiter = trigger.clone();
        let waited = tokio::spawn(async move {
            waiter.wait().await;
            waiter.is_requested()
        });
        // Let the waiter register, then set the flag from another task.
        tokio::task::yield_now().await;
        trigger.request();
        assert!(tokio::time::timeout(std::time::Duration::from_secs(5), waited)
            .await
            .expect("the waiter is woken by the request")
            .unwrap());
        assert!(trigger.is_requested());
    }

    #[test]
    fn the_process_trigger_is_one_shared_flag() {
        // Read-only: other tests in this binary share it, so none sets it.
        assert!(std::ptr::eq(trigger(), trigger()));
        assert_eq!(trigger().is_requested(), is_requested());
    }
}

// ─── The route, behind the production auth stack ─────────────────────────
//
// The test router is the production shape: `router` nested under `/api/v1`
// beside `/api/v1/health`, wrapped by `server::apply_auth_layers` — the one
// function the real server uses for the layer order.

#[cfg(test)]
mod route_tests {
    use super::*;
    use crate::{auth::AuthState, modules_api::LauncherDbHandle, project_tokens::ProjectTokenRegistry};
    use axum::{routing::get, Json};
    use vct_launcher_core::db::Db;

    const GLOBAL_TOKEN: &str = "the-global-hub-token";
    const PROJECT_TOKEN: &str = "a-project-scoped-token";

    /// `(base_url, trigger)`: the production auth stack in front of the
    /// shutdown route, on a random loopback port, served through the same
    /// `axum::serve` the hub runs.
    async fn spawn_shutdown_hub() -> (String, ShutdownTrigger) {
        let trigger = ShutdownTrigger::new();
        let routes = Router::new()
            .route("/api/v1/health", get(|| async { Json(serde_json::json!({"status": "ok"})) }))
            .nest("/api/v1", router(trigger.clone()));
        let mut projects = std::collections::HashMap::new();
        projects.insert("p1".to_string(), PROJECT_TOKEN.to_string());
        let cors = tower_http::cors::CorsLayer::new()
            .allow_origin(tower_http::cors::Any)
            .allow_methods(tower_http::cors::Any);
        let app = crate::server::apply_auth_layers(
            routes,
            LauncherDbHandle(Arc::new(Db::open_in_memory().unwrap())),
            AuthState::new(GLOBAL_TOKEN.to_string()),
            ProjectTokenRegistry::from_map(projects),
            cors,
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind");
        let addr = listener.local_addr().expect("local_addr");
        tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });
        (format!("http://{addr}"), trigger)
    }

    fn post(base: &str, bearer: Option<&str>) -> reqwest::RequestBuilder {
        let client = reqwest::Client::new();
        let request = client
            .post(format!("{base}/api/v1/internal/shutdown"))
            .timeout(std::time::Duration::from_secs(5));
        match bearer {
            Some(token) => request.header("Authorization", format!("Bearer {token}")),
            None => request,
        }
    }

    /// The hub's standard refusal body (`auth::unauthorized_response`).
    async fn assert_standard_refusal(response: reqwest::Response) {
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
        let body: serde_json::Value = response.json().await.expect("error envelope");
        assert_eq!(
            body.pointer("/error/code").and_then(|v| v.as_str()),
            Some("unauthorized"),
            "the same refusal every other /api/v1/* route gives"
        );
    }

    #[tokio::test]
    async fn an_authenticated_post_sets_the_trigger_and_answers_202() {
        let (base, trigger) = spawn_shutdown_hub().await;
        assert!(!trigger.is_requested());
        let response = post(&base, Some(GLOBAL_TOKEN)).send().await.expect("hub reachable");
        assert_eq!(response.status(), StatusCode::ACCEPTED);
        assert_eq!(response.bytes().await.unwrap().len(), 0, "no body work");
        // No sleep: the handler sets the flag BEFORE it answers, so the
        // flag is already set when the 202 has been read.
        assert!(trigger.is_requested(), "the authenticated POST set the trigger");
        // And exactly what `main.rs` waits on resolves for it.
        tokio::time::timeout(std::time::Duration::from_secs(5), trigger.wait())
            .await
            .expect("a waiter on the set trigger resolves");
    }

    #[tokio::test]
    async fn a_post_without_a_token_gets_the_standard_refusal_and_sets_nothing() {
        let (base, trigger) = spawn_shutdown_hub().await;
        assert_standard_refusal(post(&base, None).send().await.expect("hub reachable")).await;
        assert!(!trigger.is_requested(), "no token: the trigger stays unset");
    }

    #[tokio::test]
    async fn a_post_with_a_wrong_token_gets_the_standard_refusal_and_sets_nothing() {
        let (base, trigger) = spawn_shutdown_hub().await;
        assert_standard_refusal(
            post(&base, Some("not-the-hub-token"))
                .send()
                .await
                .expect("hub reachable"),
        )
        .await;
        assert!(!trigger.is_requested(), "wrong token: the trigger stays unset");
    }

    /// The global token, never a project-scoped one: `hub.token.<id>` is
    /// minted for the per-project resolver routes and must not stop the hub.
    #[tokio::test]
    async fn a_post_with_a_project_scoped_token_is_refused_and_sets_nothing() {
        let (base, trigger) = spawn_shutdown_hub().await;
        assert_standard_refusal(post(&base, Some(PROJECT_TOKEN)).send().await.expect("hub reachable")).await;
        assert!(!trigger.is_requested(), "a project token: the trigger stays unset");
    }

    #[tokio::test]
    async fn get_is_refused_by_the_router_and_sets_nothing() {
        let (base, trigger) = spawn_shutdown_hub().await;
        let response = reqwest::Client::new()
            .get(format!("{base}/api/v1/internal/shutdown"))
            .header("Authorization", format!("Bearer {GLOBAL_TOKEN}"))
            .send()
            .await
            .expect("hub reachable");
        assert_eq!(response.status(), StatusCode::METHOD_NOT_ALLOWED);
        assert!(!trigger.is_requested(), "GET: the trigger stays unset");
    }

    /// Unauthenticated, the route is not discoverable as something special:
    /// without the token a GET reads as the ordinary refusal too.
    #[tokio::test]
    async fn get_without_a_token_gets_the_standard_refusal() {
        let (base, trigger) = spawn_shutdown_hub().await;
        assert_standard_refusal(
            reqwest::Client::new()
                .get(format!("{base}/api/v1/internal/shutdown"))
                .send()
                .await
                .expect("hub reachable"),
        )
        .await;
        assert!(!trigger.is_requested());
    }
}
