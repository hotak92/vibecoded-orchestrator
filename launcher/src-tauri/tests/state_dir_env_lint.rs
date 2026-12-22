// SPDX-License-Identifier: AGPL-3.0-or-later
//! Source-shape lint: mutating `VCT_STATE_DIR` is allowed in EXACTLY ONE file.
//!
//! ## What this pins, and why a test rather than a comment
//!
//! `vct_launcher_core::paths::vct_root_dir()` resolves `$VCT_STATE_DIR` first
//! and `<home>/.vct` second. Tests redirect the var so their writes land in a
//! scratch dir. Environment variables are PROCESS-global, so the discipline
//! only holds if every test RESTORES the prior value — a test that ends with a
//! bare `remove_var("VCT_STATE_DIR")` destroys any outer redirect, and every
//! test after it in that binary resolves `vct_root_dir()` to the developer's
//! REAL `~/.vct`.
//!
//! That is not hypothetical. Before v0.2.92 this workspace had 49 such
//! `remove_var` sites plus 20 `set_var`s with no restore at all, across 21
//! files. Measured on the unfixed tree — `cargo test --workspace` under
//! `VCT_STATE_DIR=<scratch>` with `HOME` pointed at a decoy:
//!
//!   * the scratch dir received ONE file (`keyring.pace`);
//!   * the decoy home received a COMPLETE live state directory —
//!     `launcher.db` (626 KB, freshly migrated), `hub.pid`, `hub.port`,
//!     `hub.token`, `hub.db` + WAL, `logs/hub.<date>.log`.
//!
//! Unshielded, those writes land on the user's real install: `Db::open` runs
//! migrations, prune and backfill against their production `launcher.db`.
//!
//! Step 23 (v0.2.21) already shipped the correct helpers
//! (`vct_launcher_core::test_env`). They were OPTIONAL, and 21 files went on
//! hand-rolling the block anyway. **A convention that is not enforced is a
//! convention that decays**, so this makes reintroducing the shape a BUILD
//! FAILURE at the point of the mistake, with the replacement named.
//!
//! ## Scope
//!
//! `set_var("VCT_STATE_DIR"` and `remove_var("VCT_STATE_DIR")` in any `.rs`
//! file under `launcher/src-tauri/`, excluding `target/` and the one
//! sanctioned home, `vct-launcher-core/src/test_env.rs`.
//!
//! Both spellings are banned, not just `remove_var`: a `set_var` with no
//! restore leaves the next test pointed at a deleted tempdir, and it is the
//! shape a new hand-rolled block starts from. Every mutation goes through the
//! helpers, which is what makes "restores the PRIOR value" checkable in one
//! place instead of 118.
//!
//! Comments are stripped before matching, so prose that MENTIONS the banned
//! call (this module's own header does) is not a finding.
//!
//! ## v0.2.112 — the second key: `VCT_TEST_HOME`
//!
//! The same ban, for the same reason, covers `VCT_TEST_HOME` (read first by
//! `vct_launcher_core::paths::user_home_dir`, the ONE Rust home lookup): it
//! is set only through `vct_launcher_core::test_env` (`env_guard` /
//! `home_guard` / `state_dir_guard_with`), never by a literal `set_var` /
//! `remove_var` elsewhere. A bare unset there has the same shape as the
//! `VCT_STATE_DIR` one — it destroys an outer redirect and sends the rest of
//! the binary to the developer's REAL home (`~/.claude.json`,
//! `~/.claude/settings.json`, the sibling `~/.vct*/launcher.db` walk). It
//! replaced the file-specific `VCT_CLAUDE_JSON_PATH` of the same cycle: one
//! key for the whole home, so no path can be steered apart from the others.
//!
//! A second scan pins the resolver's ONE home for `.claude.json`: no other
//! `.rs` file under the launcher crate's `src/` may build that path from a
//! home directory itself. Two uninstall paths did (`commands/modules.rs`),
//! which is how a hand-rolled copy makes an override unreachable. A third
//! (`the_home_directory_is_looked_up_in_one_place_only`) bans asking the OS
//! for the home anywhere but the resolver.
//!
//! Fixture-path resolution mirrors `check_state_lint.rs`.

use std::path::{Path, PathBuf};

/// `<repo>/launcher/src-tauri/` at test time.
fn src_tauri_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
}

/// The single file allowed to mutate the variable. Relative to
/// [`src_tauri_dir`]; compared component-wise so the check is separator-
/// agnostic (Windows `\` vs POSIX `/`).
const SANCTIONED: &[&str] = &["vct-launcher-core", "src", "test_env.rs"];

fn is_sanctioned(path: &Path, root: &Path) -> bool {
    let Ok(rel) = path.strip_prefix(root) else {
        return false;
    };
    rel.components()
        .map(|c| c.as_os_str().to_string_lossy().into_owned())
        .eq(SANCTIONED.iter().map(|s| s.to_string()))
}

/// Every `.rs` file under `dir`, recursively, skipping build output.
fn rust_sources(dir: &Path, out: &mut Vec<PathBuf>) {
    let Ok(entries) = std::fs::read_dir(dir) else {
        return;
    };
    for entry in entries.filter_map(|e| e.ok()) {
        let path = entry.path();
        let name = entry.file_name();
        if path.is_dir() {
            // `target/` holds vendored dependency sources; `.git` is noise.
            if name == std::ffi::OsStr::new("target") || name == std::ffi::OsStr::new(".git") {
                continue;
            }
            rust_sources(&path, out);
        } else if path.extension().and_then(|e| e.to_str()) == Some("rs") {
            out.push(path);
        }
    }
}

/// Strip `//` line comments so prose mentioning the banned call is not a
/// finding. Crude on purpose (a `//` inside a string literal truncates the
/// line early) — which can only make the lint MORE permissive, never produce
/// a spurious failure.
fn strip_line_comments(src: &str) -> String {
    src.lines()
        .map(|l| match l.find("//") {
            Some(i) => &l[..i],
            None => l,
        })
        .collect::<Vec<_>>()
        .join("\n")
}

const BANNED: &[&str] = &[
    "set_var(\"VCT_STATE_DIR\"",
    "remove_var(\"VCT_STATE_DIR\")",
    "set_var(\"VCT_TEST_HOME\"",
    "remove_var(\"VCT_TEST_HOME\")",
];

/// The scan itself, over any directory. Separated from the assertion so the
/// SAME code can be pointed at a synthetic tree that DOES contain the banned
/// shape — see `scan_finds_planted_offenders_in_a_synthetic_tree`.
///
/// A lint with no negative case is a lint nobody has proven can fail. This
/// repo has already shipped a scanner that silently matched nothing.
fn scan(root: &Path) -> Vec<String> {
    let mut files = Vec::new();
    rust_sources(root, &mut files);
    let mut findings = Vec::new();
    for file in &files {
        if is_sanctioned(file, root) {
            continue;
        }
        let Ok(raw) = std::fs::read_to_string(file) else {
            continue;
        };
        let src = strip_line_comments(&raw);
        for (idx, line) in src.lines().enumerate() {
            for needle in BANNED {
                if line.contains(needle) {
                    findings.push(format!(
                        "{}:{}: {}",
                        file.strip_prefix(root).unwrap_or(file).display(),
                        idx + 1,
                        needle
                    ));
                }
            }
        }
    }
    findings.sort();
    findings
}

#[test]
fn vct_state_dir_is_mutated_only_through_the_shared_test_env_helpers() {
    let root = src_tauri_dir();
    assert!(root.is_dir(), "unexpected build layout: {}", root.display());

    let findings = scan(&root);
    assert!(
        findings.is_empty(),
        "`VCT_STATE_DIR` may only be mutated inside \
         `vct-launcher-core/src/test_env.rs`.\n\n\
         Use the shared helpers instead — they take the workspace-wide \
         `GLOBAL_ENV_MUTEX` and restore the PRIOR value from `Drop` (so a \
         panicking assertion cannot skip the restore):\n\n  \
         let sd = vct_launcher_core::test_env::state_dir_guard();   // async-safe\n  \
         vct_launcher_core::test_env::with_state_dir(|root| {{ ... }});\n  \
         let _e = vct_launcher_core::test_env::env_guard(&[(\"VCT_STATE_DIR\", v)]);\n\n\
         Why this is banned rather than merely discouraged: a bare \
         `remove_var` restores the var to UNSET, which is only correct when it \
         WAS unset. When an outer redirect existed — the frozen pre-tag gate \
         run, CI, or a developer protecting their install — unsetting sends \
         every subsequent test in that binary to the real `~/.vct`, where the \
         suite has been measured spawning a hub and migrating the user's \
         production `launcher.db`.\n\n\
         Findings:\n  {}",
        findings.join("\n  ")
    );
}

/// RED-PROOF, permanent: point the REAL scan at a synthetic tree that contains
/// the banned shapes and require EXACTLY the planted offenders back. Without
/// this, a scan that silently found nothing — wrong root, a typo'd needle, a
/// too-eager comment stripper, an exclusion that swallowed everything — would
/// pass forever and read as "the workspace is clean".
#[test]
fn scan_finds_planted_offenders_in_a_synthetic_tree() {
    let tmp = tempfile::tempdir().expect("tempdir");
    let root = tmp.path();

    // Offender 1: a bare unset at top level.
    std::fs::write(
        root.join("offender_remove.rs"),
        "fn t() {\n    std::env::remove_var(\"VCT_STATE_DIR\");\n}\n",
    )
    .unwrap();

    // Offender 2: a set with no restore, in a SUBDIRECTORY (recursion must
    // reach it — the real tree nests three crates deep).
    let nested = root.join("crate-b").join("src");
    std::fs::create_dir_all(&nested).unwrap();
    std::fs::write(
        nested.join("offender_set.rs"),
        "fn t() {\n    std::env::set_var(\"VCT_STATE_DIR\", td.path());\n}\n",
    )
    .unwrap();

    // Offenders 3 + 4: the second key (`VCT_TEST_HOME`), both
    // spellings, in the launcher crate's own tree.
    let app = root.join("src");
    std::fs::create_dir_all(&app).unwrap();
    std::fs::write(
        app.join("offender_home.rs"),
        "fn t() {\n    std::env::set_var(\"VCT_TEST_HOME\", p);\n    \
         std::env::remove_var(\"VCT_TEST_HOME\");\n}\n",
    )
    .unwrap();

    // NEAR-MISSES — each must be silent, and each is a shape that really
    // occurs in this workspace:
    std::fs::write(
        root.join("innocent.rs"),
        // 1. the sanctioned helpers, by name
        "fn a() { let _g = state_dir_guard(); }\n\
         fn b() { with_state_dir(|root| { let _ = root; }); }\n\
         fn c() { let _e = env_guard(&[(\"VCT_STATE_DIR\", None)]); }\n\
         // 2. a COMMENT naming the banned call:\n\
         //    std::env::remove_var(\"VCT_STATE_DIR\");\n\
         // 3. a DIFFERENT variable — only the two policed keys are banned:\n\
         fn d() { std::env::remove_var(\"VCT_SECRETS_DIR\"); }\n\
         fn e() { std::env::set_var(\"VCT_HUB_PORT\", \"7700\"); }\n\
         // 4. a non-literal name (the helpers' own restore loop):\n\
         fn f(k: &str) { std::env::remove_var(k); }\n\
         // 5. merely READING it is fine and must stay fine:\n\
         fn g() -> Option<String> { std::env::var(\"VCT_STATE_DIR\").ok() }\n",
    )
    .unwrap();

    // A non-Rust file with the banned text must be ignored (docs and shell
    // hooks legitimately mention the variable).
    std::fs::write(
        root.join("README.md"),
        "call std::env::remove_var(\"VCT_STATE_DIR\") to clean up\n",
    )
    .unwrap();

    // Build output is excluded by name.
    let target = root.join("target").join("debug");
    std::fs::create_dir_all(&target).unwrap();
    std::fs::write(
        target.join("vendored.rs"),
        "std::env::remove_var(\"VCT_STATE_DIR\");\n",
    )
    .unwrap();

    let findings = scan(root);
    assert_eq!(
        findings.len(),
        4,
        "expected exactly the four planted offenders (2 per key), got: {findings:?}"
    );
    assert!(
        findings
            .iter()
            .any(|f| f.contains("offender_remove.rs") && f.contains("remove_var")),
        "the top-level `remove_var` offender must be reported: {findings:?}"
    );
    assert!(
        findings
            .iter()
            .any(|f| f.contains("offender_set.rs") && f.contains("set_var")),
        "the `set_var` offender in a SUBDIRECTORY must be reported: {findings:?}"
    );
    assert!(
        findings
            .iter()
            .any(|f| f.contains("offender_home.rs") && f.contains("VCT_TEST_HOME")),
        "both `VCT_TEST_HOME` offenders must be reported: {findings:?}"
    );
}

/// Guard for the guard: prove the scan is actually reading this workspace's
/// sources and honouring the exclusion, rather than passing because it walked
/// an empty tree. A lint whose extractor finds nothing passes forever.
#[test]
fn the_lint_actually_walks_the_workspace_and_excludes_only_test_env() {
    let root = src_tauri_dir();
    let mut files = Vec::new();
    rust_sources(&root, &mut files);

    assert!(
        files.len() > 100,
        "expected to walk the whole crate tree, found only {} .rs files under {}",
        files.len(),
        root.display()
    );
    for expected in [
        root.join("src").join("hub_launcher.rs"),
        root.join("vct-hub").join("src").join("auth.rs"),
        root.join("vct-launcher-core").join("src").join("paths.rs"),
    ] {
        assert!(
            files.contains(&expected),
            "the walk must reach {} (all three crates)",
            expected.display()
        );
    }

    // The exclusion must match EXACTLY one file, and that file must really be
    // the sanctioned home — i.e. it must still contain the mutations the rest
    // of the workspace is forbidden. If `test_env.rs` is ever renamed or
    // gutted, this fails rather than the ban silently covering nothing.
    let sanctioned: Vec<_> = files.iter().filter(|f| is_sanctioned(f, &root)).collect();
    assert_eq!(
        sanctioned.len(),
        1,
        "exactly one sanctioned file expected, got {sanctioned:?}"
    );
    let body = std::fs::read_to_string(sanctioned[0]).expect("read test_env.rs");
    // The SET is the sanctioned mutation (`state_dir_guard_with`). An UNSET
    // of the variable happens only through the generic restore
    // (`EnvRestore`, over a captured name) — since v0.2.97 review R6 not
    // even test_env's own tests remove it by literal name, because a bare
    // unset outside the lock sent concurrent tests to the real `~/.vct`.
    let set_needle = BANNED[0];
    assert!(
        body.contains(set_needle),
        "the sanctioned file must actually contain `{set_needle}` — otherwise \
         the exclusion is protecting nothing and the ban is untested"
    );
    for banned in BANNED.iter().filter(|b| b.starts_with("remove_var")) {
        assert!(
            !strip_line_comments(&body).contains(banned),
            "`{banned}` by literal name, even in the sanctioned file, is the shape that \
             leaked the real state (or ~/.claude.json) into concurrent tests; restore \
             through a guard"
        );
    }
    // The second key is SET through the generic `set_var(k, val)` loop and
    // `state_dir_guard_with`, so its proof is the key's own name.
    assert!(
        body.contains("\"VCT_TEST_HOME\""),
        "the sanctioned file must name `VCT_TEST_HOME` — the const behind \
         `home_guard` and the state-dir guards — otherwise the ban on that \
         key protects nothing"
    );
}

/// `~/.claude.json` is resolved by exactly ONE function, and that function
/// is the only place the path is built from a home directory (v0.2.112). A second builder is how an override becomes
/// unreachable: the two uninstall paths in `commands/modules.rs` built the
/// path themselves until this scan was written.
#[test]
fn the_claude_json_path_is_built_from_a_home_dir_in_one_place_only() {
    let root = src_tauri_dir();
    let mut files = Vec::new();
    rust_sources(&root.join("src"), &mut files);
    let offenders = second_builders(&files, &root);
    assert!(
        offenders.is_empty(),
        "`~/.claude.json` is resolved by `mcp_registration::user_claude_json` alone \
         (it follows the test home through `paths::user_home_dir`); call it \
         instead of building the path from a home dir. Offenders: {offenders:#?}"
    );
    // Guard for the guard: the scan must see the resolver itself, or an
    // empty walk passes for ever.
    let resolver = root.join("src").join("mcp_registration.rs");
    assert!(
        files.contains(&resolver),
        "the walk must reach {}",
        resolver.display()
    );
}

/// Every file in `files` that is not the resolver and builds the
/// `.claude.json` path from a home directory (comments stripped).
fn second_builders(files: &[PathBuf], root: &Path) -> Vec<String> {
    const NEEDLE: &str = "home_dir().join(\".claude.json\")";
    files
        .iter()
        .filter(|f| !is_the_resolver(f, root))
        .filter_map(|f| {
            std::fs::read_to_string(f).ok().and_then(|body| {
                strip_line_comments(&body)
                    .contains(NEEDLE)
                    .then(|| f.display().to_string())
            })
        })
        .collect()
}

/// `<root>/src/mcp_registration.rs`, compared component-wise.
fn is_the_resolver(path: &Path, root: &Path) -> bool {
    path.strip_prefix(root)
        .map(|rel| {
            rel.components()
                .map(|c| c.as_os_str().to_string_lossy().into_owned())
                .eq(["src".to_string(), "mcp_registration.rs".to_string()])
        })
        .unwrap_or(false)
}

/// RED-PROOF for the one-home scan: a synthetic tree with a hand-rolled
/// builder beside the resolver reports exactly that builder — not the
/// resolver (excluded), not the comment (stripped).
#[test]
fn the_one_home_scan_finds_a_planted_second_builder() {
    let tmp = tempfile::tempdir().expect("tempdir");
    let src = tmp.path().join("src");
    std::fs::create_dir_all(&src).unwrap();
    std::fs::write(
        src.join("mcp_registration.rs"),
        "fn r() { let p = home.home_dir().join(\".claude.json\"); }\n",
    )
    .unwrap();
    std::fs::write(
        src.join("hand_rolled.rs"),
        "fn t() { let p = home.home_dir().join(\".claude.json\"); }\n",
    )
    .unwrap();
    std::fs::write(
        src.join("innocent.rs"),
        "// home_dir().join(\".claude.json\") in a comment is prose\n",
    )
    .unwrap();
    let mut files = Vec::new();
    rust_sources(&src, &mut files);
    let offenders = second_builders(&files, tmp.path());
    assert_eq!(offenders.len(), 1, "{offenders:#?}");
    assert!(offenders[0].ends_with("hand_rolled.rs"), "{offenders:#?}");
}

/// PIN (v0.2.112): this integration-test binary — like the unit-test
/// binaries of every crate in the workspace — starts ON the state-dir
/// floor: `VCT_STATE_DIR` comes from the `[env]` row of
/// `.cargo/config.toml` and is not the real `~/.vct`. The launcher crate's
/// tests carry the same pin through this file's binary because the floor is
/// a property of what cargo hands EVERY test process, not of one crate's
/// sources. Red-proof: delete the row, this fails.
#[test]
fn this_test_binary_starts_on_the_state_dir_floor() {
    assert_eq!(
        vct_launcher_core::test_env::state_dir_floor_problem(),
        None,
        "the VCT_STATE_DIR test-isolation floor does not hold in this binary"
    );
}

// ─── v0.2.112 — the home directory is looked up in ONE place ──────────────

/// "Which lines are production code?" — the shared answer (`spawn_evidence_lint.rs`
/// and `command_silent_gate.rs` use the same module).
mod support;

/// The ONE file allowed to ask the OS for the user's home directory:
/// `paths::user_home_dir`.
const HOME_RESOLVER: &[&str] = &["vct-launcher-core", "src", "paths.rs"];

/// The ONE file allowed to do so beside the resolver: the test module, whose
/// state-dir floor check must see the REAL home past any test override
/// (`state_dir_floor_problem`).
const HOME_REALITY_CHECK: &[&str] = &["vct-launcher-core", "src", "test_env.rs"];

/// Direct ways of asking for the home directory, each of which skips the
/// resolver's test override — so a test that exercises the calling code
/// reaches the real home on Windows, where a faked `$HOME` steers nothing.
const HOME_BYPASSES: &[&str] = &[
    "directories::UserDirs",
    "UserDirs::",
    "dirs::",
    "env::home_dir",
    "home::home_dir",
    "SHGetKnownFolderPath",
    "FOLDERID_Profile",
];

fn is_relative(path: &Path, root: &Path, want: &[&str]) -> bool {
    path.strip_prefix(root)
        .map(|rel| {
            rel.components()
                .map(|c| c.as_os_str().to_string_lossy().into_owned())
                .eq(want.iter().map(|s| s.to_string()))
        })
        .unwrap_or(false)
}

/// The product source trees of every crate in the workspace:
/// `<src-tauri>/src` and `<src-tauri>/<crate>/src` for each member crate
/// with its own manifest.
fn product_roots(base: &Path) -> Vec<PathBuf> {
    let mut roots = vec![base.join("src")];
    let Ok(entries) = std::fs::read_dir(base) else {
        return roots;
    };
    let mut members: Vec<PathBuf> = entries
        .flatten()
        .map(|e| e.path())
        .filter(|dir| dir.join("Cargo.toml").is_file() && dir.join("src").is_dir())
        .map(|dir| dir.join("src"))
        .collect();
    members.sort();
    roots.extend(members);
    roots
}

/// Every direct home lookup in PRODUCTION code under `root` (its `src/` and
/// each member crate's `src/`), as `<file>:<line>: <call>`. Production =
/// every line outside a `#[cfg(test)]` item, with comments and string
/// literals removed — so a test module's oracle (`directories::UserDirs`
/// asked directly, to check the resolver against) and prose that names the
/// call are not findings, while a `#[cfg(any(test, debug_assertions))]`
/// item is (a debug build runs it).
fn home_lookup_bypasses(root: &Path) -> Vec<String> {
    let mut files = Vec::new();
    for dir in product_roots(root) {
        rust_sources(&dir, &mut files);
    }
    let mut findings = Vec::new();
    for file in &files {
        if is_relative(file, root, HOME_RESOLVER) || is_relative(file, root, HOME_REALITY_CHECK) {
            continue;
        }
        let Ok(raw) = std::fs::read_to_string(file) else {
            continue;
        };
        let stripped = support::strip_comments_and_strings(&raw);
        let gated = support::test_gated_lines(&stripped);
        for (idx, line) in stripped.iter().enumerate() {
            if gated.get(idx).copied().unwrap_or(false) {
                continue;
            }
            // One finding per line, naming the first call it holds (a
            // `directories::UserDirs::new()` matches two needles).
            if let Some(call) = HOME_BYPASSES.iter().find(|call| line.contains(**call)) {
                findings.push(format!(
                    "{}:{}: `{call}`",
                    file.strip_prefix(root).unwrap_or(file).display(),
                    idx + 1
                ));
            }
        }
    }
    findings.sort();
    findings
}

/// v0.2.112: `vct_launcher_core::paths::user_home_dir` is the ONE Rust
/// lookup of the user's home. Every other direct ask — `directories`,
/// `dirs`, `env::home_dir`, the known-folder API — skips its test override,
/// which is how the launcher crate's unit tests came to rewrite the real
/// `~/.claude.json` and the hub's to open the real `~/.vct/launcher.db` on
/// Windows. Red-proof: `the_one_home_lookup_scan_finds_a_planted_bypass`,
/// and planting a `directories::UserDirs::new()` in any product file fails
/// this naming the file and line.
#[test]
fn the_home_directory_is_looked_up_in_one_place_only() {
    let root = src_tauri_dir();
    let roots = product_roots(&root);
    // Guard for the guard: the walk must reach every crate, or an empty
    // scan passes for ever.
    for expected in ["src", "vct-hub/src", "vct-launcher-core/src"] {
        assert!(
            roots.contains(&root.join(expected)),
            "the scan must cover {} (have {:?})",
            expected,
            roots
        );
    }
    let findings = home_lookup_bypasses(&root);
    assert!(
        findings.is_empty(),
        "the user's home directory is resolved by \
         `vct_launcher_core::paths::user_home_dir` alone — it is the one lookup that \
         honours the test home, so a direct ask reaches the REAL home in a test on \
         Windows. Call it (or, for `~/.claude.json`, `mcp_registration::user_claude_json`). \
         Findings:\n  {}",
        findings.join("\n  ")
    );
}

/// RED-PROOF for the one-home-lookup scan: a synthetic workspace with
/// planted direct asks reports exactly them — in the launcher crate and in
/// a member crate, in a `cfg(any(test, debug_assertions))` item too — and
/// nothing else: not the resolver, not the test module's reality check,
/// not a test module's oracle, not a comment or a string literal.
#[test]
fn the_one_home_lookup_scan_finds_a_planted_bypass() {
    let tmp = tempfile::tempdir().expect("tempdir");
    let root = tmp.path();
    let core = root.join("vct-launcher-core");
    std::fs::create_dir_all(core.join("src")).unwrap();
    std::fs::write(core.join("Cargo.toml"), "[package]\n").unwrap();
    std::fs::write(
        core.join("src").join("paths.rs"),
        "pub fn user_home_dir() { let _ = directories::UserDirs::new(); }\n",
    )
    .unwrap();
    std::fs::write(
        core.join("src").join("test_env.rs"),
        "#[cfg(any(test, debug_assertions))]\npub fn floor() { let _ = directories::UserDirs::new(); }\n",
    )
    .unwrap();
    std::fs::write(
        core.join("src").join("real_code.rs"),
        "fn a() { let _ = UserDirs::new(); }\n",
    )
    .unwrap();
    std::fs::write(
        core.join("src").join("debug_only.rs"),
        "#[cfg(any(test, debug_assertions))]\nfn a() { let _ = directories::UserDirs::new(); }\n",
    )
    .unwrap();
    let hub = root.join("vct-hub");
    std::fs::create_dir_all(hub.join("src")).unwrap();
    std::fs::write(hub.join("Cargo.toml"), "[package]\n").unwrap();
    std::fs::write(
        hub.join("src").join("config_api.rs"),
        "fn a() {\n    let home = directories::UserDirs::new()\n        .map(|d| d.home_dir().to_path_buf());\n}\n",
    )
    .unwrap();
    let app = root.join("src");
    std::fs::create_dir_all(&app).unwrap();
    std::fs::write(
        app.join("telemetry_cmd.rs"),
        "fn a() { let _ = dirs::home_dir(); }\nfn b() { let _ = std::env::home_dir(); }\n",
    )
    .unwrap();
    std::fs::write(
        app.join("innocent.rs"),
        "// directories::UserDirs in a comment is prose\n\
         fn s() { let _ = \"directories::UserDirs::new()\"; }\n\
         #[cfg(test)]\nmod tests {\n\
         fn oracle() -> Option<std::path::PathBuf> {\n\
             directories::UserDirs::new().map(|d| d.home_dir().to_path_buf())\n\
         }\n}\n",
    )
    .unwrap();

    let findings = home_lookup_bypasses(root);
    assert_eq!(
        findings.len(),
        5,
        "exactly the five planted direct asks, got: {findings:#?}"
    );
    assert!(
        findings.iter().any(|f| f.contains("real_code.rs:1")),
        "{findings:#?}"
    );
    assert!(
        findings.iter().any(|f| f.contains("debug_only.rs:2")),
        "a cfg(any(test, debug_assertions)) item runs in a debug build: {findings:#?}"
    );
    assert!(
        findings.iter().any(|f| f.contains("config_api.rs:2")),
        "{findings:#?}"
    );
    assert!(
        findings.iter().any(|f| f.contains("telemetry_cmd.rs:1") && f.contains("`dirs::`")),
        "{findings:#?}"
    );
    assert!(
        findings.iter().any(|f| f.contains("telemetry_cmd.rs:2") && f.contains("`env::home_dir`")),
        "{findings:#?}"
    );
    for exempt in ["paths.rs", "test_env.rs", "innocent.rs"] {
        assert!(
            !findings.iter().any(|f| f.contains(exempt)),
            "{exempt} must be silent: {findings:#?}"
        );
    }
}
