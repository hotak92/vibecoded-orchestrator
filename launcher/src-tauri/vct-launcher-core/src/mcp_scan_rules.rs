// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! Loader for `mcp_scan_rules.toml` — the cross-language MCP scan/
//! registration rule table (v0.2.83 WP-B4).
//!
//! Rust side of a tier-(B) shared-config loader (CLAUDE.md "Share, don't
//! mirror, cross-language logic"). The Python side lives at
//! `vco_lib/mcp_scan_rules.py`; both parse the SAME
//! `vco_lib/mcp_scan_rules.toml` with the SAME semantics so install.py and
//! the launcher agree on the MCP rule DATA (env-key allowlist, secret-shaped
//! needles, the bundled/default-composed MCP name sets, the deprecated-
//! default registry). A cross-language parity test
//! (`tests/test_mcp_scan_rules_parity.py` + `tests/mcp_scan_rules_parity.rs`)
//! keeps them in lockstep — the same triangulation shape used for
//! `bundled_versions.rs` / `orchestrator-managed-paths.txt`.
//!
//! ## Embedding — compile-time, zero runtime failure mode
//!
//! The .toml is embedded into the binary at COMPILE time via `include_str!`,
//! mirroring `bundled_versions.rs`. This is the deliberate choice for WP-B4:
//! the launcher is the REPAIR tool — it must build these rule sets even when
//! the project venv is broken, so it cannot shell out to Python (tier A) to
//! get them, and it must not depend on the on-disk .toml being present at
//! runtime. `include_str!` bakes the table into the binary from the repo the
//! launcher is built from — there is no missing-file arm at run time. A
//! malformed embedded table is caught by `cargo test` in every CI run (the
//! unit tests below) and by the compile-time-embedded `LazyLock` panicking
//! on first access.
//!
//! ## Schema
//!
//! See `mcp_scan_rules.toml` itself for the canonical schema doc. Rust models
//! only the sections it consumes today (env allowlist, needles, default entry
//! names). Unknown / not-yet-consumed sections (`[bundled]`, `[deprecated.*]`)
//! are tolerated by serde (`deny_unknown_fields` is NOT set) — add an
//! accessor when a Rust consumer grows for them.

use std::collections::BTreeMap;
use std::sync::LazyLock;

use serde::Deserialize;

/// Embedded copy of the .toml, read at compile time.
///
/// Path: 4 levels up from this file
/// (`src` → `vct-launcher-core` → `src-tauri` → `launcher` → repo root),
/// then down into `vco_lib/` — the SAME shape as
/// `bundled_versions.rs`'s `include_str!`. The .toml lives under `vco_lib/`
/// so it ships in the Python wheel; the include path must follow any future
/// move in lockstep.
const MCP_SCAN_RULES_TOML: &str = include_str!("../../../../vco_lib/mcp_scan_rules.toml");

/// The format version this loader knows how to read. A future schema
/// extension bumps the .toml version and this constant in the same commit.
const SUPPORTED_FORMAT_VERSION: u32 = 1;

/// Errors raised by [`parse_str`].
///
/// We do NOT depend on `thiserror`/`anyhow` (mirrors `bundled_versions.rs`).
#[derive(Debug)]
pub enum McpScanRulesError {
    /// TOML parse error (malformed syntax or schema mismatch).
    ParseFailed { message: String },
    /// `format_version` is not the version this loader supports.
    UnsupportedVersion { found: Option<u32>, supported: u32 },
}

impl std::fmt::Display for McpScanRulesError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::ParseFailed { message } => write!(
                f,
                "Malformed MCP scan-rules table: {}. This file is the \
                 cross-language source of truth for MCP registration rule \
                 data. Re-fetch from \
                 https://github.com/hotak92/vibecoded-orchestrator.",
                message,
            ),
            Self::UnsupportedVersion { found, supported } => write!(
                f,
                "MCP scan-rules table has format_version {:?}, but this \
                 loader supports {}. Coordinate the schema bump across the \
                 Python loader (mcp_scan_rules.py) and the parity tests.",
                found, supported,
            ),
        }
    }
}

impl std::error::Error for McpScanRulesError {}

/// The parsed rule table (only the sections Rust consumes today).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct McpScanRules {
    /// [env].allowed_global_keys — order-significant.
    pub allowed_global_env_keys: Vec<String>,
    /// [env].secret_shaped_needles.
    pub secret_shaped_needles: Vec<String>,
    /// [env].non_secret_value_patterns — whole-value regexes for values that
    /// are not a secret under a secret-shaped key (paths, numbers, flags).
    pub non_secret_value_patterns: Vec<String>,
    /// [env].base64_secret_value_shape — whole-value regexes a value must ALL
    /// match to be a base64-shaped secret: the veto over
    /// `non_secret_value_patterns` (a slash-first key is not a path).
    pub base64_secret_value_shape: Vec<String>,
    /// [entries].default_names — order-significant (builder emit order).
    pub default_mcp_entry_names: Vec<String>,
    /// [bundled].all_names — every orchestrator-shipped MCP name (superset of
    /// default_mcp_entry_names). The source-of-truth for
    /// `project_mcp_servers::BUNDLED_MCP_NAMES` (v0.2.83 WP-B5). Kept sorted.
    pub bundled_mcp_names: Vec<String>,
    /// [bundled].default_disabled — bundled MCPs that ship default-disabled
    /// per project. The source-of-truth for
    /// `project_mcp_servers::BUNDLED_MCP_DEFAULT_DISABLED` (WP-B5). Subset of
    /// bundled_mcp_names.
    pub bundled_mcp_default_disabled: Vec<String>,
    /// [bundled].uninstall_scrub_names — names the uninstaller may remove.
    pub uninstall_scrub_mcp_names: Vec<String>,
    /// [bundled].uninstall_scrub_shape_gated — dual-use names for which a
    /// bare name match is not ownership evidence.
    pub uninstall_scrub_shape_gated_mcp_names: Vec<String>,
    /// [deprecated.*] — MCPs dropped from the default set, keyed by name.
    /// Python-only until v0.2.91 WP-E; the convergence engine's MCP-rows
    /// tenant now reads the SAME registry to retire stale per-project rows,
    /// so both languages agree on what "deprecated" means and on the version
    /// + reason shown to the user. `BTreeMap` so iteration order is stable
    /// (audit rows and badges must not reshuffle between runs).
    pub deprecated_default_mcps: BTreeMap<String, DeprecatedMcp>,
}

/// One `[deprecated.<name>]` table. Field semantics are documented in
/// `mcp_scan_rules.toml` itself; mirrors the Python
/// `mcp_scan_rules.deprecated_default_mcps()` shape.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
pub struct DeprecatedMcp {
    /// Release the MCP left the default set (e.g. `"v0.2.11"`).
    pub removed_in: String,
    /// Human-readable rationale, surfaced verbatim in the retirement badge.
    pub reason: String,
    /// Repo-relative path of a bundled-module manifest that re-adds it, if
    /// any. Read by the Python deferral (`install_mcp`'s "Opt-in:" line);
    /// carried here so both loaders parse the same table. It must name an
    /// embedded manifest
    /// (`bundled_manifests::tests::every_referenced_module_id_is_an_embedded_manifest`).
    #[serde(default)]
    pub opt_in_manifest: Option<String>,
    /// True when the ordinary install/update REMOVES this entry from the
    /// user's `~/.claude.json` automatically (a VCO-shaped entry inside
    /// install_root), instead of the consent-gated `--remove-deprecated-mcps`
    /// path. Default false. Read by `mcp_registration::
    /// register_default_orchestrator_mcps` (Rust) and
    /// `install_mcp.auto_scrub_mcp_entries` (Python).
    #[serde(default)]
    pub auto_scrub: bool,
}

// ── Wire schema (serde) ────────────────────────────────────────────────────

#[derive(Debug, Deserialize)]
struct RawTable {
    format_version: Option<u32>,
    env: RawEnv,
    entries: RawEntries,
    // Optional at the WIRE level so the loader's minimal round-trip test
    // fixtures (which omit [bundled]) still parse; the REAL embedded table
    // always carries it, and `bundled_mcp_names_load_expected_values` pins
    // that. A malformed/partial [bundled] in the real file surfaces as an
    // empty slice, which the same-crate WP-B5 drift test flags immediately.
    #[serde(default)]
    bundled: RawBundled,
    /// Optional at the wire level for the same fixture reason as `bundled`.
    /// The real table always carries at least `[deprecated.ollama]`, pinned by
    /// `deprecated_registry_loads_expected_values`.
    #[serde(default)]
    deprecated: BTreeMap<String, DeprecatedMcp>,
}

#[derive(Debug, Deserialize)]
struct RawEnv {
    allowed_global_keys: Vec<String>,
    secret_shaped_needles: Vec<String>,
    // Optional at the wire level so the loader's minimal round-trip fixtures
    // still parse; the real table carries it, pinned by
    // `embedded_rules_load_expected_values`.
    #[serde(default)]
    non_secret_value_patterns: Vec<String>,
    // Optional at the wire level for the same reason; an empty list vetoes
    // nothing.
    #[serde(default)]
    base64_secret_value_shape: Vec<String>,
}

#[derive(Debug, Deserialize)]
struct RawEntries {
    default_names: Vec<String>,
}

#[derive(Debug, Default, Deserialize)]
struct RawBundled {
    #[serde(default)]
    all_names: Vec<String>,
    #[serde(default)]
    default_disabled: Vec<String>,
    #[serde(default)]
    uninstall_scrub_names: Vec<String>,
    #[serde(default)]
    uninstall_scrub_shape_gated: Vec<String>,
}

/// Parse a TOML string into [`McpScanRules`]. Validates `format_version`.
///
/// Exposed for direct testing and for the parity test's file-read path;
/// production callers usually go through [`RULES`].
pub fn parse_str(toml_text: &str) -> Result<McpScanRules, McpScanRulesError> {
    let raw: RawTable = toml::from_str(toml_text).map_err(|e| McpScanRulesError::ParseFailed {
        message: e.to_string(),
    })?;
    if raw.format_version != Some(SUPPORTED_FORMAT_VERSION) {
        return Err(McpScanRulesError::UnsupportedVersion {
            found: raw.format_version,
            supported: SUPPORTED_FORMAT_VERSION,
        });
    }
    Ok(McpScanRules {
        allowed_global_env_keys: raw.env.allowed_global_keys,
        secret_shaped_needles: raw.env.secret_shaped_needles,
        non_secret_value_patterns: raw.env.non_secret_value_patterns,
        base64_secret_value_shape: raw.env.base64_secret_value_shape,
        default_mcp_entry_names: raw.entries.default_names,
        bundled_mcp_names: raw.bundled.all_names,
        bundled_mcp_default_disabled: raw.bundled.default_disabled,
        uninstall_scrub_mcp_names: raw.bundled.uninstall_scrub_names,
        uninstall_scrub_shape_gated_mcp_names: raw.bundled.uninstall_scrub_shape_gated,
        deprecated_default_mcps: raw.deprecated,
    })
}

/// Compile-time-embedded rules. Panics on first access if the build-time
/// `mcp_scan_rules.toml` is malformed — by design (the build would otherwise
/// ship a binary that crashes later with no early signal). `cargo test`
/// catches this in every CI run via the unit tests below. Mirrors
/// `bundled_versions::BUNDLED_NPM`.
pub static RULES: LazyLock<McpScanRules> = LazyLock::new(|| {
    parse_str(MCP_SCAN_RULES_TOML).unwrap_or_else(|e| {
        panic!(
            "embedded mcp_scan_rules.toml failed to load at \
             compile-time-embedded load: {}. This is a build-time error \
             promoted to runtime; rebuild the launcher binary against a \
             fixed table.",
            e
        )
    })
});

/// Env keys that MAY be written into `~/.claude.json mcpServers.*.env`.
/// Everything else is dropped. Order-significant (equality-sensitive).
pub fn allowed_global_env_keys() -> &'static [String] {
    &RULES.allowed_global_env_keys
}

/// Credential-shaped needle SEGMENTS (the DATA input for the
/// `is_secret_shaped_env_key` predicate; the segment-split + `KEY`/`*_KEY`
/// suffix logic itself stays in each language).
pub fn secret_shaped_needles() -> &'static [String] {
    &RULES.secret_shaped_needles
}

/// Whole-value regexes for values that are NOT a secret even under a
/// secret-shaped key (`[env].non_secret_value_patterns`).
pub fn non_secret_value_patterns() -> &'static [String] {
    &RULES.non_secret_value_patterns
}

/// The compiled [`non_secret_value_patterns`], each anchored `^(?:…)$` so it
/// must match the whole value (Python's `re.fullmatch`). Panics on first use
/// if a table pattern does not compile — a build-time defect caught by
/// `cargo test` (`non_secret_value_patterns_compile_and_classify`).
static NON_SECRET_VALUE_RES: LazyLock<Vec<regex::Regex>> = LazyLock::new(|| {
    non_secret_value_patterns()
        .iter()
        .map(|p| {
            regex::Regex::new(&format!("^(?:{p})$")).unwrap_or_else(|e| {
                panic!("mcp_scan_rules.toml non_secret_value_patterns entry {p:?}: {e}")
            })
        })
        .collect()
});

/// Whole-value regexes a value must ALL match to be a base64-shaped secret
/// (`[env].base64_secret_value_shape`, the veto over
/// [`non_secret_value_patterns`]).
pub fn base64_secret_value_shape() -> &'static [String] {
    &RULES.base64_secret_value_shape
}

/// The compiled [`base64_secret_value_shape`], anchored like
/// [`NON_SECRET_VALUE_RES`].
static BASE64_SHAPE_RES: LazyLock<Vec<regex::Regex>> = LazyLock::new(|| {
    base64_secret_value_shape()
        .iter()
        .map(|p| {
            regex::Regex::new(&format!("^(?:{p})$")).unwrap_or_else(|e| {
                panic!("mcp_scan_rules.toml base64_secret_value_shape entry {p:?}: {e}")
            })
        })
        .collect()
});

/// True iff `value` is not a secret VALUE even under a secret-shaped key: a
/// path, a plain number or a boolean flag — and NOT of the base64-secret
/// shape (which vetoes a slash-first key that would otherwise read as a
/// path). Same table entries and semantics as the ONE Python predicate
/// `vco_lib.secrets_audit.is_non_secret_value` (surrounding whitespace
/// trimmed, whole-value match); the shared
/// `tests/fixtures/env_secrets_parity.json` runs both. Callers pass a parsed,
/// unquoted value.
pub fn is_non_secret_value(value: &str) -> bool {
    let val = value.trim();
    let shape = &*BASE64_SHAPE_RES;
    if !shape.is_empty() && shape.iter().all(|rx| rx.is_match(val)) {
        return false;
    }
    NON_SECRET_VALUE_RES.iter().any(|rx| rx.is_match(val))
}

/// The MCP ids whose `~/.claude.json` entries are composed by the entry
/// builder (the registrar-owned / rewritable set). Order matches the
/// builder's emit order.
pub fn default_mcp_entry_names() -> &'static [String] {
    &RULES.default_mcp_entry_names
}

/// Every orchestrator-shipped MCP name (superset of
/// [`default_mcp_entry_names`]). Source-of-truth for
/// `project_mcp_servers::BUNDLED_MCP_NAMES` (v0.2.83 WP-B5).
pub fn bundled_mcp_names() -> &'static [String] {
    &RULES.bundled_mcp_names
}

/// Bundled MCPs that ship default-disabled per project. Source-of-truth for
/// `project_mcp_servers::BUNDLED_MCP_DEFAULT_DISABLED` (v0.2.83 WP-B5).
pub fn bundled_mcp_default_disabled() -> &'static [String] {
    &RULES.bundled_mcp_default_disabled
}

/// MCP names the uninstaller may remove (`[bundled].uninstall_scrub_names`).
pub fn uninstall_scrub_mcp_names() -> &'static [String] {
    &RULES.uninstall_scrub_mcp_names
}

/// Dual-use MCP names that require positive VCO shape, not just a name match.
pub fn uninstall_scrub_shape_gated_mcp_names() -> &'static [String] {
    &RULES.uninstall_scrub_shape_gated_mcp_names
}

/// MCPs dropped from the default install set, keyed by name (v0.2.91 WP-E).
///
/// Consumers: the convergence engine's `project_mcp_servers` tenant (retires
/// stale per-project rows, badged with `removed_in` + `reason`) and — on the
/// Python side, from the SAME table — install.py's consent-gated
/// `~/.claude.json` removal flow. Neither side owns the data.
pub fn deprecated_default_mcps() -> &'static BTreeMap<String, DeprecatedMcp> {
    &RULES.deprecated_default_mcps
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Sanity: the embedded .toml loads without panic and exposes the
    /// expected values. If a future edit changes the table, update this
    /// assertion in the same commit as the .toml edit (mirrors the
    /// `bundled_npm_loads_expected_keys` discipline).
    #[test]
    fn embedded_rules_load_expected_values() {
        let r = &*RULES;
        assert_eq!(
            r.allowed_global_env_keys,
            vec![
                "WEAVIATE_URL",
                "LOCAL_MODELS_URL",
                "GRPC_PORT",
                "PYTHONPATH",
                "CODE_EMBED_SERVICE_URL",
            ],
        );
        assert_eq!(
            r.secret_shaped_needles,
            vec![
                "TOKEN",
                "SECRET",
                "PAT",
                "PASSWORD",
                "PASS",
                "AUTH",
                "PGPASSWORD",
                "PWD",
                "DSN",
                "WEBHOOK",
                "CREDENTIALS",
                "CREDENTIAL",
                "PASSPHRASE",
                "APIKEY",
            ],
        );
        assert_eq!(r.default_mcp_entry_names, vec!["weaviate-kg", "playwright"],);
        assert!(!r.non_secret_value_patterns.is_empty());
    }

    /// v0.2.111 round 4: the value table compiles under the Rust engine and
    /// classifies paths / numbers / flags as non-secret, real secrets not.
    #[test]
    fn non_secret_value_patterns_compile_and_classify() {
        for v in [
            "/abs/sa.json",
            "~/x.json",
            "~",
            "/etc/app/config.yml",
            "/var/lib/app/data",
            // S1: a one-segment path is a path again; so are long real paths
            // that lack a character class or carry a non-base64 character.
            "/data",
            "/certs",
            "/Users/Name/Library/Keychains",
            "/run/secrets/db_password",
            "/srv/ssl/certs/Server2024.pem",
            "C:\\Users\\u\\.aws\\credentials",
            "D:/creds.json",
            "\\\\server\\share\\c.json",
            "24",
            "-1",
            "0.5",
            "true",
            "OFF",
            " 1 ",
        ] {
            assert!(is_non_secret_value(v), "{v:?} should be non-secret");
        }
        for v in [
            "https://u:t@host",
            "https://k@o.ingest/1",
            "ghp_realvalue",
            "/abc+def/ghi=",
            "/k9Xy2AbCdEfGhIjKlMnOpQrStUvWxYz0",
            // S1: a slash-first base64 key with a second `/`
            "/k9Xy2AbCd/EfGhIjKlMn/OpQrStUvWxYz01234",
            "/q8Lm3NvB/x2Wc7Rt/Y5uHk9Jp4Sd6Fg1Ze0Ai",
            "24h",
            "trueish",
            "",
        ] {
            assert!(!is_non_secret_value(v), "{v:?} should stay secret-shaped");
        }
    }

    /// S1: deterministic pseudo-random base64 keys drawn from the FULL
    /// alphabet (`+`, `/` and trailing `=` included), forced to start with
    /// `/`. A key carrying all three character classes is never a path; the
    /// rare draw that lacks one is skipped and counted, so the claim is
    /// exactly the veto's.
    #[test]
    fn random_slash_first_base64_keys_are_never_paths() {
        const ALPHABET: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
        let mut state: u64 = 20_261_214;
        let mut next = || {
            // xorshift64: dependency-free and stable across platforms
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            state
        };
        let mut checked = 0;
        for i in 0..400 {
            let len = if i % 2 == 0 { 40 } else { 43 };
            let mut v = String::from("/");
            for _ in 1..len {
                v.push(ALPHABET[(next() % 64) as usize] as char);
            }
            if i % 2 == 1 {
                v.push('=');
            }
            let has = |f: fn(&char) -> bool| v.chars().any(|c| f(&c));
            if !(has(char::is_ascii_uppercase)
                && has(char::is_ascii_lowercase)
                && has(char::is_ascii_digit))
            {
                continue;
            }
            checked += 1;
            assert!(!is_non_secret_value(&v), "{v:?} was classed as a path");
        }
        assert!(
            checked >= 390,
            "only {checked} draws carried all three classes"
        );
    }

    /// WP-B5: the [bundled] section drives project_mcp_servers'
    /// BUNDLED_MCP_NAMES / BUNDLED_MCP_DEFAULT_DISABLED. Pin the embedded
    /// values so a future table edit updates this assertion in the same
    /// commit (mirrors `embedded_rules_load_expected_values`).
    #[test]
    fn bundled_names_load_expected_values() {
        let r = &*RULES;
        assert_eq!(
            r.bundled_mcp_names,
            vec![
                "code-embedding",
                "excalidraw",
                "mermaid",
                "ollama",
                "playwright",
                "search",
                "vct-coordination",
                "weaviate-kg",
            ],
        );
        // v0.2.101: the diagram MCPs were the only default-disabled members and
        // were retired, so the list is now empty.
        assert!(r.bundled_mcp_default_disabled.is_empty());
        // Accessors return the same slices.
        assert_eq!(bundled_mcp_names(), r.bundled_mcp_names.as_slice());
        assert_eq!(
            bundled_mcp_default_disabled(),
            r.bundled_mcp_default_disabled.as_slice()
        );
        assert_eq!(uninstall_scrub_mcp_names(), r.uninstall_scrub_mcp_names);
        assert_eq!(
            uninstall_scrub_shape_gated_mcp_names(),
            vec!["excalidraw", "mermaid", "playwright"]
        );
    }

    /// v0.2.91 WP-E: the `[deprecated.*]` registry is now a RUST consumer too
    /// (the convergence engine retires per-project rows from it). Pin the
    /// embedded values so a table edit updates this in the same commit.
    #[test]
    fn deprecated_registry_loads_expected_values() {
        let d = deprecated_default_mcps();
        let ollama = d
            .get("ollama")
            .expect("[deprecated.ollama] must be in the embedded table");
        assert_eq!(ollama.removed_in, "v0.2.11");
        assert!(
            ollama.reason.starts_with("Ollama MCP server dropped"),
            "reason is rendered verbatim into the retirement badge: {}",
            ollama.reason
        );
        // No opt-in: the vct-ollama manifest and the ollama_mcp server it
        // installed were deleted in v0.2.11 (review R6 F50 — the pointer named
        // a file that never shipped alongside this key).
        assert_eq!(ollama.opt_in_manifest, None);
        assert!(
            !ollama.auto_scrub,
            "ollama stays consent-gated (--remove-deprecated-mcps)"
        );
        let search = d
            .get("search")
            .expect("[deprecated.search] must be in the embedded table");
        assert_eq!(search.removed_in, "v0.2.101");
        assert!(
            search.auto_scrub,
            "search is DELETED (owner: delete now + scrub) — its orphaned entry \
             must be removed by the ordinary update, not left to a consent prompt"
        );
        // v0.2.102 (owner ruling 2026-10-07, diagrams dropped): the two
        // diagram wrappers joined the auto_scrub set — their modules are
        // deleted, so a leftover VCO-shaped entry guarantees a failing
        // subprocess every session.
        for name in ["mermaid", "excalidraw"] {
            let row = d
                .get(name)
                .unwrap_or_else(|| panic!("[deprecated.{name}] must be in the embedded table"));
            assert_eq!(row.removed_in, "v0.2.102", "{name}");
            assert!(
                row.auto_scrub,
                "{name} is DELETED with the diagrams integrations — its leftover \
                 entry must be scrubbed by the ordinary update"
            );
            assert!(
                !row.reason.is_empty(),
                "{name}: the reason is rendered verbatim into the retirement badge"
            );
        }
        // Every deprecated name must be a name the orchestrator once shipped
        // — otherwise the retire pass would badge a row it does not own.
        for name in d.keys() {
            assert!(
                bundled_mcp_names().iter().any(|b| b == name),
                "[deprecated.{}] is not in [bundled].all_names — a deprecated \
                 MCP must still be recognised as orchestrator-shipped so the \
                 is_user_added discriminator stays correct",
                name
            );
        }
        // …and must NOT still be in the set the builder composes.
        for name in d.keys() {
            assert!(
                !default_mcp_entry_names().iter().any(|b| b == name),
                "[deprecated.{}] is still in [entries].default_names — the \
                 convergence engine would seed and retire it on the same pass",
                name
            );
        }
    }

    #[test]
    fn parse_str_round_trip() {
        let sample = r#"
format_version = 1
[env]
allowed_global_keys = ["A", "B"]
secret_shaped_needles = ["TOKEN"]
[entries]
default_names = ["x", "y"]
"#;
        let r = parse_str(sample).expect("parse ok");
        assert_eq!(r.allowed_global_env_keys, vec!["A", "B"]);
        assert_eq!(r.secret_shaped_needles, vec!["TOKEN"]);
        assert_eq!(r.default_mcp_entry_names, vec!["x", "y"]);
    }

    #[test]
    fn wrong_format_version_errors() {
        let sample = r#"
format_version = 999
[env]
allowed_global_keys = ["A"]
secret_shaped_needles = ["TOKEN"]
[entries]
default_names = ["x"]
"#;
        let err = parse_str(sample).expect_err("must reject unknown version");
        match err {
            McpScanRulesError::UnsupportedVersion { found, supported } => {
                assert_eq!(found, Some(999));
                assert_eq!(supported, 1);
            }
            other => panic!("expected UnsupportedVersion, got {:?}", other),
        }
    }

    #[test]
    fn missing_section_errors() {
        // No [entries] table → serde must reject.
        let sample = r#"
format_version = 1
[env]
allowed_global_keys = ["A"]
secret_shaped_needles = ["TOKEN"]
"#;
        let err = parse_str(sample).expect_err("missing [entries] must error");
        match err {
            McpScanRulesError::ParseFailed { .. } => {}
            other => panic!("expected ParseFailed, got {:?}", other),
        }
    }

    #[test]
    fn unknown_sections_tolerated() {
        // [bundled] / [deprecated.*] are in the real file and not modelled
        // by Rust today. Must not error (forward-compat).
        let sample = r#"
format_version = 1
[env]
allowed_global_keys = ["A"]
secret_shaped_needles = ["TOKEN"]
[entries]
default_names = ["x"]
[bundled]
all_names = ["x", "y", "z"]
default_disabled = ["y"]
[deprecated.ollama]
removed_in = "v0.2.11"
reason = "x"
opt_in_manifest = "y"
"#;
        let r = parse_str(sample).expect("unknown sections must parse cleanly");
        assert_eq!(r.default_mcp_entry_names, vec!["x"]);
    }
}
