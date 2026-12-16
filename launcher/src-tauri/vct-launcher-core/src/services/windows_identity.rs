// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! Current-process Windows identity, shared by ACL writers and boot tasks.

#[cfg(windows)]
use std::process::Command;

/// Why the token user's SID could not be resolved.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SidLookupError {
    WhoamiUnavailable,
    SidLookupFailed,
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

    let out = Command::new("whoami")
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
