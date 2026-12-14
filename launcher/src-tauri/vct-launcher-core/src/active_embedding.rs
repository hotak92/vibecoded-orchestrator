// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

//! The machine-global ACTIVE_EMBEDDING profile — the Rust home shared by the
//! hub (`config_api`), the launcher (`project_env_settings`) and the RL
//! scoring default (`rl_scoring_default`, which needs the active profile to
//! know whether a trained model is bundled for it).
//!
//! Until v0.2.106 the hub and the launcher each carried a copy of this
//! resolution (the hub crate could not reach the launcher crate's). It moved
//! here when a third Rust caller appeared.
//!
//! Order (must match the Python `config_projection.py::
//! _resolve_active_embedding_cascade`):
//!
//!   1. `app_state[embedding.active_profile]` (Preferences → Embedding
//!      profile), then the hardware-pick derive
//!      (`app_state[default_text_embedding]` mapped by
//!      [`active_profile_for_model`]);
//!   2. `"qwen3"`.
//!
//! Soft-fail: every DB read is best-effort.

use crate::db::Db;

/// `app_state` key of the ONE global embedding profile.
pub const APP_STATE_KEY_ACTIVE_EMBEDDING: &str = "embedding.active_profile";
/// `app_state` key of the hardware-picked default TEXT embedding model id.
pub const APP_STATE_KEY_DEFAULT_TEXT_EMBEDDING: &str = "default_text_embedding";
/// Final fallback profile.
pub const DEFAULT_ACTIVE_EMBEDDING: &str = "qwen3";

/// TEXT model id → ACTIVE_EMBEDDING profile.
///
/// MUST match (drift re-introduces v0.2.68 Defect D):
///   * `vco_lib/launcher_db_reader.py::_TEXT_MODEL_ACTIVE_EMBEDDING`
///   * `install.py::_TEXT_MODEL_ACTIVE_EMBEDDING`
pub fn active_profile_for_model(model_id: &str) -> Option<&'static str> {
    match model_id.trim() {
        "qwen3-embedding:0.6b" => Some("qwen3"),
        "snowflake-arctic-embed2:latest" => Some("arctic"),
        "openai-text-embedding-3-small" => Some("openai"),
        "text-embedding-3-small" => Some("openai"),
        _ => None,
    }
}

/// The machine-global leg over an injected `app_state` lookup: the profile
/// key, else the mapped hardware pick. The ONE rule behind both
/// [`global_active_embedding`] (a held `Db`) and
/// [`active_embedding_from_disk`] (no `Db` handle).
fn global_active_embedding_with(get: impl Fn(&str) -> Option<String>) -> Option<String> {
    get(APP_STATE_KEY_ACTIVE_EMBEDDING)
        .filter(|s| !s.is_empty())
        .or_else(|| {
            get(APP_STATE_KEY_DEFAULT_TEXT_EMBEDDING)
                .and_then(|model_id| active_profile_for_model(&model_id))
                .map(|p| p.to_string())
        })
}

/// The machine-global leg: the profile key, else the mapped hardware pick.
pub fn global_active_embedding(db: &Db) -> Option<String> {
    global_active_embedding_with(|key| db.app_state_get(key).ok().flatten())
}

/// The ONE active-embedding resolution (one global profile for every project).
pub fn resolve_active_embedding(db: &Db) -> String {
    global_active_embedding(db).unwrap_or_else(|| DEFAULT_ACTIVE_EMBEDDING.to_string())
}

/// [`resolve_active_embedding`] for code that holds no `Db` handle — the
/// manifest placeholder `{active_embedding}` (v0.2.111), resolved when a
/// module container is spawned. Opens `launcher.db` read-only; a missing or
/// unreadable file falls through to the default, as an empty table does.
pub fn active_embedding_from_disk() -> String {
    use rusqlite::{Connection, OpenFlags};
    let path = crate::db::db_path();
    let conn = if path.is_file() {
        Connection::open_with_flags(
            &path,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )
        .map_err(|e| {
            tracing::warn!(
                path = %path.display(),
                error = %e,
                "[active_embedding] launcher.db unreadable; using the default profile"
            )
        })
        .ok()
    } else {
        None
    };
    let get = |key: &str| -> Option<String> {
        conn.as_ref()?
            .query_row("SELECT value FROM app_state WHERE key = ?1", [key], |r| {
                r.get(0)
            })
            .ok()
    };
    global_active_embedding_with(get).unwrap_or_else(|| DEFAULT_ACTIVE_EMBEDDING.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The disk reader follows the same rule as the `Db` reader: the profile
    /// key, else the mapped hardware pick, else the default.
    #[test]
    fn the_disk_reader_follows_the_db_rule() {
        let _state = crate::test_env::state_dir_guard_with(&[]);
        assert_eq!(
            active_embedding_from_disk(),
            DEFAULT_ACTIVE_EMBEDDING,
            "no launcher.db yet"
        );
        let db = Db::open().expect("open launcher.db in the scratch state dir");
        assert_eq!(
            active_embedding_from_disk(),
            DEFAULT_ACTIVE_EMBEDDING,
            "empty app_state"
        );
        db.app_state_set(
            APP_STATE_KEY_DEFAULT_TEXT_EMBEDDING,
            "snowflake-arctic-embed2:latest",
        )
        .unwrap();
        assert_eq!(
            active_embedding_from_disk(),
            "arctic",
            "the hardware pick, mapped"
        );
        db.app_state_set(APP_STATE_KEY_ACTIVE_EMBEDDING, "qwen3")
            .unwrap();
        assert_eq!(
            active_embedding_from_disk(),
            "qwen3",
            "the profile key wins"
        );
        assert_eq!(active_embedding_from_disk(), resolve_active_embedding(&db));
    }
}
