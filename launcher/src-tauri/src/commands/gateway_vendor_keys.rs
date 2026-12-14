// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! Which key NAMES the model gateway uses per vendor — the launcher half
//! (v0.2.111).
//!
//! Every read and write goes through `python -m vco_lib.gateway_vendor_keys`,
//! the ONE home of the choice, its launcher-DB document and the gateway's
//! `vendor-keys.json` (A>B>C, rule A). This module only builds the argv,
//! spawns the bridge and relays its one JSON object. Names only cross it:
//! the bridge never prints a key, and discovery reports presence by name.
//!
//! The bridge's stdout is a machine contract — one JSON object with `ok` —
//! and a refused change (`{"ok": false, "error": ...}`, exit 2) or a
//! discovery that found nothing (exit 1) is a structured answer the GUI
//! renders, not an error to swallow.

use tauri::command;

use crate::commands::gateway_accounts::parse_bridge_output;
use crate::commands::model_gateway::{
    gateway_vendor_keys_command, python_or_err, run_to_completion_within,
};

/// `show --discover` probes up to a few dozen NAMES per vendor (hub, file
/// store, project `.env`) and asks the running gateway for its view (2 s).
const BRIDGE_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(60);

/// One user action, as the bridge's argv. Pure, so the exact shape every
/// control sends is pinned by a test.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum VendorKeysAction {
    Show {
        discover: bool,
    },
    /// `keys`: NAMES, primary first.
    Set {
        vendor: String,
        keys: Vec<String>,
        fallback: bool,
    },
    Clear {
        vendor: String,
    },
    Export,
}

pub fn vendor_keys_argv(action: &VendorKeysAction) -> Vec<String> {
    let s = |v: &str| v.to_string();
    match action {
        VendorKeysAction::Show { discover } => {
            let mut v = vec![s("show")];
            if *discover {
                v.push(s("--discover"));
            }
            v
        }
        VendorKeysAction::Set {
            vendor,
            keys,
            fallback,
        } => {
            let flag = if *fallback {
                "--fallback"
            } else {
                "--no-fallback"
            };
            vec![
                s("set"),
                s("--vendor"),
                vendor.clone(),
                s("--keys"),
                keys.join(","),
                s(flag),
            ]
        }
        VendorKeysAction::Clear { vendor } => vec![s("clear"), s("--vendor"), vendor.clone()],
        VendorKeysAction::Export => vec![s("export")],
    }
}

fn run_blocking(action: VendorKeysAction) -> Result<serde_json::Value, String> {
    let python = python_or_err()?;
    let root = crate::commands::installer::find_local_repo_root().ok();
    let mut cmd = gateway_vendor_keys_command(&python, root.as_deref());
    for a in vendor_keys_argv(&action) {
        cmd.arg(a);
    }
    let (code, stdout, stderr) =
        run_to_completion_within(cmd, "vco_lib.gateway_vendor_keys", BRIDGE_TIMEOUT)?;
    // Same contract as the accounts bridge; the error names THIS module.
    parse_bridge_output(code, &stdout, &stderr).map_err(|_| {
        format!(
            "vco_lib.gateway_vendor_keys exited {} without its JSON answer: {}",
            code,
            stderr.trim()
        )
    })
}

async fn run(action: VendorKeysAction) -> Result<serde_json::Value, String> {
    tauri::async_runtime::spawn_blocking(move || run_blocking(action))
        .await
        .map_err(|e| format!("gateway-vendor-keys task failed: {}", e))?
}

/// Re-write the gateway's `vendor-keys.json` once at boot, so a deleted or
/// stale file heals without a user action. Fire-and-forget, soft-fail.
pub fn export_on_boot() {
    tauri::async_runtime::spawn(async {
        match run(VendorKeysAction::Export).await {
            Ok(v) if v["ok"].as_bool() == Some(true) => {}
            Ok(v) => tracing::warn!("[vct] gateway vendor keys: boot export refused: {}", v),
            Err(e) => tracing::warn!("[vct] gateway vendor keys: boot export failed: {}", e),
        }
    });
}

/// Every vendor: its declared key names, the user's choice, the running
/// gateway's per-key state and — with `discover` — the names that resolve.
#[command]
pub async fn gateway_vendor_keys_show(discover: bool) -> Result<serde_json::Value, String> {
    run(VendorKeysAction::Show { discover }).await
}

#[command]
pub async fn gateway_vendor_keys_set(
    vendor: String,
    keys: Vec<String>,
    fallback: bool,
) -> Result<serde_json::Value, String> {
    run(VendorKeysAction::Set {
        vendor,
        keys,
        fallback,
    })
    .await
}

#[command]
pub async fn gateway_vendor_keys_clear(vendor: String) -> Result<serde_json::Value, String> {
    run(VendorKeysAction::Clear { vendor }).await
}

#[cfg(test)]
mod tests {
    use super::*;

    fn argv(a: VendorKeysAction) -> Vec<String> {
        vendor_keys_argv(&a)
    }

    #[test]
    fn every_action_has_the_cli_shape_the_bridge_parses() {
        assert_eq!(
            argv(VendorKeysAction::Show { discover: false }),
            vec!["show"]
        );
        assert_eq!(
            argv(VendorKeysAction::Show { discover: true }),
            vec!["show", "--discover"]
        );
        assert_eq!(
            argv(VendorKeysAction::Clear {
                vendor: "zai".into()
            }),
            vec!["clear", "--vendor", "zai"]
        );
        assert_eq!(argv(VendorKeysAction::Export), vec!["export"]);
    }

    #[test]
    fn set_sends_the_names_in_order_and_one_fallback_flag() {
        assert_eq!(
            argv(VendorKeysAction::Set {
                vendor: "zai".into(),
                keys: vec!["glm_api_key_2".into(), "glm_api_key".into()],
                fallback: true,
            }),
            vec![
                "set",
                "--vendor",
                "zai",
                "--keys",
                "glm_api_key_2,glm_api_key",
                "--fallback"
            ]
        );
        assert_eq!(
            argv(VendorKeysAction::Set {
                vendor: "zai".into(),
                keys: vec!["glm_api_key".into()],
                fallback: false,
            }),
            vec![
                "set",
                "--vendor",
                "zai",
                "--keys",
                "glm_api_key",
                "--no-fallback"
            ]
        );
    }
}
