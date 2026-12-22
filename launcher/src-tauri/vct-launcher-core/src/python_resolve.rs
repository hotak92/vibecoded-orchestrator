//! Shared Python-interpreter resolution for `vco_lib` / analyzer spawns.
//!
//! Before v0.2.77 this "RT-4 ladder" was copy-pasted four times across the
//! launcher command layer, each copy drifting:
//!
//!   - `commands::projects_v2::resolve_python_for_vco_lib_local` — the most
//!     complete: `$VCT_VENV` → `$VCT_INSTALL_ROOT`×2 → exe-walk ≤ MAX_WALK_LEVELS → PATH.
//!   - `commands::codegraph_reanalyze::resolve_python_for_analyzer` — exe-walk
//!     ONLY (missing the `$VCT_VENV` / `$VCT_INSTALL_ROOT` tiers). A project
//!     without its own `.venv` therefore fell straight to a system `python3`
//!     that can't `import weaviate`, so codegraph re-analysis spawned with a
//!     broken interpreter.
//!   - `commands::embedding_catalog::resolve_python_for_vco_lib` — exe-walk +
//!     PATH.
//!   - `commands::embedding_enrichment::resolve_python_for_vco_lib` — exe-walk
//!     + PATH (module retired in v0.2.102 W6-J with its command).
//!
//! Consolidating to one home (the "search before you add, extract before you
//! duplicate" rule) means the missing-tiers bug in `codegraph_reanalyze` is
//! fixed for free: every call-site now walks the full ladder.
//!
//! ## The ladder (canonical order)
//!
//!   1. `$VCT_VENV` — explicit override. May point at a venv DIR or straight
//!      at the interpreter binary; both shapes are honoured.
//!   2/3. `$VCT_INSTALL_ROOT`, then `$VCT_ORCHESTRATOR_ROOT` — the
//!      orchestrator clone root. Each probes `<root>/.venv` then
//!      `<root>/claude_mcp_servers/.venv`.
//!   4. Walk up from `current_exe()` (≤ `install_root::MAX_WALK_LEVELS` hops) probing the same two venv
//!      layouts — covers launcher-binary runs where neither env var is set.
//!   5. NOTHING. `None` — v0.2.94 removed the bare-PATH rung: it made every
//!      caller's `ok_or_else(...)` unreachable while handing back a name that
//!      on a PEP-668 machine cannot `import weaviate`. A caller that wants a
//!      deliberate fallback names it via `resolve_python_for_vco_lib_or`.
//!
//! Each venv layout is probed for `bin/python`, `bin/python3` (POSIX) and
//! `Scripts/python.exe` (Windows) so a single call works cross-OS.
//!
//! This module is pure `std` (no tauri, no tokio) so it lives in
//! `vct-launcher-core` and is shared by both the launcher GUI binary and any
//! other consumer without dragging heavy deps.
//!
//! ## Cross-language pin (v0.2.94)
//!
//! **MUST MATCH `vco_lib/python_exe.py`** — the Python half of this same
//! ladder. It is a C-tier mirror and justified as one: this side has to find a
//! Python interpreter BEFORE it can ask Python anything, which is the single
//! shape A-tier (call the one implementation via a subprocess) cannot cover.
//! Only the DATA is duplicated — the env-var names, the venv layouts, and the
//! interpreter file names below — and
//! `tests/test_v0294_python_exe_parity.py` extracts all three from THIS FILE
//! and asserts them against the Python constants, so the two cannot drift.
//!
//! The 2026-09-09 field defect is why the pin exists: the launcher's bundle
//! path was NOT using this ladder (it spawned `python -m vco_lib.project_init
//! install-bundle --update` under `detect_system()`'s bare PATH probe), so
//! every detached child of that update died on `ModuleNotFoundError: No module
//! named 'vco_lib'`. `system.python_cmd` is BOOTSTRAP python — correct for the
//! first-install flow, which runs before any venv exists — and is never the
//! answer for a process that imports our own package.
//!
//! ## Bootstrap interpreters (v0.2.112)
//!
//! The OTHER need, kept apart on purpose: a child that needs only the
//! standard library (`install.py`, which is self-contained). There a system
//! interpreter is legitimate — but it must be a REAL one. On a fresh Windows
//! 11 the bare `python` and `python3` on PATH are Microsoft Store stubs
//! (`%LOCALAPPDATA%\Microsoft\WindowsApps\`): they print the Store message
//! and exit 9009, and never run Python. So a bootstrap interpreter is not
//! "a name from PATH" but a PROBED answer, and [`bootstrap_python`] is its
//! one home: each candidate of the table below is run once, and only one that
//! exits 0 and reports version >= 3.11 is accepted. The result is always an
//! ABSOLUTE path to a real interpreter file or `None`.
//!
//!   * Windows: `py -3` (the python.org launcher, pinned to Python 3 — bare
//!     `py` starts the DEFAULT Python), then `python`, then `python3`.
//!   * POSIX: `python3.13`, `python3.12`, `python3.11`, `python3`, `python`
//!     (the version-suffixed names first: a Linux box with ONLY `python3.13`
//!     and no `python3` alias — Fedora, some Arch derivatives — must still
//!     be found; v0.2.53 NEW-3).
//!
//! The POSIX list MUST ALSO MATCH `install.sh` (`find_python`) and
//! `install.ps1` (`Find-Python`) — a C-tier mirror for the same reason as
//! above (both run before any interpreter or launcher exists) — and is locked
//! by `tests/test_python_candidate_parity.py`. The Windows half is pinned
//! against `vco_lib/python_exe.py` by `tests/test_v0294_python_exe_parity.py`.
//!
//! NO spawn site hands out a bare program name, for either need: a `vco_lib`
//! spawn asks [`resolve_python_for_vco_lib`] and refuses on `None`, a
//! stdlib-only spawn asks [`bootstrap_python`].

use crate::process::CommandExt as _;
use std::ffi::OsStr;
use std::path::{Path, PathBuf};

/// Probe the two known venv layouts under `root` for a python interpreter.
///
/// Returns the first existing `bin/python` / `bin/python3` /
/// `Scripts/python.exe` under `<root>/.venv` or
/// `<root>/claude_mcp_servers/.venv`.
///
/// Public since v0.2.112: it is also the project-local half of
/// [`python_for_project`] (a project folder probed for the same two layouts).
pub fn venv_in(root: &Path) -> Option<PathBuf> {
    for layout in [
        root.join(".venv"),
        root.join("claude_mcp_servers").join(".venv"),
    ] {
        for candidate in [
            layout.join("bin").join("python"),
            layout.join("bin").join("python3"),
            layout.join("Scripts").join("python.exe"),
        ] {
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    None
}

/// Resolve a Python interpreter capable of running `vco_lib` / the code-graph
/// analyzer, walking the canonical RT-4 ladder documented at module level.
///
/// Returns `None` when NO tier qualifies. That is the answer, not a gap: a
/// caller that cannot get a vco_lib-capable interpreter must say so rather
/// than spawn one that will fail on `import vco_lib` in a log nobody reads.
/// The reference call-pattern is therefore a refusal:
///
/// ```ignore
/// let Some(py) = resolve_python_for_vco_lib() else {
///     return Err("no Python environment with VCO's dependencies …".into());
/// };
/// ```
/// `String`-returning convenience wrapper over [`resolve_python_for_vco_lib`].
///
/// Several launcher-side deferral emitters (`storage_ux`,
/// `chunker_revision_deferral`, `git_user_editable_merge`, `projects_v2`
/// rename, `module_updates`) historically each carried their own PATH-only
/// `pick_python` copy that returned a `String` interpreter path. Those copies
/// resolved ONLY from `$PATH` — a strictly WEAKER resolution than the RT-4
/// ladder: on a machine whose PATH `python3` is a PEP-668 system interpreter
/// without `vco_lib`/`weaviate` importable, the deferral `-c` snippet
/// (`import ...vco_lib.deferral_report`) would fail and the deferral silently
/// go unwritten. Routing them through the full ladder makes the emitter pick
/// the orchestrator venv (which HAS `vco_lib`) first, falling back to PATH only
/// as the last resort — the intended behaviour upgrade.
///
/// Returns `None` when no tier qualifies (v0.2.94: the underlying resolver no
/// longer ends in a PATH rung, so this is now a REACHABLE answer — which is
/// what the `is_none()` guards at the deferral call-sites were always written
/// for).
pub fn resolve_python_for_vco_lib_str() -> Option<String> {
    resolve_python_for_vco_lib().map(|p| p.to_string_lossy().to_string())
}

/// v0.2.94: THE program for a `python -m vco_lib.*` spawn, with the caller's
/// own last-resort fallback (in the launcher: `system.python_cmd`).
///
/// One home for the `resolve_python_for_vco_lib().unwrap_or_else(|| PathBuf::
/// from(&system.python_cmd))` idiom, which had been written out six times in
/// `commands/projects_v2.rs` alone — while three OTHER spawns in the same file
/// (the bundle update among them) still used the bare fallback directly. That
/// asymmetry is the 2026-09-09 field defect: a convention that must be
/// REMEMBERED at each call-site is a convention some call-site will forget.
///
/// Who still takes a fallback (v0.2.112): only `projects_v2::
/// vco_lib_python_or(&system.python_cmd)` — the install-pipeline
/// `vco_lib.project_init` spawns that run with the orchestrator root as their
/// working directory. Every other spawn REFUSES on `None` (see the doc on
/// [`resolve_python_for_vco_lib`]).
///
/// The fallback is the CALLER'S answer, and two things hold of it here:
///
/// * it is never a bare program name: the caller passes an ABSOLUTE path to
///   a real interpreter (`system.python_cmd` is what [`bootstrap_python`]
///   answered) or an EMPTY string when no real interpreter exists, which
///   makes the spawn fail where the caller reports it;
/// * it does NOT promise the interpreter can `import vco_lib`. A system
///   interpreter reaches that package only through its working directory, so
///   this is a degraded-install path, never the shape to copy for a new spawn.
pub fn resolve_python_for_vco_lib_or(fallback: &str) -> PathBuf {
    resolve_python_for_vco_lib().unwrap_or_else(|| PathBuf::from(fallback))
}

pub fn resolve_python_for_vco_lib() -> Option<PathBuf> {
    // 1. $VCT_VENV — explicit override. Accept both "venv dir" and
    //    "interpreter binary path" shapes.
    if let Ok(v) = std::env::var("VCT_VENV") {
        let base = Path::new(&v);
        for candidate in [
            base.join("bin").join("python"),
            base.join("bin").join("python3"),
            base.join("Scripts").join("python.exe"),
        ] {
            if candidate.is_file() {
                return Some(candidate);
            }
        }
        // $VCT_VENV may itself be the interpreter binary (not a venv dir).
        if base.is_file() {
            return Some(base.to_path_buf());
        }
    }

    // 2 + 3. The orchestrator clone root, from either env var, in the same
    // order `vco_lib/python_exe.py::INSTALL_ROOT_ENV_VARS` uses.
    //
    // v0.2.94 review item 2b: this side read only `VCT_INSTALL_ROOT`, so a
    // process with a valid `VCT_ORCHESTRATOR_ROOT` and no `VCT_INSTALL_ROOT`
    // (the shape hooks, `project_move` and `boot_service` publish) resolved
    // differently here than in the Python half of the SAME ladder. All four
    // ladders now read the same three env vars.
    for var in ["VCT_INSTALL_ROOT", "VCT_ORCHESTRATOR_ROOT"] {
        if let Ok(root) = std::env::var(var) {
            if let Some(p) = venv_in(Path::new(&root)) {
                return Some(p);
            }
        }
    }

    // 4. Walk up from current_exe — covers launcher-binary runs.
    if let Ok(exe) = std::env::current_exe() {
        if let Some(parent) = exe.parent() {
            let mut cur = parent.to_path_buf();
            for _ in 0..crate::services::install_root::MAX_WALK_LEVELS {
                if let Some(p) = venv_in(&cur) {
                    return Some(p);
                }
                if !cur.pop() {
                    break;
                }
            }
        }
    }

    // NO PATH FALLBACK (v0.2.94 review item 2c).
    //
    // This used to end in `Some("python3")`, which made every `ok_or_else(...)`
    // on the calling side dead code: a caller asking "did the ladder find a
    // vco_lib-capable interpreter?" was always told yes, and the answer was a
    // bare name that on a PEP-668 machine cannot `import weaviate` — the exact
    // 2026-09-09 field shape, one layer up. `None` means "no qualifying
    // interpreter"; a caller that genuinely wants a deliberate fallback asks
    // for one BY NAME via `resolve_python_for_vco_lib_or`.
    None
}

/// The interpreter for a `python -m vco_lib.*` child run on behalf of
/// `folder`: the folder's own two venv layouts first, then the vco_lib ladder
/// ([`resolve_python_for_vco_lib`]). `None` when neither answers — and that
/// is the answer: the caller refuses with a clear message. There is NO bare
/// program name at the end of this, on any OS (until v0.2.112 this ended in a
/// bare `python.exe` / `python3`, which on a fresh Windows 11 is the
/// Microsoft Store stub).
pub fn python_for_project(folder: &Path) -> Option<PathBuf> {
    python_for_project_with(folder, resolve_python_for_vco_lib)
}

/// [`python_for_project`] with the ladder's answer injected, so the decision
/// is testable without touching the process environment.
pub fn python_for_project_with(
    folder: &Path,
    vco_lib_ladder: impl FnOnce() -> Option<PathBuf>,
) -> Option<PathBuf> {
    venv_in(folder).or_else(vco_lib_ladder)
}

// ── Bootstrap interpreters: a REAL system Python for stdlib-only spawns ───

/// One candidate of the bootstrap table: the program as typed on a command
/// line, and the arguments that must precede the caller's own (`py -3`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BootstrapCandidate {
    pub program: &'static str,
    pub leading_args: &'static [&'static str],
}

const fn candidate(
    program: &'static str,
    leading_args: &'static [&'static str],
) -> BootstrapCandidate {
    BootstrapCandidate {
        program,
        leading_args,
    }
}

/// Windows, in probe order. MUST MATCH
/// `vco_lib/python_exe.py::WINDOWS_BOOTSTRAP_CANDIDATES`
/// (`tests/test_v0294_python_exe_parity.py`). `py` is asked for Python 3:
/// bare `py` starts the machine's DEFAULT Python.
pub const BOOTSTRAP_CANDIDATES_WINDOWS: &[BootstrapCandidate] = &[
    candidate("py", &["-3"]),
    candidate("python", &[]),
    candidate("python3", &[]),
];

/// POSIX, in probe order. MUST MATCH `vco_lib/python_exe.py::
/// POSIX_BOOTSTRAP_CANDIDATES`, `install.sh` (`find_python`) and `install.ps1`
/// (`Find-Python`).
pub const BOOTSTRAP_CANDIDATES_POSIX: &[BootstrapCandidate] = &[
    candidate("python3.13", &[]),
    candidate("python3.12", &[]),
    candidate("python3.11", &[]),
    candidate("python3", &[]),
    candidate("python", &[]),
];

/// The file names probed for a candidate in each PATH directory, on EVERY
/// OS (the same reasoning as the venv interpreter names: the Windows shape
/// stays testable from POSIX).
pub const BOOTSTRAP_FILE_SUFFIXES: &[&str] = &["", ".exe"];

/// The lowest version a bootstrap interpreter may report: `(major, minor)`.
pub const BOOTSTRAP_MIN_VERSION: (u32, u32) = (3, 11);

/// THE probe, written once. Line 1 of stdout is `major.minor.micro`; line 2 is
/// the interpreter's own absolute path (`sys.executable`), which is how
/// `py -3` reports the interpreter it starts.
pub const BOOTSTRAP_PROBE: &str = "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}'); print(sys.executable)";

/// A bootstrap interpreter that passed the probe.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BootstrapPython {
    /// Absolute path of the interpreter file to hand `Command::new`.
    pub exe: PathBuf,
    /// `major.minor.micro`, as the interpreter reported it.
    pub version: String,
}

/// This OS's bootstrap table.
pub fn bootstrap_candidates() -> &'static [BootstrapCandidate] {
    if cfg!(windows) {
        BOOTSTRAP_CANDIDATES_WINDOWS
    } else {
        BOOTSTRAP_CANDIDATES_POSIX
    }
}

/// A REAL system interpreter for a stdlib-only child, searched on this
/// process's `PATH`; `None` when none exists. See the module doc.
pub fn bootstrap_python() -> Option<PathBuf> {
    bootstrap_python_with_version().map(|found| found.exe)
}

/// [`bootstrap_python`], also returning the version it reported.
pub fn bootstrap_python_with_version() -> Option<BootstrapPython> {
    // The process PATH is read in ONE place (`paths::lookup_path`, injectable
    // per thread); this module only decides over the value it is handed.
    bootstrap_python_in(
        bootstrap_candidates(),
        crate::paths::lookup_path().as_deref(),
    )
}

/// The decision, with the table and the lookup PATH injectable (tests pass
/// their own, so no process-env lock is needed).
///
/// A candidate is looked up in every PATH directory in turn and, for each
/// file found, probed once: `<file> [leading_args] -c <BOOTSTRAP_PROBE>`. It
/// is accepted only when that exits 0, reports a version >=
/// [`BOOTSTRAP_MIN_VERSION`] and names its own interpreter — so a Microsoft
/// Store stub (Store text, exit 9009) is rejected by construction, as is a
/// Python below the floor or anything that prints no version.
pub fn bootstrap_python_in(
    candidates: &[BootstrapCandidate],
    lookup_path: Option<&OsStr>,
) -> Option<BootstrapPython> {
    let lookup_path = lookup_path?;
    for cand in candidates {
        for dir in std::env::split_paths(lookup_path) {
            let Some(dir) = absolute_dir(&dir) else {
                continue;
            };
            for suffix in BOOTSTRAP_FILE_SUFFIXES {
                let file = dir.join(format!("{}{}", cand.program, suffix));
                if file.is_file() {
                    if let Some(found) = probe_bootstrap(&file, cand.leading_args) {
                        return Some(found);
                    }
                    break;
                }
            }
        }
    }
    None
}

/// `dir` as an absolute path (an empty or relative PATH entry is relative to
/// the current directory), or `None` when that cannot be known.
fn absolute_dir(dir: &Path) -> Option<PathBuf> {
    if dir.is_absolute() {
        return Some(dir.to_path_buf());
    }
    let dir = if dir.as_os_str().is_empty() {
        Path::new(".")
    } else {
        dir
    };
    let cwd = std::env::current_dir().ok()?;
    Some(cwd.join(dir))
}

/// Run THE probe on `file`; `None` when it is not a real interpreter >= the
/// floor. No console window on Windows (`.silent()`).
fn probe_bootstrap(file: &Path, leading_args: &[&str]) -> Option<BootstrapPython> {
    let output = std::process::Command::new(file)
        .silent()
        .args(leading_args)
        .args(["-c", BOOTSTRAP_PROBE])
        .stdin(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    let stdout = String::from_utf8_lossy(&output.stdout);
    let mut lines = stdout.lines().map(str::trim);
    let version = lines.next()?;
    if !version_meets_floor(version) {
        return None;
    }
    // `py -3` is a launcher: the interpreter is the one it NAMES. A candidate
    // run directly may be returned as the file that ran.
    let named = Path::new(lines.next().unwrap_or(""));
    let exe = if named.is_absolute() && named.is_file() {
        named.to_path_buf()
    } else if named.as_os_str().is_empty() && leading_args.is_empty() {
        file.to_path_buf()
    } else {
        return None;
    };
    Some(BootstrapPython {
        exe,
        version: version.to_string(),
    })
}

/// The exact rule `detect_python` has always applied: the first two
/// dot-separated numbers, `major >= 3 && minor >= the floor's minor`.
fn version_meets_floor(version: &str) -> bool {
    let parts: Vec<&str> = version.split('.').collect();
    if parts.len() < 2 {
        return false;
    }
    let major: u32 = parts[0].parse().unwrap_or(0);
    let minor: u32 = parts[1].parse().unwrap_or(0);
    major >= BOOTSTRAP_MIN_VERSION.0 && minor >= BOOTSTRAP_MIN_VERSION.1
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    // Env-var mutation is process-global; these tests hold THE env lock
    // (`test_env::env_lock`) so no test in the binary sees another's
    // $VCT_VENV / $VCT_INSTALL_ROOT. v0.2.97 review R6: a module-private
    // mutex of the same name ordered only this module's tests.
    use crate::test_env::env_lock;

    fn tmpdir(label: &str) -> PathBuf {
        let p = std::env::temp_dir().join(format!(
            "vct-pyresolve-{}-{}-{}",
            label,
            std::process::id(),
            // cheap unique suffix without pulling uuid into core
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0),
        ));
        fs::create_dir_all(&p).unwrap();
        p
    }

    /// Create a fake venv python under `<root>/.venv/bin/python` (POSIX
    /// layout — the test binary runs on the host OS; on Windows CI the
    /// exe-walk/PATH tiers still exercise the same code, and this specific
    /// test is POSIX-gated).
    #[cfg(unix)]
    fn make_venv(root: &Path) -> PathBuf {
        let bin = root.join(".venv").join("bin");
        fs::create_dir_all(&bin).unwrap();
        let py = bin.join("python");
        fs::write(&py, b"#!/bin/sh\nexit 0\n").unwrap();
        use std::os::unix::fs::PermissionsExt;
        let mut perms = fs::metadata(&py).unwrap().permissions();
        perms.set_mode(0o755);
        fs::set_permissions(&py, perms).unwrap();
        py
    }

    #[cfg(unix)]
    #[test]
    fn vct_venv_override_wins() {
        let _g = env_lock();
        let d = tmpdir("override");
        // $VCT_VENV points at the venv DIR.
        let bin = d.join("bin");
        fs::create_dir_all(&bin).unwrap();
        let py = bin.join("python");
        fs::write(&py, b"x").unwrap();

        let saved = std::env::var_os("VCT_VENV");
        let saved_root = std::env::var_os("VCT_INSTALL_ROOT");
        unsafe {
            std::env::set_var("VCT_VENV", &d);
            std::env::remove_var("VCT_INSTALL_ROOT");
        }
        let resolved = resolve_python_for_vco_lib();
        // restore
        unsafe {
            match saved {
                Some(v) => std::env::set_var("VCT_VENV", v),
                None => std::env::remove_var("VCT_VENV"),
            }
            if let Some(v) = saved_root {
                std::env::set_var("VCT_INSTALL_ROOT", v);
            }
        }
        assert_eq!(resolved, Some(py));
    }

    #[cfg(unix)]
    #[test]
    fn install_root_venv_resolves() {
        let _g = env_lock();
        let d = tmpdir("root");
        let py = make_venv(&d);

        let saved_venv = std::env::var_os("VCT_VENV");
        let saved_root = std::env::var_os("VCT_INSTALL_ROOT");
        unsafe {
            std::env::remove_var("VCT_VENV");
            std::env::set_var("VCT_INSTALL_ROOT", &d);
        }
        let resolved = resolve_python_for_vco_lib();
        unsafe {
            if let Some(v) = saved_venv {
                std::env::set_var("VCT_VENV", v);
            }
            match saved_root {
                Some(v) => std::env::set_var("VCT_INSTALL_ROOT", v),
                None => std::env::remove_var("VCT_INSTALL_ROOT"),
            }
        }
        assert_eq!(resolved, Some(py));
    }

    /// v0.2.94 review item 2c: the ladder no longer invents an answer.
    ///
    /// Pointing every env tier at a venv-less directory used to yield
    /// `Some("python3")`, which made each caller's `ok_or_else(...)` /
    /// `is_none()` guard unreachable and handed back a name that on a PEP-668
    /// machine cannot `import weaviate`. The exe-walk tier can still resolve a
    /// real venv on a dev box, so this asserts what is invariant: whatever
    /// comes back is a real interpreter FILE, never a bare program name.
    #[test]
    fn never_returns_a_bare_program_name() {
        let _g = env_lock();
        let d = tmpdir("nofallback");
        let saved_venv = std::env::var_os("VCT_VENV");
        let saved_root = std::env::var_os("VCT_INSTALL_ROOT");
        let saved_orch = std::env::var_os("VCT_ORCHESTRATOR_ROOT");
        unsafe {
            std::env::set_var("VCT_VENV", &d);
            std::env::set_var("VCT_INSTALL_ROOT", &d);
            std::env::set_var("VCT_ORCHESTRATOR_ROOT", &d);
        }
        let resolved = resolve_python_for_vco_lib();
        unsafe {
            match saved_venv {
                Some(v) => std::env::set_var("VCT_VENV", v),
                None => std::env::remove_var("VCT_VENV"),
            }
            match saved_root {
                Some(v) => std::env::set_var("VCT_INSTALL_ROOT", v),
                None => std::env::remove_var("VCT_INSTALL_ROOT"),
            }
            match saved_orch {
                Some(v) => std::env::set_var("VCT_ORCHESTRATOR_ROOT", v),
                None => std::env::remove_var("VCT_ORCHESTRATOR_ROOT"),
            }
        }
        if let Some(p) = resolved {
            assert!(
                p.is_file(),
                "the ladder may only return a real interpreter file; got {p:?}"
            );
            assert!(
                p.components().count() > 1,
                "a bare program name is not a resolution; got {p:?}"
            );
        }
    }

    /// The SECOND install-root env var resolves too (parity with
    /// `python_exe.INSTALL_ROOT_ENV_VARS`, whose order this mirrors).
    #[cfg(unix)]
    #[test]
    fn orchestrator_root_env_var_resolves() {
        let _g = env_lock();
        let d = tmpdir("orchroot");
        let py = make_venv(&d);

        let saved_venv = std::env::var_os("VCT_VENV");
        let saved_root = std::env::var_os("VCT_INSTALL_ROOT");
        let saved_orch = std::env::var_os("VCT_ORCHESTRATOR_ROOT");
        unsafe {
            std::env::remove_var("VCT_VENV");
            std::env::remove_var("VCT_INSTALL_ROOT");
            std::env::set_var("VCT_ORCHESTRATOR_ROOT", &d);
        }
        let resolved = resolve_python_for_vco_lib();
        unsafe {
            if let Some(v) = saved_venv {
                std::env::set_var("VCT_VENV", v);
            }
            if let Some(v) = saved_root {
                std::env::set_var("VCT_INSTALL_ROOT", v);
            }
            match saved_orch {
                Some(v) => std::env::set_var("VCT_ORCHESTRATOR_ROOT", v),
                None => std::env::remove_var("VCT_ORCHESTRATOR_ROOT"),
            }
        }
        assert_eq!(resolved, Some(py));
    }

    // ── Bootstrap interpreters (v0.2.112) ────────────────────────────────
    //
    // The fixtures are `#!/bin/sh` files, so the spawning tests are POSIX-only
    // (repo convention for a POSIX-shaped fixture). The lookup PATH is a
    // PARAMETER: none of these touches the process environment, so none takes
    // the env lock. The Windows table is exercised from POSIX through the same
    // parameter.

    /// A fake interpreter: prints `version`, then its own path — the two lines
    /// THE probe reads.
    #[cfg(unix)]
    fn write_fake_python(path: &Path, body: &str) {
        use std::os::unix::fs::PermissionsExt;
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, format!("#!/bin/sh\n{body}\n")).unwrap();
        let mut perms = fs::metadata(path).unwrap().permissions();
        perms.set_mode(0o755);
        fs::set_permissions(path, perms).unwrap();
    }

    /// The Store text a `WindowsApps` alias stub prints, and its exit code.
    #[cfg(unix)]
    const STORE_STUB_BODY: &str = "echo \"Python was not found; run without arguments to install from the Microsoft Store, or disable this shortcut from Settings > Apps > Advanced app settings.\" >&2\nexit 9009";

    /// Two directories on a lookup PATH: FIRST a `WindowsApps`-shaped one
    /// holding `python.exe` / `python3.exe` stubs that behave like the
    /// Microsoft Store aliases, THEN `real` (empty; the test fills it).
    #[cfg(unix)]
    fn stubs_then_real(label: &str) -> (std::ffi::OsString, PathBuf) {
        let d = tmpdir(label);
        let store_apps = d.join("Microsoft").join("WindowsApps");
        write_fake_python(&store_apps.join("python.exe"), STORE_STUB_BODY);
        write_fake_python(&store_apps.join("python3.exe"), STORE_STUB_BODY);
        let real = d.join("real");
        fs::create_dir_all(&real).unwrap();
        (
            std::env::join_paths([store_apps, real.clone()]).unwrap(),
            real,
        )
    }

    #[cfg(unix)]
    fn real_fake(dir: &Path, name: &str, version: &str) -> PathBuf {
        let path = dir.join(name);
        // `$0` is the path this file was spawned by: the "sys.executable" line.
        write_fake_python(&path, &format!("echo '{version}'\necho \"$0\""));
        path
    }

    /// The measured Windows 11 shape: the Store stubs come FIRST on PATH, a
    /// real interpreter later. The answer is the real one.
    #[cfg(unix)]
    #[test]
    fn store_stubs_first_on_the_path_are_skipped_for_the_real_interpreter() {
        let (path, real_dir) = stubs_then_real("stubsfirst");
        let real = real_fake(&real_dir, "python3", "3.12.4");

        let found = bootstrap_python_in(BOOTSTRAP_CANDIDATES_POSIX, Some(&path)).unwrap();
        assert_eq!(
            found.exe, real,
            "the stubs must be skipped, the real one taken"
        );
        assert_eq!(found.version, "3.12.4");
    }

    /// And with ONLY the stubs the answer is `None` — never a stub: a stub
    /// that is "found" and spawned is the defect this rule exists to remove.
    #[cfg(unix)]
    #[test]
    fn store_stubs_alone_answer_none_never_a_stub() {
        let (path, _) = stubs_then_real("stubsonly");

        assert_eq!(
            bootstrap_python_in(BOOTSTRAP_CANDIDATES_POSIX, Some(&path)),
            None,
            "a stub is not an interpreter: with only the stubs on PATH the answer is None"
        );
        // Neither table may stop at a stub — the Windows one names the same
        // two bare names plus `py`.
        assert_eq!(
            bootstrap_python_in(BOOTSTRAP_CANDIDATES_WINDOWS, Some(&path)),
            None
        );
    }

    /// The probe is the rule, not the name: each of these prints a version or
    /// nothing and fails one leg of it.
    #[cfg(unix)]
    #[test]
    fn a_candidate_below_the_floor_or_without_a_version_is_rejected() {
        let d = tmpdir("floor");
        for (i, body) in [
            "echo '3.10.2'\necho \"$0\"", // below 3.11
            "echo 'not a version'\necho \"$0\"",
            "",       // silent, exit 0
            "exit 1", // fails outright
        ]
        .into_iter()
        .enumerate()
        {
            let dir = d.join(format!("case{i}"));
            let path = dir.join("python3");
            write_fake_python(&path, body);
            let lookup = std::env::join_paths([dir]).unwrap();
            assert_eq!(
                bootstrap_python_in(BOOTSTRAP_CANDIDATES_POSIX, Some(&lookup)),
                None,
                "body {body:?} must not pass the probe"
            );
        }
    }

    /// The Windows table asks `py` for Python 3 and returns the interpreter it
    /// STARTS — `py.exe` is a launcher, never the interpreter to spawn later.
    #[cfg(unix)]
    #[test]
    fn the_windows_table_passes_minus_3_to_py_and_returns_the_interpreter_it_starts() {
        let d = tmpdir("pylaunch");
        let launcher_dir = d.join("launcher");
        let real_dir = d.join("real");
        let real = real_fake(&real_dir, "python3", "3.13.1");
        // Without `-3` the launcher refuses, so a table entry that lost its
        // leading argument is rejected instead of starting the default Python.
        write_fake_python(
            &launcher_dir.join("py"),
            &format!(
                "[ \"$1\" = -3 ] || exit 1\necho '3.13.1'\necho '{}'",
                real.display()
            ),
        );
        let lookup = std::env::join_paths([launcher_dir, real_dir]).unwrap();

        let found = bootstrap_python_in(BOOTSTRAP_CANDIDATES_WINDOWS, Some(&lookup)).unwrap();
        assert_eq!(found.exe, real);
        assert_eq!(found.version, "3.13.1");
    }

    /// Whatever comes back is an interpreter FILE at an absolute path, on this
    /// host's real PATH too — never a bare program name.
    #[test]
    fn bootstrap_python_never_returns_a_bare_program_name() {
        // The table is data that gets joined to PATH directories: every
        // program in it is a bare NAME (no separator), and no name repeats.
        for table in [BOOTSTRAP_CANDIDATES_WINDOWS, BOOTSTRAP_CANDIDATES_POSIX] {
            let names: Vec<&str> = table.iter().map(|c| c.program).collect();
            assert!(!names.is_empty());
            for name in &names {
                assert!(
                    !name.contains('/') && !name.contains('\\') && !name.is_empty(),
                    "a bootstrap candidate is a program name to look up, not a path: {name:?}"
                );
            }
            let mut unique = names.clone();
            unique.sort_unstable();
            unique.dedup();
            assert_eq!(
                unique.len(),
                names.len(),
                "a candidate listed twice is probed twice: {names:?}"
            );
        }
        if let Some(found) = bootstrap_python_with_version() {
            assert!(
                found.exe.is_absolute(),
                "a bare program name is not a resolution; got {:?}",
                found.exe
            );
            assert!(
                found.exe.is_file(),
                "only a real interpreter file may come back; got {:?}",
                found.exe
            );
        }
    }

    /// A project folder with neither of its two venv layouts, on a machine
    /// where the vco_lib ladder has nothing either, has NO interpreter for a
    /// `vco_lib` child — and that is `None`, which the caller reports. It used
    /// to be a bare `python.exe` / `python3` (the Store stub on Windows).
    #[test]
    fn a_folder_without_a_venv_and_a_failed_ladder_answers_none() {
        let d = tmpdir("no-folder-venv");
        assert_eq!(python_for_project_with(&d, || None), None);
        // …while a folder that does carry a venv is answered from it, with or
        // without the ladder…
        let venv_python = d.join(".venv").join("Scripts").join("python.exe");
        fs::create_dir_all(venv_python.parent().unwrap()).unwrap();
        fs::write(&venv_python, b"").unwrap();
        assert_eq!(
            python_for_project_with(&d, || None),
            Some(venv_python.clone())
        );
        assert_eq!(
            python_for_project_with(&d, || Some(PathBuf::from("elsewhere"))),
            Some(venv_python)
        );
        // …and without one the ladder's own answer is the folder's answer.
        let bare = d.join("bare");
        fs::create_dir_all(&bare).unwrap();
        assert_eq!(
            python_for_project_with(&bare, || Some(PathBuf::from("ladder"))),
            Some(PathBuf::from("ladder"))
        );
    }
}
