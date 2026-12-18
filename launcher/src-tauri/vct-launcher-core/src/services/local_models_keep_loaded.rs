// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! Which local models stay loaded — the **Keep loaded** list (v0.2.111, the
//! llama.cpp migration; owner 2026-12-11: "it is the keep-alive").
//!
//! The hub owns unloading (`vct_hub::local_models_lifetime`) and is the only one
//! that knows this list. One machine-wide list in
//! `app_state[local_models.keep_loaded]` names the models the hub:
//!
//! * never unloads for being idle, whatever the idle time says;
//! * asks the server to load ONCE each time the server comes up, so a listed
//!   model is really resident and not merely exempt.
//!
//! The list stores VCO's model ids — the `id` column of
//! `vco_lib/local_model_server/model_registry.toml`, the names every
//! Preferences model list shows — while the router lists a model under its
//! `served_as`. This module reads the SAME committed table for that mapping
//! (A>B>C option B: the hub's poll loop cannot spawn Python on every tick,
//! and the launcher must list the choices without one). It is compiled in
//! like the lifetime table beside it; `vco_lib/local_model_server/registry.py`
//! stays the validating reader every Python caller goes through.
//!
//! What the module shares with the hub and the launcher:
//!
//! * [`registry`] — the table's rows as the list needs them;
//! * [`resolve`] / [`from_db`] — the list in force, and the stored ids the
//!   table does not list (ignored by the hub, shown by the Preferences field);
//! * [`validate`] / [`encode`] / [`set`] — what the Preferences field may
//!   store, so a value it accepts is one the hub honours.

use std::sync::OnceLock;

use serde::Serialize;

use crate::db::Db;

/// `app_state` key holding the list: a JSON array of VCO model ids.
pub const APP_STATE_KEY: &str = "local_models.keep_loaded";

/// MUST be the file `vco_lib/local_model_server/registry.py` reads (`REGISTRY_PATH`).
const REGISTRY_TOML: &str =
    include_str!("../../../../../vco_lib/local_model_server/model_registry.toml");

/// One row of VCO's model table, as the keep-loaded list needs it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct RegistryModel {
    /// VCO's model id — what the list stores.
    pub id: String,
    /// The name the router lists and loads the model under.
    pub served_as: String,
    /// `embed` or `chat`.
    pub role: String,
    /// `false` on a row the pinned llama.cpp build is known not to load.
    pub loads_on_pinned_build: bool,
    /// The model file's size in bytes: its first source's (every source of a
    /// row is the same model; 0 when the row does not say).
    pub size_bytes: u64,
}

fn row_string(row: &toml::Table, key: &str, id: &str) -> Result<String, String> {
    row.get(key)
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
        .ok_or_else(|| format!("model_registry.toml: row {id:?}: `{key}` missing or not a string"))
}

fn parse_registry(text: &str) -> Result<Vec<RegistryModel>, String> {
    let doc: toml::Table = text
        .parse()
        .map_err(|e| format!("model_registry.toml: {e}"))?;
    let rows = doc
        .get("model")
        .and_then(|v| v.as_array())
        .ok_or_else(|| "model_registry.toml: no [[model]] rows".to_string())?;
    let mut out = Vec::with_capacity(rows.len());
    for row in rows {
        let table = row
            .as_table()
            .ok_or_else(|| "model_registry.toml: a [[model]] row is not a table".to_string())?;
        let id = row_string(table, "id", "?")?;
        let loads = match table.get("loads_on_pinned_build") {
            None => true,
            Some(v) => v.as_bool().ok_or_else(|| {
                format!(
                    "model_registry.toml: row {id:?}: loads_on_pinned_build must be true or false"
                )
            })?,
        };
        let size_bytes = table
            .get("sources")
            .and_then(|v| v.as_array())
            .and_then(|sources| sources.first())
            .and_then(|first| first.as_table())
            .and_then(|first| first.get("size_bytes"))
            .and_then(|v| v.as_integer())
            .filter(|n| *n >= 0)
            .unwrap_or(0) as u64;
        out.push(RegistryModel {
            id: id.clone(),
            served_as: row_string(table, "served_as", &id)?,
            role: row_string(table, "role", &id)?,
            loads_on_pinned_build: loads,
            size_bytes,
        });
    }
    no_duplicates(&out, "id", |m| &m.id)?;
    no_duplicates(&out, "served_as", |m| &m.served_as)?;
    Ok(out)
}

/// Two rows may not claim one id, nor one router name (the Python reader
/// refuses both).
fn no_duplicates(
    models: &[RegistryModel],
    what: &str,
    pick: impl Fn(&RegistryModel) -> &str,
) -> Result<(), String> {
    let mut seen = std::collections::HashSet::new();
    for m in models {
        if !seen.insert(pick(m)) {
            return Err(format!(
                "model_registry.toml: {what} {:?} is claimed by two rows",
                pick(m)
            ));
        }
    }
    Ok(())
}

/// The compiled-in table. The file ships in the same checkout and its rows
/// are pinned by tests, so a parse failure is a build defect, not a runtime
/// condition.
pub fn registry() -> &'static [RegistryModel] {
    static ROWS: OnceLock<Vec<RegistryModel>> = OnceLock::new();
    ROWS.get_or_init(|| {
        parse_registry(REGISTRY_TOML).expect("vco_lib/local_model_server/model_registry.toml")
    })
}

/// The table's row for a VCO model id.
pub fn registry_model(id: &str) -> Option<&'static RegistryModel> {
    registry().iter().find(|m| m.id == id)
}

/// The list in force: the models on it, and what is wrong with the stored row.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct KeepLoadedSetting {
    /// The listed models the table knows, as VCO ids, sorted.
    pub models: Vec<String>,
    /// Stored ids the table does not list (a hand-edited row, or a row a
    /// release removed). The hub ignores them; the Preferences field shows them.
    pub unknown: Vec<String>,
    /// `true` when the stored value is not a JSON array of strings: the list
    /// is then empty.
    pub stored_invalid: bool,
}

impl KeepLoadedSetting {
    /// [`models`](Self::models) as the names the router lists them under, sorted.
    pub fn served_names(&self) -> Vec<String> {
        let mut names: Vec<String> = self
            .models
            .iter()
            .filter_map(|id| registry_model(id).map(|m| m.served_as.clone()))
            .collect();
        names.sort();
        names
    }
}

/// Sorted, without repeats — the one order the list is stored in.
fn sorted_unique(ids: impl IntoIterator<Item = String>) -> Vec<String> {
    let mut out: Vec<String> = ids.into_iter().collect();
    out.sort();
    out.dedup();
    out
}

/// The JSON array the list is stored as.
pub fn encode(ids: &[String]) -> String {
    serde_json::to_string(&sorted_unique(ids.iter().cloned()))
        .expect("a list of strings serialises")
}

/// The ids in a stored value (sorted, without repeats).
pub fn parse(raw: &str) -> Result<Vec<String>, String> {
    let value: serde_json::Value =
        serde_json::from_str(raw).map_err(|e| format!("not a JSON list of model ids ({e})"))?;
    let items = value
        .as_array()
        .ok_or_else(|| "not a JSON list of model ids".to_string())?;
    let mut ids = Vec::with_capacity(items.len());
    for item in items {
        let id = item
            .as_str()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .ok_or_else(|| "not a JSON list of model ids".to_string())?;
        ids.push(id.to_string());
    }
    Ok(sorted_unique(ids))
}

/// Resolve the list from a stored value (`None` = no row: nothing is kept loaded).
pub fn resolve(stored: Option<&str>) -> KeepLoadedSetting {
    let Some(raw) = stored.map(str::trim).filter(|s| !s.is_empty()) else {
        return KeepLoadedSetting::default();
    };
    let Ok(ids) = parse(raw) else {
        return KeepLoadedSetting {
            stored_invalid: true,
            ..Default::default()
        };
    };
    let (models, unknown): (Vec<String>, Vec<String>) =
        ids.into_iter().partition(|id| registry_model(id).is_some());
    KeepLoadedSetting {
        models,
        unknown,
        stored_invalid: false,
    }
}

/// [`resolve`] reading launcher.db. Poison-tolerant (the hub's task calls it
/// on every tick).
pub fn from_db(db: &Db) -> KeepLoadedSetting {
    resolve(db.app_state_get_nonpanicking(APP_STATE_KEY).as_deref())
}

/// What the Preferences field may store: every id must be a model VCO's
/// table serves, and one the pinned llama.cpp build can load. Returns the
/// ids to store (sorted, without repeats).
pub fn validate(ids: &[String]) -> Result<Vec<String>, String> {
    validate_with(registry(), ids)
}

/// [`validate`] against the given table rows instead of the compiled-in one
/// (tests use it to reach a row the shipped table does not have).
pub fn validate_with(rows: &[RegistryModel], ids: &[String]) -> Result<Vec<String>, String> {
    let mut out = Vec::with_capacity(ids.len());
    for id in ids {
        let id = id.trim();
        let Some(row) = rows.iter().find(|m| m.id == id) else {
            return Err(format!(
                "{id:?} is not a model VCO's local model server serves"
            ));
        };
        if !row.loads_on_pinned_build {
            return Err(format!(
                "{id} cannot be loaded by the llama.cpp build VCO runs (VCO's model table records it), \
                 so keeping it loaded is not possible"
            ));
        }
        out.push(id.to_string());
    }
    Ok(sorted_unique(out))
}

/// Validate and store the list (`None` or an empty list = clear the row).
pub fn set(db: &Db, ids: Option<&[String]>) -> Result<(), String> {
    let ids = validate(ids.unwrap_or(&[]))?;
    if ids.is_empty() {
        db.app_state_delete(APP_STATE_KEY)?;
    } else {
        db.app_state_set(APP_STATE_KEY, &encode(&ids))?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    const QWEN: &str = "qwen3-embedding:0.6b";
    const JINA: &str = "unclemusclez/jina-embeddings-v2-base-code:latest";
    const ARCTIC: &str = "snowflake-arctic-embed2:latest";

    /// The Rust reader sees the rows the Python renderer wrote into the
    /// committed router preset: every section header of
    /// `infrastructure/local-models.ini` is a `served_as`, and there are no others.
    #[test]
    fn the_compiled_in_table_matches_the_committed_router_preset() {
        const PRESET: &str = include_str!("../../../../../infrastructure/local-models.ini");
        let mut sections: Vec<String> = PRESET
            .lines()
            .filter(|l| l.starts_with('[') && *l != "[*]")
            .map(|l| l.trim_matches(&['[', ']'][..]).to_string())
            .collect();
        sections.sort();
        let mut served: Vec<String> = registry().iter().map(|m| m.served_as.clone()).collect();
        served.sort();
        assert_eq!(
            served, sections,
            "the Rust table reader and the Python preset renderer disagree"
        );
    }

    #[test]
    fn the_shipped_rows_are_read_with_their_columns() {
        let qwen = registry_model(QWEN).expect("the embedder VCO's KG uses");
        assert_eq!(qwen.served_as, "qwen3-embedding-0.6b");
        assert_eq!(qwen.role, "embed");
        assert!(qwen.loads_on_pinned_build);
        assert_eq!(qwen.size_bytes, 639_150_592);
        let chat = registry_model("qwen3.5:9b").expect("the summary model");
        assert_eq!(
            (chat.served_as.as_str(), chat.role.as_str()),
            ("qwen3.5-9b", "chat")
        );
        // arctic used to be the row the pinned build could not load (the Ollama
        // blob); its Hugging Face GGUF loads (P3, 2026-12-14), so the flag is gone.
        let arctic = registry_model(ARCTIC).expect("the arctic row");
        assert!(arctic.loads_on_pinned_build);
        assert_eq!(
            (arctic.served_as.as_str(), arctic.role.as_str()),
            ("snowflake-arctic-embed2", "embed")
        );
        assert_eq!(arctic.size_bytes, 1_157_672_160);
        let unloadable: Vec<&str> = registry()
            .iter()
            .filter(|m| !m.loads_on_pinned_build)
            .map(|m| m.id.as_str())
            .collect();
        assert!(
            unloadable.is_empty(),
            "every shipped row loads on the pinned build: {unloadable:?}"
        );
        assert!(
            registry_model("qwen3-embedding-0.6b").is_none(),
            "a served name is not a VCO id"
        );
    }

    /// A row the pinned build cannot load — the shipped table has none, so the
    /// refusal of one is tested against a synthetic row.
    fn unloadable_row() -> RegistryModel {
        RegistryModel {
            id: "an-unloadable-model:latest".into(),
            served_as: "an-unloadable-model".into(),
            role: "embed".into(),
            loads_on_pinned_build: false,
            size_bytes: 0,
        }
    }

    #[test]
    fn a_malformed_table_is_refused() {
        assert!(parse_registry("").is_err());
        assert!(
            parse_registry("[[model]]\nrole = \"embed\"\n").is_err(),
            "no id, no served_as"
        );
        assert!(parse_registry(&format!("[[model]]\nid = \"a\"\nserved_as = \"s\"\nrole = \"embed\"\nloads_on_pinned_build = \"no\"\n")).is_err());
        let twice = "[[model]]\nid = \"a\"\nserved_as = \"s\"\nrole = \"embed\"\n[[model]]\nid = \"b\"\nserved_as = \"s\"\nrole = \"embed\"\n";
        assert!(parse_registry(twice).is_err(), "one served_as for two rows");
    }

    #[test]
    fn the_list_round_trips_sorted_and_without_repeats() {
        assert_eq!(
            encode(&[JINA.into(), QWEN.into(), JINA.into()]),
            format!("[\"{QWEN}\",\"{JINA}\"]")
        );
        assert_eq!(
            parse(&format!("[\"{QWEN}\", \" {JINA} \",\"{QWEN}\"]")).unwrap(),
            vec![QWEN.to_string(), JINA.to_string()]
        );
        for bad in ["", "not json", "{\"a\":1}", "[1]", "[\"\"]"] {
            assert!(parse(bad).is_err(), "{bad:?} must be refused");
        }
    }

    #[test]
    fn resolve_separates_known_unknown_and_invalid() {
        let empty = resolve(None);
        assert_eq!(empty, KeepLoadedSetting::default());
        assert_eq!(resolve(Some("  ")), empty);
        let st = resolve(Some(&format!("[\"{QWEN}\",\"a-model-vco-removed\"]")));
        assert_eq!(st.models, vec![QWEN.to_string()]);
        assert_eq!(st.unknown, vec!["a-model-vco-removed".to_string()]);
        assert!(!st.stored_invalid);
        let bad = resolve(Some("qwen"));
        assert!(bad.stored_invalid && bad.models.is_empty() && bad.unknown.is_empty());
    }

    /// The hub asks the router by `served_as`; an id it does not list contributes nothing.
    #[test]
    fn served_names_come_from_the_table() {
        let st = resolve(Some(&format!("[\"{QWEN}\",\"no-such-model\"]")));
        assert_eq!(st.served_names(), vec!["qwen3-embedding-0.6b".to_string()]);
        assert!(KeepLoadedSetting::default().served_names().is_empty());
    }

    #[test]
    fn validate_refuses_what_the_hub_could_not_honour() {
        assert_eq!(
            validate(&[JINA.into(), QWEN.into()]).unwrap(),
            vec![QWEN.to_string(), JINA.to_string()]
        );
        let unknown = validate(&["no-such-model".into()]).unwrap_err();
        assert!(unknown.contains("not a model"), "{unknown}");
        assert_eq!(
            validate(&[ARCTIC.into()]).unwrap(),
            vec![ARCTIC.to_string()],
            "arctic loads now"
        );
        assert!(validate(&[]).unwrap().is_empty());
        // The unloadable refusal, against a table that records such a row.
        let mut rows = registry().to_vec();
        rows.push(unloadable_row());
        let refused = validate_with(&rows, &[QWEN.into(), unloadable_row().id]).unwrap_err();
        assert!(refused.contains("cannot be loaded"), "{refused}");
        assert_eq!(
            validate_with(&rows, &[QWEN.into()]).unwrap(),
            vec![QWEN.to_string()]
        );
        let unknown = validate_with(&rows, &["no-such-model".into()]).unwrap_err();
        assert!(unknown.contains("not a model"), "{unknown}");
    }

    /// What the command stores is what the hub reads.
    #[test]
    fn set_round_trips_through_the_hub_reader() {
        let db = Db::open_in_memory().unwrap();
        assert_eq!(from_db(&db), KeepLoadedSetting::default());
        set(&db, Some(&[QWEN.into(), JINA.into()])).unwrap();
        let st = from_db(&db);
        assert_eq!(
            st.models,
            vec![QWEN.to_string(), JINA.to_string()],
            "stored sorted"
        );
        assert_eq!(
            st.served_names(),
            vec![
                "jina-embeddings-v2-base-code".to_string(),
                "qwen3-embedding-0.6b".to_string()
            ]
        );
        set(&db, None).unwrap();
        assert_eq!(from_db(&db), KeepLoadedSetting::default(), "cleared");
        set(&db, Some(&[QWEN.into()])).unwrap();
        set(&db, Some(&[])).unwrap();
        assert!(
            db.app_state_get(APP_STATE_KEY).unwrap().is_none(),
            "an empty list removes the row"
        );
        set(&db, Some(&[QWEN.into()])).unwrap();
        assert!(set(&db, Some(&["no-such-model".into()])).is_err());
        assert_eq!(
            from_db(&db).models,
            vec![QWEN.to_string()],
            "a refused change leaves the row alone"
        );
    }

    /// The key the hub and the launcher share is the documented one.
    #[test]
    fn the_app_state_key_is_the_one_the_docs_name() {
        assert_eq!(APP_STATE_KEY, "local_models.keep_loaded");
    }

    /// Parity with the Python reader the model removal uses
    /// (`vco_lib.local_summary_model.parse_keep_loaded`): both decide the
    /// cases of one shared fixture the same way.
    #[test]
    fn resolve_matches_the_shared_parity_fixture() {
        let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../../tests/fixtures/keep_loaded_parity.json");
        let doc: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(&path).expect("parity fixture"))
                .expect("parity fixture parses");
        let cases = doc["cases"].as_array().expect("cases");
        assert!(cases.len() >= 10, "the fixture lost its cases");
        for case in cases {
            let name = case["name"].as_str().expect("name");
            let st = resolve(case["stored"].as_str());
            let mut ids: Vec<String> = st.models.iter().chain(&st.unknown).cloned().collect();
            ids.sort();
            let want: Vec<String> = case["ids"]
                .as_array()
                .expect("ids")
                .iter()
                .map(|v| v.as_str().expect("id").to_string())
                .collect();
            assert_eq!(ids, want, "{name}: ids");
            assert_eq!(
                st.stored_invalid,
                case["invalid"].as_bool().expect("invalid"),
                "{name}: invalid"
            );
        }
    }
}
