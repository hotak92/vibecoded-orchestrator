// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! The ONE install-root resolver (v0.2.100 WP-02, plan AD-2; review
//! findings L2-F06 / L2-F07, incident U10 / I-04).
//!
//! Before this module the launcher answered "where is the orchestrator
//! clone this binary belongs to?" in four places with four different rules
//! (`installer::resolve_orchestrator_root`, `installer::get_known_install_path`,
//! `installer::walk_for_orchestrator_root` / `find_local_repo_root`,
//! `self_update::find_launcher_repo_root`), plus the hub's
//! `infra_watchdog::infrastructure_dir`. They disagreed in two ways that
//! mattered:
//!
//! * a binary launched from OUTSIDE its clone (copied to `/tmp`, a PATH
//!   directory, `/Applications`) found no root on the walk-only paths and
//!   degraded silently ("no orchestrator root resolved", "vct-hub binary not
//!   found", "self-update disabled");
//! * the unbounded first-`.git` walk accepted ANY git work tree above the
//!   exe — an unrelated repository could be taken for the clone.
//!
//! And during `install.py --update` the launcher's managed `launcher.db`
//! connection is a schema-less stand-in (`Db::close_for_update`), so the
//! DB-cache resolvers logged `no such table: app_state` and tried to WRITE
//! into it.
//!
//! The contract here:
//!
//! 1. [`resolve`] — the cached root first (launcher.db `launcher.install_path`,
//!    or the process-level copy of it while the DB is closed), re-checked
//!    with the same identity rule as the walk (W1R-06); then a walk up from the exe bounded to
//!    [`MAX_WALK_LEVELS`] ancestors that accepts a directory ONLY when it is
//!    identity-confirmed by [`is_orchestrator_clone`]. No hit is a typed
//!    [`RootError::NotFound`]; never a guess.
//! 2. [`InstallRoot::require_exe_inside`] — the self-update precondition. A
//!    binary outside the resolved clone gets [`RootError::ExeOutsideClone`]
//!    naming the clone and the directory to relaunch from, instead of a
//!    silent "self-update disabled".
//! 3. [`resolve_with_store`] — the DB-aware entry point. In update standby it
//!    reads ONLY the process cache and performs NO store write; outside
//!    standby it reads the DB cache under [`crate::db::Db::lock_live`], sets
//!    the process cache after every good resolution, and writes the sticky
//!    DB cache only for a root that came from the identity-checked walk.
//!
//! Cross-language: the identity rule is a rule-C mirror. The shared case
//! table is `tests/fixtures/install_root_cases.json` and the Python lock is
//! `tests/test_v02100_install_root_identity.py` — MUST match both. Its
//! `containment` rows belong to the Rust-only FILE-IDENTITY guard
//! ([`exe_is_inside`], the self-update precondition) and are exercised here
//! only; the MCP-OWNERSHIP predicate ([`path_sits_inside`]) mirrors
//! `orchestrator_identity.py::path_sits_inside_install_root`. The Rust
//! boot path cannot shell out to `python -m vco_lib` (no venv is guaranteed
//! at launcher boot), which is why this is not rule A.

use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::{OnceLock, RwLock};

/// `app_state` key holding the cached install root. The launcher's
/// `commands::installer::APP_STATE_KEY_INSTALL_PATH` re-exports this.
pub const APP_STATE_KEY_INSTALL_PATH: &str = "launcher.install_path";

/// `vct-module.json` `id` of the orchestrator core. A manifest with any
/// other id belongs to some other VCT module and never identifies the clone.
pub const ORCHESTRATOR_MODULE_ID: &str = "orchestrator";

/// Ancestor levels the exe walk inspects, starting at the exe's parent.
/// Covers the shipped dist layout (`<root>/launcher/dist/<arch>/exe`, level
/// 3), the cargo layout (`<root>/launcher/src-tauri/target/<profile>/exe`,
/// level 4), a macOS `.app` inside dist (level 6), and newer cargo's test
/// binaries under `target/<profile>/build/<crate>/<hash>/out/` (level 9 —
/// CI 2026-11-12: 8 left every root-resolving test without a clone), with
/// headroom. The identity check (`id == "orchestrator"`), not the bound,
/// is what keeps a foreign ancestor out.
pub const MAX_WALK_LEVELS: usize = 12;

// ─── identity ────────────────────────────────────────────────────────────

/// Structural marker check: `vct-module.json`, OR `install.py` +
/// `CLAUDE.md`. Necessary but NOT sufficient for identity (a user project
/// may carry an `install.py` and a `CLAUDE.md`); see [`is_orchestrator_clone`].
pub fn looks_like_orchestrator_root(dir: &Path) -> bool {
    dir.join("vct-module.json").is_file()
        || (dir.join("install.py").is_file() && dir.join("CLAUDE.md").is_file())
}

/// The `id` of `<dir>/vct-module.json`, or `None` when the file is absent,
/// unreadable, unparseable, or has no string `id`.
pub fn manifest_id(dir: &Path) -> Option<String> {
    let raw = std::fs::read_to_string(dir.join("vct-module.json")).ok()?;
    let v: serde_json::Value = serde_json::from_str(&raw).ok()?;
    v.get("id")?.as_str().map(str::to_string)
}

/// Identity rule: `dir` IS an orchestrator clone. Structural markers AND a
/// `vct-module.json` whose `id` is exactly [`ORCHESTRATOR_MODULE_ID`].
///
/// MUST match `tests/fixtures/install_root_cases.json` `identity` rows and
/// the Python statement of the rule in
/// `tests/test_v02100_install_root_identity.py`.
pub fn is_orchestrator_clone(dir: &Path) -> bool {
    looks_like_orchestrator_root(dir) && manifest_id(dir).as_deref() == Some(ORCHESTRATOR_MODULE_ID)
}

/// Bounded, identity-checked walk from `exe`'s parent. Returns the NEAREST
/// ancestor (at most [`MAX_WALK_LEVELS`] levels) that [`is_orchestrator_clone`].
pub fn walk_from_exe(exe: &Path) -> Option<PathBuf> {
    let mut current = exe.parent()?.to_path_buf();
    for _ in 0..MAX_WALK_LEVELS {
        if is_orchestrator_clone(&current) {
            return Some(current);
        }
        if !current.pop() {
            break;
        }
    }
    None
}

// ─── path containment (Windows verbatim-aware) ───────────────────────────

/// Strip Windows' `\\?\` verbatim prefix (and rebuild the `\\?\UNC\` form
/// as `\\server\share`). No-op on any other input.
///
/// The ONE home: `launcher::commands::orchestrator_root` imports it.
pub fn strip_windows_verbatim_prefix(s: &str) -> String {
    if let Some(rest) = s.strip_prefix(r"\\?\UNC\") {
        format!(r"\\{}", rest)
    } else if let Some(rest) = s.strip_prefix(r"\\?\") {
        rest.to_string()
    } else {
        s.to_string()
    }
}

/// Normalise a path string for containment: verbatim prefix stripped and
/// trailing separators dropped. ONLY a Windows-shaped value ([`windows_shaped`])
/// also folds `\` to `/` and ASCII case, because Win32 paths are
/// case-insensitive. On POSIX a backslash is a filename byte: `<root>\x` is a
/// sibling of `<root>`, never inside it. POSIX paths keep their case
/// (conservative: a mismatch reads as "outside", which refuses a self-update
/// rather than risking one).
pub fn containment_key(p: &str) -> String {
    let stripped = strip_windows_verbatim_prefix(p);
    let windows = windows_shaped(p);
    let mut s = if windows {
        stripped.replace('\\', "/")
    } else {
        stripped
    };
    while s.len() > 1 && s.ends_with('/') {
        s.pop();
    }
    if windows {
        s.make_ascii_lowercase();
    }
    s
}

/// Absolute POSIX, UNC, or Windows drive path under either separator. Shared
/// by the MCP ownership predicate and its callers. MUST MATCH
/// `orchestrator_identity.py::looks_absolute_path`.
pub fn looks_absolute_path(candidate: &str) -> bool {
    if candidate.starts_with('/') || candidate.starts_with(r"\\") {
        return true;
    }
    let b = candidate.as_bytes();
    b.len() >= 3 && b[0].is_ascii_alphabetic() && b[1] == b':' && matches!(b[2], b'/' | b'\\')
}

/// FILE IDENTITY for the self-update guard: the WHOLE exe path is
/// canonicalised (its leaf symlink included) and must sit under the canonical
/// root. MCP ownership uses [`path_sits_inside`] instead. MUST match the
/// `containment` rows of `tests/fixtures/install_root_cases.json`.
///
/// Canonicalisation falls back to the raw string key when it fails — a
/// nonexistent path, or one this process cannot resolve. The fixture rows use
/// literal strings, so those rows are unaffected.
pub fn exe_is_inside(root: &Path, exe: &Path) -> bool {
    let r = canonical_containment_key(root);
    let e = canonical_containment_key(exe);
    if r.is_empty() {
        return false;
    }
    e == r || e.starts_with(&format!("{}/", r.trim_end_matches('/')))
}

/// [`containment_key`] of `p`'s canonical form when `p` can be resolved,
/// else of the raw string (see the note on [`exe_is_inside`]).
fn canonical_containment_key(p: &Path) -> String {
    containment_key(
        &std::fs::canonicalize(p)
            .unwrap_or_else(|_| p.to_path_buf())
            .to_string_lossy(),
    )
}

/// The ONE shape predicate: a drive letter or a UNC head once the verbatim
/// prefix is stripped. Only such a value gets separators and case folded, on
/// any host. MUST MATCH `orchestrator_identity.py::_windows_shaped`.
pub fn windows_shaped(value: &str) -> bool {
    let stripped = strip_windows_verbatim_prefix(value);
    let b = stripped.as_bytes();
    (b.len() >= 2 && b[0].is_ascii_alphabetic() && b[1] == b':') || stripped.starts_with(r"\\")
}

/// A Windows-shaped value normalised purely lexically (no filesystem access
/// on any host), in two lockstep forms of the same byte length and the same
/// component boundaries: the ownership KEY (ASCII-lowercased) and the SAME
/// normalisation keeping every component's original spelling.
fn windows_ownership_forms(value: &str) -> (String, String) {
    let stripped = strip_windows_verbatim_prefix(value).replace('\\', "/");
    let b = stripped.as_bytes();
    let drive = b.len() >= 2 && b[0].is_ascii_alphabetic() && b[1] == b':';
    let unc = stripped.starts_with("//");
    let rest = if drive { &stripped[2..] } else { &stripped[..] };
    let rooted = drive && rest.starts_with('/');
    let protected = if unc { 2 } else { 0 };
    let mut parts: Vec<&str> = Vec::new();
    for part in rest.split('/') {
        if part.is_empty() || part == "." {
            continue;
        }
        if part == ".." {
            if parts.len() > protected {
                parts.pop();
            } else if !rooted && !unc {
                parts.push(part);
            }
        } else {
            parts.push(part);
        }
    }
    let spelled = parts.join("/");
    let key = parts
        .iter()
        .map(|part| part.to_ascii_lowercase())
        .collect::<Vec<_>>()
        .join("/");
    let slash = if rooted { "/" } else { "" };
    let (mut key, mut spelled) = if drive {
        (
            format!("{}{slash}{key}", stripped[..2].to_ascii_lowercase()),
            format!("{}{slash}{spelled}", &stripped[..2]),
        )
    } else if unc {
        (format!("//{key}"), format!("//{spelled}"))
    } else {
        (key, spelled)
    };
    if key != "/" && key != "//" {
        while key.ends_with('/') {
            key.pop();
        }
        while spelled.ends_with('/') {
            spelled.pop();
        }
    }
    (key, spelled)
}

/// Symlink hops [`posix_realpath`] follows through link text before it
/// answers lexically (the budget `canonicalize` keeps too).
const MAX_LINK_HOPS: usize = 40;

/// The components of a POSIX-shaped path TEXT: `/` is the ONLY separator and
/// `\` an ordinary character, on every host. Empty components and `.` are
/// dropped; `..` is kept for the caller to apply.
fn posix_split(value: &str) -> VecDeque<String> {
    value
        .split('/')
        .filter(|part| !part.is_empty() && *part != ".")
        .map(String::from)
        .collect()
}

/// The resolved components joined back into a path text: from the root for a
/// rooted value, bare otherwise.
fn posix_join(rooted: bool, kept: &[String]) -> String {
    if rooted {
        format!("/{}", kept.join("/"))
    } else {
        kept.join("/")
    }
}

/// A POSIX-shaped path looked up on the host. A path carrying `\` cannot
/// exist on Windows (the byte is reserved there), so on that host it has
/// nothing to resolve and is lexical by construction.
fn posix_host_path(value: &str) -> Option<&Path> {
    if cfg!(windows) && value.contains('\\') {
        None
    } else {
        Some(Path::new(value))
    }
}

fn posix_is_dir(value: &str) -> bool {
    posix_host_path(value)
        .and_then(|path| std::fs::metadata(path).ok())
        .map(|meta| meta.is_dir())
        .unwrap_or(false)
}

/// A NON-STRICT realpath for a POSIX-shaped value, by POSIX rules on EVERY
/// host. It never goes through Rust's host `Path` parsing, which splits at
/// `\` on Windows and turned a POSIX filename byte into a separator there.
/// Each component is resolved in turn: a symlink is replaced by its link text
/// (an absolute target from the root, a relative one from the link's folder)
/// whether or not the target exists, which is what Python's non-strict
/// `realpath` does (MUST MATCH `orchestrator_identity.py::_nonstrict_realpath`
/// on POSIX). A component that is not a readable link — absent, unreadable,
/// past the hop budget — stays as spelled, and `..` pops what precedes it.
/// A relative value is folded lexically only: nothing on disk is consulted.
fn posix_realpath(value: &str) -> String {
    let rooted = value.starts_with('/');
    let mut rest = posix_split(value);
    let mut kept: Vec<String> = Vec::new();
    let mut hops = 0;
    while let Some(component) = rest.pop_front() {
        if component == ".." {
            kept.pop();
            continue;
        }
        let mut candidate = posix_join(rooted, &kept);
        if rooted || !kept.is_empty() {
            candidate.push('/');
        }
        candidate.push_str(&component);
        let link = if rooted && hops < MAX_LINK_HOPS {
            posix_host_path(&candidate)
                .and_then(|path| std::fs::read_link(path).ok())
                .map(|target| target.to_string_lossy().into_owned())
        } else {
            None
        };
        match link {
            // On Windows a link may name its target in the host's own syntax;
            // that text is not a POSIX path, so the link is not followed.
            Some(target) if !(cfg!(windows) && windows_shaped(&target)) => {
                hops += 1;
                if target.starts_with('/') {
                    kept.clear();
                }
                let mut next = posix_split(&target);
                next.extend(rest);
                rest = next;
            }
            _ => kept.push(component),
        }
    }
    posix_join(rooted, &kept)
}

/// A POSIX value's ownership pair: nothing is folded, so the spelled form IS
/// the key (verbatim prefix stripped, trailing separators dropped).
fn posix_forms(resolved: &str) -> (String, String) {
    let key = containment_key(resolved);
    (key.clone(), key)
}

/// The ownership ROOT as a (KEY, SPELLED) pair: the KEY every containment
/// answer compares ([`path_sits_inside`]) and, in lockstep (same byte length,
/// same component boundaries), the same resolved form keeping every
/// component's spelling. A Windows-shaped root takes the lexical pair on any
/// host; a POSIX root is resolved whole, by POSIX rules on every host. Only
/// the rewrite splice (`stale_mcp.rs::splice_stale_root`) reads the pair.
pub(crate) fn ownership_root_forms(root: &Path) -> (String, String) {
    let raw = root.to_string_lossy();
    if raw.is_empty() {
        return (String::new(), String::new());
    }
    if windows_shaped(&raw) {
        windows_ownership_forms(&raw)
    } else {
        posix_forms(&posix_realpath(&raw))
    }
}

/// The ownership CANDIDATE as a (KEY, SPELLED) pair, the candidate side of
/// [`ownership_root_forms`]: the lexical pair for a Windows-shaped value, or
/// the resolved form below — the SAME one the containment answer compares, so
/// a candidate the gate calls under a root always carries that root's key as
/// its own leading bytes.
pub(crate) fn ownership_candidate_forms(candidate: &Path) -> (String, String) {
    let raw = candidate.to_string_lossy();
    if raw.is_empty() || !looks_absolute_path(&raw) {
        return (String::new(), String::new());
    }
    if windows_shaped(&raw) {
        return windows_ownership_forms(&raw);
    }
    posix_forms(&resolved_candidate(&raw))
}

/// The form a POSIX candidate is judged by (MUST MATCH
/// `orchestrator_identity.py::_ownership_candidate_key`).
fn resolved_candidate(raw: &str) -> String {
    // A raw candidate that ends in `/` names its last component as a
    // directory (an empty leaf in Python's `os.path.split`): it is resolved
    // whole, so a DANGLING symlink there is followed through its link text
    // and cannot pass for a folder inside the root. The separators are
    // dropped first: with one left on, the host would follow the link in
    // `read_link`'s lookup too, which would hide it from the resolver.
    if raw.ends_with('/') {
        let trimmed = raw.trim_end_matches('/');
        return posix_realpath(if trimmed.is_empty() { "/" } else { trimmed });
    }
    // Existing directories (including an alias OF the root) resolve whole;
    // file leaves stay as spelled so a venv interpreter is not followed out.
    if posix_is_dir(raw) {
        return posix_realpath(raw);
    }
    match raw.rsplit_once('/') {
        Some((parent, leaf)) if !leaf.is_empty() => {
            let mut resolved = posix_realpath(if parent.is_empty() { "/" } else { parent });
            if !resolved.ends_with('/') {
                resolved.push('/');
            }
            resolved.push_str(leaf);
            resolved
        }
        _ => posix_realpath(raw),
    }
}

fn ownership_root_key(root: &Path) -> String {
    ownership_root_forms(root).0
}

fn ownership_candidate_key(candidate: &Path) -> String {
    ownership_candidate_forms(candidate).0
}

/// MCP-OWNERSHIP: does this absolute candidate path sit under `root`?
///
/// The root resolves whole. A file candidate's parent gets a NON-STRICT
/// realpath and its leaf stays as spelled, with no raw fallback. Windows-
/// shaped paths collapse `.`/`..` and ASCII-case-fold purely lexically, and
/// on every host a backslash in a POSIX-shaped value is a filename byte,
/// never a separator. This
/// deliberately does NOT answer the self-update guard's FILE-IDENTITY
/// question ([`exe_is_inside`]). MUST MATCH
/// `orchestrator_identity.py::path_sits_inside_install_root`.
pub fn path_sits_inside(root: &Path, candidate: &Path) -> bool {
    if !looks_absolute_path(&candidate.to_string_lossy()) {
        return false;
    }
    let r = ownership_root_key(root);
    let c = ownership_candidate_key(candidate);
    !r.is_empty() && (c == r || c.starts_with(&format!("{}/", r.trim_end_matches('/'))))
}

// ─── resolver ────────────────────────────────────────────────────────────

/// Where a resolved root came from.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RootSource {
    /// The cached value (launcher.db, or its process-level copy in standby).
    DbCache,
    /// The identity-checked walk up from the running exe.
    ExeWalk,
}

/// A resolved install root plus the exe it was resolved for.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct InstallRoot {
    pub path: PathBuf,
    pub source: RootSource,
    pub exe: PathBuf,
}

impl InstallRoot {
    /// True when the running binary lives inside the resolved clone.
    pub fn exe_inside(&self) -> bool {
        exe_is_inside(&self.path, &self.exe)
    }

    /// The self-update precondition: the running binary must belong to the
    /// clone it would update. Otherwise a typed refusal naming the clone and
    /// the directory to relaunch from.
    pub fn require_exe_inside(&self) -> Result<&Path, RootError> {
        if self.exe_inside() {
            Ok(&self.path)
        } else {
            Err(RootError::ExeOutsideClone {
                clone: self.path.clone(),
                exe: self.exe.clone(),
            })
        }
    }
}

/// Typed resolver failure. Never degraded to a silent `None` inside this
/// module; the thin launcher shims decide what `None` means for them.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RootError {
    /// No usable cache and no identity-confirmed clone above the exe.
    NotFound { exe: PathBuf },
    /// A clone was resolved, but the running binary is not inside it.
    ExeOutsideClone { clone: PathBuf, exe: PathBuf },
    /// The launcher.db cache read failed (not standby — a real error) and
    /// the walk found nothing either.
    Db(String),
}

impl RootError {
    /// The directory the user should relaunch the launcher from, when known.
    pub fn relaunch_dir(&self) -> Option<PathBuf> {
        match self {
            RootError::ExeOutsideClone { clone, .. } => Some(dist_dir(clone)),
            _ => None,
        }
    }
}

/// `<root>/launcher/dist` — where the shipped launcher binaries live (one
/// per-platform subdirectory below it).
pub fn dist_dir(root: &Path) -> PathBuf {
    root.join("launcher").join("dist")
}

impl std::fmt::Display for RootError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            RootError::NotFound { exe } => write!(
                f,
                "no orchestrator clone found: launcher.db has no valid install path and no \
                 ancestor (within {} levels) of {} is an orchestrator clone (vct-module.json \
                 with id \"{}\")",
                MAX_WALK_LEVELS,
                exe.display(),
                ORCHESTRATOR_MODULE_ID
            ),
            RootError::ExeOutsideClone { clone, exe } => write!(
                f,
                "this launcher binary ({}) is not inside the orchestrator clone it belongs to \
                 ({}); relaunch the launcher from {} so it can update itself",
                exe.display(),
                clone.display(),
                dist_dir(clone).display()
            ),
            RootError::Db(e) => write!(f, "launcher.db install-path read failed: {}", e),
        }
    }
}

impl std::error::Error for RootError {}

/// Pure resolver: cached root first, then the bounded identity-checked walk.
///
/// The cache is held to the SAME identity rule as the walk
/// ([`is_orchestrator_clone`] — structural markers AND a `vct-module.json`
/// whose id is `orchestrator`). It used to be accepted on the structural
/// markers alone (v0.2.100 wave-1 review W1R-06), on the argument that it was
/// written by install.py or an identity-checked walk. Neither holds for two
/// real sources: a `launcher.install_path` written by a pre-0.2.100 launcher
/// from the OLD structural walk, and the hub's `VCT_ORCHESTRATOR_ROOT` /
/// `VCT_INSTALL_ROOT` / project-row candidates — a user project carrying
/// `install.py` + `CLAUDE.md` (and a bundled compose copy) passed the
/// structural check and stuck as "the clone" forever. A cache that fails
/// identity is logged and falls through to the walk; it is never rewritten
/// here (the DB-aware entry point writes back only a walk hit).
///
/// The launcher layers its finished-install check on top before passing the
/// cache in.
pub fn resolve(db_cached: Option<PathBuf>, exe: &Path) -> Result<InstallRoot, RootError> {
    if let Some(cached) = db_cached {
        if !cached.as_os_str().is_empty() {
            if is_orchestrator_clone(&cached) {
                return Ok(InstallRoot {
                    path: cached,
                    source: RootSource::DbCache,
                    exe: exe.to_path_buf(),
                });
            }
            tracing::warn!(
                "[vct] install_root: cached root {} is not an orchestrator clone \
                 (needs vct-module.json with id \"{}\"); ignoring it and walking from {}",
                cached.display(),
                ORCHESTRATOR_MODULE_ID,
                exe.display()
            );
        }
    }
    match walk_from_exe(exe) {
        Some(path) => Ok(InstallRoot {
            path,
            source: RootSource::ExeWalk,
            exe: exe.to_path_buf(),
        }),
        None => Err(RootError::NotFound {
            exe: exe.to_path_buf(),
        }),
    }
}

/// Resolver for callers with no DB handle: the exe walk first (a binary
/// inside a clone belongs to THAT clone), then the process cache (so a
/// binary outside its clone still finds the root the DB named at boot).
pub fn resolve_without_db(exe: &Path) -> Result<InstallRoot, RootError> {
    match resolve(None, exe) {
        Ok(r) => Ok(r),
        Err(e) => match process_root() {
            Some(cached) => resolve(Some(cached), exe).map_err(|_| e),
            None => Err(e),
        },
    }
}

/// [`resolve_without_db`] for the running binary.
pub fn resolve_current_exe_without_db() -> Result<InstallRoot, RootError> {
    let exe = std::env::current_exe().map_err(|e| RootError::NotFound {
        exe: PathBuf::from(format!("<current_exe unavailable: {}>", e)),
    })?;
    resolve_without_db(&exe)
}

// ─── process-level cache ─────────────────────────────────────────────────

static PROCESS_ROOT: OnceLock<RwLock<Option<PathBuf>>> = OnceLock::new();

fn process_cell() -> &'static RwLock<Option<PathBuf>> {
    PROCESS_ROOT.get_or_init(|| RwLock::new(None))
}

/// The root last resolved from a good launcher.db read (or a walk), if any.
/// This is what the resolvers answer from while launcher.db is closed.
pub fn process_root() -> Option<PathBuf> {
    process_cell()
        .read()
        .unwrap_or_else(|p| p.into_inner())
        .clone()
}

/// Record `root` as the process-level cache. Memory only; never touches
/// launcher.db.
pub fn set_process_root(root: &Path) {
    *process_cell().write().unwrap_or_else(|p| p.into_inner()) = Some(root.to_path_buf());
}

// ─── DB-aware entry point ────────────────────────────────────────────────

/// The persistence the DB-aware resolver needs. `Db` implements it; tests
/// substitute a fake that fails on any write it did not expect.
pub trait RootStore {
    /// Is the managed connection the update-window stand-in?
    fn is_update_standby(&self) -> bool;
    /// Read the cached install path. `Err` for a real DB failure.
    fn read_cached_root(&self) -> Result<Option<String>, String>;
    /// Write the cached install path (sticky cache).
    fn write_cached_root(&self, value: &str) -> Result<(), String>;
}

impl RootStore for crate::db::Db {
    fn is_update_standby(&self) -> bool {
        crate::db::Db::is_update_standby(self)
    }

    // The statements below are `Db::app_state_get` / `Db::app_state_set`
    // (db/app_state.rs) executed under `lock_live`, so the standby check and
    // the statement share ONE guard: a `close_for_update` cannot slip in
    // between them and turn the read or the write into `no such table`.
    fn read_cached_root(&self) -> Result<Option<String>, String> {
        let guard = self.lock_live().map_err(|e| e.to_string())?;
        match guard.query_row(
            "SELECT value FROM app_state WHERE key = ?1",
            rusqlite::params![APP_STATE_KEY_INSTALL_PATH],
            |r| r.get::<_, String>(0),
        ) {
            Ok(v) => Ok(Some(v)),
            Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),
            Err(e) => Err(format!(
                "app_state_get({}): {}",
                APP_STATE_KEY_INSTALL_PATH, e
            )),
        }
    }

    fn write_cached_root(&self, value: &str) -> Result<(), String> {
        let now = chrono::Utc::now().timestamp_millis();
        let guard = self.lock_live().map_err(|e| e.to_string())?;
        guard
            .execute(
                "INSERT INTO app_state (key, value, updated_at)
                 VALUES (?1, ?2, ?3)
                 ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at",
                rusqlite::params![APP_STATE_KEY_INSTALL_PATH, value, now],
            )
            .map_err(|e| format!("app_state_set({}): {}", APP_STATE_KEY_INSTALL_PATH, e))?;
        Ok(())
    }
}

/// DB-aware resolution — the body of every launcher resolver.
///
/// * Standby (`install.py` holds launcher.db): the cache is the PROCESS
///   cache; the store is neither read nor written.
/// * Otherwise: the DB cache (kept only when `cache_ok` accepts it — the
///   launcher passes its finished-install check), then the walk. Every good
///   resolution refreshes the process cache; a walk hit is also written back
///   as the sticky DB cache (a write failure is logged, never fatal).
/// * A real DB read error with no walk hit is [`RootError::Db`].
pub fn resolve_with_store<S: RootStore + ?Sized>(
    store: &S,
    exe: &Path,
    cache_ok: impl Fn(&Path) -> bool,
) -> Result<InstallRoot, RootError> {
    if store.is_update_standby() {
        let resolved = resolve(process_root(), exe)?;
        if resolved.source == RootSource::ExeWalk {
            set_process_root(&resolved.path);
        }
        return Ok(resolved);
    }

    let (db_cached, read_err) = match store.read_cached_root() {
        Ok(Some(s)) if !s.is_empty() && cache_ok(Path::new(&s)) => (Some(PathBuf::from(s)), None),
        Ok(_) => (None, None),
        Err(e) => (None, Some(e)),
    };

    let resolved = match resolve(db_cached, exe) {
        Ok(r) => r,
        Err(nf) => {
            return Err(match read_err {
                Some(e) => RootError::Db(e),
                None => nf,
            })
        }
    };
    set_process_root(&resolved.path);
    if resolved.source == RootSource::ExeWalk {
        if let Err(e) = store.write_cached_root(&resolved.path.to_string_lossy()) {
            tracing::warn!(
                "[vct] install_root: failed to cache install_path {}: {}",
                resolved.path.display(),
                e
            );
        }
    }
    Ok(resolved)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::{Cell, RefCell};

    fn fixture() -> serde_json::Value {
        let path = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../../tests/fixtures/install_root_cases.json");
        let text = std::fs::read_to_string(&path)
            .unwrap_or_else(|e| panic!("read {}: {}", path.display(), e));
        serde_json::from_str(&text).expect("fixture parses")
    }

    fn rel(base: &Path, p: &str) -> PathBuf {
        p.split('/').fold(base.to_path_buf(), |acc, c| acc.join(c))
    }

    #[cfg(unix)]
    fn venv_python_chain(root: &Path, system_python: &Path) -> PathBuf {
        std::fs::create_dir_all(system_python.parent().unwrap()).unwrap();
        std::fs::write(system_python, b"#!/bin/sh\n").unwrap();
        let venv_bin = root.join(".venv/bin");
        std::fs::create_dir_all(&venv_bin).unwrap();
        std::os::unix::fs::symlink(system_python, venv_bin.join("python3")).unwrap();
        std::os::unix::fs::symlink("python3", venv_bin.join("python")).unwrap();
        venv_bin.join("python")
    }

    fn plant(base: &Path, files: &serde_json::Value) {
        for (p, content) in files.as_object().expect("files object") {
            let target = rel(base, p);
            std::fs::create_dir_all(target.parent().unwrap()).unwrap();
            let body = match content.as_str().unwrap() {
                "@orchestrator" => r#"{"id": "orchestrator", "version": "0.0.0"}"#,
                other => other,
            };
            std::fs::write(&target, body).unwrap();
        }
    }

    #[test]
    fn identity_rows_match_the_shared_fixture() {
        let fx = fixture();
        let rows = fx["identity"].as_array().expect("identity rows");
        assert!(rows.len() >= 10, "identity corpus shrank");
        for row in rows {
            let tmp = tempfile::tempdir().unwrap();
            plant(tmp.path(), &row["files"]);
            let dir = rel(tmp.path(), row["dir"].as_str().unwrap());
            assert_eq!(
                is_orchestrator_clone(&dir),
                row["expect"].as_bool().unwrap(),
                "identity row: {}",
                row["name"]
            );
        }
    }

    #[test]
    fn resolve_rows_match_the_shared_fixture() {
        let fx = fixture();
        let rows = fx["resolve"].as_array().expect("resolve rows");
        assert!(rows.len() >= 14, "resolve corpus shrank");
        for row in rows {
            let name = row["name"].as_str().unwrap();
            let tmp = tempfile::tempdir().unwrap();
            plant(tmp.path(), &row["files"]);
            let exe = rel(tmp.path(), row["exe"].as_str().unwrap());
            // A running exe EXISTS, so the product canonicalises both sides.
            // Create it: an uncreated exe keeps its raw spelling, and a temp
            // dir reached through an 8.3 short name (GitHub's Windows runners:
            // `C:\Users\RUNNER~1\…`) then made a contained exe read as outside.
            if row["expect"]["exe_inside"].as_bool() == Some(true) {
                std::fs::create_dir_all(exe.parent().unwrap()).unwrap();
                std::fs::write(&exe, b"MZ").unwrap();
            }
            let cached = row["db_cached"].as_str().map(|p| rel(tmp.path(), p));
            let got = resolve(cached, &exe);
            let want = &row["expect"];
            match want["kind"].as_str().unwrap() {
                "ok" => {
                    let r = got.unwrap_or_else(|e| panic!("{}: expected ok, got {:?}", name, e));
                    assert_eq!(
                        r.path,
                        rel(tmp.path(), want["root"].as_str().unwrap()),
                        "{}",
                        name
                    );
                    let src = match r.source {
                        RootSource::DbCache => "db_cache",
                        RootSource::ExeWalk => "exe_walk",
                    };
                    assert_eq!(src, want["source"].as_str().unwrap(), "{}", name);
                    let inside = want["exe_inside"].as_bool().unwrap();
                    assert_eq!(
                        r.exe_inside(),
                        inside,
                        "{}: root {:?} (canonical {:?}), exe {:?} (exists {})",
                        name,
                        r.path,
                        std::fs::canonicalize(&r.path),
                        r.exe,
                        r.exe.is_file()
                    );
                    match r.require_exe_inside() {
                        Ok(p) => {
                            assert!(inside, "{}", name);
                            assert_eq!(p, r.path.as_path());
                        }
                        Err(e) => {
                            assert!(!inside, "{}", name);
                            assert_eq!(
                                e,
                                RootError::ExeOutsideClone {
                                    clone: r.path.clone(),
                                    exe: exe.clone()
                                },
                                "{}",
                                name
                            );
                            assert_eq!(
                                e.relaunch_dir(),
                                Some(r.path.join("launcher").join("dist"))
                            );
                            let msg = e.to_string();
                            assert!(
                                msg.contains(
                                    &r.path.join("launcher").join("dist").display().to_string()
                                ),
                                "{}",
                                msg
                            );
                        }
                    }
                }
                "not_found" => {
                    assert_eq!(
                        got,
                        Err(RootError::NotFound { exe: exe.clone() }),
                        "{}",
                        name
                    );
                }
                k => panic!("unknown expect.kind {}", k),
            }
        }
    }

    #[test]
    fn containment_rows_match_the_shared_fixture() {
        let fx = fixture();
        let rows = fx["containment"].as_array().expect("containment rows");
        assert!(rows.len() >= 10, "containment corpus shrank");
        for row in rows {
            assert_eq!(
                exe_is_inside(
                    Path::new(row["root"].as_str().unwrap()),
                    Path::new(row["exe"].as_str().unwrap())
                ),
                row["inside"].as_bool().unwrap(),
                "containment row: {}",
                row["name"]
            );
        }
    }

    #[test]
    fn strip_verbatim_forms() {
        assert_eq!(strip_windows_verbatim_prefix(r"\\?\C:\vco"), r"C:\vco");
        assert_eq!(
            strip_windows_verbatim_prefix(r"\\?\UNC\srv\share"),
            r"\\srv\share"
        );
        assert_eq!(strip_windows_verbatim_prefix("/opt/vco"), "/opt/vco");
    }

    /// Separators fold only for Windows-shaped values (WIRING PIN for the
    /// Windows rows, red-proof for the POSIX rows). MUST MATCH
    /// `test_posix_backslash_is_a_filename_byte_not_a_separator`.
    #[test]
    fn containment_key_folds_only_windows_shaped_values() {
        assert_eq!(containment_key(r"C:\VCO\x\"), "c:/vco/x");
        assert_eq!(containment_key(r"\\?\C:\VCO\x"), "c:/vco/x");
        assert_eq!(containment_key(r"\\Server\Share\x\"), "//server/share/x");
        assert_eq!(containment_key("/opt/VCO/"), "/opt/VCO");
        assert_eq!(containment_key(r"/opt/VCO\x"), r"/opt/VCO\x");
        assert_eq!(containment_key(r"/opt/VCO\"), r"/opt/VCO\");
    }

    /// A backslash is a filename byte on POSIX: a sibling whose NAME carries
    /// one is another directory, for ownership AND for file identity. MUST
    /// MATCH `test_posix_backslash_is_a_filename_byte_not_a_separator`.
    #[cfg(unix)]
    #[test]
    fn posix_backslash_sibling_is_outside() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("current-vco");
        std::fs::create_dir_all(&root).unwrap();
        let sibling = tmp.path().join("current-vco\\tools");
        let sibling_python = sibling.join(".venv/bin/python");
        assert!(
            !path_sits_inside(&root, &sibling_python),
            "missing tail: ownership"
        );
        plant(
            tmp.path(),
            &serde_json::json!({"current-vco\\tools/.venv/bin/python": "#!/bin/sh\n"}),
        );
        assert!(
            !path_sits_inside(&root, &sibling_python),
            "present tail: ownership"
        );
        let rooted = PathBuf::from(format!("{}/", root.to_string_lossy()));
        assert!(
            !path_sits_inside(&rooted, &sibling_python),
            "trailing separator on the root: ownership"
        );
        // A backslash INSIDE the root is still inside.
        assert!(path_sits_inside(&root, &root.join("a\\b/.venv/bin/python")));
        // A root whose own name ends in a backslash is that directory only.
        let backslash_root = tmp.path().join("other-vco\\");
        std::fs::create_dir_all(&backslash_root).unwrap();
        let plain = tmp.path().join("other-vco");
        assert!(path_sits_inside(
            &backslash_root,
            &backslash_root.join(".venv/bin/python")
        ));
        assert!(!path_sits_inside(
            &backslash_root,
            &plain.join(".venv/bin/python")
        ));
        assert!(!path_sits_inside(
            &plain,
            &backslash_root.join(".venv/bin/python")
        ));
        // FILE IDENTITY (the self-update guard) answers the same.
        assert!(!exe_is_inside(&root, &sibling_python));
        assert!(exe_is_inside(
            &root,
            &root.join("a\\b/launcher/dist/linux-x64/vct-launcher")
        ));
        assert!(!exe_is_inside(
            &root,
            &backslash_root.join("launcher/dist/app")
        ));
        assert!(!exe_is_inside(
            &backslash_root,
            &plain.join("launcher/dist/app")
        ));
    }

    /// The POSIX backslash rule holds on EVERY host, by construction: a
    /// POSIX-shaped value is split at `/` only, never through the host's
    /// `Path` parsing (which splits at `\` on Windows and read the byte as a
    /// separator there, so the sibling below came out INSIDE on that host).
    /// String-only, so it runs on Windows too. MUST MATCH the POSIX rows of
    /// `test_posix_backslash_is_a_filename_byte_not_a_separator`.
    #[test]
    fn posix_backslash_is_a_filename_byte_on_every_host() {
        let sits =
            |root: &str, candidate: &str| path_sits_inside(Path::new(root), Path::new(candidate));
        // ACT: the sibling whose NAME carries one is outside; its inside twin
        // (the byte in a folder INSIDE the install) is inside.
        assert!(!sits("/d/old", "/d/old\\tools/other.py"));
        assert!(sits("/d/old", "/d/old/a\\b/.venv/bin/python"));
        // A root whose own name ends in one is that directory only (the next
        // component follows a `/`, the backslash stays part of the name).
        assert!(sits("/d/old\\", "/d/old\\/.venv/bin/python"));
        assert!(!sits("/d/old\\", "/d/old/.venv/bin/python"));
        assert!(!sits("/d/old", "/d/old\\.venv/bin/python"));
        assert!(!sits("/d/old\\", "/d/old\\.venv/bin/python"));
        // A parent carrying one is a folder of the install, no boundary.
        assert!(sits("/d/old", "/d/old/p\\q/.venv/bin/python"));
        // `..` is lexical: the byte opens no extra level to climb out of.
        assert!(!sits("/d/old", "/d/old\\tools/../x/python"));
        assert!(sits("/d/old", "/d/old/a\\b/../c/python"));
        // A trailing separator on either side changes nothing.
        assert!(!sits("/d/old/", "/d/old\\tools/other.py"));
        assert!(sits("/d/old/", "/d/old/a\\b/.venv/bin/python"));
        assert!(!sits("/d/old", "/d/old\\tools/"));
        assert!(sits("/d/old", "/d/old/a\\b/"));
    }

    /// A symlink whose target is missing is followed through its link text:
    /// never lexical "inside" evidence for the directory it names. A dangling
    /// link naming a missing directory of the SAME root still points inside
    /// it, and a symlink loop stays the lexical path (parity with Python's
    /// non-strict realpath, which gives up there). MUST MATCH
    /// `test_dangling_parent_symlink_is_outside`.
    #[cfg(unix)]
    #[test]
    fn dangling_parent_symlink_is_outside() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("vco");
        std::fs::create_dir_all(&root).unwrap();
        std::os::unix::fs::symlink(tmp.path().join("gone-nowhere"), root.join("dangling")).unwrap();
        std::os::unix::fs::symlink("../gone-relative", root.join("drel")).unwrap();
        std::os::unix::fs::symlink("loop", root.join("loop")).unwrap();
        std::os::unix::fs::symlink(root.join("not-created-yet"), root.join("within")).unwrap();
        for candidate in [
            "dangling/.venv/bin/python",
            "dangling/../x/python",
            "drel/.venv/bin/python",
        ] {
            assert!(
                !path_sits_inside(&root, &root.join(candidate)),
                "{}",
                candidate
            );
        }
        assert!(path_sits_inside(
            &root,
            &root.join("within/.venv/bin/python")
        ));
        assert!(path_sits_inside(&root, &root.join("loop/.venv/bin/python")));
    }

    /// A raw POSIX candidate that ends in `/` names its last component as a
    /// directory (an empty leaf in Python's `os.path.split`), so it is
    /// resolved WHOLE: a dangling symlink there is followed through its link
    /// text and reads outside. Rust used to keep that leaf and answer inside
    /// where Python answered outside — and the auto-scrub gate consumes this
    /// predicate. MUST MATCH the trailing-slash rows of
    /// `test_dangling_parent_symlink_is_outside`.
    #[cfg(unix)]
    #[test]
    fn trailing_slash_dangling_leaf_symlink_is_outside() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("vco");
        std::fs::create_dir_all(&root).unwrap();
        std::os::unix::fs::symlink(tmp.path().join("outside"), root.join("link")).unwrap();
        std::os::unix::fs::symlink(root.join("not-created-yet"), root.join("within")).unwrap();
        assert!(
            !tmp.path().join("outside").exists(),
            "fixture: the link must dangle"
        );
        let slashed = |name: &str| PathBuf::from(format!("{}/{}", root.display(), name));
        assert!(
            slashed("link").is_dir() == false && slashed("link/").is_dir() == false,
            "fixture: not a directory by either spelling"
        );
        // ACT: the trailing slash resolves the link, so the path leaves the root.
        assert!(
            !path_sits_inside(&root, &slashed("link/")),
            "trailing slash: a dangling leaf symlink is outside"
        );
        // LEAVE-ALONE: without the slash the leaf is kept as spelled (the
        // venv-interpreter rule), and a dangling link that names a missing
        // directory of the SAME root still points inside it, slash or not.
        assert!(path_sits_inside(&root, &slashed("link")));
        assert!(path_sits_inside(&root, &slashed("within")));
        assert!(path_sits_inside(&root, &slashed("within/")));
    }

    // ── v0.2.102 NB-R1: containment survives path indirection ──────────

    /// A symlinked root must not hide a contained exe: the launcher binary
    /// resolves through `$REPO_ROOT/launcher/dist/...` on plenty of installs
    /// where the root itself is reached over a symlink. Pre-fix the raw
    /// string keys differed and the exe read as OUTSIDE (self-update
    /// refused). ACT half of the decision.
    #[cfg(unix)]
    #[test]
    fn exe_under_a_symlinked_root_is_inside() {
        let tmp = tempfile::tempdir().unwrap();
        let real = tmp.path().join("clone");
        let exe = real
            .join("launcher")
            .join("dist")
            .join("linux-x64")
            .join("vct-launcher");
        std::fs::create_dir_all(exe.parent().unwrap()).unwrap();
        std::fs::write(&exe, b"#!/bin/sh\n").unwrap();
        let link = tmp.path().join("link-to-clone");
        std::os::unix::fs::symlink(&real, &link).unwrap();
        assert!(
            exe_is_inside(&link, &exe),
            "a symlinked root must canonicalise before the containment comparison"
        );
        // The reverse shape too: the exe reached THROUGH the symlink, root
        // named directly.
        let exe_via_link = link
            .join("launcher")
            .join("dist")
            .join("linux-x64")
            .join("vct-launcher");
        assert!(exe_is_inside(&real, &exe_via_link));
    }

    /// MCP ownership keeps the file leaf as spelled: a venv's interpreter is
    /// inside even though its target is the system Python. FILE IDENTITY gives
    /// the opposite answer for the same symlink, as the self-update guard must.
    #[cfg(unix)]
    #[test]
    fn venv_chain_inside_root_is_inside() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("vco");
        std::fs::create_dir_all(&root).unwrap();
        let python = venv_python_chain(&root, &tmp.path().join("usr/bin/python3.12"));
        assert!(std::fs::canonicalize(&python).unwrap() != python);
        assert!(path_sits_inside(&root, &python));
        assert!(!exe_is_inside(&root, &python));
    }

    /// LEAVE-ALONE for the self-update guard: an executable located by a
    /// symlink inside the clone but targeting a file outside it is external.
    #[cfg(unix)]
    #[test]
    fn exe_symlink_to_external_file_is_outside() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("vco");
        let external = tmp.path().join("external/vct-launcher");
        std::fs::create_dir_all(external.parent().unwrap()).unwrap();
        std::fs::write(&external, b"#!/bin/sh\n").unwrap();
        let exe = root.join("launcher/dist/linux-x64/vct-launcher");
        std::fs::create_dir_all(exe.parent().unwrap()).unwrap();
        std::os::unix::fs::symlink(&external, &exe).unwrap();
        assert!(!exe_is_inside(&root, &exe));
        let resolved = InstallRoot {
            path: root.clone(),
            source: RootSource::ExeWalk,
            exe: exe.clone(),
        };
        assert_eq!(
            resolved.require_exe_inside(),
            Err(RootError::ExeOutsideClone { clone: root, exe })
        );
    }

    #[cfg(unix)]
    #[test]
    fn dotdot_escape_is_outside_with_missing_or_present_tail() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("vco");
        std::fs::create_dir_all(&root).unwrap();
        let candidate = root.join("../third-party/.venv/bin/python");
        assert!(!path_sits_inside(&root, &candidate));
        let present = tmp.path().join("third-party/.venv/bin/python");
        std::fs::create_dir_all(present.parent().unwrap()).unwrap();
        std::fs::write(&present, b"#!/bin/sh\n").unwrap();
        assert!(!path_sits_inside(&root, &candidate));
    }

    #[cfg(unix)]
    #[test]
    fn symlinked_parent_escape_is_outside_with_missing_or_present_tail() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("vco");
        std::fs::create_dir_all(&root).unwrap();
        let other = tmp.path().join("other-clone");
        std::fs::create_dir_all(&other).unwrap();
        std::os::unix::fs::symlink(&other, root.join("alias")).unwrap();
        let candidate = root.join("alias/.venv/bin/python");
        assert!(!path_sits_inside(&root, &candidate));
        let present = other.join(".venv/bin/python");
        std::fs::create_dir_all(present.parent().unwrap()).unwrap();
        std::fs::write(&present, b"#!/bin/sh\n").unwrap();
        assert!(!path_sits_inside(&root, &candidate));
    }

    #[cfg(unix)]
    #[test]
    fn dotdot_after_symlink_uses_the_alias_target() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("vco");
        std::fs::create_dir_all(&root).unwrap();
        let other = tmp.path().join("elsewhere/clone");
        std::fs::create_dir_all(&other).unwrap();
        std::os::unix::fs::symlink(&other, root.join("alias")).unwrap();
        let candidate = root.join("alias/../x/python");
        assert!(!path_sits_inside(&root, &candidate));
        let present = tmp.path().join("elsewhere/x/python");
        std::fs::create_dir_all(present.parent().unwrap()).unwrap();
        std::fs::write(&present, b"#!/bin/sh\n").unwrap();
        assert!(!path_sits_inside(&root, &candidate));
    }

    #[cfg(unix)]
    #[test]
    fn root_and_candidate_aliases_agree() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("vco");
        std::fs::create_dir_all(root.join(".venv/bin")).unwrap();
        let alias = tmp.path().join("vco-alias");
        std::os::unix::fs::symlink(&root, &alias).unwrap();
        let real = root.join(".venv/bin/python");
        let through_alias = alias.join(".venv/bin/python");
        for (r, c) in [
            (&root, &real),
            (&alias, &real),
            (&root, &through_alias),
            (&alias, &through_alias),
        ] {
            assert!(path_sits_inside(r, c), "{} vs {}", r.display(), c.display());
        }
    }

    #[cfg(unix)]
    #[test]
    fn candidate_equal_to_root_is_inside() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("vco");
        std::fs::create_dir_all(&root).unwrap();
        let alias = tmp.path().join("vco-alias");
        std::os::unix::fs::symlink(&root, &alias).unwrap();
        assert!(path_sits_inside(&root, &root));
        assert!(path_sits_inside(&root, &alias));
        assert!(path_sits_inside(&alias, &root));
        assert!(path_sits_inside(&alias, &alias));
    }

    #[test]
    fn relative_candidate_is_outside() {
        assert!(!path_sits_inside(
            Path::new("relative-root"),
            Path::new("relative-root/.venv/bin/python")
        ));
    }

    /// A literal `C:\\...` directory on POSIX must not turn a Windows-shaped
    /// string into a host path. The answer is identical before and after it
    /// exists because this branch never touches the filesystem.
    #[cfg(unix)]
    #[test]
    fn windows_shapes_ignore_the_host_cwd() {
        let unique = uuid::Uuid::new_v4().simple();
        let literal = PathBuf::from(format!(r"C:\vco-ownership-{unique}"));
        let root = literal.to_string_lossy().into_owned();
        let candidate = format!(r"{root}\.venv\bin\python");
        let before = path_sits_inside(Path::new(&root), Path::new(&candidate));
        std::fs::create_dir_all(&literal).unwrap();
        let after = path_sits_inside(Path::new(&root), Path::new(&candidate));
        std::fs::remove_dir(&literal).unwrap();
        assert!(before);
        assert_eq!(before, after);
        assert!(!path_sits_inside(
            Path::new(r"C:\old"),
            Path::new(r"C:\old\..\third-party\.venv\bin\python")
        ));
    }

    /// LEAVE-ALONE half: an exe genuinely outside the clone stays outside,
    /// symlinked root or not.
    #[cfg(unix)]
    #[test]
    fn exe_outside_a_symlinked_root_stays_outside() {
        let tmp = tempfile::tempdir().unwrap();
        let real = tmp.path().join("clone");
        std::fs::create_dir_all(&real).unwrap();
        let link = tmp.path().join("link-to-clone");
        std::os::unix::fs::symlink(&real, &link).unwrap();
        let exe = tmp.path().join("tmpbin").join("vct-launcher");
        std::fs::create_dir_all(exe.parent().unwrap()).unwrap();
        std::fs::write(&exe, b"#!/bin/sh\n").unwrap();
        assert!(!exe_is_inside(&link, &exe));
        assert!(!exe_is_inside(&real, &exe));
    }

    /// Windows junction twin of the symlink test (compile/run on Windows
    /// only — no CI job runs `cargo test` there today; see the
    /// verification-status note in `vct-launcher-core/src/process.rs` for
    /// the same caveat on another guard). A junction is the shape a `subst`
    /// drive or a mapped network root produces.
    #[cfg(windows)]
    #[test]
    fn exe_behind_a_junction_is_inside() {
        let tmp = tempfile::tempdir().unwrap();
        let real = tmp.path().join("clone");
        let exe = real
            .join("launcher")
            .join("dist")
            .join("windows-x64")
            .join("vct-launcher.exe");
        std::fs::create_dir_all(exe.parent().unwrap()).unwrap();
        std::fs::write(&exe, b"MZ").unwrap();
        let junction = tmp.path().join("link-to-clone");
        let st = std::process::Command::new("cmd")
            .args([
                "/c",
                "mklink",
                "/J",
                &junction.to_string_lossy(),
                &real.to_string_lossy(),
            ])
            .status()
            .expect("spawn cmd for mklink /J");
        assert!(
            st.success(),
            "mklink /J failed (junction creation requires no elevation)"
        );
        assert!(
            exe_is_inside(&junction, &exe),
            "a junction root must canonicalise before the containment comparison"
        );
        let outside = tmp.path().join("tmpbin").join("vct-launcher.exe");
        std::fs::create_dir_all(outside.parent().unwrap()).unwrap();
        std::fs::write(&outside, b"MZ").unwrap();
        assert!(!exe_is_inside(&junction, &outside));
    }

    // ── store-level behaviour (standby / cache write) ──────────────────

    /// Fake store. `standby` flips the standby probe; `cached` is the DB row;
    /// `forbid_io` makes ANY read or write fail the test (the standby proof).
    struct FakeStore {
        standby: bool,
        cached: RefCell<Option<String>>,
        forbid_io: bool,
        writes: Cell<usize>,
        read_error: Option<String>,
    }

    impl FakeStore {
        fn new(standby: bool, cached: Option<&str>) -> Self {
            FakeStore {
                standby,
                cached: RefCell::new(cached.map(str::to_string)),
                forbid_io: standby,
                writes: Cell::new(0),
                read_error: None,
            }
        }
    }

    impl RootStore for FakeStore {
        fn is_update_standby(&self) -> bool {
            self.standby
        }
        fn read_cached_root(&self) -> Result<Option<String>, String> {
            assert!(
                !self.forbid_io,
                "resolver READ launcher.db while it was closed for an update"
            );
            if let Some(e) = &self.read_error {
                return Err(e.clone());
            }
            Ok(self.cached.borrow().clone())
        }
        fn write_cached_root(&self, value: &str) -> Result<(), String> {
            assert!(
                !self.forbid_io,
                "resolver WROTE launcher.db while it was closed for an update"
            );
            self.writes.set(self.writes.get() + 1);
            *self.cached.borrow_mut() = Some(value.to_string());
            Ok(())
        }
    }

    fn clone_tree() -> (tempfile::TempDir, PathBuf) {
        let tmp = tempfile::tempdir().unwrap();
        let clone = tmp.path().join("clone");
        std::fs::create_dir_all(&clone).unwrap();
        std::fs::write(clone.join("vct-module.json"), r#"{"id": "orchestrator"}"#).unwrap();
        (tmp, clone)
    }

    /// The process cache is global; every test that touches it serialises.
    static PROCESS_CACHE_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

    #[test]
    fn standby_returns_the_process_cached_root_and_touches_no_store() {
        let _g = PROCESS_CACHE_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        let (tmp, clone) = clone_tree();
        set_process_root(&clone);
        let store = FakeStore::new(true, None);
        // Exe OUTSIDE the clone: only the process cache can answer.
        let exe = tmp.path().join("tmpbin").join("vct-launcher");
        let r = resolve_with_store(&store, &exe, |_| true).expect("cached root in standby");
        assert_eq!(r.path, clone);
        assert_eq!(r.source, RootSource::DbCache);
        assert_eq!(store.writes.get(), 0);
    }

    #[test]
    fn standby_with_an_empty_process_cache_is_not_found_and_still_writes_nothing() {
        let _g = PROCESS_CACHE_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        *process_cell().write().unwrap() = None;
        let tmp = tempfile::tempdir().unwrap();
        let store = FakeStore::new(true, None);
        let exe = tmp.path().join("tmpbin").join("vct-launcher");
        assert!(matches!(
            resolve_with_store(&store, &exe, |_| true),
            Err(RootError::NotFound { .. })
        ));
        assert_eq!(store.writes.get(), 0);
    }

    #[test]
    fn standby_with_a_real_closed_db_returns_the_cached_root() {
        let _g = PROCESS_CACHE_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        let (tmp, clone) = clone_tree();
        set_process_root(&clone);
        let db = crate::db::Db::open_in_memory().unwrap();
        assert!(
            !db.is_update_standby(),
            "a migrated in-memory test Db is live"
        );
        db.close_for_update().unwrap();
        assert!(db.is_update_standby());
        let exe = tmp.path().join("tmpbin").join("vct-launcher");
        let r = resolve_with_store(&db, &exe, |_| true)
            .expect("standby answers from the process cache");
        assert_eq!(r.path, clone);
        // And the typed guard is what a direct write attempt now meets.
        assert!(db.lock_live().is_err());
    }

    #[test]
    fn walk_hit_is_written_back_act() {
        let _g = PROCESS_CACHE_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        let (_tmp, clone) = clone_tree();
        let store = FakeStore::new(false, None);
        let exe = clone
            .join("launcher")
            .join("dist")
            .join("linux-x64")
            .join("vct-launcher");
        let r = resolve_with_store(&store, &exe, |_| true).unwrap();
        assert_eq!(r.source, RootSource::ExeWalk);
        assert_eq!(store.writes.get(), 1, "a walk hit becomes the sticky cache");
        assert_eq!(
            store.cached.borrow().as_deref(),
            Some(clone.to_string_lossy().as_ref())
        );
        assert_eq!(process_root(), Some(clone));
    }

    #[test]
    fn valid_db_cache_is_not_rewritten_leave_alone() {
        let _g = PROCESS_CACHE_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        let (tmp, clone) = clone_tree();
        let store = FakeStore::new(false, Some(&clone.to_string_lossy()));
        let exe = tmp.path().join("tmpbin").join("vct-launcher");
        let r = resolve_with_store(&store, &exe, |_| true).unwrap();
        assert_eq!(r.source, RootSource::DbCache);
        assert_eq!(store.writes.get(), 0, "a cache hit is never rewritten");
        assert_eq!(
            process_root(),
            Some(clone),
            "a good DB read refreshes the process cache"
        );
    }

    #[test]
    fn not_found_writes_nothing() {
        let _g = PROCESS_CACHE_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        let tmp = tempfile::tempdir().unwrap();
        let store = FakeStore::new(false, None);
        let exe = tmp.path().join("tmpbin").join("vct-launcher");
        assert!(matches!(
            resolve_with_store(&store, &exe, |_| true),
            Err(RootError::NotFound { .. })
        ));
        assert_eq!(store.writes.get(), 0);
    }

    #[test]
    fn cache_rejected_by_the_caller_check_falls_through_to_the_walk() {
        let _g = PROCESS_CACHE_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        let (_tmp, clone) = clone_tree();
        let store = FakeStore::new(false, Some(&clone.to_string_lossy()));
        let exe = clone
            .join("launcher")
            .join("dist")
            .join("linux-x64")
            .join("vct-launcher");
        let r = resolve_with_store(&store, &exe, |_| false).unwrap();
        assert_eq!(r.source, RootSource::ExeWalk);
    }

    #[test]
    fn db_read_error_without_a_walk_hit_is_typed() {
        let _g = PROCESS_CACHE_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        let tmp = tempfile::tempdir().unwrap();
        let mut store = FakeStore::new(false, None);
        store.read_error = Some("disk I/O error".into());
        let exe = tmp.path().join("tmpbin").join("vct-launcher");
        assert_eq!(
            resolve_with_store(&store, &exe, |_| true),
            Err(RootError::Db("disk I/O error".into()))
        );
    }

    // ── W1R-06: the cache is held to the identity rule ────────────────

    /// A pre-0.2.100 launcher wrote `launcher.install_path` from the OLD
    /// structural walk: a user project with `install.py` + `CLAUDE.md` (and a
    /// bundled compose copy) could be cached as "the clone". Act: the walk
    /// finds the real clone, and its hit REPLACES the stale cache.
    #[test]
    fn stale_structural_only_db_cache_falls_through_and_is_replaced_act() {
        let _g = PROCESS_CACHE_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        let (tmp, clone) = clone_tree();
        let proj = tmp.path().join("proj");
        std::fs::create_dir_all(proj.join("infrastructure")).unwrap();
        std::fs::write(proj.join("install.py"), "").unwrap();
        std::fs::write(proj.join("CLAUDE.md"), "").unwrap();
        std::fs::write(
            proj.join("infrastructure").join("docker-compose.yml"),
            "services: {}\n",
        )
        .unwrap();
        assert!(
            looks_like_orchestrator_root(&proj),
            "the fixture must pass the OLD structural rule"
        );
        let store = FakeStore::new(false, Some(&proj.to_string_lossy()));
        let exe = clone
            .join("launcher")
            .join("dist")
            .join("linux-x64")
            .join("vct-launcher");
        let r = resolve_with_store(&store, &exe, |_| true).unwrap();
        assert_eq!(r.path, clone);
        assert_eq!(r.source, RootSource::ExeWalk);
        assert_eq!(
            store.writes.get(),
            1,
            "the identity-checked walk hit replaces the stale cache"
        );
        assert_eq!(
            store.cached.borrow().as_deref(),
            Some(clone.to_string_lossy().as_ref())
        );
        assert_eq!(process_root(), Some(clone));
    }

    /// Leave-alone: a stale structural-only cache and an exe outside every
    /// clone is NotFound — the project is never returned, and nothing is
    /// written (the stale row is not "confirmed" by a rewrite).
    #[test]
    fn stale_structural_only_db_cache_without_a_walk_hit_is_not_found_leave_alone() {
        let _g = PROCESS_CACHE_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        let tmp = tempfile::tempdir().unwrap();
        let proj = tmp.path().join("proj");
        std::fs::create_dir_all(&proj).unwrap();
        std::fs::write(proj.join("install.py"), "").unwrap();
        std::fs::write(proj.join("CLAUDE.md"), "").unwrap();
        let store = FakeStore::new(false, Some(&proj.to_string_lossy()));
        let exe = tmp.path().join("tmpbin").join("vct-launcher");
        assert_eq!(
            resolve_with_store(&store, &exe, |_| true),
            Err(RootError::NotFound { exe: exe.clone() })
        );
        assert_eq!(store.writes.get(), 0);
    }

    /// The standby path answers from the PROCESS cache — it gets the same
    /// identity check (a non-clone process cache is never handed out).
    #[test]
    fn standby_process_cache_failing_identity_is_not_returned() {
        let _g = PROCESS_CACHE_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        let tmp = tempfile::tempdir().unwrap();
        let proj = tmp.path().join("proj");
        std::fs::create_dir_all(&proj).unwrap();
        std::fs::write(proj.join("vct-module.json"), r#"{"id": "dotfiles"}"#).unwrap();
        set_process_root(&proj);
        let store = FakeStore::new(true, None);
        let exe = tmp.path().join("tmpbin").join("vct-launcher");
        assert!(matches!(
            resolve_with_store(&store, &exe, |_| true),
            Err(RootError::NotFound { .. })
        ));
        *process_cell().write().unwrap() = None;
    }

    // ── W1R-16: the update stand-in must stay schema-less ─────────────
    //
    // `is_update_standby` is "in-memory AND empty schema". It is correct only
    // while NO `Db` method issues DDL after `open`: one lazy
    // `CREATE TABLE IF NOT EXISTS` on the managed connection would flip the
    // stand-in to "live" mid-window — `lock_live` would hand it out, writes
    // would land in it and vanish, and `resolve_with_store` would read
    // `app_state` from it (`no such table`).

    /// The lever is real: DDL on a stand-in DOES flip the probe. (This is
    /// why the census below exists.)
    #[test]
    fn ddl_on_the_standin_flips_the_standby_probe() {
        let db = crate::db::Db::open_in_memory().unwrap();
        db.close_for_update().unwrap();
        assert!(db.is_update_standby());
        db.ensure_change_log().unwrap();
        assert!(
            !db.is_update_standby(),
            "lazy DDL turned the stand-in into a 'live' DB"
        );
    }

    /// Behaviour: the public readers/writers the update window can reach
    /// all fail on the stand-in and leave it schema-less.
    #[test]
    fn standin_stays_schema_less_through_db_methods() {
        let db = crate::db::Db::open_in_memory().unwrap();
        db.close_for_update().unwrap();
        let _ = db.app_state_get(APP_STATE_KEY_INSTALL_PATH);
        let _ = db.app_state_set(APP_STATE_KEY_INSTALL_PATH, "/x");
        let _ = db.app_state_set_nonpanicking("k", "v");
        let _ = db.app_state_get_bool("k");
        let _ = db.app_state_delete_like("k%");
        let _ = db.get_orchestrator_root_kg_collection();
        let _ = db.list_projects();
        let _ = db.list_projects_nonpanicking();
        let _ = db.get_project("p");
        let _ = db.list_project_folder_paths();
        let _ = db.ensure_live();
        let _ = RootStore::read_cached_root(&db);
        let _ = RootStore::write_cached_root(&db, "/x");
        assert!(
            db.is_update_standby(),
            "a Db method issued DDL on the update stand-in"
        );
    }

    // W1R-16 lazy-DDL census: moved in v0.2.102 (W6-Z2) to
    // `tests/test_v02102_rust_source_scan_gates.py::RealTreeGates::test_no_lazy_ddl_outside_migrations_census`,
    // which blanks each test-gated item (`tests/common/rust_source.production_source`)
    // instead of truncating.
    // The Rust copy stopped each file at its first column-0 `#[cfg(test)]` — a gated
    // `use`/helper in 20 files, and production code after the test module in 3 more.

    #[test]
    fn resolve_without_db_falls_back_to_the_process_cache_only_after_the_walk() {
        let _g = PROCESS_CACHE_LOCK.lock().unwrap_or_else(|p| p.into_inner());
        let (tmp, clone) = clone_tree();
        let (_tmp2, other) = clone_tree();
        set_process_root(&other);
        // Inside `clone`: the walk wins over the process cache.
        let inside = clone
            .join("launcher")
            .join("dist")
            .join("linux-x64")
            .join("vct-launcher");
        assert_eq!(resolve_without_db(&inside).unwrap().path, clone);
        // Outside any clone: the process cache answers (I-04).
        let outside = tmp.path().join("tmpbin").join("vct-launcher");
        let r = resolve_without_db(&outside).unwrap();
        assert_eq!(r.path, other);
        assert!(r.require_exe_inside().is_err());
    }
}
