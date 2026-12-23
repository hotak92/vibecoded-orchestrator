// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! Current-process Windows identity, shared by ACL writers and boot tasks.

#[cfg(any(windows, test))]
use std::ffi::OsStr;
#[cfg(any(windows, test))]
use std::path::{Path, PathBuf};
#[cfg(windows)]
use std::process::Command;

/// Why the token user's SID could not be resolved.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SidLookupError {
    WhoamiUnavailable,
    SidLookupFailed,
}

/// Construct an in-box tool path without invoking Win32's cwd/PATH search.
#[cfg(any(windows, test))]
pub fn system32_executable_from_root(root: &OsStr, tool: &str) -> Result<PathBuf, String> {
    let root = Path::new(root);
    if root.as_os_str().is_empty() || !root.is_absolute() {
        return Err("%SystemRoot% is unset or not absolute".to_string());
    }
    if !matches!(tool, "whoami" | "icacls") {
        return Err("unsupported System32 tool".to_string());
    }
    Ok(root.join("System32").join(format!("{tool}.exe")))
}

/// Resolve an in-box tool from this process's absolute SystemRoot.
#[cfg(windows)]
pub fn system32_executable(tool: &str) -> Result<PathBuf, String> {
    let root = std::env::var_os("SystemRoot").unwrap_or_default();
    system32_executable_from_root(&root, tool)
}

/// A syntactically valid SID, never a DOMAIN\USER principal or argv fragment.
pub fn is_valid_sid(value: &str) -> bool {
    let mut parts = value.split('-');
    if parts.next() != Some("S") || parts.next().and_then(|v| v.parse::<u8>().ok()).is_none() {
        return false;
    }
    let Some(authority) = parts.next() else {
        return false;
    };
    !authority.is_empty()
        && authority.bytes().all(|b| b.is_ascii_digit())
        && parts.all(|part| !part.is_empty() && part.bytes().all(|b| b.is_ascii_digit()))
}

/// Parse `whoami /user /fo list`; the value is locale-invariant even if the
/// `SID:` label is translated. Shared by the hub's boot registration and the
/// core ACL writer so neither grows a second SID parser.
pub fn parse_whoami_user_sid(stdout: &str) -> Option<String> {
    for line in stdout.lines() {
        let trimmed = line.trim();
        let candidate = trimmed
            .strip_prefix("SID:")
            .and_then(|rest| rest.trim().split_whitespace().next())
            .or_else(|| {
                trimmed
                    .find("S-1-")
                    .and_then(|idx| trimmed[idx..].split_whitespace().next())
            });
        if let Some(sid) = candidate.filter(|sid| is_valid_sid(sid)) {
            return Some(sid.to_string());
        }
    }
    None
}

/// Resolve the current process token's user SID without a new crate dependency.
#[cfg(windows)]
pub fn current_user_sid() -> Result<String, SidLookupError> {
    use crate::process::CommandExt as _;

    let whoami = system32_executable("whoami").map_err(|_| SidLookupError::SidLookupFailed)?;
    let out = Command::new(whoami)
        .silent()
        .args(["/user", "/fo", "list"])
        .output()
        .map_err(|_| SidLookupError::WhoamiUnavailable)?;
    if !out.status.success() {
        return Err(SidLookupError::SidLookupFailed);
    }
    parse_whoami_user_sid(&String::from_utf8_lossy(&out.stdout))
        .ok_or(SidLookupError::SidLookupFailed)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sid_validation_rejects_names_and_argv() {
        assert!(is_valid_sid("S-1-5-21-111-222-333-1001"));
        assert!(is_valid_sid("S-1-5-18"));
        assert!(!is_valid_sid(r"WORKGROUP\marti"));
        assert!(!is_valid_sid("S-1-5-21 /grant:r everyone:F"));
        assert!(!is_valid_sid(""));
    }

    #[test]
    fn system32_tools_are_absolute_and_never_cwd_searched() {
        use std::ffi::OsStr;
        use std::path::Path;

        // v0.2.112: the fixture root must be absolute ON THIS OS. `/Windows`
        // is not absolute on Windows (no drive), so the resolver correctly
        // refused it ("%SystemRoot% is unset or not absolute") and the test
        // failed on a right answer.
        let root = if cfg!(windows) {
            r"C:\Windows"
        } else {
            "/Windows"
        };
        assert_eq!(
            system32_executable_from_root(OsStr::new(root), "whoami").unwrap(),
            Path::new(root).join("System32").join("whoami.exe")
        );
        assert_eq!(
            system32_executable_from_root(OsStr::new(root), "icacls").unwrap(),
            Path::new(root).join("System32").join("icacls.exe")
        );
        assert!(system32_executable_from_root(OsStr::new(""), "whoami").is_err());
        assert!(system32_executable_from_root(OsStr::new("relative"), "whoami").is_err());
    }

    #[test]
    fn parser_handles_english_and_localised_labels() {
        assert_eq!(
            parse_whoami_user_sid("User Name: HOST\\user\nSID: S-1-5-18\n").as_deref(),
            Some("S-1-5-18")
        );
        assert_eq!(
            parse_whoami_user_sid("Utilisateur: HOST\\user\nID: S-1-5-21-1-2-3-1001\n").as_deref(),
            Some("S-1-5-21-1-2-3-1001")
        );
        assert_eq!(parse_whoami_user_sid("User Name: HOST\\user\n"), None);
    }
}
