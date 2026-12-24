// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! Hub-side reader for `<vct_root_dir>/retrieval-tuning.toml`.
//!
//! v0.2.22 Item #13 (2026-05-20). The launcher's Tauri command in
//! `launcher/src-tauri/src/commands/retrieval_tuning.rs` is the
//! writer side; this module is the reader side embedded in the
//! resolver response (`config_api.rs`). Both ends read the same file
//! via the same `vct_launcher_core::paths::vct_root_dir()` lookup, so
//! a value written through the GUI is visible to every headless
//! consumer on the next resolver round-trip. (Search itself takes the
//! values from the projected `KG_TIER_*` / `KG_TIER_*_ARCTIC` env, which
//! `vco_lib/config_projection.py` writes from the same file.)
//!
//! The schema (`RetrievalTuning` struct + field defaults) is
//! deliberately duplicated between the two sides. The Tauri-side
//! crate isn't a dependency of vct-hub (and vice versa); sharing a
//! type would require either lifting the schema into
//! `vct-launcher-core` (adds a workspace-wide public surface that the
//! launcher already owns) or pulling vct-hub into the launcher crate
//! (the whole point of v0.2.21 was to detach them). The wire shape
//! is tiny — eight f64s, two sets of four tiers (default family and
//! arctic) — so the duplication is auditable: edit the launcher-side
//! struct, edit this struct, and the Python mirror in
//! `vco_lib/project_config.py`; `tests/test_retrieval_tuning_roundtrip.py`
//! catches default drift.
//!
//! v0.2.114: the retired `code_graph_score_floor` key is superseded by the
//! code-graph post-rerank floor (`VCO_CODE_GRAPH_POST_RERANK_FLOOR`). The
//! launcher no longer writes it and this reader never takes it from the
//! file. It stays in the `/config` answer, always at its old default 0.35,
//! because the field is part of the declared external contract
//! (`docs/EXTERNAL_API_CONTRACT.md`, `RetrievalTuning`, contract version 1):
//! dropping it is a contract-version bump, not a side effect.
//!
//! Defaults: MUST match `claude_mcp_servers/weaviate_mcp/kg_query_core.py`
//! (`_TIER_THRESHOLDS` / `_ARCTIC_TIER_THRESHOLDS`). Pinned in constants
//! here and in the launcher-side `commands::retrieval_tuning`, and by unit
//! tests in both crates so a one-side edit is caught by CI.

use std::path::Path;

use serde::{Deserialize, Serialize};

use vct_launcher_core::paths::vct_root_dir;

/// The value the deprecated `code_graph_score_floor` is always answered with.
const LEGACY_CODE_GRAPH_SCORE_FLOOR: f64 = 0.35;

const DEFAULT_KG_TIER_MIN: f64 = 0.42;
const DEFAULT_KG_TIER_SINGLE_CHUNK: f64 = 0.55;
const DEFAULT_KG_TIER_THREE_CHUNKS: f64 = 0.65;
const DEFAULT_KG_TIER_FULL: f64 = 0.75;

const DEFAULT_KG_TIER_MIN_ARCTIC: f64 = 0.30;
const DEFAULT_KG_TIER_SINGLE_CHUNK_ARCTIC: f64 = 0.45;
const DEFAULT_KG_TIER_THREE_CHUNKS_ARCTIC: f64 = 0.56;
const DEFAULT_KG_TIER_FULL_ARCTIC: f64 = 0.68;

const RETRIEVAL_TUNING_FILENAME: &str = "retrieval-tuning.toml";

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct RetrievalTuning {
    /// DEPRECATED and inert — superseded by the code-graph post-rerank
    /// floor. Never deserialized (a value in the file is ignored), always
    /// [`LEGACY_CODE_GRAPH_SCORE_FLOOR`]; see the module docs.
    #[serde(skip_deserializing)]
    pub code_graph_score_floor: f64,
    pub kg_tier_min: f64,
    pub kg_tier_single_chunk: f64,
    pub kg_tier_three_chunks: f64,
    pub kg_tier_full: f64,
    pub kg_tier_min_arctic: f64,
    pub kg_tier_single_chunk_arctic: f64,
    pub kg_tier_three_chunks_arctic: f64,
    pub kg_tier_full_arctic: f64,
}

impl Default for RetrievalTuning {
    fn default() -> Self {
        Self {
            code_graph_score_floor: LEGACY_CODE_GRAPH_SCORE_FLOOR,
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

/// One set of four tiers: every value finite in [0, 1], strictly
/// increasing.
fn set_is_consistent(set: [f64; 4]) -> bool {
    set.iter().all(|v| v.is_finite() && (0.0..=1.0).contains(v))
        && set.windows(2).all(|w| w[0] < w[1])
}

impl RetrievalTuning {
    /// Defensive validation: same invariant the launcher-side enforces,
    /// per set. A hand-edited file with broken ordering falls back to
    /// defaults rather than poisoning the resolver response.
    fn is_consistent(&self) -> bool {
        set_is_consistent([
            self.kg_tier_min,
            self.kg_tier_single_chunk,
            self.kg_tier_three_chunks,
            self.kg_tier_full,
        ]) && set_is_consistent([
            self.kg_tier_min_arctic,
            self.kg_tier_single_chunk_arctic,
            self.kg_tier_three_chunks_arctic,
            self.kg_tier_full_arctic,
        ])
    }
}

/// Read the canonical retrieval tuning file. Missing OR malformed OR
/// invariant-violating → defaults. Soft-fail throughout: the resolver
/// must always return SOMETHING usable, never bubble a parse error.
pub fn read_tuning() -> RetrievalTuning {
    let path = vct_root_dir().join(RETRIEVAL_TUNING_FILENAME);
    read_tuning_from(&path)
}

/// Test-friendly seam — accepts an explicit path so unit tests can
/// drive the reader with a tempdir without touching `VCT_STATE_DIR`.
pub fn read_tuning_from(path: &Path) -> RetrievalTuning {
    let Ok(raw) = std::fs::read_to_string(path) else {
        return RetrievalTuning::default();
    };
    let Ok(parsed) = toml::from_str::<RetrievalTuning>(&raw) else {
        tracing::warn!(
            path = %path.display(),
            "[vct-hub retrieval_tuning] could not parse as TOML; using defaults"
        );
        return RetrievalTuning::default();
    };
    if !parsed.is_consistent() {
        tracing::warn!(
            path = %path.display(),
            "[vct-hub retrieval_tuning] failed invariant check; using defaults"
        );
        return RetrievalTuning::default();
    }
    parsed
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::TempDir;

    #[test]
    fn defaults_match_calibrated_constants() {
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
    fn defaults_are_consistent() {
        assert!(RetrievalTuning::default().is_consistent());
    }

    #[test]
    fn missing_file_yields_defaults() {
        let tmp = TempDir::new().unwrap();
        let t = read_tuning_from(&tmp.path().join(RETRIEVAL_TUNING_FILENAME));
        assert_eq!(t, RetrievalTuning::default());
    }

    #[test]
    fn malformed_file_yields_defaults() {
        let tmp = TempDir::new().unwrap();
        let path = tmp.path().join(RETRIEVAL_TUNING_FILENAME);
        std::fs::write(&path, "this is not toml [[[").unwrap();
        assert_eq!(read_tuning_from(&path), RetrievalTuning::default());
    }

    #[test]
    fn well_formed_file_round_trips() {
        let tmp = TempDir::new().unwrap();
        let path = tmp.path().join(RETRIEVAL_TUNING_FILENAME);
        let body = "\
kg_tier_min = 0.5
kg_tier_single_chunk = 0.6
kg_tier_three_chunks = 0.7
kg_tier_full = 0.8
kg_tier_min_arctic = 0.2
kg_tier_single_chunk_arctic = 0.4
kg_tier_three_chunks_arctic = 0.5
kg_tier_full_arctic = 0.6
";
        std::fs::write(&path, body).unwrap();
        let t = read_tuning_from(&path);
        assert!((t.kg_tier_min - 0.5).abs() < 1e-9);
        assert!((t.kg_tier_full - 0.8).abs() < 1e-9);
        assert!((t.kg_tier_min_arctic - 0.2).abs() < 1e-9);
        assert!((t.kg_tier_full_arctic - 0.6).abs() < 1e-9);
    }

    #[test]
    fn pre_v02114_file_reads_with_arctic_defaults_and_ignores_the_retired_key() {
        let tmp = TempDir::new().unwrap();
        let path = tmp.path().join(RETRIEVAL_TUNING_FILENAME);
        // code_graph_score_floor is retired (superseded by the code-graph
        // post-rerank floor): ignored even when out of range.
        let body = "\
code_graph_score_floor = -0.1
kg_tier_min = 0.5
kg_tier_single_chunk = 0.6
kg_tier_three_chunks = 0.7
kg_tier_full = 0.8
";
        std::fs::write(&path, body).unwrap();
        let t = read_tuning_from(&path);
        assert!((t.kg_tier_min - 0.5).abs() < 1e-9);
        assert!((t.kg_tier_min_arctic - 0.30).abs() < 1e-9);
        assert!((t.kg_tier_full_arctic - 0.68).abs() < 1e-9);
        // Answered at its old default, never taken from the file.
        assert!((t.code_graph_score_floor - 0.35).abs() < 1e-9);
    }

    #[test]
    fn invariant_violation_yields_defaults() {
        let tmp = TempDir::new().unwrap();
        let path = tmp.path().join(RETRIEVAL_TUNING_FILENAME);
        // kg_tier_min (0.9) > kg_tier_single_chunk (0.55) — broken.
        std::fs::write(&path, "kg_tier_min = 0.9\n").unwrap();
        assert_eq!(read_tuning_from(&path), RetrievalTuning::default());
    }

    #[test]
    fn arctic_invariant_violation_yields_defaults() {
        let tmp = TempDir::new().unwrap();
        let path = tmp.path().join(RETRIEVAL_TUNING_FILENAME);
        // kg_tier_three_chunks_arctic (0.7) > kg_tier_full_arctic (0.68).
        std::fs::write(&path, "kg_tier_three_chunks_arctic = 0.7\n").unwrap();
        assert_eq!(read_tuning_from(&path), RetrievalTuning::default());
    }

    #[test]
    fn out_of_range_yields_defaults() {
        let tmp = TempDir::new().unwrap();
        let path = tmp.path().join(RETRIEVAL_TUNING_FILENAME);
        std::fs::write(&path, "kg_tier_full_arctic = 1.5\n").unwrap();
        assert_eq!(read_tuning_from(&path), RetrievalTuning::default());
    }
}
