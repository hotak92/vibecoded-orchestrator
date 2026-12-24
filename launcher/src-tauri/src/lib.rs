// v0.2.21 Step 3e: shared modules moved to vct-launcher-core. The
// launcher continues to reference them via the original module paths
// (e.g. `crate::db::Db`) by means of `use ... as` re-exports below,
// so the rest of the launcher (1300+ LOC of lib.rs + every command
// module under commands/) compiles without per-file import rewrites.
//
// Launcher-only modules — these stay in this crate because they
// depend on Tauri runtime types (`AppHandle`, `Manager`, `State`,
// `Window`, `Emitter`) or on this crate's `commands::` Tauri-command
// surface.

// v0.2.112: on Windows this library's unit-test harness is the one executable of the package that
// gets no application manifest. `tauri_build` links the manifest into the release binary with
// `cargo:rustc-link-arg-bins` (binaries only), and cargo routes no build-script directive to a
// lib's unit-test harness alone (`build.rs` says why a plain `cargo:rustc-link-lib` is not an
// option: it would put a second manifest into the release binary). Without a manifest the harness
// loads Common-Controls 5.82 and exits 0xC0000139 before its first test, because
// `TaskDialogIndirect` does not exist there. So the harness asks for the manifest itself: compiled
// only under `cfg(test)`, this block adds the manifest-only resource `build.rs` compiles to the
// harness's link line and to nothing else. The name is the `.rc` stem (`TEST_MANIFEST_RC` in
// `build.rs`): embed-resource names the compiled file `<name>.lib` (MSVC) / `lib<name>.a` (GNU).
#[cfg(all(test, windows))]
#[link(name = "vct_launcher_temp_test_manifest", kind = "static")]
extern "C" {}
mod commands;
mod hub_launcher;
mod hub_status;
mod installer_engine;
mod instance_lock;
// Shared read-modify-write primitives for USER-OWNED JSON files (advisory
// lock + atomic rename + pre-write backup). Extracted from
// `mcp_registration` when `commands::artifact_tool` became the second
// call-site; both now go through one implementation.
mod json_file;
mod mcp_registration;
mod project_backfill;
mod quit_dialog;
mod tray;
// The activity registry's launcher side: registry → event + tray bridge,
// its commands, and the panel window a left click on the tray icon opens.
mod activity_panel;

// v0.2.89 (BUG 4 §5.3): boot-time, evidence-gated repair for projects
// half-renamed by the pre-.89 rename machinery (codegraph binding on a
// phantom prefix + v0.2.49 phantom access rows). Declared here via
// `#[path]` rather than in `commands/mod.rs` because the wave-2 R2 phase
// owns lib.rs but NOT commands/mod.rs (single-file-ownership discipline);
// a later cleanup may move this to a plain `pub mod binding_reconcile;`
// inside commands/mod.rs — delete this attribute block when doing so.
#[path = "commands/binding_reconcile.rs"]
mod binding_reconcile;

// v0.2.91 WP-E (decision #8): the convergence engine — one declarative table
// of current-defaults tenants plus the two hard invariants (provenance wins;
// positive evidence only), replacing the per-generation bespoke reconciler
// habit. `project_mcp_servers` is its first WRITE tenant; the rest are
// report-only this cycle. Declared via `#[path]` for the same
// single-file-ownership reason as `binding_reconcile` above — collapse both
// into `commands/mod.rs` when a cleanup wave owns that file.
#[path = "commands/convergence.rs"]
mod convergence;

// v0.2.91 WP-I (decision #6): the deferral-ledger GUI backend — two
// scope-explicit read commands, one dismissal command, and the boot doctor +
// owed-work retry dispatch wired from `setup()` below. Declared via `#[path]`
// for the same single-file-ownership reason as the two modules above; collapse
// all three into `commands/mod.rs` when a cleanup wave owns that file.
#[path = "commands/deferral_ledger.rs"]
mod deferral_ledger;

// v0.2.106: `--remove-project` — "Remove from VCO" from a terminal, through
// the one `projects_v2::unregister_project` implementation.
mod remove_project_cli;

fn handle_remove_project_cli(rest: &[String]) -> i32 {
    remove_project_cli::run(rest)
}

// v0.2.26: WebKitGTK pre-flight probe — public so main.rs (which is a
// separate compilation unit from this lib) can call it before Tauri
// init. Linux-only at the use site; the module's own `#![cfg(...)]`
// gate makes the whole file invisible on macOS / Windows so there's
// nothing to expose there.
#[cfg(target_os = "linux")]
pub mod webkit_preflight;

// v0.2.91 (user decision #21): leveled diagnostics. Public for the same
// reason as `webkit_preflight` — main.rs is a separate compilation unit
// and installs the subscriber before the preflight runs. The rules live
// in `vct_launcher_core::logging`; this module is the launcher's two
// call sites. See its docs for why initialisation is two-phase.
pub mod logging;

// Shared modules — live in vct-launcher-core. Re-exported here so the
// existing `crate::db::Db` / `crate::manifest::*` / etc. usage across
// the launcher continues to resolve. Only the DEFINITION moved; the
// public surface is unchanged.
// v0.2.84 D1 (P2): the ONE collection-naming rule lives in
// vct-launcher-core so BOTH vct-hub's config_api AND this app crate's
// `project_env_settings::populate` delegate to the same
// `resolve_project_collections`. Re-exported so `crate::collection_naming::…`
// resolves in the in-crate consumer (`populate`).
pub use vct_launcher_core::collection_naming;
pub use vct_launcher_core::config;
pub use vct_launcher_core::db;
pub use vct_launcher_core::manifest;
pub use vct_launcher_core::paths;
// v0.2.81 GAP-CG-3: project_naming moved to vct-launcher-core (so
// vct-hub can call canonical_class_prefix for its code-graph prefix
// fallback). Re-exported here so `crate::project_naming::…` at the six
// in-crate consumers AND `vct_launcher_temp_lib::project_naming::…` in
// tests/project_naming_parity.rs resolve unchanged.
pub use vct_launcher_core::project_naming;
pub use vct_launcher_core::registry;
pub use vct_launcher_core::secrets;
// v0.3.0: tier-2 file-store location/presence probes (see the module
// header in vct-launcher-core). Re-exported so command modules reach the
// ONE implementation instead of re-deriving `~/.vct-secrets` locally.
pub use vct_launcher_core::secrets_file_store;
pub use vct_launcher_core::state;
pub use vct_launcher_core::types;

// `services::` is a HYBRID: `runtime` lives in core, while
// `settings_json_watcher` and `watcher` stay in the launcher. The local
// `mod services;` declares this crate's submodule, which re-exports the
// core half so `crate::services::runtime` resolves from anywhere in the
// launcher. (v0.2.97: the `picker` and `adoption` halves are retired — the
// `service_endpoints` rows replaced both.)
mod services;

use state::{AppManager, ProjectState, ProjectStore};
use std::collections::HashMap;
use std::sync::Mutex;

// ---------------------------------------------------------------------------
// v0.2.12 — install-time CLI subcommands
// ---------------------------------------------------------------------------
//
// The launcher binary doubles as a CLI tool for headless install flows.
// install.py shells out here to perform JSON-merge / storage-config writes
// without spinning up the Tauri GUI / system tray.
//
// Two subcommands are wired today (originally separate PRs, unified at
// merge time on `integration/v0.2.12`):
//
//   * `--register-default-mcps <install_root>` (PR-23, Group B): writes the
//     canonical bundled-orchestrator MCP entries into `~/.claude.json` AND
//     (when a project row already exists) the launcher.db. Every endpoint
//     value comes from the launcher.db `service_endpoints` rows (v0.2.97);
//     no env var is read.
//
//   * `--set-storage-config <named|bind|deferred> [--bind-path service=path]...`
//     (PR-28, Group G): persists the user's storage-mode decision from the
//     install.py interactive prompt to `~/.vct/storage.toml` and regenerates
//     `infrastructure/compose.override.yaml` if needed.
//
//   * `--remove-project <id|slug|name> [--keep-collections] [--leave-unremovable]
//     [--yes] [--preview]` (v0.2.106): "Remove from VCO" from a terminal —
//     the SAME operation as the Projects-page Remove button
//     (`projects_v2::unregister_project`, one implementation, the GUI's
//     Remove-flow options by default). The folder and the user's own files
//     stay; the JSON report goes to stdout.
//
// Contract: when `handle_cli_args()` returns `Some(exit_code)` we exit
// immediately. The GUI startup path is gated on `None`. This MUST stay
// gated before `tauri::Builder::default()` so a CLI invocation in CI /
// install.py never tries to materialize a window.
//
// Manual arg parsing (no clap dep). Each subcommand has a dedicated
// handler. To add a new subcommand: extend the `match` arm in
// `handle_cli_args()`.
//
// PRINT CONTRACT (v0.2.91, user decision #21). Every print inside this
// dispatch and the handlers it calls stays a BARE `println!`/`eprintln!`
// — each is tagged `// [vct-print-contract]` so the no-bare-prints
// ratchet can tell "deliberate" from "missed". Two reasons:
//
//   * STDOUT IS A MACHINE CONTRACT. install.py runs this binary headless
//     (`_invoke_launcher_cli`), captures both streams and forwards them
//     to the user. `tracing` writes to stderr, so migrating the stdout
//     half would move the registration report onto the wrong stream.
//   * A LOGGING LEVEL MUST NOT SILENCE A CLI. `logging.level` /
//     `VCO_LOG_LEVEL` govern the GUI's diagnostics; a CLI invocation's
//     own usage text, per-entry result lines and fatal errors are its
//     RESULT, not chatter about it. `VCO_LOG_LEVEL=error` during an
//     install must not blank the output install.py shows the user.
//
// Diagnostics from code REACHED BY the CLI but shared with the GUI (e.g.
// `mcp_registration`, `storage_ux`) are ordinary tracing calls — the
// contract covers this dispatch's own output, not everything downstream.
fn handle_cli_args() -> Option<i32> {
    let args: Vec<String> = std::env::args().collect();
    if args.len() < 2 {
        return None;
    }
    match args[1].as_str() {
        "--set-storage-config" => Some(handle_set_storage_config_cli(&args[2..])),
        "--register-default-mcps" => Some(handle_register_default_mcps_cli(&args[2..])),
        "--remove-project" => Some(handle_remove_project_cli(&args[2..])),
        _ => None,
    }
}

/// `vct-launcher --register-default-mcps <install_root> [--rewrite [--accept name1,name2,...]]`
///
/// install.py invokes this to wire the canonical bundled-orchestrator MCP
/// entries into `~/.claude.json` AND (when a project row already exists)
/// the launcher.db. Pure stdout-only output — never opens a window.
///
/// PR-33: when `--rewrite` is also passed, the call rewrites stale
/// `~/.claude.json mcpServers` entries that point outside the new
/// `install_root`. By default `--rewrite` is a SCAN-ONLY operation
/// (prints what would be rewritten) — actual writes require an explicit
/// `--accept <comma-separated-names>` list. The caller (install.py)
/// gathers per-entry consent FIRST, then passes only the accepted names
/// here. We do not re-prompt in this binary.
///
/// Exit codes:
///   0 — at least one MCP registered (or zero MCPs requested, edge case)
///   1 — fatal error (no venv-python, JSON write failure, etc.) OR partial
///       success (install.py treats non-zero as a soft-fail and falls
///       through to the Python JSON path).
fn handle_register_default_mcps_cli(rest: &[String]) -> i32 {
    let install_root = match rest.first() {
        Some(p) if !p.starts_with("--") => std::path::PathBuf::from(p),
        _ => {
            // [vct-print-contract] CLI output — see handle_cli_args() above.
            eprintln!(
                "[vct] --register-default-mcps requires a path argument, e.g. \
                 vct-launcher --register-default-mcps /path/to/orchestrator/install"
            );
            return 1;
        }
    };
    // Parse optional --rewrite and --accept <names> from the remaining args.
    let mut rewrite_mode = false;
    let mut accept_names: Vec<String> = Vec::new();
    let mut i = 1; // skip the install_root positional we consumed above
    while i < rest.len() {
        match rest[i].as_str() {
            "--rewrite" => {
                rewrite_mode = true;
                i += 1;
            }
            "--accept" => {
                if i + 1 >= rest.len() {
                    // [vct-print-contract] CLI output — see handle_cli_args() above.
                    eprintln!("[vct] --accept requires a comma-separated value");
                    return 1;
                }
                accept_names = rest[i + 1]
                    .split(',')
                    .map(|s| s.trim().to_string())
                    .filter(|s| !s.is_empty())
                    .collect();
                i += 2;
            }
            other => {
                // [vct-print-contract] CLI output — see handle_cli_args() above.
                eprintln!("[vct] unknown arg to --register-default-mcps: {}", other);
                return 1;
            }
        }
    }
    if rewrite_mode {
        cli_rewrite_stale_mcps(&install_root, &accept_names)
    } else {
        cli_register_default_mcps(&install_root)
    }
}

/// Run the `--register-default-mcps` flow synchronously and return the
/// process exit code. No GUI, no Tauri builder, no tokio runtime
/// (mcp_registration is fully sync).
fn cli_register_default_mcps(install_root: &std::path::Path) -> i32 {
    // Open the launcher DB best-effort; failure is non-fatal here (the
    // JSON write is the primary contract, DB sync is the bonus).
    let db_handle = db::Db::open().ok();

    // v0.2.97: the entries land in `~/.claude.json` — a machine-global
    // surface — so every endpoint value (URLs, ports, gRPC port) is the
    // machine's `service_endpoints` rows'. No env var is read.
    let ports = mcp_registration::machine_service_ports();

    if let Some(db) = db_handle.as_ref() {
        match mcp_registration::honour_unread_opt_outs(db, &mcp_registration::user_claude_json()) {
            Ok(done) => {
                for what in done {
                    // [vct-print-contract] CLI output — see handle_cli_args() above.
                    println!("[vct]   MCP server switched off as chosen: {}", what);
                }
            }
            // [vct-print-contract] CLI output — see handle_cli_args() above.
            Err(e) => eprintln!("[vct] per-project MCP switches not checked: {}", e),
        }
    }

    match mcp_registration::register_default_orchestrator_mcps(
        install_root,
        ports,
        None,
        db_handle.as_ref(),
    ) {
        Ok(report) => {
            // [vct-print-contract] CLI output — see handle_cli_args() above.
            println!(
                "[vct] MCP registration: wrote {} entr{} to {}",
                report.success_count(),
                if report.success_count() == 1 {
                    "y"
                } else {
                    "ies"
                },
                report.claude_json_path.display()
            );
            for o in &report.outcomes {
                if o.ok {
                    // [vct-print-contract] CLI output — see handle_cli_args() above.
                    println!("[vct]   ok    {}", o.name);
                } else {
                    // [vct-print-contract] CLI output — see handle_cli_args() above.
                    eprintln!(
                        "[vct]   FAIL  {} : {}",
                        o.name,
                        o.error.as_deref().unwrap_or("unknown error")
                    );
                }
                if !o.dropped_keys.is_empty() {
                    // [vct-print-contract] CLI output — see handle_cli_args() above.
                    println!(
                        "[vct]         (dropped {} secret/non-allowlisted env key(s): {:?})",
                        o.dropped_keys.len(),
                        o.dropped_keys
                    );
                }
            }
            for w in &report.db_warnings {
                // [vct-print-contract] CLI output — see handle_cli_args() above.
                eprintln!("[vct] db warning: {}", w);
            }
            // v0.2.101: an auto_scrub deprecated MCP (search) whose module no
            // longer ships was removed from ~/.claude.json. One line each;
            // empty on an idempotent second run.
            for name in &report.removed_deprecated {
                // [vct-print-contract] CLI output — see handle_cli_args() above.
                println!(
                    "[vct]   removed obsolete MCP entry `{}` — that module no longer ships",
                    name
                );
            }
            if report.all_succeeded() {
                0
            } else {
                1
            }
        }
        Err(e) => {
            // [vct-print-contract] CLI output — see handle_cli_args() above.
            eprintln!("[vct] register_default_orchestrator_mcps: {}", e);
            1
        }
    }
}

/// PR-33: run the rewrite-stale-mcps flow synchronously and return the
/// process exit code. install.py invokes this AFTER gathering per-entry
/// consent on its side (see `_consent_for_stale_entries`). `accept_names`
/// is the user-approved subset; empty `accept_names` triggers a scan-only
/// dry-run that prints what WOULD be rewritten and exits 0.
fn cli_rewrite_stale_mcps(install_root: &std::path::Path, accept_names: &[String]) -> i32 {
    let db_handle = db::Db::open().ok();
    // v0.2.97 (lane X): same ONE port source as cli_register_default_mcps.
    let ports = mcp_registration::machine_service_ports();
    match mcp_registration::rewrite_stale_orchestrator_mcps(
        install_root,
        ports,
        None,
        db_handle.as_ref(),
        accept_names,
    ) {
        Ok(report) => {
            if report.stale_entries_found.is_empty() {
                // [vct-print-contract] CLI output — see handle_cli_args() above.
                println!("[vct] rewrite-stale-mcps: no stale entries found, nothing to do");
                return 0;
            }
            // [vct-print-contract] CLI output — see handle_cli_args() above.
            println!(
                "[vct] rewrite-stale-mcps: found {} stale entr{}",
                report.stale_entries_found.len(),
                if report.stale_entries_found.len() == 1 {
                    "y"
                } else {
                    "ies"
                }
            );
            for s in &report.stale_entries_found {
                // [vct-print-contract] CLI output — see handle_cli_args() above.
                println!("[vct]   stale {}: {}", s.name, s.stale_path);
                if !s.dropping_env_keys.is_empty() {
                    // [vct-print-contract] CLI output — see handle_cli_args() above.
                    println!(
                        "[vct]         (rewrite would drop env keys: {:?})",
                        s.dropping_env_keys
                    );
                }
            }
            if accept_names.is_empty() {
                // [vct-print-contract] CLI output — see handle_cli_args() above.
                println!("[vct] rewrite-stale-mcps: scan-only mode (no --accept list); no writes");
                return 0;
            }
            if !report.rewritten.is_empty() {
                // [vct-print-contract] CLI output — see handle_cli_args() above.
                println!("[vct]   rewritten: {:?}", report.rewritten);
            }
            if !report.skipped_non_bundled.is_empty() {
                // [vct-print-contract] CLI output — see handle_cli_args() above.
                println!(
                    "[vct]   skipped (non-bundled, orchestrator owns weaviate-kg/search only): {:?}",
                    report.skipped_non_bundled
                );
            }
            if let Some(reg) = &report.registration {
                if !reg.all_succeeded() {
                    return 1;
                }
            }
            0
        }
        Err(e) => {
            // [vct-print-contract] CLI output — see handle_cli_args() above.
            eprintln!("[vct] rewrite_stale_orchestrator_mcps: {}", e);
            1
        }
    }
}

/// Exit code of `--set-storage-config` for a choice it REFUSED (a validation
/// verdict, e.g. a bind path overlapping the local model files): install.py
/// then records nothing and never re-writes the choice through its Python
/// fallback. MUST MATCH `STORAGE_CLI_REFUSED_EXIT` in `vco_lib/install_storage.py`
/// (pinned by `storage_cli_refused_exit_matches_install_storage` below).
const STORAGE_CLI_REFUSED_EXIT: i32 = 3;

/// `vct-launcher --set-storage-config <named|bind|deferred>
///                  [--bind-path service=path]... [--python <interpreter>]`
///
/// `--python`: the interpreter running install.py, used to ask the
/// checkout's `vco_lib` about the local model files when the venv does not
/// exist yet (install's storage step runs before it is created).
///
/// Exit codes:
///   0 — config persisted (or `deferred` no-op).
///   1 — the choice could not be decided or written (printed to stderr).
///   2 — usage error (missing mode arg).
///   3 — the choice was refused ([`STORAGE_CLI_REFUSED_EXIT`]).
fn handle_set_storage_config_cli(rest: &[String]) -> i32 {
    if rest.is_empty() {
        // [vct-print-contract] CLI output — see handle_cli_args() above.
        eprintln!(
            "usage: vct-launcher --set-storage-config <named|bind|deferred> \
             [--bind-path service=path]..."
        );
        return 2;
    }
    let mode = &rest[0];
    let mut bind_paths: Vec<(String, std::path::PathBuf)> = Vec::new();
    let mut python: Option<std::path::PathBuf> = None;
    let mut i = 1;
    while i < rest.len() {
        if rest[i] == "--python" && i + 1 < rest.len() {
            python = Some(std::path::PathBuf::from(&rest[i + 1]));
            i += 2;
        } else if rest[i] == "--bind-path" && i + 1 < rest.len() {
            // Format: `service=/abs/path`. Anything malformed is logged
            // + skipped — the helper's normalizer will reject the call
            // if no valid path survives.
            if let Some((service, path)) = rest[i + 1].split_once('=') {
                let s = service.trim();
                let p = path.trim();
                if s.is_empty() || p.is_empty() {
                    // [vct-print-contract] CLI output — see handle_cli_args() above.
                    eprintln!(
                        "[vct] warning: --bind-path arg {:?} has empty service or path; \
                         skipping",
                        rest[i + 1]
                    );
                } else {
                    bind_paths.push((s.to_string(), std::path::PathBuf::from(p)));
                }
            } else {
                // [vct-print-contract] CLI output — see handle_cli_args() above.
                eprintln!(
                    "[vct] warning: --bind-path arg {:?} missing `=`; expected \
                     `service=/abs/path` — skipping",
                    rest[i + 1]
                );
            }
            i += 2;
        } else if rest[i] == "--bind-path" {
            // [vct-print-contract] CLI output — see handle_cli_args() above.
            eprintln!("[vct] warning: --bind-path missing value; ignoring trailing flag");
            i += 1;
        } else {
            i += 1;
        }
    }
    match commands::storage_ux::set_storage_config_from_cli(mode, bind_paths, python.as_deref()) {
        Ok(()) => 0,
        Err(commands::storage_ux::StorageCliError::Refused(e)) => {
            // [vct-print-contract] CLI output — see handle_cli_args() above.
            eprintln!("refused: {}", e);
            STORAGE_CLI_REFUSED_EXIT
        }
        Err(commands::storage_ux::StorageCliError::Failed(e)) => {
            // [vct-print-contract] CLI output — see handle_cli_args() above.
            eprintln!("error: {}", e);
            1
        }
    }
}

/// v0.2.49: reap a stale `install.py.lock` left behind by a crashed
/// install.py subprocess.
///
/// Background: install.py's v0.2.49 main-entry singleton lock writes
/// `<vct_root_dir>/install.py.lock` with `<pid>\n<unix_ts>\n` and holds
/// an OS advisory lock on it for the process lifetime. The launcher
/// always spawns install.py with `.kill_on_drop(true)` (the `update_at`
/// path) OR via `.output().await` (every other path — synchronous, no
/// orphan possible), so under normal shutdown the lock is released
/// when the launcher exits cleanly.
///
/// However, a CRASHED launcher (segfault, OOM-kill, kill -9) cannot
/// run Rust destructors → leaves the install.py child as an orphan,
/// which leaves the lockfile in place even after the orphan dies.
/// The NEXT launcher boot would then hit the singleton lock with a
/// dead-PID holder and wait 15s before sys.exit(1) — bad UX.
///
/// This reaper runs once on launcher startup, BEFORE any other init:
///   1. Read the PID stored in `<vct_root_dir>/install.py.lock`.
///   2. If the PID is STILL alive → leave the lockfile alone (legit
///      concurrent run, e.g. a manual `python install.py --update`
///      from terminal; the singleton lock will protect us).
///   3. If the PID is DEAD → unlink the lockfile so the next install
///      run starts clean.
///
/// Soft-fail throughout: any error (missing file, unreadable, malformed
/// content, unlink failure) logs to stderr and proceeds. The reaper is
/// defense-in-depth — never blocks launcher boot.
fn reap_stale_install_py_lock() {
    let lock_path = paths::vct_root_dir().join("install.py.lock");
    if !lock_path.exists() {
        // Common case: no prior install.py run, or last run exited
        // cleanly and the lockfile was removed by the OS handle close.
        // (POSIX flock does NOT remove the file on release; the file
        // persists with the PID payload from the last holder. But the
        // OS lock IS released, so the next install can re-acquire it
        // without the reaper getting involved. We only need to reap
        // when the OS lock is still held by a dead PID.)
        return;
    }

    // Read the PID from line 1. The lockfile body is `<pid>\n<unix_ts>\n`
    // as written by install.py's _install_singleton_lock_or_die.
    let content = match std::fs::read_to_string(&lock_path) {
        Ok(s) => s,
        Err(e) => {
            tracing::warn!(
                "[vct] reap_stale_install_py_lock: could not read {}: {} \
                 (leaving lockfile in place)",
                lock_path.display(),
                e
            );
            return;
        }
    };

    let pid_line = match content.lines().next() {
        Some(line) => line.trim(),
        None => {
            // Empty file — no holder claimed it. Safe to remove.
            let _ = std::fs::remove_file(&lock_path);
            tracing::warn!(
                "[vct] reap_stale_install_py_lock: removed empty {}",
                lock_path.display()
            );
            return;
        }
    };

    let pid: u32 = match pid_line.parse() {
        Ok(p) => p,
        Err(_) => {
            // Malformed first line — can't trust the file. Leave it
            // alone and surface a diagnostic so the user notices.
            tracing::warn!(
                "[vct] reap_stale_install_py_lock: lockfile {} has \
                 unparseable PID line {:?}; leaving in place",
                lock_path.display(),
                pid_line
            );
            return;
        }
    };

    if pid_is_alive(pid) {
        // Legit concurrent install.py run — the singleton lock will
        // serialise the launcher's own install attempts behind it.
        return;
    }

    // PID is dead — orphan lockfile. Remove it so the next install
    // run starts clean.
    match std::fs::remove_file(&lock_path) {
        Ok(()) => {
            tracing::info!("[vct] reaped stale install.py.lock from dead PID {}", pid);
        }
        Err(e) => {
            tracing::error!(
                "[vct] reap_stale_install_py_lock: could not remove {} \
                 (dead PID {}): {}",
                lock_path.display(),
                pid,
                e
            );
        }
    }
}

// ---------------------------------------------------------------------------
// v0.2.95 (ruling R2) — tray-only start
// ---------------------------------------------------------------------------
//
// `vco_lib/launcher_ensure.py` spawns this binary with HIDDEN_START_FLAG from
// the SessionStart hook (which VS Code also runs on `folderOpen`), so opening
// an editor brings the launcher up WITHOUT a window appearing and WITHOUT
// taking focus. Two things have to be true for that, and each has a mechanism
// here rather than a hope:
//
//  1. THE WINDOW IS NEVER CREATED VISIBLE. `run()` mutates its own
//     `windows[].visible` to false before `tauri::Builder` sees the config, so
//     no window is mapped, activated or destroyed. That is not politeness: a
//     window created + activated + destroyed as a side effect on a live X11
//     desktop is what made mutter abort and killed the maintainer's GNOME
//     session twice on 2026-09-09.
//  2. THE WINDOW-STATE PLUGIN DOES NOT UNDO IT. With its default flags that
//     plugin calls `show()` AND `set_focus()` on every window it restores,
//     which would defeat (1) — and silently steals focus on every ordinary
//     launch too. VISIBLE is dropped from its flag set; size, position,
//     maximized, decorations and fullscreen still restore.
//
// The flag ALSO travels to an already-running launcher: the single-instance
// plugin hands the second process's argv to the first, which is the one place
// that can tell "the user launched me again" (focus the window — the reason
// that callback exists) from "a session-start ensure raced me" (do nothing).

/// Argv flag requesting a tray-only start.
///
/// MUST MATCH `vco_lib/launcher_ensure.py::HIDDEN_START_FLAG`, which also
/// searches the compiled binary for this literal to decide whether a given
/// launcher is new enough to be started hidden at all. Pinned by
/// `tests/test_v0295_launcher_ensure.py`.
pub(crate) const HIDDEN_START_FLAG: &str = "--start-hidden";

/// Was a tray-only start requested? PURE — argv in, decision out.
///
/// Matches the flag ANYWHERE in argv, not only at `args[1]`: `handle_cli_args`
/// owns position 1 for its subcommands, and a future wrapper may prepend its
/// own arguments.
pub(crate) fn start_hidden_requested<S: AsRef<str>>(args: &[S]) -> bool {
    args.iter().any(|a| a.as_ref() == HIDDEN_START_FLAG)
}

/// What the FIRST launcher should do when a second one is launched.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum SecondInstanceAction {
    /// The user launched the app again — show and focus the window. This is
    /// the whole reason the single-instance callback exists.
    FocusExisting,
    /// A session-start ensure spawned a duplicate it believed was needed.
    /// Whatever this window is doing — hidden in the tray, or in front of the
    /// user on another workspace — must not change.
    LeaveAlone,
}

/// PURE decision for the single-instance callback.
pub(crate) fn second_instance_action<S: AsRef<str>>(argv: &[S]) -> SecondInstanceAction {
    if start_hidden_requested(argv) {
        SecondInstanceAction::LeaveAlone
    } else {
        SecondInstanceAction::FocusExisting
    }
}

/// PURE: apply the tray-only decision to a window configuration.
///
/// Returns the number of windows switched to invisible, so a caller can log
/// what it did instead of asserting it. Separated from
/// [`hidden_start_context`] because `tauri::generate_context!()` can only be
/// expanded in the real binary — this half is the part worth testing.
pub(crate) fn apply_hidden_start(
    windows: &mut [tauri::utils::config::WindowConfig],
    hidden: bool,
) -> usize {
    if !hidden {
        return 0;
    }
    let mut changed = 0;
    for window in windows.iter_mut() {
        if window.visible {
            window.visible = false;
            changed += 1;
        }
    }
    changed
}

/// The Tauri context, with `visible` cleared when a tray-only start was asked
/// for.
///
/// This is the ONLY mechanism, and it is the same one on all three platforms:
/// a window that is never created visible is never mapped by X11/Wayland,
/// never `makeKeyAndOrderFront`-ed by AppKit, and never given `SW_SHOW` by
/// Win32 — so there is nothing to steal focus and nothing for a compositor to
/// race. Hiding the window later (what the `tray_start_minimized` preference
/// does from `setup`) is NOT equivalent: by then the window exists.
fn hidden_start_context() -> tauri::Context<tauri::Wry> {
    let mut context = base_context();
    let args: Vec<String> = std::env::args().collect();
    let hidden = start_hidden_requested(&args);
    let changed = apply_hidden_start(&mut context.config_mut().app.windows, hidden);
    if hidden {
        tracing::info!(
            "[vct] {} — starting in the tray only; {} window(s) created hidden. \
             Click the tray icon and choose Open Launcher to open the window.",
            HIDDEN_START_FLAG,
            changed,
        );
    }
    context
}

/// The ONE expansion of `tauri::generate_context!()` (it embeds the frontend
/// assets — a second expansion would embed them twice).
fn base_context() -> tauri::Context<tauri::Wry> {
    tauri::generate_context!()
}

/// v0.2.107 LAUNCH-ONCE: take the per-user instance lock, or leave.
///
/// Returns only when THIS process is the launcher (it now holds the lock for
/// its whole life) or the lock cannot be asked at all (an unwritable state
/// dir — the single-instance plugin then stays the guard, as before). Every
/// other outcome ends the process here, before `run()` has opened the
/// database or started anything. See `instance_lock.rs` for the mechanism.
fn take_instance_lock_or_exit(argv: &[String]) {
    use instance_lock::{LockAttempt, Step};

    let root = paths::vct_root_dir();
    let hidden = start_hidden_requested(argv);
    let relaunch_child = commands::restart::relaunch_parent_pid(argv).is_some();
    let started = std::time::Instant::now();
    loop {
        let attempt = instance_lock::try_acquire(&root);
        let (lock, ready) = match &attempt {
            LockAttempt::Acquired(_) => (Some(true), false),
            LockAttempt::Unavailable(_) => (None, false),
            LockAttempt::Busy => (
                Some(false),
                instance_lock::holder_ready(&root, vct_launcher_core::process::pid_is_alive),
            ),
        };
        match instance_lock::decide(
            lock,
            hidden,
            relaunch_child,
            ready,
            started.elapsed(),
            instance_lock::HAND_OFF_WAIT,
        ) {
            Step::Primary => {
                match attempt {
                    LockAttempt::Acquired(file) => instance_lock::hold(file, root),
                    LockAttempt::Unavailable(why) => tracing::warn!(
                        "[vct] launcher instance lock unavailable ({}) — starting without \
                         it; the single-instance plugin still refuses a duplicate",
                        why
                    ),
                    LockAttempt::Busy => {}
                }
                return;
            }
            Step::Exit => {
                tracing::info!(
                    "[vct] another launcher is already running for this user ({}) — \
                     exiting before start-up",
                    instance_lock::lock_path(&root).display()
                );
                std::process::exit(0);
            }
            Step::HandOff => hand_off_to_running_instance(),
            Step::Wait => std::thread::sleep(instance_lock::HAND_OFF_POLL),
        }
    }
}

/// Hand this (user) launch to the running launcher, then exit.
///
/// The hand-off is the single-instance plugin's own (it raises the running
/// launcher's window), run ALONE: the plugin initialises inside
/// `Builder::build`, finds the running launcher, passes this argv and exits
/// the process. Nothing else is built — no window (cleared from the config,
/// and windows are only created by `App::run`, which is never called), no
/// tray, no database. If the plugin finds nobody (the holder exited between
/// our check and now) this process still just exits.
fn hand_off_to_running_instance() -> ! {
    let mut context = base_context();
    context.config_mut().app.windows.clear();
    context.config_mut().app.tray_icon = None;
    if let Err(e) = tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|_app, _argv, _cwd| {}))
        .build(context)
    {
        tracing::warn!("[vct] single-instance hand-off could not run: {}", e);
    }
    tracing::info!("[vct] another launcher is already running for this user — exiting");
    std::process::exit(0);
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    // v0.2.12 (unified PR-23 + PR-28 dispatch): CLI subcommand dispatch
    // BEFORE Tauri builder. Exits the process if a subcommand matched
    // (--register-default-mcps for MCP installation, --set-storage-config
    // for storage prompt persistence); falls through to the GUI startup
    // path when args[1] is absent or unrecognised.
    if let Some(exit_code) = handle_cli_args() {
        std::process::exit(exit_code);
    }

    // v0.2.102 review fix 3 (coordinator ruling): when THIS process was
    // started as a relaunch child (`--vct-relaunch-parent=<pid>`, appended
    // by the one relaunch path in `commands::restart`), wait — bounded,
    // env-tunable — for the exiting parent to be GONE before the Tauri
    // builder (and with it the single-instance plugin, registered first)
    // runs. Without this, a child that reaches plugin setup while the old
    // process still holds the per-user lock hands its argv to a launcher
    // that is about to exit and dies — leaving NO launcher running. A
    // normal second launch carries no flag and keeps today's immediate
    // hand-off. Soft-fail: on wait expiry we log one line and fall through
    // to the ordinary single-instance behaviour.
    {
        let argv: Vec<String> = std::env::args().collect();
        if let Some(parent_pid) = commands::restart::relaunch_parent_pid(&argv) {
            commands::restart::wait_for_relaunch_parent_before_lock(parent_pid);
        }
        // v0.2.107 LAUNCH-ONCE: the per-user instance lock, BEFORE any
        // start-up work below (the reapers, launcher.db, the root
        // registration, the backfill, the boot exports — and, from `setup`,
        // the engine autostart and the hub start). A second launcher exits
        // here, touching nothing. It comes after the relaunch wait so a
        // relaunch child finds its parent's lock released.
        take_instance_lock_or_exit(&argv);
    }

    // v0.2.49: reap any stale install.py.lock left behind by a crashed
    // launcher (segfault / OOM-kill / kill -9 — none of which run
    // Rust destructors, so `.kill_on_drop(true)` can't help). Without
    // the reaper, the next install.py --update would observe a
    // dead-PID holder on the lock and wait 15s before sys.exit(1) on
    // EVERY launcher startup after a crash. Soft-fail; runs before
    // any DB / Tauri init so a stale lock never blocks boot.
    reap_stale_install_py_lock();

    let _initial_registry = registry::load_service_registry();

    let app_manager = AppManager(Mutex::new(HashMap::new()));

    let projects = load_projects_from_disk();
    let project_store = ProjectStore(Mutex::new(ProjectState {
        projects,
        active_project: None,
    }));

    // Open / migrate the launcher DB. A failure here is fatal: the module
    // system depends on it. Log the error and abort rather than silently
    // running with stale JSON state.
    let db_handle = db::Db::open().unwrap_or_else(|e| {
        tracing::error!("[vct] FATAL: cannot open launcher.db: {}", e);
        std::process::exit(1);
    });

    // v0.2.91 (user decision #21): phase 2 of logging setup. `main()`
    // installed the subscriber from `VCO_LOG_LEVEL` alone, before the
    // WebKit preflight; the stored `logging.level` preference only becomes
    // readable HERE, at the first moment a `Db` handle exists. Re-resolves
    // (env still wins) and reloads the filter. Soft-fail end to end — an
    // unreadable or unparseable value falls back to the next tier and
    // nothing about this call can block boot. See `src/logging.rs`.
    logging::apply_stored_level(&db_handle);

    // v0.2.21 Step 3d: orchestrator-root auto-register moved out of
    // `Db::open()` because its implementation reaches into launcher-only
    // modules (commands::modules + commands::projects_v2) that cannot
    // move to vct-launcher-core without dragging Tauri deps along. It
    // runs here instead, in the launcher's setup path, where those
    // modules are freely accessible. Idempotent: no-op when the row
    // already exists OR no clone is detectable from disk. Soft-fail:
    // logs and continues — the row is a convenience, the rest of the
    // launcher works fine without it. The hub binary does NOT call this.
    if let Err(e) = commands::orchestrator_root::ensure_orchestrator_root(&db_handle) {
        tracing::warn!("[vct] warning: ensure_orchestrator_root failed: {}", e);
    }

    // v0.2.100 (F-W1-06, AD-2): prime the install-root PROCESS cache while
    // launcher.db is known-good. The resolvers answer from that cache while
    // `install.py --update` holds the DB (standby) and never touch the DB
    // then; a launcher whose first resolution happened DURING an update would
    // otherwise have nothing to answer with. Read-mostly: the only write is
    // the sticky DB cache on an exe-walk hit, exactly as any later call.
    match commands::installer::resolve_orchestrator_root(&db_handle) {
        Some(root) => tracing::info!("[vct] install root: {}", root.display()),
        None => tracing::warn!(
            "[vct] install root not resolvable at boot (no launcher.db install path and no \
             orchestrator clone above the running binary)"
        ),
    }

    // v0.2.71 (P6), conservative since v0.2.108: steady-state reap of
    // ORPHANED VCO stdio MCP servers whose controlling Claude session is gone.
    // Backstops the pre-v0.2.71 `vct-coordination` zombie-poller (an MCP that
    // ignored stdin-EOF survived session close and accumulated one
    // CPU-burning orphan per closed surface). It ends a process only when it
    // runs one of THIS install's own server scripts (exact path under the
    // orchestrator root), is orphaned (dead parent / reparented to a
    // subreaper) and past the spawn grace window, and has no fresh liveness
    // heartbeat on itself or a child; one log line per MCP process, ended or
    // spared. `VCT_LAUNCHER_ORPHAN_MCP_REAP=0` turns it off. Soft-fail, never
    // blocks boot. It runs HERE, after the install-root cache above is primed
    // (still after the instance lock): a launcher binary outside the clone
    // (the Windows / macOS first-install layout) finds the root launcher.db
    // names exactly as every other launcher path does, instead of sparing
    // everything for want of one. No resolvable root → everything is spared.
    let reaped = crate::commands::update_gate::steady_state_orphaned_mcp_reap();
    if reaped > 0 {
        tracing::info!(
            "[vct] steady-state reaper terminated {} orphaned MCP process(es) at boot",
            reaped
        );
    }

    // v0.2.92 WP-11: seed the chat-model context table from the ONE shipped
    // seed file when it is empty, then export it to
    // `<vct_root>/model-gateway/chat_model_context.json`.
    //
    // The export runs on EVERY boot, not only on the seeding boot: the model
    // gateway reads that file (never launcher.db, never the hub — it must
    // keep working when neither is running), so a table that only reached
    // the file on the boot that created it would be a preference the daemon
    // never sees. Seeding itself is once-per-table: the seeder gates on
    // emptiness, so a row the user deleted is not silently reinstated.
    //
    // Runs here, beside the other DB-dependent startup steps, rather than in
    // `setup()` — the handle is already in scope and the work is a ~3 KB file
    // read plus tens of rows. Soft-fail end to end: every failure path inside
    // logs a line the user can act on and none of them can block boot.
    commands::chat_model_context::seed_and_export_on_boot(&db_handle);
    // v0.2.105: re-write the gateway's copy of the Claude account registry
    // from the launcher DB (fire-and-forget, soft-fail).
    commands::gateway_accounts::export_on_boot();
    // v0.2.111: the same for the per-vendor key-name choice.
    commands::gateway_vendor_keys::export_on_boot();

    // v0.2.21 Step 19: launcher-startup project-row backfill. Sweep
    // every registered project and ensure the v0.2.21 resolver
    // endpoint's expected binding rows + module_settings exist.
    // Read-then-fill: NEVER overwrites user-set values. Backfill
    // also NEVER touches the access matrix (kg_collection_access /
    // codegraph_access) — those reflect user choices, default
    // "no access" via absence of a row. See plan §"Acceptance
    // criterion" property (2)/(3)/(4) for what we backfill and
    // §"Launcher startup backfill" for the discipline.
    {
        let report = project_backfill::backfill_all_projects(&db_handle);
        if report.touched_projects > 0 {
            tracing::info!(
                "[vct] project-backfill: seeded missing binding/settings rows for {} project(s)",
                report.touched_projects
            );
        }
        for err in &report.errors {
            tracing::warn!("[vct] project-backfill warning: {}", err);
        }
    }

    // Load per-machine local config (env > vct-config.toml > compiled
    // defaults). Never fails — malformed/missing file falls through to
    // defaults so the launcher still boots and the operator can fix
    // the file via the GUI. See `config.rs` for the externalization
    // policy (what's IN scope vs. what stays compiled).
    let local_config = config::LocalConfig::load();

    tauri::Builder::default()
        // v0.2.21: per-user single-instance enforcement, registered BEFORE
        // any other plugin. Since v0.2.107 it is the SECOND line of defence:
        // the instance lock taken at the top of `run()`
        // (`take_instance_lock_or_exit`) is what makes a second launcher
        // exit without ever creating a window or touching launcher.db — this
        // plugin only runs after that start-up work, so on its own it could
        // not. It still owns the focus hand-off: when another launch is
        // attempted the callback below fires in the FIRST launcher.
        //
        // Callback semantics: invoked in the FIRST launcher's runtime when
        // another launch is attempted. Args are the second process's argv;
        // cwd is the second process's working directory. We don't use them
        // today — just focus our existing window so the user sees their
        // already-running launcher come to front. Future: route command-
        // line deep-links (vct://...) through here.
        .plugin(tauri_plugin_single_instance::init(|app, argv, _cwd| {
            // v0.2.95 (R2): argv is the SECOND process's — the only signal
            // that can distinguish a user re-launching the app from a
            // session-start ensure that raced a launcher already coming up.
            // A focus grab is right for the first and wrong for the second,
            // so the decision is taken from argv, not assumed.
            if second_instance_action(&argv) == SecondInstanceAction::LeaveAlone {
                tracing::debug!(
                    "[vct] single-instance: duplicate launch carried {} — leaving \
                     this window exactly as it is",
                    HIDDEN_START_FLAG,
                );
                return;
            }
            // Bring the existing main window to front. If no window exists
            // (rare — possible if user closed the window but tray-icon
            // kept the process alive), show + focus the first available.
            use tauri::Manager;
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.show();
                let _ = window.unminimize();
                let _ = window.set_focus();
            } else if let Some((_, window)) = app.webview_windows().into_iter().next() {
                let _ = window.show();
                let _ = window.unminimize();
                let _ = window.set_focus();
            }
        }))
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_dialog::init())
        // v0.2.43 (contributor): persist window size/position/maximized state
        // across launches. Auto-restores on startup, auto-saves on
        // resize/move/close. Combined with `maximized: true` in
        // tauri.conf.json `windows[]`, first launch opens maximized;
        // every subsequent launch reuses the user's last layout.
        //
        // v0.2.95 (R2): VISIBLE is dropped from the flag set. With it, the
        // plugin ends its restore with `show()` AND `set_focus()` on every
        // launch — which (a) would defeat the tray-only start below, and
        // (b) already meant "Start launcher minimized to tray" could only
        // hide a window the plugin had just put in front of the user. It
        // also PERSISTED the last visibility, so quitting from the tray
        // while hidden made the next launch open no window at all. Window
        // visibility now has exactly one home: the config, as amended by
        // `hidden_start_context()`. Size / position / maximized /
        // decorations / fullscreen — the reason this plugin is here —
        // still restore.
        .plugin(
            tauri_plugin_window_state::Builder::default()
                .with_state_flags(
                    tauri_plugin_window_state::StateFlags::all()
                        - tauri_plugin_window_state::StateFlags::VISIBLE,
                )
                // The activity panel is placed next to the tray icon at
                // every opening; a saved position would only fight that.
                .with_denylist(&[activity_panel::PANEL_LABEL])
                .build(),
        )
        .manage(app_manager)
        .manage(project_store)
        .manage(db_handle)
        .manage(local_config)
        // v0.2.47 — per-project mutex registry for the codegraph-extras
        // add / remove / toggle / reindex sequence. One AsyncMutex per
        // project_id, lazily inserted. Without this, two concurrent
        // mutations on the same project could interleave snapshot reads
        // and analyzer invocations and leave the codegraph collection
        // out of sync with the launcher DB. See
        // commands::project_codegraph_extras::ExtrasLockRegistry.
        .manage(commands::project_codegraph_extras::ExtrasLockRegistry::default())
        // v0.2.92 WP-12 — handles for model gateways THIS launcher started.
        // Empty after a restart on purpose: `model_gateway_stop` will only
        // signal a process whose identity it can prove, and a pid read back
        // out of a file is not proof (a crashed daemon leaves the file, and
        // the OS reuses pids). The GUI reports `supervised: false` and says
        // how to stop it instead.
        .manage(commands::model_gateway::GatewaySupervisor::default())
        .setup(|app| {
            // v0.2.54 Track D (Theme 5): pin the process boot instant.
            // `get_launcher_restart_status` compares UPDATE_DEFERRED.md's
            // mtime against this to detect a STALE
            // `launcher_restart_required` entry (entry written before
            // this process started => this process already runs the
            // post-swap binary => self-clear instead of nagging).
            // Initialized here — before the first FE poll can race it —
            // so the recorded instant is the real boot time, not the
            // first-poll time (a first-poll init would mis-classify an
            // entry written in the boot->first-poll window as stale and
            // wrongly clear it).
            let _ = commands::restart::LAUNCHER_BOOT_TIME
                .get_or_init(std::time::SystemTime::now);

            // v0.2.107 LAUNCH-ONCE: the plugins (single-instance included)
            // initialised in `build`, before this hook runs — so a user
            // launch waiting in `take_instance_lock_or_exit` may now hand
            // off to this launcher.
            instance_lock::mark_ready();

            // v0.2.53 M-P0-7: augment PATH for graphical-launch contexts
            // BEFORE any subprocess is spawned by the setup hook (sweep
            // for stale binary siblings, container-runtime probe via
            // services::watcher, update_handoff::poll_update_lock_on_boot,
            // project-bundle sweeps, etc). On macOS, double-clicking
            // `start-launcher.command` in Finder yields the LaunchServices
            // default PATH (`/usr/bin:/bin:/usr/sbin:/sbin`) which is
            // missing `/opt/homebrew/bin`, `$HOME/.cargo/bin`,
            // `$HOME/.local/bin` — every subsequent `python3`, `git`,
            // `cargo`, `joern`, `podman` spawn would then fail. On Linux,
            // `.desktop`-launched apps under systemd-user inherit a
            // similarly minimal PATH (missing `$HOME/.local/bin`,
            // `$HOME/.cargo/bin`, linuxbrew, snap, flatpak). Windows
            // Explorer-launched apps inherit the user PATH via registry;
            // there it only appends the container runtimes' installer dirs
            // the PATH lacks (v0.2.97). Order rule (R10): the graphical-
            // launch dirs go AHEAD of the inherited PATH (a login shell's
            // order), the runtime locations BEHIND it — per entry in
            // `vco_lib/tool_search_dirs.toml`.
            //
            // Idempotent: candidates already on PATH are skipped, so
            // running again from a terminal that already sourced .zshrc
            // does not duplicate entries. Soft: never panics, never
            // returns an error — at worst PATH is left unchanged.
            vct_launcher_core::services::runtime::augment_path_for_graphical_launch();

            // Windows-only: clean up a previous launcher's .old.exe left
            // behind by the (pre-v0.2.100) self-update's rename-then-build
            // workaround for the running-binary lock — an upgraded install
            // may still carry one. Best effort —
            // silently swallow errors (file missing, still locked, etc).
            #[cfg(windows)]
            {
                if let Ok(exe) = std::env::current_exe() {
                    let old_path = exe.with_extension("old.exe");
                    let _ = std::fs::remove_file(&old_path);
                }
            }

            // v0.2.17 (plan 0.0): cross-OS sweep of stale `<binary>.old-<pid>`
            // and `<binary>.pending-<pid>` siblings left behind by the
            // pre-pull-rename path of the update pipeline (Windows path)
            // or a failed-to-revert pull on any OS. Per file:
            //   1. Parse the pid suffix.
            //   2. Check whether that PID is still alive.
            //   3. If dead: restore a `.old-<pid>` whose canonical binary is
            //      missing (UPDATER-02), delete everything else.
            // Bounded space cost: ≤1 per release in steady state.
            // Soft-fail throughout — sweep failure must NOT block boot.
            if let Ok(exe) = std::env::current_exe() {
                if let Some(dist_dir) = exe.parent() {
                    sweep_stale_binary_siblings(dist_dir);
                }
            }

            // V52-AI (v0.2.52): boot-time stale-lockfile self-heal. If
            // the previous update crashed mid-way (or even just hung
            // long enough to exceed expected_completion_by), the
            // lockfile at <vct_root>/.update-in-progress.json could
            // still be on disk and would block all MCP spawns
            // indefinitely. cleanup_if_stale() removes it iff the
            // deadline has passed; a still-fresh lockfile (e.g. user
            // launched the launcher manually mid-update from another
            // window) is preserved.
            if crate::commands::update_gate::cleanup_if_stale() {
                tracing::warn!(
                    "[vct] launcher boot: removed stale \
                     .update-in-progress.json lockfile (previous \
                     update did not exit cleanly)"
                );
            }

            // v0.2.52 V52-AH (Windows binary-lock bug, 2026-06-09): boot-time
            // recovery probe for the Windows stage1 updater handoff.
            //
            // On Windows, `prepare_windows_update_handoff` (invoked by
            // the prior launcher process during its update's relaunch)
            // writes `~/.vct/update.lock.json` and spawns vct-updater.exe
            // to perform the binary swap. The updater deletes the lock
            // file when it completes successfully.
            //
            // If we find the lock file here on a fresh launcher start:
            //   - Fresh (<10 min): the updater completed the swap and
            //     we are the new binary it relaunched. Emit a
            //     `vct-update-recovered` event so the FE can render a
            //     one-shot "Updated to v0.2.X" toast.
            //   - Stale (>10 min, missing/unparseable timestamp): the
            //     updater crashed mid-swap. Emit `vct-update-failed`
            //     so the FE can render a "may have failed" diagnostic
            //     pointing the user at `update.log`.
            //
            // The probe deletes the lock file unconditionally so the
            // diagnostic only fires once per actual update. POSIX hosts
            // never write the lock file, so this is effectively a no-op
            // there (the function returns `UpdateRecoveryReport::default()`).
            {
                use tauri::Emitter as _;
                use tauri::Manager as _;
                let recovery = commands::update_handoff::poll_update_lock_on_boot();
                let meaningful = recovery.recovered || recovery.stale_or_invalid;
                // v0.2.54 Track C (FE C-1): cache the boot report in app
                // state. The emit below fires during `setup`, BEFORE the
                // webview loads — Tauri does not buffer events, so no FE
                // listener can ever receive it. UpdateToast.svelte pulls
                // the cached report on mount via
                // `get_update_recovery_report` (one-shot `take()`
                // semantics so a layout remount can't double-toast).
                // Manage the cache unconditionally so the command never
                // hits missing-state.
                app.manage(commands::update_handoff::UpdateRecoveryCache(
                    std::sync::Mutex::new(if meaningful {
                        Some(recovery.clone())
                    } else {
                        None
                    }),
                ));
                if meaningful {
                    let event_name = if recovery.recovered {
                        "vct-update-recovered"
                    } else {
                        "vct-update-failed"
                    };
                    // Best-effort + belt-and-braces: kept for any future
                    // surface that subscribes early enough; the FE's
                    // canonical path is the pull-on-mount above.
                    let _ = app.emit(event_name, &recovery);
                    tracing::info!(
                        "[vct] boot recovery: {} (lock_path={:?}, reason={:?})",
                        event_name, recovery.lock_path, recovery.reason,
                    );
                }
            }

            // v0.2.91 WP-A / WI-1: dist-binary reconcile AT REST.
            //
            // `poll_update_lock_on_boot` above only interprets the updater's
            // lock/result files — it never compares the binary ON DISK against
            // HEAD or against the version this process is running. That gap is
            // RC-2: with a stale exe over a current source, "Update" said
            // "Already up to date", the self-update check compared git SHAs
            // only, and boot repaired nothing — so a launcher frozen on an old
            // binary could never recover. This probe closes it.
            //
            // BOOT DISCIPLINE (the v0.2.90 lesson): the work runs on
            // `tauri::async_runtime::spawn` — NEVER a bare `tokio::spawn`
            // (setup() has no reactor context) and never inline (setup() must
            // stay fast and must reach the `[vct] setup complete` marker the
            // boot smoke waits on). Nothing here restarts or quits the
            // launcher: if a swap is needed it is STAGED and armed for the
            // user's own next quit, and an honest `launcher_binary_stale`
            // record explains it.
            tauri::async_runtime::spawn(async {
                let root = match commands::installer::find_local_repo_root() {
                    Ok(r) => r,
                    Err(e) => {
                        // Launcher running outside a clone (PATH wrapper, dev
                        // build). Nothing to reconcile; not an error.
                        tracing::warn!(
                            "[vct] binary-freshness boot probe: no orchestrator root resolved \
                             ({}) — skipping",
                            e
                        );
                        return;
                    }
                };
                let outcome = crate::services::binary_freshness::reconcile_dist_at_rest(&root).await;
                if outcome.is_stale() {
                    tracing::warn!(
                        "[vct] binary-freshness boot probe: STALE (staged={:?}, armed={}) — a \
                         `launcher_binary_stale` record was written; quit + relaunch applies it",
                        outcome.staged, outcome.armed,
                    );
                }
                // v0.2.93 (D-D): the inverse hazard — the RUNNING binary is
                // AHEAD of the install because a merge pull landed upstream's
                // dist binaries before install.py ran and the merge is still
                // stalled (or a resume is pending). Warn-only; the same rule
                // feeds `UpdateStatus::binary_ahead_of_install`. No auto-heal.
                let _ = commands::installer::warn_if_binary_ahead_of_install(&root);
            });

            // v0.2.91 WP-D + WP-H, wired by WP-I: the cheap boot doctor pass,
            // then the owed-work retry driver.
            //
            // `--scope boot` is the in-process-resolution + file-read subset
            // (MCP spawnability, the deferral ledger itself) — it deliberately
            // EXCLUDES binary freshness, which the Rust probe above answers
            // from the RUNNING process version, a fact Python cannot see. Two
            // implementations of one question would contradict each other.
            //
            // The doctor writes its findings into the deferral ledger; the WP-I
            // panel renders them. The launcher itself emits NOTHING here — no
            // event, no toast — so there is exactly one channel for these facts.
            // Exit 1 (a problem was found) is a valid, expected outcome.
            //
            // Same BOOT DISCIPLINE as the probe above: `tauri::async_runtime::
            // spawn`, never a bare `tokio::spawn`, and nothing blocks the
            // `[vct] setup complete` marker.
            tauri::async_runtime::spawn(async {
                let root = match commands::installer::find_local_repo_root() {
                    Ok(r) => r,
                    Err(_) => {
                        // Same no-clone case the freshness probe logs above;
                        // not repeated here to keep boot output honest and thin.
                        return;
                    }
                };
                crate::deferral_ledger::run_boot_doctor_and_retries(root).await;
            });

            // v0.2.103 (plan item 12): re-render the provider-dependent
            // model guidance (the {{MODEL_SELECTION_GRID}} and the
            // provider-conditional CLAUDE.md sections) at launcher startup,
            // so the guidance follows the vendor keys the user actually
            // holds without waiting for the next install/update. The work is
            // Python (`python -m vco_lib.model_guidance refresh`, spawned
            // detached by the trigger); it writes only when the rendered
            // output changes and soft-fails to one log line. Same BOOT
            // DISCIPLINE as the probes above: `tauri::async_runtime::spawn`,
            // never inline, nothing blocks the `setup complete` marker. The
            // DB-backed install-root resolver covers a launcher running
            // outside the clone (the v0.2.37 seed path), which the bare
            // exe walk-up cannot.
            {
                let guidance_handle = app.handle().clone();
                tauri::async_runtime::spawn(async move {
                    use tauri::Manager;
                    let db = guidance_handle.state::<crate::db::Db>();
                    commands::model_guidance::spawn_model_guidance_refresh(
                        db.inner(),
                        commands::model_guidance::REFRESH_TRIGGER_STARTUP,
                    );
                });
            }

            // v0.2.37 (Agent V37-E, 2026-05-27): consume the
            // install_path seed file that install.py may have written
            // alongside the orchestrator clone (see
            // `install.py::_seed_launcher_install_path` for the
            // companion writer). If `app_state['launcher.install_path']`
            // is unset AND a seed exists, write the seed value to
            // app_state and delete the seed file.
            //
            // Why this exists: the launcher's canonical
            // `resolve_orchestrator_root` resolver walks up from
            // `current_exe()` looking for orchestrator-root markers
            // (`vct-module.json` OR `install.py+CLAUDE.md`). That walk
            // FAILS when the launcher binary lives outside the clone
            // (e.g. PATH-installed wrapper at `~/bin/vct-launcher`
            // pointing at a clone in `~/dev/`). `ProjectEnvSettings::populate`
            // then returns `orchestrator_root=None` and
            // `VCT_ORCHESTRATOR_ROOT` is OMITTED from `.claude/env` —
            // exactly the bug that hit user_project_x / user_project_y pre-v0.2.37.
            //
            // install.py knows the install path with certainty (it's
            // PROJECT_ROOT), so it records it out-of-band; this hook
            // promotes the recorded value into the DB on the next
            // launcher boot, where the resolver picks it up via its
            // Strategy 1 (DB cache) before ever needing the walk-up.
            //
            // SECOND ACTION on seed-consume: bulk-refresh every
            // project's `.claude/env` + `.claude/settings.json`. Existing
            // projects created BEFORE this release have stale env files
            // missing `VCT_ORCHESTRATOR_ROOT` (the pre-v0.2.37 uncached
            // resolver returned None silently). Now that the DB cache
            // is warm, re-running the project env writer picks up the
            // correct value and patches the surfaces without any user
            // action. We tie the bulk refresh to a successful seed
            // consume so this isn't a per-boot cost — only once per
            // install/update boundary.
            //
            // v0.2.102 (L6 / OD-6) — boot order vs the settings.json
            // watcher: when this refresh runs, `settings_json_watcher`
            // (spawned further down in this same `setup()`) MUST NOT arm
            // until it completes, else its detached writes would land on
            // an armed watcher and turn the silent boot refresh into a
            // global MCP SIGHUP. That ordering used to be incidental (the
            // refresh simply sat earlier in `setup()`, and the pull-in R
            // report 2026-10-06 documented "the refresh must not be
            // detached" as an exception). It is now STRUCTURAL: the
            // refresh completes a oneshot handed to the watcher spawn,
            // which awaits it (bounded, env-tunable — see
            // `settings_json_watcher::await_refresh_gate`) before
            // registering a single watch. A refresh that outlives the
            // bound arms the watcher anyway with a WARNING.
            //
            // Soft-fail throughout: any error here MUST NOT block boot.
            // The walk-up resolver remains a working fallback for the
            // common case (binary inside the clone).
            let mut install_boundary_refresh_done: Option<
                tokio::sync::oneshot::Receiver<()>,
            > = None;
            {
                use tauri::Manager;
                if let Some(db) = app.try_state::<db::Db>() {
                    let consumed = consume_install_path_seed_if_present(db.inner());
                    if consumed {
                        let (refresh_done_tx, refresh_done_rx) =
                            tokio::sync::oneshot::channel::<()>();
                        install_boundary_refresh_done = Some(refresh_done_rx);
                        let report = commands::projects_v2::
                            refresh_all_projects_env_with_db(db.inner());
                        // Release the watcher gate on every path out of the
                        // refresh (a dropped sender releases it too; sending
                        // keeps the intent explicit).
                        let _ = refresh_done_tx.send(());
                        if !report.refreshed.is_empty()
                            || !report.refreshed_with_warnings.is_empty()
                            || !report.failed.is_empty()
                        {
                            tracing::info!(
                                "[vct] install-boundary env refresh: \
                                 refreshed={} with_warnings={} failed={} skipped={}",
                                report.refreshed.len(),
                                report.refreshed_with_warnings.len(),
                                report.failed.len(),
                                report.skipped.len(),
                            );
                            for (name, err) in &report.failed {
                                tracing::warn!(
                                    "[vct]   env refresh failed for {}: {}",
                                    name, err
                                );
                            }
                        }
                    }
                }
            }

            // P1-B (2026-05-08): one-shot migration of plaintext MCP-server
            // secret settings from `~/.vct/orchestrator.json` into the OS
            // keychain. Self-gated by an `app_state` flag — runs at most
            // once per install and skips silently when nothing needs
            // moving. Soft-fail: the launcher must boot even if the
            // keychain backend is unreachable (the migration just
            // postpones itself to the next start).
            {
                use tauri::Manager;
                if let Some(db) = app.try_state::<db::Db>() {
                    match commands::dashboard::migrate_plaintext_mcp_secrets_to_keychain(
                        db.inner(),
                    ) {
                        Ok(report) => {
                            if !report.migrated_keys.is_empty() {
                                tracing::info!(
                                    "[vct] migrated {} MCP secret(s) to keychain: {:?}",
                                    report.migrated_keys.len(),
                                    report.migrated_keys,
                                );
                            }
                            if !report.skipped_keys.is_empty() {
                                tracing::warn!(
                                    "[vct] warning: {} MCP secret(s) could not be migrated \
                                     to the keychain (will retry on next boot): {:?}",
                                    report.skipped_keys.len(),
                                    report.skipped_keys,
                                );
                            }
                        }
                        Err(e) => {
                            tracing::warn!(
                                "[vct] warning: MCP secret migration failed: {}. \
                                 Will retry on next boot.",
                                e
                            );
                        }
                    }
                }
            }

            // Bug B (v0.2.5): seed the initial hardware snapshot on
            // first launcher boot. Soft-fails so a detection hiccup
            // (e.g. nvidia-smi not on PATH) never blocks boot. The
            // Preferences → Hardware "Re-detect" button overwrites this
            // later with a fresh snapshot.
            //
            // v0.2.34 (Agent B): this remains the FALLBACK path for the
            // genuinely-first-ever launcher boot, BEFORE any update cycle
            // has run. The post-update boundary trigger
            // (`consume_pending_hardware_redetect_if_set`, immediately
            // below) covers every subsequent launcher boot that follows
            // a self-update — together they make snapshot freshness an
            // invariant: a partial-schema row from an older launcher
            // version can never silently linger past one update cycle.
            // The install-time guard (`ensure_fresh_hardware_snapshot_for_install`
            // in `install_module_for_project`) is belt-and-suspenders for
            // manual binary swaps that bypassed the in-app update flow.
            commands::installer::seed_initial_hardware_snapshot_if_missing(
                app.handle().clone(),
            );

            // v0.2.34 (Agent C): launcher-version-change cache-bust for
            // the L0 module catalog. After an `Update orchestrator` the
            // running binary is a new version; the previous launcher's
            // cached L0 envelope may pre-date schema changes or new
            // module entries. Wipe `module_catalog.cache*` so the next
            // Modules-tab visit re-fetches. Same-version restarts are a
            // no-op (cache preserved → first-paint latency unchanged).
            // Soft-fails: a DB hiccup here MUST NOT block boot — the
            // worst case is "user clicks ↻ manually" or "cache survives
            // until its TTL".
            //
            // v0.2.45 V45-F: when bust_cache_if_launcher_version_changed
            // reports VersionChanged, ALSO proactively re-fetch the L0
            // catalog so V45-C's resolve_manifest_for_install (which
            // compares on-disk vs L0 version to pick the freshest source)
            // sees newly-published module versions immediately on the
            // first install/update attempt post-update. Without this,
            // the freshly-busted cache stays empty until something else
            // (UI mount, manual ↻) triggers a fetch — and any module-
            // install flow that fires in that window resolves against
            // L0Synth's empty-cache error path or a stale on-disk
            // manifest.
            //
            // The refresh is spawned non-blocking so launcher boot
            // latency is unaffected; same soft-fail discipline as the
            // bust call itself. cached_module_catalog is idempotent and
            // TTL-bounded (15-min TTL), so over-refresh is harmless if
            // a future change widens the spawn condition.
            //
            // Foundation for every future paid module (per user
            // directive 2026-06-02: "build a strong foundation for
            // every future paid module"). Periodic timer refresh
            // deferred to v0.2.46-46-4.
            {
                use tauri::Manager;
                if let Some(db) = app.try_state::<db::Db>() {
                    let bust_outcome =
                        commands::module_catalog_client::bust_cache_if_launcher_version_changed(
                            db.inner(),
                        );
                    // R2-4: chunker-REVISION deferral. Compares the live
                    // `_CHUNKER_REVISION` sentinel from chunking.py against
                    // the persisted last-seen value and, on change, writes
                    // the re-sync deferral — the consumer the sentinel's own
                    // contract comment always promised. Runs every boot (not
                    // gated on VersionChanged) so a chunking.py revision bump
                    // shipped without a launcher-version bump is still detected.
                    // (The one-off v0.2.46 semver-boundary hook this sat beside
                    // was retired in v0.2.103, superseded by this revision-keyed
                    // path — owner decision 2026-10-15.)
                    // Soft-fails: any read/DB/python error Skips without blocking
                    // boot.
                    let _ = commands::chunker_revision_deferral::write_chunker_deferral_if_revision_changed(
                        db.inner(),
                    );
                    if matches!(
                        bust_outcome,
                        commands::module_catalog_client::VersionBustOutcome::VersionChanged { .. }
                    ) {
                        let refresh_handle = app.handle().clone();
                        tauri::async_runtime::spawn(async move {
                            use tauri::Manager;
                            tracing::info!(
                                "[v0.2.45 V45-F] refreshing L0 module catalog post launcher-version-change"
                            );
                            let db = refresh_handle.state::<crate::db::Db>();
                            match commands::module_catalog_client::cached_module_catalog(
                                db.inner(),
                            )
                            .await
                            {
                                Ok(catalog) => {
                                    tracing::info!(
                                        "[v0.2.45 V45-F] L0 catalog refreshed (modules: {})",
                                        catalog.modules.len()
                                    );
                                }
                                Err(e) => {
                                    tracing::warn!(
                                        "[v0.2.45 V45-F] L0 catalog refresh failed (soft-fail): {}",
                                        e
                                    );
                                }
                            }
                        });
                    }
                }
            }

            // v0.2.45 V45-E: one-shot startup backfill of module_installs
            // rows stuck in the pre-v0.2.45 partial-failure state.
            //
            // Pre-v0.2.45, `start_container_after_install` failures called
            // `set_module_last_error` without flipping `status` — the row
            // sat in:
            //   status='installed' + last_error != NULL + container_name IS NULL
            // → invisible to V44-G4's `status IN ('error', 'broken')`
            // auto-retry predicate. The V45-E status-flip in
            // commands/modules.rs prevents NEW occurrences; this backfill
            // heals EXISTING rows from previous launcher versions so they
            // surface to V44-G4 on the next sweep.
            //
            // Idempotent (WHERE filters on the partial-failure shape, so
            // already-flipped rows are excluded). Non-destructive (UPDATE
            // only). Soft-fail (a DB hiccup MUST NOT block boot — the
            // manual "Reinstall" button remains the recovery path).
            {
                use tauri::Manager;
                if let Some(db) = app.try_state::<db::Db>() {
                    match db.backfill_partial_container_start_failures() {
                        Ok(0) => { /* clean slate; no rows to patch */ }
                        Ok(n) => {
                            tracing::info!(
                                "[v0.2.45 V45-E] backfilled {} module_installs row(s) \
                                 from 'installed'+last_error partial-failure state \
                                 → 'error' (now visible to V44-G4 auto-retry)",
                                n
                            );
                            // Roll up a single audit entry rather than
                            // one-per-row — this is a system-wide
                            // migration step, not a per-(project,module)
                            // user action. `project_id`/`module_id` left
                            // None: the sweep's scope is orchestrator-wide.
                            let _ = db.audit(
                                "module_installs_partial_failure_backfill_v0245_v45_e",
                                None,
                                None,
                                &serde_json::json!({
                                    "rows_backfilled": n,
                                    "reason": "pre-v0.2.45 container-start-failure left status='installed' + last_error != NULL + container_name = NULL — invisible to V44-G4 status IN ('error','broken') auto-retry predicate",
                                    "remediation": "flipped status='installed' → 'error' so V44-G4 picks them up on the next sweep",
                                }),
                            );
                        }
                        Err(e) => {
                            tracing::warn!(
                                "[v0.2.45 V45-E] backfill SQL failed (soft-fail; \
                                 manual Reinstall remains the recovery path): {}",
                                e
                            );
                        }
                    }
                }
            }

            // v0.2.34 (Agent B): if the previous launcher process flagged
            // the next boot as "needs a fresh hardware redetect" (set by
            // the update pipeline's bookkeeping, phase 12 of
            // `update_run::run_update`, right before restart), consume the flag here and spawn a background
            // redetect job. Catches v0.2.20-style schema gaps where a
            // newly-shipped field needs to be backfilled on the user's
            // existing snapshot. Soft-fails — the manual Preferences
            // button remains the recovery path.
            commands::installer::consume_pending_hardware_redetect_if_set(
                app.handle().clone(),
            );

            // v0.2.91 WP-E item 2 — the CONVERGENCE ENGINE boot pass.
            //
            // Replaces the migration-010 follow-up backfill that stood here
            // from 2026-05-10 to v0.2.90. That block was double-gated into
            // uselessness and converged NOTHING for a year:
            //   (a) it only touched projects with `count_project_mcp_servers
            //       == 0`, so legacy projects' stale pre-retirement `ollama`
            //       rows were never reachable; and
            //   (b) its only action was to re-run `populate_*`, a PURE
            //       mirror of `.claude/settings.json` / `.mcp.json` — and
            //       modern installs register bundled MCPs GLOBALLY in
            //       `~/.claude.json`, so those files are empty and the
            //       populate inserted 0 rows for the zero-row projects,
            //       every boot, forever.
            // Catalog alignment was never populate's job; populate stays a
            // pure disk mirror and the engine owns the current-defaults
            // convergence (see `convergence` module docs).
            //
            // Spawned, not inline: the engine's deferral channel shells out
            // to Python on a non-clean pass, and NOTHING may sit between here
            // and the `[vct] setup complete` marker. `tauri::async_runtime::
            // spawn` (never a bare `tokio::spawn` — a bare spawn from this
            // sync `setup()` has no reactor: the v0.2.90 boot-death class).
            // Fully soft-fail and idempotent across boots.
            {
                let converge_handle = app.handle().clone();
                tauri::async_runtime::spawn(async move {
                    // The sweep itself is BLOCKING (SQLite under a mutex, two
                    // small file reads per project, and a Python spawn on the
                    // deferral path). Running it inline in an async task would
                    // occupy a runtime worker for its whole duration; hand it
                    // to the blocking pool instead. `spawn_blocking` INSIDE the
                    // async spawn, never instead of it: the marker semantics
                    // above depend on `setup()` returning immediately, and
                    // `tauri::async_runtime::spawn` is what guarantees that.
                    let joined = tauri::async_runtime::spawn_blocking(move || {
                        use tauri::Manager;
                        let db = converge_handle.try_state::<db::Db>()?;
                        let repo_root =
                            commands::installer::find_local_repo_root().ok();
                        Some(crate::convergence::converge_at_boot(
                            db.inner(),
                            repo_root.as_deref(),
                        ))
                    })
                    .await;
                    let report = match joined {
                        Ok(Some(report)) => report,
                        // No DB state yet — nothing to converge, not an error.
                        Ok(None) => return,
                        Err(e) => {
                            tracing::warn!(
                                "[vct] convergence (boot): sweep task did not \
                                 complete ({}); nothing converged this boot",
                                e
                            );
                            return;
                        }
                    };
                    if !report.is_quiet() {
                        tracing::info!(
                            "[vct] convergence (boot): seeded {} row(s), retired {}, \
                             skipped {} unreadable project(s), {} pending",
                            report.seeded,
                            report.retired,
                            report.skipped_unreadable,
                            report.pending.len()
                        );
                    }
                });
            }

            // v0.2.27 (Wave 2 / agent-skill-keyword-suggest-and-fs-disable
            // plan): one-time migration sweep that moves any
            // `enabled=0` agent/skill file from `.claude/agents/`
            // (or `.claude/skills/`) into its sibling
            // `.claude/agents.disabled/` (or `.claude/skills.disabled/`)
            // directory. Pre-v0.2.27 the launcher's "disable" toggle
            // only flipped a DB flag — Claude Code still discovered the
            // file via its `.claude/agents/*.md` glob, so disabled
            // entries kept appearing in autocomplete and autonomous
            // invocation. The sibling-`.disabled/` layout takes them
            // out of Claude's discovery globs without deleting user data.
            //
            // Idempotent: `migrate_disabled_files_to_disabled_dir` is a
            // no-op for any row whose file is already in the right
            // location (counted as `already_disabled`). Safe to run on
            // every launcher boot; the steady-state cost is one bounded
            // SQLite query per registered project + zero filesystem
            // mutations.
            //
            // Soft-fail per project: one project's migration error
            // (missing folder, permission denied, partial filesystem)
            // MUST NOT block other projects' migrations or launcher
            // boot. We log + continue. Per-file errors are bundled
            // inside `MigrationReport.errors`; the sweep itself keeps
            // going across files.
            //
            // Cost: O(disabled_rows) per project on the DB side; one
            // `fs::rename` per file actually moved. After the first
            // boot post-update the work is amortised to zero (no rows
            // need moving). Bounded.
            {
                use tauri::Manager;
                if let Some(db) = app.try_state::<db::Db>() {
                    if let Ok(rows) = db.list_projects() {
                        let mut total_moved = 0usize;
                        for proj in &rows {
                            let folder = std::path::PathBuf::from(&proj.folder_path);
                            if !folder.is_dir() {
                                // Project row points at a folder that
                                // no longer exists on disk (deleted
                                // externally). Skip silently — the
                                // user will see the broken project in
                                // the GUI; not our problem to surface
                                // here.
                                continue;
                            }
                            match db.migrate_disabled_files_to_disabled_dir(
                                &proj.id, &folder,
                            ) {
                                Ok(report) => {
                                    total_moved += report.moved;
                                    // Only log when there's actually
                                    // something interesting — a clean
                                    // no-op (moved=0, no errors,
                                    // nothing in both_locations) is
                                    // the common steady state and
                                    // doesn't deserve log noise.
                                    if report.moved > 0
                                        || !report.errors.is_empty()
                                        || report.both_locations > 0
                                    {
                                        tracing::info!(
                                            "[vct] migrate-disabled: \
                                             project={} moved={} \
                                             already_disabled={} \
                                             stale={} both={} errors={}",
                                            proj.name,
                                            report.moved,
                                            report.already_disabled,
                                            report.stale_rows,
                                            report.both_locations,
                                            report.errors.len(),
                                        );
                                        for err in &report.errors {
                                            tracing::warn!(
                                                "[vct]   migrate-disabled \
                                                 warning ({}): {}",
                                                proj.name, err,
                                            );
                                        }
                                    }
                                }
                                Err(e) => {
                                    tracing::warn!(
                                        "[vct] migrate-disabled: \
                                         project={} failed: {} \
                                         (continuing with next project)",
                                        proj.name, e,
                                    );
                                }
                            }
                        }
                        if total_moved > 0 {
                            tracing::info!(
                                "[vct] migrate-disabled: total {} \
                                 agent/skill file(s) moved to \
                                 .disabled/ siblings across {} project(s)",
                                total_moved,
                                rows.len(),
                            );
                        }
                    }
                }
            }

            // NEW-12 (2026-05-28): init-time migration of legacy shared-KG
            // collection names in `kg_collection_access`.
            //
            // Pre-v0.2.12 installs may carry `VibeCodedTools_KnowledgeGraph`
            // rows; v0.2.12–v0.2.22 installs may carry the lowercase-c
            // `VibecodedOrchestrator_KnowledgeGraph`. Both are rewritten to
            // THIS machine's shared class — the persisted orchestrator-root
            // pointer (v0.2.103, R24: never the shipped constant; on a clone
            // whose root owns the folder-derived lowercase-c name, that name
            // IS the shared class and is left alone).
            //
            // Dedup-then-rename: if BOTH legacy and canonical rows exist
            // for the same project_id, the legacy duplicate is deleted and
            // only the canonical row is kept. Idempotent — a second boot
            // with no legacy rows is a no-op. Soft-fail: a DB error is
            // logged and never blocks boot.
            {
                use tauri::Manager;
                if let Some(db) = app.try_state::<db::Db>() {
                    match db.migrate_legacy_shared_kg_collection_names_to_root_pointer() {
                        Ok((_, 0)) => {}
                        Ok((canonical, n)) => {
                            tracing::info!(
                                "[vct] migrate-shared-kg: renamed {} \
                                 legacy row(s) → '{}'",
                                n, canonical
                            );
                            let _ = db.audit(
                                "kg_collection_access_legacy_migrated",
                                None,
                                None,
                                &serde_json::json!({
                                    "canonical": canonical,
                                    "renamed_count": n,
                                }),
                            );
                        }
                        Err(e) => {
                            tracing::warn!(
                                "[vct] migrate-shared-kg warning (non-fatal): {}",
                                e
                            );
                        }
                    }
                }
            }

            // v0.2.46 Decision A — orchestrator-root primary/shared backfill.
            //
            // For users upgrading from any release v0.2.12-v0.2.45 where
            // the write-time auto-sync didn't exist yet: the GUI's "Save
            // KG binding" path wrote one row at a time, so a primary
            // rebind never propagated to shared. v0.2.46 fixes write-
            // time via `Db::set_project_kg_binding_with_root_sync` in
            // `project_state.rs`; THIS boot step backfills any drift
            // that was left over from the prior release shape.
            //
            // Idempotent (no-op when shared already matches primary). No
            // network calls (pure SQLite). Soft-fail.
            //
            // Position: AFTER NEW-12 (canonical name finalized first) and
            // BEFORE W40-B (so the cross-prefix adopt operates on a
            // shared row that's already aligned with primary).
            {
                use tauri::Manager;
                if let Some(db) = app.try_state::<db::Db>() {
                    match db.inner().sync_shared_to_primary_for_orchestrator_root() {
                        Ok((updated, inserted)) => {
                            if updated > 0 || inserted > 0 {
                                tracing::info!(
                                    "[vct] sync-shared-to-primary (boot): \
                                     orchestrator-root updated={} inserted={}",
                                    updated, inserted
                                );
                                let _ = db.audit(
                                    "kg_binding_shared_synced_to_primary_at_boot",
                                    None,
                                    None,
                                    &serde_json::json!({
                                        "updated": updated,
                                        "inserted": inserted,
                                    }),
                                );
                            }
                        }
                        Err(e) => {
                            tracing::warn!(
                                "[vct] sync-shared-to-primary warning (non-fatal): {}",
                                e
                            );
                        }
                    }
                }
            }

            // v0.2.46 Decision A/B/C cousin — kg_collection_access reconcile.
            //
            // Drops `kg_collection_access` rows whose collection_name (a)
            // doesn't appear in any `project_kg_bindings` row on this
            // machine AND (b) doesn't exist as a Weaviate class. These
            // are orphans left over from prior rebinds where the access
            // matrix wasn't kept in sync.
            //
            // The on-write propagation in `set_project_kg_binding_with_root_sync`
            // (project_state.rs) handles the forward case; this boot step
            // backfills any drift from before the on-write propagation
            // existed (every release v0.2.12-v0.2.45).
            //
            // Soft-fail: Weaviate unreachable → log + continue. Pure-SQL
            // path is tested in `kg_access_propagation_tests`; the
            // `_at_boot` wrapper just adds the HTTP probe.
            //
            // Position: AFTER sync-shared-to-primary (so the orchestrator-
            // root shared row's collection_name is already canonical) and
            // BEFORE W40-B (W40-B may itself rebind, but it tags the
            // change with `manual_override:v0.2.40-prefix-adopt`; the
            // on-write propagation also handles that path).
            //
            // v0.2.49 batch 3 (black-screen cold-start fix) + Phase 3
            // F-1 reorder ship-blocker:
            //
            // Both boot probes (W40-B adopt + the orphan-prune
            // reconcile) were moved off the synchronous setup() path
            // into async `tokio::spawn` in batch 3 to fix the black-
            // screen-on-cold-start UX. Step C/Phase 3 then adds a
            // `tokio::sync::oneshot` channel between them so that the
            // RECONCILE TASK AWAITS THE ADOPT TASK'S COMPLETION before
            // running its orphan-prune sweep.
            //
            // Why ordering matters (audit finding F-1, SHIP-BLOCKER):
            // the adopt task rewrites `project_kg_bindings` rows whose
            // collection_name points at a missing class to point at a
            // populated cross-prefix candidate. Before the rewrite, the
            // matching `kg_collection_access` rows are "orphans" by the
            // reconcile sweep's definition (their collection_name is
            // absent from both `project_kg_bindings` AND Weaviate).
            // Running reconcile BEFORE adopt → orphans get dropped →
            // adopt rewrites the binding → the access row is gone →
            // the user has to manually re-grant access. Running
            // reconcile AFTER adopt → the binding rewrite + the
            // in-call `kg_rename_access` propagate the access row to
            // the new collection name → reconcile sees the row as
            // legitimate → no drop.
            //
            // The oneshot is the cleanest signal: `tx.send(())` on
            // adopt completion (success OR failure — reconcile waits
            // only for "adopt is done," not "adopt succeeded"). The
            // receive is awaited by the reconcile spawn before its
            // sweep starts. Deadlocks instantly on mis-wire (no
            // dropped-sender silent-skip), unlike `Notify` which can
            // swallow `notify_one()` calls when no listener is
            // registered.
            //
            // The boot-order assertion test
            // `boot_reconcile_runs_strictly_after_adopt` in
            // `vct-launcher-core::db::access` pins this contract via
            // an `Arc<Mutex<Vec<&'static str>>>` order log; future
            // refactors that accidentally inverse the order will fail
            // the assertion immediately.
            let (adopt_done_tx, adopt_done_rx) =
                tokio::sync::oneshot::channel::<()>();

            // W40-B (v0.2.40, 2026-05-30): cross-prefix KG binding
            // adoption + env regen-on-stale.
            //
            // Mirrors `install.py` W40-A's `_self_heal_kg_bindings_on_update`
            // cross-prefix extension at LAUNCHER BOOT, so users who
            // never re-run `install.py --update` still get healed on
            // the next launcher start.
            //
            // For each `project_kg_bindings` row whose `collection_name`
            // doesn't exist in Weaviate AND has no case-sibling
            // (NEW-12 / case-insensitive heal owns that path), probe
            // Weaviate for same-suffix classes (`*_KnowledgeGraph`)
            // with `row_count > 0`. Auto-adopt on a single populated
            // candidate; defer with a warning on multiple; no-op on
            // zero. Adopted rows are tagged
            // `manual_override=v0.2.40-prefix-adopt` in `config_json`
            // so the env-backfill path (`_align_env_with_db_bindings`
            // in `vco_lib/project_init.py`) trusts the new value on
            // the next `populate()`.
            //
            // After adoption: regenerate every project's env files
            // whose binding `updated_at` is newer than the env file's
            // mtime. Without this, the env files keep advertising the
            // pre-adoption name and the MCP subprocess still talks to
            // the missing collection.
            //
            // Position: AFTER NEW-12 so the canonical name is
            // finalized before we look at "still-missing" rows.
            //
            // Soft-fail throughout: Weaviate unreachable → log + skip
            // (boot continues; install.py --update or the next launch
            // will retry). Per-project env regen errors are logged
            // and never block other projects.
            //
            // Async needed because the function does HTTP probes;
            // wrap in `tauri::async_runtime::block_on` so the
            // synchronous setup closure isn't restructured.
            //
            // v0.2.49 batch 3 (black-screen cold-start fix):
            // moved off the synchronous setup() path into an async
            // tokio::spawn. Pre-fix: this block alone could dominate
            // boot wall-clock — it does N+1 HTTP probes to Weaviate
            // (one /v1/schema fetch + one Aggregate query per
            // candidate same-suffix class per ambiguous binding row)
            // PLUS per-project env-file regen. On a host with many
            // projects + a slow Weaviate, the block_on could sit for
            // 5-15 s, with the launcher window stuck black. Post-fix:
            // runs asynchronously after window paint; user sees the
            // GUI immediately. Idempotency unchanged — re-running
            // the adopt step is harmless (already-adopted rows are
            // tagged manual_override:v0.2.40-prefix-adopt and skipped
            // on the second pass).
            {
                let adopt_handle = app.handle().clone();
                tauri::async_runtime::spawn(async move {
                    use tauri::Manager;
                    let Some(db) = adopt_handle.try_state::<db::Db>()
                    else {
                        return;
                    };
                    // Weaviate URL: the launcher.db `service_endpoints` row
                    // (v0.2.97), else the compiled default. No env var.
                    let weaviate_url =
                        vct_launcher_core::services::service_endpoints::machine_weaviate_url(
                            db.inner(),
                        );

                    let adopt_report = db
                        .inner()
                        .adopt_populated_collections_at_boot(&weaviate_url)
                        .await;

                    match adopt_report {
                        Ok(report) => {
                            if report.adopted > 0 || report.deferred > 0 {
                                tracing::info!(
                                    "[vct] adopt-populated: \
                                     adopted={} deferred={} no_change={}",
                                    report.adopted,
                                    report.deferred,
                                    report.no_change,
                                );
                                let _ = db.audit(
                                    "kg_binding_prefix_adopted_at_boot",
                                    None,
                                    None,
                                    &serde_json::json!({
                                        "adopted": report.adopted,
                                        "deferred": report.deferred,
                                        "no_change": report.no_change,
                                        "weaviate_url": weaviate_url,
                                    }),
                                );
                            }

                            // Env regen-on-stale: for each project
                            // whose binding updated_at is newer than
                            // the env file mtime, re-render env files.
                            // We trigger this regardless of whether
                            // THIS boot's adopt step rewrote any
                            // binding — a binding could have been
                            // touched by a prior boot, the GUI, or
                            // install.py --update without the env
                            // files being regenerated yet.
                            //
                            // F3 (v0.2.101): each regen is a Python
                            // subprocess (300 s cap), so the loop runs on
                            // the blocking pool instead of parking this
                            // tokio worker. Awaited, so the reconcile
                            // signal below still fires after it. Soft-fail
                            // on a join error, like every step here.
                            if let Err(e) =
                                commands::blocking::run_with_db_on_blocking_pool(
                                    adopt_handle.clone(),
                                    "adopt-populated env regen",
                                    |db| {
                                        if let Ok(projects) = db.list_projects() {
                                            let mut regened = 0usize;
                                            for proj in &projects {
                                                let folder = std::path::Path::new(
                                                    &proj.folder_path,
                                                );
                                                if !folder.is_dir() {
                                                    continue;
                                                }
                                                let env_path =
                                                    folder.join(".claude").join("env");
                                                if !commands::project_env_settings::
                                                    should_regenerate_env_for_project(
                                                        db,
                                                        &proj.id,
                                                        &env_path,
                                                    )
                                                {
                                                    continue;
                                                }
                                                match commands::projects_v2::
                                                    refresh_project_env_with_db(
                                                        db, &proj.id,
                                                    )
                                                {
                                                    Ok(_) => {
                                                        regened += 1;
                                                    }
                                                    Err(e) => {
                                                        tracing::warn!(
                                                            "[vct] adopt-populated env \
                                                             regen failed for {}: {}",
                                                            proj.name, e
                                                        );
                                                    }
                                                }
                                            }
                                            if regened > 0 {
                                                tracing::info!(
                                                    "[vct] adopt-populated: env \
                                                     regenerated for {} project(s) \
                                                     (binding newer than env file)",
                                                    regened
                                                );
                                            }
                                        }
                                    },
                                )
                                .await
                            {
                                tracing::warn!(
                                    "[vct] adopt-populated env regen: {}",
                                    e
                                );
                            }
                        }
                        Err(e) => {
                            // Weaviate unreachable / schema fetch
                            // failed — the prefix-adopt step is best-
                            // effort; install.py --update is the
                            // canonical recovery path.
                            tracing::warn!(
                                "[vct] adopt-populated warning (non-fatal): {}",
                                e
                            );
                        }
                    }

                    // v0.2.49 Phase 3 F-1: signal the reconcile task
                    // that adopt is done. We send `Ok` regardless of
                    // success or failure — reconcile should run after
                    // adopt COMPLETES, not after adopt SUCCEEDS. A
                    // failed adopt that leaves the binding pointing at
                    // a missing class still needs reconcile to run for
                    // OTHER bindings whose state is healthy. The
                    // `.ok()` discard is intentional: if the receiver
                    // was dropped (the reconcile task didn't spawn for
                    // any reason), there's nothing to signal.
                    let _ = adopt_done_tx.send(());
                });
            }

            // v0.2.49 Phase 3 F-1 — orphan-prune reconcile, MUST run
            // after the adopt task above completes. The oneshot
            // receiver is awaited at the top of the task body; the
            // sweep starts only after `adopt_done_tx.send(())` fires.
            // See the long comment block above the channel declaration
            // for the full reorder rationale.
            //
            // Soft-fail throughout: a slow Weaviate probe doesn't
            // block window paint (we run async); a failed reconcile
            // call logs + skips the sweep (next boot retries; the
            // boot reconcile is idempotent by construction).
            {
                let reconcile_handle = app.handle().clone();
                tauri::async_runtime::spawn(async move {
                    use tauri::Manager;
                    // Phase 3 ordering gate: wait for adopt to finish
                    // before sweeping. A dropped sender (adopt task
                    // didn't spawn) would resolve the `.await` to Err
                    // — in that case we still proceed with the
                    // reconcile because the alternative (skip
                    // reconcile entirely) would leave orphans
                    // forever. The `.ok()` discard means "proceed
                    // regardless of channel state."
                    let _ = adopt_done_rx.await;

                    let Some(db) = reconcile_handle.try_state::<db::Db>()
                    else {
                        return;
                    };
                    // v0.2.97: the launcher.db `service_endpoints` row —
                    // this read only `WEAVIATE_URL`, so on a machine with an
                    // adopted or moved Weaviate the boot sweep judged the
                    // wrong instance's schema.
                    let weaviate_url =
                        vct_launcher_core::services::service_endpoints::machine_weaviate_url(
                            db.inner(),
                        );
                    match db
                        .inner()
                        .reconcile_kg_collection_access_at_boot(&weaviate_url)
                        .await
                    {
                        Ok(dropped) => {
                            if dropped > 0 {
                                tracing::info!(
                                    "[vct] reconcile-kg-access (boot): dropped {} \
                                     orphan kg_collection_access rows",
                                    dropped
                                );
                                let _ = db.audit(
                                    "kg_collection_access_reconciled_at_boot",
                                    None,
                                    None,
                                    &serde_json::json!({ "dropped": dropped }),
                                );
                            }
                        }
                        Err(e) => {
                            tracing::warn!(
                                "[vct] reconcile-kg-access warning (non-fatal): {}",
                                e
                            );
                        }
                    }
                });
            }

            // v0.2.49 Phase 6 S-4 — boot folder sanity check. Walks every
            // `projects` row and Path::is_dir-checks the recorded
            // `folder_path`, then stamps the `folder_missing_at_last_boot`
            // column accordingly. The frontend reads the result via
            // `read_project_folder_missing_flags` and renders a non-
            // blocking warning banner on each affected project card.
            //
            // Runs INDEPENDENTLY of the Stream C adopt/reconcile oneshot
            // pair above — this probe touches `projects.folder_missing_at_
            // last_boot`, which is orthogonal to `project_kg_bindings`
            // and `kg_collection_access`. No ordering coordination is
            // required between this task and the F-1 ordered pair.
            //
            // Soft-fail throughout: DB errors at any step log via
            // eprintln and skip — the launcher boots even when the
            // probe can't run. Spawned as a separate tokio task so it
            // doesn't block window paint; the work itself is bounded
            // (one fs::is_dir per project row) so it stays well under
            // the 5 s startup budget.
            {
                let folder_probe_handle = app.handle().clone();
                tauri::async_runtime::spawn(async move {
                    use tauri::Manager;
                    let Some(db) = folder_probe_handle.try_state::<db::Db>()
                    else {
                        return;
                    };
                    let report = commands::project_folder_health::run_folder_probe(
                        db.inner(),
                        commands::project_folder_health::default_folder_check,
                    );
                    if report.newly_missing > 0 || report.newly_returned > 0 {
                        tracing::info!(
                            "[vct] folder-probe: newly_missing={} newly_returned={} \
                             unchanged_healthy={} unchanged_missing={} update_errors={}",
                            report.newly_missing,
                            report.newly_returned,
                            report.unchanged_healthy,
                            report.unchanged_missing,
                            report.update_errors.len(),
                        );
                        let _ = db.inner().audit(
                            "project_folder_health_probe_completed",
                            None,
                            None,
                            &serde_json::json!({
                                "newly_missing": report.newly_missing,
                                "newly_returned": report.newly_returned,
                                "unchanged_healthy": report.unchanged_healthy,
                                "unchanged_missing": report.unchanged_missing,
                                "update_errors": report.update_errors,
                            }),
                        );
                    }
                });
            }

            // v0.2.21 Step 6: bring up the detached vct-hub binary if
            // it isn't already running. `ensure_hub_running` is best-
            // effort — a missing binary or failed spawn drops the
            // launcher into "hub-unavailable degraded mode" (resolver
            // falls back to env vars; supervisor doesn't run) but
            // never blocks the GUI from coming up. Run in a blocking
            // task so its synchronous Command::status() doesn't stall
            // the Tauri runtime; `--start-if-not-running` itself
            // returns within ~100 ms (it spawns a detached child and
            // does NOT wait for the hub to bind), so this is a small
            // budget either way.
            tauri::async_runtime::spawn_blocking(|| {
                let _ = hub_launcher::ensure_hub_running();
            });

            // v0.2.103 (owner ruling 2026-10-15): auto-start the container
            // ENGINE this install uses (Docker Desktop / the podman machine
            // or socket) when it is down — the same ONE Python home the
            // session hooks and the hub spawn
            // (`python -m vco_lib.container_engine_start ensure`, detached,
            // idempotent, soft-fail; `VCT_CONTAINER_ENGINE_AUTOSTART=0`
            // opts out). Opening the launcher is one of the moments the
            // engine may simply not be running yet; this never blocks the
            // GUI — the spawn is fire-and-forget.
            tauri::async_runtime::spawn_blocking(|| {
                let _ =
                    vct_launcher_core::services::engine_autostart::spawn_engine_start_cli();
            });

            // v0.2.33 (Agent C, architecture review §10.b): startup
            // reconciler. Walks every `module_installs` row with
            // status='installed' and verifies that the extracted
            // manifest at `~/.vct/modules/<id>/vct-module.json` is
            // present on disk. Rows missing their manifest get
            // flipped to status='broken' (CHECK extended by
            // migration 021) so the catalog tile can render
            // kind=`broken` + a Reinstall CTA.
            //
            // Runs AFTER `ensure_hub_running` was kicked (above) so
            // the hub's bearer-auth file is already being written
            // by the time we'd hit any hub-backed code paths — even
            // though the reconciler itself only reads launcher.db.
            // Runs BEFORE the GUI mounts so the user never sees a
            // stale "Installed" badge for a row whose on-disk
            // artifact is gone.
            //
            // Bounded soft-fail: per-row errors log + skip, top-
            // level DB errors return an empty report. Total runtime
            // is bounded by the number of installed module rows
            // (one fs::is_file check + one UPDATE per row), so it
            // stays under the 5 s startup budget even on slow disks.
            {
                use tauri::Manager;
                let db_ref = app.state::<crate::db::Db>();
                let report = commands::module_reconciler::reconcile_installed_modules(&db_ref);
                if !report.broken.is_empty() {
                    tracing::warn!(
                        "[vct] reconciler: {} module(s) marked broken (missing on-disk \
                         manifest): {:?}",
                        report.broken.len(),
                        report.broken,
                    );
                }
                if !report.healed_installing.is_empty() {
                    // v0.2.66: rows wedged at status='installing' from an
                    // interrupted install (launcher restarted mid-pull)
                    // were auto-healed to 'error' so they stop spinning
                    // and become retry-eligible.
                    tracing::warn!(
                        "[vct] reconciler: {} module(s) auto-healed from wedged \
                         'installing' to 'error' (interrupted install): {:?}",
                        report.healed_installing.len(),
                        report.healed_installing,
                    );
                }
            }

            // v0.2.43 V0243-3: license_keys self-heal. If the table is empty
            // AND ~/.vct/license.key exists with a non-empty key (legacy file
            // written by pre-v0.2.40 installers), backfill a row and write the
            // key to the OS keychain. Soft-fail; must run before the GUI mounts
            // so the License Manager tile shows a sensible state on first boot.
            {
                use tauri::Manager;
                let db_ref = app.state::<crate::db::Db>();
                commands::licensing::backfill_license_key_from_legacy_file(&db_ref);
            }
            // v0.2.112: validate a stored key no server ever answered for (the
            // one just backfilled, or one whose earlier attempts were offline).
            // Off the setup thread: it is an HTTP call with an 8 s timeout.
            {
                let handle = app.handle().clone();
                tauri::async_runtime::spawn(async move {
                    use tauri::{Emitter, Manager};
                    let db_ref = handle.state::<crate::db::Db>();
                    if commands::licensing::validate_root_license_at_boot(&db_ref).await {
                        // An already mounted badge re-reads the cached tier.
                        let _ = handle.emit("license://validated", ());
                    }
                });
            }

            // The dashboard's old telemetry switches changed nothing: carry a
            // saved OFF to the real switch, once. Blocking pool: it may start
            // Python.
            {
                let handle = app.handle().clone();
                tauri::async_runtime::spawn_blocking(move || {
                    use tauri::Manager;
                    commands::dashboard::honour_legacy_telemetry_off_at_boot(
                        &handle.state::<crate::db::Db>(),
                    );
                });
            }

            // System tray (v1.1)
            if let Err(e) = tray::setup(&app.handle()) {
                tracing::error!("[vct] tray setup failed: {}", e);
            }
            // Activity registry → `activity://changed` + the tray's dot,
            // tooltip and menu label. After the tray, so the first snapshot
            // has an icon to draw on; it still runs when the tray failed to
            // build (the GUI event does not depend on it).
            activity_panel::init(&app.handle());
            // Daily launcher self-update check. Honors `auto_check_enabled`
            // toggle in ~/.vct/launcher-update-state.json (default ON).
            // Emits `vct-launcher-update-available` event when remote HEAD
            // has new commits — never auto-applies.
            commands::self_update::spawn_daily_check(app.handle().clone());

            // v0.2.102 (S16-13 / OD-7) review fix 4: the hidden-idle
            // stale-binary self-relaunch check, as its OWN background loop —
            // deliberately NOT in `tray.rs`, so it keeps running when the
            // system tray failed to build (a session with no
            // StatusNotifier host). One periodic check
            // (`VCT_LAUNCHER_STALE_IDLE_CHECK_SECS`, default 10 min) that
            // leaves the launcher alone unless a `launcher_binary_stale`
            // record exists, this process started `--start-hidden`, no
            // window is visible, no update is in flight and no modal is
            // pending; the act is the restart modal's own guarded relaunch.
            commands::restart::spawn_stale_idle_checks(app.handle().clone());

            // v0.2.97: materialize the bundled core-module manifests into the
            // state dir (the hub does the same at its own start) — every
            // manifest reader looks there, and nothing used to write it.
            if let Some(warning) = vct_launcher_core::bundled_manifests::sync_bundled_manifests(
                &crate::paths::vct_root_dir(),
            )
            .warning()
            {
                tracing::warn!("[vct] could not materialize bundled manifests: {}", warning);
            }

            // v0.2.18 Commit 3: OpenAI key startup recovery state machine.
            // Reads the keychain row at
            //   (Shared { project_id = SENTINEL_SHARED }, module_id = "user",
            //    key = "openai_api_key")
            // and validates it via the free `GET /v1/models/...` probe.
            // Drives the previously-valid-now-invalid → fallback-to-local
            // transition AND the previously-invalid-now-valid → restore
            // transition. Emits `vct-openai-key-invalidated` /
            // `vct-openai-key-restored` for the Preferences toast UI
            // (Commit 7). Soft-fails throughout — boot continues even on
            // keychain hiccups or network outages.
            //
            // Free-tier users (no key in keychain) hit the early-return at
            // the top of `run_openai_startup_recheck` — zero network cost,
            // zero state mutation.
            let openai_recheck_handle = app.handle().clone();
            tauri::async_runtime::spawn(async move {
                if let Err(e) = commands::openai_cmd::run_openai_startup_recheck(
                    openai_recheck_handle,
                )
                .await
                {
                    tracing::warn!("[vct] openai startup recheck warning (non-fatal): {}", e);
                }
            });
            // Auto-start the shared compose stack (Weaviate / local model server /
            // code_embed). Runs in the background — must NOT block the
            // tray or main window from rendering. Surfaces progress via
            // the `vct-services-lifecycle` event; surfaces externally-
            // managed services for the Adopt/Parallel dialog via
            // `vct-external-services-detected`. See
            // `commands::lifecycle::auto_start_on_boot` for the state
            // machine.
            let app_handle_for_services = app.handle().clone();
            tauri::async_runtime::spawn(async move {
                commands::lifecycle::auto_start_on_boot(app_handle_for_services).await;
            });

            // v0.2.21 Stream B: per-project container resume + daily
            // weights-update poll. Resume sweeps every install row with
            // a non-null container_name and restarts any whose
            // `is_container_running` probe returns false. The daily
            // poller hits /rl-latest-version every 24h per installed
            // RL reranker project; on `has_update=true` it emits
            // `module://weights-update-available` for Stream D's
            // WeightsUpdatePrompt component. Soft-fail throughout —
            // never blocks setup, never crashes the launcher.
            // v0.2.106: the poll stands down while the RL reranker is a
            // bundled module (its weights ship in its image); see
            // `module_service::spawn_daily_weights_poll`.
            //
            // Step 24 Phase 2 (commit b) relocates the resume + poller
            // implementations into `vct-hub::module_supervisor`; the
            // launcher kicks the hub instead of running the supervisor
            // logic directly. See `commands::module_service` for the proxy
            // shape.
            let rl_resume_handle = app.handle().clone();
            tauri::async_runtime::spawn(async move {
                use tauri::Manager;
                let db = rl_resume_handle.state::<crate::db::Db>();
                // v0.2.111: an installed bundled module's manifest follows
                // the checkout at the same version (a manifest fix shipped
                // without a module version bump reaches existing installs),
                // BEFORE anything below starts a module from it.
                crate::commands::bundled_modules::refresh_installed_bundled_manifests();
                // v0.2.49 Stream A: ALWAYS run the global auto-migration
                // before the resume sweep. Idempotent — re-running after
                // a successful migration is a no-op. Resolves manifests
                // through `find_installed_manifest` so only modules with
                // a post-install extract see the migration; modules
                // without an extracted manifest stay untouched.
                crate::commands::module_service::auto_migrate_per_project_to_global(
                    &db,
                    |module_id: &str| {
                        crate::commands::modules::find_installed_manifest(&db, module_id)
                            .ok()
                            .map(|(m, _path)| m)
                    },
                )
                .await;
                crate::commands::module_service::resume_containers_on_startup(&db).await;
            });
            // Daily weights-update poll. license_reader closure returns
            // None when the user is free-tier (no key in keychain) —
            // the poller's inner loop short-circuits early in that
            // case. Step 24 commit b wired this to the real licensing
            // primitives (was `|| None` stub in commit a). The closure
            // is invoked once per daily sweep (24h cadence), so the
            // keychain read + MAC-hash compute is amortised to ~zero.
            crate::commands::module_service::spawn_daily_weights_poll(
                app.handle().clone(),
                || {
                    // L1.M (v0.2.40): canonical per-module username (was the
                    // legacy `VIBECODED_LICENSE_KEY`). Uses `keychain_username_for`
                    // helper as the single source of truth for the username
                    // shape — automatically picks up future changes.
                    let username =
                        vct_launcher_core::db::license_keys::keychain_username_for(
                            vct_launcher_core::db::license_keys::ORCHESTRATOR_MODULE_ID,
                        );
                    // v0.2.82 (WP-4a / C7): Background context — this is a 24h
                    // timer poll, never a user click, so it must NOT pop an OS
                    // unlock dialog. It also must NOT conflate a locked/errored
                    // keychain with "free tier": the pre-fix `_ => return None`
                    // mapped BOTH `Err(_)` and `Ok(None)` to free-tier, silently
                    // degrading a licensed install for that poll cycle. Now a
                    // locked/errored read is logged distinctly and skips the
                    // poll (honest "couldn't check" — NOT "unlicensed").
                    let key = match crate::secrets::get_with_context(
                        crate::secrets::SecretScope::Global,
                        "licensing",
                        &username,
                        crate::secrets::CallContext::Background,
                    ) {
                        Ok(Some(k)) if !k.trim().is_empty() => k,
                        // Genuine free tier: no key present.
                        Ok(Some(_)) | Ok(None) => return None,
                        // Locked / errored keychain: skip this poll cycle
                        // WITHOUT downgrading to free-tier classification.
                        Err(e) => {
                            tracing::warn!(
                                "[vct-launcher] weights poll skipped: keychain \
                                 {} (not a free-tier signal — the license may \
                                 still be valid; unlock the keychain to re-check)",
                                match e {
                                    crate::secrets::KeychainError::Locked => "locked".to_string(),
                                    crate::secrets::KeychainError::Other(d) => format!("error: {d}"),
                                }
                            );
                            return None;
                        }
                    };
                    let hash = crate::commands::module_service::machine_id_hash_for_poll();
                    Some((key, hash))
                },
            );

            // v0.2.42 D1: daily deprecation-state poll. Fetches the L0
            // module catalog every 24h (30s boot delay) and applies the
            // catalog's `deprecated` + deprecation message fields for every
            // installed (project × module) pair via `module_update_poll`.
            // Writes last-poll timestamps to app_state. Soft-fail throughout.
            crate::commands::module_deprecation::spawn_deprecation_poll(
                app.handle().clone(),
            );

            // V52-F (v0.2.52): daily auto-poll for module updates.
            // Fetches the L0 catalog (15-min TTL cache → effectively one
            // HTTPS GET per 24h) and emits `vct-module-updates-available`
            // with the per-(project, module) summary whenever an
            // installed module's `module_version` is behind the catalog's
            // current version. User can opt out via app_state key
            // `module_update_auto_check_enabled` (default true). First
            // tick is a catch-up — emits immediately at boot if the last
            // check was >24h ago (or never). Soft-fail throughout: every
            // network/DB error is logged and the next tick retries.
            crate::commands::module_updates::spawn_module_update_check_loop(
                app.handle().clone(),
            );

            // v0.2.6 (Bug D3): background watcher that polls services
            // every 30s and auto-restarts on running→stopped transitions.
            // Logs to <install>/state/logs/services-watcher.jsonl. User
            // can disable via Preferences → Services (writes the
            // `launcher.services_watcher_enabled` app_state row to
            // `false`); default is ENABLED. Soft-fail throughout: never
            // takes the launcher down.
            //
            // v0.2.21 W2 cutover guard: when install.py is mid-cutover
            // (writing `<vct_root_dir>/v0.2.21-cutover.flag` BEFORE it
            // starts vct-hub), skip the embedded watcher startup so
            // the old in-launcher watcher doesn't race the about-to-
            // run new install for the same containers. install.py
            // deletes the sentinel after vct-hub responds to /health
            // (typically <5 s).
            //
            // Step 25 (Reviewer B HIGH-doc fix, 2026-05-20): IMPORTANT
            // CORRECTION to the prior version of this comment. v0.2.21
            // does NOT relocate the SERVICES supervisor to vct-hub —
            // only Stream B's MODULE supervisor moved (Step 24, see
            // vct-hub/src/module_supervisor.rs). The services-watcher
            // logic still lives in `crate::services::watcher` here in
            // the launcher; vct-hub/src/lifecycle_api.rs:1-30 says so
            // explicitly. Therefore:
            //
            //   * Steady-state (sentinel deleted within ~1 s of /health
            //     response): no issue. Launcher's watcher runs as before.
            //   * install.py /health timeout (10 s) leaves the sentinel
            //     in place: the launcher skips watcher startup AND no
            //     hub-side services supervisor runs (it's a 501 stub
            //     until v0.2.22+). Services WILL NOT AUTO-RESTART until
            //     the user intervenes (delete the sentinel manually, or
            //     re-run install.py which overwrites it idempotently
            //     and deletes after success).
            //   * To bound that failure mode, we auto-delete the
            //     sentinel below if it's older than 60 seconds AND
            //     vct-hub is reachable (probed via the hub_launcher
            //     discovery chain) — at that point we know install.py
            //     long finished and the cutover is in steady state, so
            //     the sentinel is stale.
            //
            // The 60 s threshold is a compromise: long enough for a
            // genuine cutover (even a slow install.py /health probe
            // budget is 10 s; doubling to 60 s gives headroom for slow
            // disks / slow Weaviate boot under contention), short
            // enough that a user who manually killed install.py mid-
            // run doesn't lose services-watcher for hours.
            let sentinel_path = paths::vct_root_dir().join("v0.2.21-cutover.flag");
            let mut cutover_sentinel_present = sentinel_path.is_file();
            if cutover_sentinel_present {
                // Stale-sentinel auto-delete: if the sentinel is older
                // than 60 s AND vct-hub already running, install.py
                // either timed out or was killed mid-cutover. Delete
                // the sentinel and unset the flag so the watcher takes
                // over instead of leaving services unsupervised.
                let stale = std::fs::metadata(&sentinel_path)
                    .ok()
                    .and_then(|m| m.modified().ok())
                    .and_then(|m| m.elapsed().ok())
                    .map(|d| d.as_secs() >= 60)
                    .unwrap_or(false);
                let hub_reachable = matches!(
                    hub_status::probe(),
                    hub_status::HubStatus::Running { .. }
                );
                if stale && hub_reachable {
                    tracing::warn!(
                        "[vct] v0.2.21 stale cutover sentinel (older than 60s + \
                         hub already running); auto-deleting and starting \
                         embedded services-watcher"
                    );
                    let _ = std::fs::remove_file(&sentinel_path);
                    cutover_sentinel_present = false;
                }
            }
            if cutover_sentinel_present {
                tracing::info!(
                    "[vct] v0.2.21 cutover sentinel detected at \
                     {}/v0.2.21-cutover.flag; skipping embedded \
                     services::watcher::spawn (vct-hub supervisor \
                     takes over).",
                    paths::vct_root_dir().display(),
                );
            } else {
                services::watcher::spawn(app.handle().clone());
            }

            // PR-42 (v0.2.12 / 2026-05-16): `.claude/settings.json`
            // watcher. When the user edits env in settings.json, this
            // debounces 500 ms then SIGHUPs every running orchestrator
            // MCP — they exit cleanly and Claude Code respawns them
            // with fresh env on the next request. Fixes Issue B from
            // the mcp-instability audit. POSIX-only (skipped on
            // Windows; the manual McpMaintenanceSection button stays
            // available as the cross-OS fallback).
            //
            // v0.2.102 (L6 / OD-6): the spawn carries the
            // install-boundary refresh gate resolved above — the watcher
            // arms only after that refresh completes (bounded,
            // env-tunable wait, WARNING + arm-anyway at the bound), so
            // the boundary refresh's own settings.json writes can never
            // SIGHUP the live MCPs.
            services::settings_json_watcher::spawn(
                app.handle().clone(),
                install_boundary_refresh_done,
            );

            // Resume background tasks left behind by a previous launcher
            // process (crash, force-quit, OOM). Two-phase, soft-fail —
            // see `codegraph::resume_pending_builds` and
            // `kg_sync::resume_pending_syncs` for the contract:
            //   1. status='running' rows → marked failed with a clear
            //      "launcher crashed mid-run; click Retry to re-run"
            //      message. The GUI banner renders the failed state
            //      with a Retry button, so the user sees the broken
            //      lifecycle (silent re-spawn would mask the crash).
            //   2. status='pending' rows → re-spawned via the same
            //      mechanism as `create_project_v2`.
            //
            // Runs INSIDE setup() (not a spawned task) because:
            //   - both functions return after enqueuing tokio::spawn —
            //     no long-lived work blocks setup.
            //   - we want the sweep to land before the GUI mounts, so
            //     the user never sees a stale 'running' banner.
            //   - if a project's create_project_v2 was mid-flight when
            //     the launcher crashed, that row was 'pending' (the
            //     RUNNING transition is the first thing
            //     `run_build_task` / `run_sync_task` does after
            //     spawn) — so phase 2 above is what actually picks it up.
            let resume_handle = app.handle();

            // Defect B (v0.2.68) — F6 boot-resume ORDERING. The async
            // project-setup sweep MUST run FIRST + its incomplete-setup set
            // GATES the three downstream sweeps. Rationale: the code-graph /
            // kg-sync / kg-summary resume sweeps each assume the bundle is
            // already on disk (they resolve `.claude/scripts/*` wrappers the
            // bundle drops). If a launcher crash interrupted a project mid-
            // setup (bundle not yet landed), a downstream sweep that re-spawns
            // against it would hit the 2026-05-06 spawn-before-bundle race.
            // So: (1) build the set of projects whose `project_setups` row is
            // not terminal, (2) resume those setups (which re-run bundle +
            // post-bundle and re-queue the downstream tasks in the correct
            // order), (3) run the three downstream sweeps with that set as a
            // SKIP list — they leave the incomplete projects to the resumed
            // setup. Implemented as a gate (audit option b), not a 4th peer
            // sweep.
            let incomplete_setups: std::collections::HashSet<String> = {
                use tauri::Manager as _;
                resume_handle
                    .state::<crate::db::Db>()
                    .list_incomplete_project_setups()
                    .unwrap_or_default()
                    .into_iter()
                    .collect()
            };
            let (setup_swept, setup_resumed) =
                commands::project_setup::resume_pending_setups(resume_handle);

            let (cg_swept, cg_resumed) =
                commands::codegraph::resume_pending_builds(resume_handle, &incomplete_setups);
            // Detached code-graph walks (install resync, owed work) report on
            // rows the hub writes: follow them into the activity registry.
            commands::codegraph_detached_watch::spawn(resume_handle.clone());
            let (kg_swept, kg_resumed) =
                commands::kg_sync::resume_pending_syncs(resume_handle, &incomplete_setups);
            // KG summary backfill (v0.2.3 / 2026-05-12) — extends the
            // resume sweep to a third task type. Same two-phase contract:
            //   (1) running rows → marked failed with "launcher crashed
            //       mid-run; click Retry to re-run".
            //   (2) pending rows → re-spawned via spawn_initial_summary.
            // See commands::kg_summary::resume_pending_summaries.
            let (sum_swept, sum_resumed) =
                commands::kg_summary::resume_pending_summaries(resume_handle, &incomplete_setups);
            if setup_swept + setup_resumed + cg_swept + cg_resumed
                + kg_swept + kg_resumed + sum_swept + sum_resumed > 0
            {
                tracing::info!(
                    "[vct] resume-sweep: project-setup (running→failed: {}, pending respawned: {}); \
                     code-graph (running→failed: {}, pending respawned: {}); \
                     kg-sync (running→failed: {}, pending respawned: {}); \
                     kg-summary (running→failed: {}, pending respawned: {})",
                    setup_swept, setup_resumed, cg_swept, cg_resumed,
                    kg_swept, kg_resumed, sum_swept, sum_resumed
                );
            }

            // v0.2.89 (BUG 4 §5.3) — evidence-gated repair for installs
            // half-renamed by the pre-.89 rename machinery: a codegraph
            // binding moved onto a phantom prefix (v0.2.75 C-10) and/or
            // kg_collection_access rows rewritten to phantom name-derived
            // collections (v0.2.49). Spawned async (one Weaviate /v1/schema
            // probe; must not block window paint), fully soft-fail, and a
            // strict no-op when the schema probe fails — probe failure is
            // never treated as evidence of absence. Idempotent across boots:
            // once repaired, the "prefix classes absent" gate no longer
            // passes. See `binding_reconcile` module docs.
            {
                let repair_handle = app.handle().clone();
                tauri::async_runtime::spawn(async move {
                    use tauri::Manager;
                    let Some(db) = repair_handle.try_state::<db::Db>() else {
                        return;
                    };
                    // v0.2.97: the launcher.db `service_endpoints` row —
                    // this read only `WEAVIATE_URL`, so on a machine with an
                    // adopted or moved Weaviate the boot sweep judged the
                    // wrong instance's schema.
                    let weaviate_url =
                        vct_launcher_core::services::service_endpoints::machine_weaviate_url(
                            db.inner(),
                        );
                    let report =
                        crate::binding_reconcile::reconcile_half_renamed_bindings_at_boot(
                            db.inner(),
                            &weaviate_url,
                        )
                        .await;
                    if report.bindings_repaired > 0
                        || report.phantom_deferrals > 0
                        || report.access_rows_restored > 0
                    {
                        tracing::info!(
                            "[vct] binding-reconcile (boot): bindings repaired: {}, \
                             phantom deferrals: {}, access rows restored: {}",
                            report.bindings_repaired,
                            report.phantom_deferrals,
                            report.access_rows_restored
                        );
                    }
                });
            }

            // v0.2.91 WP-F2 — resolve the launcher-global window prefs and
            // prime the process cache the window-event handler reads.
            //
            // Cost: at most three indexed `app_state` point reads on the
            // already-open SQLite handle (plus, exactly once per install, the
            // legacy per-project adoption query). Nothing here spawns, waits
            // on a socket, or probes the filesystem — the `[vct] setup
            // complete` marker below stays reachable and last.
            {
                use tauri::Manager;
                let prefs = match app.try_state::<db::Db>() {
                    Some(db) => quit_dialog::load_tray_window_prefs(db.inner()),
                    None => {
                        // No Db state (should not happen — it is managed
                        // above). Defaults already sit in the cache.
                        tracing::warn!(
                            "[vct] tray prefs: Db state unavailable at setup — \
                             using shipped defaults",
                        );
                        quit_dialog::cached_tray_window_prefs()
                    }
                };
                // "Start launcher minimized to tray": hide the window before
                // it is ever shown. Dead since the pref shipped; wired here.
                if prefs.start_minimized {
                    if let Some(w) = app.get_webview_window("main") {
                        let _ = w.hide();
                        tracing::info!(
                            "[vct] tray prefs: started hidden (tray_start_minimized=true) — \
                             click the tray icon and choose Open Launcher to open the window",
                        );
                    }
                }
            }

            // Unconditional boot milestone. Every step above (populate,
            // config, reconcilers, the resume sweeps) logs only when it has
            // work to do, so before this line existed a boot that DIED
            // mid-setup was indistinguishable in the journal from one that
            // sailed through (the v0.2.89 launcher panicked in the resume
            // sweep and the log just... stopped). scripts/launcher-boot-smoke.sh
            // waits for this exact string as its pass criterion.
            // The boot-smoke marker stays a DIRECT eprintln, byte-identical
            // and last. scripts/launcher-boot-smoke.sh greps stderr for the
            // exact string, and tests/test_v0291_binary_delivery_chain.py
            // asserts the literal macro call below is present and that
            // nothing but `Ok(())` follows it. Routing it through tracing
            // would let a `logging.level` of warn/error silence the gate the
            // release pipeline depends on.
            //
            // Do NOT repeat the marker text in a comment anywhere in this
            // file: the test locates it with a plain `index()` on the
            // literal, so a second copy in prose shadows the real one.
            // [vct-print-contract]
            eprintln!("[vct] setup complete");

            Ok(())
        })
        // Window-button semantics (v0.2.91 WP-F2, user decisions #2/#3).
        //
        // Two events are interpreted; the DECISION is the pure
        // `quit_dialog::window_event_action` (unit-tested matrix), this
        // closure only acts on it:
        //
        //   - CloseRequested (X / Cmd+W): with `tray_close_to_tray` ON
        //     (shipped default) the window hides to the tray — matching the
        //     label the Preferences page has shown since the pref shipped.
        //     With it OFF the 3-button quit dialog appears, as before.
        //   - Resized: Tauri 2 has NO `WindowEvent::Minimized`, so a minimize
        //     is observed as a Resized whose window reports `is_minimized()`.
        //     With `tray_minimize_to_tray` ON (default OFF) it hides to the
        //     tray; `unminimize()` runs right after `hide()` so the next
        //     restore is not minimized.
        //
        // Programmatic quits latch FORCE_QUIT (`quit_dialog::force_quit`)
        // and are never converted into a hide — that is what keeps the tray
        // menu's Quit a real quit.
        .on_window_event(|window, event| {
            use tauri::Manager;
            let kind = match event {
                tauri::WindowEvent::CloseRequested { .. } => {
                    Some(quit_dialog::WindowEventKind::CloseRequested)
                }
                tauri::WindowEvent::Resized(_) => Some(quit_dialog::WindowEventKind::Resized),
                _ => None,
            };
            // The activity panel has its own, much smaller rules (hide on
            // losing focus, never destroyed) and none of the main window's.
            if window.label() == activity_panel::PANEL_LABEL {
                activity_panel::on_window_event(window, event);
                return;
            }
            let Some(kind) = kind else { return };
            let is_main = window.label() == "main";
            // Only the minimize path needs the (cheap, but not free) probe.
            let is_minimized = is_main
                && kind == quit_dialog::WindowEventKind::Resized
                && window.is_minimized().unwrap_or(false);

            match quit_dialog::window_event_action(
                kind,
                is_main,
                is_minimized,
                quit_dialog::should_skip_dialog(),
                quit_dialog::cached_tray_window_prefs(),
            ) {
                quit_dialog::WindowAction::Hide => {
                    if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                        api.prevent_close();
                    }
                    let _ = window.hide();
                    if is_minimized {
                        // Hide first, THEN unminimize: the window is off-screen
                        // already, so the user sees no restore flash, and the
                        // next `show()` (tray click / "Open Launcher" /
                        // single-instance focus) lands a normal window.
                        let _ = window.unminimize();
                    }
                    quit_dialog::notify_hidden_to_tray_once(&window.app_handle().clone());
                }
                quit_dialog::WindowAction::ConfirmQuit => {
                    if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                        api.prevent_close();
                    }
                    let app = window.app_handle().clone();
                    quit_dialog::confirm_and_quit(&app);
                }
                quit_dialog::WindowAction::Nothing => {}
            }
        })
        .invoke_handler(tauri::generate_handler![
            // App-state key-value table — backs the Bug 14 fix that moved
            // `vct.onboarding_complete` and similar flags out of the
            // WebView's localStorage into launcher.db so VCT_STATE_DIR
            // isolation works. See db/app_state.rs + commands/app_state_cmd.rs.
            // Activity registry: the snapshot the tray panel and in-page
            // progress read, and the panel's two buttons.
            activity_panel::activity_snapshot,
            activity_panel::activity_open_launcher,
            activity_panel::activity_panel_hide,
            activity_panel::activity_panel_ready,
            activity_panel::activity_open_item,
            commands::app_state_cmd::app_state_get,
            commands::app_state_cmd::app_state_set,
            commands::app_state_cmd::app_state_get_bool,
            commands::app_state_cmd::app_state_set_bool,
            // v0.2.91 WP-F2 — launcher-global window behaviour (X → tray,
            // minimize → tray, start hidden). Dedicated command pair rather
            // than the generic app_state one so the write ALSO refreshes the
            // process cache the window-event handler reads, and so an unknown
            // key is rejected instead of silently creating another dead
            // toggle.
            quit_dialog::get_tray_window_prefs,
            quit_dialog::set_tray_window_pref,
            // Machine-global Artifact-tool switch. Deliberately NOT an
            // app_state key: the consumer is Claude Code itself, reading
            // `~/.claude/settings.json`, so that file is the source of truth
            // and the getter re-reads it rather than reporting a launcher row.
            commands::artifact_tool::get_artifact_tool_state,
            commands::artifact_tool::set_artifact_tool_enabled,
            // Container-services lifecycle (Podman/Docker compose).
            // App-launch suite (launch_app/kill_app/get_app_status/etc.) was
            // archived 2026-04-28: zero FE consumers (Svelte) and zero Hub
            // consumers. The extracted source lives in the orchestrator's
            // private launch-assets archive (launcher-archived-rust/
            // lifecycle_app_process.rs) for future re-introduction.
            commands::lifecycle::services_status,
            commands::lifecycle::services_start_all,
            commands::lifecycle::services_stop_all,
            commands::lifecycle::services_restart_all,
            // PR-15 G2 (v0.2.11): zombie container recovery — Tauri
            // command driven by the "Recover" button next to a service
            // marked `zombie: true` in `services_status`.
            commands::lifecycle::recover_zombie,
            commands::lifecycle::service_start,
            commands::lifecycle::service_stop,
            commands::lifecycle::service_restart,
            // v0.2.97 (service endpoints SSOT): the rows (read) and the
            // Python verbs that change them (candidates / adopt /
            // use-vco-copy / hand-to-vco). The services.toml adoption
            // commands and the container picker are retired.
            commands::lifecycle::services_endpoint_candidates,
            commands::lifecycle::services_endpoint_action,
            // Container-runtime install (no-runtime modal). Linux uses
            // pkexec to elevate apt/dnf/pacman; macOS/Windows just open
            // the canonical install page in the user's default browser.
            commands::runtime_install::runtime_install_podman_linux,
            commands::runtime_install::runtime_open_install_url,
            commands::runtime_install::runtime_recheck,
            // v0.2.35 Agent M (2026-05-26): GUI-level preflight that
            // gates `install_module_for_project` on a usable container
            // runtime being present right now. Distinct from the
            // boot-time `runtime_recheck` path (which only fires inside
            // the NoContainerRuntimeDialog modal triggered by the auto-
            // start event); this one runs on EVERY install click so the
            // gate is transactional, not boot-snapshot.
            commands::install_preflight::check_container_runtime_available,
            // Projects v1 (legacy JSON-backed) was deleted 2026-04-28 — frontend
            // is 100% Svelte and uses projects_v2 exclusively. The file
            // commands/projects.rs and types CreateProjectRequest/
            // UpdateProjectRequest are gone from this tree; recover from git
            // history if v1 ever resurfaces.
            // Projects — v2 DB-backed
            commands::projects_v2::list_projects_v2,
            commands::projects_v2::get_project_v2,
            commands::projects_v2::get_project_by_slug,
            commands::projects_v2::create_project_v2,
            commands::project_scan::scan_projects_under_root,
            commands::projects_v2::update_project_v2,
            // Piece 4 (v0.2.60): regenerate-or-defer modal command pair +
            // the INERT §7 hard-cut driver. probe_stale_derived_collections
            // is read-only (migrate-schema --check); apply_stale_derived_choice
            // performs the user's explicit modal click (regenerate via the
            // guarded recreate, or defer via the deferral write);
            // perform_hard_cut is INERT (refuses unless below the inert
            // version floor, which never trips in v0.2.60).
            commands::projects_v2::probe_stale_derived_collections,
            commands::projects_v2::apply_stale_derived_choice,
            commands::projects_v2::perform_hard_cut,
            commands::projects_v2::rename_project_v2,
            commands::projects_v2::rename_collections_v2,
            commands::projects_v2::set_shared_kg_write_disabled,
            commands::projects_v2::get_shared_kg_write_disabled_cmd,
            // v0.2.46 Decision B — symmetric READ gate. Mirrors
            // set_shared_kg_write_disabled in shape; defaults off.
            commands::projects_v2::set_shared_kg_read_disabled,
            commands::projects_v2::get_shared_kg_read_disabled_cmd,
            // Deprecated alias — delegates to set_shared_kg_write_disabled,
            // logs a deprecation warning. Slated for removal ~2026-08.
            // P1-D (2026-05-08): re-run env writers for a project so the
            // current state of the launcher's access matrix lands in the
            // 3 surfaces. Auto-invoked by access-matrix setters; FE may
            // also call directly after bulk edits.
            commands::projects_v2::refresh_project_env,
            // v0.2.101 (owner ruling 2026-10-05, Q4): the confirm-gated
            // Preferences "Re-render env for all projects" action, wrapping
            // the same core the boot hook uses.
            commands::projects_v2::refresh_all_projects_env,
            // v0.2.37 (Agent V37-E): bulk refresh for the install/update
            // boundary — re-renders `.claude/env` + `.claude/settings.json`
            // for every project so the canonical orchestrator-root
            // resolver's newly-warm DB cache propagates everywhere.
            commands::projects_v2::switch_project_host_v2,
            // v0.2.92 WP-17 (W3) — change a registered project's folder.
            // `preview_` is read-only and MUST be called first: the modal
            // shows the conflict list before the user confirms, because the
            // one thing a move cannot do is ask afterwards.
            commands::projects_v2::preview_project_path_change,
            commands::projects_v2::change_project_path_v2,
            // Live (running/flipped) moves for the interrupted-move banner.
            // `running` = interrupted before the flip, project untouched;
            // `flipped` = moved, reconciliation owed. Two different sentences.
            commands::projects_v2::list_live_project_moves_v2,
            commands::projects_v2::delete_project_v2,
            commands::projects_v2::count_project_rl_events,
            commands::projects_v2::launch_project_in_editor,
            // v0.2.49 Phase 6 S-4 — read-only accessor for the boot
            // folder sanity check's cached verdict. The probe itself
            // runs once per launcher boot (lib.rs setup async spawn);
            // this command surfaces the per-row flag + folder_path to
            // the GUI so ProjectCard.svelte can render a non-blocking
            // warning banner without an extra round-trip.
            commands::project_folder_health::read_project_folder_missing_flags,
            // Orchestrator-root view (v0.2.11, 2026-05-15) — exposes the
            // auto-registered `host=orchestrator_root` project row to
            // the UI so Settings / Dashboard can render a card for the
            // clone itself. Falls back to a synthetic view when the row
            // is absent (standalone binary, no clone findable on disk).
            commands::orchestrator_root::get_orchestrator_root_view,
            // Concurrency invalidation (P7) — change_log polling
            commands::changes_cmd::poll_changes,
            commands::changes_cmd::current_change_seq,
            // Modules — catalog + install + lifecycle
            commands::modules::list_module_catalog,
            // v0.2.33 Agent A (L0): force-refresh the paid-module catalog
            // from the public Supabase edge function. Bypasses the 15min
            // app_state cache used by `list_module_catalog`. Bound to the
            // Modules-tab `↻` refresh button. Cache-poisoning protection
            // (parse failures don't overwrite a previously-good cached
            // value) is implemented inside `module_catalog_client`.
            commands::module_catalog_client::refresh_module_catalog,
            // v0.2.33 Agent B (L0a, review §10.c): one-shot dismissal of
            // the dev-affordance hint. The catalog response includes
            // `dev_affordance_hint` exactly when (paid-modules/ exists)
            // AND (VCT_LAUNCHER_DEV_CATALOG_PASSTHROUGH unset) AND
            // (not dismissed). The renderer surfaces this as a toast;
            // clicking "Got it" calls this command.
            commands::modules::dismiss_dev_affordance_hint,
            // v0.2.33 Agent E (L9): append manifest-parse errors to
            // `<install>/state/logs/launcher_errors.jsonl` (or
            // `~/.vct/launcher_errors.jsonl` when no install root is
            // resolvable). The renderer calls this once per catalog
            // load whenever `parse_errors[]` is non-empty.
            commands::modules::log_manifest_parse_errors,
            commands::modules::install_module_for_project,
            // v0.2.31 #20-Fix-3: in-place update path (parallel to install).
            // Reads manifest.upgrade UpgradeBlock — runs pre_upgrade, re-fetches
            // the artifact, runs post_upgrade, optionally runs migration_script.
            commands::modules::update_module_for_project,
            commands::modules::uninstall_module_v2,
            commands::modules::list_installed_modules,
            commands::modules::module_status_v2,
            commands::modules::set_module_enabled_v2,
            commands::modules::module_start_v2,
            commands::modules::module_stop_v2,
            // V52-F (v0.2.52): per-module update GUI surface.
            //   * `check_module_updates_available(project_id)` — summary list.
            //   * `update_module_to_latest(project_id, module_id)` —
            //     idempotent wrapper over `update_module_for_project`
            //     (no-op when already at catalog version; UPDATE_DEFERRED
            //     entry on partial failure).
            //   * `get_module_update_auto_check_enabled` /
            //     `set_module_update_auto_check_enabled` — opt-out toggle
            //     (default true; reads/writes app_state KV).
            commands::module_updates::check_module_updates_available,
            commands::module_updates::update_module_to_latest,
            commands::module_updates::get_module_update_auto_check_enabled,
            commands::module_updates::set_module_update_auto_check_enabled,
            // v0.2.21 Stream B (2026-05-19): per-project RL container
            // lifecycle (Phase 1E) + weights-update polling (Phase 3C)
            // + fine-tune-after-download (Phase 4A) + dashboard widget
            // (Phase 4B scaffolding). Wired commands:
            // v0.2.102 (W5-B OD-11): the RL-specific `restart_rl_container`
            // is retired — subsumed by the generic per-module Restart below
            // (same restart_container_with pipeline, any installed module).
            commands::module_service::restart_module_container,
            // NEW-3 (2026-05-28): generic start for service/container modules
            // whose container_name is NULL (auto-start was skipped).
            commands::module_service::start_module_container,
            commands::module_service::apply_weights_update,
            commands::module_service::get_rl_dashboard_state,
            // v0.2.32 (L7, Agent B): per-project text-embedding-source
            // resolver. Backs the ModuleConfigTab renderer's substitution
            // of `{{embedding_source_from_project_kg_binding}}` at dispatch
            // time. Reads `ACTIVE_EMBEDDING` from `.claude/env`, falls
            // back to `DEFAULT_EMBEDDING_SOURCE`.
            commands::module_service::get_project_embedding_source,
            // v0.2.44 V44-G4: orchestrator-update auto-retry toggle for
            // stuck paid-module installs (per RL-chat ask 2026-06-01).
            commands::module_service::get_auto_retry_failed_installs_setting,
            commands::module_service::set_auto_retry_failed_installs_setting,
            // v0.2.31 Agent J: module_weights_state Tauri commands removed
            // alongside migration 020. The dashboard's live reads now go
            // through `module_db_client::module_db_read_row` against the
            // container-owned `rl_weights_state` (shipped by vct-rl-
            // reranker v0.2.6 via its module-shipped migration).
            commands::module_db_client::module_db_read_row,
            // v0.2.32 #D: explicit "download default RL weights" command
            // + L6 runtime-value resolver for MultiSelectFilter.
            // Manifest buttons dispatch the first via `tauri_command`
            // action kind; the renderer calls the second when applying
            // `filter: {kind: "match", equals_runtime: "..."}` to a
            // multi_select's options list.
            commands::module_default_weights::module_download_default_weights,
            // v0.2.75 RL-11: bucket-populated capability probe — the config
            // tab hides any manifest button dispatching
            // `module_download_default_weights` until this returns true
            // (the default-weights bucket is PARKED-empty; the button is a
            // dead click for every tier until the bucket exists).
            commands::module_default_weights::module_default_weights_available,
            commands::module_default_weights::module_get_runtime_value,
            // v0.2.42 RT-4: reset the per-project bind-mount slot back to
            // the globally-downloaded default weights. Derives (source, version)
            // from module_settings written by the last successful download.
            // TODO (W6): bind "Reset to global defaults" button in module tile.
            commands::module_default_weights::module_reset_weights_to_global,
            // Stream 2 (2026-05-19): module-contributed GUI tabs +
            // generic per-control state. `get_module_nav_items` feeds the
            // Sidebar's module nav group; the get/set setting pair is the
            // schema renderer's default backing store.
            commands::module_gui::get_module_nav_items,
            commands::module_gui::get_module_setting,
            commands::module_gui::set_module_setting,
            commands::module_gui::list_module_settings,
            commands::module_gui::module_setting_live_values,
            // Stream 2 follow-up (v0.2.20, 2026-05-19): orchestrator-core
            // config-tab actions. Backs the controls declared in the
            // repo-root `vct-module.json::gui.config_tab` block.
            commands::bundle_staleness::bundle_staleness_census,
            commands::orchestrator_core::kg_rebuild_current_project,
            commands::orchestrator_core::kg_check_duplicates,
            commands::orchestrator_core::code_graph_reanalyze_current,
            commands::orchestrator_core::code_graph_prune_stale,
            commands::orchestrator_core::orchestrator_open_logs,
            // v0.2.24.1 (A0bis): "Clone integrity" tab — root-clone-only
            // affordances. Re-detect orchestrator root + Validate clone
            // manifest are the 2 features that don't naturally live in
            // per-project tabs or global preferences.
            commands::orchestrator_core::redetect_orchestrator_root,
            commands::orchestrator_core::validate_clone_manifest,
            // RL Reranker per-project settings (Stream 2 / 2026-05-19).
            // Backs the schema-rendered controls declared in
            // claude_mcp_servers/rl_reranker/vct-module.json's
            // gui.config_tab. The four reset/retrain stubs that
            // previously lived here (rl_reset_to_global,
            // rl_reset_and_specialize, retrain_global_online,
            // retrain_global_offline) were removed in v0.2.26 —
            // the RL manifest migrates to ActionDescriptor::Http
            // entries dispatched via module_dispatch_action below.
            commands::rl_settings::set_rl_use_global,
            commands::rl_settings::set_rl_online_training_disabled,
            commands::rl_settings::set_rl_global_training_source_flag,
            // v0.2.40 H2: getter counterparts to the three setters above.
            // Back the `RlRerankerDashboardWidget` rewire — the widget
            // surfaces the persisted flags as a compact status panel in
            // the RL module's config tab.
            commands::rl_settings::get_rl_use_global,
            commands::rl_settings::get_rl_online_training_disabled,
            commands::rl_settings::get_rl_global_training_source_flag,
            commands::rl_settings::list_rl_global_training_source_projects,
            // v0.2.71: per-project dual-embedding-write + dual-RL-log flags
            // (T-B-flags) — launcher.db-as-truth, projected to .claude/env.
            commands::rl_settings::set_dual_embedding_write_all_slots,
            commands::rl_settings::get_dual_embedding_write_all_slots,
            commands::rl_settings::set_dual_rl_log_enabled,
            commands::rl_settings::get_dual_rl_log_enabled,
            // v0.2.88 (DEFECT 5): third dual-write flag (arctic secondary slot),
            // now on the same DB→projection→env channel as its two siblings.
            commands::rl_settings::set_dual_embedding_arctic_secondary,
            commands::rl_settings::get_dual_embedding_arctic_secondary,
            // v0.2.91 WP-L (decision #22): the same three flags, now with a
            // HOST-WIDE default tier. The six commands above return/take a
            // bare bool, which cannot say whether a value is this project's
            // choice or an inherited default — these do. Both surfaces
            // resolve through `Db::resolve_dual_flags`, so they cannot drift.
            commands::dual_flags::get_dual_flags_state,
            commands::dual_flags::set_dual_flag_for_project,
            commands::dual_flags::get_dual_flags_global_defaults,
            commands::dual_flags::set_dual_flag_global_default,
            // v0.2.102 W5-A (M3): what a project declared its own (Identity tab).
            commands::infra_declarations::get_project_infra_declarations,
            commands::infra_declarations::set_project_infra_declarations,
            // v0.2.91 WP-L (decision #21): the machine-global diagnostic log
            // level. Consumed by `crate::logging::apply_stored_level` (this
            // process, live) and projected to every project as VCO_LOG_LEVEL.
            commands::logging_prefs::get_logging_level,
            commands::logging_prefs::set_logging_level,
            commands::local_models_lifetime_prefs::get_ollama_idle_unload,
            commands::local_models_lifetime_prefs::set_ollama_idle_unload,
            commands::local_models_lifetime_prefs::ollama_models_status,
            commands::local_models_lifetime_prefs::ollama_unload_model,
            commands::local_models_lifetime_prefs::list_local_models,
            // v0.2.111: the Keep loaded list (Preferences → Local model
            // unloading) — the models the hub never unloads for being idle.
            commands::local_models_lifetime_prefs::get_local_models_keep_loaded,
            commands::local_models_lifetime_prefs::set_local_models_keep_loaded,
            // v0.2.71: GUI-only per-project worktree-repo mode (T-WT) — the
            // subagent-git modal's create-local/adopt/opt-out choice.
            commands::worktree_repo_mode::set_worktree_repo_mode,
            // v0.2.103 (plan item 17): `get_worktree_repo_mode` retired —
            // superseded by `plan_project_git_repo`, which also decides the
            // add/update-time automatic local repo.
            commands::worktree_repo_mode::detect_project_git_repo,
            commands::worktree_repo_mode::plan_project_git_repo,
            commands::worktree_repo_mode::create_local_project_repo,
            // v0.2.91 (#30): the modal's "Connect an existing repo" arm —
            // remote-URL attach (init+remote+fetch only, never merged over),
            // local-folder attach (record-only), nested-repo candidates,
            // and the "scaffold-only folder" copy probe.
            commands::worktree_repo_mode::attach_existing_repo_remote,
            commands::worktree_repo_mode::attach_existing_repo_local,
            commands::worktree_repo_mode::list_nested_repo_candidates,
            commands::worktree_repo_mode::detect_scaffold_only_root,
            // v0.2.26 (2026-05-22): generic declarative HTTP-action
            // dispatcher. Single Tauri command that executes any
            // `ActionDescriptor::Http` descriptor declared in a
            // manifest's `gui.config_tab` — no per-module Rust code
            // required. See `commands/module_dispatch.rs` for the
            // wire contract + trust surface notes.
            commands::module_dispatch::module_dispatch_action,
            // v0.2.91 decision #24: the allow-query the renderer's LEGACY
            // dispatch path (`ActionRef::Legacy(string)` — a manifest-
            // supplied COMMAND NAME) consults before invoking. Same
            // whitelist the declarative path enforces in-process, one
            // home, no mirrored frontend list.
            commands::module_dispatch::module_manifest_command_allowed,
            // v0.2.31: module-deprecation warning surface. Three layers
            // (GUI badge, env-var injection, audit table). The poller
            // for `runtime.update_endpoint` itself is deferred to v0.2.32 —
            // only the manual apply / seen / mark-seen Tauri entries are
            // wired here. See `commands/module_deprecation.rs`.
            commands::module_deprecation::has_module_deprecation_been_seen,
            commands::module_deprecation::mark_module_deprecation_seen,
            // v0.2.31: module-shipped DB migrations. Manual-repair
            // surface (re-apply on the dashboard's "Repair module DB"
            // button) + per-(module, project) access-token issue for
            // hub bearer auth. The install-time apply runs from
            // installer_engine's run_install / run_upgrade — these
            // commands are for the GUI / dashboard manual paths.
            commands::module_db::apply_module_db_migrations,
            // v0.2.101 (Q4): the module tile's "Re-apply DB migrations"
            // repair action reads which modules' last apply reported
            // errors from here (recorded by installer_engine, cleared by
            // a clean apply).
            commands::module_db::list_module_db_migration_failures,
            // Retrieval tuning (v0.2.22 Item #13 — 2026-05-20).
            // Global thresholds for score-driven retrieval verbosity
            // (KG tier cutoffs) + codegraph injection floor. Backed by
            // <vct_root_dir>/retrieval-tuning.toml. The hub's config_api
            // reads the same file so headless / script clients see the
            // values the GUI shows.
            commands::retrieval_tuning::retrieval_tuning_get,
            commands::retrieval_tuning::retrieval_tuning_set,
            commands::retrieval_tuning::retrieval_tuning_reset,
            // Per-project orchestrator state (agents/skills/hooks/permissions/secrets/KG/codegraph)
            commands::project_state_cmd::list_project_agents,
            commands::project_state_cmd::list_project_skills,
            commands::project_state_cmd::list_project_permissions,
            commands::project_state_cmd::list_project_secret_refs,
            commands::project_state_cmd::get_project_state_snapshot,
            commands::project_state_cmd::rescan_project_from_filesystem,
            commands::project_state_cmd::register_project_agent,
            commands::project_state_cmd::set_project_agent_enabled,
            commands::project_state_cmd::unregister_project_agent,
            commands::project_state_cmd::register_project_skill,
            commands::project_state_cmd::set_project_skill_enabled,
            commands::project_state_cmd::unregister_project_skill,
            // Hooks: the mutations edit `.claude/settings.json` (the file
            // Claude Code actually reads) through the single Python writer,
            // NOT the `project_hooks` mirror — v0.2.91 decision #27.
            commands::project_hooks_settings::list_project_hooks_effective,
            commands::project_hooks_settings::register_project_hook,
            commands::project_hooks_settings::set_project_hook_enabled,
            commands::project_hooks_settings::unregister_project_hook,
            // v0.2.92 WP-11 — the version-keyed chat-model context table
            // (migration 043). Every mutation re-exports
            // `<vct_root>/model-gateway/chat_model_context.json` and returns
            // the export outcome with its own result, so an edit that did
            // not reach the model gateway is visible in the pane instead of
            // only in a log line.
            commands::chat_model_context::chat_model_context_list,
            commands::chat_model_context::chat_model_context_status,
            // v0.2.102 (OD-3): the pane's per-row edited-vs-shipped badge.
            commands::chat_model_context::chat_model_context_edited_diff,
            commands::chat_model_context::chat_model_context_upsert,
            commands::chat_model_context::chat_model_context_delete,
            commands::chat_model_context::chat_model_context_reseed,
            commands::chat_model_context::chat_model_context_export,
            // v0.2.92 WP-12 — the model gateway's GUI surface. `..._status`
            // is polled by the Services page; the two `vscode_*` actions
            // shell to `python -m vco_lib.vscode_settings` rather than
            // editing the user's settings.json from Rust.
            commands::model_gateway::model_gateway_status,
            commands::model_gateway::model_gateway_start,
            commands::model_gateway::model_gateway_stop,
            commands::model_gateway::model_gateway_set_boot,
            commands::model_gateway::model_gateway_check,
            commands::model_gateway::model_gateway_vscode_targets,
            commands::model_gateway::model_gateway_vscode_inspect,
            commands::model_gateway::model_gateway_point_panel,
            commands::model_gateway::model_gateway_reset_native,
            commands::model_gateway::model_gateway_clear_default_model,
            commands::model_gateway::model_gateway_mode_get,
            commands::model_gateway::model_gateway_mode_set,
            commands::model_gateway::model_gateway_agents_gate,
            commands::model_gateway::model_gateway_routing_guidance,
            // v0.2.105: the machine-wide per-provider switch (Home →
            // Model providers). Python owns the row; these two only
            // transport it and fire the guidance refresh after a write.
            commands::model_providers::model_providers_status,
            commands::model_providers::model_providers_set,
            commands::gateway_freshness::model_gateway_freshness,
            commands::gateway_freshness::model_gateway_restart_stale,
            commands::codegraph_parsers::codegraph_parser_offers,
            commands::codegraph_parsers::codegraph_parsers_decline,
            commands::codegraph_parsers::codegraph_parsers_install,
            commands::codegraph_ignore_file::codegraph_ignore_file_status,
            commands::gateway_usage::model_gateway_usage_windows,
            commands::gateway_accounts::gateway_accounts_list,
            commands::gateway_accounts::gateway_accounts_add,
            commands::gateway_accounts::gateway_accounts_remove,
            commands::gateway_accounts::gateway_accounts_set_default,
            commands::gateway_accounts::project_gateway_account_set,
            commands::gateway_accounts::project_gateway_account_status,
            commands::gateway_vendor_keys::gateway_vendor_keys_show,
            commands::gateway_vendor_keys::gateway_vendor_keys_set,
            commands::gateway_vendor_keys::gateway_vendor_keys_clear,
            commands::project_state_cmd::add_project_permission,
            commands::project_state_cmd::delete_project_permission,
            // 0.2.x backlog #5: per-project MCP toggle UI.
            commands::project_state_cmd::list_project_mcp_permissions,
            commands::project_state_cmd::set_project_mcp_permission,
            commands::project_state_cmd::set_project_secret_ref,
            commands::project_state_cmd::delete_project_secret_ref,
            commands::project_state_cmd::set_project_kg_binding,
            commands::project_state_cmd::delete_project_kg_binding,
            commands::project_state_cmd::set_project_codegraph_binding,
            // v0.2.101 (Q4 retirement): delete_project_codegraph_binding
            // removed — never had a frontend caller; the KgCodegraphTab
            // `enabled` checkbox already stops use of the binding.
            // Per-project MCP servers (migration 010 — Custom MCP tab feed).
            commands::project_state_cmd::list_project_mcp_servers,
            commands::project_state_cmd::set_project_mcp_server_enabled,
            commands::project_state_cmd::unregister_project_mcp_server,
            // v0.2.101 catalogue plan §3.6: opt-in agent/skill packs.
            // Listed + toggled from the project page's Packs tab; the
            // toggle runs the ordinary bundle engine (--pack /
            // --remove-pack) behind the per-folder single-flight turn.
            commands::packs_cmd::list_project_packs,
            commands::packs_cmd::set_project_pack_enabled,
            // v0.2.102 (owner ruling 2026-10-07): the diagrams integrations
            // were dropped entirely. Every diagram command formerly
            // registered here (registry/snapshots/access grants, starter
            // file, read/write/resolve path helpers, the watcher
            // subscription, the two editor-open commands) is deleted with
            // `commands/diagrams_cmd.rs` + `diagram_watcher.rs` +
            // `diagrams_local_server.rs`, the Diagrams tab and the
            // vendored editors. The launcher DB tables (migration 022/023)
            // stay — user data is never dropped. The GENERIC
            // `project_modules` machinery moved to `module_enabled.rs`:
            commands::module_enabled::set_project_module_enabled,
            commands::module_enabled::clear_project_module,
            // v0.2.49 Stream B: per-project enable toggle for global-
            // scope modules. Bare-bool surface, kept because it is
            // shipped IPC — but it cannot express PROVENANCE and has no
            // clear, so GUI code uses the v0.2.91 pair below instead.
            // See `module_enabled.rs`.
            commands::module_enabled::module_set_enabled_for_project,
            commands::module_enabled::module_is_enabled_for_project,
            // v0.2.91 decision #23 (F-3 / F-4): the tri-state per-project
            // control. `module_set_enabled_for_project_v2` takes
            // `Option<bool>` — None CLEARS the row (the way back to
            // inheriting) — and `module_enable_state` reports which tier
            // answered, so the control can say "off — host-wide default"
            // rather than rendering an inherited value as a local choice.
            // `module_clear_global_enabled` is the same way back at the
            // host-wide tier. Same shape as WP-L's dual-flag commands.
            commands::module_enabled::module_enable_state,
            commands::module_health::module_health_snapshot,
            commands::module_enabled::module_set_enabled_for_project_v2,
            commands::module_enabled::module_clear_global_enabled,
            // v0.2.52 V52-AD: host-wide (global) enable toggle that
            // shares the `module_settings` table with the per-project
            // toggle above. NULL `project_id` row == host default.
            // Reader cascade: per-project → global → fail-open true.
            // Settings → Modules tab in the renderer binds to these.
            commands::module_enabled::module_set_global_enabled,
            commands::module_enabled::module_is_global_enabled,
            commands::module_enabled::module_effective_enabled,
            commands::module_enabled::rl_events_count,
            commands::module_enabled::rl_auto_enable_available,
            commands::module_enabled::rl_auto_enable_dismiss,
            // v0.2.100 W5R-02: the RL scoring lock every RL scoring control renders.
            commands::module_enabled::rl_scoring_lock,
            commands::module_enabled::rl_scoring_default,
            // v0.2.102 (owner decision 2026-10-08): `is_project_module_active`
            // was REMOVED from here — after the Diagrams tab went it had zero
            // callers (the invoke census recorded it as an open finding). The
            // generic `project_modules` WRITES (`set_project_module_enabled`,
            // `clear_project_module`) stay registered (see above).
            // PR-6 (v0.2.11): per-project .claude/env key reader+writer
            // (backs the HooksTab VCO_LEAN_CTX_DEFAULT toggle).
            commands::claude_env::get_claude_env_value,
            commands::claude_env::set_claude_env_value,
            commands::kg_reviewer_model::get_kg_reviewer_model,
            commands::kg_reviewer_model::set_kg_reviewer_model,
            // v0.2.110: keychain-lock banner — probe + OS unlock button.
            commands::keychain_unlock::keychain_lock_status,
            commands::keychain_unlock::keychain_unlock,
            // Secrets + settings
            commands::secrets_cmd::set_secret_v2,
            commands::secrets_cmd::clear_secret_v2,
            commands::secrets_cmd::reactivate_secret_v2,
            commands::secrets_cmd::remove_secret_v2,
            commands::secrets_cmd::get_secret_status_v2,
            commands::secrets_cmd::get_secret_preview,
            // 0.2.1 grants & per-requester pause API
            commands::secrets_cmd::grant_secret,
            commands::secrets_cmd::revoke_secret_grant_cmd,
            commands::secrets_cmd::list_grants_for_project,
            commands::secrets_cmd::pause_secret_for_project,
            commands::secrets_cmd::resume_secret_for_project,
            commands::secrets_cmd::is_secret_paused_for_requester,
            // v0.2.46 V47-C followup (landed with V47-G-final): stub Tauri
            // wrapper for the per-project SecretsTab's "Migrate from .env"
            // button. Returns an "unavailable" error today; full Rust
            // wrapper queued for v0.2.47.
            commands::secrets_cmd::migrate_env_secrets_from_dotenv,
            // GAP-2 (2026-07-14): per-project bulk "disable shared secrets"
            // opt-out toggle (mirror of the shared-KG read gate).
            commands::secrets_cmd::get_shared_secrets_read_disabled_cmd,
            commands::secrets_cmd::list_slot_exclusive_secret_names,
            commands::secrets_cmd::set_shared_secrets_read_disabled,
            // 0.2.x backlog #3: shared-tab key-collision shadow badge.
            commands::secrets_cmd::list_user_secret_keys_v2,
            // Bug H (v0.2.8 / Phase 5): register secrets by KEY only.
            // The launcher reads the value from the source itself; no
            // value ever crosses the IPC boundary. See
            // commands/secrets_import.rs for the value-handling rules.
            commands::secrets_import::list_importable_secret_keys,
            commands::secrets_import::register_secret_from_source,
            // 0.2.x backlog #4: Update-all sequential iteration.
            commands::projects_v2::update_all_projects,
            // Licensing
            commands::licensing::license_get_tier,
            commands::licensing::license_refresh,
            commands::licensing::license_activate,
            commands::licensing::license_deactivate,
            // v0.2.36: machine-id hash for the admin-rebind UX. Pure
            // read-only command; same value `license_refresh` sends
            // to `/validate-tier`.
            commands::licensing::get_machine_id_hash,
            // v0.2.36: orchestrate the admin-token machine rebind from
            // Rust so the license key never crosses the IPC boundary.
            commands::licensing::license_rebind_admin_token,
            // v0.2.32 §D1: per-module license rows for the dialog.
            commands::licensing::get_module_licenses,
            commands::licensing::module_license_refresh,
            commands::licensing::module_license_deactivate,
            // v0.2.40 L1: multi-key licensing model — per-paid-module
            // license keys. Each paid module owns its own row keyed by
            // module_id; the reserved '__orchestrator__' slot covers the
            // legacy single-key root tier. The legacy
            // license_activate/license_deactivate path stays in place
            // for the orchestrator-tier ActivationModal; new per-module
            // UX flows through the License Manager modal go through
            // these commands.
            commands::licensing::list_license_keys,
            commands::licensing::set_module_license_key,
            commands::licensing::clear_module_license_key,
            commands::licensing::validate_module_license,
            commands::licensing::list_module_license_validations,
            // KG dashboard
            commands::kg::kg_list_collections,
            commands::kg::codegraph_list_projects,
            commands::kg::refresh_collection_counts,
            // (kg_set_collection_access — the singular per-row setter — is
            //  not registered: the GUI uses kg_set_collection_access_mode
            //  exclusively, which is the higher-level mode-based API that
            //  internally calls db.kg_set_access. The Rust function stays
            //  in commands/kg.rs as the underlying primitive; dropped from
            //  the Tauri invoke surface 2026-05-09 to reduce attack surface.)
            commands::kg::kg_load_graph,
            commands::kg::kg_search,
            commands::kg::kg_get_node,
            commands::kg::kg_promote_to_shared,
            // Codegraph access matrix — per-project access control. UI for
            // matrix list/summary/bulk-set ships in v1.x; grant/check are
            // helper APIs used by the bulk path and reserved for future
            // single-row UX. KEEP: deliberately post-v1 surface.
            commands::codegraph::codegraph_list_access,
            commands::codegraph::codegraph_grant_access,
            // v0.2.72 (P1/P5): codegraph retrieval floors (machine-global) +
            // per-project .claude-index toggle. Registered by the integrator.
            commands::codegraph_settings::get_codegraph_floors,
            commands::codegraph_settings::set_codegraph_floors,
            commands::codegraph_settings::get_project_codegraph_index_dot_claude,
            commands::codegraph_settings::set_project_codegraph_index_dot_claude,
            // Coordination tab
            commands::coordination::coordination_available,
            commands::coordination::coordination_get_config,
            commands::coordination::coordination_set_config,
            commands::coordination::coordination_test_connection,
            commands::coordination::coordination_apply_schema,
            commands::coordination::coordination_team_status,
            // MCP registration: register_module_mcp / deregister_module_mcp
            // were archived 2026-04-28. The actual write path goes through
            // `mcp_registration::register_mcp` / `deregister_mcp` invoked
            // server-side by dashboard.rs and installer.rs — the Tauri
            // command wrappers had zero FE/Hub consumers. The extracted
            // source lives in the orchestrator's private launch-assets
            // archive (launcher-archived-rust/mcp_reg.rs).
            // Telemetry consent + dashboard
            commands::telemetry_cmd::telemetry_status,
            commands::telemetry_cmd::telemetry_set_consent,
            commands::telemetry_cmd::telemetry_set_master,
            commands::telemetry_cmd::telemetry_recent_events,
            commands::telemetry_cmd::telemetry_clear_queue,
            commands::telemetry_cmd::telemetry_clear_rl_local_cache,
            // Orchestrator installer (existing, unchanged)
            commands::installer::detect_system,
            commands::installer::detect_existing_services,
            commands::installer::get_default_install_path,
            commands::installer::check_install_status,
            // GPU/CDI drift check (Linux+NVIDIA only). Runs once at app
            // startup from +layout.svelte. Returns a tagged enum:
            // Ok | Drift{...} | NotApplicable{reason}. Never errors.
            commands::gpu::check_cdi_drift,
            commands::installer::get_installed_version,
            commands::installer::check_for_updates,
            commands::installer::install_orchestrator,
            commands::installer::detect_existing_install_root,
            // Bug A (v0.2.5): path-agnostic install discovery. FE's
            // `checkStatus()` calls this BEFORE falling back to
            // `get_default_install_path`. See commands::installer for
            // the two-strategy contract.
            commands::installer::get_known_install_path,
            // Bug B (v0.2.5): re-detect hardware + apply reconfig
            // (Preferences → Hardware). See commands::installer for the
            // HardwareSnapshot / HardwareDetectionDiff / ReconfigReport
            // wire types.
            commands::installer::redetect_hardware,
            commands::installer::apply_hardware_reconfig,
            // Install health gate. Runs once at app startup from
            // `+layout.svelte` to detect the .exe-only install scenario
            // (user downloads launcher binary from a Release, skips
            // first-install.{bat,sh,command}). Returns `all_ok: true` for
            // dev builds running outside any install root.
            commands::installer::check_install_health,
            // v0.2.53 M-P1-6: spawn an OS-appropriate terminal at the
            // install_root with `python install.py` pre-loaded so the
            // InstallHealthGate can offer a one-click "Run installer
            // now" button instead of a copy/paste instruction.
            commands::installer::launch_installer_terminal,
            // Durable install log reader. Backs the OnboardingWizard's
            // skip-if-installed path + the project Settings "Install log"
            // panel (v0.2.102). Pull-only: the FE invokes on demand.
            commands::installer::read_install_log,
            // v0.2.102 (W5-B C7): wired to the OnboardingWizard's
            // install-confirm panel — the FE runs this read-only check
            // when the modal opens, renders the SafetyReport (volumes,
            // collections, services classification) and blocks Install on
            // a refusal. `install_orchestrator` remains the authority: it
            // runs `diff_install` itself and refuses with
            // `InstallConflictError`.
            commands::installer::preflight_install_safety_check,
            commands::storage_ux::get_volumes_config,
            commands::storage_ux::set_volumes_config_for_install,
            commands::storage_ux::set_volumes_config_dry_run,
            commands::storage_ux::migrate_volumes,
            // PR-10A storage UX — volumes.rs merged into storage_ux.rs (v0.2.101 Q4b);
            // install-time picker. Owns Settings -> Storage. STRICT
            // allowlist enforced in storage_ux::is_recognized_legacy_volume.
            commands::storage_ux::get_storage_config,
            commands::storage_ux::set_storage_config,
            commands::storage_ux::migrate_to_named_volume,
            commands::storage_ux::migrate_to_bind_path,
            // v0.2.34 (Agent I): read-only resolver for the launcher's
            // state-root directory. Backs the Preferences → Storage
            // discoverability surface (renders the resolved path +
            // tooltip explaining VCT_STATE_DIR override).
            commands::storage_ux::get_resolved_vct_root_dir,
            // v0.2.23 (B4 / D19): when an update hits a diverged clone the
            // frontend offers Merge / Rebase / Cancel — since v0.2.100 those
            // are kinds of `run_orchestrator_update`; abort stays its own
            // command (it touches no install, only the stalled git state).
            commands::installer::abort_orchestrator_merge_or_rebase,
            // v0.2.93 (field incident 2026-09-07): reopen the conflict modal
            // on a STALLED merge/rebase after a launcher restart. Pairs with
            // `UpdateStatus::merge_in_progress`; read-only.
            commands::installer::get_pending_conflict_payload,
            // v0.2.52 V52-B: one-click conflict resolution from the
            // OrchestratorUpdateConflictModal. "Keep local" runs
            // `git checkout --ours` on every conflicted file then
            // commits + continues through `run_orchestrator_update`'s
            // `Resume` kind (v0.2.100), handing over its claim.
            // "Accept upstream" is the symmetric `--theirs` variant.
            // Orientation flips between merge and rebase — the helper
            // `resolve_checkout_flag` in installer.rs handles that.
            commands::installer::keep_local_and_continue_update,
            commands::installer::accept_upstream_and_continue_update,
            // v0.2.88 (F2-followup / FIELD DEFECT): "Resolve & retry" for the
            // enriched orchestrator_untracked_collision modal. Deletes
            // byte-identical colliding untracked files, backs up + deletes
            // divergent ones (to .claude/state/update-collision-backups-<ts>/),
            // then re-runs the update (`PullFf`, claim handed over). Refuses
            // tracked / out-of-root paths; per-file soft-fail.
            commands::installer::resolve_untracked_collision_and_retry,
            // v0.2.88 (DEFECT 2 / FIELD DEFECT): "keep updated / keep local"
            // resolver for the orchestrator_autostash_pop_conflict modal. The
            // merge succeeded but the --autostash pop of local WIP conflicted;
            // this resolves each file (checkout --ours/--theirs, backing up the
            // updated version first for keep-local), drops the stash, then
            // finishes through the `Resume` kind (install.py etc.).
            commands::installer::resolve_autostash_pop_and_retry,
            commands::installer::get_local_repo_source,
            commands::installer::inspect_orchestrator_at,
            commands::installer::inspect_project_leftovers,
            commands::installer::detect_third_party_project_signals,
            // GitHub PAT lifecycle. `register_github_pat` is wired in the
            // OnboardingWizard (Bug 22) for first-run capture, AND in the
            // /preferences "GitHub access token" section for ongoing
            // status / replace / clear (added 2026-05-09 alongside the
            // non-destructive secrets fix).
            commands::installer::has_github_pat,
            commands::installer::get_github_pat_preview,
            commands::installer::register_github_pat,
            commands::installer::clear_github_pat,
            // OpenAI key lifecycle (v0.2.18, Commit 3). Symmetric to the
            // github_pat trio above: register / validate / recheck. Wired
            // into OnboardingWizard's OpenAI step (Commit 6) AND the
            // /preferences "OpenAI API key" section (Commit 7). The
            // startup background task in setup() below runs the recovery
            // state machine at every launcher boot.
            commands::openai_cmd::register_openai_api_key,
            commands::openai_cmd::validate_openai_api_key,
            commands::openai_cmd::recheck_openai_validity,
            // Preferences-row helpers (v0.2.18, Commit 7). Mirror the
            // github_pat trio in `commands::installer`: presence check +
            // masked preview + idempotent clear. The Preferences page
            // uses these to pre-fill the OpenAI key row with a masked
            // placeholder so the user can re-check or clear without
            // re-typing.
            commands::openai_cmd::has_openai_api_key,
            commands::openai_cmd::get_openai_api_key_preview,
            commands::openai_cmd::clear_openai_api_key,
            // Embedding catalog (v0.2.18, Commit 8). Shells out to
            // `python -m vco_lib.embedding_service discover` to enumerate
            // reachable models, then surfaces those + the project's
            // current slot bindings to the Svelte side so KG/Codegraph +
            // Preferences dropdowns can replace the legacy free-text
            // model input. Cached in-process for ~30s so rapid catalog
            // re-renders during a route change don't queue subprocess
            // spawns. See commands/embedding_catalog.rs.
            commands::embedding_catalog::get_embedding_catalog,
            commands::embedding_catalog::set_default_embedding_models,
            commands::embedding_catalog::get_default_embedding_models,
            commands::embedding_catalog::get_code_embed_model_status,
            commands::embedding_catalog::get_kg_embed_model_status,
            commands::embedding_catalog::validate_model_against_catalog,
            commands::model_guidance::get_model_guidance_status,
            // KG dashboard — extended (v1.1)
            commands::kg::kg_set_collection_access_mode,
            commands::kg::kg_set_node_access,
            commands::kg::kg_set_node_access_bulk,
            commands::kg::kg_ensure_node_access_schema,
            // Codegraph — graph viz (v1.1)
            // Codegraph — Gap 2: initial build status + manual rebuild
            commands::codegraph::get_code_graph_build_status,
            commands::codegraph::rebuild_code_graph,
            // Codegraph — v0.2.18 Plan C: Re-analyze command. Spawns
            // analyze_code_graph.py with --prune-stale + --json-progress
            // and streams per-file events on `vct-reanalysis-progress`
            // for the Svelte CodeGraphReanalysisModal. Always passes
            // --prune-stale (authoritative refresh); --language is
            // optional and scopes the re-walk to one language.
            commands::codegraph_reanalyze::reanalyze_code_graph,
            // v0.2.47 — project-extra codegraph paths. Read-only
            // filesystem roots that contribute entities to the project's
            // codegraph collection (e.g. a sibling clone the user wants
            // indexed alongside their own code without it becoming a
            // launcher project). Plan:
            // .claude/context/plans/v0.2.47-project-extra-codegraph-paths-2026-06-05.md.
            commands::project_codegraph_extras::list_project_codegraph_extra_paths,
            commands::project_codegraph_extras::add_project_codegraph_extra_path,
            commands::project_codegraph_extras::remove_project_codegraph_extra_path,
            commands::project_codegraph_extras::set_project_codegraph_extra_path_enabled,
            commands::project_codegraph_extras::sync_project_codegraph_extra_path,
            commands::project_codegraph_extras::reindex_project_codegraph_after_extras_change,
            // KG auto-sync (2026-05-12): initial knowledge/ + docs/ sync
            // status + manual retry. Mirrors the codegraph Gap-2 pattern —
            // spawned from `create_project_v2` after bundle install so
            // pre-existing markdown nodes land in Weaviate without the
            // user having to manually run `.claude/scripts/kg-sync --all`.
            commands::kg_sync::get_kg_sync_status,
            commands::kg_sync::retry_kg_sync,
            // KG summary auto-backfill (v0.2.3 / 2026-05-12): initial
            // generate-kg-summary.py pass over knowledge/**/*.md. Mirrors
            // the kg-sync pattern — spawned from `create_project_v2`
            // alongside kg-sync so pre-existing markdown nodes get their
            // .node_formats.json sidecar entry without the user having to
            // edit each node in a Claude session for the PostToolUse hook
            // to backfill it lazily.
            commands::kg_summary::get_kg_summary_status,
            commands::kg_summary::get_summary_model_info,
            commands::local_summary_model::get_local_summary_model_status,
            commands::local_summary_model::remove_local_summary_model,
            commands::local_summary_model::download_local_summary_model,
            // v0.2.107 (A-003): Preferences → Services owed-work queue line.
            commands::owed_work::get_owed_work_status,
            commands::kg_summary::retry_kg_summary,
            // v0.2.96 WP-7b: the GUI "Recheck summary backend now" action
            // (Preferences → KG Summaries) — shells to
            // `python -m vco_lib.summary_health summary-recheck` for the
            // selected project (orchestrator root when none) and returns
            // the CLI's pending/regenerated counts for the toast.
            commands::kg_summary::recheck_summary_backend,
            // Defect B (v0.2.68): async project-setup status read (banner
            // mount / reload) + retry (banner Retry button). The heavy
            // create phase (bootstrap + bundle + post-bundle) now runs
            // detached; these surface its lifecycle to the global
            // OperationProgressBanner. See commands/project_setup.rs.
            commands::project_setup::get_project_setup_status,
            commands::project_setup::retry_project_setup,
            // PR-8 (v0.2.11 / 2026-05-15): per-project Identity tab +
            // legacy-collection cleanup. Surfaces `name`,
            // `KG_COLLECTION`, `CODE_GRAPH_PROJECT` editing and detects
            // pre-0.2.11 `ClaudeOrchestrator_*` Weaviate collections so
            // users hit by the PR-7 hardcoded-name bug can re-analyze
            // affected projects and (optionally, explicitly) clean up
            // the stale classes. See commands/project_identity.rs.
            commands::project_identity::get_project_identity,
            commands::project_identity::update_project_identity,
            commands::project_identity::redetect_project_identity,
            commands::project_identity::list_legacy_codegraph_collections,
            commands::project_identity::cleanup_legacy_codegraph_collections,
            commands::project_identity::cleanup_orphan_codegraph_collections,
            commands::project_identity::get_legacy_codegraph_notice_dismissed,
            commands::project_identity::set_legacy_codegraph_notice_dismissed,
            // W3 / v0.2.16 (2026-05-18): wizard UX hardening (plan 0.3 + 0.9).
            // The status batched-read feeds the wizard's poll loop so it
            // shows real per-project progress instead of being stuck at
            // "Started for N/N project(s)". The force-recheck command
            // backs the Preferences "Re-check for legacy collections"
            // button.
            commands::project_identity::get_code_graph_build_status_for_projects,
            commands::project_identity::force_recheck_legacy_codegraph,
            // PR-26 / Group E (v0.2.12 / 2026-05-16): shared KG canonical-name
            // picker — surfaces orchestrator-shaped classes on Weaviate so the
            // IdentityTab can let users pick which class is canonical.
            commands::project_identity::list_orchestrator_kg_collections,
            commands::project_identity::set_shared_kg_collection_name,
            // v0.2.105: "primary KG is the shared collection" banner + repair.
            commands::project_identity::get_kg_primary_shared_status,
            // PR-37 (v0.2.12 / 2026-05-16): GUI-surfaced maintenance ops.
            // Backs `McpMaintenanceSection.svelte` (MCP page) and
            // `ServicesSchemaSection.svelte` (Services page) — closes the
            // GUI coverage gap left by PR-23, PR-24 and PR-33 which were
            // CLI-only.
            commands::maintenance::mcp_registration_status,
            commands::maintenance::rerun_mcp_registration,
            commands::maintenance::schema_migration_status,
            commands::maintenance::issue_schema_migration_consent_token,
            commands::maintenance::run_schema_migrations,
            commands::maintenance::stale_mcp_entries,
            commands::maintenance::rewrite_stale_mcp_entries,
            // PR-42 (v0.2.12 / 2026-05-16): SIGHUP-driven MCP env reload.
            // Fixes Issue B from the mcp-instability audit — editing
            // `.claude/settings.json env` mid-chat now triggers a clean
            // MCP exit so Claude Code respawns with fresh env on the next
            // request. The launcher's settings.json watcher fires this
            // automatically; the GUI button in McpMaintenanceSection
            // gives users a manual override.
            commands::maintenance::reload_mcps_sighup,
            // v0.2.91 WP-I (decision #6): the deferral-ledger panel. TWO read
            // commands, one per SCOPE — a per-project ledger and the
            // orchestrator root's are separate surfaces on purpose, and the
            // dismissal takes its scope explicitly so it can never act on the
            // wrong folder. See `commands/deferral_ledger.rs`.
            deferral_ledger::deferral_ledger_for_project,
            deferral_ledger::deferral_ledger_for_root,
            deferral_ledger::dismiss_deferral_entry,
            // Hub proxy (v1.1)
            commands::hub_proxy::hub_info,
            commands::hub_proxy::hub_list_apps,
            commands::hub_proxy::hub_poll_messages,
            commands::hub_proxy::hub_data_catalog,
            // Hub boot autostart toggle (Preferences → Startup). Wraps
            // `vct-hub --{register,unregister,}-boot`.
            commands::hub_proxy::get_hub_boot_autostart,
            commands::hub_proxy::set_hub_boot_autostart,
            // v0.2.95 (R2): the launcher's OWN startup switch, next to it in
            // the same Preferences section. Different mechanism entirely —
            // the hub toggle writes an OS boot registration, this one writes
            // an app_state row the SessionStart hook reads — so they are two
            // commands, not one generalised "startup" command that would
            // have to branch internally on which service it means.
            commands::session_autostart::get_launcher_session_autostart,
            commands::session_autostart::set_launcher_session_autostart,
            // v0.2.103 (review R19 F4): the GUI switch for the container-engine
            // auto-start (read by the Python home + the core Rust pre-check).
            commands::engine_autostart_pref::get_container_engine_autostart,
            commands::engine_autostart_pref::set_container_engine_autostart,
            // v0.2.106: the GUI switch for the shared auto-restart toggle
            // (read on every tick by the services watcher AND the hub's
            // infra watchdog).
            commands::services_watcher_pref::get_services_watcher_enabled,
            commands::services_watcher_pref::set_services_watcher_enabled,
            // v0.2.111 (PN-6): the network-exposure switch (`network.bind_host`,
            // read by install into VCT_BIND_HOST) and the Services page's read of
            // the cached local-models GPU verdict.
            commands::network_bind_host::get_network_bind_host,
            commands::network_bind_host::set_network_bind_host,
            commands::local_models_gpu_verdict::get_local_models_gpu_verdict,
            // Dashboard: tier, features, MCP management
            commands::dashboard::get_orchestrator_config,
            commands::dashboard::update_orchestrator_setting,
            commands::dashboard::get_mcp_servers,
            commands::dashboard::toggle_mcp_server,
            commands::dashboard::update_mcp_setting,
            commands::dashboard::add_custom_mcp_server,
            commands::dashboard::remove_mcp_server,
            // Audit log read API
            commands::audit::list_audit_events,
            // Launcher self-update (git-pull based, daily check)
            commands::self_update::check_for_launcher_update,
            // v0.2.100 (AD-1): THE orchestrator update — every kind
            // (PullFf, Merge, Rebase, Resume, ApplyOnly, ResetHard), one
            // pipeline. The per-surface commands it replaced (update_
            // orchestrator, merge_/rebase_/resume_*, apply_pending_install,
            // apply_launcher_update, force_resync_launcher, update_
            // orchestrator_at) were removed in WP-03b once the invoke census
            // (`update-invoke-census.test.ts`) showed no caller.
            commands::update_run::run_orchestrator_update,
            // v0.2.92 WP-13: the ONLY path-less `git checkout <branch>` in
            // the launcher. Before it existed there was no in-GUI way out of
            // a detached HEAD at all — every other checkout in this codebase
            // is path-scoped and cannot move HEAD — so a GUI-first user in
            // that state had to reach for a terminal. Three guards
            // (detached / clean tree / commit is an upstream ancestor); see
            // the command's doc comment.
            commands::self_update::reattach_orchestrator_branch,
            commands::self_update::get_user_owned_paths,
            commands::self_update::get_cached_update_status,
            commands::self_update::set_auto_check_enabled,
            commands::self_update::get_auto_check_enabled,
            // v0.2.35 (Agent K): running-version display + post-update
            // binary-lag warning. After "Update orchestrator" pulls the
            // source tag for v0.X.Y but the matching `chore(binary):`
            // commit hasn't landed yet from CI, the restarted launcher
            // is the PREVIOUS release's binary. Surfaces a dismissible
            // banner so the user knows to click Update again in
            // 5-10 minutes. See `running_version_lags_tag` in
            // self_update.rs for the comparison rules.
            commands::self_update::get_launcher_running_version,
            commands::self_update::get_latest_source_release_tag,
            commands::self_update::check_running_version_lags_tag,
            // v0.2.15 (Agent D): launcher self-restart after binary swap.
            // Invoked by the green "Restart now" banner the FE renders for
            // `launcher_restart_required` deferral entries emitted by
            // install.py's _refresh_dist_binary_after_rebuild.
            commands::restart::restart_launcher,
            commands::restart::get_launcher_restart_status,
            // v0.2.52 V52-AH (Windows binary-lock bug): Windows binary lock fix via
            // stage1 updater handoff. `prepare_windows_update_handoff` writes
            // ~/.vct/update.lock.json + spawns vct-updater.exe DETACHED so
            // the binary swap happens AFTER the running launcher exits (the
            // mandatory-locked .exe gets unlocked once the parent PID is gone).
            // `get_update_recovery_report` is the FE-side pull for the
            // boot-time recovery probe (also fired as a Tauri event on setup).
            commands::update_handoff::prepare_windows_update_handoff,
            commands::update_handoff::get_update_recovery_report,
        ])
        // v0.3.0 (WP-K): build then run with a RunEvent handler so launcher
        // exit gracefully closes the persistent keychain Secret-Service
        // connection (Linux). `.run(context)` alone gives no exit hook; the
        // callback form does. On `RunEvent::Exit` we drain the connection —
        // one clean client disconnect at a controlled moment instead of an
        // abrupt process-teardown mid-op (mitigates the gnome-keyring
        // disconnect-mid-dispatch fragility). BOUNDED: the drain uses a
        // `try_lock` with a ≤900ms deadline (v0.2.110: long enough for a
        // normally finishing in-flight op to complete first), so if the
        // keychain worker is still mid-op past it (e.g. parked on a user
        // unlock prompt) the drain is SKIPPED and the process teardown closes
        // the socket — exit is never stalled on a prompt. No-op on Windows /
        // macOS.
        .build(hidden_start_context())
        .expect("error while building tauri application")
        .run(|_app_handle, event| {
            if let tauri::RunEvent::Exit = event {
                vct_launcher_core::secrets::shutdown_keychain_connection();
                // v0.2.91 WP-A / WI-1 tail: if the at-rest reconcile staged a
                // fresh binary this session, hand the swap to `vct-updater`
                // NOW — the user is quitting, so the mandatory Windows lock on
                // our own .exe is about to be released. The lock is written
                // with `relaunch: None`: quitting means quitting (standing
                // no-auto-restart ruling). No-op when nothing was armed, on
                // POSIX, or when a real update handoff already owns the lock.
                crate::services::binary_freshness::perform_armed_swap_on_exit();
            }
        });
}

// v0.2.21 Step 5: `pid_is_alive` moved to `vct-launcher-core::process`
// so the detached vct-hub binary can reuse it for its own lockfile
// state machine. Re-exported here so launcher call sites (the binary-
// sibling sweep at line ~1300, plus the test module below) continue
// to resolve via the same `pid_is_alive` symbol.
pub(crate) use vct_launcher_core::process::pid_is_alive;

/// v0.2.17 (plan 0.0): sweep stale `<binary>.old-<pid>` and
/// `<binary>.pending-<pid>` siblings from the launcher dist
/// directory. These are left behind by the pre-pull-rename path in
/// the update pipeline (Windows) or a failed-revert path on any
/// OS. The PID suffix is parsed; files with malformed names,
/// unparseable PIDs, or alive PIDs are skipped. Per dead-PID file the
/// pure `binary_freshness::decide_stale_sibling` decides:
///
/// * UPDATER-02 (v0.2.107): a `.old-<pid>` whose canonical binary is
///   MISSING is the only copy of that binary (an update died between the
///   pre-pull rename and the refill) — it is renamed BACK to the canonical
///   name, never deleted. When several backups of one binary qualify, the
///   newest (by mtime) is restored and the older ones are then deleted.
/// * every other dead-PID sibling is deleted.
///
/// Soft-fail throughout — sweep MUST NOT block launcher boot.
fn sweep_stale_binary_siblings(dist_dir: &std::path::Path) {
    use crate::services::binary_freshness::{decide_stale_sibling, StaleSiblingAction};

    let entries = match std::fs::read_dir(dist_dir) {
        Ok(e) => e,
        Err(_) => return, // dist_dir missing or unreadable — skip silently
    };

    // (path, is_old_backup, pid, mtime)
    let mut candidates: Vec<(std::path::PathBuf, bool, u32, Option<std::time::SystemTime>)> =
        Vec::new();
    for entry in entries.flatten() {
        let path = entry.path();
        let fname = match path.file_name().and_then(|s| s.to_str()) {
            Some(s) => s,
            None => continue,
        };
        // Match `*.old-<digits>` or `*.pending-<digits>`. The split is
        // on the LAST dot before the suffix so files like
        // `vct-launcher.exe.old-1234` parse correctly.
        let (is_old, pid_str) = if let Some((_, p)) = fname.rsplit_once(".old-") {
            (true, p)
        } else if let Some((_, p)) = fname.rsplit_once(".pending-") {
            (false, p)
        } else {
            continue;
        };
        let pid: u32 = match pid_str.parse() {
            Ok(n) => n,
            Err(_) => continue, // not a PID-suffixed file, leave alone
        };
        let mtime = entry.metadata().ok().and_then(|m| m.modified().ok());
        candidates.push((path, is_old, pid, mtime));
    }
    // Newest first, so the restore picks the most recent backup of a binary.
    candidates.sort_by(|a, b| b.3.cmp(&a.3));

    for (path, is_old, pid, _) in candidates {
        let canonical = if is_old {
            crate::services::binary_freshness::canonical_path_for_backup(&path)
        } else {
            None
        };
        let canonical_exists = canonical
            .as_deref()
            .map(|c| std::fs::symlink_metadata(c).is_ok())
            .unwrap_or(true);
        match decide_stale_sibling(
            is_old && canonical.is_some(),
            pid_is_alive(pid),
            canonical_exists,
        ) {
            StaleSiblingAction::Keep => {}
            StaleSiblingAction::RestoreToCanonical => {
                // `canonical` is Some on this leg (is_old && canonical.is_some()).
                let Some(canonical) = canonical else { continue };
                match std::fs::rename(&path, &canonical) {
                    Ok(()) => tracing::info!(
                        "[vct] boot sweep: {} was missing; restored it from {} (an update \
                         ended before the binary was put back)",
                        canonical.display(),
                        path.display(),
                    ),
                    Err(e) => tracing::warn!(
                        "[vct] boot sweep: {} is missing and could not be restored from {}: {} \
                         (will retry next boot)",
                        canonical.display(),
                        path.display(),
                        e,
                    ),
                }
            }
            StaleSiblingAction::Delete => {
                if let Err(e) = std::fs::remove_file(&path) {
                    tracing::warn!(
                        "[vct] boot sweep: could not delete stale sibling {}: {} (will retry next boot)",
                        path.display(),
                        e,
                    );
                } else {
                    tracing::info!(
                        "[vct] boot sweep: removed stale {} (pid {} no longer alive)",
                        path.display(),
                        pid,
                    );
                }
            }
        }
    }
}

/// v0.2.37 (Agent V37-E, 2026-05-27): seed-file consumer for
/// `app_state['launcher.install_path']`. Companion to
/// `install.py::_seed_launcher_install_path`.
///
/// Behaviour:
///   1. If `app_state['launcher.install_path']` is already set AND
///      passes `check_install_status`, do nothing. The cache is warm;
///      the seed (if any) is stale.
///   2. If unset OR stale, look for
///      `<exe-parent-walk-up>/.vct/install_path_seed.txt`. The walk
///      uses the same algorithm as `walk_for_orchestrator_root` so
///      this hook works whether the launcher binary is inside the
///      clone or in a sibling `dist/` folder.
///   3. If the seed file exists and points at a directory that passes
///      `check_install_status`, write the value to app_state and
///      delete the seed file.
///
/// Returns `true` iff the install_path was just promoted from a seed
/// file into `app_state` (signals "fresh install/update boundary" to
/// the caller — the boot hook uses this to gate the per-project env
/// refresh). Returns `false` when the DB cache was already warm OR
/// when no seed was found OR when the seed was invalid.
///
/// Soft-fail throughout: any error MUST NOT block launcher boot. The
/// `resolve_orchestrator_root` walk-up resolver remains the fallback.
///
/// Idempotent: deleting the seed after consumption prevents a stale
/// seed from overriding a user's manual GUI choice on subsequent boots.
fn consume_install_path_seed_if_present(db: &db::Db) -> bool {
    use commands::installer::APP_STATE_KEY_INSTALL_PATH;

    // Step 1: is app_state already warm with a VALID install path?
    if let Ok(Some(cached)) = db.app_state_get(APP_STATE_KEY_INSTALL_PATH) {
        if !cached.is_empty() && commands::installer::check_install_status(cached.clone()) {
            // DB cache is warm + valid. If a stale seed exists, clean
            // it up so the next install.py write isn't shadowed by
            // an out-of-date one — but only if it disagrees with the
            // cache (matching seeds are a no-op).
            return false;
        }
    }

    // Step 2: locate a seed file. The seed lives at
    // `<install_root>/.vct/install_path_seed.txt`. We walk up from
    // current_exe() the same way the canonical resolver does, but
    // looking for the seed file instead of the orchestrator markers.
    let exe = match std::env::current_exe() {
        Ok(p) => p,
        Err(_) => return false,
    };
    let start = match exe.parent() {
        Some(p) => p.to_path_buf(),
        None => return false,
    };
    let seed_path = match locate_install_path_seed(&start) {
        Some(p) => p,
        None => return false,
    };

    process_install_path_seed(db, &seed_path)
}

/// v0.2.37 (Agent V37-E): pure helper — walks up from `start` looking
/// for `<level>/.vct/install_path_seed.txt`. Returns the first match
/// (deepest-first), or None. Bounded to 8 ancestor levels to mirror
/// `walk_for_orchestrator_root`.
///
/// Factored out of `consume_install_path_seed_if_present` so unit
/// tests can drive it deterministically without depending on
/// `current_exe()`'s real location.
fn locate_install_path_seed(start: &std::path::Path) -> Option<std::path::PathBuf> {
    let mut current = start.to_path_buf();
    for _ in 0..8 {
        let candidate = current.join(".vct").join("install_path_seed.txt");
        if candidate.is_file() {
            return Some(candidate);
        }
        if !current.pop() {
            break;
        }
    }
    None
}

/// v0.2.37 (Agent V37-E): pure helper — read seed file, validate via
/// `check_install_status`, promote to `app_state['launcher.install_path']`,
/// delete on success. Soft-fail throughout: returns `true` iff the
/// app_state was just updated (i.e. install/update boundary signal),
/// `false` otherwise.
///
/// Factored out so unit tests can drive the read+validate+promote
/// path with arbitrary seed paths.
fn process_install_path_seed(db: &db::Db, seed_path: &std::path::Path) -> bool {
    use commands::installer::APP_STATE_KEY_INSTALL_PATH;

    let raw = match std::fs::read_to_string(seed_path) {
        Ok(s) => s,
        Err(e) => {
            tracing::warn!(
                "[vct] install-path seed at {} unreadable: {} \
                 (falling back to walk-up resolver)",
                seed_path.display(),
                e
            );
            return false;
        }
    };
    let install_path = raw.trim().to_string();
    if install_path.is_empty() {
        // Empty seed — drop it so we don't keep re-reading it.
        let _ = std::fs::remove_file(seed_path);
        return false;
    }
    if !commands::installer::check_install_status(install_path.clone()) {
        tracing::warn!(
            "[vct] install-path seed at {} points at {} which does \
             not pass check_install_status — leaving DB unchanged. \
             The seed file will be retried on the next launcher boot.",
            seed_path.display(),
            install_path,
        );
        // Don't delete: the install may be in progress / on a
        // momentarily-unmounted drive. install.py rewrites the seed
        // anyway on its next run.
        return false;
    }

    // Promote: write the seed value into app_state.
    if let Err(e) = db.app_state_set(APP_STATE_KEY_INSTALL_PATH, &install_path) {
        tracing::warn!(
            "[vct] install-path seed: could not write {} to app_state: {} \
             (seed file left in place; will retry next boot)",
            install_path,
            e,
        );
        return false;
    }
    tracing::info!(
        "[vct] install-path seed: promoted {} to app_state from {}",
        install_path,
        seed_path.display(),
    );

    // Delete the seed file so it doesn't shadow a future GUI override.
    if let Err(e) = std::fs::remove_file(seed_path) {
        tracing::warn!(
            "[vct] install-path seed: app_state updated but seed file \
             {} could not be removed: {} \
             (next boot will see the cache warm and skip the seed)",
            seed_path.display(),
            e,
        );
    }
    true
}

fn load_projects_from_disk() -> HashMap<String, types::Project> {
    let path = paths::vct_root_dir().join("projects.json");

    if !path.exists() {
        return HashMap::new();
    }
    let data = std::fs::read_to_string(&path).unwrap_or_default();
    serde_json::from_str(&data).unwrap_or_default()
}

// ---------------------------------------------------------------------------
// v0.2.17 (plan 0.0) — boot-sweep helper tests
// ---------------------------------------------------------------------------
//
// Reviewer A explicitly flagged the lack of unit tests for
// `pid_is_alive` + `sweep_stale_binary_siblings` as a coverage gap.
// The v0.2.17.1 hotfix (errno read using `std::io::Error::last_os_error()`
// instead of glibc-only `libc::__errno_location`) is exactly the
// class of bug a cross-OS unit test would have caught at PR review
// time instead of at release-tag time. Closing the gap.

#[cfg(test)]
mod boot_sweep_tests {
    use super::*;
    use std::fs;

    /// `pid_is_alive(<our own pid>)` MUST return true on every OS
    /// we support. If this fails, the boot sweep will delete every
    /// `.old-<pid>` / `.pending-<pid>` file it encounters and we
    /// risk wiping the canonical binary the user is about to relaunch.
    #[test]
    fn pid_is_alive_returns_true_for_own_pid() {
        let our_pid = std::process::id();
        assert!(
            pid_is_alive(our_pid),
            "pid_is_alive({}) returned false for the current process",
            our_pid,
        );
    }

    /// `pid_is_alive(<very high pid>)` returns false. PID_MAX on Linux
    /// defaults to 32768 (configurable up to 4_194_304); on macOS the
    /// kernel limit is 99998. We use `i32::MAX` (2_147_483_647) —
    /// well above any allocatable PID on every supported OS, and
    /// (crucially) stays POSITIVE when cast to the signed `pid_t`.
    ///
    /// Do NOT use `u32::MAX`: when cast to `pid_t` (i32 on Linux/macOS)
    /// it becomes `-1`, and `kill(-1, 0)` is the POSIX "every
    /// permitted process" form which returns 0 (success) — pid_is_alive
    /// would then return TRUE for `u32::MAX`, giving a misleading
    /// false-pass even when the underlying errno read is correct.
    #[test]
    fn pid_is_alive_returns_false_for_max_pid() {
        let high_pid = i32::MAX as u32;
        // Skip if somehow matches our own PID (impossible in practice).
        if std::process::id() == high_pid {
            return;
        }
        assert!(
            !pid_is_alive(high_pid),
            "pid_is_alive(i32::MAX) returned true — boot sweep \
             would incorrectly skip stale siblings (this is the bug \
             the v0.2.17.1 hotfix targets)"
        );
    }

    /// `sweep_stale_binary_siblings` deletes dead-pid suffixes and
    /// keeps live-pid suffixes / malformed names / non-suffix files.
    /// Tempdir-based; doesn't touch real launcher state.
    #[test]
    fn sweep_deletes_dead_pid_siblings_keeps_others() {
        let dir = tempfile::tempdir().expect("tempdir");
        let our_pid = std::process::id();

        // Dead-pid file: should be deleted. Use i32::MAX so the
        // signed-cast trick in libc::kill doesn't trigger the POSIX
        // "broadcast-to-permitted-set" form (kill(-1, 0) returns 0).
        // See the pid_is_alive_returns_false_for_max_pid doc comment.
        let dead_pid_str = (i32::MAX as u32).to_string();
        let dead = dir
            .path()
            .join(format!("vct-launcher.old-{}", dead_pid_str));
        fs::write(&dead, "stale bytes").unwrap();

        // Live-pid file: must be preserved.
        let live = dir.path().join(format!("vct-launcher.old-{}", our_pid));
        fs::write(&live, "current pid bytes").unwrap();

        // Pending-suffix variant for the same dead pid: also deleted.
        let dead_pending = dir
            .path()
            .join(format!("vct-launcher.exe.pending-{}", dead_pid_str));
        fs::write(&dead_pending, "pending stale").unwrap();

        // Malformed names: kept.
        let malformed_no_dash = dir.path().join("vct-launcher.oldsomething");
        fs::write(&malformed_no_dash, "x").unwrap();
        let malformed_bad_pid = dir.path().join("vct-launcher.old-NOTANUMBER");
        fs::write(&malformed_bad_pid, "x").unwrap();

        // Non-suffix files (the actual launcher binary, metadata, etc.):
        // kept untouched.
        let canonical = dir.path().join("vct-launcher");
        fs::write(&canonical, "real binary").unwrap();
        let metadata = dir.path().join("vct-launcher.metadata.json");
        fs::write(&metadata, "{}").unwrap();

        sweep_stale_binary_siblings(dir.path());

        assert!(!dead.exists(), "dead-pid sibling should have been deleted");
        assert!(
            !dead_pending.exists(),
            "dead-pid .pending- sibling should have been deleted"
        );
        assert!(live.exists(), "live-pid sibling MUST be preserved");
        assert!(
            malformed_no_dash.exists(),
            "malformed (no -<pid> separator) MUST be preserved"
        );
        assert!(
            malformed_bad_pid.exists(),
            "malformed (non-numeric pid) MUST be preserved"
        );
        assert!(canonical.exists(), "canonical binary MUST be preserved");
        assert!(metadata.exists(), "metadata.json MUST be preserved");
    }

    /// UPDATER-02 ACT: a dead pid's `.old-<pid>` whose canonical binary is
    /// missing is renamed BACK (never deleted); with two such backups the
    /// newest wins and the older one is then deleted.
    #[test]
    fn sweep_restores_a_dead_pid_backup_when_the_canonical_is_missing() {
        let dir = tempfile::tempdir().expect("tempdir");
        let dead = i32::MAX as u32;
        let older = dir.path().join(format!("vct-hub.exe.old-{}", dead - 1));
        fs::write(&older, "older bytes").unwrap();
        let t_old = std::time::SystemTime::now() - std::time::Duration::from_secs(3600);
        fs::File::options()
            .write(true)
            .open(&older)
            .unwrap()
            .set_modified(t_old)
            .unwrap();
        let newest = dir.path().join(format!("vct-hub.exe.old-{}", dead));
        fs::write(&newest, "newest bytes").unwrap();

        sweep_stale_binary_siblings(dir.path());

        let canonical = dir.path().join("vct-hub.exe");
        assert_eq!(fs::read_to_string(&canonical).unwrap(), "newest bytes");
        assert!(
            !newest.exists(),
            "the restored backup is now the canonical file"
        );
        assert!(
            !older.exists(),
            "the older backup is deleted once the canonical is back"
        );
    }

    /// UPDATER-02 LEAVE-ALONE: canonical present → the dead backup is deleted
    /// and the canonical bytes are untouched; a live pid's backup is kept even
    /// when the canonical is missing (an update in progress owns it).
    #[test]
    fn sweep_never_overwrites_a_present_canonical_nor_touches_a_live_backup() {
        let dir = tempfile::tempdir().expect("tempdir");
        let canonical = dir.path().join("vct-launcher.exe");
        fs::write(&canonical, "current").unwrap();
        let dead = dir
            .path()
            .join(format!("vct-launcher.exe.old-{}", i32::MAX as u32));
        fs::write(&dead, "stale").unwrap();
        let live = dir
            .path()
            .join(format!("vct-hub.exe.old-{}", std::process::id()));
        fs::write(&live, "in-flight").unwrap();

        sweep_stale_binary_siblings(dir.path());

        assert_eq!(fs::read_to_string(&canonical).unwrap(), "current");
        assert!(!dead.exists());
        assert!(live.exists());
        assert!(!dir.path().join("vct-hub.exe").exists());
    }

    /// `sweep_stale_binary_siblings` is a silent no-op on a missing
    /// directory (one of the soft-fail contracts in the helper).
    #[test]
    fn sweep_handles_missing_dir_silently() {
        let nonexistent = std::path::PathBuf::from("/tmp/vct-test-nonexistent-sweep-target");
        // No assertions; success = function returns without panicking.
        sweep_stale_binary_siblings(&nonexistent);
    }
}

// ---------------------------------------------------------------------------
// v0.2.37 (Agent V37-E, 2026-05-27) — install_path_seed consumer tests
// ---------------------------------------------------------------------------
//
// Companion to `install.py::_seed_launcher_install_path`. The seed file
// is the out-of-band channel that primes the launcher's DB cache for
// the canonical orchestrator-root resolver, closing the
// "binary-outside-clone" gap that produced the user_project_y / user_project_x
// "missing VCT_ORCHESTRATOR_ROOT" bug.

#[cfg(test)]
mod install_path_seed_tests {
    use super::*;

    /// Build a directory tree that passes `check_install_status`:
    /// install.py + CLAUDE.md + state/install-manifest.json with
    /// `installed:true`. The seed file points to THIS directory.
    fn fake_install_with_seed(seed_content: &str) -> (std::path::PathBuf, std::path::PathBuf) {
        use std::fs;
        let tmp =
            std::env::temp_dir().join(format!("vct-v0237-seed-{}", uuid::Uuid::new_v4().simple()));
        fs::create_dir_all(tmp.join(".vct")).unwrap();
        fs::create_dir_all(tmp.join("state")).unwrap();
        fs::write(tmp.join("install.py"), "# stub\n").unwrap();
        fs::write(tmp.join("CLAUDE.md"), "# stub\n").unwrap();
        fs::write(
            tmp.join("state/install-manifest.json"),
            "{\"installed\":true}\n",
        )
        .unwrap();
        let seed = tmp.join(".vct").join("install_path_seed.txt");
        fs::write(&seed, seed_content).unwrap();
        (tmp, seed)
    }

    /// Happy path — seed file → app_state, seed deleted, returns true.
    #[test]
    fn process_install_path_seed_promotes_valid_path_and_deletes_seed() {
        let db = db::Db::open_in_memory().expect("in-memory db");
        let (install_dir, seed) = fake_install_with_seed(&format!("{}\n", "TMPDIR_PLACEHOLDER"));
        // Rewrite seed content with the actual path now that we have it.
        std::fs::write(&seed, format!("{}\n", install_dir.to_string_lossy())).unwrap();

        let consumed = process_install_path_seed(&db, &seed);
        assert!(consumed, "valid seed must be consumed (returns true)");

        // app_state was written with the install path.
        let cached = db
            .app_state_get(commands::installer::APP_STATE_KEY_INSTALL_PATH)
            .expect("app_state read")
            .expect("app_state value set");
        assert_eq!(cached, install_dir.to_string_lossy().to_string());

        // Seed file was deleted (idempotency — next boot is a no-op).
        assert!(
            !seed.is_file(),
            "consumed seed file must be deleted, but {} still exists",
            seed.display()
        );

        std::fs::remove_dir_all(&install_dir).ok();
    }

    /// Seed contents point at a directory that doesn't pass
    /// `check_install_status` (e.g. partial / in-progress install).
    /// Must NOT promote, must NOT delete the seed (so it can be retried
    /// on next boot).
    #[test]
    fn process_install_path_seed_skips_invalid_path_and_preserves_seed() {
        let db = db::Db::open_in_memory().expect("in-memory db");
        let bogus = std::env::temp_dir().join(format!(
            "vct-v0237-no-such-{}",
            uuid::Uuid::new_v4().simple()
        ));
        // Create the seed file in a tempdir, contents point at a
        // directory that doesn't exist.
        let seed_dir = std::env::temp_dir().join(format!(
            "vct-v0237-seed-only-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&seed_dir).unwrap();
        let seed = seed_dir.join("install_path_seed.txt");
        std::fs::write(&seed, format!("{}\n", bogus.to_string_lossy())).unwrap();

        let consumed = process_install_path_seed(&db, &seed);
        assert!(!consumed, "invalid seed must NOT be consumed");

        // app_state unchanged.
        let cached = db
            .app_state_get(commands::installer::APP_STATE_KEY_INSTALL_PATH)
            .expect("app_state read");
        assert_eq!(cached, None, "invalid seed must NOT touch app_state");

        // Seed file preserved for retry.
        assert!(
            seed.is_file(),
            "invalid seed must be preserved for next-boot retry, \
             but {} was deleted",
            seed.display()
        );

        std::fs::remove_dir_all(&seed_dir).ok();
    }

    /// Empty seed file is deleted (defensive — never re-read garbage).
    #[test]
    fn process_install_path_seed_drops_empty_seed() {
        let db = db::Db::open_in_memory().expect("in-memory db");
        let dir =
            std::env::temp_dir().join(format!("vct-v0237-empty-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let seed = dir.join("seed.txt");
        std::fs::write(&seed, "").unwrap();

        let consumed = process_install_path_seed(&db, &seed);
        assert!(!consumed, "empty seed → returns false");
        assert!(
            !seed.is_file(),
            "empty seed must be cleaned up (no point retrying garbage)"
        );

        std::fs::remove_dir_all(&dir).ok();
    }

    /// `locate_install_path_seed` finds a seed in `start/.vct/`.
    #[test]
    fn locate_install_path_seed_finds_at_start() {
        let dir = std::env::temp_dir().join(format!(
            "vct-v0237-locate-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(dir.join(".vct")).unwrap();
        let seed = dir.join(".vct").join("install_path_seed.txt");
        std::fs::write(&seed, "/some/path\n").unwrap();

        let found = locate_install_path_seed(&dir);
        assert_eq!(found.as_deref(), Some(seed.as_path()));

        std::fs::remove_dir_all(&dir).ok();
    }

    /// `locate_install_path_seed` walks up to find a seed in an
    /// ancestor's `.vct/`.
    #[test]
    fn locate_install_path_seed_walks_up_to_ancestor() {
        let root = std::env::temp_dir().join(format!(
            "vct-v0237-locate-ancestor-{}",
            uuid::Uuid::new_v4().simple()
        ));
        let nested = root.join("a").join("b").join("c");
        std::fs::create_dir_all(&nested).unwrap();
        std::fs::create_dir_all(root.join(".vct")).unwrap();
        let seed = root.join(".vct").join("install_path_seed.txt");
        std::fs::write(&seed, "/some/path\n").unwrap();

        let found = locate_install_path_seed(&nested);
        assert_eq!(
            found.as_deref(),
            Some(seed.as_path()),
            "walk-up must find seed in ancestor"
        );

        std::fs::remove_dir_all(&root).ok();
    }

    /// `locate_install_path_seed` returns None when no seed is reachable.
    #[test]
    fn locate_install_path_seed_returns_none_when_absent() {
        let dir = std::env::temp_dir().join(format!(
            "vct-v0237-no-seed-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&dir).unwrap();

        let found = locate_install_path_seed(&dir);
        assert_eq!(found, None);

        std::fs::remove_dir_all(&dir).ok();
    }
}

// ---------------------------------------------------------------------------
// v0.2.49: tests for the install.py-orphan-lockfile reaper called from
// `run()` on launcher startup.
//
// Coverage:
//   1. Dead-PID lockfile gets removed.
//   2. Live-PID lockfile is preserved (legit concurrent run).
// ---------------------------------------------------------------------------
#[cfg(test)]
mod orphan_reaper_tests {
    use super::*;

    // v0.2.92: the file-local SERIALIZE mutex is gone — both of its
    // users redirect `VCT_STATE_DIR`, and `state_dir_guard()` holds the
    // workspace-wide `GLOBAL_ENV_MUTEX` for the whole test body.
    use vct_launcher_core::test_env::state_dir_guard;

    /// A lockfile whose holder PID is dead must be removed so the next
    /// install.py --update isn't blocked for 15s by a phantom holder.
    #[test]
    fn reap_stale_install_py_lock_removes_dead_pid_lockfile() {
        let tmp = state_dir_guard();

        // Sentinel: a PID that's guaranteed not allocated. Using
        // `i32::MAX as u32` matches the pid_is_alive() defense-in-
        // depth rejection (it short-circuits to false), so this is
        // a deterministic "dead PID" signal cross-OS. The reaper
        // treats pid_is_alive==false as "dead, reap me".
        let lock_path = tmp.path().join("install.py.lock");
        let dead_pid = i32::MAX as u32;
        let payload = format!("{}\n{}\n", dead_pid, 1_700_000_000_u64);
        std::fs::write(&lock_path, payload).unwrap();
        assert!(lock_path.exists(), "precondition: lockfile must exist");

        reap_stale_install_py_lock();

        assert!(
            !lock_path.exists(),
            "dead-PID lockfile must be removed; still at {}",
            lock_path.display()
        );
    }

    /// A lockfile whose holder PID is alive must be preserved. This is
    /// the "legit concurrent install.py run" case (e.g. user kicked
    /// off `python install.py --update` from a terminal while the
    /// launcher is also starting up) — the singleton lock will
    /// serialise the launcher's own install attempts behind it.
    #[test]
    fn reap_stale_install_py_lock_leaves_live_pid_lockfile_alone() {
        let tmp = state_dir_guard();

        // Use OUR pid as the "live holder" — pid_is_alive(self) is
        // unconditionally true on every supported OS (see
        // boot_sweep_tests::pid_is_alive_returns_true_for_own_pid).
        let lock_path = tmp.path().join("install.py.lock");
        let live_pid = std::process::id();
        let payload = format!("{}\n{}\n", live_pid, 1_700_000_000_u64);
        std::fs::write(&lock_path, payload).unwrap();
        assert!(lock_path.exists(), "precondition: lockfile must exist");

        reap_stale_install_py_lock();

        assert!(
            lock_path.exists(),
            "live-PID lockfile must NOT be removed; missing from {}",
            lock_path.display()
        );
        // Body preserved unchanged (reaper is read-only on live holders).
        let after = std::fs::read_to_string(&lock_path).unwrap();
        assert!(
            after.starts_with(&format!("{}\n", live_pid)),
            "lockfile body must be untouched; got {:?}",
            after
        );
    }
}

// ─── v0.2.82 WP-4a (G5 / C7): weights-poll keychain honesty ───────────────────
//
// The daily weights-poll license_reader closure is defined inline in `run()`,
// so it can't be unit-tested in isolation. These SOURCE-SHAPE pins guard the
// two invariants the WP-4a fix establishes: (1) the read runs in `Background`
// context (no OS unlock prompt from a 24h timer), and (2) a locked/errored
// keychain is NOT collapsed to the free-tier `None` — the pre-fix `_ => None`
// silently downgraded a licensed install for that poll cycle (C7).
#[cfg(test)]
mod weights_poll_keychain_shape_tests {
    /// The weights closure must read the license key with `get_with_context`
    /// in `Background` context — never the plain `get` (which is Interactive
    /// and may prompt).
    #[test]
    fn weights_poll_reads_license_key_in_background_context() {
        let src = include_str!("lib.rs");
        let flat: String = src.chars().filter(|c| !c.is_whitespace()).collect();
        // Assembled from split literals so this test's own source can't match.
        let needle = String::from("crate::secrets::get_with_context(")
            + "crate::secrets::SecretScope::Global";
        assert!(
            flat.contains(needle.as_str()),
            "the weights poll must read the license key via get_with_context \
             (Background), not the Interactive `get` — a 24h timer must never \
             pop an OS unlock dialog"
        );
        assert!(
            flat.contains("CallContext::Background"),
            "the weights-poll license read must pass CallContext::Background"
        );
    }

    /// The weights closure must have a DISTINCT `Err(e)` branch that skips the
    /// poll WITHOUT classifying the install as free-tier, and log a
    /// skip-with-reason line (C7). Pinned by the presence of the honest
    /// skip-log string, which only the Err branch emits.
    #[test]
    fn weights_poll_does_not_conflate_keychain_error_with_free_tier() {
        let src = include_str!("lib.rs");
        assert!(
            src.contains("weights poll skipped: keychain"),
            "a locked/errored keychain must log a distinct skip-with-reason \
             (C7) — NOT silently fall through to the free-tier `None` path"
        );
        // The Err branch must match on KeychainError::Locked so the message
        // distinguishes locked from other errors.
        let flat: String = src.chars().filter(|c| !c.is_whitespace()).collect();
        assert!(
            flat.contains("KeychainError::Locked"),
            "the weights-poll Err branch must distinguish a locked keychain \
             from a generic error for an honest skip message"
        );
    }
}

// ---------------------------------------------------------------------------
// v0.2.95 (ruling R2) — tray-only start: the decision, tested both ways
// ---------------------------------------------------------------------------

#[cfg(test)]
mod hidden_start_tests {
    use super::*;
    use tauri::utils::config::WindowConfig;

    #[test]
    fn flag_absent_means_an_ordinary_visible_launch() {
        let argv = ["vct-launcher".to_string()];
        assert!(!start_hidden_requested(&argv));
        let mut windows = vec![WindowConfig::default()];
        assert_eq!(apply_hidden_start(&mut windows, false), 0);
        assert!(
            windows[0].visible,
            "a launch WITHOUT the flag must keep the shipped `visible: true`; \
             a regression here makes every ordinary double-click invisible"
        );
    }

    #[test]
    fn flag_present_creates_every_window_hidden() {
        let argv = ["vct-launcher".to_string(), HIDDEN_START_FLAG.to_string()];
        assert!(start_hidden_requested(&argv));
        let mut windows = vec![WindowConfig::default(), WindowConfig::default()];
        assert_eq!(apply_hidden_start(&mut windows, true), 2);
        assert!(windows.iter().all(|w| !w.visible));
    }

    #[test]
    fn already_hidden_windows_are_not_counted_twice() {
        // The count is what gets logged; it must report what CHANGED.
        let mut windows = vec![WindowConfig::default(), WindowConfig::default()];
        windows[0].visible = false;
        assert_eq!(apply_hidden_start(&mut windows, true), 1);
    }

    #[test]
    fn flag_is_recognised_anywhere_in_argv() {
        // `handle_cli_args` owns position 1 for its subcommands, and a
        // wrapper may prepend arguments — so position must not matter.
        let argv = [
            "vct-launcher".to_string(),
            "--whatever".to_string(),
            HIDDEN_START_FLAG.to_string(),
        ];
        assert!(start_hidden_requested(&argv));
    }

    #[test]
    fn a_user_relaunch_still_focuses_the_existing_window() {
        // The leave-alone half of the single-instance decision must NOT
        // swallow the case the callback exists for.
        let argv = ["vct-launcher".to_string()];
        assert_eq!(
            second_instance_action(&argv),
            SecondInstanceAction::FocusExisting
        );
    }

    #[test]
    fn an_ensure_spawned_duplicate_never_takes_focus() {
        let argv = ["vct-launcher".to_string(), HIDDEN_START_FLAG.to_string()];
        assert_eq!(
            second_instance_action(&argv),
            SecondInstanceAction::LeaveAlone
        );
    }

    #[test]
    fn window_state_plugin_must_not_restore_visibility() {
        // The plugin's restore ends in `show()` + `set_focus()` when the
        // VISIBLE flag is set, which would defeat the tray-only start on
        // every platform. Source-pinned because the flag set is builder
        // configuration with no observable handle to assert on.
        let src = include_str!("lib.rs");
        let flat: String = src.chars().filter(|c| !c.is_whitespace()).collect();
        assert!(
            flat.contains("StateFlags::all()-tauri_plugin_window_state::StateFlags::VISIBLE"),
            "the window-state plugin must be built WITHOUT StateFlags::VISIBLE — \
             with it, every launch is shown and focused by the plugin"
        );
    }

    #[test]
    fn the_flag_literal_is_the_capability_marker() {
        // `vco_lib/launcher_ensure.py` searches the COMPILED binary for this
        // literal to decide whether a launcher is new enough to start hidden.
        // Renaming it on one side only would make every launcher read as
        // "too old" — noisy, but never a focus steal. Keep them equal.
        assert_eq!(HIDDEN_START_FLAG, "--start-hidden");
    }
}

#[cfg(test)]
mod storage_cli_tests {
    use super::*;

    /// Review R2-L5: install.py tells a refusal from a crash by this exit
    /// code, so the two constants are one value.
    #[test]
    fn storage_cli_refused_exit_matches_install_storage() {
        const INSTALL_STORAGE: &str = include_str!("../../../vco_lib/install_storage.py");
        let line = INSTALL_STORAGE
            .lines()
            .find(|l| l.starts_with("STORAGE_CLI_REFUSED_EXIT = "))
            .expect("STORAGE_CLI_REFUSED_EXIT in vco_lib/install_storage.py");
        let value: i32 = line["STORAGE_CLI_REFUSED_EXIT = ".len()..]
            .trim()
            .parse()
            .expect("an integer");
        assert_eq!(value, STORAGE_CLI_REFUSED_EXIT);
        assert_ne!(STORAGE_CLI_REFUSED_EXIT, 1);
    }

    /// The CLI maps a validation refusal to the refused code (and writes
    /// nothing), a usage error to 2.
    #[test]
    fn a_refused_storage_choice_exits_with_the_refused_code() {
        vct_launcher_core::test_env::with_state_dir(|state| {
            // A temp install root: even a regressed refusal cannot write the
            // checkout's compose override.
            let root = tempfile::tempdir().unwrap();
            std::fs::create_dir_all(root.path().join("infrastructure")).unwrap();
            let _root = commands::storage_models_guard::RootForTests::set(root.path());
            let args: Vec<String> = ["bind", "--bind-path", "weaviate=relative/data"]
                .iter()
                .map(|s| s.to_string())
                .collect();
            assert_eq!(
                handle_set_storage_config_cli(&args),
                STORAGE_CLI_REFUSED_EXIT
            );
            assert!(!state.join("storage.toml").exists());
            assert!(!root
                .path()
                .join("infrastructure/compose.override.yaml")
                .exists());
            assert_eq!(handle_set_storage_config_cli(&[]), 2);
        });
    }
}
