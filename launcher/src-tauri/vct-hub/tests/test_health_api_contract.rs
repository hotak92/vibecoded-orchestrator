//! v0.2.111 — the hub `/api/v1/health` external API contract version.
//!
//! `docs/EXTERNAL_API_CONTRACT.md` declares `api_contract_version` as the
//! published discovery mechanism for the external-contract number. This test
//! drives the REAL route: it builds `vct_hub::api::router`, serves it on an
//! ephemeral loopback port, GETs `/health`, and parses the JSON.
//!
//! It pins BOTH halves of the promise:
//!   * every pre-existing health key still answers (`status`, `service`,
//!     `version`, `build_fingerprint`) — the change is additive; and
//!   * `api_contract_version` equals the named constant
//!     `vct_hub::api::API_CONTRACT_VERSION`.
//!
//! Serialized key ORDER is deliberately NOT pinned: `serde_json`'s
//! `preserve_order` feature exists in this workspace, so an object keeps
//! insertion order, but the CONTRACT is the set of keys and their values, not
//! their order on the wire.

use std::sync::{Arc, Mutex};

use rusqlite::Connection;

/// Start the real `api::router` on a loopback ephemeral port, GET `/health`,
/// and return the parsed JSON body.
async fn get_health_json() -> serde_json::Value {
    // `/health` reads no state, but `api::router` requires a `Db`. An
    // in-memory connection satisfies the type without touching launcher.db.
    let db: vct_hub::db::Db = Arc::new(Mutex::new(Connection::open_in_memory().unwrap()));
    let app = vct_hub::api::router(db);

    // Bind an ephemeral loopback port (port 0) and serve the real router.
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind an ephemeral loopback port for the test hub");
    let addr = listener.local_addr().expect("read the bound address");
    let server = tokio::spawn(async move {
        // The server runs until the task is aborted below.
        axum::serve(listener, app).await.expect("test hub server");
    });

    let response = reqwest::get(format!("http://{addr}/health"))
        .await
        .expect("GET /health from the in-process test hub");
    assert_eq!(response.status(), 200, "health must answer 200");

    let body: serde_json::Value = response.json().await.expect("health returns JSON");

    server.abort();
    let _ = server.await;

    body
}

#[tokio::test]
async fn health_reports_the_api_contract_version_and_every_legacy_key() {
    let body = get_health_json().await;

    // ── The additive contract key, equal to the NAMED constant. ──────────
    assert_eq!(
        body["api_contract_version"],
        serde_json::json!(vct_hub::api::API_CONTRACT_VERSION),
        "api_contract_version must equal `vct_hub::api::API_CONTRACT_VERSION`",
    );
    // The published number itself is 1 (a bump changes the doc and this line).
    assert_eq!(vct_hub::api::API_CONTRACT_VERSION, 1);

    // ── Every pre-existing key is preserved. ─────────────────────────────
    assert_eq!(body["status"], "ok");
    assert_eq!(body["service"], "vct-hub");
    assert!(
        body["version"].is_string(),
        "`version` must still be a string, got {:?}",
        body.get("version"),
    );
    // `build_fingerprint` is a string when a git SHA was baked, else null —
    // the KEY must always be present either way.
    assert!(
        body.get("build_fingerprint").is_some(),
        "`build_fingerprint` must still be present (string or null)",
    );
}

/// Guards the shape the assertion above depends on: the extra key is an
/// integer, not a string — a consumer parsing it as a number must not break.
#[tokio::test]
async fn api_contract_version_is_a_json_number() {
    let body = get_health_json().await;
    assert!(
        body["api_contract_version"].is_u64(),
        "api_contract_version must serialize as a JSON integer, got {:?}",
        body.get("api_contract_version"),
    );
}
