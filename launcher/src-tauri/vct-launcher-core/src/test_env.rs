//! Workspace-wide env-var test helper.
//!
//! v0.2.21 Step 23. Multiple test modules across `vct-launcher-core`,
//! `vct-hub`, and the launcher crate all mutate `VCT_STATE_DIR` (and
//! occasionally `VCT_HUB_PORT`, `HOME`, etc.) at process scope to
//! redirect state-dir reads to a per-test scratch dir. Pre-Step-23
//! each module owned its own `static SERIALIZE: Mutex<()>` to
//! serialize WITHIN that module — but two tests from DIFFERENT
//! modules running concurrently would both `set_var("VCT_STATE_DIR",
//! ...)` and observe each other's mutations.
//!
//! Symptom: occasional flake in the full-workspace `cargo test` run
//! (most reliably reproducible with multiple `auth::tests` /
//! `lockfile::tests` / `boot::tests` instances active at once).
//! `cargo test --test-threads=1` always passes.
//!
//! Fix: a single workspace-wide `Mutex<()>` that every env-mutating
//! test acquires. Helper functions `with_state_dir(f)` /
//! `with_env_vars(vars, f)` wrap the boilerplate so test modules
//! don't have to reimplement it.
//!
//! Gated on `cfg(any(test, debug_assertions))` so the symbol is
//! visible across crates' tests + dev builds, excluded from
//! `--release` builds (same pattern as `Db::open_in_memory`).
//!
//! # v0.2.92 — this module is the ONLY sanctioned home for mutating
//! # `VCT_STATE_DIR`, and `tests/state_dir_env_lint.rs` enforces it
//!
//! Step 23 shipped the helpers above but left adoption OPTIONAL, and
//! 21 other files went on hand-rolling the same block. 49 of those
//! hand-rolled sites ended their test with a bare
//! `std::env::remove_var("VCT_STATE_DIR")` instead of restoring the
//! PRIOR value. Environment variables are process-global, so the first
//! such test in a binary destroyed any OUTER redirect and every test
//! after it in that binary resolved `paths::vct_root_dir()` to the
//! developer's REAL `~/.vct`.
//!
//! Measured on the unfixed tree (`cargo test --workspace` run with
//! `VCT_STATE_DIR` pointed at a scratch dir and `HOME` pointed at a
//! decoy): the scratch dir received exactly one file (`keyring.pace`)
//! while the decoy home received a COMPLETE live state directory —
//! `launcher.db` (626 KB, migrated), `hub.pid`, `hub.port`,
//! `hub.token`, `hub.db` + WAL, and `logs/hub.<date>.log`. Unshielded,
//! every one of those writes lands on the user's real install.
//!
//! So: do not reintroduce a local copy of this block, and do not
//! "just unset it at the end" — unsetting is what caused the incident.
//! Take a guard:
//!
//! ```ignore
//! let sd = vct_launcher_core::test_env::state_dir_guard();
//! std::fs::write(sd.path().join("hub.pid"), "1234").unwrap();
//! // VCT_STATE_DIR is restored to its PRIOR value when `sd` drops,
//! // including on panic, and GLOBAL_ENV_MUTEX is held until then.
//! ```

#[cfg(any(test, debug_assertions))]
use std::ffi::OsString;
#[cfg(any(test, debug_assertions))]
use std::path::Path;
#[cfg(any(test, debug_assertions))]
use std::path::PathBuf;
#[cfg(any(test, debug_assertions))]
use std::sync::{Mutex, MutexGuard};

/// Workspace-wide serialization mutex for env-var mutations in tests.
///
/// Acquire BEFORE any `std::env::set_var` / `remove_var` block; release
/// (via guard drop) AFTER restoring the prior state. This serializes
/// EVERY env-mutating test across the whole workspace — vct-launcher-
/// core, vct-hub, and the launcher crate all share this one lock.
///
/// `Mutex<()>` because we don't carry any data; we only need the
/// happens-before edge. Poisoning is recovered from via `unwrap_or_else(
/// PoisonError::into_inner)`.
#[cfg(any(test, debug_assertions))]
pub static GLOBAL_ENV_MUTEX: Mutex<()> = Mutex::new(());

/// A held [`GLOBAL_ENV_MUTEX`]. Also the proof a helper asks for when it
/// mutates the environment on its caller's behalf: `fn set(_held: &EnvLock,
/// …)` can only be called by code that holds the lock.
///
/// v0.2.97 review R6: every Rust test that mutates the process environment
/// holds THIS lock — a per-module `static SERIALIZE` (or `#[serial]`) only
/// orders the tests of one module, while the environment is shared by every
/// test in the binary and every child they spawn. Pinned by
/// `tests/test_rust_tests_never_mutate_process_path.py`.
#[cfg(any(test, debug_assertions))]
pub type EnvLock = MutexGuard<'static, ()>;

/// Take [`GLOBAL_ENV_MUTEX`] (recovering from poison) for a test that
/// mutates the process environment directly because a process-env read is
/// the production contract it pins. Prefer [`env_guard`] /
/// [`state_dir_guard_with`], which also restore the prior values.
///
/// NOT reentrant: never call [`env_guard`], [`with_env_vars`],
/// [`state_dir_guard`] or [`with_state_dir`] while holding it.
#[cfg(any(test, debug_assertions))]
pub fn env_lock() -> EnvLock {
    GLOBAL_ENV_MUTEX.lock().unwrap_or_else(|p| p.into_inner())
}

/// Run `f` with `VCT_STATE_DIR` set to a fresh tempdir — which is also the
/// test's home ([`TEST_HOME_ENV`]). After `f` returns (or panics), restore
/// the prior env-var state and drop the tempdir. Acquires
/// `GLOBAL_ENV_MUTEX` for the duration.
///
/// Usage:
/// ```ignore
/// use vct_launcher_core::test_env::with_state_dir;
///
/// #[test]
/// fn my_test() {
///     with_state_dir(|root| {
///         // reads of vct_root_dir() see `root` here.
///     });
/// }
/// ```
#[cfg(any(test, debug_assertions))]
pub fn with_state_dir<F: FnOnce(&Path)>(f: F) {
    let guard = state_dir_guard();
    f(guard.path());
}

/// Run `f` with arbitrary env-var overrides. `vars` is `&[(name,
/// value)]` where `value=Some("...")` sets the var and `None`
/// unsets it. Prior values are restored after `f` returns.
///
/// Useful when a test needs to set BOTH `VCT_STATE_DIR` and
/// `VCT_HUB_PORT` (or `HOME`, `PATH`, etc.) together. The single-
/// call wraps the lock acquire + restore boilerplate.
///
/// **Do not nest** this inside [`with_state_dir`] / [`state_dir_guard`]
/// (or vice versa): both acquire [`GLOBAL_ENV_MUTEX`], which is a plain
/// `std::sync::Mutex` and therefore NOT reentrant — nesting deadlocks.
/// When a test needs a scratch state dir AND other vars, use
/// [`state_dir_guard_with`], which takes the lock exactly once.
#[cfg(any(test, debug_assertions))]
pub fn with_env_vars<F: FnOnce()>(vars: &[(&str, Option<&str>)], f: F) {
    let _guard = env_guard(vars);
    f();
}

// ─────────────────────────────────────────────────────────────────────
// RAII guards (v0.2.92)
//
// The `with_*` wrappers above cannot serve an `async` test: their
// closure is synchronous, and a `#[tokio::test]` body cannot be run
// inside one without a nested runtime. That gap is why ~30 async tests
// hand-rolled the set/unset block in the first place — and why their
// cleanup was a bare `remove_var` rather than a restore.
//
// A guard closes it: RAII works identically in sync and async bodies,
// restores on panic without `catch_unwind`, and cannot be "forgotten
// at the end" because there is no end to forget.
// ─────────────────────────────────────────────────────────────────────

/// Restores `VCT_STATE_DIR` and [`TEST_HOME_ENV`] to their prior values
/// (set or unset) and releases [`GLOBAL_ENV_MUTEX`] when dropped. Owns the
/// scratch dir, so the directory outlives every read the test makes of it.
///
/// Obtain via [`state_dir_guard`] / [`state_dir_guard_with`].
#[cfg(any(test, debug_assertions))]
pub struct StateDirGuard {
    // Field order is the drop order: `_restore` first (puts the env
    // back), then `_tmp` (removes the scratch dir), then `_lock`
    // (releases the mutex, letting the next env-mutating test in).
    // Restoring BEFORE releasing the lock is the invariant that makes
    // this safe under `--test-threads` > 1.
    _restore: EnvRestore,
    _tmp: tempfile::TempDir,
    _lock: MutexGuard<'static, ()>,
    path: std::path::PathBuf,
}

#[cfg(any(test, debug_assertions))]
impl StateDirGuard {
    /// The scratch directory `VCT_STATE_DIR` currently points at.
    pub fn path(&self) -> &Path {
        &self.path
    }
}

/// Point `VCT_STATE_DIR` — and the test home, [`TEST_HOME_ENV`] — at a fresh
/// scratch dir for the lifetime of the returned guard.
///
/// Prefer this over [`with_state_dir`] in `async` tests, and in any test
/// whose body needs the scratch path in more than one place.
#[cfg(any(test, debug_assertions))]
pub fn state_dir_guard() -> StateDirGuard {
    state_dir_guard_with(&[])
}

/// [`state_dir_guard`] plus arbitrary extra env vars, set and restored
/// under the SAME lock acquisition.
///
/// `extra` uses the same `(name, Some(value) | None)` shape as
/// [`with_env_vars`]. `VCT_STATE_DIR` and [`TEST_HOME_ENV`] are set to the
/// scratch dir first, so passing either in `extra` overrides it
/// deliberately (the value is still restored on drop).
#[cfg(any(test, debug_assertions))]
pub fn state_dir_guard_with(extra: &[(&str, Option<&str>)]) -> StateDirGuard {
    let lock = env_lock();
    let tmp = tempfile::tempdir().expect("tempdir for state_dir_guard");
    let path = tmp.path().to_path_buf();

    let mut names: Vec<&str> = vec!["VCT_STATE_DIR", TEST_HOME_ENV];
    names.extend(extra.iter().map(|(k, _)| *k));
    let restore = EnvRestore::capture(&names);

    // Safety: we hold GLOBAL_ENV_MUTEX, so no other env-mutating test
    // can observe or race these writes.
    unsafe {
        std::env::set_var("VCT_STATE_DIR", &path);
        // The scratch dir is the test's HOME as well (v0.2.112): every
        // home-derived path of a guarded test — `~/.claude.json`,
        // `~/.claude/settings.json`, the sibling `~/.vct*/launcher.db`
        // walk, … — resolves inside scratch, on Windows too, where a faked
        // `$HOME` steers nothing.
        std::env::set_var(TEST_HOME_ENV, &path);
        for (k, v) in extra {
            match v {
                Some(val) => std::env::set_var(k, val),
                None => std::env::remove_var(k),
            }
        }
    }

    StateDirGuard {
        _restore: restore,
        _tmp: tmp,
        _lock: lock,
        path,
    }
}

/// Restores arbitrary env vars and releases [`GLOBAL_ENV_MUTEX`] when
/// dropped. Obtain via [`env_guard`].
#[cfg(any(test, debug_assertions))]
pub struct EnvGuard {
    _restore: EnvRestore,
    _lock: MutexGuard<'static, ()>,
}

/// Apply `vars` for the lifetime of the returned guard, restoring the
/// prior values (set or unset) on drop — including on panic.
///
/// Same non-reentrancy caveat as [`with_env_vars`]: do not nest with a
/// state-dir guard; use [`state_dir_guard_with`] instead.
#[cfg(any(test, debug_assertions))]
pub fn env_guard(vars: &[(&str, Option<&str>)]) -> EnvGuard {
    let lock = env_lock();
    let names: Vec<&str> = vars.iter().map(|(k, _)| *k).collect();
    let restore = EnvRestore::capture(&names);
    unsafe {
        for (k, v) in vars {
            match v {
                Some(val) => std::env::set_var(k, val),
                None => std::env::remove_var(k),
            }
        }
    }
    EnvGuard {
        _restore: restore,
        _lock: lock,
    }
}

/// Every proxy variable reqwest reads pointed at `http://127.0.0.1:9` (a
/// port nothing listens on) and no bypass list — for tests proving a client
/// never sends a loopback request through a proxy
/// (`services::loopback_http`). Build the client while the guard is held:
/// reqwest reads the proxy environment when the client is built.
#[cfg(any(test, debug_assertions))]
pub fn dead_proxy_env_guard() -> EnvGuard {
    env_guard(&[
        ("HTTP_PROXY", Some("http://127.0.0.1:9")),
        ("http_proxy", Some("http://127.0.0.1:9")),
        ("HTTPS_PROXY", Some("http://127.0.0.1:9")),
        ("https_proxy", Some("http://127.0.0.1:9")),
        ("ALL_PROXY", Some("http://127.0.0.1:9")),
        ("all_proxy", Some("http://127.0.0.1:9")),
        ("NO_PROXY", None),
        ("no_proxy", None),
    ])
}

/// The env var `paths::user_home_dir` — the ONE Rust home lookup — answers
/// first, when set and not blank: the directory a test or debug build
/// treats as the user's home on every OS. Every home-derived path follows
/// it (`~/.claude.json` through `mcp_registration::user_claude_json`,
/// `~/.claude/settings.json`, `~/.vct-secrets`, the sibling
/// `~/.vct*/launcher.db` walk, …). See that function for why it exists
/// (Windows resolves home through the known-folder API, which ignores a
/// faked `$HOME`).
///
/// It is ONE key for the whole home, not one per file. It replaces the
/// file-specific `VCT_CLAUDE_JSON_PATH` of the same cycle: with two keys,
/// `~/.claude.json` and every other home-derived path could be steered to
/// two different homes inside one test, and a fixture had to set each key
/// by hand to be safe — the dashboard fixture set three variables for one
/// fact. A test that needs a private home takes ONE guard:
///
///   * [`state_dir_guard`] / [`state_dir_guard_with`] / [`with_state_dir`]
///     — the scratch state dir is the test's home too, so every test that
///     already redirects `VCT_STATE_DIR` is off the real home as well;
///   * [`home_guard`] / [`with_home`] — a test that fakes the home WITHOUT
///     a state-dir guard, or wants the two apart.
///
/// Set only through those guards (prior value restored, panic-safe).
/// `tests/state_dir_env_lint.rs` bans a literal `set_var` / `remove_var` of
/// it anywhere but this file. It is deliberately NOT floored in
/// `.cargo/config.toml` the way `VCT_STATE_DIR` is (wave A's reason stands):
/// a repo-wide default hands every test the SAME home directory, where the
/// tests that fake `$HOME` expect a private one each.
pub const TEST_HOME_ENV: &str = "VCT_TEST_HOME";

/// The test override for the home directory, when one is set: the
/// non-blank value of [`TEST_HOME_ENV`]. Blank means "not set", the rule
/// `VCT_STATE_DIR` follows.
#[cfg(any(test, debug_assertions))]
pub fn test_home_override() -> Option<PathBuf> {
    std::env::var(TEST_HOME_ENV)
        .ok()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
}

/// Run `f` with `dir` as the user's home for the lifetime of the call.
///
/// Sets [`TEST_HOME_ENV`] — so [`crate::paths::user_home_dir`] answers `dir`
/// on every OS — AND `HOME`, so what a faked `$HOME` always steered still
/// follows: on Linux `directories` itself reads `$HOME`, and the children a
/// test spawns (git, Python) see the same home. Prior values are restored
/// after `f` returns (or panics); [`GLOBAL_ENV_MUTEX`] is held throughout.
#[cfg(any(test, debug_assertions))]
pub fn with_home<F: FnOnce()>(dir: &Path, f: F) {
    let _guard = home_guard(dir);
    f();
}

/// [`TEST_HOME_ENV`] = `dir` and `HOME` = `dir` for the lifetime of the
/// returned guard, restoring the prior values (set or unset) on drop —
/// including on panic. The [`env_guard`] form of "this test's home is
/// `dir`"; see [`with_home`] for why both variables.
///
/// Do not nest with a state-dir guard ([`GLOBAL_ENV_MUTEX`] is not
/// reentrant): a test that needs both takes [`state_dir_guard`] — its
/// scratch dir is already the home — or [`state_dir_guard_with`].
#[cfg(any(test, debug_assertions))]
pub fn home_guard(dir: &Path) -> EnvGuard {
    let value = dir.as_os_str().to_string_lossy().into_owned();
    env_guard(&[(TEST_HOME_ENV, Some(value.as_str())), ("HOME", Some(value.as_str()))])
}

/// PIN for a fixture about to resolve a home-derived path: `None` when the
/// resolver answers a test override, `Some(reason)` when it does not — the
/// test set no override (it dropped or never took its guard), or
/// `paths::user_home_dir` does not answer the override (the resolver was
/// bypassed or changed).
///
/// Call it while the fixture's guard is held. It takes no lock on purpose
/// (`GLOBAL_ENV_MUTEX` is not reentrant, and the guard IS the lock). It
/// does not compare against the real home: on Linux `directories` itself
/// reads `$HOME`, which [`home_guard`] fakes, so no in-process oracle can
/// see the real one from inside a guarded test.
#[cfg(any(test, debug_assertions))]
pub fn test_home_override_problem() -> Option<String> {
    let Some(home) = test_home_override() else {
        return Some(format!(
            "{TEST_HOME_ENV} is unset or blank: this fixture resolves a home-derived path \
             with no test home, so on Windows (and in a release build) it reaches the \
             user's REAL home. Take a `state_dir_guard` / `home_guard` first"
        ));
    };
    if crate::paths::user_home_dir().as_ref() != Some(&home) {
        return Some(format!(
            "paths::user_home_dir does not answer {TEST_HOME_ENV}={:?}: the resolver was \
             bypassed or stopped reading the override",
            home
        ));
    }
    None
}

/// The `VCT_STATE_DIR` test-isolation floor, or why it is missing.
///
/// The floor is the `[env] VCT_STATE_DIR` row of
/// `launcher/src-tauri/.cargo/config.toml`: cargo hands every process it
/// starts a repo-local state dir (`<src-tauri>/target/vct-test-state`), so a
/// test that never redirects the variable writes THERE and never to the
/// real `~/.vct`. It reaches the test binaries by the same channel as
/// `RUST_TEST_THREADS`, and nothing else enforces it — which is why each
/// crate pins it with a test: remove the row and this answers `Some`.
///
/// `None` = the floor holds. `Some(reason)` = it does not:
///   * the variable is unset or blank in this test binary (the row is gone,
///     or the binary was not started through cargo);
///   * the value is the real state dir (`<home>/.vct`) or inside it — an
///     exported `VCT_STATE_DIR` aimed at the real install wins over the
///     row (`force = false`), and must be refused here;
///   * a test that ran earlier in this binary left the variable mutated:
///     the value now differs from the one recorded at the first call.
///
/// "Real state dir" is resolved exactly as `paths::vct_root_dir` resolves
/// its fallback WITHOUT a test override (`directories::UserDirs::home_dir`,
/// the known-folder API on Windows), not from `$HOME` and not through
/// `paths::user_home_dir` — so neither a faked `HOME` nor a set
/// [`TEST_HOME_ENV`] can hide the real one. This is the one deliberate
/// direct `UserDirs` call outside the resolver (the lint exempts this file).
#[cfg(any(test, debug_assertions))]
pub fn state_dir_floor_problem() -> Option<String> {
    static FIRST_SEEN: std::sync::OnceLock<Option<OsString>> = std::sync::OnceLock::new();
    let _lock = env_lock();
    let first = FIRST_SEEN.get_or_init(|| std::env::var_os("VCT_STATE_DIR"));
    let now = std::env::var_os("VCT_STATE_DIR");
    if now.as_ref() != first.as_ref() {
        return Some(format!(
            "VCT_STATE_DIR was mutated and not restored: this test binary started with \
             {first:?}, it now reads {now:?}"
        ));
    }
    let Some(raw) = now else {
        return Some(
            "VCT_STATE_DIR is unset in this test binary: the `[env] VCT_STATE_DIR` row \
             of launcher/src-tauri/.cargo/config.toml — the test-isolation floor that \
             keeps `cargo test` off the real ~/.vct — is missing or was not applied"
                .to_string(),
        );
    };
    let text = raw.to_string_lossy();
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return Some(format!(
            "VCT_STATE_DIR is blank ({text:?}) in this test binary: the `[env] \
             VCT_STATE_DIR` row of launcher/src-tauri/.cargo/config.toml — the \
             test-isolation floor that keeps `cargo test` off the real ~/.vct — \
             is missing or was not applied"
        ));
    }
    let floor = PathBuf::from(trimmed);
    if !floor.is_absolute() {
        return Some(format!("VCT_STATE_DIR {trimmed:?} is not an absolute path"));
    }
    let Some(home) = directories::UserDirs::new().map(|d| d.home_dir().to_path_buf()) else {
        return Some(
            "the user's home directory cannot be resolved, so the real ~/.vct that \
             VCT_STATE_DIR must stay clear of is unknown"
                .to_string(),
        );
    };
    let real = home.join(".vct");
    if floor == real || floor.starts_with(&real) {
        return Some(format!(
            "VCT_STATE_DIR {trimmed:?} is the REAL state dir ({}). An exported value \
             wins over the config row; unset it before `cargo test`",
            real.display()
        ));
    }
    None
}

/// The save-and-restore half, on its own so both guards share ONE
/// implementation of "put it back exactly as it was".
///
/// `None` means the variable was UNSET before, and restoring it means
/// unsetting it again — which is the one case the 49 hand-rolled sites
/// collapsed into "always unset".
#[cfg(any(test, debug_assertions))]
struct EnvRestore {
    saved: Vec<(String, Option<OsString>)>,
}

#[cfg(any(test, debug_assertions))]
impl EnvRestore {
    fn capture(names: &[&str]) -> Self {
        Self {
            saved: names
                .iter()
                .map(|k| (k.to_string(), std::env::var_os(k)))
                .collect(),
        }
    }
}

#[cfg(any(test, debug_assertions))]
impl Drop for EnvRestore {
    fn drop(&mut self) {
        // Restore in reverse capture order so a duplicated name in
        // `extra` resolves to the value captured FIRST (the true prior).
        unsafe {
            for (k, prior) in self.saved.iter().rev() {
                match prior {
                    Some(v) => std::env::set_var(k, v),
                    None => std::env::remove_var(k),
                }
            }
        }
    }
}

/// Probe whether Python 3 with `vco_lib` is importable in this environment.
///
/// Used as a skip guard for tests that subprocess into Python
/// (e.g. `refresh_project_env_with_db_re_runs_env_writer`). Returns
/// `true` only if:
///  1. The vco_lib ladder (`python_resolve::resolve_python_for_vco_lib`)
///     answers — the ONE interpreter a `vco_lib` child is spawned with, AND
///  2. `import vco_lib` succeeds in that interpreter.
///
/// Not gated on `cfg(test)` so it's usable from the launcher crate's
/// tests too.
///
/// v0.2.112: this used to spawn a BARE `python3` and never asked the ladder,
/// so on Windows it was always `false` (the bare name is the Microsoft Store
/// stub there) and every test gated on it skipped without saying so.
#[cfg(any(test, debug_assertions))]
pub fn python_env_available() -> bool {
    use crate::process::CommandExt as _;
    let Some(python) = crate::python_resolve::resolve_python_for_vco_lib() else {
        return false;
    };
    let output = std::process::Command::new(python)
        .silent()
        .arg("-c")
        .arg("import vco_lib")
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .output();
    matches!(output, Ok(out) if out.status.success())
}

/// Return `true` if the on-disk launcher DB exists (i.e. the launcher has
/// been run at least once in this environment). Used alongside
/// `python_env_available` to gate integration-level tests that require
/// both an on-disk DB and a working Python env.
#[cfg(any(test, debug_assertions))]
pub fn has_launcher_db() -> bool {
    crate::paths::vct_root_dir().join("launcher.db").exists()
}

#[cfg(test)]
mod tests {
    use super::*;

    // v0.2.97 review R6: these tests used to plant a bogus `VCT_STATE_DIR`
    // (or remove it) OUTSIDE the lock, so every concurrent test in this
    // binary that read `vct_root_dir()` saw the plant — or, after a
    // `remove_var`, the developer's REAL `~/.vct`. Now:
    //
    //   * the prior-value mechanics (set → restored, unset → unset, panic)
    //     are pinned on PRIVATE variable names, planted under `env_lock()`;
    //   * the guards' `VCT_STATE_DIR` handling is pinned against the
    //     BASELINE the harness runs with, read and re-read under the lock
    //     (every mutator restores before it releases, so the baseline is the
    //     value whenever nobody holds the lock).

    fn read_locked(name: &str) -> Option<OsString> {
        let _held = env_lock();
        std::env::var_os(name)
    }

    fn plant(name: &str, value: Option<&str>) {
        let _held = env_lock();
        unsafe {
            match value {
                Some(v) => std::env::set_var(name, v),
                None => std::env::remove_var(name),
            }
        }
    }

    #[test]
    fn with_state_dir_sets_and_restores_var() {
        let baseline = read_locked("VCT_STATE_DIR");
        with_state_dir(|root| {
            let now = std::env::var("VCT_STATE_DIR").unwrap();
            assert_eq!(now, root.to_string_lossy());
        });
        assert_eq!(
            read_locked("VCT_STATE_DIR"),
            baseline,
            "restored to the baseline"
        );
    }

    #[test]
    fn with_env_vars_handles_set_and_unset_pairs() {
        plant("VCT_TEST_FOO", Some("before"));
        plant("VCT_TEST_BAR", None);
        with_env_vars(
            &[
                ("VCT_TEST_FOO", Some("during")),
                ("VCT_TEST_BAR", Some("only-set-here")),
            ],
            || {
                assert_eq!(std::env::var("VCT_TEST_FOO").unwrap(), "during");
                assert_eq!(std::env::var("VCT_TEST_BAR").unwrap(), "only-set-here");
            },
        );
        assert_eq!(
            read_locked("VCT_TEST_FOO").as_deref(),
            Some(std::ffi::OsStr::new("before"))
        );
        assert!(read_locked("VCT_TEST_BAR").is_none());
        plant("VCT_TEST_FOO", None);
    }

    #[test]
    fn state_dir_guard_points_at_its_scratch_dir_and_restores_the_baseline() {
        let baseline = read_locked("VCT_STATE_DIR");
        {
            let g = state_dir_guard();
            assert_eq!(
                std::env::var("VCT_STATE_DIR").unwrap(),
                g.path().to_string_lossy(),
                "the guard must point the var at its own scratch dir"
            );
            assert!(g.path().is_dir(), "scratch dir must exist while held");
        }
        assert_eq!(
            read_locked("VCT_STATE_DIR"),
            baseline,
            "the PRIOR value must come back"
        );
    }

    /// The regression this whole module exists for: when a var was UNSET
    /// before, restoring means unsetting — and when it was SET before (an
    /// outer redirect), restoring means putting THAT back. The 49
    /// hand-rolled sites only ever did the first. Pinned on the shared
    /// restore (`EnvRestore`, which every guard uses) with private names.
    #[test]
    fn a_guard_restores_a_prior_value_and_an_unset_var_to_unset() {
        plant("VCT_TEST_RESTORE_SET", Some("outer"));
        plant("VCT_TEST_RESTORE_UNSET", None);
        {
            let _g = state_dir_guard_with(&[
                ("VCT_TEST_RESTORE_SET", Some("inner")),
                ("VCT_TEST_RESTORE_UNSET", Some("inner")),
            ]);
        }
        assert_eq!(
            read_locked("VCT_TEST_RESTORE_SET").as_deref(),
            Some(std::ffi::OsStr::new("outer")),
            "the PRIOR value must come back — not an unset"
        );
        assert!(
            read_locked("VCT_TEST_RESTORE_UNSET").is_none(),
            "an unset var is restored to unset"
        );
        plant("VCT_TEST_RESTORE_SET", None);
    }

    #[test]
    fn state_dir_guard_restores_on_panic() {
        let baseline = read_locked("VCT_STATE_DIR");
        plant("VCT_TEST_PANIC_EXTRA", Some("before-guard-panic"));
        let caught = std::panic::catch_unwind(|| {
            let _g = state_dir_guard_with(&[("VCT_TEST_PANIC_EXTRA", Some("during"))]);
            panic!("intentional");
        });
        assert!(caught.is_err(), "panic must propagate");
        assert_eq!(
            read_locked("VCT_STATE_DIR"),
            baseline,
            "Drop restores during unwind"
        );
        assert_eq!(
            read_locked("VCT_TEST_PANIC_EXTRA").as_deref(),
            Some(std::ffi::OsStr::new("before-guard-panic"))
        );
        plant("VCT_TEST_PANIC_EXTRA", None);
    }

    #[test]
    fn state_dir_guard_with_applies_and_restores_extra_vars() {
        plant("VCT_TEST_EXTRA_KEEP", Some("outer"));
        plant("VCT_TEST_EXTRA_NEW", None);
        {
            let g = state_dir_guard_with(&[
                ("VCT_TEST_EXTRA_KEEP", Some("inner")),
                ("VCT_TEST_EXTRA_NEW", Some("only-here")),
            ]);
            assert!(g.path().is_dir());
            assert_eq!(std::env::var("VCT_TEST_EXTRA_KEEP").unwrap(), "inner");
            assert_eq!(std::env::var("VCT_TEST_EXTRA_NEW").unwrap(), "only-here");
        }
        assert_eq!(
            read_locked("VCT_TEST_EXTRA_KEEP").as_deref(),
            Some(std::ffi::OsStr::new("outer"))
        );
        assert!(read_locked("VCT_TEST_EXTRA_NEW").is_none());
        plant("VCT_TEST_EXTRA_KEEP", None);
    }

    /// `extra` may carry `None` to UNSET a var for the duration.
    #[test]
    fn state_dir_guard_with_can_unset_a_var_for_the_duration() {
        plant("VCT_TEST_EXTRA_UNSET_ME", Some("present"));
        {
            let _g = state_dir_guard_with(&[("VCT_TEST_EXTRA_UNSET_ME", None)]);
            assert!(std::env::var_os("VCT_TEST_EXTRA_UNSET_ME").is_none());
        }
        assert_eq!(
            read_locked("VCT_TEST_EXTRA_UNSET_ME").as_deref(),
            Some(std::ffi::OsStr::new("present")),
            "an unset-for-the-duration var must come back"
        );
        plant("VCT_TEST_EXTRA_UNSET_ME", None);
    }

    #[test]
    fn env_guard_restores_set_and_unset_pairs() {
        plant("VCT_TEST_GUARD_FOO", Some("before"));
        plant("VCT_TEST_GUARD_BAR", None);
        {
            let _g = env_guard(&[
                ("VCT_TEST_GUARD_FOO", Some("during")),
                ("VCT_TEST_GUARD_BAR", Some("only-set-here")),
            ]);
            assert_eq!(std::env::var("VCT_TEST_GUARD_FOO").unwrap(), "during");
            assert_eq!(
                std::env::var("VCT_TEST_GUARD_BAR").unwrap(),
                "only-set-here"
            );
        }
        assert_eq!(
            read_locked("VCT_TEST_GUARD_FOO").as_deref(),
            Some(std::ffi::OsStr::new("before"))
        );
        assert!(read_locked("VCT_TEST_GUARD_BAR").is_none());
        plant("VCT_TEST_GUARD_FOO", None);
    }

    #[test]
    fn with_state_dir_restores_env_after_panic() {
        // If `f` panics, the guard's Drop still restores the prior env state
        // during the unwind. Without that, a panicking test would leak state
        // into the next test.
        let baseline = read_locked("VCT_STATE_DIR");
        let caught = std::panic::catch_unwind(|| {
            with_state_dir(|_| panic!("intentional"));
        });
        assert!(caught.is_err(), "panic should propagate");
        assert_eq!(
            read_locked("VCT_STATE_DIR"),
            baseline,
            "env restored even after panic"
        );
    }

    /// v0.2.112: a state-dir guard makes its scratch dir the test's HOME
    /// too — on every OS — and puts the override back afterwards. This is
    /// what keeps the many tests that already redirect `VCT_STATE_DIR` off
    /// the real `~/.claude.json` / `~/.claude/settings.json` on Windows,
    /// where a faked `$HOME` steers nothing.
    #[test]
    fn a_state_dir_guard_makes_its_scratch_dir_the_test_home() {
        let baseline = read_locked(TEST_HOME_ENV);
        {
            let g = state_dir_guard();
            assert_eq!(std::env::var_os(TEST_HOME_ENV), Some(g.path().as_os_str().to_os_string()));
            assert_eq!(crate::paths::user_home_dir(), Some(g.path().to_path_buf()));
            assert_eq!(test_home_override_problem(), None, "the pin must hold under the guard");
        }
        assert_eq!(
            read_locked(TEST_HOME_ENV),
            baseline,
            "the PRIOR value of the test home must come back"
        );
    }

    /// `home_guard` steers the resolver AND `HOME`, restores both, and a
    /// prior value of each (set, or unset) comes back exactly.
    #[test]
    fn home_guard_sets_the_override_and_home_and_restores_both() {
        let prior_home = read_locked("HOME");
        let baseline = read_locked(TEST_HOME_ENV);
        let scratch = tempfile::tempdir().unwrap();
        {
            let _g = home_guard(scratch.path());
            assert_eq!(std::env::var_os("HOME"), Some(scratch.path().as_os_str().to_os_string()));
            assert_eq!(crate::paths::user_home_dir(), Some(scratch.path().to_path_buf()));
            assert_eq!(test_home_override_problem(), None);
        }
        assert_eq!(read_locked("HOME"), prior_home, "HOME restored");
        assert_eq!(read_locked(TEST_HOME_ENV), baseline, "override restored");
    }

    /// `extra` of a state-dir guard may still override the home on purpose.
    #[test]
    fn state_dir_guard_with_can_point_the_home_elsewhere() {
        let _g = state_dir_guard_with(&[(TEST_HOME_ENV, Some("/elsewhere-home"))]);
        assert_eq!(
            crate::paths::user_home_dir(),
            Some(PathBuf::from("/elsewhere-home"))
        );
        assert_eq!(std::env::var("VCT_STATE_DIR").unwrap(), _g.path().to_string_lossy());
    }

    /// The PIN fails when no override is set (the fixture dropped or never
    /// took its guard). The other way — a resolver that ignores the override —
    /// is pinned by `paths::tests::user_home_dir_answers_the_test_override`
    /// and by `tests/state_dir_env_lint.rs`.
    #[test]
    fn the_test_home_pin_fails_without_a_guard() {
        let baseline = read_locked(TEST_HOME_ENV);
        plant(TEST_HOME_ENV, None);
        let unguarded = {
            let _held = env_lock();
            test_home_override_problem()
        };
        assert!(
            unguarded
                .as_deref()
                .is_some_and(|p| p.contains(TEST_HOME_ENV) && p.contains("Take a")),
            "no override must be a problem, got {unguarded:?}"
        );
        plant(
            TEST_HOME_ENV,
            baseline.as_deref().and_then(|v| v.to_str()),
        );
    }

    /// `env_lock` is the lock the guards take: while a test holds it, a
    /// guard on another thread waits.
    fn take_a_guard_then_signal(tx: std::sync::mpsc::Sender<()>) {
        let _g = env_guard(&[("VCT_TEST_LOCK_PROBE", Some("x"))]);
        tx.send(()).unwrap();
    }

    #[test]
    fn env_lock_is_the_lock_the_guards_take() {
        let held = env_lock();
        let (tx, rx) = std::sync::mpsc::channel();
        // On ANOTHER thread — taking a guard on this one would deadlock.
        let waiter = std::thread::spawn(move || take_a_guard_then_signal(tx));
        assert!(
            rx.recv_timeout(std::time::Duration::from_millis(200))
                .is_err(),
            "a guard must not proceed while env_lock() is held"
        );
        drop(held);
        rx.recv_timeout(std::time::Duration::from_secs(10))
            .expect("the guard proceeds once released");
        waiter.join().unwrap();
        assert!(read_locked("VCT_TEST_LOCK_PROBE").is_none());
    }
}

/// v0.2.111 NETX: the local model server's test API key. Every test in a
/// process that drives a key-gated fake server installs THIS key (one file
/// per process, created once) — `local_models_key`'s path is process-global,
/// so two different test keys would race. Returns the key the fake must
/// demand.
pub fn install_local_models_test_key() -> &'static str {
    const KEY: &str = "netx-test-key-0123456789abcdefghijklmnopqrstuv"; // vco-secret-scan: test-placeholder
    static DIR: std::sync::OnceLock<tempfile::TempDir> = std::sync::OnceLock::new();
    let dir = DIR.get_or_init(|| {
        let dir = tempfile::tempdir().expect("tempdir for the local model server test key");
        std::fs::write(dir.path().join("local-models.key"), format!("{KEY}\n"))
            .expect("write the local model server test key");
        dir
    });
    crate::services::local_models_key::set_key_path(dir.path().join("local-models.key"));
    KEY
}
