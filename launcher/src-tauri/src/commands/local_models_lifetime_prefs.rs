// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! v0.2.106 (owner ruling 2026-11-11) — the GUI side of "the hub manages how
//! long the local model server keeps a model loaded"; v0.2.111 (llama.cpp)
//! adds which models it keeps loaded for good.
//!
//! * Preferences → **Local model unloading**: one machine-wide idle time in
//!   `app_state[local_models.idle_unload]`, or `never`. The hub
//!   (`vct_hub::local_models_lifetime`) reads it on every check (every 5–30 s), so
//!   a change takes effect on the hub's next check — no project refresh, no
//!   MCP restart.
//! * Preferences → **Keep loaded**: the models the hub never unloads for
//!   being idle and loads once the server is up, in
//!   `app_state[local_models.keep_loaded]` (VCO model ids). The hub reads it
//!   on every check too. `VCO_OLLAMA_KEEP_ALIVE` is retired (it used to be
//!   the way to keep a model loaded for good): the server's own idle timer is
//!   off and no caller sends a keep-alive any more, so the list is the one
//!   home of that choice.
//! * Services → **Local models**: the hub's list of loaded models (who
//!   holds each one, when the hub will unload it) and its "Unload now"
//!   route. Both go through the hub, never to the server directly, so the
//!   list and the unloader share one tracker.
//!
//! The parser, the bounds, the keys and the model table live in
//! `vct_launcher_core::services::local_models_lifetime` and
//! `vct_launcher_core::services::local_models_keep_loaded` — the hub resolves
//! with the same code, so a value these commands accept is one the hub
//! honours.

use serde::Serialize;
use serde_json::Value;
use tauri::{command, State};

use crate::db::Db;
use vct_launcher_core::services::local_models_keep_loaded as keep;
use vct_launcher_core::services::local_models_keep_loaded::RegistryModel;
use vct_launcher_core::services::local_models_lifetime as lt;

/// What the Preferences field shows.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct OllamaIdleState {
    /// The stored value (`None` = no row: the default applies).
    pub stored: Option<String>,
    /// The idle time the hub uses, e.g. `"10m"` (`"0"` = as soon as idle),
    /// or `"never"`: it unloads nothing for being idle.
    pub effective: String,
    /// [`Self::effective`] in seconds; `None` when it is `"never"`.
    pub effective_secs: Option<u64>,
    /// A stored value the hub cannot honour (hand-edited row): the default
    /// applies and the GUI says so.
    pub stored_invalid: bool,
    pub default_idle: String,
    pub max_idle: String,
}

fn state_from(db: &Db) -> OllamaIdleState {
    let idle = lt::idle_from_db(db);
    let table = lt::table();
    OllamaIdleState {
        stored: idle.stored.clone(),
        effective: lt::format_idle(idle.secs),
        effective_secs: idle.secs,
        stored_invalid: idle.stored_invalid,
        default_idle: lt::format_secs(table.default_idle_secs),
        max_idle: lt::format_secs(table.max_idle_secs),
    }
}

/// Free-function core of [`get_ollama_idle_unload`].
pub fn ollama_idle_state(db: &Db) -> OllamaIdleState {
    state_from(db)
}

/// Validate and store the idle time (`None` = back to the default).
/// Refuses what the hub could not honour rather than storing a value that
/// silently falls back.
pub fn set_ollama_idle_with_db(db: &Db, value: Option<&str>) -> Result<OllamaIdleState, String> {
    match value.map(str::trim).filter(|v| !v.is_empty()) {
        None => {
            db.app_state_delete(lt::IDLE_APP_STATE_KEY)?;
        }
        Some(v) => {
            let (normalised, _) = lt::validate_idle(v)?;
            db.app_state_set(lt::IDLE_APP_STATE_KEY, &normalised)?;
        }
    }
    Ok(ollama_idle_state(db))
}

/// What the Preferences **Keep loaded** control shows.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct KeepLoadedState {
    /// The models on the list, as VCO names them (model ids), sorted.
    pub models: Vec<String>,
    /// Every model VCO's local model server serves — the control's options.
    pub registry: Vec<RegistryModel>,
    /// Stored ids the model table does not list: ignored by the hub.
    pub unknown: Vec<String>,
    /// The stored value is not a list of model ids (hand-edited row): the
    /// list is empty and the GUI says so.
    pub stored_invalid: bool,
}

fn keep_loaded_from(setting: keep::KeepLoadedSetting) -> KeepLoadedState {
    KeepLoadedState {
        models: setting.models,
        registry: keep::registry().to_vec(),
        unknown: setting.unknown,
        stored_invalid: setting.stored_invalid,
    }
}

/// Free-function core of [`get_local_models_keep_loaded`].
pub fn local_models_keep_loaded_state(db: &Db) -> KeepLoadedState {
    keep_loaded_from(keep::from_db(db))
}

/// Validate and store the Keep loaded list (`None` or empty = clear it).
/// Refuses an id the hub could not honour rather than storing one the hub
/// would silently ignore.
pub fn set_local_models_keep_loaded_with_db(
    db: &Db,
    models: Option<&[String]>,
) -> Result<KeepLoadedState, String> {
    keep::set(db, models)?;
    Ok(local_models_keep_loaded_state(db))
}

#[command]
pub async fn get_ollama_idle_unload(db: State<'_, Db>) -> Result<OllamaIdleState, String> {
    Ok(ollama_idle_state(&db))
}

/// `value` empty or `null` = use the default again.
#[command]
pub async fn set_ollama_idle_unload(
    value: Option<String>,
    db: State<'_, Db>,
) -> Result<OllamaIdleState, String> {
    set_ollama_idle_with_db(&db, value.as_deref())
}

/// The Keep loaded list and the models that can be on it (hub route:
/// nothing — the list is `app_state`, which the hub reads on every check).
#[command]
pub async fn get_local_models_keep_loaded(db: State<'_, Db>) -> Result<KeepLoadedState, String> {
    Ok(local_models_keep_loaded_state(&db))
}

/// `models` `null` or empty = keep nothing loaded for good.
#[command]
pub async fn set_local_models_keep_loaded(
    models: Option<Vec<String>>,
    db: State<'_, Db>,
) -> Result<KeepLoadedState, String> {
    set_local_models_keep_loaded_with_db(&db, models.as_deref())
}

/// The hub's list of loaded local models (`GET /api/v1/ollama/models` — the route id is kept).
#[command]
pub async fn ollama_models_status() -> Result<Value, String> {
    crate::commands::hub_proxy::hub_get("/ollama/models").await
}

/// Unload one model now (`POST /api/v1/ollama/models/unload`).
#[command]
pub async fn ollama_unload_model(model: String) -> Result<Value, String> {
    let model = model.trim().to_string();
    if model.is_empty() {
        return Err("name the model to unload".into());
    }
    crate::commands::hub_proxy::hub_post(
        "/ollama/models/unload",
        &serde_json::json!({ "model": model }),
    )
    .await
}

/// The local model server's model listing path (OpenAI shape — the llama.cpp
/// router AND an adopted Ollama answer it). MUST MATCH
/// `vco_lib/local_model_server/llamacpp.py` `MODELS_LIST_PATH`.
const LOCAL_MODELS_LIST_PATH: &str = "/v1/models";

/// What [`list_local_models`] answers: the base URL it asked and the
/// server's `/v1/models` body as is.
#[derive(Debug, Serialize)]
pub struct LocalModelsListing {
    pub url: String,
    pub data: Value,
}

/// Preferences' local-model pickers: `GET /v1/models` at the machine's
/// `local_models` endpoint row (v0.2.111 NETX). The request is made HERE, not
/// in the webview, because the server answers 401 without its API key — the
/// key stays in Rust (`vct_launcher_core::services::local_models_key`), and
/// the URL comes from the row, never from the caller, so the key is only ever
/// sent to the configured server.
#[command]
pub async fn list_local_models() -> Result<LocalModelsListing, String> {
    use vct_launcher_core::services::service_endpoints::{machine_url_from_disk, CoreService};
    let base = machine_url_from_disk(CoreService::LocalModels)
        .trim_end_matches('/')
        .to_string();
    list_local_models_at(&base).await
}

async fn list_local_models_at(base: &str) -> Result<LocalModelsListing, String> {
    let url = format!("{base}{LOCAL_MODELS_LIST_PATH}");
    let client = vct_launcher_core::services::loopback_http::client_for(
        &url,
        std::time::Duration::from_secs(10),
    )?;
    let resp = vct_launcher_core::services::probe_http::get(&client, &url)?
        .send()
        .await
        .map_err(|e| format!("GET {url}: {e}"))?;
    if !resp.status().is_success() {
        return Err(format!("HTTP {}", resp.status().as_u16()));
    }
    let data = resp
        .json::<Value>()
        .await
        .map_err(|e| format!("GET {url}: unreadable reply: {e}"))?;
    Ok(LocalModelsListing {
        url: base.to_string(),
        data,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    /// v0.2.111 NETX: the picker's listing carries the server's key; a server
    /// that demands it (as b13043 does) answers, and without a readable key
    /// nothing is sent.
    #[tokio::test]
    async fn the_local_model_listing_is_asked_with_the_key() {
        use std::io::{Read, Write};
        let key = vct_launcher_core::test_env::install_local_models_test_key();
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        // H1: path alone no longer authorizes a listing. The fake listener is
        // VCO's own managed endpoint row, exactly as the production command
        // resolves before it calls list_local_models_at.
        let _state = vct_launcher_core::test_env::state_dir_guard();
        let db = Db::open().unwrap();
        db.service_endpoint_seed_for_tests(
            &vct_launcher_core::db::service_endpoints::ServiceEndpointRow::new(
                "local_models",
                vct_launcher_core::db::service_endpoints::EndpointMode::VcoManaged,
                &addr.ip().to_string(),
                addr.port(),
            ),
        )
        .unwrap();
        let want = format!("authorization: bearer {}", key.to_ascii_lowercase());
        std::thread::spawn(move || {
            for mut s in listener.incoming().flatten() {
                let mut buf = [0u8; 4096];
                let n = s.read(&mut buf).unwrap_or(0);
                let req = String::from_utf8_lossy(&buf[..n]).to_ascii_lowercase();
                let (status, body) = if req.contains(&want) {
                    ("200 OK", r#"{"data":[{"id":"qwen3.5-9b"}]}"#)
                } else {
                    (
                        "401 Unauthorized",
                        r#"{"error":{"message":"Invalid API Key"}}"#,
                    )
                };
                let _ = write!(
                    s,
                    "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
            }
        });
        let base = format!("http://{addr}");
        let got = list_local_models_at(&base).await.unwrap();
        assert_eq!(got.url, base);
        assert_eq!(got.data["data"][0]["id"], "qwen3.5-9b");
    }

    #[test]
    fn unset_reports_the_default() {
        let db = Db::open_in_memory().unwrap();
        let st = state_from(&db);
        assert_eq!(st.stored, None);
        assert_eq!(st.effective, "10m");
        assert_eq!(st.effective_secs, Some(600));
        assert_eq!(st.default_idle, "10m");
        assert_eq!(st.max_idle, "30m");
    }

    /// Round trip: what the command stores is what the hub resolves.
    #[test]
    fn set_round_trips_through_the_hub_resolver() {
        let db = Db::open_in_memory().unwrap();
        let st = set_ollama_idle_with_db(&db, Some(" 120 ")).unwrap();
        assert_eq!(st.stored.as_deref(), Some("2m"), "stored normalised");
        assert_eq!(st.effective_secs, Some(120));
        assert_eq!(
            lt::idle_from_db(&db).secs,
            Some(120),
            "the hub reads the same value"
        );
        let st = set_ollama_idle_with_db(&db, Some("0")).unwrap();
        assert_eq!(st.effective, "0");
    }

    /// "never" is a choice the field offers: stored as `never`, and the hub
    /// does not fall back to the default for it.
    #[test]
    fn never_round_trips_through_the_hub_resolver() {
        let db = Db::open_in_memory().unwrap();
        let st = set_ollama_idle_with_db(&db, Some(" never ")).unwrap();
        assert_eq!(st.stored.as_deref(), Some("never"));
        let hub = lt::idle_from_db(&db);
        assert!(
            !hub.stored_invalid,
            "the hub must not fall back to the default for never"
        );
    }

    /// What "never" means to the hub: no idle time at all.
    #[test]
    fn never_means_no_idle_time() {
        let db = Db::open_in_memory().unwrap();
        let st = set_ollama_idle_with_db(&db, Some(" never ")).unwrap();
        assert_eq!((st.effective.as_str(), st.effective_secs), ("never", None));
        assert!(lt::idle_from_db(&db).secs.is_none());
    }

    #[test]
    fn invalid_or_too_long_values_are_refused_and_leave_the_row_alone() {
        let db = Db::open_in_memory().unwrap();
        set_ollama_idle_with_db(&db, Some("5m")).unwrap();
        for bad in ["-1", "forever", "31m", "1.5m"] {
            assert!(set_ollama_idle_with_db(&db, Some(bad)).is_err(), "{bad}");
        }
        assert_eq!(lt::idle_from_db(&db).secs, Some(300));
    }

    #[test]
    fn clearing_returns_to_the_default() {
        let db = Db::open_in_memory().unwrap();
        set_ollama_idle_with_db(&db, Some("30m")).unwrap();
        let st = set_ollama_idle_with_db(&db, None).unwrap();
        assert_eq!((st.stored.clone(), st.effective_secs), (None, Some(600)));
        let st = set_ollama_idle_with_db(&db, Some("  ")).unwrap();
        assert_eq!(st.stored, None);
    }

    #[test]
    fn a_hand_edited_row_is_flagged_not_honoured() {
        let db = Db::open_in_memory().unwrap();
        db.app_state_set(lt::IDLE_APP_STATE_KEY, "sometime")
            .unwrap();
        let st = state_from(&db);
        assert!(st.stored_invalid);
        assert_eq!(st.effective_secs, Some(600));
    }

    const QWEN: &str = "qwen3-embedding:0.6b";
    const JINA: &str = "unclemusclez/jina-embeddings-v2-base-code:latest";

    #[test]
    fn an_empty_list_offers_every_served_model() {
        let db = Db::open_in_memory().unwrap();
        let st = local_models_keep_loaded_state(&db);
        assert!(st.models.is_empty() && st.unknown.is_empty() && !st.stored_invalid);
        let ids: Vec<&str> = st.registry.iter().map(|m| m.id.as_str()).collect();
        assert!(
            ids.contains(&QWEN) && ids.contains(&JINA) && ids.contains(&"qwen3.5:9b"),
            "{ids:?}"
        );
    }

    /// Round trip: what the command stores is the list the hub reads, by
    /// VCO id, and the hub reaches the router by the served name.
    #[test]
    fn the_list_round_trips_through_the_hub_reader() {
        let db = Db::open_in_memory().unwrap();
        let st = set_local_models_keep_loaded_with_db(
            &db,
            Some(&[JINA.to_string(), QWEN.to_string(), JINA.to_string()]),
        )
        .unwrap();
        assert_eq!(
            st.models,
            vec![QWEN.to_string(), JINA.to_string()],
            "sorted, without repeats"
        );
        assert_eq!(
            keep::from_db(&db).served_names(),
            vec![
                "jina-embeddings-v2-base-code".to_string(),
                "qwen3-embedding-0.6b".to_string()
            ]
        );
        let cleared = set_local_models_keep_loaded_with_db(&db, None).unwrap();
        assert!(cleared.models.is_empty());
        assert!(
            db.app_state_get(keep::APP_STATE_KEY).unwrap().is_none(),
            "clearing removes the row"
        );
        set_local_models_keep_loaded_with_db(&db, Some(&[QWEN.to_string()])).unwrap();
        set_local_models_keep_loaded_with_db(&db, Some(&[])).unwrap();
        assert!(
            db.app_state_get(keep::APP_STATE_KEY).unwrap().is_none(),
            "an empty list removes the row"
        );
    }

    #[test]
    fn a_list_the_hub_could_not_honour_is_refused_and_leaves_the_row_alone() {
        let db = Db::open_in_memory().unwrap();
        set_local_models_keep_loaded_with_db(&db, Some(&[QWEN.to_string()])).unwrap();
        let unknown =
            set_local_models_keep_loaded_with_db(&db, Some(&["no-such-model".into()])).unwrap_err();
        assert!(unknown.contains("not a model"), "{unknown}");
        // The shipped table has no row the pinned build cannot load, so this
        // path cannot reach the "cannot be loaded" refusal; `keep::set` goes
        // through `keep::validate`, whose refusal of such a row is covered
        // against a synthetic row by
        // `local_models_keep_loaded::tests::validate_refuses_what_the_hub_could_not_honour`.
        assert_eq!(keep::from_db(&db).models, vec![QWEN.to_string()]);
    }

    /// A row a release removed from the table (or a hand-edited one) is
    /// reported, not silently dropped.
    #[test]
    fn an_id_the_table_does_not_list_is_reported_as_unknown() {
        let db = Db::open_in_memory().unwrap();
        db.app_state_set(keep::APP_STATE_KEY, &format!("[\"{QWEN}\",\"gone-model\"]"))
            .unwrap();
        let st = local_models_keep_loaded_state(&db);
        assert_eq!(st.models, vec![QWEN.to_string()]);
        assert_eq!(st.unknown, vec!["gone-model".to_string()]);
        assert!(!st.stored_invalid);
        db.app_state_set(keep::APP_STATE_KEY, "not a list").unwrap();
        let bad = local_models_keep_loaded_state(&db);
        assert!(bad.stored_invalid && bad.models.is_empty());
    }

    /// The field must be able to offer every model the table says the pinned
    /// build can load, and to grey out one it cannot. The shipped table has
    /// no such row today (arctic's GGUF loads since P3, 2026-12-14), so the
    /// grey-out is checked on a synthetic row: the control disables a box on
    /// `registry[].loads_on_pinned_build == false`, the field as serialised.
    #[test]
    fn the_options_say_which_model_the_build_cannot_load() {
        let db = Db::open_in_memory().unwrap();
        let shipped = local_models_keep_loaded_state(&db).registry;
        assert!(
            shipped.iter().all(|m| m.loads_on_pinned_build),
            "every shipped row loads: {shipped:?}"
        );
        assert!(shipped.len() >= 2);
        assert!(
            shipped
                .iter()
                .any(|m| m.id == "snowflake-arctic-embed2:latest"),
            "arctic is offered"
        );

        let mut registry = shipped.clone();
        registry.push(RegistryModel {
            id: "an-unloadable-model:latest".into(),
            served_as: "an-unloadable-model".into(),
            role: "embed".into(),
            loads_on_pinned_build: false,
            size_bytes: 0,
        });
        let st = KeepLoadedState {
            models: vec![],
            registry,
            unknown: vec![],
            stored_invalid: false,
        };
        let wire = serde_json::to_value(&st).unwrap();
        let options = wire["registry"].as_array().expect("the options");
        let loads = |id: &str| {
            options.iter().find(|m| m["id"] == id).expect(id)["loads_on_pinned_build"]
                .as_bool()
                .expect("a bool")
        };
        assert!(
            !loads("an-unloadable-model:latest"),
            "the GUI greys this one out"
        );
        assert!(loads(QWEN) && loads(JINA), "and offers the rest");
    }
}
