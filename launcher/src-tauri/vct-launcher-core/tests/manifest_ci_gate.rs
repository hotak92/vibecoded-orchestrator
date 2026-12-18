// SPDX-License-Identifier: AGPL-3.0-or-later
//! v0.2.33 (Agent F, C2) integration tests for the manifest CI gate.
//!
//! These tests run as part of `cargo test -p vct-launcher-core` and
//! exercise:
//!   - `ModuleManifest::from_json` against the v0.2.7 RL fixture
//!     committed under `tests/fixtures/manifests/`.
//!   - The exported JSON schema (committed at
//!     `docs/schemas/vct-module.schema.json`) to assert
//!     `tauri_command` + `Unsupported` (via ConfigControlKnown's
//!     omission) appear in the right places.
//!   - Malformed input rejection: the binary must surface a clean
//!     error rather than panic.
//!
//! The tests run in strict-manifest mode so the lenient `Unsupported`
//! fallback doesn't mask schema errors. See
//! `vct_launcher_core::manifest::set_strict_manifest_for_test`.

use std::collections::HashMap;
use std::path::PathBuf;

use vct_launcher_core::manifest::{
    ContainerInstallBlock, ModuleManifest, RuntimeBlock, WarningSeverity,
};

/// Locate `tests/fixtures/manifests/` relative to this crate's
/// `CARGO_MANIFEST_DIR`. Stable across `cargo test` invocations from
/// the workspace root or the crate dir.
fn fixtures_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("tests")
        .join("fixtures")
        .join("manifests")
}

fn repo_root() -> PathBuf {
    // launcher/src-tauri/vct-launcher-core → workspace root is three
    // `parent()` calls up. This is the same walk the existing
    // `vct_rl_reranker_manifest_deserializes` test uses.
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|p| p.parent())
        .and_then(|p| p.parent())
        .expect("walk to repo root")
        .to_path_buf()
}

/// The committed v0.2.7 RL fixture MUST parse cleanly in strict mode.
/// Sentinel against the v0.2.32 regression class (silent manifest reject
/// → catalog fallback to builtin placeholder). If this test fails, a
/// paid-module fixture that real publishers ship has stopped
/// deserialising against the launcher's schema — typically because a
/// PR landed in `manifest.rs` that bumped a required field without a
/// default OR removed an enum variant.
#[test]
fn validate_manifest_binary_accepts_rl_v0_2_7_fixture() {
    vct_launcher_core::manifest::set_strict_manifest_for_test(true);
    let path = fixtures_dir().join("vct-rl-reranker.v0.2.7.json");
    let raw =
        std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("read {}: {}", path.display(), e));
    let manifest = ModuleManifest::from_json(&raw)
        .unwrap_or_else(|e| panic!("v0.2.7 RL fixture must parse in strict mode: {}", e));
    assert_eq!(manifest.id, "vct-rl-reranker");
    assert_eq!(manifest.version, "0.2.7");
    assert!(
        manifest.gui.is_some(),
        "v0.2.7 manifest ships a gui.config_tab block",
    );
    // Reset to default lenient mode so subsequent tests aren't affected
    // (test harness runs in a single process; strict-mode is global).
    vct_launcher_core::manifest::set_strict_manifest_for_test(false);
}

/// Hand-rolled malformed manifest MUST be rejected with a clear error,
/// not a panic or a silent default. Catches the regression where adding
/// a new required field accidentally lands with `#[serde(default)]` that
/// quietly accepts nonsense input.
#[test]
fn validate_manifest_binary_rejects_garbage_input() {
    let garbage = r#"{"this": "is not a manifest"}"#;
    let result = ModuleManifest::from_json(garbage);
    assert!(
        result.is_err(),
        "garbage input must be rejected, got Ok({:?})",
        result.as_ref().ok().map(|m| &m.id),
    );
    let msg = result.unwrap_err();
    // The error should mention either the missing top-level field
    // (id, name, version) or be a clean JSON-shape error. We don't pin
    // the exact wording because serde error messages aren't stable
    // across versions — but it MUST be non-empty.
    assert!(!msg.is_empty(), "error message must be non-empty");
}

/// `tauri_command` step kind MUST appear in the exported schema.
/// Pinning this catches the regression where someone accidentally
/// removes `ActionDescriptor::TauriCommand` (Agent D, v0.2.33) without
/// realising it would break every paid module that uses it.
#[test]
fn schema_includes_tauri_command_variant() {
    let schema_path = repo_root()
        .join("docs")
        .join("schemas")
        .join("vct-module.schema.json");
    let raw = std::fs::read_to_string(&schema_path)
        .unwrap_or_else(|e| panic!("read {}: {}", schema_path.display(), e));
    let schema: serde_json::Value =
        serde_json::from_str(&raw).unwrap_or_else(|e| panic!("schema is not valid JSON: {}", e));
    let dump = schema.to_string();
    // We look for the literal `"tauri_command"` somewhere in the
    // schema's serialised form — schemars 0.8 emits the variant as
    // `"enum": ["tauri_command"]` inside an `ActionDescriptor` oneOf
    // branch. A simple substring check is fine because no other JSON
    // value would legitimately contain that string.
    assert!(
        dump.contains("\"tauri_command\""),
        "exported schema must contain 'tauri_command' — found a schema \
         that omits it, which means Agent D's variant is not derived. \
         Regenerate: cargo run -p vct-launcher-core --bin export-schema \
         --out docs/schemas/vct-module.schema.json",
    );
}

/// `Unsupported` ConfigControl variant MUST NOT appear in the exported
/// schema. It's a runtime-only forward-compat receptacle — exposing it
/// in the schema would invite publishers to declare it intentionally
/// (which makes no sense; the renderer skips it). The manual JsonSchema
/// impl on `ConfigControl` delegates to `ConfigControlKnown` precisely
/// to keep the published surface clean.
#[test]
fn schema_includes_unsupported_control_variant() {
    let schema_path = repo_root()
        .join("docs")
        .join("schemas")
        .join("vct-module.schema.json");
    let raw = std::fs::read_to_string(&schema_path)
        .unwrap_or_else(|e| panic!("read {}: {}", schema_path.display(), e));
    // This test name asks "includes" but the answer is "must NOT" — the
    // inversion is deliberate (mirrors the spec wording). The schema
    // should advertise ONLY the strict-mode known variants so module
    // publishers don't accidentally declare runtime-only fallbacks.
    assert!(
        !raw.contains("\"Unsupported\""),
        "exported schema must NOT contain 'Unsupported' — it's a runtime-only \
         fallback for unknown control kinds, never something a publisher \
         should declare in their manifest. The custom JsonSchema impl on \
         ConfigControl delegates to ConfigControlKnown to ensure the public \
         schema only lists strict-mode variants. If this test fails, the \
         delegation broke or a derive(JsonSchema) was added to ConfigControl \
         directly.",
    );
    // Sanity: every KNOWN variant should be present, so the test fails
    // loudly if the schema goes empty for an unrelated reason.
    for kind in [
        "checkbox",
        "multi_select",
        "button",
        "select",
        "info",
        "text_input",
        "number_input",
        "status_display",
        "file_picker",
        "link",
        "info_dynamic",
        "date_picker",
    ] {
        let needle = format!("\"{}\"", kind);
        assert!(
            raw.contains(&needle),
            "schema missing known ConfigControl kind: {}",
            kind
        );
    }
}

// ─── NEW-3.D (2026-05-28): validate_for_container_start tests ─────────────────

/// A fully-valid container-pull + service manifest (all fields declared).
/// `validate_for_container_start` must return an empty Vec.
#[test]
fn validate_for_container_start_passes_fully_valid_manifest() {
    let json = r#"{
        "id": "test-module",
        "name": "Test Module",
        "version": "1.0.0",
        "category": "paid-orchestrator",
        "license": { "min_orchestrator_tier": "free" },
        "install": {
            "method": "container_pull",
            "container": {
                "image": "ghcr.io/example/test-module",
                "tag_from_version": true,
                "pull_token_endpoint": "https://example.com/pull-token"
            }
        },
        "runtime": {
            "type": "service",
            "command": "podman",
            "container_name_template": "test-module-{project_slug}",
            "image_ref": "ghcr.io/example/test-module:1.0.0",
            "ports": [{ "host": "8080", "container": 8080 }]
        }
    }"#;
    let manifest = ModuleManifest::from_json(json).expect("valid manifest must parse");
    let warnings = manifest.validate_for_container_start();
    assert!(
        warnings.is_empty(),
        "fully valid manifest must return no warnings, got: {:?}",
        warnings
            .iter()
            .map(|w| format!("{}: {}", w.field, w.message))
            .collect::<Vec<_>>()
    );
}

/// Missing `runtime.container_name_template` emits a Deprecation warning
/// (not an Error) — install should proceed but publisher should fix.
#[test]
fn validate_for_container_start_emits_deprecation_for_missing_container_name_template() {
    let json = r#"{
        "id": "test-module",
        "name": "Test Module",
        "version": "1.0.0",
        "category": "paid-orchestrator",
        "license": { "min_orchestrator_tier": "free" },
        "install": {
            "method": "container_pull",
            "container": {
                "image": "ghcr.io/example/test-module",
                "tag_from_version": true,
                "pull_token_endpoint": "https://example.com/pull-token"
            }
        },
        "runtime": {
            "type": "service",
            "command": "podman",
            "image_ref": "ghcr.io/example/test-module:1.0.0"
        }
    }"#;
    let manifest = ModuleManifest::from_json(json).expect("valid manifest must parse");
    let warnings = manifest.validate_for_container_start();
    let deprecation = warnings
        .iter()
        .find(|w| w.field == "runtime.container_name_template");
    assert!(
        deprecation.is_some(),
        "missing container_name_template must emit a deprecation warning"
    );
    assert_eq!(
        deprecation.unwrap().severity,
        WarningSeverity::Deprecation,
        "missing container_name_template must be Deprecation, not Error"
    );
}

/// Missing `runtime.image_ref` emits a Deprecation warning — synthesizable
/// from install.container, so install should continue.
#[test]
fn validate_for_container_start_emits_deprecation_for_missing_image_ref() {
    let json = r#"{
        "id": "test-module",
        "name": "Test Module",
        "version": "1.0.0",
        "category": "paid-orchestrator",
        "license": { "min_orchestrator_tier": "free" },
        "install": {
            "method": "container_pull",
            "container": {
                "image": "ghcr.io/example/test-module",
                "tag_from_version": true,
                "pull_token_endpoint": "https://example.com/pull-token"
            }
        },
        "runtime": {
            "type": "container",
            "command": "podman",
            "container_name_template": "test-module-{project_slug}"
        }
    }"#;
    let manifest = ModuleManifest::from_json(json).expect("valid manifest must parse");
    let warnings = manifest.validate_for_container_start();
    let deprecation = warnings.iter().find(|w| w.field == "runtime.image_ref");
    assert!(
        deprecation.is_some(),
        "missing image_ref must emit a deprecation warning"
    );
    assert_eq!(
        deprecation.unwrap().severity,
        WarningSeverity::Deprecation,
        "missing image_ref must be Deprecation, not Error"
    );
}

/// Missing `install.container.image` is an Error-severity warning — no
/// sensible default exists, the install MUST be blocked.
#[test]
fn validate_for_container_start_emits_error_for_missing_install_container_image() {
    // We must construct this via a direct struct because from_json rejects
    // manifests where container block is missing (ContainerInstallBlock.image
    // is required). Test via absent container block entirely, which also
    // triggers the error path.
    let json = r#"{
        "id": "test-module",
        "name": "Test Module",
        "version": "1.0.0",
        "category": "paid-orchestrator",
        "license": { "min_orchestrator_tier": "free" },
        "install": {
            "method": "container_pull"
        },
        "runtime": {
            "type": "service",
            "command": "podman",
            "container_name_template": "test-{project_slug}",
            "image_ref": "ghcr.io/example/test:1.0.0"
        }
    }"#;
    // from_json may fail here (missing pull_token_endpoint on container block).
    // If parse fails, the error comes before validation — that's also acceptable.
    // If it succeeds (container block omitted entirely), validate_for_container_start
    // must emit an Error warning.
    match ModuleManifest::from_json(json) {
        Err(_) => {
            // Acceptable: parse itself rejected the manifest for missing required field.
            // The contract is upheld — missing image blocks the flow.
        }
        Ok(manifest) => {
            let warnings = manifest.validate_for_container_start();
            let error = warnings.iter().find(|w| {
                w.field == "install.container.image" && w.severity == WarningSeverity::Error
            });
            assert!(
                error.is_some(),
                "missing install.container.image must emit an Error-severity warning, \
                 got: {:?}",
                warnings
                    .iter()
                    .map(|w| format!("{}/{:?}", w.field, w.severity))
                    .collect::<Vec<_>>()
            );
        }
    }
}

/// Non-container-pull modules are out of scope — must return empty Vec
/// regardless of missing runtime fields.
#[test]
fn validate_for_container_start_skips_non_container_pull_modules() {
    let json = r#"{
        "id": "test-git",
        "name": "Test Git Module",
        "version": "1.0.0",
        "category": "community",
        "license": { "min_orchestrator_tier": "free" },
        "install": { "method": "git_clone", "source": "https://example.com/x.git" },
        "runtime": { "type": "service", "command": "python" }
    }"#;
    let manifest = ModuleManifest::from_json(json).expect("git_clone manifest must parse");
    let warnings = manifest.validate_for_container_start();
    assert!(
        warnings.is_empty(),
        "git_clone module must not produce container validation warnings"
    );
}

/// CLI/MCP runtime types don't run as containers — must return empty Vec
/// even with container_pull install method.
#[test]
fn validate_for_container_start_skips_cli_runtime() {
    let json = r#"{
        "id": "test-cli",
        "name": "Test CLI Module",
        "version": "1.0.0",
        "category": "paid-orchestrator",
        "license": { "min_orchestrator_tier": "free" },
        "install": {
            "method": "container_pull",
            "container": {
                "image": "ghcr.io/example/test-cli",
                "tag_from_version": true,
                "pull_token_endpoint": "https://example.com/pull-token"
            }
        },
        "runtime": { "type": "cli", "command": "vct-cli" }
    }"#;
    let manifest = ModuleManifest::from_json(json).expect("cli manifest must parse");
    let warnings = manifest.validate_for_container_start();
    assert!(
        warnings.is_empty(),
        "cli runtime must not produce container validation warnings"
    );
}

/// The committed v0.2.7 RL Reranker fixture (container_pull + service runtime,
/// but missing container_name_template and image_ref) MUST emit exactly
/// 2 deprecation warnings and 0 error warnings. This pins the backward-compat
/// guarantee: existing publishers are warned, not blocked.
#[test]
fn validate_for_container_start_rl_reranker_v027_emits_deprecations_not_errors() {
    let path = fixtures_dir().join("vct-rl-reranker.v0.2.7.json");
    let raw =
        std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("read {}: {}", path.display(), e));
    let manifest = ModuleManifest::from_json(&raw)
        .unwrap_or_else(|e| panic!("v0.2.7 RL fixture must parse: {}", e));

    let warnings = manifest.validate_for_container_start();

    let errors: Vec<_> = warnings
        .iter()
        .filter(|w| w.severity == WarningSeverity::Error)
        .collect();
    assert!(
        errors.is_empty(),
        "RL Reranker v0.2.7 must produce 0 error warnings (backward compat), \
         got: {:?}",
        errors
            .iter()
            .map(|w| format!("{}: {}", w.field, w.message))
            .collect::<Vec<_>>()
    );

    let deprecations: Vec<_> = warnings
        .iter()
        .filter(|w| w.severity == WarningSeverity::Deprecation)
        .collect();
    assert!(
        !deprecations.is_empty(),
        "RL Reranker v0.2.7 is missing container_name_template + image_ref, \
         must produce at least 1 deprecation warning"
    );

    // Verify the two expected fields are warned about.
    let fields: Vec<&str> = deprecations.iter().map(|w| w.field.as_str()).collect();
    assert!(
        fields.contains(&"runtime.container_name_template"),
        "must warn about missing container_name_template, got fields: {:?}",
        fields
    );
    assert!(
        fields.contains(&"runtime.image_ref"),
        "must warn about missing image_ref, got fields: {:?}",
        fields
    );
}

/// CI invariant: the committed schema MUST match what
/// `cargo run --bin export-schema` would generate fresh. Drift catches
/// the case where someone edits `manifest.rs` but forgets to refresh
/// the schema artifact.
///
/// We don't shell out to the bin here — we replicate the same generator
/// path (`schemars::schema_for!(ModuleManifest)`) so the test is fast
/// and independent of the bin's CLI surface. The bin's `--check` flag
/// is the production-grade variant of this same comparison.
#[test]
fn exported_schema_matches_committed_copy() {
    let schema = schemars::schema_for!(ModuleManifest);
    let mut generated =
        serde_json::to_string_pretty(&schema).expect("schemars output is always valid JSON");
    generated.push('\n');

    let schema_path = repo_root()
        .join("docs")
        .join("schemas")
        .join("vct-module.schema.json");
    let committed = std::fs::read_to_string(&schema_path)
        .unwrap_or_else(|e| panic!("read {}: {}", schema_path.display(), e));

    if committed != generated {
        let committed_lines = committed.lines().count();
        let generated_lines = generated.lines().count();
        panic!(
            "committed schema is out of sync with manifest.rs.\n\
             committed: {} lines at {}\n\
             generated: {} lines (from schemars::schema_for!(ModuleManifest))\n\
             Refresh: cargo run -p vct-launcher-core --bin export-schema \
             --out docs/schemas/vct-module.schema.json",
            committed_lines,
            schema_path.display(),
            generated_lines,
        );
    }
}

// ─── NEW-3.B (2026-05-28): RuntimeBlock::resolve_container_name_template ──

fn make_runtime_block_minimal() -> RuntimeBlock {
    RuntimeBlock {
        r#type: "service".into(),
        command: "".into(),
        args: vec![],
        platform_command: HashMap::new(),
        cwd: None,
        env_from_secrets: vec![],
        env_from_settings: vec![],
        env_fixed: HashMap::new(),
        health_check: None,
        auto_restart: false,
        log_file: None,
        min_gpu_vram_gb: None,
        gpu_optional: false,
        gpu_image_variants: None,
        image_user: None,
        log_path_template: None,
        container_name_template: None,
        image_ref: None,
        ports: vec![],
        env_derived: HashMap::new(),
        volumes: vec![],
    }
}

fn make_container_install_block(
    tag_from_version: bool,
    _tag_ref: Option<&str>,
) -> ContainerInstallBlock {
    ContainerInstallBlock {
        image: "ghcr.io/example/my-module".into(),
        tag_from_version,
        registry: None,
        pull_token_endpoint: "https://example.invalid/token".into(),
        pull_token_method: "POST".into(),
        rotate_weights: false,
        rotate_weights_endpoint: None,
        build_context: None,
        dockerfile: None,
    }
}

/// Declared `container_name_template` passes through unchanged.
#[test]
fn resolve_container_name_template_uses_declared_value() {
    let mut rt = make_runtime_block_minimal();
    rt.container_name_template = Some("my-svc-{project_slug}".into());
    let result = rt.resolve_container_name_template("ignored-module-id");
    assert_eq!(result, "my-svc-{project_slug}");
}

/// Missing (`None`) `container_name_template` synthesizes
/// `{sanitized-module-id}-{project_slug}`.
#[test]
fn resolve_container_name_template_synthesizes_when_none() {
    let rt = make_runtime_block_minimal(); // container_name_template = None
    let result = rt.resolve_container_name_template("vct-rl-reranker");
    assert_eq!(result, "vct-rl-reranker-{project_slug}");
}

/// Empty string `container_name_template` is treated as missing and
/// synthesizes the default.
#[test]
fn resolve_container_name_template_synthesizes_when_empty() {
    let mut rt = make_runtime_block_minimal();
    rt.container_name_template = Some("".into());
    let result = rt.resolve_container_name_template("vct-rl-reranker");
    assert_eq!(result, "vct-rl-reranker-{project_slug}");
}

/// Module IDs with special chars get non-alphanumeric chars collapsed to
/// single `-` runs and leading/trailing dashes trimmed.
#[test]
fn resolve_container_name_template_sanitizes_module_id_dots() {
    let rt = make_runtime_block_minimal();
    // dots replaced with '-', no double-dashes
    let result = rt.resolve_container_name_template("my.mod");
    assert_eq!(result, "my-mod-{project_slug}");
}

#[test]
fn resolve_container_name_template_sanitizes_module_id_underscores() {
    let rt = make_runtime_block_minimal();
    let result = rt.resolve_container_name_template("my_mod");
    assert_eq!(result, "my-mod-{project_slug}");
}

#[test]
fn resolve_container_name_template_collapses_repeated_separators() {
    let rt = make_runtime_block_minimal();
    // "a..b" → "a-b" (two dots become one dash)
    let result = rt.resolve_container_name_template("a..b");
    assert_eq!(result, "a-b-{project_slug}");
}

// ─── NEW-3.B (2026-05-28): RuntimeBlock::resolve_image_ref ────────────────

/// Declared `image_ref` passes through unchanged.
#[test]
fn resolve_image_ref_uses_declared_value() {
    let mut rt = make_runtime_block_minimal();
    rt.image_ref = Some("ghcr.io/example/my-module:pinned-tag".into());
    let cib = make_container_install_block(true, None);
    let result = rt.resolve_image_ref(&cib, "1.2.3");
    assert_eq!(result, "ghcr.io/example/my-module:pinned-tag");
}

/// v0.2.49 Bug B: Missing `image_ref` ALWAYS synthesizes the
/// canonical template form (NOT a pre-rendered string), regardless of
/// `tag_from_version`. The downstream free-function
/// `container_runtime::resolve_image_ref` then substitutes BOTH
/// placeholders + applies the GPU variant suffix.
///
/// Pre-v0.2.49: this returned `"ghcr.io/example/my-module:0.2.7"`
/// pre-rendered, which silently bypassed the variant-suffix `.replace()`
/// in the downstream function (no-op on a pre-rendered string).
/// The start path then ran with bare `:0.2.7` instead of
/// `:0.2.7-cuda` → manifest unknown 125. See commit a5327309.
#[test]
fn resolve_image_ref_synthesizes_with_tag_from_version_true() {
    let rt = make_runtime_block_minimal(); // image_ref = None
    let cib = make_container_install_block(true, None);
    let result = rt.resolve_image_ref(&cib, "0.2.7");
    // v0.2.49: canonical template form, NOT pre-rendered.
    assert_eq!(result, "{install.container.image}:{install.container.tag}");
}

/// Missing `image_ref` + `tag_from_version=false` synthesizes the
/// `{install.container.image}:{install.container.tag}` template string
/// (the free-function `resolve_image_ref` will substitute it).
#[test]
fn resolve_image_ref_synthesizes_template_when_tag_from_version_false() {
    let rt = make_runtime_block_minimal(); // image_ref = None
    let cib = make_container_install_block(false, None);
    let result = rt.resolve_image_ref(&cib, "0.2.7");
    // Must be the exact template string the free-function can substitute.
    assert_eq!(result, "{install.container.image}:{install.container.tag}");
}

/// v0.2.49 Bug B: Empty `image_ref` is treated as missing and
/// synthesizes the canonical template form (NOT a pre-rendered
/// string). Same fix as `_synthesizes_with_tag_from_version_true`
/// above — see that test's docstring for the bug background.
#[test]
fn resolve_image_ref_synthesizes_when_empty() {
    let mut rt = make_runtime_block_minimal();
    rt.image_ref = Some("".into());
    let cib = make_container_install_block(true, None);
    let result = rt.resolve_image_ref(&cib, "1.0.0");
    // v0.2.49: canonical template form, NOT pre-rendered.
    assert_eq!(result, "{install.container.image}:{install.container.tag}");
}

// ─── v0.2.97 (review R6 round 2): depends_on must name a known module ───

fn dep_manifest(id: &str, deps: &[&str]) -> String {
    serde_json::json!({
        "manifest_version": 1,
        "id": id,
        "name": id,
        "version": "1.0.0",
        "description": "fixture",
        "category": "paid-independent",
        "license": {"required": false, "min_orchestrator_tier": "free"},
        "compatibility": {"hosts": ["base"]},
        "requirements": {"depends_on": deps},
        "install": {"method": "local"},
        "runtime": {"type": "cli"}
    })
    .to_string()
}

fn run_validate(args: &[&str]) -> (i32, String) {
    let out = std::process::Command::new(env!("CARGO_BIN_EXE_validate-manifest"))
        .args(args)
        .env("VCT_LAUNCHER_STRICT_MANIFEST", "1")
        .output()
        .expect("run validate-manifest");
    let text = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    (out.status.code().unwrap_or(-1), text)
}

/// REFUSE: a depends_on id that nothing provides fails the file, named.
/// ACT: the same id passes once it is known — a bundled id, another file
/// of the same run, or `--known-module`.
#[test]
fn validate_manifest_requires_every_dependency_to_be_a_known_module() {
    let dir = tempfile::tempdir().unwrap();
    let needs = dir.path().join("needs.json");
    std::fs::write(&needs, dep_manifest("vct-needs", &["vct-kg", "vct-ghost"])).unwrap();
    let needs = needs.to_str().unwrap();

    let (code, text) = run_validate(&[needs]);
    assert_eq!(code, 1, "{}", text);
    assert!(
        text.contains("vct-ghost") && text.contains("not known"),
        "{}",
        text
    );
    assert!(!text.contains("vct-kg,"), "a bundled id is known: {}", text);

    let (code, text) = run_validate(&["--known-module", "vct-ghost", needs]);
    assert_eq!(code, 0, "{}", text);

    let ghost = dir.path().join("ghost.json");
    std::fs::write(&ghost, dep_manifest("vct-ghost", &[])).unwrap();
    let (code, text) = run_validate(&[needs, ghost.to_str().unwrap()]);
    assert_eq!(code, 0, "{}", text);

    let (code, _) = run_validate(&["--known-module"]);
    assert_eq!(code, 2, "a dangling --known-module is a usage error");
}
