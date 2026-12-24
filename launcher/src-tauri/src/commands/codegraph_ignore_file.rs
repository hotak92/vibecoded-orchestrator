// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! The project's `.vcoignore`, as the Codegraph tab shows it: in force or
//! not, and how many source files it leaves out. The rules and the count live
//! in `python -m vco_lib.codegraph_ignore_file`; this only runs it.

use std::time::Duration;

use serde::{Deserialize, Serialize};
use tauri::{command, State};

use crate::commands::codegraph_parsers::run_json;
use crate::db::Db;

const MODULE: &str = "vco_lib.codegraph_ignore_file";
/// The count stops by itself after 60 s (`status(budget_s=60)`) and says so.
const STATUS_TIMEOUT: Duration = Duration::from_secs(180);

/// Mirrors `vco_lib.codegraph_ignore_file.status`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct IgnoreFileStatus {
    pub present: bool,
    pub path: String,
    pub rules: u64,
    /// Why the file is not used; empty when it is.
    pub problem: String,
    pub excluded_files: u64,
    pub brought_back_files: u64,
    /// `false`: the counts are lower bounds.
    pub complete: bool,
}

#[command]
pub async fn codegraph_ignore_file_status(
    project_id: String,
    db: State<'_, Db>,
) -> Result<IgnoreFileStatus, String> {
    let folder = db
        .get_project(&project_id)?
        .ok_or_else(|| format!("project {} not found", project_id))?
        .folder_path;
    let args = vec!["status".to_string(), "--root".to_string(), folder];
    let value =
        tauri::async_runtime::spawn_blocking(move || run_json(MODULE, &args, true, STATUS_TIMEOUT))
            .await
            .map_err(|e| format!("ignore file status task failed: {}", e))??;
    serde_json::from_value(value).map_err(|e| format!("unexpected {} payload: {}", MODULE, e))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn payload_of_the_python_side_parses() {
        // The same object tests/test_v02113_codegraph_ignore_file.py builds
        // from the real `status()`.
        let raw = include_str!("../../../../tests/fixtures/codegraph_ignore_file_status.json");
        let s: IgnoreFileStatus = serde_json::from_str(raw).unwrap();
        assert!(s.present && s.complete);
        assert_eq!((s.excluded_files, s.brought_back_files), (2, 1));
    }
}
