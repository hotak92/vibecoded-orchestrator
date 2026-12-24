// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! Retrieval tuning settings — the four score thresholds of KG retrieval
//! verbosity (`score-driven-retrieval-tiers.md`), one set per embedding
//! family.
//!
//! v0.2.22 Item #13 (2026-05-20) introduced the panel; v0.2.114 wired it:
//! the saved values now reach search.
//!
//! ─── Architecture ────────────────────────────────────────────────────
//!
//! Persistence: `<vct_root_dir>/retrieval-tuning.toml`. Atomic write
//! via `*.tmp` + rename. Missing / malformed file → defaults (matches
//! the storage_ux.rs pattern; we don't auto-delete bad files so the
//! user can recover them manually).
//!
//! The file holds TWO sets of the four tiers, because the cosine scores
//! of the two text-embedding families sit at different heights:
//!
//!   * `kg_tier_min` / `kg_tier_single_chunk` / `kg_tier_three_chunks` /
//!     `kg_tier_full` — the default family (qwen3, OpenAI);
//!   * the same four names ending in `_arctic` — the arctic model. A file
//!     written before v0.2.114 has no `_arctic` keys: they read as the
//!     arctic defaults.
//!
//! How a saved value reaches search:
//!
//!   GUI panel → `retrieval_tuning_set` / `_reset` → write TOML
//!     → re-project every registered project's env (the same
//!       `refresh_all_projects_env_with_db` the code-graph floors use)
//!     → `vco_lib/config_projection.py` reads the TOML and writes
//!       `KG_TIER_*` + `KG_TIER_*_ARCTIC` into `.claude/settings.json` env
//!     → Claude Code passes them to the weaviate-kg MCP subprocess of
//!       every new session, where `kg_query_core.resolve_tier_thresholds`
//!       picks the set of the active embedding profile. (The keys are also
//!       in the settings.json watcher's list, so on Linux and macOS a
//!       change asks the running MCPs to reload; Windows has no such
//!       signal.)
//!
//! The hub's `/config` resolver returns the same values
//! (`vct-hub/src/retrieval_tuning_io.rs`); both read the SAME file via the
//! SAME `vct_root_dir()` lookup.
//!
//! The pre-v0.2.114 `code_graph_score_floor` knob is gone: it is
//! superseded by the code-graph post-rerank floor ("Code graph search
//! floors" on the same Preferences page, `VCO_CODE_GRAPH_POST_RERANK_FLOOR`,
//! `commands::codegraph_settings`). An old file that still carries the key
//! reads fine — serde ignores the unknown field — and the next save drops it.
//!
//! ─── Validation invariant ────────────────────────────────────────────
//!
//! In EACH set: `min < single_chunk < three_chunks < full` (strict), and
//! every value in [0.0, 1.0]. `retrieval_tuning_set` refuses (Err) any
//! violation. NO auto-clamp — user data integrity. The Svelte panel performs
//! the same checks client-side, the Python mirror
//! (`vco_lib/project_config.py::validate_retrieval_tuning`) and the CLI
//! scripts do too, but this Rust side is the authoritative gate for the GUI.
//!
//! ─── Defaults ────────────────────────────────────────────────────────
//!
//! MUST match `claude_mcp_servers/weaviate_mcp/kg_query_core.py`
//! (`_TIER_THRESHOLDS` / `_ARCTIC_TIER_THRESHOLDS`), the hub reader and
//! `vco_lib/project_config.py::_RETRIEVAL_TUNING_DEFAULTS`. Pinned by unit
//! tests on every side and by `tests/test_retrieval_tuning_projection.py`.

use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use tauri::command;
use tauri::State;

use crate::db::Db;
use vct_launcher_core::paths::vct_root_dir;

// ─── Defaults ────────────────────────────────────────────────────────────

const DEFAULT_KG_TIER_MIN: f64 = 0.42;
const DEFAULT_KG_TIER_SINGLE_CHUNK: f64 = 0.55;
const DEFAULT_KG_TIER_THREE_CHUNKS: f64 = 0.65;
const DEFAULT_KG_TIER_FULL: f64 = 0.75;

const DEFAULT_KG_TIER_MIN_ARCTIC: f64 = 0.30;
const DEFAULT_KG_TIER_SINGLE_CHUNK_ARCTIC: f64 = 0.45;
const DEFAULT_KG_TIER_THREE_CHUNKS_ARCTIC: f64 = 0.56;
const DEFAULT_KG_TIER_FULL_ARCTIC: f64 = 0.68;

const RETRIEVAL_TUNING_FILENAME: &str = "retrieval-tuning.toml";

/// The substring that marks the arctic text model in an embedding profile
/// or model id (`arctic`, `snowflake-arctic-embed2:latest`). MUST MATCH
/// `kg_query_core._is_arctic_embedding` (case-insensitive substring test);
/// pinned by `tests/test_retrieval_tuning_projection.py`.
pub const ARCTIC_PROFILE_TOKEN: &str = "arctic";

// ─── Wire types ──────────────────────────────────────────────────────────

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct RetrievalTuning {
    /// Default family: below this → discard result entirely (noise).
    pub kg_tier_min: f64,
    /// Default family: above this → render single matched chunk.
    pub kg_tier_single_chunk: f64,
    /// Default family: above this → render matched chunk + 2 neighbours.
    pub kg_tier_three_chunks: f64,
    /// Default family: above this → render whole node (up to 7 chunks).
    pub kg_tier_full: f64,
    /// Arctic model: same four tiers, lower calibration.
    pub kg_tier_min_arctic: f64,
    pub kg_tier_single_chunk_arctic: f64,
    pub kg_tier_three_chunks_arctic: f64,
    pub kg_tier_full_arctic: f64,
}

impl Default for RetrievalTuning {
    fn default() -> Self {
        Self {
            kg_tier_min: DEFAULT_KG_TIER_MIN,
            kg_tier_single_chunk: DEFAULT_KG_TIER_SINGLE_CHUNK,
            kg_tier_three_chunks: DEFAULT_KG_TIER_THREE_CHUNKS,
            kg_tier_full: DEFAULT_KG_TIER_FULL,
            kg_tier_min_arctic: DEFAULT_KG_TIER_MIN_ARCTIC,
            kg_tier_single_chunk_arctic: DEFAULT_KG_TIER_SINGLE_CHUNK_ARCTIC,
            kg_tier_three_chunks_arctic: DEFAULT_KG_TIER_THREE_CHUNKS_ARCTIC,
            kg_tier_full_arctic: DEFAULT_KG_TIER_FULL_ARCTIC,
        }
    }
}

/// Which of the two sets of tiers applies.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum TierProfile {
    /// qwen3 and OpenAI embeddings — the `kg_tier_*` keys.
    Default,
    /// The arctic model — the `kg_tier_*_arctic` keys.
    Arctic,
}

impl TierProfile {
    /// The set of tiers search uses for `embedding` (a profile or a model
    /// id). See [`ARCTIC_PROFILE_TOKEN`].
    pub fn for_embedding(embedding: &str) -> Self {
        if embedding
            .trim()
            .to_lowercase()
            .contains(ARCTIC_PROFILE_TOKEN)
        {
            TierProfile::Arctic
        } else {
            TierProfile::Default
        }
    }
}

/// What the panel shows: the stored values plus which set the active
/// embedding profile uses (the panel edits that set only).
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct RetrievalTuningView {
    /// The machine-global embedding profile (Preferences → Embedding
    /// profile), resolved like the env projection resolves it.
    pub active_embedding: String,
    /// The set of tiers that profile uses.
    pub profile: TierProfile,
    pub tuning: RetrievalTuning,
}

impl RetrievalTuning {
    /// The four tiers of `profile`, as `(field name, value)` in order.
    fn tiers(&self, profile: TierProfile) -> [(&'static str, f64); 4] {
        match profile {
            TierProfile::Default => [
                ("kg_tier_min", self.kg_tier_min),
                ("kg_tier_single_chunk", self.kg_tier_single_chunk),
                ("kg_tier_three_chunks", self.kg_tier_three_chunks),
                ("kg_tier_full", self.kg_tier_full),
            ],
            TierProfile::Arctic => [
                ("kg_tier_min_arctic", self.kg_tier_min_arctic),
                (
                    "kg_tier_single_chunk_arctic",
                    self.kg_tier_single_chunk_arctic,
                ),
                (
                    "kg_tier_three_chunks_arctic",
                    self.kg_tier_three_chunks_arctic,
                ),
                ("kg_tier_full_arctic", self.kg_tier_full_arctic),
            ],
        }
    }

    /// Put `profile`'s four tiers back to their calibrated defaults; the
    /// other set is left as it is.
    pub fn reset_profile(&mut self, profile: TierProfile) {
        let d = RetrievalTuning::default();
        match profile {
            TierProfile::Default => {
                self.kg_tier_min = d.kg_tier_min;
                self.kg_tier_single_chunk = d.kg_tier_single_chunk;
                self.kg_tier_three_chunks = d.kg_tier_three_chunks;
                self.kg_tier_full = d.kg_tier_full;
            }
            TierProfile::Arctic => {
                self.kg_tier_min_arctic = d.kg_tier_min_arctic;
                self.kg_tier_single_chunk_arctic = d.kg_tier_single_chunk_arctic;
                self.kg_tier_three_chunks_arctic = d.kg_tier_three_chunks_arctic;
                self.kg_tier_full_arctic = d.kg_tier_full_arctic;
            }
        }
    }

    /// Validate the [0.0, 1.0] range on every field and the strict-
    /// ordering invariant within each set. Returns `Err(msg)` with a
    /// human-readable reason on the first violation found (fail-fast — the
    /// GUI surfaces ONE error per submission rather than a list).
    pub fn validate(&self) -> Result<(), String> {
        for profile in [TierProfile::Default, TierProfile::Arctic] {
            for (name, val) in self.tiers(profile) {
                if !val.is_finite() {
                    return Err(format!("{} is not a finite number: {}", name, val));
                }
                if !(0.0..=1.0).contains(&val) {
                    return Err(format!("{} must be in [0.0, 1.0], got {}", name, val));
                }
            }
        }
        // Strict ordering within each set — `<`, not `<=`. Equal thresholds
        // would create a zero-width band that's unreachable, so reject them
        // as a user mistake.
        for profile in [TierProfile::Default, TierProfile::Arctic] {
            let t = self.tiers(profile);
            for pair in t.windows(2) {
                let ((lo_name, lo), (hi_name, hi)) = (pair[0], pair[1]);
                if !(lo < hi) {
                    return Err(format!(
                        "{} ({}) must be strictly less than {} ({})",
                        lo_name, lo, hi_name, hi
                    ));
                }
            }
        }
        Ok(())
    }
}

// ─── File I/O ────────────────────────────────────────────────────────────

/// Resolve `<vct_root_dir>/retrieval-tuning.toml`. Honours
/// `VCT_STATE_DIR` via `vct_launcher_core::paths`.
fn tuning_path() -> PathBuf {
    vct_root_dir().join(RETRIEVAL_TUNING_FILENAME)
}

/// Read tuning values from disk. Missing OR malformed file → defaults.
///
/// We deliberately do NOT delete a malformed file (the user may want
/// to recover it manually).
fn read_tuning_from(path: &Path) -> RetrievalTuning {
    match std::fs::read_to_string(path) {
        Ok(raw) => match toml::from_str::<RetrievalTuning>(&raw) {
            Ok(parsed) => {
                // A malformed-but-parseable file (e.g. someone hand-edited
                // and broke the ordering) falls back to defaults rather
                // than serving inconsistent values.
                if parsed.validate().is_ok() {
                    parsed
                } else {
                    tracing::warn!(
                        "[retrieval_tuning] {} parsed but failed validation; using defaults",
                        path.display()
                    );
                    RetrievalTuning::default()
                }
            }
            Err(e) => {
                tracing::warn!(
                    "[retrieval_tuning] could not parse {} as TOML ({}); using defaults",
                    path.display(),
                    e
                );
                RetrievalTuning::default()
            }
        },
        Err(_) => RetrievalTuning::default(),
    }
}

/// Atomic write: serialize to TOML, write to `<path>.tmp`, rename
/// over the target. Same posture as `storage_ux::write_storage_config_to`.
fn write_tuning_to(path: &Path, tuning: &RetrievalTuning) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)
            .map_err(|e| format!("create {}: {}", parent.display(), e))?;
    }
    let body = toml::to_string_pretty(tuning)
        .map_err(|e| format!("serialize retrieval-tuning.toml: {}", e))?;
    let mut tmp = path.to_path_buf();
    tmp.set_extension("toml.tmp");
    std::fs::write(&tmp, &body).map_err(|e| format!("write tmp {}: {}", tmp.display(), e))?;
    std::fs::rename(&tmp, path)
        .map_err(|e| format!("rename {} -> {}: {}", tmp.display(), path.display(), e))?;
    Ok(())
}

/// Read tuning from the canonical `<vct_root_dir>/retrieval-tuning.toml`.
///
/// The vct-hub crate has its own parallel reader
/// (`vct-hub/src/retrieval_tuning_io.rs`); both point at the SAME file via
/// the SAME `vct_root_dir()` resolution.
pub fn read_tuning() -> RetrievalTuning {
    read_tuning_from(&tuning_path())
}

/// Validate, then write. The decision half of `retrieval_tuning_set`
/// (no re-projection), so it is testable without an app handle.
fn save_tuning(tuning: &RetrievalTuning) -> Result<(), String> {
    tuning.validate()?;
    write_tuning_to(&tuning_path(), tuning)
}

/// Reset `profile`'s set to the defaults, keep the other set, write.
/// Returns what was written.
fn reset_tuning_profile(profile: TierProfile) -> Result<RetrievalTuning, String> {
    let mut t = read_tuning();
    t.reset_profile(profile);
    write_tuning_to(&tuning_path(), &t)?;
    Ok(t)
}

fn view_for(active_embedding: String, tuning: RetrievalTuning) -> RetrievalTuningView {
    RetrievalTuningView {
        profile: TierProfile::for_embedding(&active_embedding),
        active_embedding,
        tuning,
    }
}

// ─── Tauri commands ──────────────────────────────────────────────────────

/// Read the stored values and the set the active embedding profile uses.
#[command]
pub async fn retrieval_tuning_get(db: State<'_, Db>) -> Result<RetrievalTuningView, String> {
    let active = vct_launcher_core::active_embedding::resolve_active_embedding(db.inner());
    Ok(view_for(active, read_tuning()))
}

/// Persist retrieval tuning values, then re-project every registered
/// project's env so new Claude sessions use them. Validates first; rejects
/// with `Err(msg)` on any range / ordering violation (no auto-clamp), and
/// then nothing is written or projected.
#[command]
pub async fn retrieval_tuning_set(
    tuning: RetrievalTuning,
    app: tauri::AppHandle,
) -> Result<(), String> {
    save_tuning(&tuning)?;
    crate::commands::blocking::reproject_all_projects_env(app, "retrieval_tuning_set").await;
    Ok(())
}

/// Reset the ACTIVE embedding profile's set of tiers to the calibrated
/// defaults (the other set is kept), then re-project like
/// `retrieval_tuning_set`. Returns the new view.
#[command]
pub async fn retrieval_tuning_reset(
    app: tauri::AppHandle,
    db: State<'_, Db>,
) -> Result<RetrievalTuningView, String> {
    let active = vct_launcher_core::active_embedding::resolve_active_embedding(db.inner());
    let written = reset_tuning_profile(TierProfile::for_embedding(&active))?;
    crate::commands::blocking::reproject_all_projects_env(app, "retrieval_tuning_reset").await;
    Ok(view_for(active, written))
}

// ─── Tests ───────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    // The shared env helpers whose `GLOBAL_ENV_MUTEX` spans the whole
    // workspace (v0.2.92).
    use vct_launcher_core::test_env::with_state_dir;

    #[test]
    fn defaults_match_calibrated_constants() {
        // Pinned so an accidental edit gets caught by CI. Must match
        // kg_query_core.py's _TIER_THRESHOLDS / _ARCTIC_TIER_THRESHOLDS.
        let d = RetrievalTuning::default();
        assert!((d.kg_tier_min - 0.42).abs() < 1e-9);
        assert!((d.kg_tier_single_chunk - 0.55).abs() < 1e-9);
        assert!((d.kg_tier_three_chunks - 0.65).abs() < 1e-9);
        assert!((d.kg_tier_full - 0.75).abs() < 1e-9);
        assert!((d.kg_tier_min_arctic - 0.30).abs() < 1e-9);
        assert!((d.kg_tier_single_chunk_arctic - 0.45).abs() < 1e-9);
        assert!((d.kg_tier_three_chunks_arctic - 0.56).abs() < 1e-9);
        assert!((d.kg_tier_full_arctic - 0.68).abs() < 1e-9);
    }

    #[test]
    fn default_passes_validation() {
        assert!(
            RetrievalTuning::default().validate().is_ok(),
            "defaults must validate"
        );
    }

    #[test]
    fn profile_follows_the_embedding_name() {
        assert_eq!(TierProfile::for_embedding("arctic"), TierProfile::Arctic);
        assert_eq!(
            TierProfile::for_embedding(" Snowflake-Arctic-Embed2:latest "),
            TierProfile::Arctic
        );
        assert_eq!(TierProfile::for_embedding("qwen3"), TierProfile::Default);
        assert_eq!(TierProfile::for_embedding("openai"), TierProfile::Default);
        assert_eq!(TierProfile::for_embedding(""), TierProfile::Default);
    }

    #[test]
    fn validation_rejects_out_of_range() {
        let mut t = RetrievalTuning::default();
        t.kg_tier_min = -0.1;
        assert!(t.validate().is_err());

        let mut t = RetrievalTuning::default();
        t.kg_tier_full = 1.5;
        assert!(t.validate().is_err());

        let mut t = RetrievalTuning::default();
        t.kg_tier_min = f64::INFINITY;
        assert!(t.validate().is_err());

        let mut t = RetrievalTuning::default();
        t.kg_tier_full_arctic = f64::NAN;
        let err = t.validate().unwrap_err();
        assert!(err.contains("kg_tier_full_arctic"), "err was: {}", err);
    }

    #[test]
    fn validation_rejects_disordered_kg_tiers() {
        let mut t = RetrievalTuning::default();
        t.kg_tier_min = 0.60;
        t.kg_tier_single_chunk = 0.55;
        let err = t.validate().unwrap_err();
        assert!(err.contains("kg_tier_min"), "err was: {}", err);
        assert!(err.contains("kg_tier_single_chunk"), "err was: {}", err);

        // Equal thresholds (zero-width band) also fail.
        let mut t = RetrievalTuning::default();
        t.kg_tier_three_chunks = 0.65;
        t.kg_tier_full = 0.65;
        assert!(t.validate().is_err());

        let mut t = RetrievalTuning::default();
        t.kg_tier_single_chunk = 0.70;
        t.kg_tier_three_chunks = 0.65;
        assert!(t.validate().is_err());
    }

    #[test]
    fn validation_checks_the_arctic_set_on_its_own() {
        // The arctic set is ordered independently: arctic min above the
        // default single-chunk is fine...
        let t = RetrievalTuning {
            kg_tier_min_arctic: 0.60,
            kg_tier_single_chunk_arctic: 0.70,
            kg_tier_three_chunks_arctic: 0.80,
            kg_tier_full_arctic: 0.90,
            ..RetrievalTuning::default()
        };
        assert!(t.validate().is_ok());

        // ...but a disordered arctic set is refused, naming the arctic keys.
        let t = RetrievalTuning {
            kg_tier_three_chunks_arctic: 0.70, // > full_arctic 0.68
            ..RetrievalTuning::default()
        };
        let err = t.validate().unwrap_err();
        assert!(
            err.contains("kg_tier_three_chunks_arctic"),
            "err was: {}",
            err
        );
        assert!(err.contains("kg_tier_full_arctic"), "err was: {}", err);
    }

    #[test]
    fn reset_profile_resets_only_that_set() {
        let mut t = RetrievalTuning {
            kg_tier_min: 0.40,
            kg_tier_min_arctic: 0.20,
            ..RetrievalTuning::default()
        };
        t.reset_profile(TierProfile::Arctic);
        assert!((t.kg_tier_min_arctic - 0.30).abs() < 1e-9);
        assert!((t.kg_tier_min - 0.40).abs() < 1e-9, "default set kept");

        t.kg_tier_min_arctic = 0.20;
        t.reset_profile(TierProfile::Default);
        assert!((t.kg_tier_min - 0.42).abs() < 1e-9);
        assert!(
            (t.kg_tier_min_arctic - 0.20).abs() < 1e-9,
            "arctic set kept"
        );
    }

    #[test]
    fn read_missing_file_returns_defaults() {
        with_state_dir(|_dir| {
            assert_eq!(read_tuning(), RetrievalTuning::default());
        });
    }

    #[test]
    fn read_malformed_file_returns_defaults() {
        with_state_dir(|dir| {
            std::fs::write(dir.join(RETRIEVAL_TUNING_FILENAME), "not valid toml [[[").unwrap();
            assert_eq!(read_tuning(), RetrievalTuning::default());
        });
    }

    #[test]
    fn read_valid_but_invariant_violating_file_returns_defaults() {
        with_state_dir(|dir| {
            let body = "\
kg_tier_min = 0.80
kg_tier_single_chunk = 0.55
kg_tier_three_chunks = 0.65
kg_tier_full = 0.75
";
            std::fs::write(dir.join(RETRIEVAL_TUNING_FILENAME), body).unwrap();
            assert_eq!(read_tuning(), RetrievalTuning::default());
        });
    }

    #[test]
    fn read_pre_v02114_file_keeps_its_values_and_ignores_the_retired_key() {
        // A file the old panel wrote: the retired code_graph_score_floor
        // (superseded by the code-graph post-rerank floor) is ignored —
        // even an out-of-range value of it does not fail the read — and the
        // missing _arctic keys read as the arctic defaults.
        with_state_dir(|dir| {
            let body = "\
code_graph_score_floor = 7.5
kg_tier_min = 0.40
kg_tier_single_chunk = 0.50
kg_tier_three_chunks = 0.60
kg_tier_full = 0.70
";
            std::fs::write(dir.join(RETRIEVAL_TUNING_FILENAME), body).unwrap();
            let t = read_tuning();
            assert!((t.kg_tier_min - 0.40).abs() < 1e-9);
            assert!((t.kg_tier_full - 0.70).abs() < 1e-9);
            assert!((t.kg_tier_min_arctic - 0.30).abs() < 1e-9);
            assert!((t.kg_tier_full_arctic - 0.68).abs() < 1e-9);
        });
    }

    #[test]
    fn save_never_writes_the_retired_key() {
        with_state_dir(|dir| {
            std::fs::write(
                dir.join(RETRIEVAL_TUNING_FILENAME),
                "code_graph_score_floor = 0.35\nkg_tier_min = 0.42\n",
            )
            .unwrap();
            let t = read_tuning();
            save_tuning(&t).unwrap();
            let body = std::fs::read_to_string(dir.join(RETRIEVAL_TUNING_FILENAME)).unwrap();
            assert!(
                !body.contains("code_graph_score_floor"),
                "body was: {}",
                body
            );
            assert!(body.contains("kg_tier_min_arctic"), "body was: {}", body);
        });
    }

    #[test]
    fn write_then_read_round_trip() {
        with_state_dir(|dir| {
            let t = RetrievalTuning {
                kg_tier_min: 0.45,
                kg_tier_full: 0.85,
                kg_tier_min_arctic: 0.25,
                ..RetrievalTuning::default()
            };
            write_tuning_to(&dir.join(RETRIEVAL_TUNING_FILENAME), &t).unwrap();
            assert_eq!(read_tuning(), t);
        });
    }

    #[test]
    fn write_creates_parent_dirs() {
        with_state_dir(|dir| {
            let path = dir
                .join("nested")
                .join("under")
                .join("here")
                .join(RETRIEVAL_TUNING_FILENAME);
            write_tuning_to(&path, &RetrievalTuning::default()).unwrap();
            assert!(path.exists(), "expected file at {}", path.display());
        });
    }

    #[test]
    fn save_persists() {
        with_state_dir(|_dir| {
            let t = RetrievalTuning {
                kg_tier_single_chunk_arctic: 0.50,
                ..RetrievalTuning::default()
            };
            save_tuning(&t).unwrap();
            assert_eq!(read_tuning(), t);
        });
    }

    #[test]
    fn save_rejects_invalid_ordering_and_writes_nothing() {
        with_state_dir(|dir| {
            let t = RetrievalTuning {
                kg_tier_min: 0.90, // > kg_tier_single_chunk (0.55)
                ..RetrievalTuning::default()
            };
            let err = save_tuning(&t).unwrap_err();
            assert!(err.contains("kg_tier_min"), "got: {}", err);
            assert!(
                !dir.join(RETRIEVAL_TUNING_FILENAME).exists(),
                "rejected set must not write the tuning file"
            );
        });
    }

    #[test]
    fn reset_restores_the_active_profile_and_keeps_the_other() {
        with_state_dir(|_dir| {
            let t = RetrievalTuning {
                kg_tier_min: 0.40,
                kg_tier_min_arctic: 0.20,
                ..RetrievalTuning::default()
            };
            save_tuning(&t).unwrap();

            let written = reset_tuning_profile(TierProfile::Arctic).unwrap();
            assert!((written.kg_tier_min_arctic - 0.30).abs() < 1e-9);
            assert!((written.kg_tier_min - 0.40).abs() < 1e-9);
            assert_eq!(read_tuning(), written);
        });
    }

    #[test]
    fn view_names_the_set_of_the_active_profile() {
        let v = view_for("arctic".to_string(), RetrievalTuning::default());
        assert_eq!(v.profile, TierProfile::Arctic);
        assert_eq!(v.active_embedding, "arctic");
        let v = view_for("qwen3".to_string(), RetrievalTuning::default());
        assert_eq!(v.profile, TierProfile::Default);
        // The wire spelling the panel switches on.
        let json = serde_json::to_value(&v).unwrap();
        assert_eq!(json["profile"], "default");
        assert!(json["tuning"].get("kg_tier_min_arctic").is_some());
        assert!(json["tuning"].get("code_graph_score_floor").is_none());
    }

    #[test]
    fn the_active_profile_comes_from_the_launcher_db() {
        let db = Db::open_in_memory().expect("in-memory db");
        let resolve = |db: &Db| {
            TierProfile::for_embedding(
                &vct_launcher_core::active_embedding::resolve_active_embedding(db),
            )
        };
        assert_eq!(resolve(&db), TierProfile::Default);
        db.app_state_set("embedding.active_profile", "arctic")
            .unwrap();
        assert_eq!(resolve(&db), TierProfile::Arctic);
    }
}
