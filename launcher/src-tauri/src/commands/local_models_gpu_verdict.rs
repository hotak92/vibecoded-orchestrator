// SPDX-License-Identifier: AGPL-3.0-or-later
//! Services → Local models: the last "is the GPU used?" verdict (v0.2.111
//! PN-6, plan PLAN-V02111-NATIVE-GPU §5).
//!
//! The verdict itself is Python's: the session-start check
//! (`python -m vco_lib.gpu_verify --session`, spawned by
//! `ensure-containers.{sh,ps1}`) caches it in
//! `<install root>/.claude/state/local_models_gpu.json`
//! (`vco_lib/gpu_verify.py::GPU_STATE_REL`) as
//! `{kind, detail, gpu, backend, time}`. This module only READS that file for
//! the Services page — the webview has no filesystem — and decides nothing:
//! no probe, no deferral, no write.
//!
//! Soft-fail throughout: an unresolvable install root, an absent file (no
//! session check ran yet), an unreadable one, or a `kind` this build does not
//! know all answer `None` — the page then shows nothing. "Unknown" is never
//! rendered as a problem: the session check caches an unsure result as kind
//! `unknown` IN PLACE of the earlier verdict (it writes no ledger row), and
//! the page shows no pill for that kind.

use std::path::{Path, PathBuf};

use serde::Serialize;
use tauri::{command, State};

use crate::db::Db;

/// `vco_lib/gpu_verify.py::GPU_STATE_REL` — the cache file under the install
/// root (`Path(".claude") / "state" / "local_models_gpu.json"`).
pub const GPU_STATE_REL: [&str; 3] = [".claude", "state", "local_models_gpu.json"];

/// The cache file under `root`.
pub fn gpu_state_path(root: &Path) -> PathBuf {
    root.join(GPU_STATE_REL[0])
        .join(GPU_STATE_REL[1])
        .join(GPU_STATE_REL[2])
}

/// One verdict as the Services page shows it. `kind` is Python's
/// (`vco_lib/gpu_verify.py`: `ok` | `missing` | `unknown` | `skip`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct LocalModelsGpuVerdict {
    pub kind: String,
    pub detail: String,
    pub gpu: Option<String>,
    pub backend: Option<String>,
    /// ISO-8601 UTC stamp of the check that wrote the file.
    pub time: String,
}

/// The kinds `vco_lib/gpu_verify.py` writes; anything else is not a verdict
/// this build can show.
const KNOWN_KINDS: [&str; 4] = ["ok", "missing", "unknown", "skip"];

/// PURE: parse the cache file's text. `None` for anything that is not a
/// verdict of a known kind (absent = the empty string, malformed JSON, a
/// missing `kind`).
pub(crate) fn parse_verdict(text: &str) -> Option<LocalModelsGpuVerdict> {
    let value: serde_json::Value = serde_json::from_str(text).ok()?;
    let kind = value.get("kind")?.as_str()?;
    if !KNOWN_KINDS.contains(&kind) {
        return None;
    }
    Some(LocalModelsGpuVerdict {
        kind: kind.to_string(),
        detail: value
            .get("detail")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
        gpu: value
            .get("gpu")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        backend: value
            .get("backend")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        time: value
            .get("time")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
    })
}

/// The last verdict under `root`, or `None` (nothing written yet / not a
/// verdict). Best-effort: an IO error is "no verdict", never an `Err`.
pub fn read_gpu_verdict(root: &Path) -> Option<LocalModelsGpuVerdict> {
    let text = std::fs::read_to_string(gpu_state_path(root)).ok()?;
    parse_verdict(&text)
}

/// The last verdict of the orchestrator clone the launcher resolves
/// (`services::vco_lib_bridge::resolve_orchestrator_root`), or `None` when
/// no clone is discoverable.
pub fn local_models_gpu_verdict(db: &Db) -> Option<LocalModelsGpuVerdict> {
    let root = crate::services::vco_lib_bridge::resolve_orchestrator_root(db)?;
    read_gpu_verdict(&root)
}

#[command]
pub async fn get_local_models_gpu_verdict(
    db: State<'_, Db>,
) -> Result<Option<LocalModelsGpuVerdict>, String> {
    Ok(local_models_gpu_verdict(&db))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_cache_path_matches_the_python_one() {
        // `vco_lib/gpu_verify.py::GPU_STATE_REL` / `local_models_gpu_state_path`.
        assert_eq!(
            gpu_state_path(Path::new("/opt/vco")),
            PathBuf::from("/opt/vco/.claude/state/local_models_gpu.json")
        );
    }

    #[test]
    fn parses_the_shape_the_session_check_writes() {
        let v = parse_verdict(
            r#"{"kind": "ok", "detail": "L1: llama-server sees CUDA0 (cuda)", "gpu": "cuda",
                "backend": "container", "time": "2026-12-16T10:00:00+00:00"}"#,
        )
        .expect("a verdict");
        assert_eq!(v.kind, "ok");
        assert_eq!(v.gpu.as_deref(), Some("cuda"));
        assert_eq!(v.backend.as_deref(), Some("container"));
        assert!(v.detail.contains("CUDA0"));
    }

    #[test]
    fn an_absent_or_malformed_cache_is_no_verdict() {
        assert_eq!(parse_verdict(""), None);
        assert_eq!(parse_verdict("not json"), None);
        assert_eq!(parse_verdict(r#"{"detail": "no kind"}"#), None);
        assert_eq!(parse_verdict(r#"{"kind": "not-a-kind"}"#), None);
    }

    #[test]
    fn every_kind_the_check_writes_is_a_verdict() {
        for kind in KNOWN_KINDS {
            assert_eq!(
                parse_verdict(&format!(r#"{{"kind": "{kind}"}}"#))
                    .unwrap()
                    .kind,
                kind
            );
        }
    }

    #[test]
    fn a_missing_file_reads_as_none() {
        let dir = std::env::temp_dir().join(format!("vct-gpu-verdict-{}", std::process::id()));
        assert_eq!(read_gpu_verdict(&dir), None);
    }
}
