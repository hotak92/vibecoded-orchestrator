// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! The Rust side of "which CUDA build does this machine's GPU need?"
//! (v0.2.112). The rule lives in ONE place, `vco_lib/cuda_build.py`; this
//! module runs `python -m vco_lib.cuda_build --json` and parses the answer.
//! No threshold and no GPU query here.

use std::path::Path;
use std::time::Duration;

/// Above the Python side's own per-probe bounds (four GPU tools, 10 s each).
const ASK_TIMEOUT: Duration = Duration::from_secs(120);

/// The answer for this machine.
#[derive(Debug, Clone, PartialEq, Eq, serde::Deserialize)]
pub struct CudaBuild {
    /// The PyTorch CUDA channel (`cu126`, `cu128`), passed on as the image's
    /// `CUDA_BUILD` build argument.
    pub build: String,
    /// False when the GPU could not be read: `build` is then the default and
    /// is no reason to replace an image that exists.
    pub known: bool,
}

/// Parse the CLI's JSON object. Pure. The build name is checked for shape
/// only, because it becomes part of a command line and a wheel URL.
pub fn parse_reply(stdout: &str) -> Result<CudaBuild, String> {
    let answer: CudaBuild = serde_json::from_str(stdout.trim())
        .map_err(|e| format!("vco_lib.cuda_build: {e}: {}", stdout.trim()))?;
    let digits = answer.build.strip_prefix("cu").unwrap_or_default();
    if digits.is_empty() || !digits.chars().all(|c| c.is_ascii_digit()) {
        return Err(format!(
            "vco_lib.cuda_build: unexpected build {:?}",
            answer.build
        ));
    }
    Ok(answer)
}

/// Ask `vco_lib` in the orchestrator clone `root`. An `Err` means a broken
/// install (no Python with `vco_lib`, or the module failed), never "no GPU".
pub async fn ask(root: &Path) -> Result<CudaBuild, String> {
    let python = crate::python_resolve::resolve_python_for_vco_lib().ok_or(
        "no Python environment with vco_lib was found, so VCO cannot tell which CUDA build \
         the GPU needs (vco_lib.cuda_build); re-run `python install.py --update`",
    )?;
    let root = root.to_path_buf();
    tokio::task::spawn_blocking(move || {
        use crate::process::CommandExt as _;
        let mut cmd = std::process::Command::new(&python).silent();
        // `python -m` puts the cwd first on sys.path: THIS clone's vco_lib.
        cmd.args(["-m", "vco_lib.cuda_build", "--json"])
            .current_dir(&root);
        let out = crate::process::output_bounded(&mut cmd, None, ASK_TIMEOUT)
            .map_err(|e| format!("{} -m vco_lib.cuda_build: {e}", python.display()))?;
        if !out.status.success() {
            return Err(format!(
                "vco_lib.cuda_build exited {}: {}",
                out.status,
                String::from_utf8_lossy(&out.stderr).trim()
            ));
        }
        parse_reply(&String::from_utf8_lossy(&out.stdout))
    })
    .await
    .map_err(|e| format!("vco_lib.cuda_build task: {e}"))?
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_python_reply_is_read() {
        let got = parse_reply(
            "{\"build\": \"cu128\", \"known\": true, \"compute_cap\": \"12.0\", \"gpu\": \"x\"}\n",
        )
        .unwrap();
        assert_eq!((got.build.as_str(), got.known), ("cu128", true));
    }

    #[test]
    fn a_reply_that_is_not_a_build_is_refused() {
        for bad in [
            "",
            "cu128",
            "{}",
            r#"{"build": "", "known": true}"#,
            r#"{"build": "cu", "known": true}"#,
            r#"{"build": "cu128 --x", "known": true}"#,
        ] {
            assert!(parse_reply(bad).is_err(), "{bad:?}");
        }
    }
}
