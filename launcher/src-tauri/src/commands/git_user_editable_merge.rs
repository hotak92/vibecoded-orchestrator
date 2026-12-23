//! v0.2.24 §A0: per-path 3-way merge for known user-editable files
//! during orchestrator-root updates.
//!
//! Background
//! ----------
//! The orchestrator update (`update_run::run_update`; its git operations
//! live in `update_pipeline`) shells out to `git pull` against
//! `vco_upstream/<branch>`. git refuses the pull
//! with "Your local changes to the following files would be overwritten
//! by merge" whenever a tracked file is BOTH locally-modified AND
//! changed upstream.
//!
//! The orchestrator's own CLAUDE.md EXPLICITLY ENCOURAGES users to
//! edit `CLAUDE.md`, `.claude/CONTEXT_STATE.md`, `.claude/MEMORY.md`,
//! and `knowledge/**/*.md`. That means every 3rd-party user hits this
//! wall the first time upstream touches any of those files.
//!
//! What this module does
//! ---------------------
//! This module sits between the update pipeline's git operations
//! (`update_pipeline::{reconcile_and_pull, merge_upstream}`) and the bare
//! `git pull` they run. It:
//!
//!   1. Walks the diff `<merge-base>..<upstream-tip>`.
//!   2. For each file ALSO in `git status --porcelain` (locally edited)
//!      AND matching one of the hardcoded `USER_EDITABLE_PATTERNS`:
//!         - Runs `git merge-file --stdout -p OURS BASE THEIRS`
//!           (git's 3-way text merge primitive — ships with every
//!           git install, no extra deps).
//!         - Clean merge → writes merged bytes back to the working tree
//!           and `git add`s the file. The CALLER then `git commit`s
//!           all staged blobs as a single synthetic "vco: pre-merge
//!           user-editable files via A0" commit (see
//!           `installer::run_pre_merge_user_editable`). The commit is
//!           load-bearing: git's pre-merge cleanliness check only
//!           accepts a working tree as "ready for merge" when staged
//!           changes are also COMMITTED — a bare `git add` leaves the
//!           staged blob differing from BOTH HEAD's and upstream-tip's
//!           blob, and `git pull --ff-only` / `git pull --no-rebase`
//!           still aborts with "Your local changes would be overwritten
//!           by merge". So the flow is: **pre-merge → stage → commit
//!           → pull**.
//!         - Conflict (exit 1 from `merge-file`) → leaves the LOCAL
//!           content in place and writes the upstream version
//!           side-by-side as `<path>.from-upstream-<short_sha>`. (v0.2.95 R1:
//!           a RENDERED path normally never reaches this leg — the
//!           RENDERED_LOCAL reconcile above resolves it first and this loop
//!           skips it. v0.2.97: when the reconcile declined and a rendered path
//!           DOES conflict here, no sidecar is written for it either; the ones
//!           older launchers parked are reaped + recorded by install.py's
//!           re-render, `vco_lib/rendered_root_files.py::reap_stale_sidecars`.) Emits
//!           an `orchestrator_user_modified_preserved` deferral entry so
//!           the launcher's UPDATE_DEFERRED.md viewer shows the user
//!           where to find the upstream version + how to accept it.
//!           The sidecar path is NOT auto-committed — the user's pull
//!           will fail through the existing B4 conflict modal flow.
//!
//! Files NOT in the allowlist are passed through untouched — `git pull`
//! handles them normally (and if they conflict, the existing B4 modal
//! flow surfaces the error).
//!
//! Cross-OS
//! --------
//! - `git merge-file` is part of standard git on Linux/macOS/Windows.
//! - Glob matching uses `globset` with `case_insensitive(true)` so the
//!   allowlist works on case-folding filesystems (HFS+/APFS/NTFS).
//! - Temp files for the 3-way merge are created via `tempfile` (same
//!   dep already in the workspace).
//! - Subprocess invocations use `tokio::process::Command`, matching the
//!   rest of the install/update flow.
//!
//! Allowlist (hardcoded, see `USER_EDITABLE_PATTERNS`)
//! ---------------------------------------------------
//! The allowlist is intentionally HARDCODED. These are all RELATIVE paths
//! against the orchestrator clone root, so they're portable across machines.
//! `USER_EDITABLE_PATTERNS` is the canonical list — extend it there (it was
//! extended in v0.2.71 to cover `.gitignore` / `.gitattributes` / `README.md`
//! / `docs/**/*.md`). A configurable per-project override file was floated in
//! v0.2.24 but deliberately NOT built — no user demand surfaced across 45+
//! releases, and a hardcoded list keeps the trust boundary auditable in one
//! place (a config file would let any repo silently widen what auto-merges).
//!
//! Third bias class — RENDERED_LOCAL (v0.2.95 R1)
//! ----------------------------------------------
//! The two hardcoded lists below are joined by a THIRD class whose members are
//! NOT hardcoded here: the paths install.py RENDERS, read from the shared table
//! `vco_lib/rendered_root_files.toml` (`CLAUDE.md` today). A rendered path is
//! divergent on every install BY DESIGN, so when upstream also edits the
//! tracked copy the pair (locally-modified ∩ upstream-changed) forces the
//! divergence modal — which is what every 0.2.93→0.2.94 updater hit.
//! `resolve_rendered_files_keep_local` resolves it BEFORE the pull by advancing
//! the tracked blob to upstream's while leaving the rendered working-tree copy
//! untouched; install.py then re-renders the AUTO block from the new template
//! and records a `rendered_file_upstream_changed` row. See the RENDERED_LOCAL
//! section further down for the mechanics, the data-safety argument and why a
//! `.gitattributes merge=ours` driver cannot do this job.
//!
//! Sibling allowlist — `GENERATED_RELEASE_CONTROLLED_PATTERNS` (v0.2.89)
//! --------------------------------------------------------------------
//! `USER_EDITABLE_PATTERNS` is one of TWO hardcoded bias lists that share the
//! same globset mechanics but resolve divergence in OPPOSITE directions. Its
//! sibling, `GENERATED_RELEASE_CONTROLLED_PATTERNS`, holds GENERATED /
//! RELEASE-CONTROLLED artifacts (`launcher/package.json`,
//! `launcher/package-lock.json`, `launcher/src-tauri/Cargo.lock`,
//! `launcher/dist/**`) whose bias is TAKE-UPSTREAM: on divergence (committed
//! or working-tree) the update flow resolves them to upstream's blob instead
//! of surfacing the divergence modal, because on an installed instance those
//! files carry no hand-authored local value (they're regenerable derivatives
//! and CI-tested shipped artifacts). USER_EDITABLE preserves local content;
//! GENERATED_RELEASE_CONTROLLED discards it in favour of upstream. The two
//! lists MUST stay DISJOINT — a path may never live in both (one bias per
//! path), enforced by the
//! `user_editable_and_generated_allowlists_are_disjoint` unit test.

use std::path::{Path, PathBuf};

use globset::{GlobSet, GlobSetBuilder};
use vct_launcher_core::process::CommandExt as _;

/// Hardcoded allowlist of paths the orchestrator considers
/// user-editable. Each entry is a `globset` pattern interpreted
/// RELATIVE to the orchestrator clone root. Patterns are matched
/// case-insensitively so the allowlist works on case-folding
/// filesystems (HFS+/APFS/NTFS).
///
/// The set is intentionally narrow. Adding entries here is a deliberate
/// trust decision — once a path is on the list, divergent edits won't
/// block the orchestrator update (they'll merge or sidecar). Files NOT
/// on the list fall through to git's default behaviour, which is what
/// we want for protected paths like `vco_lib/*.py`, `launcher/**/*.rs`,
/// etc. (the user should NOT routinely edit those, so a divergent pull
/// is a real signal of breakage).
pub(crate) const USER_EDITABLE_PATTERNS: &[&str] = &[
    // The user-facing CLAUDE.md is the most-edited file by far — every
    // project adds its own Dev Constraints / KG conventions to it.
    //
    // v0.2.95 R1: it is ALSO a RENDERED root file, and the RENDERED_LOCAL
    // reconcile runs first and resolves it. Its membership here is the
    // FALLBACK bias for the case where that reconcile declines to act (a git
    // failure, or an upstream change this class does not model yet) — both
    // classes preserve local content, so this is a refinement, not a second
    // opinion. Do NOT read this entry as "CLAUDE.md is 3-way merged": it is
    // only 3-way merged when the rendered reconcile did nothing for it.
    "CLAUDE.md",
    // Gitignored anyway, but defense-in-depth: if a user adds it to
    // their fork's tracked set, we still want non-blocking merges.
    "CLAUDE.local.md",
    // All KG nodes — high-write area.
    "knowledge/**/*.md",
    // The session-start hooks WRITE to this file. By design, every
    // session leaves a divergent commit-or-uncommitted edit here.
    ".claude/CONTEXT_STATE.md",
    // Auto-memory file the launcher and Claude both append to.
    ".claude/MEMORY.md",
    // Top-level HANDOFF-*.md files — convention for between-session
    // handoff notes. Usually gitignored but tracked in some forks.
    "HANDOFF-*.md",
    // .gitignore / .gitattributes are append-structured declarative files
    // (NOT executable): a clean line-based 3-way merge of them is correct by
    // construction (there is no "semantically broken .gitignore" the way a
    // mis-merged .py/.rs can be). Forks routinely append their own ignore
    // rules, and upstream edits these periodically. Adding them to the A0
    // allowlist means a NON-overlapping divergent edit (local appends at the
    // top / upstream appends at the bottom, or vice-versa) folds cleanly via
    // the per-path 3-way merge instead of poisoning the WHOLE auto-merge into
    // the divergence modal.
    //
    // IMPORTANT accuracy note (corrected by the v0.2.71 adversarial review —
    // an earlier comment OVERSTATED this): the A0 launcher path uses
    // `git merge-file`, a low-level primitive that does NOT consult
    // `.gitattributes` merge drivers. So the `.gitattributes merge=union`
    // entries do NOT help the launcher A0 path. The common BOTH-append-at-EOF
    // case (local and upstream each append a DIFFERENT rule at the end, an
    // OVERLAPPING diff region) therefore CONFLICTS under merge-file → A0
    // sidecars the upstream copy + writes a deferral (no data loss), it does
    // NOT silently union-fold. The `merge=union` driver is a SEPARATE,
    // FORWARD-ONLY safety net that applies ONLY to hand-run `git pull` /
    // `git merge` (which DO consult `.gitattributes`), never to this A0 path.
    // See `pre_merge_gitignore_overlapping_append_conflicts` (the honest test)
    // and the v0.2.71 update-reconciliation work. Deliberately NOT extended to
    // *.py / *.rs / install.py / *.toml / templates/** — those are protected
    // code where a textually-clean merge can be silently semantically broken,
    // so a divergent pull there should surface the modal as a real breakage
    // signal.
    ".gitignore",
    ".gitattributes",
    // README.md and docs/**/*.md are declarative Markdown (high upstream
    // churn): same text-clean==correct property. On a genuine conflict the
    // A0 path sidecars the upstream copy + writes a deferral, so no data loss.
    "README.md",
    "docs/**/*.md",
];

/// v0.2.89 — hardcoded allowlist of GENERATED / RELEASE-CONTROLLED paths. Bias =
/// TAKE UPSTREAM: on divergence (committed or working-tree) the update flow
/// resolves these to upstream's blob instead of surfacing the divergence modal.
/// This is the INVERSE of `USER_EDITABLE_PATTERNS` (preserve-local) — a path
/// must NEVER appear in both lists (enforced by the
/// `user_editable_and_generated_allowlists_are_disjoint` unit test). Each entry
/// is a `globset` pattern interpreted RELATIVE to the orchestrator clone root,
/// matched case-insensitively (HFS+/APFS/NTFS) with `\`→`/` normalisation.
///
/// Per-entry trust decision (argued the way the module doc-comment argues the
/// user-editable exclusions):
///
/// * `launcher/package-lock.json` — pure npm artifact, deterministically
///   derived from package.json. Upstream's copy is the exact lockfile CI built
///   and released against and it carries security pins (the incident's
///   `immutable 4.3.9` HIGH-advisory fix). A local divergence is an
///   `npm install` side-effect or an unpushed local bump — both regenerable,
///   zero hand-authored value. Upstream refreshes it essentially every release,
///   so a divergent fork conflicts on EVERY future update — the canonical
///   "expected conflict". Take-upstream matched the correct human resolution in
///   the field.
///
/// * `launcher/package.json` — carries the `version` field (bumped by upstream
///   EVERY release → any local edit guarantees a RECURRING conflict forever),
///   dep pins, and scripts. An INSTALLED instance cannot even consume a
///   package.json edit without a full source-rebuild pipeline; someone
///   genuinely developing the launcher does that in a dev clone and contributes
///   upstream — not the launcher-GUI-update audience this flow serves (same
///   audience argument the module doc makes for excluding `*.rs`). Residual
///   risk (a fork deliberately maintaining local pins) is bounded by the audit
///   deferral naming exactly what was overwritten and by full recovery for the
///   committed case (the fork's original commit stays reachable in history).
///
/// * `launcher/src-tauri/Cargo.lock` — same class as package-lock:
///   cargo-generated, upstream ships the CI-tested pin set, and the per-release
///   workspace-crate version bump propagates into it every release. A
///   compile-from-source fork that ran `cargo update` (or built with a newer
///   toolchain that touched the lockfile) diverges → guaranteed conflict on the
///   next update. Deliberately NOT including `Cargo.toml` / `tauri.conf.json` /
///   `pyproject.toml` / `vct-module.json` / `CHANGELOG.md`: those are
///   hand-authored manifests/config where a local edit is a MEANINGFUL signal
///   the modal should surface (same "protected code" reasoning as the module
///   doc's exclusion of `*.py`/`*.rs`/`*.toml`). Start narrow; widen only on
///   field evidence.
///
/// * `launcher/dist/**` — the compiled launcher/hub/updater binaries plus their
///   `metadata.json` / `*.metadata.json` sidecars. Take-upstream is the right
///   resolution because upstream's blob IS the release artifact: for a
///   binary-download user it is literally the binary they are supposed to run,
///   and for a compile-from-source user `install.py --update` re-derives it
///   from their own build. Including the glob closes the two cases the
///   pop-probe's dist EXCLUSION only softened (uncommitted-dirty dist still hit
///   the autostash-pop modal; committed-divergent dist still hit the B4 modal).
///
///   CORRECTED v0.2.91 (WI-6): the original rationale here claimed the
///   merge-time content is "moot because `install.py --update` regenerates
///   these immediately after the merge". That is FALSE for the primary
///   (binary-download) audience — install.py's `_refresh_dist_binary_after_rebuild`
///   only swaps when a freshly CARGO-BUILT `target/release/vct-launcher-temp`
///   exists, so a download user's dist tree is never regenerated by it. Taking
///   upstream's blob is therefore not a throwaway; it is the delivery itself,
///   which is exactly why WI-1..WI-3 had to make sure those bytes actually
///   reach the canonical path. v0.2.91 also gives install.py a real
///   `git checkout -- launcher/dist/<arch>/` restore leg
///   (`vco_lib.dist_binary_repair`), so the "install.py fixes dist afterwards"
///   claim is now true — by construction rather than by assumption.
pub(crate) const GENERATED_RELEASE_CONTROLLED_PATTERNS: &[&str] = &[
    "launcher/package.json",
    "launcher/package-lock.json",
    "launcher/src-tauri/Cargo.lock",
    "launcher/dist/**",
];

/// Per-file resolution outcome from the pre-pull merge attempt.
#[derive(Debug, Clone)]
pub(crate) struct MergeOutcome {
    /// Path relative to the orchestrator clone root.
    pub path: PathBuf,
    pub kind: MergeOutcomeKind,
}

#[derive(Debug, Clone)]
pub(crate) enum MergeOutcomeKind {
    /// Upstream had no change OR user matched upstream byte-for-byte.
    /// Either way, no action was needed; included in the result list
    /// so the caller can introspect (mostly useful for tests).
    NoChange,
    /// 3-way merge succeeded, working tree updated, file staged.
    Merged {
        ours_sha: String,
        theirs_sha: String,
    },
    /// 3-way merge produced conflict markers. Local content was kept
    /// in place; upstream content was written as a sidecar at
    /// `upstream_sidecar_path`. Caller should emit a deferral entry.
    PreservedWithUpstreamSidecar {
        upstream_sidecar_path: PathBuf,
        ours_sha: String,
        theirs_sha: String,
    },
    /// v0.2.97: 3-way merge of a RENDERED root file (`vco_lib/rendered_root_files.toml`)
    /// produced conflict markers. The local copy was kept in place and NO sidecar
    /// was written — upstream's tracked copy is the placeholder install.py
    /// replaces, so there is nothing to adopt. Nothing is staged or committed,
    /// so the follow-up pull is routed exactly as for any tracked-modified file
    /// (`resolve_divergence_pull_plan`: the autostash pop-probe folds it in when
    /// the pop is clean, otherwise `--ff-only` and the divergence dialog).
    /// Recorded in the SAME `orchestrator_user_modified_preserved` entry as
    /// every other pre-merge outcome, so a skipped conflict is never an
    /// unexplained dialog and never an untraceable non-event.
    RenderedConflictKeptLocal {
        ours_sha: String,
        theirs_sha: String,
    },
}

impl MergeOutcome {
    /// True when this outcome contributes to a deferral entry. Auto-merged,
    /// sidecar-preserved and rendered-conflict-kept files all do — the user
    /// benefits from knowing what changed even on clean merges, and a kept
    /// rendered copy is the only line explaining a divergence dialog.
    pub(crate) fn is_actionable_for_deferral(&self) -> bool {
        matches!(
            self.kind,
            MergeOutcomeKind::Merged { .. }
                | MergeOutcomeKind::PreservedWithUpstreamSidecar { .. }
                | MergeOutcomeKind::RenderedConflictKeptLocal { .. }
        )
    }
}

/// True when any outcome in the list produced a synthetic pre-merge
/// commit (i.e., at least one `Merged` variant). The caller of
/// `run_pre_merge_user_editable` uses this to decide whether the
/// follow-up `git pull --ff-only` will inevitably fail with non-FF
/// (because the synthetic commit advances local HEAD past upstream)
/// and should pre-emptively route to the rebase path instead of
/// surfacing the B4 modal for the common user-editable-edit case.
pub(crate) fn any_outcome_produced_synthetic_commit(outcomes: &[MergeOutcome]) -> bool {
    outcomes
        .iter()
        .any(|o| matches!(o.kind, MergeOutcomeKind::Merged { .. }))
}

/// Best-effort: compute the merge base (common ancestor SHA) between
/// HEAD and `vco_upstream/<branch>`. Returns `Ok(None)` when the
/// upstream ref isn't fetched yet (caller should treat as "nothing to
/// pre-merge"). Returns `Err` only on subprocess spawn failure.
pub(crate) async fn compute_base_sha(
    install_path: &Path,
    upstream_branch: &str,
) -> Result<Option<String>, String> {
    let remote_ref = format!(
        "{}/{}",
        crate::commands::self_update::VCO_UPSTREAM_REMOTE,
        upstream_branch,
    );
    let out = tokio::process::Command::new("git")
        .silent()
        .args(["merge-base", "HEAD", &remote_ref])
        .current_dir(install_path)
        .output()
        .await
        .map_err(|e| format!("git merge-base spawn failed: {}", e))?;
    if !out.status.success() {
        // `git merge-base` exits non-zero when one of the refs is
        // missing (e.g. vco_upstream not fetched yet). Treat as "we
        // can't pre-merge today" — caller falls back to bare `git pull`.
        return Ok(None);
    }
    let sha = String::from_utf8_lossy(&out.stdout).trim().to_string();
    if sha.is_empty() {
        Ok(None)
    } else {
        Ok(Some(sha))
    }
}

/// Best-effort: resolve `vco_upstream/<branch>` to a concrete SHA. We
/// `rev-parse` locally rather than `ls-remote` because the caller is
/// about to merge a SPECIFIC tip — using ls-remote would race with
/// upstream pushes that landed between the merge-base lookup and the
/// `git pull`.
pub(crate) async fn compute_theirs_sha(
    install_path: &Path,
    upstream_branch: &str,
) -> Result<Option<String>, String> {
    let remote_ref = format!(
        "{}/{}",
        crate::commands::self_update::VCO_UPSTREAM_REMOTE,
        upstream_branch,
    );
    let out = tokio::process::Command::new("git")
        .silent()
        .args(["rev-parse", &remote_ref])
        .current_dir(install_path)
        .output()
        .await
        .map_err(|e| format!("git rev-parse spawn failed: {}", e))?;
    if !out.status.success() {
        return Ok(None);
    }
    let sha = String::from_utf8_lossy(&out.stdout).trim().to_string();
    if sha.is_empty() {
        Ok(None)
    } else {
        Ok(Some(sha))
    }
}

/// List files changed between `<base>` and `<theirs>` (the would-be
/// merge target). Used to scope the pre-merge work to ONLY files
/// upstream actually touched. `git diff --name-only A...B` includes
/// renames as both old + new paths (we get both names).
async fn list_diff_files(
    install_path: &Path,
    base: &str,
    theirs: &str,
) -> Result<Vec<String>, String> {
    let spec = format!("{}...{}", base, theirs);
    let out = tokio::process::Command::new("git")
        .silent()
        .args(["diff", "--name-only", "-z", &spec])
        .current_dir(install_path)
        .output()
        .await
        .map_err(|e| format!("git diff (upstream files) failed: {}", e))?;
    if !out.status.success() {
        // Best-effort: empty list means no pre-merge work. The bare
        // `git pull` later will surface the real error.
        return Ok(Vec::new());
    }
    Ok(crate::commands::git_cmd::parse_z_paths(&out.stdout))
}

/// List paths with unstaged working-tree modifications. We only want
/// paths the user actually touched — staged-but-unchanged-on-disk paths
/// don't need 3-way merging.
///
/// Parsing: `git status --porcelain -z` lines look like
///   `XY <path>\0` where X = staged status, Y = unstaged status.
/// We want Y in {`M`, `A`, `D`, `?`} OR X in {`M`, `A`, `D`} — any
/// kind of local divergence from HEAD warrants consideration.
///
/// Rename entries are special: `git status --porcelain -z` emits them
/// as `R  <new>\0<old>\0` (or `RM <new>\0<old>\0`, etc.) — TWO
/// NUL-terminated records per rename. We accept the `<new>` record
/// (the post-rename path is the one a 3-way merge cares about) and
/// SKIP the immediately-following `<old>` record (it's metadata, not
/// a standalone status line). The same logic applies to copies (`C`).
async fn list_locally_modified(install_path: &Path) -> Result<Vec<String>, String> {
    let out = tokio::process::Command::new("git")
        .silent()
        .args(["status", "--porcelain", "-z"])
        .current_dir(install_path)
        .output()
        .await
        .map_err(|e| format!("git status spawn failed: {}", e))?;
    if !out.status.success() {
        return Ok(Vec::new());
    }
    let raw = out.stdout;
    let mut paths = Vec::new();
    // Split on NUL: `git status -z` emits NUL-terminated records.
    // Collect records first so we can skip the trailing `<old>` record
    // of a rename/copy in a single forward pass.
    let records: Vec<&[u8]> = raw.split(|b| *b == 0).collect();
    let mut i = 0;
    while i < records.len() {
        let record = records[i];
        if record.len() < 4 {
            // Each record is at least "XY <path>" (3 bytes minimum, +1
            // for the path). Empty trailing record from the split is
            // expected; just advance.
            i += 1;
            continue;
        }
        // Bytes [0..2] are the two-char status code; [2] is space; [3..]
        // is the path. Skip purely-unmodified rows (shouldn't appear in
        // --porcelain output, but be defensive).
        let xy = &record[..2];
        if xy == b"  " {
            i += 1;
            continue;
        }
        let path = match std::str::from_utf8(&record[3..]) {
            Ok(s) => s.to_string(),
            // Non-UTF8 paths are rare but possible; we skip them rather
            // than panic. They won't be in our allowlist anyway (the
            // allowlist is ASCII-only).
            Err(_) => {
                i += 1;
                continue;
            }
        };
        if !path.is_empty() {
            paths.push(path);
        }
        // Rename/copy: skip the immediately-following `<old>` record.
        // Both `R` and `C` use the two-record format whether they appear
        // in the staged (X) or unstaged (Y) position.
        if record[0] == b'R' || record[0] == b'C' || record[1] == b'R' || record[1] == b'C' {
            i += 2;
        } else {
            i += 1;
        }
    }
    Ok(paths)
}

/// Read the BLOB content of `path` at revision `sha` via `git show`.
/// Returns `Ok(None)` when the path doesn't exist at that revision
/// (treat as "empty" in the 3-way merge — git merge-file does the same).
async fn read_blob_at_rev(
    install_path: &Path,
    sha: &str,
    path: &str,
) -> Result<Option<Vec<u8>>, String> {
    let spec = format!("{}:{}", sha, path);
    let out = tokio::process::Command::new("git")
        .silent()
        .args(["show", &spec])
        .current_dir(install_path)
        .output()
        .await
        .map_err(|e| format!("git show spawn failed: {}", e))?;
    if !out.status.success() {
        // Treat "path not in this revision" as None. Stderr usually
        // says "fatal: path '<x>' does not exist in '<sha>'".
        return Ok(None);
    }
    Ok(Some(out.stdout))
}

/// `raw`, the content of the working-tree file `path`, as git would store it.
///
/// Git does not compare a file with its blob byte for byte: with
/// `core.autocrlf=true` (Git for Windows' default) every checked-out text file
/// has CRLF while the blob has LF, and under an `eol=lf` attribute a file an
/// editor saved with CRLF still holds the same content. Every comparison or
/// merge of a working-tree file with a blob goes through here, or such a file
/// reads as changed on every line.
///
/// Git itself does the conversion (`hash-object --path` applies the config and
/// the attributes). `blob` is what the result is compared with: when it holds
/// CRLF, git leaves the file's line endings alone, and so does this. A file
/// without CRLF costs no git call, and a git failure answers `raw`.
async fn as_git_stores_it(install_path: &Path, path: &str, raw: &[u8], blob: &[u8]) -> Vec<u8> {
    if !has_crlf(raw) || has_crlf(blob) || raw.contains(&0u8) {
        return raw.to_vec();
    }
    match stored_form(install_path, path, raw).await {
        Ok(stored) if stored == without_crlf(raw) => stored,
        // More than line endings (`ident`, an encoding, a filter): the merged
        // result could not be turned back into the user's form.
        Ok(_) => raw.to_vec(),
        Err(e) => {
            tracing::warn!(
                "[vct] could not ask git how it stores {} ({}) - comparing it byte for byte",
                path,
                e
            );
            raw.to_vec()
        }
    }
}

fn has_crlf(bytes: &[u8]) -> bool {
    bytes.windows(2).any(|w| w == b"\r\n")
}

fn without_crlf(bytes: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(bytes.len());
    for (i, b) in bytes.iter().enumerate() {
        if *b != b'\r' || bytes.get(i + 1) != Some(&b'\n') {
            out.push(*b);
        }
    }
    out
}

async fn stored_form(install_path: &Path, path: &str, raw: &[u8]) -> Result<Vec<u8>, String> {
    use tokio::io::AsyncWriteExt as _;

    let mut child = tokio::process::Command::new("git")
        .silent()
        // `safecrlf=true` would refuse the conversion instead of doing it.
        .args(["-c", "core.safecrlf=false", "hash-object", "-w", "--stdin"])
        .arg(format!("--path={path}"))
        .current_dir(install_path)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::null())
        .spawn()
        .map_err(|e| format!("git hash-object spawn failed: {e}"))?;
    // hash-object reads stdin to its end before it prints, so writing all of
    // it first cannot block. Dropping the handle closes the pipe.
    let mut stdin = child.stdin.take().ok_or("git hash-object has no stdin")?;
    stdin
        .write_all(raw)
        .await
        .map_err(|e| format!("write to git hash-object failed: {e}"))?;
    drop(stdin);
    let out = child
        .wait_with_output()
        .await
        .map_err(|e| format!("git hash-object failed: {e}"))?;
    if !out.status.success() {
        return Err(format!("git hash-object: {}", out.status));
    }
    let oid = String::from_utf8_lossy(&out.stdout).trim().to_string();
    let blob = tokio::process::Command::new("git")
        .silent()
        .args(["cat-file", "blob", &oid])
        .current_dir(install_path)
        .output()
        .await
        .map_err(|e| format!("git cat-file spawn failed: {e}"))?;
    if !blob.status.success() {
        return Err(format!("git cat-file: {}", blob.status));
    }
    Ok(blob.stdout)
}

/// `content` (LF, as stored) with the line endings of the user's file: CRLF
/// when git's conversion took CRLF out of it (`raw` -> `stored`). A file that
/// mixes both gets the one most of its lines have.
fn with_line_endings_of(raw: &[u8], stored: &[u8], content: &[u8]) -> Vec<u8> {
    let lines = raw.iter().filter(|b| **b == b'\n').count();
    let crlf = raw.windows(2).filter(|w| w == b"\r\n").count();
    if raw == stored || has_crlf(content) || crlf * 2 < lines {
        return content.to_vec();
    }
    let mut out = Vec::with_capacity(content.len() + content.len() / 32);
    for b in content {
        if *b == b'\n' {
            out.push(b'\r');
        }
        out.push(*b);
    }
    out
}

/// Tell git's index about tracked files that differ from it in line endings
/// only (an editor or a script saved an `eol=lf` file with CRLF).
///
/// `git status` lists such a file as modified, and `git pull` refuses to
/// update over it, although `git diff` shows nothing: git compares the size
/// before the content. `git add` of an unchanged file stores nothing new; it
/// records the size, and the file counts as unmodified. The file on disk is
/// not touched. Best-effort: on any failure the file stays "modified", as
/// before. Returns the settled paths.
pub(crate) async fn settle_line_ending_only_changes(install_path: &Path) -> Vec<String> {
    // `git add` would mark a conflicted path as resolved.
    if merge_or_rebase_in_progress(install_path).is_some() {
        return Vec::new();
    }
    let Some(listed) = nul_separated(install_path, &["ls-files", "--modified", "-z"]).await else {
        return Vec::new();
    };
    if listed.is_empty() {
        return Vec::new();
    }
    // Real changes, deletions, mode changes and unmerged paths are all in here.
    let Some(changed) = nul_separated(
        install_path,
        // A moved submodule counts, whatever `diff.ignoreSubmodules` says.
        &["diff", "--name-only", "-z", "--ignore-submodules=none"],
    )
    .await
    else {
        return Vec::new();
    };
    let changed: std::collections::HashSet<String> = changed.into_iter().collect();
    let mut same: Vec<String> = listed
        .into_iter()
        .filter(|p| !changed.contains(p))
        .collect();
    same.dedup();
    let mut settled = Vec::new();
    // Chunked: a Windows command line holds 32 767 characters.
    for chunk in same.chunks(50) {
        settled.extend(add_unchanged(install_path, chunk).await);
    }
    settled
}

/// `git add` of files whose content the index already has. One that was edited
/// since it was listed must not end up staged: its index entry is put back.
/// Returns the paths whose entry kept its content.
async fn add_unchanged(install_path: &Path, paths: &[String]) -> Vec<String> {
    let Some(before) = index_entries(install_path, paths).await else {
        return Vec::new();
    };
    let mut add = vec!["-c", "core.safecrlf=false", "add", "--"];
    add.extend(paths.iter().map(String::as_str));
    if let Err(e) = git_index_write(install_path, &add).await {
        tracing::warn!(
            "[vct] could not settle files that differ in line endings only: {}",
            e
        );
        return Vec::new();
    }
    let after = match index_entries(install_path, paths).await {
        Some(after) => after,
        // Asked twice. Without an answer every entry is put back: nothing of
        // the user's may stay staged, and the files are only not settled.
        None => index_entries(install_path, paths).await.unwrap_or_default(),
    };
    let mut same = Vec::new();
    for path in paths {
        let Some(entry) = before.get(path) else {
            continue;
        };
        if after.get(path) == Some(entry) {
            same.push(path.clone());
            continue;
        }
        let info = format!("{entry},{path}");
        if let Err(e) = git_index_write(
            install_path,
            &["update-index", "--add", "--cacheinfo", &info],
        )
        .await
        {
            tracing::warn!(
                "[vct] {} was edited meanwhile and stays staged: {}",
                path,
                e
            );
        }
    }
    same
}

/// `path -> "mode,oid"` of the tracked, unconflicted ones among `paths`.
async fn index_entries(
    install_path: &Path,
    paths: &[String],
) -> Option<std::collections::HashMap<String, String>> {
    let mut args = vec!["--literal-pathspecs", "ls-files", "--stage", "-z", "--"];
    args.extend(paths.iter().map(String::as_str));
    let records = nul_separated(install_path, &args).await?;
    Some(
        records
            .iter()
            .filter_map(|r| {
                let (meta, path) = r.split_once('\t')?;
                let mut meta = meta.split(' ');
                let (mode, oid, stage) = (meta.next()?, meta.next()?, meta.next()?);
                (stage == "0").then(|| (path.to_string(), format!("{mode},{oid}")))
            })
            .collect(),
    )
}

/// A git command that writes the index. Another git process (the launcher's
/// own `git status`) can hold the index lock for a moment: it is tried again.
async fn git_index_write(install_path: &Path, args: &[&str]) -> Result<(), String> {
    let mut waits = [200u64, 500, 1000, 2000].into_iter();
    loop {
        let out = tokio::process::Command::new("git")
            .silent()
            .arg("--literal-pathspecs")
            .args(args)
            .current_dir(install_path)
            .output()
            .await
            .map_err(|e| format!("git spawn failed: {e}"))?;
        if out.status.success() {
            return Ok(());
        }
        let said = String::from_utf8_lossy(&out.stderr).trim().to_string();
        match waits.next() {
            Some(ms) if said.contains("index.lock") => {
                tokio::time::sleep(std::time::Duration::from_millis(ms)).await;
            }
            _ => return Err(said),
        }
    }
}

/// The records of a `-z` git listing; `None` when git failed or a path is not
/// UTF-8 (then nothing can be said about it).
async fn nul_separated(install_path: &Path, args: &[&str]) -> Option<Vec<String>> {
    let out = tokio::process::Command::new("git")
        .silent()
        .args(args)
        .current_dir(install_path)
        .output()
        .await
        .ok()?;
    if !out.status.success() {
        return None;
    }
    let text = String::from_utf8(out.stdout).ok()?;
    Some(
        text.split('\0')
            .filter(|p| !p.is_empty())
            .map(str::to_string)
            .collect(),
    )
}

/// v0.2.78 ITEM #0 — byte-identity classifier (ONE shared home for F1+F2).
///
/// Compare the on-disk bytes of `path` (relative to `install_path`) against
/// the blob that revision `theirs` would bring in for that path. Returns
/// `true` ONLY on an exact match of the content as git would store it
/// ([`as_git_stores_it`]: line endings git converts do not count) — never
/// mtime/size (data-safety rule: auto-resolve only on identity). Used by BOTH:
///   * F1 — a TRACKED uncommitted file whose content == the incoming upstream
///     blob is not a real conflict → auto-restore (`git checkout -- <f>`).
///   * F2 — an UNTRACKED file colliding with an incoming upstream-ADDED blob;
///     if byte-identical (our stale mirror / a superseded copy) → auto-remove
///     the local file so the merge brings in the tracked version.
///
/// Reuses `read_blob_at_rev` (the existing `git show <sha>:<path>` reader) for
/// the incoming side. A missing incoming blob (`Ok(None)`) or an unreadable
/// local file → `false` (conservative: not identical ⇒ never auto-resolve).
pub(crate) async fn local_matches_incoming_blob(
    install_path: &Path,
    theirs: &str,
    path: &str,
) -> bool {
    let incoming = match read_blob_at_rev(install_path, theirs, path).await {
        Ok(Some(bytes)) => bytes,
        // No incoming blob, or a git error: cannot prove identity → not a match.
        Ok(None) | Err(_) => return false,
    };
    let abs = install_path.join(path);
    match tokio::fs::read(&abs).await {
        Ok(local_bytes) => {
            as_git_stores_it(install_path, path, &local_bytes, &incoming).await == incoming
        }
        // Unreadable local file → cannot prove identity → not a match.
        Err(_) => false,
    }
}

/// v0.2.78 ITEM #0 — list files ADDED by upstream between `<base>` and
/// `<theirs>` (i.e. new-in-release tracked files). These are the paths whose
/// presence as an UNTRACKED local file makes `git merge` abort with
/// "untracked working tree files would be overwritten by merge" (F2). Uses
/// `--diff-filter=A` (Added only) with `-z` for LITERAL NUL-separated paths
/// (same `core.quotePath` correctness reasoning as
/// `tracked_modified_overlapping_upstream`). Never raises; on any git error
/// returns an empty list (conservative — the caller then treats nothing as an
/// auto-resolvable collision and the existing conflict flow surfaces).
pub(crate) async fn upstream_added_paths(
    install_path: &Path,
    base: &str,
    theirs: &str,
) -> Vec<String> {
    let spec = format!("{}...{}", base, theirs);
    let out = tokio::process::Command::new("git")
        .silent()
        .args(["diff", "--name-only", "--diff-filter=A", "-z", &spec])
        .current_dir(install_path)
        .output()
        .await;
    let out = match out {
        Ok(o) if o.status.success() => o,
        _ => return Vec::new(),
    };
    String::from_utf8_lossy(&out.stdout)
        .split('\0')
        .map(|s| s.to_string())
        .filter(|s| !s.is_empty())
        .collect()
}

/// v0.2.78 ITEM #0 — list UNTRACKED working-tree files (porcelain `??`),
/// relative POSIX paths. Sibling of the tracked-only walk in
/// `tracked_modified_overlapping_upstream` (which deliberately EXCLUDES
/// untracked). Used to intersect with `upstream_added_paths` so F2 can find
/// the exact collision set. Never raises; git error → empty list.
///
/// `--untracked-files=all` is REQUIRED: without it git's default `normal` mode
/// COLLAPSES a wholly-untracked directory to a single `?? dir/` entry instead of
/// listing each file (`?? dir/a.py`, `?? dir/b.py`). The live 2026-07-11 case
/// (`vco_lib/` entirely untracked locally, upstream adds `vco_lib/*.py`) would
/// then report `vco_lib/` — which never intersects the file-granular
/// `upstream_added_paths` set, silently missing the collision. `-uall` forces
/// per-file granularity so the intersection is exact.
pub(crate) async fn list_untracked_files(install_path: &Path) -> Vec<String> {
    let out = tokio::process::Command::new("git")
        .silent()
        .args(["status", "--porcelain", "--untracked-files=all", "-z"])
        .current_dir(install_path)
        .output()
        .await;
    let out = match out {
        Ok(o) if o.status.success() => o,
        _ => return Vec::new(),
    };
    let mut untracked = Vec::new();
    let bytes = out.stdout;
    let mut records = bytes.split(|b| *b == 0u8).peekable();
    while let Some(rec) = records.next() {
        if rec.len() < 4 {
            continue;
        }
        // Untracked entries are `??` in both status columns.
        if rec[0] == b'?' && rec[1] == b'?' {
            if let Ok(path) = std::str::from_utf8(&rec[3..]) {
                if !path.is_empty() {
                    untracked.push(path.to_string());
                }
            }
        } else if rec[0] == b'R' || rec[0] == b'C' {
            // Rename/copy emit a second NUL record (old path) — consume it.
            let _ = records.next();
        }
    }
    untracked
}

/// v0.2.78 ITEM #0 — the untracked-collision classification for F2.
///
/// Given the incoming-added set (`upstream_added_paths`) ∩ the local untracked
/// set (`list_untracked_files`), split each colliding path into:
///   * `identical` — local bytes == incoming blob → safe to AUTO-REMOVE the
///     local file so the merge brings in the tracked version (no data lost:
///     the content is byte-for-byte what upstream ships).
///   * `divergent` — local bytes differ → must NOT be silently removed; surface
///     a keep-mine/take-upstream choice + a deferral. Never auto-resolved.
///
/// This is the classify step ONLY (no filesystem mutation) so it is trivially
/// unit-testable and the act/leave-alone decision is separated from the I/O.
pub(crate) struct UntrackedCollisions {
    pub identical: Vec<String>,
    pub divergent: Vec<String>,
}

pub(crate) async fn classify_untracked_collisions(
    install_path: &Path,
    base: &str,
    theirs: &str,
) -> UntrackedCollisions {
    let added: std::collections::HashSet<String> = upstream_added_paths(install_path, base, theirs)
        .await
        .into_iter()
        .collect();
    let untracked = list_untracked_files(install_path).await;
    let mut identical = Vec::new();
    let mut divergent = Vec::new();
    for path in untracked {
        if !added.contains(&path) {
            continue; // not a collision with an incoming-added file
        }
        if local_matches_incoming_blob(install_path, theirs, &path).await {
            identical.push(path);
        } else {
            divergent.push(path);
        }
    }
    UntrackedCollisions {
        identical,
        divergent,
    }
}

/// v0.2.78 ITEM #0 (F1) — auto-restore TRACKED uncommitted files whose working-
/// tree content is BYTE-IDENTICAL to the incoming upstream blob. Such a file is
/// not a real modification (its content already equals what upstream ships), so
/// it must NOT count toward the `tracked_modified_overlapping_upstream`
/// pop-conflict-risk set that forces the divergence modal. `git checkout -- <f>`
/// discards the (identical) working-tree change, cleaning the tree so the probe
/// sees no risk and the auto-merge proceeds.
///
/// This is the tracked-file sibling of the F2 untracked auto-remove — both gate
/// the mutation on the SAME byte-identity check (`local_matches_incoming_blob`).
/// Called by the update pipeline's pull sequence
/// (`update_pipeline::reconcile_and_pull`, v0.2.100: the ONE update surface)
/// right before `resolve_divergence_pull_plan`.
///
/// DATA-SAFETY: only touches files where working-tree bytes == incoming blob
/// (nothing is lost — the discarded content is byte-for-byte the merge target).
/// A file whose content differs is LEFT ALONE (it stays in the risk set → modal).
/// Best-effort: base/theirs unresolvable → no-op (returns 0); a checkout failure
/// on one file logs + skips it (that file simply stays in the risk set).
/// Returns the number of files actually restored.
pub(crate) async fn auto_restore_byte_identical_tracked_mods(
    install_path: &Path,
    branch: &str,
) -> usize {
    let theirs = match compute_theirs_sha(install_path, branch).await {
        Ok(Some(t)) => t,
        Ok(None) | Err(_) => return 0,
    };
    let base = match compute_base_sha(install_path, branch).await {
        Ok(Some(b)) => b,
        Ok(None) | Err(_) => return 0,
    };

    // Only files that are BOTH tracked-modified-overlapping-upstream (the exact
    // set that would force the modal) are candidates — restoring a file upstream
    // didn't change would be pointless (it can't pop-conflict anyway). Reuse the
    // existing risk-set probe so we consider precisely the modal-forcing set.
    let risk = match tracked_modified_overlapping_upstream(install_path, &base, &theirs).await {
        Ok(set) => set,
        Err(_) => return 0, // probe failed → conservative: restore nothing.
    };

    let mut restored = 0usize;
    for path in risk {
        // Sentinel entries from the probe's error paths ("<status-read-failed>"
        // etc.) are not real paths — skip anything that isn't a real file.
        if path.starts_with('<') {
            continue;
        }
        if !local_matches_incoming_blob(install_path, &theirs, &path).await {
            continue; // genuinely divergent → leave alone (stays modal-forcing).
        }
        // Byte-identical: discard the working-tree change.
        let out = tokio::process::Command::new("git")
            .silent()
            .args(["checkout", "--", &path])
            .current_dir(install_path)
            .output()
            .await;
        match out {
            Ok(o) if o.status.success() => {
                restored += 1;
                tracing::info!(
                    "[vct] auto_restore_byte_identical_tracked_mods: restored {} \
                     (working-tree content == incoming upstream blob)",
                    path
                );
            }
            Ok(o) => tracing::warn!(
                "[vct] auto_restore_byte_identical_tracked_mods: git checkout -- {} \
                 failed ({}); leaving it in the risk set",
                path,
                String::from_utf8_lossy(&o.stderr).trim()
            ),
            Err(e) => tracing::warn!(
                "[vct] auto_restore_byte_identical_tracked_mods: git checkout -- {} \
                 spawn failed ({}); leaving it in the risk set",
                path,
                e
            ),
        }
    }
    restored
}

/// Build the `GlobSet` from `USER_EDITABLE_PATTERNS`. Built once per
/// call; cheap enough (six patterns) that caching across calls is
/// unnecessary. Returns `Err` on a malformed pattern (a programming
/// error — the constant list is hand-curated, so this should never
/// fire in production).
fn build_user_editable_globset() -> Result<GlobSet, String> {
    let mut builder = GlobSetBuilder::new();
    for pattern in USER_EDITABLE_PATTERNS {
        // Single-pass parse via `GlobBuilder`. Case-insensitive: HFS+/
        // APFS/NTFS default to case-folding, so a file the user sees as
        // "CLAUDE.md" might appear as "claude.md" or "CLAUDE.MD"
        // depending on how it was created. `literal_separator(false)`
        // is the default — set explicitly so `**` keeps its
        // multi-segment-wildcard semantics.
        let glob = globset::GlobBuilder::new(pattern)
            .case_insensitive(true)
            .literal_separator(false)
            .build()
            .map_err(|e| format!("malformed allowlist pattern {:?}: {}", pattern, e))?;
        builder.add(glob);
    }
    builder
        .build()
        .map_err(|e| format!("failed to build user-editable globset: {}", e))
}

/// True when `rel_path` (relative to the orchestrator clone root)
/// matches any pattern in `USER_EDITABLE_PATTERNS`.
pub(crate) fn is_user_editable(rel_path: &str, globset: &GlobSet) -> bool {
    // Normalise path separators to forward slashes — globset's `**`
    // semantics expect POSIX-style paths regardless of host OS.
    let normalised = rel_path.replace('\\', "/");
    globset.is_match(&normalised)
}

/// v0.2.89 — build the `GlobSet` from `GENERATED_RELEASE_CONTROLLED_PATTERNS`.
/// Sibling of `build_user_editable_globset` (SAME mechanics: `case_insensitive`
/// for case-folding filesystems, explicit `literal_separator(false)` so `**`
/// keeps its multi-segment-wildcard semantics for `launcher/dist/**`). Built
/// once per call; four patterns, so caching across calls is unnecessary.
/// Returns `Err` on a malformed pattern (a programming error — the constant
/// list is hand-curated, so this should never fire in production).
///
/// v0.2.91 WI-4: visibility widened to `pub(crate)` so `self_update`'s
/// clean-tree guard classifies with the SAME globset instead of growing a
/// second builder (modularity: one home for the allowlist semantics).
pub(crate) fn build_generated_release_controlled_globset() -> Result<GlobSet, String> {
    let mut builder = GlobSetBuilder::new();
    for pattern in GENERATED_RELEASE_CONTROLLED_PATTERNS {
        let glob = globset::GlobBuilder::new(pattern)
            .case_insensitive(true)
            .literal_separator(false)
            .build()
            .map_err(|e| format!("malformed generated-allowlist pattern {:?}: {}", pattern, e))?;
        builder.add(glob);
    }
    builder.build().map_err(|e| {
        format!(
            "failed to build generated-release-controlled globset: {}",
            e
        )
    })
}

/// v0.2.89 — true when `rel_path` (relative to the orchestrator clone root)
/// matches any pattern in `GENERATED_RELEASE_CONTROLLED_PATTERNS`. Sibling of
/// `is_user_editable`: identical `\`→`/` normalisation (the v0.2.81 B1
/// Windows-separator lesson — git `-z` output is forward-slashed, but
/// defense-in-depth against any backslash-bearing caller).
pub(crate) fn is_generated_release_controlled(rel_path: &str, globset: &GlobSet) -> bool {
    let normalised = rel_path.replace('\\', "/");
    globset.is_match(&normalised)
}

// ---------------------------------------------------------------------------
// v0.2.95 R1 — RENDERED_LOCAL: the third bias class (keep-local + re-render)
// ---------------------------------------------------------------------------
//
// THE PROBLEM. `install.py` RENDERS some tracked root paths: it writes a body
// derived from a template into a file the repo also tracks (`CLAUDE.md` from
// `templates/ORCHESTRATOR-CLAUDE.md.template`, wrapped in AUTO markers so the
// user's own text outside them survives). So on EVERY install the path is
// locally divergent BY DESIGN. When upstream then edits the tracked copy —
// the 0.2.93→0.2.94 release stripped the CLAUDE.md stub's reminder block —
// the path is (locally-modified ∩ upstream-changed), which is exactly the set
// that forces `--ff-only` and the divergence modal. Every updater hit it.
//
// THE RULING (owner, 2026-09-10): "those conflicts should not arise at all for
// 3rd party users on files that are expected to change like CLAUDE.md", and on
// the remedy "ok to always be deferred in case of conflict" — resolve it
// AUTOMATICALLY (keep the local rendered content, re-render from the new
// template), record a deferral row, never stop at a modal.
//
// THE RESOLUTION, and why it is shaped this way. For a rendered path the two
// sides own DIFFERENT things: upstream owns the TRACKED BLOB (nobody reads it
// on an installed clone — the file on disk is rendered), the user owns the
// WORKING-TREE FILE (their text outside the AUTO markers lives ONLY there; it
// is uncommitted, so it exists nowhere else). So, before the pull:
//
//   1. hold the working-tree bytes in memory;
//   2. `git checkout <theirs> -- <path>` — index + worktree take upstream's blob;
//   3. commit it, pathspec-scoped, under the mechanical identity;
//   4. write the held bytes back over the working-tree file.
//
// After that HEAD:path == theirs:path, so the merge that follows has NOTHING
// to change for this path: git neither refuses the dirty file ("would be
// overwritten by merge" only fires for paths whose merged entry DIFFERS from
// the current one) nor conflicts on it, and an `--autostash` pop replays the
// rendered bytes over an unchanged blob. `install.py` then re-renders the AUTO
// block from the NEW template. If the install step never runs, the user's file
// is still exactly as it was — this class NEVER parks their content in a
// sidecar it depends on someone restoring.
//
// WHY NOT `.gitattributes merge=ours` + a `merge.ours.driver` (the other
// candidate in the plan). Three independent reasons, any one fatal:
//   * it cannot fire in the field case. The rendered copy is UNCOMMITTED, and
//     git refuses the pull at the dirty-worktree check, BEFORE any merge
//     driver runs. A driver only helps a divergence that reaches the merge.
//   * `ours` means "the side being merged INTO", which under `git pull
//     --rebase` (the arm the A0 pre-merge commit selects) is UPSTREAM — the
//     driver would DISCARD precisely the user content the ruling protects. A
//     direction-sensitive rule cannot express "always keep the rendered copy".
//   * it needs per-clone config (`merge.ours.driver=true`) that a fresh
//     `git clone` does not have, and an undefined driver falls back to the
//     built-in text merge silently — a shipped safety mechanism that quietly
//     stops working is the failure class CLAUDE.md forbids. (And the A0 leg
//     uses `git merge-file`, which does not consult `.gitattributes` at all —
//     already documented above.)
// A hand-run `git pull` is therefore NOT covered by either design; that user
// is served by the existing recovery documented in `docs/UPDATE-RECOVERY.md`.
//
// RELATION TO THE OTHER TWO BIAS LISTS. `GENERATED_RELEASE_CONTROLLED_PATTERNS`
// is take-upstream (discard local); RENDERED_LOCAL must never overlap it (one
// path, one bias — pinned by `rendered_and_generated_classes_are_disjoint`).
// `USER_EDITABLE_PATTERNS` is the other PRESERVE-LOCAL class and it still
// lists `CLAUDE.md`: RENDERED_LOCAL is a REFINEMENT of it, not an opposite, so
// the two may overlap and the rendered class simply runs FIRST —
// `pre_merge_user_editable` skips any path this reconcile already resolved, so
// no path is resolved twice and the user-editable 3-way remains the behaviour
// if this class ever declines to act.
//
// THE PATH SET IS NOT HARD-CODED HERE. It comes from
// `vco_lib/rendered_root_files.toml`, the same table install.py's renderer
// ITERATES — so "which paths are rendered" has one home and the two languages
// cannot drift (tier (B) of CLAUDE.md's A>B>C rule; the cross-language pin is
// `tests/test_v0295_rendered_file_conflicts.py`). It is embedded at COMPILE
// time exactly as `mcp_scan_rules.toml` is, and for the same stated reason:
// the launcher is the repair tool and must classify these paths even when the
// project venv is mid-update, which is when updates happen.

/// The rendered-root-files table, embedded at compile time.
///
/// Path: 4 levels up from this file (`commands` → `src` → `src-tauri` →
/// `launcher` → repo root), then into `vco_lib/` — the same include shape
/// `vct-launcher-core`'s `mcp_scan_rules.rs` uses. The table lives under
/// `vco_lib/` so it ships in the Python wheel; this include path must follow
/// any future move in lockstep.
const RENDERED_ROOT_FILES_TOML: &str = include_str!("../../../../vco_lib/rendered_root_files.toml");

/// Table format version this loader understands. A schema change bumps the
/// .toml, this constant and `vco_lib/rendered_root_files.py` in one commit.
const RENDERED_TABLE_FORMAT_VERSION: u32 = 1;

#[derive(Debug, serde::Deserialize)]
struct RenderedRootFilesTable {
    format_version: u32,
    state_file: String,
    #[serde(default)]
    rendered: Vec<RenderedRootFile>,
}

/// One rendered orchestrator-root path. Fields mirror the table keys; the
/// launcher consumes `path` (classification) and `template` (the deferral's
/// audit text). `begin_marker` / `end_marker` / `substitutions` are the
/// renderer's half of the contract and are parsed but not used here — serde
/// tolerates them being present, and naming them keeps the struct a faithful
/// model of the table rather than a lossy subset.
#[derive(Debug, Clone, serde::Deserialize)]
pub(crate) struct RenderedRootFile {
    pub path: String,
    pub template: String,
}

/// Parsed table. Panics on a malformed/unsupported table — it is embedded at
/// compile time, so a defect cannot be a runtime-environment problem and IS
/// caught by `rendered_root_files_table_parses` in every `cargo test` run.
/// Same posture (and same reasoning) as `mcp_scan_rules`'s `LazyLock`.
static RENDERED_ROOT_FILES: std::sync::LazyLock<RenderedRootFilesTable> =
    std::sync::LazyLock::new(|| {
        let table: RenderedRootFilesTable = toml::from_str(RENDERED_ROOT_FILES_TOML)
            .expect("vco_lib/rendered_root_files.toml must parse (compile-time embedded)");
        assert_eq!(
            table.format_version, RENDERED_TABLE_FORMAT_VERSION,
            "vco_lib/rendered_root_files.toml format_version must match this loader"
        );
        assert!(
            !table.rendered.is_empty(),
            "vco_lib/rendered_root_files.toml must declare at least one [[rendered]] entry"
        );
        assert!(
            !table.state_file.is_empty(),
            "vco_lib/rendered_root_files.toml must declare a non-empty state_file"
        );
        table
    });

/// Every rendered orchestrator-root path, in table order.
pub(crate) fn rendered_root_files() -> &'static [RenderedRootFile] {
    &RENDERED_ROOT_FILES.rendered
}

/// Relative path (POSIX separators) of the hand-off state file this reconcile
/// writes and install.py's renderer reads back. Taken from the table so the
/// two sides cannot write/read different files.
pub(crate) fn rendered_state_file_rel_path() -> &'static str {
    &RENDERED_ROOT_FILES.state_file
}

/// True when `rel_path` (relative to the orchestrator clone root) is a
/// RENDERED root file. Normalisation matches `vco_lib/rendered_root_files.py`
/// exactly: `\` → `/` (the v0.2.81 B1 Windows-separator lesson) plus an
/// ASCII-case-insensitive compare (HFS+/APFS/NTFS fold case, so the same file
/// can surface as `claude.md`).
pub(crate) fn is_rendered_root_file(rel_path: &str) -> bool {
    let normalised = rel_path.replace('\\', "/");
    rendered_root_files()
        .iter()
        .any(|e| e.path.replace('\\', "/").eq_ignore_ascii_case(&normalised))
}

/// What `resolve_rendered_files_keep_local` did.
#[derive(Debug, Clone, Default)]
pub(crate) struct RenderedReconcileOutcome {
    /// Rendered paths whose TRACKED blob was advanced to upstream's while the
    /// working-tree copy was kept. Empty = this class did nothing (the common
    /// case: upstream did not touch a rendered file this release).
    pub reconciled: Vec<String>,
    /// True when the synthetic take-upstream commit was created. Deliberately
    /// NOT threaded into `resolve_divergence_pull_plan`'s `pre_merge_committed`
    /// / `generated_reconcile_committed` arguments: this commit is
    /// patch-identical to upstream's own change for that path, so the
    /// merge-tree probe sees identical blobs on both sides and resolves
    /// `RealMerge` (no modal). Forcing the rebase arm instead would replay a
    /// commit that is already upstream.
    pub committed: bool,
}

impl RenderedReconcileOutcome {
    fn none() -> Self {
        Self::default()
    }
}

/// How a rendered path was reconciled against upstream. The two arms exist
/// because upstream can change a rendered file in exactly two ways that matter
/// here, and the user's working-tree copy is protected identically in both.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum RenderedAction {
    /// Upstream CHANGED the tracked copy — we took its blob into HEAD.
    TookUpstream,
    /// Upstream REMOVED the tracked copy — we dropped ours from the index, so
    /// the incoming merge has nothing to delete and the working-tree file
    /// simply becomes untracked.
    ///
    /// This is the END STATE a rendered path should have reached long ago: a
    /// file every install overwrites has no business being tracked. Until the
    /// removal lands, `git` refuses the pull outright — a tracked file that is
    /// locally modified and deleted upstream aborts with "Your local changes to
    /// the following files would be overwritten by merge" and leaves the
    /// updater stuck forever, because the next install re-renders the same
    /// local modification. This arm is what makes that release SHIPPABLE.
    Untracked,
}

/// A rendered path whose working-tree bytes are held in memory while its
/// tracked entry is reconciled to upstream, and written back afterwards.
struct HeldRenderedFile {
    path: String,
    template: String,
    bytes: Vec<u8>,
    action: RenderedAction,
}

/// Branch-resolving front door: resolve base/theirs for `branch`, then run
/// [`resolve_rendered_files_keep_local_at`]. Conservative: an unresolvable ref
/// ⇒ no-op.
///
/// **`#[cfg(test)]`-only since v0.2.95 phase 2**, deliberately, and this is the
/// same disposition v0.2.95 gave `self_update::first_blocking_change`: a
/// function whose production caller went away, kept because the TESTS below
/// legitimately want this shape (eleven of them drive the class from a branch,
/// which is the state a repo fixture is actually in) — but taken out of the
/// production surface so nothing can reach it there by accident.
///
/// Its production caller was `self_update::apply_launcher_update`, which had no
/// A0 pre-merge step of its own and so called this class DIRECTLY. That surface
/// now shares the update pipeline and reaches the class through
/// `pre_merge_user_editable`, exactly as the installer surface does — ledger
/// row 12's "one helper, two entry points" is down to one entry point.
///
/// Nothing was lost in the fold. `installer::run_pre_merge_user_editable`
/// resolves base/theirs from the pull branch through the same
/// `compute_base_sha` / `compute_theirs_sha` pair with the same
/// unresolvable-ref posture, and now threads the BRANCH through too — which was
/// this wrapper's one advantage over the `_at` form.
#[cfg(test)]
pub(crate) async fn resolve_rendered_files_keep_local(
    install_path: &Path,
    branch: &str,
) -> RenderedReconcileOutcome {
    let theirs = match compute_theirs_sha(install_path, branch).await {
        Ok(Some(t)) => t,
        Ok(None) | Err(_) => return RenderedReconcileOutcome::none(),
    };
    let base = match compute_base_sha(install_path, branch).await {
        Ok(Some(b)) => b,
        Ok(None) | Err(_) => return RenderedReconcileOutcome::none(),
    };
    resolve_rendered_files_keep_local_at(install_path, &base, &theirs, branch).await
}

/// The engine (one home; the production path reaches it through
/// `pre_merge_user_editable`).
///
/// For each RENDERED root path, act ONLY when all of these hold — the trigger
/// is the live repo STATE, never "how many releases behind are you", so a
/// clone three releases back with the stub changed twice is the same case:
///   * upstream changed the tracked copy between `base` and `theirs`
///     (`base:path` != `theirs:path`) — the condition the ruling is about;
///   * our side is not already there (`HEAD:path` != `theirs:path`), so there
///     is something to advance;
///   * the working-tree file exists and differs from upstream's blob (if it is
///     byte-identical, F1's `auto_restore_byte_identical_tracked_mods` already
///     resolves it for free and this class must not create a pointless commit).
///
/// Then: hold the bytes → `checkout <theirs> -- <path>` → pathspec commit →
/// write the bytes back. See the module section above for why this ordering is
/// the one that keeps the user's content AND disarms the merge.
///
/// DATA-SAFETY. The only content this touches is the working-tree copy, and it
/// puts back exactly the bytes it read. On a commit failure it reverts the
/// checkout (`git checkout HEAD -- <path>`) AND still restores the held bytes,
/// so a failed reconcile leaves the tree as it found it → the existing modal
/// flow surfaces (never worse than today). Per-path failures are skipped, not
/// fatal.
pub(crate) async fn resolve_rendered_files_keep_local_at(
    install_path: &Path,
    base: &str,
    theirs: &str,
    branch: &str,
) -> RenderedReconcileOutcome {
    // (0) Refuse to run over an IN-PROGRESS merge/rebase — same guard, and the
    //     same reason, as `resolve_generated_files_to_upstream`: our bare
    //     pathspec commit would silently CONCLUDE someone else's pending merge
    //     as a mislabelled reconcile commit. A tree left mid-conflict by a
    //     previous halted update belongs to the existing conflict/resume flow
    //     (`update_resume_required` + `abort_orchestrator_merge_or_rebase`);
    //     once that flow has concluded it, the NEXT update reaches this class
    //     normally and resolves the rendered file for good.
    if install_path.join(".git").join("MERGE_HEAD").exists()
        || install_path.join(".git").join("rebase-merge").exists()
        || install_path.join(".git").join("rebase-apply").exists()
    {
        tracing::error!(
            "[vct] resolve_rendered_files_keep_local: an in-progress merge/rebase is present \
             (.git/MERGE_HEAD or .git/rebase-*) — refusing to reconcile rendered files (the \
             existing conflict/resume flow must conclude it). No-op."
        );
        return RenderedReconcileOutcome::none();
    }

    let mut held: Vec<HeldRenderedFile> = Vec::new();

    for entry in rendered_root_files() {
        let path = entry.path.as_str();

        // Upstream must actually have changed the tracked copy in base..theirs.
        let theirs_blob = match read_blob_at_rev(install_path, theirs, path).await {
            Ok(Some(b)) => b,
            // DEFINITIVELY absent upstream: the release REMOVED the tracked
            // copy (the end state this class is aimed at — a rendered file has
            // no business being tracked, since every install overwrites it).
            Ok(None) => {
                if let Some(h) = hold_and_untrack_removed_upstream(install_path, base, entry).await
                {
                    held.push(h);
                }
                continue;
            }
            // Could not TELL (git failure). Never act on a guess: leaving the
            // path divergent is the existing behaviour, which is a modal —
            // recoverable — whereas acting on a misread could untrack a file
            // upstream still ships.
            Err(_) => continue,
        };
        let base_blob = read_blob_at_rev(install_path, base, path)
            .await
            .ok()
            .flatten();
        if base_blob.as_deref() == Some(theirs_blob.as_slice()) {
            continue; // upstream did not touch it — nothing for this class to do.
        }
        let head_blob = read_blob_at_rev(install_path, "HEAD", path)
            .await
            .ok()
            .flatten();
        if head_blob.as_deref() == Some(theirs_blob.as_slice()) {
            continue; // already reconciled (idempotent re-run) — no second commit.
        }

        // The working-tree copy is what we protect; no file ⇒ nothing to keep,
        // and the normal checkout/merge handles it.
        let absolute = install_path.join(path);
        let worktree_bytes = match std::fs::read(&absolute) {
            Ok(b) => b,
            Err(e) => {
                tracing::warn!(
                    "[vct] resolve_rendered_files_keep_local: cannot read {} ({}) — skipping",
                    path,
                    e
                );
                continue;
            }
        };
        if as_git_stores_it(install_path, path, &worktree_bytes, &theirs_blob).await == theirs_blob
        {
            // Identical to the incoming blob: F1 resolves this for free.
            continue;
        }

        // Act: take upstream's blob into index + worktree.
        let out = tokio::process::Command::new("git")
            .silent()
            .args(["checkout", theirs, "--", path])
            .current_dir(install_path)
            .output()
            .await;
        match out {
            Ok(o) if o.status.success() => {
                held.push(HeldRenderedFile {
                    path: path.to_string(),
                    template: entry.template.clone(),
                    bytes: worktree_bytes,
                    action: RenderedAction::TookUpstream,
                });
            }
            Ok(o) => tracing::warn!(
                "[vct] resolve_rendered_files_keep_local: git checkout {} -- {} failed ({}) \
                 — leaving it divergent (stays modal-forcing)",
                short_sha(theirs),
                path,
                String::from_utf8_lossy(&o.stderr).trim()
            ),
            Err(e) => tracing::warn!(
                "[vct] resolve_rendered_files_keep_local: git checkout {} -- {} spawn failed \
                 ({}) — leaving it divergent (stays modal-forcing)",
                short_sha(theirs),
                path,
                e
            ),
        }
    }

    if held.is_empty() {
        return RenderedReconcileOutcome::none();
    }

    // Commit the taken blobs, pathspec-scoped so nothing else the user happens
    // to have staged is folded in under the mechanical identity. NOTE: a
    // pathspec commit records the WORKING-TREE content of those paths, which is
    // why the bytes go back AFTER this, not before.
    let ts = chrono::Utc::now().format("%Y-%m-%dT%H:%M:%SZ");
    let any_untracked = held.iter().any(|h| h.action == RenderedAction::Untracked);
    let msg = if any_untracked {
        format!(
            "vco: reconcile rendered file(s) to upstream (take-upstream / drop the tracked \
             copy upstream removed); local rendered content kept in the working tree ({})",
            ts
        )
    } else {
        format!(
            "vco: take upstream's tracked copy of rendered file(s); local rendered \
             content kept in the working tree ({})",
            ts
        )
    };
    let mut commit_args: Vec<String> = vec![
        "-c".to_string(),
        "user.name=VCO Orchestrator".to_string(),
        "-c".to_string(),
        "user.email=orchestrator@vibecoded.tools".to_string(),
        "commit".to_string(),
        "--no-verify".to_string(),
        "-m".to_string(),
        msg,
        "--".to_string(),
    ];
    for h in &held {
        commit_args.push(h.path.clone());
    }
    let commit_result = tokio::process::Command::new("git")
        .silent()
        .args(&commit_args)
        .current_dir(install_path)
        .output()
        .await;

    let committed = match commit_result {
        Ok(o) if o.status.success() => true,
        Ok(o) => {
            tracing::error!(
                "[vct] resolve_rendered_files_keep_local: reconcile commit failed (exit {:?}): \
                 {} — reverting the take-upstream checkouts to HEAD",
                o.status.code(),
                String::from_utf8_lossy(&o.stderr).trim()
            );
            false
        }
        Err(e) => {
            tracing::error!(
                "[vct] resolve_rendered_files_keep_local: reconcile commit spawn failed ({}) \
                 — reverting the take-upstream checkouts to HEAD",
                e
            );
            false
        }
    };

    if !committed {
        // Revert index+worktree to HEAD, then put the user's bytes back: the
        // tree ends exactly as we found it.
        for h in &held {
            let _ = tokio::process::Command::new("git")
                .silent()
                .args(["checkout", "HEAD", "--", h.path.as_str()])
                .current_dir(install_path)
                .output()
                .await;
            if let Err(e) = atomic_write(&install_path.join(&h.path), &h.bytes) {
                tracing::error!(
                    "[vct] resolve_rendered_files_keep_local: could not restore {} after a \
                     failed reconcile commit: {} — the file now holds HEAD's tracked copy",
                    h.path,
                    e
                );
            }
        }
        return RenderedReconcileOutcome::none();
    }

    // Put the rendered copies back over the tracked blobs the checkout wrote.
    let mut reconciled: Vec<String> = Vec::new();
    for h in &held {
        let path = h.path.as_str();
        match atomic_write(&install_path.join(path), &h.bytes) {
            Ok(()) => {
                match h.action {
                    RenderedAction::TookUpstream => tracing::info!(
                        "[vct] resolve_rendered_files_keep_local: {} — tracked blob advanced to \
                         upstream ({}), local rendered copy kept in the working tree",
                        path,
                        short_sha(theirs)
                    ),
                    RenderedAction::Untracked => tracing::info!(
                        "[vct] resolve_rendered_files_keep_local: {} — upstream ({}) REMOVED the \
                         tracked copy; dropped ours from the index, local rendered copy kept in \
                         the working tree as an untracked file",
                        path,
                        short_sha(theirs)
                    ),
                }
                reconciled.push(path.to_string());
            }
            Err(e) => tracing::error!(
                "[vct] resolve_rendered_files_keep_local: could not restore the rendered copy \
                 of {} ({}) — the working tree now holds upstream's tracked copy; \
                 `python install.py --update` re-renders it",
                path,
                e
            ),
        }
    }

    write_rendered_reconcile_state(install_path, &held, base, theirs, branch);

    RenderedReconcileOutcome {
        reconciled,
        committed: true,
    }
}

/// Upstream REMOVED the tracked copy of a rendered path: hold the user's
/// working-tree bytes and drop the path from the INDEX, leaving the file itself
/// on disk. Returns the held entry when it acted, `None` otherwise.
///
/// WHY THIS IS NEEDED AT ALL, derived from git's behaviour rather than assumed:
/// a tracked file that is locally modified and deleted by the incoming commit
/// makes `git pull` abort — `error: Your local changes to the following files
/// would be overwritten by merge: <path> … Aborting`. The working-tree copy of
/// a rendered path is ALWAYS locally modified (install.py renders over the
/// tracked blob on every run), so without this arm the release that untracks a
/// rendered file would wedge every existing install: the pull aborts, the next
/// install re-renders the same modification, and the abort repeats forever.
/// The file's own doc comment used to claim "the existing flow handles it" —
/// it does not, and that claim is what this replaces.
///
/// THE SHAPE, and why not the obvious alternatives:
///   * `git rm --cached <path>` stages the removal while leaving the file on
///     disk — but a PATHSPEC commit re-reads the working tree for those paths
///     and would silently RE-ADD it (verified empirically). So the file is
///     removed from disk first (its bytes are already held), the index entry is
///     dropped, and the shared restore loop writes the bytes back after the
///     commit — the same hold → act → commit → restore order the take-upstream
///     arm uses, for the same reason.
///   * Restoring the path to HEAD and letting the pull delete it also works,
///     but the write-back would then have to survive ACROSS the pull and every
///     one of its failure returns. Keeping the whole operation on this side of
///     the pull means a failure leaves the tree exactly as found.
///
/// CONDITIONS — all must hold, and each one is a refusal to guess:
///   * `base` HAD the path, so this is genuinely a removal in `base..theirs`
///     and not a path upstream never tracked;
///   * `HEAD` still has it, so there is an index entry to drop (idempotent
///     across re-runs);
///   * the working-tree file exists and DIFFERS from HEAD's blob. A pristine
///     copy needs no protection: the pull deletes it and install.py re-creates
///     it from the template.
async fn hold_and_untrack_removed_upstream(
    install_path: &Path,
    base: &str,
    entry: &RenderedRootFile,
) -> Option<HeldRenderedFile> {
    let path = entry.path.as_str();

    // Upstream must have HAD it at the merge base — otherwise "absent at
    // theirs" says nothing about a removal.
    match read_blob_at_rev(install_path, base, path).await {
        Ok(Some(_)) => {}
        _ => return None,
    }

    // We must still track it. Already untracked ⇒ nothing to do (and a re-run
    // after a successful reconcile lands here, which is what makes it
    // idempotent).
    let head_blob = match read_blob_at_rev(install_path, "HEAD", path).await {
        Ok(Some(b)) => b,
        _ => return None,
    };

    let absolute = install_path.join(path);
    let worktree_bytes = match std::fs::read(&absolute) {
        Ok(b) => b,
        Err(e) => {
            tracing::info!(
                "[vct] resolve_rendered_files_keep_local: {} was removed upstream and is not on \
                 disk ({}) — nothing to protect, the merge removes it",
                path,
                e
            );
            return None;
        }
    };
    if as_git_stores_it(install_path, path, &worktree_bytes, &head_blob).await == head_blob {
        // Pristine: the merge deletes it cleanly and install.py re-creates it.
        return None;
    }

    // Drop the index entry, file first (see the pathspec note above).
    if let Err(e) = std::fs::remove_file(&absolute) {
        tracing::warn!(
            "[vct] resolve_rendered_files_keep_local: could not move {} aside ({}) — leaving it \
             tracked (the pull will refuse and surface the existing modal)",
            path,
            e
        );
        return None;
    }
    let out = tokio::process::Command::new("git")
        .silent()
        .args(["rm", "--cached", "--quiet", "--", path])
        .current_dir(install_path)
        .output()
        .await;
    match out {
        Ok(o) if o.status.success() => Some(HeldRenderedFile {
            path: path.to_string(),
            template: entry.template.clone(),
            bytes: worktree_bytes,
            action: RenderedAction::Untracked,
        }),
        other => {
            // Put the file back: the tree ends exactly as we found it.
            if let Err(e) = atomic_write(&absolute, &worktree_bytes) {
                tracing::error!(
                    "[vct] resolve_rendered_files_keep_local: `git rm --cached {}` failed AND the \
                     file could not be restored ({}) — its content is lost from disk; \
                     `git checkout HEAD -- {}` recovers the tracked copy",
                    path,
                    e,
                    path
                );
            }
            match other {
                Ok(o) => tracing::warn!(
                    "[vct] resolve_rendered_files_keep_local: git rm --cached {} failed ({}) — \
                     leaving it tracked (the pull will refuse and surface the existing modal)",
                    path,
                    String::from_utf8_lossy(&o.stderr).trim()
                ),
                Err(e) => tracing::warn!(
                    "[vct] resolve_rendered_files_keep_local: git rm --cached {} spawn failed \
                     ({}) — leaving it tracked",
                    path,
                    e
                ),
            }
            None
        }
    }
}

/// Hand-off to install.py's renderer: record WHAT was reconciled and against
/// WHICH upstream range, so the `rendered_file_upstream_changed` deferral row
/// (written by install.py AFTER it re-renders, which is the only moment the
/// "and it was re-rendered" half is true) can name both. The path comes from
/// the shared table; `.claude/state/` is gitignored, so writing it cannot
/// dirty the tree the pull is about to touch.
///
/// Best-effort: a write failure costs the audit row, never the update.
fn write_rendered_reconcile_state(
    install_path: &Path,
    held: &[HeldRenderedFile],
    base: &str,
    theirs: &str,
    branch: &str,
) {
    let files: Vec<serde_json::Value> = held
        .iter()
        .map(|h| {
            serde_json::json!({
                "path": h.path,
                "template": h.template,
                // Additive: install.py's reader takes `path` and ignores the
                // rest, so an older reader stays correct against a newer
                // writer. It distinguishes "upstream edited the tracked copy"
                // from "upstream removed it".
                "action": match h.action {
                    RenderedAction::TookUpstream => "took_upstream",
                    RenderedAction::Untracked => "untracked",
                },
            })
        })
        .collect();
    let payload = serde_json::json!({
        "schema_version": 1,
        "reconciled_at": chrono::Utc::now().to_rfc3339(),
        "branch": branch,
        "base": base,
        "theirs": theirs,
        "files": files,
    });
    let target = install_path.join(rendered_state_file_rel_path());
    let bytes = match serde_json::to_vec_pretty(&payload) {
        Ok(b) => b,
        Err(e) => {
            tracing::warn!(
                "[vct] resolve_rendered_files_keep_local: could not serialise the reconcile \
                 state ({}) — the audit row will be missing",
                e
            );
            return;
        }
    };
    if let Err(e) = atomic_write(&target, &bytes) {
        tracing::warn!(
            "[vct] resolve_rendered_files_keep_local: could not write {} ({}) — the audit row \
             will be missing",
            target.display(),
            e
        );
    }
}

/// Result of the `do_3way_merge` primitive.
#[derive(Debug)]
enum ThreeWayResult {
    /// Clean merge — `bytes` contains the merged content.
    Clean(Vec<u8>),
    /// Conflict markers in the merge — `bytes` contains the conflict-
    /// marked output. We DON'T write this to the working tree (it
    /// would clobber the user's local). The caller writes the upstream
    /// version as a sidecar instead.
    Conflict,
}

/// Invoke `git merge-file --stdout -p OURS BASE THEIRS` against
/// three on-disk temp files (one per side). Returns `Clean(merged)` on
/// exit 0, `Conflict` on exit 1, `Err` on any subprocess/IO failure.
async fn do_3way_merge(ours: &[u8], base: &[u8], theirs: &[u8]) -> Result<ThreeWayResult, String> {
    // git merge-file takes three FILE arguments. We allocate them in a
    // fresh tempdir so concurrent calls don't collide.
    let dir = tempfile::Builder::new()
        .prefix("vct-3way-merge-")
        .tempdir()
        .map_err(|e| format!("tempdir create failed: {}", e))?;
    let ours_path = dir.path().join("ours");
    let base_path = dir.path().join("base");
    let theirs_path = dir.path().join("theirs");
    std::fs::write(&ours_path, ours).map_err(|e| format!("write ours tempfile failed: {}", e))?;
    std::fs::write(&base_path, base).map_err(|e| format!("write base tempfile failed: {}", e))?;
    std::fs::write(&theirs_path, theirs)
        .map_err(|e| format!("write theirs tempfile failed: {}", e))?;
    // `-p` prints to stdout (don't modify ours in place); `--stdout` is
    // the long alias for the same flag and we pass both for clarity.
    // The labels (`-L`) make conflict markers more readable should the
    // caller ever write them to disk (we don't, but it helps debugging).
    let out = tokio::process::Command::new("git")
        .silent()
        .args([
            "merge-file",
            "-p",
            "-L",
            "ours (local)",
            "-L",
            "base (merge base)",
            "-L",
            "theirs (upstream)",
        ])
        .arg(&ours_path)
        .arg(&base_path)
        .arg(&theirs_path)
        .output()
        .await
        .map_err(|e| format!("git merge-file spawn failed: {}", e))?;
    let code = out.status.code();
    match code {
        // Exit 0: clean merge.
        Some(0) => Ok(ThreeWayResult::Clean(out.stdout)),
        // Exit > 0: conflict markers. git's man page says "exit code is
        // the number of conflicts (truncated to 127)". Any positive
        // value means we should sidecar.
        Some(n) if n > 0 && n < 128 => Ok(ThreeWayResult::Conflict),
        // Exit < 0 or > 127: an actual error (binary file, OOM, etc.).
        // Surface to caller so the file gets skipped + git pull handles
        // it the legacy way.
        Some(n) => Err(format!(
            "git merge-file failed with exit {}: {}",
            n,
            String::from_utf8_lossy(&out.stderr).trim()
        )),
        None => Err(format!(
            "git merge-file killed by signal: {}",
            String::from_utf8_lossy(&out.stderr).trim()
        )),
    }
}

/// Short-form SHA suffix for sidecar filenames (7 chars matches the
/// `git log --oneline` default).
fn short_sha(sha: &str) -> String {
    sha.chars().take(7).collect()
}

/// Compute the sidecar path for an upstream version of `rel_path`.
/// Returns `<install_path>/<rel_path>.from-upstream-<short_theirs>`.
/// Cross-OS safe (no special chars on any filesystem).
fn sidecar_path_for(install_path: &Path, rel_path: &Path, theirs_sha: &str) -> PathBuf {
    let short = short_sha(theirs_sha);
    let parent = rel_path
        .parent()
        .map(|p| install_path.join(p))
        .unwrap_or_else(|| install_path.to_path_buf());
    let stem = rel_path
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_default();
    parent.join(format!("{}.from-upstream-{}", stem, short))
}

// ---------------------------------------------------------------------------
// v0.2.97 — RENDERED files never get a `.from-upstream-` sidecar
// ---------------------------------------------------------------------------
//
// A sidecar exists so a user can ADOPT upstream's copy of a file they edited.
// For a RENDERED root file (`vco_lib/rendered_root_files.toml`, `CLAUDE.md`
// today) there is never anything to adopt: upstream's tracked copy is the short
// placeholder that says install.py materializes the real file from its
// template, and adopting it would REPLACE the rendered file. The merge for a
// rendered file is install.py's re-render, so `pre_merge_user_editable`'s
// conflict arm writes no sidecar for one (and so no
// `orchestrator_user_modified_preserved` line).
//
// The sidecars older launchers already parked are NOT reaped here. The ONE
// implementation of that rule is `vco_lib/rendered_root_files.py`
// (`reap_stale_sidecars`, run by `render_all` right after the re-render):
// untracked sidecars never affect the pull, install.py runs the re-render on
// every install and update, and only the Python side runs during the first
// update a pre-v0.2.97 launcher performs — so a launcher copy would add a
// second implementation without covering a single extra case.

/// v0.2.89 MINOR-2 — sidecar path for the PRE-RESTORE working-tree content of a
/// worktree-divergent generated file, before the reconcile drops it with
/// `git checkout HEAD -- <path>`. Lives under `.claude/context/` (untracked,
/// never pulled), named `<flattened-rel-path>.pre-reconcile-<short-theirs>` so a
/// discarded HAND edit (e.g. an intentional local `package.json` change that
/// happened to be uncommitted) stays recoverable — mirrors A0's sidecar
/// posture for the preserve-local class. `theirs_sha` gives a stable suffix
/// tied to the update.
///
/// v0.2.89 (re-review MINOR): the FULL relative path is flattened into the
/// basename (`/` and `\` → `__`) rather than just `file_name()`. `launcher/
/// dist/**` contains duplicate basenames across platform dirs (`metadata.json`
/// ×3, `vct-hub`/`vct-launcher` sidecars ×2–3); a `file_name()`-only sidecar
/// would map several worktree-divergent dist files to the SAME path in one run,
/// and later backups would clobber earlier ones (the deferral would then promise
/// recovery bytes that belong to a sibling file). Flattening the rel-path makes
/// every sidecar unique. Still a single path segment under `.claude/context/`
/// (no separators survive), so it cannot escape the directory.
fn pre_reconcile_sidecar_path(install_path: &Path, rel_path: &str, theirs_sha: &str) -> PathBuf {
    let short = short_sha(theirs_sha);
    // Flatten the whole rel-path so same-basename files (dist platform dirs)
    // never collide. Normalise both separators first (Windows-safe), then map
    // to `__`. Empty (defensive) → a stable placeholder.
    let flat = rel_path.replace('\\', "/").replace('/', "__");
    let base = if flat.is_empty() {
        "worktree-file".to_string()
    } else {
        flat
    };
    install_path
        .join(".claude")
        .join("context")
        .join(format!("{}.pre-reconcile-{}", base, short))
}

/// Pre-merge user-editable files BEFORE the main `git pull`.
///
/// For each file in the upstream diff that is ALSO locally modified:
///   - If not in `USER_EDITABLE_PATTERNS`: included in result as
///     `NoChange` (we don't touch it; the caller's git pull will
///     either succeed or surface a structured conflict error).
///   - Else: run 3-way merge.
///       - Clean: write merged content + `git add`. `git pull` will see
///         no diff for this path and proceed.
///       - Conflict: write upstream to `<path>.from-upstream-<sha>`,
///         leave local in place. Caller emits a deferral entry.
///
/// Returns the list of outcomes. Best-effort: any per-file failure
/// during merge (binary file, IO error, subprocess crash) logs a
/// warning to stderr and skips that file (treated as `NoChange`). The
/// caller's bare `git pull` will then surface the failure the normal
/// way.
pub(crate) async fn pre_merge_user_editable(
    install_path: &Path,
    base_sha: &str,
    theirs_sha: &str,
    branch: &str,
) -> Result<Vec<MergeOutcome>, String> {
    let globset = build_user_editable_globset()?;

    // v0.2.95 R1 — the RENDERED_LOCAL class runs FIRST, and before the
    // early-returns below: a rendered file can be divergent through a COMMITTED
    // fork edit with a clean working tree, which `local_modifications.is_empty()`
    // would skip. It resolves the "install renders it, upstream also changed it"
    // case by advancing the tracked blob to upstream's while keeping the
    // working-tree copy, so the pull cannot conflict on it (see the
    // RENDERED_LOCAL section above for why that shape, and why a
    // `.gitattributes` merge driver cannot do this job).
    //
    // CORRECTED v0.2.95 phase 2: `branch` used to be passed EMPTY here, on the
    // reasoning that "this entry point receives base/theirs, not the pull
    // branch, and inventing one would put a guess in the audit row" — with the
    // note that `self_update::apply_launcher_update` called the branch-resolving
    // entry point instead and recorded the real name. That second entry point
    // is gone (its surface now shares this one), so the note would have become
    // a claim about a caller that no longer exists, and EVERY rendered-reconcile
    // row would have lost the branch. It is not a guess: the caller
    // (`installer::run_pre_merge_user_editable`) derived `base_sha`/`theirs_sha`
    // FROM this branch, so it is the same fact one step earlier. It threads it
    // through rather than re-deriving it.
    let rendered =
        resolve_rendered_files_keep_local_at(install_path, base_sha, theirs_sha, branch).await;
    if !rendered.reconciled.is_empty() {
        // v0.2.95 phase 2: this log moved here from
        // `self_update::apply_launcher_update`, which had the rendered class
        // wired in directly and reported it. Folding that surface onto the
        // shared pipeline would otherwise have silently dropped the only line
        // saying this ran — and left `RenderedReconcileOutcome::committed`
        // with no reader at all, which is the same defect one layer down.
        tracing::info!(
            "[vct] pre_merge: kept the local rendered copy of {} file(s) and took upstream's \
             tracked blob — {} (synthetic commit: {}; install.py re-renders the AUTO block)",
            rendered.reconciled.len(),
            rendered.reconciled.join(", "),
            rendered.committed,
        );
    }
    let rendered_resolved: std::collections::HashSet<String> =
        rendered.reconciled.iter().cloned().collect();

    let upstream_files = list_diff_files(install_path, base_sha, theirs_sha).await?;
    if upstream_files.is_empty() {
        return Ok(Vec::new());
    }

    let local_modifications = list_locally_modified(install_path).await?;
    if local_modifications.is_empty() {
        // No local changes anywhere → nothing for the pre-merge step
        // to do. `git pull` will fast-forward cleanly.
        return Ok(Vec::new());
    }

    // Intersection: files upstream touched AND user locally modified.
    let local_set: std::collections::HashSet<String> =
        local_modifications.iter().cloned().collect();
    let candidates: Vec<String> = upstream_files
        .into_iter()
        .filter(|p| local_set.contains(p))
        .collect();

    let mut outcomes = Vec::with_capacity(candidates.len());

    for rel_path_str in candidates {
        // v0.2.95 R1: a path the RENDERED_LOCAL reconcile just resolved is
        // DONE — its tracked blob now equals upstream's, so a 3-way merge here
        // would compare the rendered copy against a stub it deliberately does
        // not track, conflict, and sidecar a file nobody needs (that sidecar is
        // exactly what the field installs collected). A path that IS rendered
        // but was NOT resolved means the protection did not fire for it; say so
        // out loud and fall through to the user-editable 3-way, which is the
        // fallback bias that keeps its content. `CLAUDE.md` therefore stays in
        // `USER_EDITABLE_PATTERNS` — one preserve-local class refining another,
        // not two biases fighting.
        if is_rendered_root_file(&rel_path_str) {
            if rendered_resolved.contains(&rel_path_str) {
                continue;
            }
            tracing::warn!(
                "[vct] pre_merge: {} is a RENDERED root file but the rendered reconcile did \
                 not resolve it — falling back to the user-editable 3-way merge (a conflict \
                 there keeps the local copy and writes NO sidecar: install.py's re-render is \
                 the merge for this file)",
                rel_path_str
            );
        }
        // Allowlist filter — non-matching paths fall through to the
        // caller's `git pull` (and the B4 conflict modal if needed).
        if !is_user_editable(&rel_path_str, &globset) {
            continue;
        }

        let rel_path = PathBuf::from(&rel_path_str);
        let absolute = install_path.join(&rel_path);

        // OURS = current working-tree content.
        let raw = match std::fs::read(&absolute) {
            Ok(b) => b,
            Err(e) => {
                tracing::warn!(
                    "[vct] pre_merge: skipping {} — read OURS failed: {}",
                    rel_path_str,
                    e
                );
                continue;
            }
        };
        // BASE = content at the merge-base commit. Missing → empty.
        let base = match read_blob_at_rev(install_path, base_sha, &rel_path_str).await {
            Ok(Some(b)) => b,
            Ok(None) => Vec::new(),
            Err(e) => {
                tracing::warn!(
                    "[vct] pre_merge: skipping {} — read BASE failed: {}",
                    rel_path_str,
                    e
                );
                continue;
            }
        };
        // THEIRS = content at the upstream tip.
        let theirs = match read_blob_at_rev(install_path, theirs_sha, &rel_path_str).await {
            Ok(Some(b)) => b,
            Ok(None) => Vec::new(),
            Err(e) => {
                tracing::warn!(
                    "[vct] pre_merge: skipping {} — read THEIRS failed: {}",
                    rel_path_str,
                    e
                );
                continue;
            }
        };

        // Binary safety: `git merge-file` will refuse and exit non-zero
        // on binary files; we treat that as `Err` and skip. Detection
        // heuristic before invocation saves a subprocess hop: any NUL
        // byte in any of the three sides signals binary. (Same
        // heuristic git itself uses for `core.binary` auto-detection.)
        if raw.contains(&0u8) || base.contains(&0u8) || theirs.contains(&0u8) {
            tracing::warn!(
                "[vct] pre_merge: skipping {} — binary content detected; \
                 falling through to git pull's default handling",
                rel_path_str
            );
            continue;
        }

        // The three sides in one form: the blobs hold what git stores.
        let tracked = if base.is_empty() { &theirs } else { &base };
        let ours = as_git_stores_it(install_path, &rel_path_str, &raw, tracked).await;

        match do_3way_merge(&ours, &base, &theirs).await {
            Ok(ThreeWayResult::Clean(merged)) => {
                // Skip the noop case: if `merged` == `ours`, the user's
                // local already incorporates the upstream change (or
                // there was nothing to merge). No write needed.
                if merged == ours {
                    outcomes.push(MergeOutcome {
                        path: rel_path.clone(),
                        kind: MergeOutcomeKind::NoChange,
                    });
                    continue;
                }
                // Write merged content to disk. Atomic-ish: write to
                // a temp sibling + rename. `git pull` will then see no
                // diff at this path. The user's line endings are kept.
                let merged = with_line_endings_of(&raw, &ours, &merged);
                if let Err(e) = atomic_write(&absolute, &merged) {
                    tracing::warn!(
                        "[vct] pre_merge: clean-merge write failed for {}: {} — skipping",
                        rel_path_str,
                        e
                    );
                    continue;
                }
                outcomes.push(MergeOutcome {
                    path: rel_path,
                    kind: MergeOutcomeKind::Merged {
                        ours_sha: short_sha(base_sha), // OURS-baseline reference
                        theirs_sha: short_sha(theirs_sha),
                    },
                });
            }
            Ok(ThreeWayResult::Conflict) => {
                // v0.2.97: a RENDERED file gets no sidecar — upstream's copy is
                // the placeholder install.py replaces, so there is nothing to
                // adopt and adopting it would destroy the rendered file. The
                // local copy stays in place exactly as for any other conflict,
                // and the outcome is RECORDED: it becomes a line in the same
                // `orchestrator_user_modified_preserved` entry every other
                // pre-merge outcome lands in (emitted before the pull), because
                // a skipped conflict must be traceable whichever way the pull
                // then goes — folded in by the autostash, or stopped at the
                // divergence dialog, which must not appear unexplained.
                if is_rendered_root_file(&rel_path_str) {
                    tracing::warn!(
                        "[vct] pre_merge: {} conflicted but is a RENDERED root file — local \
                         copy kept, no .from-upstream- sidecar written (install.py re-renders it)",
                        rel_path_str
                    );
                    outcomes.push(MergeOutcome {
                        path: rel_path,
                        kind: MergeOutcomeKind::RenderedConflictKeptLocal {
                            ours_sha: short_sha(base_sha),
                            theirs_sha: short_sha(theirs_sha),
                        },
                    });
                    continue;
                }
                // Sidecar the upstream version, keep local in place. Same line
                // endings as the local copy, so the two can be compared.
                let sidecar = sidecar_path_for(install_path, &rel_path, theirs_sha);
                let theirs = with_line_endings_of(&raw, &ours, &theirs);
                if let Err(e) = atomic_write(&sidecar, &theirs) {
                    tracing::warn!(
                        "[vct] pre_merge: sidecar write failed for {} ({}): {} — skipping",
                        rel_path_str,
                        sidecar.display(),
                        e
                    );
                    continue;
                }
                outcomes.push(MergeOutcome {
                    path: rel_path,
                    kind: MergeOutcomeKind::PreservedWithUpstreamSidecar {
                        upstream_sidecar_path: sidecar,
                        ours_sha: short_sha(base_sha),
                        theirs_sha: short_sha(theirs_sha),
                    },
                });
            }
            Err(e) => {
                tracing::warn!(
                    "[vct] pre_merge: 3-way merge errored for {}: {} — skipping (git pull will handle)",
                    rel_path_str, e
                );
                // Skip = no entry in outcomes for this path; falls
                // through to git pull's default error path.
            }
        }
    }

    Ok(outcomes)
}

/// Atomic-ish write: temp-sibling + `std::fs::rename`. Used for both
/// merged-content writes and sidecar writes. Avoids torn files if the
/// host process is interrupted mid-write.
fn atomic_write(target: &Path, bytes: &[u8]) -> std::io::Result<()> {
    if let Some(parent) = target.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let mut tmp = target.to_path_buf();
    let file_name = target
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_else(|| "tmp".to_string());
    // Include a uuid in the temp name so concurrent calls don't collide.
    let nonce = uuid::Uuid::new_v4().simple().to_string();
    tmp.set_file_name(format!(".{}.{}.tmp", file_name, nonce));
    std::fs::write(&tmp, bytes)?;
    // Rename is atomic within a filesystem on POSIX; on Windows it's
    // atomic except when the destination is open (which it can't be —
    // we just wrote tmp and target is closed).
    std::fs::rename(&tmp, target)
}

// ---------------------------------------------------------------------------
// Deferral emission: shell out to vco_lib.deferral_report.
//
// The Python writer at `vco_lib/deferral_report.py` is the canonical
// path: it does atomic markdown writes, injects the CLAUDE.md "see
// UPDATE_DEFERRED.md" reminder block, and handles the read/parse cycle
// for round-tripping. Mirroring the precedent set by
// `commands::storage_ux::emit_deferral`, we shell out to a small
// Python `-c` snippet rather than re-implementing the markdown writer
// in Rust.
//
// The Rust → Python invocation is best-effort: any failure (no python
// on PATH, malformed clone, subprocess returns non-zero) is logged and
// swallowed. Deferrals are an FYI mechanism; a failure here mustn't
// mask the original update success.
// ---------------------------------------------------------------------------

/// Emit one `orchestrator_user_modified_preserved` deferral entry
/// summarising every actionable outcome (merged, sidecar-preserved, or a
/// rendered file's conflict kept local without a sidecar).
/// `NoChange` outcomes are filtered out — they don't need user action.
///
/// One entry per call (not per file). The entry body lists every
/// affected file inline so the UPDATE_DEFERRED.md viewer renders a
/// single section, not N near-duplicate sections.
pub(crate) fn emit_orchestrator_user_modified_deferrals(
    install_path: &Path,
    outcomes: &[MergeOutcome],
    pull_branch: &str,
) -> Result<(), String> {
    let actionable: Vec<&MergeOutcome> = outcomes
        .iter()
        .filter(|o| o.is_actionable_for_deferral())
        .collect();
    if actionable.is_empty() {
        // Nothing to defer — every outcome was NoChange.
        return Ok(());
    }

    let (title, detected, why_deferred, command_to_apply) =
        build_deferral_text(install_path, &actionable, pull_branch);

    // v0.2.77 (Part 7c task 4): interpreter resolution + the injection-safe
    // `-c` snippet + spawn now live in the shared deferral writer. For an
    // orchestrator-root update, sys.path root == report folder == install_path.
    // Best-effort: a failure (no python, subprocess non-zero) must NOT mask
    // the update success — log + continue with Ok(()).
    let fields = crate::services::deferral::DeferralEntryFields {
        condition_id: "orchestrator_user_modified_preserved",
        title: &title,
        detected: &detected,
        why_deferred: &why_deferred,
        command_to_apply: &command_to_apply,
        severity: "info",
    };
    if let Err(e) =
        crate::services::deferral::emit_deferral_entry(install_path, install_path, &fields)
    {
        tracing::warn!(
            "[vct] pre_merge: deferral emit failed: {} — deferral may be missing, continuing",
            e
        );
    }
    Ok(())
}

/// Build the four free-form text fields for the deferral entry. Kept
/// out of the main emit fn so the JSON-shape unit test can call it
/// without spawning Python.
pub(crate) fn build_deferral_text(
    install_path: &Path,
    actionable: &[&MergeOutcome],
    pull_branch: &str,
) -> (String, String, String, String) {
    let n = actionable.len();
    let title = format!(
        "{} orchestrator-root file{} preserved/merged during update",
        n,
        if n == 1 { "" } else { "s" }
    );
    // Per-file bullet list, capped at 100 entries to bound the
    // UPDATE_DEFERRED.md growth. (Same cap as
    // _format_file_list_md in project_init.py.)
    const CAP: usize = 100;
    let mut bullets: Vec<String> = Vec::new();
    let mut shown = 0usize;
    for outcome in actionable {
        if shown >= CAP {
            break;
        }
        match &outcome.kind {
            MergeOutcomeKind::Merged {
                ours_sha,
                theirs_sha,
            } => {
                bullets.push(format!(
                    "  - `{}` — auto-merged (3-way, ours={} theirs={})",
                    outcome.path.display(),
                    ours_sha,
                    theirs_sha,
                ));
            }
            MergeOutcomeKind::PreservedWithUpstreamSidecar {
                upstream_sidecar_path,
                ours_sha,
                theirs_sha,
            } => {
                let sidecar_rel = upstream_sidecar_path
                    .strip_prefix(install_path)
                    .unwrap_or(upstream_sidecar_path);
                bullets.push(format!(
                    "  - `{}` — conflict; local preserved, upstream saved as `{}` (base={} theirs={})",
                    outcome.path.display(),
                    sidecar_rel.display(),
                    ours_sha,
                    theirs_sha,
                ));
            }
            MergeOutcomeKind::RenderedConflictKeptLocal {
                ours_sha,
                theirs_sha,
            } => {
                // Deliberately names NO sidecar path: the clear probe
                // (`deferral_probes.orchestrator_sidecars_still_present`) reads
                // backticked `*.from-upstream-*` paths as outstanding work, and
                // there is none for a rendered file.
                bullets.push(format!(
                    "  - `{}` — conflict on a RENDERED file; your local copy was kept in place \
                     and no upstream copy was saved (upstream's tracked copy is the placeholder \
                     install.py renders this file from) (base={} theirs={})",
                    outcome.path.display(),
                    ours_sha,
                    theirs_sha,
                ));
            }
            MergeOutcomeKind::NoChange => {
                // Filtered out earlier; defensive.
                continue;
            }
        }
        shown += 1;
    }
    if actionable.len() > CAP {
        bullets.push(format!("  - ... and {} more", actionable.len() - CAP));
    }
    // v0.2.100 U17: the COMPLETE sidecar list (never capped), machine-readable,
    // in the one format the clear probe reads — so the entry and its probe
    // name the same files.
    let sidecars: Vec<String> = actionable
        .iter()
        .filter_map(|o| match &o.kind {
            MergeOutcomeKind::PreservedWithUpstreamSidecar {
                upstream_sidecar_path,
                ..
            } => Some(
                upstream_sidecar_path
                    .strip_prefix(install_path)
                    .unwrap_or(upstream_sidecar_path)
                    .display()
                    .to_string(),
            ),
            _ => None,
        })
        .collect();
    let detected = format!(
        "During an orchestrator-root update pulling from `{}/{}`, {} \
         user-editable file(s) had both local and upstream changes. \
         VCO ran a per-path 3-way merge before `git pull`:\n{}\n{}",
        crate::commands::self_update::VCO_UPSTREAM_REMOTE,
        pull_branch,
        n,
        bullets.join("\n"),
        render_sidecar_list_line(&sidecars),
    );
    let why_deferred = String::from(
        "Default-to-safety: when a file in the user-editable allowlist \
         (`CLAUDE.md`, `knowledge/**/*.md`, `.claude/CONTEXT_STATE.md`, \
         `.claude/MEMORY.md`, etc.) has both local edits and upstream \
         edits, VCO auto-merges non-overlapping changes but PRESERVES \
         local content when the merge has conflicts. The upstream version \
         is saved alongside as `<path>.from-upstream-<sha>` so you can \
         inspect or accept it manually.",
    );
    // Per-OS the `mv` command is the same on POSIX and works on Windows
    // via `cmd /c move`. We give POSIX form as the default and mention
    // the Windows alternative in prose, mirroring how UPDATE_DEFERRED.md
    // is read by the launcher (markdown viewer, not a shell).
    let mut cmd_lines: Vec<String> = vec![
        "# Inspect the upstream version side-by-side with your local:".to_string(),
        "#   diff -u <path> <path>.from-upstream-<sha>".to_string(),
        "#".to_string(),
        "# Accept upstream (overwrite local with the upstream version):".to_string(),
    ];
    for outcome in actionable.iter().take(CAP) {
        if let MergeOutcomeKind::PreservedWithUpstreamSidecar {
            upstream_sidecar_path,
            ..
        } = &outcome.kind
        {
            let local_rel = outcome.path.display().to_string();
            let sidecar_rel = upstream_sidecar_path
                .strip_prefix(install_path)
                .unwrap_or(upstream_sidecar_path)
                .display()
                .to_string();
            cmd_lines.push(format!(
                "#   mv {} {}    # POSIX",
                shell_quote(&sidecar_rel),
                shell_quote(&local_rel),
            ));
            cmd_lines.push(format!(
                "#   move {} {}   # Windows cmd.exe",
                win_quote(&sidecar_rel),
                win_quote(&local_rel),
            ));
        }
    }
    cmd_lines.push("#".to_string());
    cmd_lines.push("# OR keep your local edits and delete the upstream sidecar:".to_string());
    for outcome in actionable.iter().take(CAP) {
        if let MergeOutcomeKind::PreservedWithUpstreamSidecar {
            upstream_sidecar_path,
            ..
        } = &outcome.kind
        {
            let sidecar_rel = upstream_sidecar_path
                .strip_prefix(install_path)
                .unwrap_or(upstream_sidecar_path)
                .display()
                .to_string();
            cmd_lines.push(format!("#   rm {}      # POSIX", shell_quote(&sidecar_rel)));
            cmd_lines.push(format!(
                "#   del {}     # Windows cmd.exe",
                win_quote(&sidecar_rel)
            ));
        }
    }
    let rendered_kept: Vec<String> = actionable
        .iter()
        .take(CAP)
        .filter(|o| matches!(o.kind, MergeOutcomeKind::RenderedConflictKeptLocal { .. }))
        .map(|o| o.path.display().to_string())
        .collect();
    if !rendered_kept.is_empty() {
        cmd_lines.push("#".to_string());
        cmd_lines.push(format!(
            "# Rendered file(s) kept as they are: {}. There is nothing to adopt —",
            rendered_kept.join(", ")
        ));
        cmd_lines.push(
            "# install.py re-renders the AUTO block after the update. If the update stopped"
                .to_string(),
        );
        cmd_lines.push(
            "# at the divergence dialog, this file (locally modified AND changed upstream)"
                .to_string(),
        );
        cmd_lines.push("# is why; decide there — your copy is still in place.".to_string());
    }
    cmd_lines.push("#".to_string());
    cmd_lines.push("# Auto-merged files were already written to the working tree;".to_string());
    cmd_lines.push("# review them with `git diff HEAD`.".to_string());
    // v0.2.91 WP-B: name the THIRD exit. Before the registry this condition was
    // immortal in practice — a user who had decided to keep their local edits
    // had no way to retire the entry, so it sat in the ledger for weeks. The
    // registry gives it `dismiss_key = ["preserved_sidecars"]`, so a dismissal
    // holds only while the preserved set is unchanged: a LATER update that
    // preserves different files re-raises it rather than being swallowed.
    cmd_lines.push("#".to_string());
    cmd_lines.push("# Or silence this entry (holds until the preserved set changes):".to_string());
    // `--folder .` (not a `<install>` placeholder): every other command line in
    // this block — the `mv`/`rm` pairs above — is repo-relative and assumes the
    // user is standing in the install root, so a placeholder here is the one
    // line they cannot copy-paste.
    cmd_lines.push(
        "#   python -m vco_lib.project_init dismiss-deferral --folder . \
         --condition-id orchestrator_user_modified_preserved"
            .to_string(),
    );
    let command_to_apply = cmd_lines.join("\n");
    (title, detected, why_deferred, command_to_apply)
}

/// v0.2.100 U17 — marker of the machine-readable sidecar list line. MUST MATCH
/// `vco_lib/deferral_probes.py::SIDECAR_LIST_MARKER`; the line format is pinned
/// for both languages by `tests/fixtures/sidecar_list_line.json`.
pub(crate) const SIDECAR_LIST_MARKER: &str = "vco-sidecars:";

/// `<!-- vco-sidecars: ["a/b.md.from-upstream-x", …] -->` — an HTML comment
/// (invisible in the rendered ledger), repo-relative POSIX paths (a Windows
/// `\` is normalised), JSON array. The clear probe reads exactly these.
pub(crate) fn render_sidecar_list_line(paths: &[String]) -> String {
    let posix: Vec<String> = paths.iter().map(|p| p.replace('\\', "/")).collect();
    format!(
        "<!-- {} {} -->",
        SIDECAR_LIST_MARKER,
        serde_json::to_string(&posix).unwrap_or_else(|_| "[]".to_string())
    )
}

/// POSIX shell-safe quoting (single-quote escape). Shared with the
/// printed `.env` remediation in `projects_v2::dotenv_kg_drift_warning`.
pub(crate) fn shell_quote(s: &str) -> String {
    if s.chars()
        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.' | '/' | ':'))
    {
        s.to_string()
    } else {
        // Wrap in single quotes, escape any embedded single quote.
        format!("'{}'", s.replace('\'', "'\\''"))
    }
}

/// Windows cmd.exe-safe quoting.
fn win_quote(s: &str) -> String {
    if s.chars()
        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.' | '/' | '\\' | ':'))
    {
        s.to_string()
    } else {
        format!("\"{}\"", s.replace('"', "\\\""))
    }
}

// v0.2.77 (Part 7c task 4): the per-site `py_quote` and
// `pick_python_for_deferral` copies were removed. Deferral emission now
// routes through the shared `crate::services::deferral::emit_deferral_entry`,
// which owns interpreter resolution + the injection-safe `-c` snippet +
// the Python-string escaper. `build_deferral_text` (below) still builds the
// four site-specific free-form fields.

/// v0.2.56 (Defect A fix): stateless probe — would merging the local
/// HEAD with `vco_upstream/<branch>` produce a conflict-free tree?
///
/// THE PROBLEM this solves: a real 3rd-party user's Claude COMMITS KG
/// nodes locally (the encouraged behavior — `post-file-edit` hook +
/// CLAUDE.md both push it). Those local commits make `git pull
/// --ff-only` refuse with non-fast-forward, surfacing the scary
/// "Merge / Rebase / Cancel" modal — EVEN WHEN a real `git merge`
/// would be 100% conflict-free (committed KG additions never overlap
/// upstream's source/version/binary changes). The pre-merge step
/// (`run_pre_merge_user_editable`) can't help here: it only inspects
/// `git status --porcelain` (UNcommitted edits), so it's blind to the
/// committed divergence. Result: every active install hits the modal on
/// every update — not an edge case, the default trajectory.
///
/// THE FIX: before deciding `--ff-only` is the only option, ask git
/// "would the merge conflict?" via `git merge-tree --write-tree HEAD
/// <theirs>`. This is STATELESS: it computes the merge in git's object
/// store and writes NOTHING to the working tree or index (unlike `git
/// merge --no-commit`, which mutates the tree and needs an `--abort`
/// even on success — a process death between merge-start and abort
/// would leave a half-merged tree). Exit code contract (git >= 2.38,
/// `man git-merge-tree`): 0 = clean, 1 = conflicts, >=2 = the merge
/// could not even start (missing ref, etc.).
///
/// Returns:
///   - `Ok(true)`  — merge is conflict-free; caller should do a REAL
///                   `git merge` (not `--ff-only`) and proceed silently.
///   - `Ok(false)` — real content conflict (exit 1) OR merge couldn't
///                   start (exit >=2): caller must keep the modal so the
///                   user resolves by hand. (Conservative: any non-zero,
///                   non-clean outcome routes to the modal.)
///   - `Err(_)`    — subprocess spawn failure ONLY; caller treats as
///                   "can't probe" and falls back to the modal.
///
/// `theirs` is the already-resolved upstream tip SHA (use
/// `compute_theirs_sha`) — we pass a concrete SHA rather than the
/// `vco_upstream/<branch>` ref so this can't race an upstream push that
/// lands between the fetch and the probe.
///
/// v0.2.79 §A: this is now the thin boolean VIEW over
/// `committed_divergence_merged_tree_oid` (the SSOT that also feeds the
/// pop-probe). `resolve_divergence_pull_plan` consumes the OID helper directly
/// (it needs the tree, not just the bool), so this wrapper's only in-tree
/// callers are the v0.2.56 probe tests that assert the boolean contract — hence
/// `allow(dead_code)` outside `cfg(test)`. Keep it: it documents + pins the
/// clean/conflict semantics independently of the OID plumbing.
#[cfg_attr(not(test), allow(dead_code))]
pub(crate) async fn committed_divergence_merges_cleanly(
    install_path: &Path,
    theirs: &str,
) -> Result<bool, String> {
    // Derive the boolean from the SAME `merge-tree --write-tree` call the
    // v0.2.79 pop-probe uses to read the merged tree (one source of truth —
    // see `committed_divergence_merged_tree_oid`). `Some(oid)` = clean merge
    // (exit 0), `None` = conflict / merge-couldn't-start (any non-zero).
    Ok(committed_divergence_merged_tree_oid(install_path, theirs)
        .await?
        .is_some())
}

/// v0.2.79 §A — run `git merge-tree --write-tree HEAD <theirs>` and return the
/// resulting merged-tree OID when the committed divergence merges cleanly.
///
/// This is the shared primitive behind BOTH:
///   * `committed_divergence_merges_cleanly` (the boolean gate — `is_some()`), and
///   * the v0.2.79 pop-probe (`pop_probe_all_clean`), which reads per-file blobs
///     out of `<merged-tree-oid>` to model what the `--autostash` POP will see.
///
/// Exit-code contract (git >= 2.38, `man git-merge-tree`): exit 0 = clean
/// (stdout's FIRST line is the merged-tree OID), exit 1 = content conflict,
/// exit >=2 (git uses 128) = the merge couldn't even start (unrelated
/// histories / missing object). Verified empirically on git 2.43:
///   - non-overlapping edits on different lines → exit 0, single-line OID;
///   - same-line divergent edits → exit 1, multi-section stdout.
///
/// Returns:
///   - `Ok(Some(oid))` — clean; `oid` is the merged tree, readable via
///     `git show <oid>:<path>` for any path present in the merged tree.
///   - `Ok(None)` — conflict (exit 1) OR merge couldn't start (>=2): every
///     non-zero outcome is conservatively "not clean" (no OID).
///   - `Err(_)` — subprocess spawn failure ONLY (caller treats as "can't
///     probe" → conservative FfOnly).
pub(crate) async fn committed_divergence_merged_tree_oid(
    install_path: &Path,
    theirs: &str,
) -> Result<Option<String>, String> {
    let out = tokio::process::Command::new("git")
        .silent()
        .args(["merge-tree", "--write-tree", "HEAD", theirs])
        .current_dir(install_path)
        .output()
        .await
        .map_err(|e| format!("git merge-tree spawn failed: {}", e))?;
    if !out.status.success() {
        // Exit 1 (conflict) or >=2 (couldn't start) → no clean tree.
        return Ok(None);
    }
    // Exit 0: the first stdout line is the merged-tree OID. (On a clean merge
    // that's the ONLY line; the extra "Conflicted file info" / message sections
    // only appear on the exit-1 path, which we already returned None for.)
    let oid = String::from_utf8_lossy(&out.stdout)
        .lines()
        .next()
        .map(|s| s.trim().to_string())
        .unwrap_or_default();
    if oid.is_empty() {
        // Defensive: exit 0 but no OID printed (shouldn't happen) → treat as
        // "can't prove a usable tree" rather than fabricate one.
        Ok(None)
    } else {
        Ok(Some(oid))
    }
}

/// Tracked-and-locally-modified paths from `git status --porcelain -z`
/// stdout, in status order. Untracked (`??`) entries are excluded.
///
/// ONE PARSER, ONE HOME (v0.2.95 MINOR-A). Two callers intersect their results
/// with each other — `tracked_modified_overlapping_upstream` below and
/// `self_update::blocking_changes` — so they must agree on the path
/// REPRESENTATION, not merely on the intent. They did not: the self-update
/// guard parsed NON-`-z` porcelain, which quotes/escapes unusual paths
/// (`core.quotePath`) and renders a rename as `R  old -> new`, while this side
/// parsed `-z`, which is literal and emits the rename's old path as a separate
/// record. A staged rename or a quoted path therefore appeared under two
/// different spellings and the intersection could NEVER match — the path
/// silently left the narrowed refusal and the user met an opaque autostash
/// abort instead of a sentence naming their file. The two formats look correct
/// in isolation, which is exactly why this had to become one function.
///
/// `-z` is the format both use: it is the only one that reports paths
/// literally, so no un-quoting step can disagree.
pub(crate) fn parse_tracked_modified_z(stdout: &[u8]) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    let mut records = stdout.split(|b| *b == 0u8);
    while let Some(rec) = records.next() {
        if rec.len() < 4 {
            continue;
        }
        let x = rec[0];
        let y = rec[1];
        // Untracked entry is `?` in both columns — skip (git stash never
        // touches it, so it can't pop-conflict).
        if x == b'?' {
            continue;
        }
        // Rename/copy entries (`R`/`C`) emit a SECOND NUL record (the old
        // path) — consume + ignore it; the new path (this record) is what
        // a merge cares about.
        if x == b'R' || x == b'C' {
            let _ = records.next();
        }
        // Any tracked path with a non-clean status (M/A/D/R/C/U in X or Y).
        if x != b' ' || y != b' ' {
            if let Ok(path) = std::str::from_utf8(&rec[3..]) {
                if !path.is_empty() && !out.iter().any(|p| p == path) {
                    out.push(path.to_string());
                }
            }
        }
    }
    out
}

/// v0.2.58: the precise pop-conflict-risk check that replaces the blunt
/// `working_tree_is_clean` gate for the auto-merge decision.
///
/// THE PROBLEM with `working_tree_is_clean` (review of the v0.2.56 B1
/// guard): it treats ANY `git status --porcelain` output as "dirty" →
/// bails the silent auto-merge to the modal. But an installed orchestrator
/// is PERMANENTLY dirty in the expected way — a real instance had 540
/// dirty entries, 538 of them UNTRACKED user KG nodes + scratch files, 2
/// tracked-modified, with ZERO overlap with what upstream changed. None of
/// those could cause the `--autostash` pop-conflict the guard exists to
/// prevent, yet the blunt gate showed the scary divergence modal anyway.
///
/// THE PRECISE HAZARD the guard must actually catch: `git pull --no-rebase
/// --autostash` stashes LOCAL changes, merges, then pops. A pop conflict
/// can ONLY happen for a file that is (a) tracked + locally-modified (git
/// stash does NOT touch untracked files — they're never stashed) AND (b)
/// also changed by upstream in this merge (otherwise the pop re-applies
/// onto unchanged content, no conflict). So the ONLY risk set is
/// `tracked-modified ∩ upstream-changed`. Everything else — all untracked
/// files (user KG nodes, scratch), and tracked-modified files upstream
/// didn't touch — is safe to auto-merge over.
///
/// This honors the design principle that the update flow must NOT CARE
/// about the user's KG nodes / scratch / any expected-to-diverge file: it
/// only blocks when a genuine merge-time conflict is actually possible.
///
/// Returns the risk set (empty = safe to auto-merge). `base`/`theirs` are
/// the merge-base + upstream-tip SHAs (from `compute_base_sha` /
/// `compute_theirs_sha`). Never raises; on a git error returns the inputs
/// such that the caller treats the tree as risky (conservative).
pub(crate) async fn tracked_modified_overlapping_upstream(
    install_path: &Path,
    base: &str,
    theirs: &str,
) -> Result<Vec<String>, String> {
    // (1) tracked + locally-modified paths (EXCLUDING untracked `??`).
    //     We parse `git status --porcelain -z` directly here rather than
    //     calling `list_locally_modified` because that helper INCLUDES
    //     untracked entries (which we must exclude — git stash skips them,
    //     so they can't pop-conflict) and returns only the new path for
    //     renames. The `-z` record walk is now SHARED: v0.2.95 extracted
    //     `parse_tracked_modified_z` and both this helper and
    //     `self_update::blocking_changes` call it. That extraction was the
    //     fix for a real defect, not tidying — the two sides INTERSECT, so
    //     they had to agree on a path's SPELLING, and while one parsed
    //     non-`-z` (`R  old -> new`, quoted/escaped unusual paths) and the
    //     other `-z` (literal, rename's old path in its own record), a
    //     staged rename or quoted path could never match and silently
    //     escaped the narrowed refusal into an opaque autostash abort.
    let status = tokio::process::Command::new("git")
        .silent()
        .args(["status", "--porcelain", "-z"])
        .current_dir(install_path)
        .output()
        .await
        .map_err(|e| format!("git status (tracked-modified) spawn failed: {}", e))?;
    if !status.status.success() {
        // Can't read status → be conservative: signal risk by returning a
        // sentinel non-empty list so the caller bails to --ff-only/modal.
        return Ok(vec!["<status-read-failed>".to_string()]);
    }
    let tracked_modified: std::collections::HashSet<String> =
        parse_tracked_modified_z(&status.stdout)
            .into_iter()
            .collect();
    if tracked_modified.is_empty() {
        return Ok(Vec::new()); // nothing tracked-modified → no risk at all.
    }

    // (2) files upstream changed in this merge (merge-base..theirs).
    // CONCERN-1 fix: use `-z` (NUL-separated, LITERAL paths). Without it,
    // `git diff --name-only` honors `core.quotePath` (default true) and
    // octal-escapes non-ASCII paths (e.g. `"caff\303\250.md"`), while step
    // 1's `status --porcelain -z` emits the LITERAL path — so the
    // HashSet intersection would MISS a non-ASCII file that is both
    // tracked-modified AND upstream-changed, under-classifying a real
    // pop-conflict risk as safe (the dangerous direction). `-z` makes both
    // sides literal so the intersection is correct for any filename.
    let spec = format!("{}...{}", base, theirs);
    let diff = tokio::process::Command::new("git")
        .silent()
        .args(["diff", "--name-only", "-z", &spec])
        .current_dir(install_path)
        .output()
        .await
        .map_err(|e| format!("git diff (upstream-changed) spawn failed: {}", e))?;
    if !diff.status.success() {
        // Can't compute the upstream set → conservative: treat ALL
        // tracked-modified as risky.
        return Ok(tracked_modified.into_iter().collect());
    }
    let upstream_changed: std::collections::HashSet<String> = String::from_utf8_lossy(&diff.stdout)
        .split('\0')
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .collect();

    // (3) the ONLY pop-conflict-risk set: tracked-modified ∩ upstream-changed.
    Ok(tracked_modified
        .intersection(&upstream_changed)
        .cloned()
        .collect())
}

// ---------------------------------------------------------------------------
// v0.2.79 §A — pop-probe: model the `--autostash` POP per risk file
// ---------------------------------------------------------------------------
//
// THE PROBLEM v0.2.79 §A solves: pre-v0.2.79, `resolve_divergence_pull_plan`
// bailed straight to `FfOnly` (the divergence modal) the moment the
// `tracked-modified ∩ upstream-changed` pop-conflict-risk set was NON-EMPTY.
// But a NON-EMPTY risk set does NOT mean the `--autostash` POP would actually
// conflict: the pop is a 3-way merge (base = pre-merge HEAD:file, and the two
// sides are the merged-result:file and the user's working edit), and that
// 3-way can be perfectly clean even when both HEAD and upstream touched the
// file — as long as the edits don't overlap. The user's report (2026-07-12,
// ×2): "we must NOT stop on the modal when files from a previous build are
// present — that's EXPECTED." The defensive fix: before bailing, PROBE whether
// the pop would conflict; if every risk file pop-probes clean, route to
// `RealMerge` instead of the modal.
//
// DATA-SAFETY (A.3): the pop-probe is an OPTIMIZATION, not the safety net of
// record. It uses `git merge-file` (line-based, content-only), while the real
// pop uses merge-ort (rename/mode/symlink aware), so the probe CAN false-CLEAN
// on rare tree-aware cases (mode-only change, rename-with-edit). This is NOT
// silent data loss: BOTH update surfaces already run a post-pull autostash-pop
// BACKSTOP (installer.rs:~4638-4700 + self_update.rs:~798-831) that detects the
// `UU`/dangling-stash AFTER a RealMerge exits 0 and routes to the modal without
// proceeding on a broken tree — the stash stays intact, the flow aborts before
// install.py/restart. The pop-probe only avoids the modal on the common CLEAN
// case; the backstop absorbs its false-CLEANs. NEVER remove that backstop.

/// Paths to EXCLUDE from the pop-conflict-risk set before pop-probing (A.6).
///
/// `launcher/dist/**` holds the compiled launcher/hub/updater binaries. A
/// dirtied dist binary should not force the divergence modal: a rebuilt binary
/// vs a merged binary is a BINARY 3-way, and `do_3way_merge`'s NUL heuristic
/// returns `Err` → the probe would conservatively keep it in the risk set →
/// modal, re-introducing the exact complaint this exclusion exists to fix.
/// Excluding it is safe because the post-pull tail now guarantees HEAD's blob
/// reaches the canonical path (staging + stage1 handoff, v0.2.91 WI-1..WI-4).
///
/// Scope: TIGHT — only `launcher/dist/` (NOT a broad `*bin*` / `*.wasm` glob).
///
/// CORRECTED v0.2.91 (WI-6) — two premises here were wrong and they mattered:
///
///  1. *"install.py --update REGENERATES these immediately AFTER the merge, so
///     their merge-time content is moot."* False for a binary-download user:
///     install.py's dist refresh only fires when a freshly CARGO-BUILT
///     `target/release/vct-launcher-temp` exists. A download user's dist tree
///     was never regenerated by install.py at all (v0.2.91 adds the
///     `git checkout`-based restore leg that finally makes this true).
///  2. *"A download-user never dirties dist, so this exclusion is a NO-OP for
///     the primary (binary-download) case."* False in exactly the field
///     scenario this release was written for: a Windows swap that fails leaves
///     the canonical `.exe` holding OLD bytes = git-dirty, and a user who
///     hand-copies a working binary into `launcher/dist/` dirties it directly.
///     For those installs the exclusion is load-bearing, not inert — it is what
///     keeps the update flowing while WI-1..WI-3 deliver the binary.
const DIST_BINARY_EXCLUDE_PREFIXES: &[&str] = &["launcher/dist/"];

/// True when `rel_path` is a regenerated dist binary that should be excluded
/// from the pop-conflict-risk set before probing (A.6). Path separators are
/// normalised to `/` first so this matches on Windows (`launcher\dist\...`).
fn is_dist_binary_excluded(rel_path: &str) -> bool {
    let normalised = rel_path.replace('\\', "/");
    DIST_BINARY_EXCLUDE_PREFIXES
        .iter()
        .any(|prefix| normalised.starts_with(prefix))
}

/// Outcome of pop-probing a single risk file.
#[derive(Debug, PartialEq, Eq)]
enum PopProbe {
    /// The `--autostash` POP would apply cleanly for this file → does not
    /// block the auto-merge.
    Clean,
    /// The POP would conflict (content conflict, OR a tree-op like
    /// modify/delete or add-over-modified) → the whole plan must stay FfOnly.
    Conflict,
}

/// v0.2.79 §A — pop-probe ONE risk-set file: would the `--autostash` POP
/// conflict for it?
///
/// Models the real stash-pop 3-way (verified empirically — reviews/
/// v0279-plan-review-2026-07-12.md §A.1):
///   * base   = `HEAD:<file>` (the pre-merge HEAD — the tree the stash is
///              recorded against; NOT the merge-base, which can differ),
///   * ours   = the working-tree bytes of `<file>` (the user's uncommitted edit),
///   * theirs = `<merged_tree_oid>:<file>` (what the merge produced).
/// (OURS/THEIRS labels only affect marker text, not the clean/conflict exit —
/// verified — so this orientation decides conflict-vs-clean correctly.)
///
/// A.2 TREE-OP GUARD (runs FIRST, before any content merge): if the file is
/// DELETED by the merge (`read_blob_at_rev(merged_tree_oid, file) == Ok(None)`)
/// or ADDED by the merge over a tracked-modified path
/// (`read_blob_at_rev(HEAD, file) == Ok(None)`), the real pop is ALWAYS a
/// modify/delete (or add/add) conflict. Decide that as `Conflict` DIRECTLY —
/// do NOT feed an empty side to `merge-file` and rely on the incidental
/// empty-side conflict (that invariant is fragile; make it explicit).
///
/// Best-effort: any git/IO error → `Conflict` (conservative — an unprovable
/// file must not be waved through to a silent auto-merge).
async fn pop_probe_file(
    install_path: &Path,
    head: &str,
    merged_tree_oid: &str,
    file: &str,
) -> PopProbe {
    // A.2 — THEIRS side (merged tree). Ok(None) = deleted-by-merge → modify/delete.
    let theirs = match read_blob_at_rev(install_path, merged_tree_oid, file).await {
        Ok(Some(bytes)) => bytes,
        Ok(None) => {
            tracing::warn!(
                "[vct] pop_probe_file: {} is deleted-by-merge (absent from merged tree) — \
                 modify/delete conflict → keeping FfOnly.",
                file
            );
            return PopProbe::Conflict;
        }
        Err(e) => {
            tracing::warn!(
                "[vct] pop_probe_file: read merged-tree blob for {} failed ({}) — \
                 conservative Conflict.",
                file,
                e
            );
            return PopProbe::Conflict;
        }
    };
    // A.2 — BASE side (pre-merge HEAD). Ok(None) = added-over-a-tracked-modified
    // path (shouldn't happen — a risk-set file is tracked-modified, so it IS at
    // HEAD — but decide it explicitly rather than merging an empty base).
    let base = match read_blob_at_rev(install_path, head, file).await {
        Ok(Some(bytes)) => bytes,
        Ok(None) => {
            tracing::warn!(
                "[vct] pop_probe_file: {} absent at HEAD but in the tracked-modified risk set \
                 (add-over-modified) — conflict → keeping FfOnly.",
                file
            );
            return PopProbe::Conflict;
        }
        Err(e) => {
            tracing::warn!(
                "[vct] pop_probe_file: read HEAD blob for {} failed ({}) — conservative Conflict.",
                file,
                e
            );
            return PopProbe::Conflict;
        }
    };
    // OURS side = current working-tree bytes (the user's uncommitted edit).
    let ours = match tokio::fs::read(install_path.join(file)).await {
        Ok(bytes) => bytes,
        Err(e) => {
            tracing::warn!(
                "[vct] pop_probe_file: read working-tree bytes for {} failed ({}) — \
                 conservative Conflict.",
                file,
                e
            );
            return PopProbe::Conflict;
        }
    };
    // A.5 — REUSE the existing tested 3-way primitive (`do_3way_merge`); do NOT
    // hand-roll a second `git merge-file`. It handles the binary-NUL heuristic
    // (→ Err) and the exit-code mapping. `Err` (binary content, subprocess
    // failure) → conservative Conflict (can't prove clean).
    // `ours` in the form git stashes it, which is what the pop merges.
    let ours = as_git_stores_it(install_path, file, &ours, &base).await;
    match do_3way_merge(&ours, &base, &theirs).await {
        Ok(ThreeWayResult::Clean(_)) => PopProbe::Clean,
        Ok(ThreeWayResult::Conflict) => {
            tracing::warn!(
                "[vct] pop_probe_file: 3-way pop-probe CONFLICTS for {} → keeping FfOnly.",
                file
            );
            PopProbe::Conflict
        }
        Err(e) => {
            tracing::warn!(
                "[vct] pop_probe_file: 3-way pop-probe errored for {} ({}) — conservative \
                 Conflict.",
                file,
                e
            );
            PopProbe::Conflict
        }
    }
}

/// v0.2.79 §A — would the `--autostash` POP apply cleanly for EVERY file in the
/// pop-conflict-risk set (after excluding regenerated dist binaries, A.6)?
///
/// Returns `true` ONLY when every remaining risk file pop-probes `Clean`. Any
/// single `Conflict` (content OR tree-op) → `false` (the plan stays FfOnly).
/// An empty risk set (all excluded, or none to begin with) → `true` trivially —
/// but note the caller only invokes this when the risk set is non-empty.
///
/// `head` is the pre-merge HEAD (the stash base); `merged_tree_oid` is from
/// `committed_divergence_merged_tree_oid`. Excludes `launcher/dist/**` first
/// (A.6): those are overwritten by `install.py --update` right after the merge,
/// so their merge-time content is moot and a binary 3-way would falsely block.
async fn pop_probe_all_clean(
    install_path: &Path,
    head: &str,
    merged_tree_oid: &str,
    risk: &[String],
) -> bool {
    for file in risk {
        // Sentinel entries from the risk-check's error paths
        // ("<status-read-failed>", "<risk-check-failed>", "<no-merge-base>")
        // are not real files — they mean "we couldn't prove safety". A caller
        // never reaches here with those (they short-circuit to FfOnly upstream),
        // but be defensive: treat as unprovable → not clean.
        if file.starts_with('<') {
            return false;
        }
        // A.6 — regenerated dist binaries are overwritten post-merge; skip.
        if is_dist_binary_excluded(file) {
            continue;
        }
        if pop_probe_file(install_path, head, merged_tree_oid, file).await == PopProbe::Conflict {
            return false;
        }
    }
    true
}

// ---------------------------------------------------------------------------
// Shared divergence pull-strategy decision (v0.2.71 Piece 3)
// ---------------------------------------------------------------------------

/// Which `git pull`/`git rebase` strategy the update flow should use once
/// the A0 pre-merge step has run. This is the SINGLE source of truth for the
/// pull-strategy decision of the orchestrator update. Until v0.2.100 two
/// surfaces shared it (the MenuBar badge's `installer::update_orchestrator`
/// and the Preferences → Updates page's `self_update::apply_launcher_update`);
/// both are now the one pipeline (`update_run::run_update`).
///
/// Before v0.2.71 the decision lived inline only in `update_orchestrator`;
/// the self-update surface did a blind `--ff-only` and routed ANY committed
/// divergence (e.g. a committed KG node) to a destructive `reset --hard`
/// resync. Centralising the decision here kills that drift — both surfaces
/// now fold conflict-free committed divergence via a real merge, and reserve
/// the modal/resync for genuine conflict.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum PullPlan {
    /// `git pull --ff-only` — conservative: no merge commit, no rebase. Used
    /// when we can't positively confirm a clean auto-merge (theirs/base
    /// unresolvable, a pop-conflict risk exists, or merge-tree reports a
    /// conflict). A non-FF then surfaces the divergence modal / resync modal,
    /// never a silent wrong-merge.
    FfOnly,
    /// `git pull --no-rebase --no-edit --autostash` — a REAL merge that
    /// preserves local commits and folds them in silently. Chosen only when
    /// merge-tree proved the committed divergence merges cleanly AND the
    /// pop-conflict-risk set (`tracked-modified ∩ upstream-changed`) is empty.
    RealMerge,
    /// `git pull --rebase --autostash --no-edit` — replays the synthetic A0
    /// pre-merge commit (and any other local commits) onto upstream tip for a
    /// linear history. Chosen when the A0 pre-merge produced a synthetic
    /// commit (so HEAD already advanced past upstream).
    RebaseAutostash,
}

impl PullPlan {
    /// The exact `git` argument vector for this plan. Returned as owned
    /// `String`s so both call-sites build the SAME args from the SAME place
    /// (they can't drift). `remote` is the upstream remote name
    /// (`VCO_UPSTREAM_REMOTE`); `branch` is the resolved pull branch.
    pub(crate) fn pull_args(&self, remote: &str, branch: &str) -> Vec<String> {
        match self {
            PullPlan::FfOnly => vec![
                "pull".to_string(),
                "--ff-only".to_string(),
                remote.to_string(),
                branch.to_string(),
            ],
            PullPlan::RealMerge => vec![
                "pull".to_string(),
                "--no-rebase".to_string(),
                "--no-edit".to_string(),
                "--autostash".to_string(),
                remote.to_string(),
                branch.to_string(),
            ],
            PullPlan::RebaseAutostash => vec![
                "pull".to_string(),
                "--rebase".to_string(),
                "--autostash".to_string(),
                "--no-edit".to_string(),
                remote.to_string(),
                branch.to_string(),
            ],
        }
    }
}

/// THE single shared classifier for "did a merge/rebase/pull fail because of a
/// CONFLICT (or a dirty-tree refusal / autostash-pop) that should route to the
/// conflict-recovery flow, rather than a network/precondition error?".
///
/// v0.2.71 (BLOCKER-1 fix): pre-v0.2.71 there were TWO hand-maintained copies —
/// `installer::is_merge_or_rebase_conflict` and `self_update::is_merge_conflict`
/// — whose own comments admitted the drift hazard. They are now ONE function
/// here (the home of the shared `resolve_divergence_pull_plan`). Both surfaces
/// call this; they cannot diverge.
///
/// IMPORTANT — feed it the COMBINED stdout+stderr. git writes `CONFLICT (...)`
/// lines to STDOUT, not stderr; a classifier fed stderr-only silently misses
/// real conflicts (that was half of BLOCKER-1). Use `git_output_combined()` /
/// `run_git_capture` so both streams reach this matcher.
///
/// Phrases (git 2.34+):
///   - merge/rebase conflict: "CONFLICT (...)", "Automatic merge failed",
///     "could not apply", "Resolve all conflicts"
///   - dirty-tree refusal: "would be overwritten", "you have unstaged changes",
///     "cannot pull with rebase", "Please commit your changes or stash",
///     "Cannot merge with local modifications"
///
/// What became of the user's `--autostash` is NOT read here: git's wording for
/// it changed between versions, and a failed pull prints it whatever failed.
/// The stash and the index decide (`update_autostash::Settled`), and git's
/// report about it is taken out of the text first.
///
/// LOCALE NOTE (LOW-4): these are English substrings. git localizes user-facing
/// messages, so a non-English `LC_ALL`/`LANG` git would emit translated phrases
/// and this matcher would miss them. The callers therefore invoke git with
/// `LC_ALL=C` (see `run_git_capture`) so git always emits the C-locale English
/// wording this matcher expects. Do NOT rely on this matcher against
/// unspecified-locale git output.
pub(crate) fn is_pull_conflict(err: &str) -> bool {
    let lower = crate::commands::update_autostash::without_autostash_report(err).to_lowercase();
    lower.contains("conflict")
        || lower.contains("automatic merge failed")
        || lower.contains("could not apply")
        || lower.contains("resolve all conflicts")
        // dirty-tree refusals
        || lower.contains("would be overwritten")
        || lower.contains("you have unstaged changes")
        || lower.contains("cannot pull with rebase")
        || lower.contains("please commit your changes or stash")
        || lower.contains("cannot merge with local modifications")
}

/// v0.2.93 (field incident 2026-09-07) — did git REFUSE the pull / merge /
/// rebase because a merge or rebase is ALREADY in progress in the clone?
///
/// This is a third shape, distinct from both [`is_pull_conflict`] (a conflict
/// that just happened) and `is_untracked_overwrite_abort` (a pre-merge abort):
/// nothing new happened at all — git looked at `.git/MERGE_HEAD` /
/// `.git/rebase-merge/` and declined to start. The field incident: a first
/// "Merge upstream" click conflicted on one file and left `MERGE_HEAD`; after a
/// launcher restart the second click ran a fresh `git pull`, which printed
/// exactly
///
/// ```text
/// fatal: You have not concluded your merge (MERGE_HEAD exists).
/// hint: Please, commit your changes before you merge.
/// ```
///
/// No phrase in that text is in [`is_pull_conflict`]'s list — note the comma in
/// `Please, commit your changes before you merge` versus the dirty-tree
/// refusal's `Please commit your changes or stash them` — so it fell through to
/// the generic "git pull failed" toast with no sentinel and no modal, and the
/// stalled merge became invisible to every launcher surface.
///
/// Callers must test THIS classifier BEFORE [`is_pull_conflict`]: the
/// unmerged-files variant ends in `fatal: Exiting because of an unresolved
/// conflict.`, which the older classifier would claim as a fresh conflict.
///
/// Phrases (git 2.34–2.4x, C locale — same LOW-4 caveat as `is_pull_conflict`):
///   - merge in progress:  "You have not concluded your merge (MERGE_HEAD exists)."
///   - unmerged index:     "Pulling is not possible because you have unmerged files."
///                         "you need to resolve your current index first"
///   - rebase in progress: "It seems that there is already a rebase-merge directory"
///                         "I wonder if you are in the middle of another rebase."
///                         "It looks like 'git am' is in progress. Cannot rebase."
///
/// Deliberately NOT matched: "There is no merge in progress (MERGE_HEAD
/// missing)." — that is git saying the opposite — and the `git status`
/// wording "rebase in progress; onto …" (review round 1, NIT-6): a hook
/// echoing `git status` into the pull's output would otherwise trip this
/// classifier; only git's own refusal phrases above count.
pub(crate) fn is_merge_in_progress_refusal(err: &str) -> bool {
    let lower = err.to_lowercase();
    lower.contains("not concluded your merge")
        || lower.contains("merge_head exists")
        || lower.contains("you have unmerged files")
        || lower.contains("resolve your current index first")
        || lower.contains("there is already a rebase")
        || lower.contains("in the middle of another rebase")
        || lower.contains("is in progress. cannot rebase")
}

/// v0.2.93 — the ONE filesystem probe for "is a merge or rebase in progress
/// in this clone right now?". Returns `Some("merge")` when `.git/MERGE_HEAD`
/// exists, `Some("rebase")` when `.git/rebase-merge/` or `.git/rebase-apply/`
/// exists, `None` otherwise. Merge wins when both are present (cannot happen
/// through git itself; the order only matters for a hand-corrupted `.git`).
///
/// Extracted from the inline three-path probe `check_for_updates` carried
/// (installer.rs, the `merge_resolved_incomplete` computation) so the update
/// commands' pre-pull short-circuit, the stalled-merge badge, the pending-
/// conflict payload builder and the resume guard all read the SAME
/// definition. Pure filesystem — no git spawn — so it is cheap enough for
/// every poll of `check_for_updates`.
///
/// Reads `<root>/.git/...` directly (a normal clone, which every orchestrator
/// install is); a linked worktree whose `.git` is a gitdir pointer file reports
/// `None`, exactly as the inline probe it replaces did.
pub(crate) fn merge_or_rebase_in_progress(install_root: &Path) -> Option<&'static str> {
    let git_dir = install_root.join(".git");
    if git_dir.join("MERGE_HEAD").exists() {
        return Some("merge");
    }
    if git_dir.join("rebase-merge").exists() || git_dir.join("rebase-apply").exists() {
        return Some("rebase");
    }
    None
}

/// v0.2.88 (F2-followup) — is this git stderr the UNTRACKED-overwrite abort
/// shape? i.e. git refused the operation BEFORE it started because a local
/// UNTRACKED working-tree file would be clobbered by an incoming tracked file.
///
/// This is a DIFFERENT failure from the dirty-tree refusals in `is_pull_conflict`
/// ("Your LOCAL CHANGES … would be overwritten" — a tracked-modified refusal).
/// Both share the "would be overwritten by" substring, so `is_pull_conflict`
/// ALSO matches this shape — but routing it there is exactly the field defect:
/// the conflict flow's `collect_conflicted_files` reads UNMERGED INDEX entries,
/// which are empty when the abort happened before any merge began. This
/// classifier lets the caller catch the untracked-overwrite shape FIRST and
/// route it to the dedicated untracked-collision handler instead.
///
/// Matches BOTH observed variants (git 2.34+):
///   - merge:    "error: The following untracked working tree files would be
///                overwritten by merge:"
///   - checkout: "error: The following untracked working tree files would be
///                overwritten by checkout:"
///
/// LOCALE NOTE: same C-locale assumption as `is_pull_conflict` — callers invoke
/// git with `LC_ALL=C` so these English substrings are stable.
pub(crate) fn is_untracked_overwrite_abort(err: &str) -> bool {
    let lower = err.to_lowercase();
    lower.contains("untracked working tree files would be overwritten")
}

/// v0.2.88 (F2-followup) — parse the tab-prefixed file list out of an
/// untracked-overwrite abort stderr (the shape `is_untracked_overwrite_abort`
/// matches). git formats it as:
///
/// ```text
/// error: The following untracked working tree files would be overwritten by merge:
/// \tdocs/VCT_MODULE_MANIFEST_SPEC.md
/// \ttests/test_dual_write_chunk_budget.py
/// Please move or remove them before you merge.
/// Aborting
/// ```
///
/// We collect every TAB-prefixed line strictly BETWEEN the "would be overwritten
/// by <op>:" header line and the "Please move or remove" trailer. Returns POSIX
/// relative paths (git prints them forward-slashed on every OS).
///
/// Conservative by construction — this is the "never worse than current
/// behavior" guard from the fix spec:
///   * No header line present → empty list (the caller then falls back to the
///     existing raw-error path; parse failure never degrades to a wrong action).
///   * Header present but no tab-prefixed lines before the trailer → empty list.
///   * Handles both `merge` and `checkout` header variants; also tolerates a
///     missing trailer (collects tab lines until the first non-tab line).
///
/// git quotes paths containing "unusual" bytes (spaces are fine unquoted, but
/// e.g. non-ASCII under default `core.quotePath=true` come wrapped in double
/// quotes with C-style escapes). We DELIBERATELY do NOT attempt to un-quote:
/// the resolution command gates every returned path through an on-disk existence
/// + within-root check, and a quoted path simply won't match a real untracked
/// file → it's skipped (soft-fail), never acted on. Un-quoting is a follow-up if
/// a field case ever needs it; for now correctness-by-refusal is safer than a
/// half-right un-escaper.
pub(crate) fn parse_untracked_overwrite_files(err: &str) -> Vec<String> {
    let mut files = Vec::new();
    let mut in_block = false;
    for line in err.lines() {
        let lower = line.to_lowercase();
        if !in_block {
            // Enter the block on the header line (either op variant).
            if lower.contains("untracked working tree files would be overwritten") {
                in_block = true;
            }
            continue;
        }
        // Inside the block. The trailer ends it.
        if lower.contains("please move or remove") {
            break;
        }
        // git indents each path with a single leading TAB. A line that is not
        // tab-prefixed (e.g. a blank line, "Aborting", or the trailer we didn't
        // recognise) ends the file list — stop rather than swallow noise.
        if let Some(rest) = line.strip_prefix('\t') {
            let path = rest.trim_end_matches(['\r', '\n']).to_string();
            if !path.is_empty() {
                files.push(path);
            }
        } else if !line.trim().is_empty() {
            // A non-empty, non-tab line inside the block that isn't the trailer
            // → the file list is over. (A blank line is tolerated: git doesn't
            // emit one here, but skipping it is harmless.)
            break;
        }
    }
    files
}

/// Decide the pull strategy for a divergence-aware update. This is the SINGLE
/// source of truth, read by the update pipeline's pull sequence
/// (`update_pipeline::reconcile_and_pull`).
///
/// Decision tree (v0.2.79 §A — the pop-probe generalises the v0.2.58 gate):
///   - `pre_merge_committed && !generated_reconcile_committed` (the A0 pre-merge
///     synthesized a commit AND the generated-file reconcile did NOT) →
///     `RebaseAutostash` (the rebase arm owns the advanced HEAD).
///   - else resolve `theirs` (upstream tip):
///       - `Ok(None)` (tip unresolvable) / `Err` → `FfOnly` (conservative;
///         the bare pull surfaces the real error / the modal).
///       - `Ok(Some(theirs))`:
///           - compute `base` (merge-base; `None`/`Err` → flattened to None).
///           - `pop_conflict_risk` = `tracked_modified_overlapping_upstream`
///             (base `Some`; Err → sentinel = risky) or sentinel (base `None`).
///           - compute the merged-tree OID via
///             `committed_divergence_merged_tree_oid`:
///               - `None` (committed divergence conflicts / probe failed) →
///                 `FfOnly` ALWAYS (never auto-merge over a real merge conflict).
///               - `Some(oid)` (the merge itself is clean):
///                   - `pop_conflict_risk` EMPTY → `RealMerge` (the common
///                     committed-KG-divergence case).
///                   - `pop_conflict_risk` NON-EMPTY → pop-probe each risk file
///                     against `oid` (v0.2.79 §A; dist binaries excluded):
///                       - every file pop-probes CLEAN → `RealMerge` (no modal).
///                       - any file pop-probes CONFLICT → `FfOnly`.
///
/// PRE-v0.2.79 a NON-EMPTY pop_conflict_risk short-circuited to `FfOnly`
/// immediately; the pop-probe now checks whether the `--autostash` POP would
/// ACTUALLY conflict before bailing to the modal (user report 2026-07-12:
/// "don't stop on the modal when files from a previous build are present").
///
/// DATA-SAFETY: the pop-probe is an OPTIMISATION (line-based); the post-pull
/// autostash-pop BACKSTOP on both surfaces (installer.rs + self_update.rs) is the
/// safety net of record that catches any tree-aware false-CLEAN after the fact.
///
/// Best-effort throughout: any resolution/probe failure keeps `FfOnly` so the
/// legacy non-FF path surfaces the modal — we never auto-merge on uncertainty.
///
/// v0.2.89 — `generated_reconcile_committed` is `true` when
/// `resolve_generated_files_to_upstream` created a synthetic take-upstream
/// commit BEFORE this call. In that compound case (A0 also committed) we must
/// NOT short-circuit to the rebase arm: rebase replays the fork's ORIGINAL
/// generated-file commit BEFORE the reconcile commit, so it conflicts against
/// upstream regardless (the reconcile can't help the rebase). The merge arm
/// works because `merge-tree` operates on END TREES — after the reconcile,
/// ours == theirs for every generated path (identical blobs ⇒ trivially clean),
/// so the probe returns `Some(oid)` → RealMerge folds everything in one merge
/// commit. A genuine SOURCE-file divergence still routes FfOnly → modal in
/// every configuration.
pub(crate) async fn resolve_divergence_pull_plan(
    repo: &Path,
    branch: &str,
    pre_merge_committed: bool,
    generated_reconcile_committed: bool,
) -> PullPlan {
    if pre_merge_committed && !generated_reconcile_committed {
        // pre-merge already advanced HEAD AND no take-upstream reconcile commit
        // exists; the rebase path below owns the advanced HEAD. When the
        // reconcile DID commit, fall through to the merge-tree probe instead —
        // rebase would replay the fork's original generated commit before the
        // reconcile and conflict, whereas the end-tree merge-tree probe sees
        // identical generated blobs on both sides and folds cleanly (§5).
        return PullPlan::RebaseAutostash;
    }
    match compute_theirs_sha(repo, branch).await {
        Ok(Some(theirs)) => {
            let base = compute_base_sha(repo, branch).await.ok().flatten();
            // Precise pop-conflict-risk check (v0.2.58). Empty set = safe to
            // --autostash auto-merge. On any error, treat as risky (non-empty)
            // → keep --ff-only.
            let pop_conflict_risk = match base.as_deref() {
                Some(base_sha) => {
                    match tracked_modified_overlapping_upstream(repo, base_sha, &theirs).await {
                        Ok(risk) => risk,
                        Err(e) => {
                            tracing::warn!(
                                "[vct] resolve_divergence_pull_plan: pop-conflict-risk check \
                                 failed ({}) — keeping --ff-only.",
                                e
                            );
                            vec!["<risk-check-failed>".to_string()]
                        }
                    }
                }
                None => {
                    // No merge-base resolvable → can't compute the
                    // upstream-changed set; be conservative.
                    vec!["<no-merge-base>".to_string()]
                }
            };
            // Compute the merged-tree OID ONCE up front (stateless merge-tree,
            // writes NOTHING to the working tree/index). It gates BOTH arms:
            //   * Some(oid) = the committed divergence merges cleanly — required
            //     for ANY auto-merge, and (v0.2.79 §A) it is also the THEIRS
            //     source the pop-probe reads per-file blobs from.
            //   * None      = conflict / merge-couldn't-start → FfOnly always.
            //   * Err       = subprocess spawn failure → conservative FfOnly.
            let merged_tree_oid = match committed_divergence_merged_tree_oid(repo, &theirs).await {
                Ok(oid) => oid,
                Err(e) => {
                    tracing::warn!(
                        "[vct] resolve_divergence_pull_plan: merge-tree probe failed ({}) — \
                         keeping --ff-only; modal will surface on non-FF.",
                        e
                    );
                    None
                }
            };
            let merged_tree_oid = match merged_tree_oid {
                Some(oid) => oid,
                // Committed divergence itself conflicts (or the probe couldn't
                // run) → never auto-merge; keep the modal.
                None => return PullPlan::FfOnly,
            };

            if !pop_conflict_risk.is_empty() {
                // v0.2.79 §A — a NON-EMPTY pop-conflict-risk set does NOT by
                // itself mean the `--autostash` POP would conflict. The merge
                // itself is already proven clean (merged_tree_oid is Some);
                // now PROBE whether the POP (a 3-way per risk file) would
                // conflict. If every risk file pops clean → RealMerge (no
                // modal, the user's report); any conflict → FfOnly.
                //
                // DATA-SAFETY (A.3): the probe is line-based (git merge-file),
                // the real pop is tree-aware (merge-ort), so a rare false-CLEAN
                // is possible. That is NOT silent data loss — the post-pull
                // autostash-pop BACKSTOP (installer.rs + self_update.rs) detects
                // any UU/dangling-stash AFTER the RealMerge exits 0 and routes to
                // the modal without proceeding on a broken tree. The probe only
                // avoids the modal on the common clean case. Do NOT weaken that
                // backstop.
                if pop_probe_all_clean(repo, "HEAD", &merged_tree_oid, &pop_conflict_risk).await {
                    tracing::info!(
                        "[vct] resolve_divergence_pull_plan: {} tracked file(s) locally-modified \
                         AND upstream-changed, but the autostash POP pop-probes CLEAN for every \
                         one (dist binaries excluded) — routing through a real merge (no modal). \
                         The post-pull backstop remains the safety net for any tree-aware \
                         false-CLEAN.",
                        pop_conflict_risk.len()
                    );
                    PullPlan::RealMerge
                } else {
                    tracing::warn!(
                        "[vct] resolve_divergence_pull_plan: {} tracked file(s) locally-modified \
                         AND upstream-changed, and the autostash POP would CONFLICT for at least \
                         one — keeping --ff-only; modal surfaces if non-FF.",
                        pop_conflict_risk.len()
                    );
                    PullPlan::FfOnly
                }
            } else {
                // Tree carries no pop-conflict risk AND the merge is clean
                // (merged_tree_oid is Some) — the common committed-KG-divergence
                // case. Route through a real merge (no modal).
                tracing::info!(
                    "[vct] resolve_divergence_pull_plan: committed local divergence merges cleanly \
                     with upstream AND no pop-conflict risk — routing through a real merge \
                     (no modal)."
                );
                PullPlan::RealMerge
            }
        }
        // Upstream tip not resolvable (no fetch yet / detached) — let the bare
        // pull surface the real error.
        Ok(None) => PullPlan::FfOnly,
        Err(e) => {
            tracing::warn!(
                "[vct] resolve_divergence_pull_plan: could not resolve upstream tip for merge \
                 probe ({}) — keeping --ff-only.",
                e
            );
            PullPlan::FfOnly
        }
    }
}

// ---------------------------------------------------------------------------
// v0.2.89 — generated/release-controlled reconcile (take-upstream)
// ---------------------------------------------------------------------------
//
// The take-upstream SIBLING of the A0 user-editable pre-merge. Where A0
// PRESERVES local content for hand-authored files, this class DISCARDS local
// divergence for GENERATED / RELEASE-CONTROLLED artifacts (the four-entry
// `GENERATED_RELEASE_CONTROLLED_PATTERNS` allowlist), resolving them to
// upstream's blob so a fork whose committed history diverged on
// package.json / package-lock.json / Cargo.lock / dist binaries updates with
// no modal and no user action. Classify (pure, no mutation — F2 discipline) is
// split from act (per-file soft-fail — F1 discipline) so the decision is
// unit-testable independent of the I/O.

/// Pure classification of allowlisted generated-file divergence. NEVER mutates.
/// Conservative: any git error / unresolvable ref / sentinel entry (`<...>`) ⇒
/// empty sets (the caller then does nothing and the existing modal flow
/// surfaces — never worse than today).
///
/// v0.2.89: the classify/act/emit family is WIRED into the update's git
/// operations — since v0.2.100 `resolve_generated_files_to_upstream` runs
/// inside `update_pipeline::reconcile_and_pull` and `update_pipeline::merge_upstream`,
/// with `emit_generated_reconcile_deferrals` called AFTER the pull succeeds
/// (MINOR-1). No `allow(dead_code)`
/// is needed — these are reachable from non-test code.
pub(crate) struct GeneratedDivergence {
    /// `HEAD:path` differs from `base:path` (the fork COMMITTED changes) AND
    /// upstream changed the path in `base..theirs`. Scoped to
    /// `--diff-filter=M` (modified-both-sides) — upstream deletions/renames are
    /// v1-excluded (they fall through to today's flow; see §4.4).
    pub committed: Vec<String>,
    /// Tracked-modified in the working tree/index (staged or unstaged, never
    /// untracked) AND upstream-changed — i.e. (pop-conflict-risk set ∩
    /// allowlist). A path may appear in BOTH vecs (committed + additional
    /// uncommitted mod on the same path).
    pub worktree: Vec<String>,
}

/// v0.2.89 — list allowlisted paths git modified between two revs (`-z` for
/// LITERAL NUL-separated paths — the `core.quotePath` octal-escaping bug is
/// documented at `tracked_modified_overlapping_upstream`). `--diff-filter=M` scopes v1 to
/// modified-both-sides. Never raises; on any git error returns an empty set
/// (conservative — the caller then treats nothing as committed-divergent and
/// the existing flow surfaces).
async fn diff_modified_allowlisted(
    install_path: &Path,
    from: &str,
    to: &str,
    globset: &GlobSet,
) -> std::collections::HashSet<String> {
    // Pathspec-scope the diff to the allowlist entries so git only walks the
    // relevant subtree. The membership test below is still applied (globs like
    // `launcher/dist/**` are passed as pathspecs directly, which git treats as
    // a leading-dir match; the `is_generated_release_controlled` filter is the
    // authoritative gate).
    let mut args: Vec<String> = vec![
        "diff".to_string(),
        "--name-only".to_string(),
        "--diff-filter=M".to_string(),
        "-z".to_string(),
        from.to_string(),
        to.to_string(),
        "--".to_string(),
    ];
    for pattern in GENERATED_RELEASE_CONTROLLED_PATTERNS {
        args.push(pattern.to_string());
    }
    let out = tokio::process::Command::new("git")
        .silent()
        .args(&args)
        .current_dir(install_path)
        .output()
        .await;
    let out = match out {
        Ok(o) if o.status.success() => o,
        // Spawn failure or non-zero (e.g. an unresolvable ref) → conservative
        // empty set.
        _ => return std::collections::HashSet::new(),
    };
    String::from_utf8_lossy(&out.stdout)
        .split('\0')
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .filter(|s| is_generated_release_controlled(s, globset))
        .collect()
}

/// v0.2.89 — pure classification (§4.1). Splits allowlisted generated-file
/// divergence into the COMMITTED set (fork committed a change upstream also
/// changed this cycle — the incident class, needs a synthetic commit to
/// un-diverge) and the WORKTREE set (tracked-modified ∩ upstream-changed ∩
/// allowlist — restorable with a plain checkout). Reuses
/// `tracked_modified_overlapping_upstream` verbatim for the worktree side.
pub(crate) async fn classify_generated_divergence(
    install_path: &Path,
    base: &str,
    theirs: &str,
) -> GeneratedDivergence {
    let globset = match build_generated_release_controlled_globset() {
        Ok(gs) => gs,
        // A malformed hand-curated pattern is a programming error; be
        // conservative and classify nothing rather than panic in the field.
        Err(e) => {
            tracing::warn!(
                "[vct] classify_generated_divergence: globset build failed ({}) — \
                 classifying nothing (conservative).",
                e
            );
            return GeneratedDivergence {
                committed: Vec::new(),
                worktree: Vec::new(),
            };
        }
    };

    // WORKTREE set: reuse the exact pop-conflict-risk probe, then filter to the
    // allowlist. Sentinel entries (`<status-read-failed>` etc.) ⇒ empty sets
    // (conservative no-op, matching how F1 treats them).
    let worktree = match tracked_modified_overlapping_upstream(install_path, base, theirs).await {
        Ok(set) => {
            if set.iter().any(|p| p.starts_with('<')) {
                // The probe signalled a read failure via a sentinel — bail the
                // WHOLE classification to empty (conservative: never act on a
                // half-read tree).
                Vec::new()
            } else {
                set.into_iter()
                    .filter(|p| is_generated_release_controlled(p, &globset))
                    .collect()
            }
        }
        Err(_) => Vec::new(),
    };

    // COMMITTED set: allowlisted paths modified in BOTH base..HEAD (fork
    // committed) AND base..theirs (upstream changed) this cycle. A
    // fork-committed change to an allowlisted path upstream did NOT touch this
    // cycle is deliberately LEFT ALONE (it cannot conflict this update; if
    // upstream touches it later, we reconcile then — minimal blast radius now).
    let fork_committed = diff_modified_allowlisted(install_path, base, "HEAD", &globset).await;
    let upstream_changed = diff_modified_allowlisted(install_path, base, theirs, &globset).await;
    let committed: Vec<String> = fork_committed
        .intersection(&upstream_changed)
        .cloned()
        .collect();

    GeneratedDivergence {
        committed,
        worktree,
    }
}

/// v0.2.89 — outcome of `resolve_generated_files_to_upstream` (§4.2).
pub(crate) struct GeneratedReconcileOutcome {
    /// Committed-divergent paths whose content was set to theirs' blob and
    /// folded into the synthetic reconcile commit.
    pub took_upstream: Vec<String>,
    /// Worktree-divergent paths restored to HEAD (local regeneration dropped).
    pub restored_worktree: Vec<String>,
    /// True when a synthetic take-upstream commit was created. Threaded into
    /// `resolve_divergence_pull_plan` (§5).
    pub reconcile_committed: bool,
    /// MINOR-1: the resolved upstream tip (`theirs`) at reconcile time. The
    /// emitter needs it for the short-sha in the audit deferral, but the
    /// deferral is now emitted by the CALL-SITE (post-pull-decision) rather
    /// than inside this fn — because emitting injects the reminder block into
    /// the tracked CLAUDE.md, which if done pre-decision would dirty CLAUDE.md
    /// between the reconcile and the pull-plan resolution and could
    /// self-inflict the divergence modal. Empty string when nothing was
    /// reconciled (the emitter no-ops on an empty outcome anyway).
    pub theirs_sha: String,
}

impl GeneratedReconcileOutcome {
    /// The empty (no-op) outcome — returned on any early conservative bail.
    fn none() -> Self {
        GeneratedReconcileOutcome {
            took_upstream: Vec::new(),
            restored_worktree: Vec::new(),
            reconcile_committed: false,
            theirs_sha: String::new(),
        }
    }
}

/// v0.2.89 MINOR-3 — the commit-failure REVERT seam: after the synthetic
/// reconcile commit fails, restore each taken path's working-tree + index back
/// to HEAD's (= the fork's still-committed) content via `git checkout HEAD --
/// <path>`. Extracted so the leave-alone leg of the destructive commit gate is
/// unit-testable directly (a clean cross-OS commit-failure injection into the
/// full `resolve_generated_files_to_upstream` flow is fragile; the revert logic
/// itself is the load-bearing part). Best-effort per path (a failing revert
/// cannot make things worse — the commit already failed, so nothing new was
/// recorded). Returns the paths whose revert command exited 0.
async fn revert_taken_checkouts_to_head(install_path: &Path, taken: &[String]) -> Vec<String> {
    let mut reverted = Vec::new();
    for path in taken {
        let status = tokio::process::Command::new("git")
            .silent()
            .args(["checkout", "HEAD", "--", path])
            .current_dir(install_path)
            .status()
            .await;
        match status {
            Ok(s) if s.success() => reverted.push(path.clone()),
            Ok(s) => tracing::warn!(
                "[vct] revert_taken_checkouts_to_head: git checkout HEAD -- {} exited {:?} \
                 (best-effort revert; the failed commit recorded nothing)",
                path,
                s.code()
            ),
            Err(e) => tracing::warn!(
                "[vct] revert_taken_checkouts_to_head: git checkout HEAD -- {} spawn failed ({}) \
                 (best-effort revert)",
                path,
                e
            ),
        }
    }
    reverted
}

/// v0.2.89 — F1-sibling entry point (§4.2): resolves theirs/base itself,
/// classifies, and ACTS (take-upstream for the committed set via a synthetic
/// commit; restore-HEAD for the worktree-only set). Best-effort throughout; a
/// per-file failure leaves that file divergent (→ it stays in the modal-forcing
/// sets — never worse than today).
///
/// GUARDS: acts ONLY on classify's output (allowlist-filtered by construction —
/// this fn never re-derives paths); skips `<`-prefixed sentinels; every path is
/// used as a git pathspec relative to `install_path` (no absolute-path
/// assembly, no deletion, no writes outside git's own worktree updates).
pub(crate) async fn resolve_generated_files_to_upstream(
    install_path: &Path,
    branch: &str,
) -> GeneratedReconcileOutcome {
    // (0) MINOR-4 — refuse to run over an IN-PROGRESS merge/rebase. If
    //     `.git/MERGE_HEAD` (or a rebase-{merge,apply} dir) exists and the only
    //     unmerged path happens to be an allowlisted generated file, our
    //     `checkout <theirs>` + bare synthetic commit would silently CONCLUDE
    //     the pending merge as a mislabelled reconcile commit. A leftover
    //     in-progress operation must be finished/aborted by the EXISTING flow,
    //     never quietly wrapped up here. Conservative no-op → the existing
    //     conflict/resume machinery surfaces (never worse than today). Same
    //     probe shape the installer's abort/resume paths use (see
    //     `abort_orchestrator_merge_or_rebase` + the resume state check).
    if install_path.join(".git").join("MERGE_HEAD").exists()
        || install_path.join(".git").join("rebase-merge").exists()
        || install_path.join(".git").join("rebase-apply").exists()
    {
        tracing::error!(
            "[vct] resolve_generated_files_to_upstream: an in-progress merge/rebase is present \
             (.git/MERGE_HEAD or .git/rebase-*) — refusing to reconcile (the existing conflict/\
             resume flow must conclude it, not this reconcile). No-op."
        );
        return GeneratedReconcileOutcome::none();
    }

    // (1) resolve theirs/base; None/Err ⇒ conservative no-op.
    let theirs = match compute_theirs_sha(install_path, branch).await {
        Ok(Some(t)) => t,
        Ok(None) | Err(_) => return GeneratedReconcileOutcome::none(),
    };
    let base = match compute_base_sha(install_path, branch).await {
        Ok(Some(b)) => b,
        Ok(None) | Err(_) => return GeneratedReconcileOutcome::none(),
    };

    // (2) classify (pure).
    let divergence = classify_generated_divergence(install_path, &base, &theirs).await;

    let mut outcome = GeneratedReconcileOutcome::none();

    // (3) COMMITTED set (incident class): `git checkout <theirs> -- <path>`
    //     updates BOTH index and working tree to upstream's blob (this also
    //     cleans any additional uncommitted mod on the same path, so the
    //     both-committed-and-dirty case needs no extra step). Per-file
    //     soft-fail: log + drop from `took_upstream`.
    let mut committed_taken: Vec<String> = Vec::new();
    for path in &divergence.committed {
        if path.starts_with('<') {
            continue; // sentinel — never act.
        }
        // NIT-4 (audit noise): a path where the fork and upstream both COMMITTED
        // a change (both-modified → classified) can nonetheless have CONVERGED
        // to the same content (HEAD:path byte-identical to theirs:path). Taking
        // upstream for it is a genuine no-op — it contributes nothing to the
        // synthetic commit and would only add noise to took_upstream. Skip it.
        let head_blob = read_blob_at_rev(install_path, "HEAD", path)
            .await
            .ok()
            .flatten();
        let theirs_blob = read_blob_at_rev(install_path, &theirs, path)
            .await
            .ok()
            .flatten();
        if let (Some(h), Some(t)) = (&head_blob, &theirs_blob) {
            if h == t {
                tracing::warn!(
                    "[vct] resolve_generated_files_to_upstream: {} already byte-identical to \
                     upstream at HEAD — nothing to take (skipping, not audit-noise)",
                    path
                );
                continue;
            }
        }
        let out = tokio::process::Command::new("git")
            .silent()
            .args(["checkout", &theirs, "--", path])
            .current_dir(install_path)
            .output()
            .await;
        match out {
            Ok(o) if o.status.success() => {
                tracing::info!(
                    "[vct] resolve_generated_files_to_upstream: took upstream for {} \
                     (git checkout {} -- {})",
                    path,
                    short_sha(&theirs),
                    path
                );
                committed_taken.push(path.clone());
            }
            Ok(o) => tracing::warn!(
                "[vct] resolve_generated_files_to_upstream: git checkout {} -- {} failed \
                 ({}); leaving it divergent (stays modal-forcing)",
                theirs,
                path,
                String::from_utf8_lossy(&o.stderr).trim()
            ),
            Err(e) => tracing::warn!(
                "[vct] resolve_generated_files_to_upstream: git checkout {} -- {} spawn \
                 failed ({}); leaving it divergent (stays modal-forcing)",
                theirs,
                path,
                e
            ),
        }
    }

    // (4) If ≥1 committed path was taken: synthetic commit, byte-for-byte the
    //     A0 identity invocation (installer.rs run_pre_merge_user_editable) —
    //     BUT scoped to EXPLICIT PATHSPECS (`commit ... -- <the taken paths>`).
    //     A pathspec-less commit would fold in ANY other staged change (e.g. a
    //     user-staged `vco_lib/foo.py`), silently committing a NON-allowlisted
    //     file under the mechanical identity + mislabelling it as a
    //     reconcile. Pinning the pathspec also makes a NO-OP commit (nothing
    //     staged for these exact paths) FAIL — the conservative arm below then
    //     keeps `reconcile_committed=false`, so a second attempt (reconcile
    //     commit already exists, nothing new to take) never falsely reports a
    //     take-upstream that didn't happen. On commit failure: best-effort
    //     revert (`git checkout HEAD -- <paths>` restores the fork's committed
    //     content — a correct revert since HEAD still holds it), leave
    //     reconcile_committed=false (→ modal flow surfaces). Mirrors A0's
    //     failure-revert posture.
    if !committed_taken.is_empty() {
        let ts = chrono::Utc::now().format("%Y-%m-%dT%H:%M:%SZ");
        let msg = format!(
            "vco: reconcile generated/release-controlled files to upstream \
             (take-upstream) ({})",
            ts
        );
        let mut commit_args: Vec<String> = vec![
            "-c".to_string(),
            "user.name=VCO Orchestrator".to_string(),
            "-c".to_string(),
            "user.email=orchestrator@vibecoded.tools".to_string(),
            "commit".to_string(),
            "--no-verify".to_string(),
            "-m".to_string(),
            msg,
            // EXPLICIT pathspecs: commit ONLY the take-upstream paths, never
            // whatever else happens to be staged in the user's index.
            "--".to_string(),
        ];
        for path in &committed_taken {
            commit_args.push(path.clone());
        }
        let commit_result = tokio::process::Command::new("git")
            .silent()
            .args(&commit_args)
            .current_dir(install_path)
            .output()
            .await;
        match commit_result {
            Ok(o) if o.status.success() => {
                outcome.took_upstream = committed_taken;
                outcome.reconcile_committed = true;
            }
            Ok(o) => {
                // NIT-4 (audit noise): a pathspec commit that finds NOTHING
                // staged for the given paths ("nothing to commit" / "no changes
                // added") is an EXPECTED no-op on an already-reconciled retry —
                // not an error. Log it quietly; log any OTHER failure loudly.
                let combined = format!(
                    "{}\n{}",
                    String::from_utf8_lossy(&o.stdout),
                    String::from_utf8_lossy(&o.stderr)
                );
                let nothing_to_commit = combined.contains("nothing to commit")
                    || combined.contains("no changes added to commit")
                    || combined.contains("nothing added to commit");
                if nothing_to_commit {
                    tracing::warn!(
                        "[vct] resolve_generated_files_to_upstream: reconcile commit was a no-op \
                         (nothing staged for the taken paths — already reconciled); reverting the \
                         checkouts to HEAD (expected, not an error)"
                    );
                } else {
                    tracing::error!(
                        "[vct] resolve_generated_files_to_upstream: reconcile commit failed \
                         (exit {:?}): {} — reverting the take-upstream checkouts to HEAD",
                        o.status.code(),
                        String::from_utf8_lossy(&o.stderr).trim()
                    );
                }
                // MINOR-3: the leave-alone leg of the destructive gate — the
                // synthetic commit failed (or no-op'd), so restore the fork's
                // committed content (HEAD still holds it) and DO NOT claim a
                // take-upstream.
                revert_taken_checkouts_to_head(install_path, &committed_taken).await;
                // reconcile_committed stays false; took_upstream stays empty.
            }
            Err(e) => {
                tracing::error!(
                    "[vct] resolve_generated_files_to_upstream: reconcile commit spawn failed \
                     ({}) — reverting the take-upstream checkouts to HEAD",
                    e
                );
                revert_taken_checkouts_to_head(install_path, &committed_taken).await;
            }
        }
    }

    // (5) WORKTREE-only set (paths NOT already handled by step 3): `git checkout
    //     HEAD -- <path>` restores HEAD's blob (covers staged+unstaged in one
    //     command). DELIBERATELY HEAD, not theirs: (a) it removes the path from
    //     the pop-conflict-risk set; (b) the subsequent pull brings upstream's
    //     version anyway (local now equals base ⇒ 3-way takes theirs); (c) it
    //     creates NO commit, so when the fork has no committed divergence at all
    //     the pull remains a plain fast-forward. This is F1's mechanism with the
    //     byte-identity gate replaced by allowlist membership.
    let already_handled: std::collections::HashSet<&String> =
        outcome.took_upstream.iter().collect();
    let mut restored: Vec<String> = Vec::new();
    for path in &divergence.worktree {
        if path.starts_with('<') {
            continue; // sentinel — never act.
        }
        if already_handled.contains(path) {
            continue; // the take-upstream checkout already cleaned this path.
        }
        // v0.2.89 MINOR-2: before the destructive `git checkout HEAD -- <path>`
        // (which UNRECOVERABLY drops the uncommitted working-tree content),
        // sidecar the pre-restore bytes to `.claude/context/<basename>.
        // pre-reconcile-<short-theirs>`. Most worktree-divergent generated files
        // are derived regenerations (a lockfile from `npm install`, a rebuilt
        // dist binary) with nothing to preserve — but a fork COULD have an
        // uncommitted HAND edit to `package.json`. Best-effort (mirrors A0's
        // sidecar posture); a copy failure logs + proceeds (never blocks the
        // reconcile).
        let abs = install_path.join(path);
        match std::fs::read(&abs) {
            Ok(bytes) => {
                let sidecar = pre_reconcile_sidecar_path(install_path, path, &theirs);
                if let Err(e) = atomic_write(&sidecar, &bytes) {
                    tracing::warn!(
                        "[vct] resolve_generated_files_to_upstream: pre-restore sidecar write \
                         failed for {} ({}): {} — proceeding with the restore (best-effort)",
                        path,
                        sidecar.display(),
                        e
                    );
                } else {
                    tracing::info!(
                        "[vct] resolve_generated_files_to_upstream: saved pre-restore content of \
                         {} to {} before dropping the local regeneration",
                        path,
                        sidecar.display()
                    );
                }
            }
            Err(e) => tracing::warn!(
                "[vct] resolve_generated_files_to_upstream: could not read {} to sidecar before \
                 restore ({}) — proceeding (best-effort)",
                path,
                e
            ),
        }
        let out = tokio::process::Command::new("git")
            .silent()
            .args(["checkout", "HEAD", "--", path])
            .current_dir(install_path)
            .output()
            .await;
        match out {
            Ok(o) if o.status.success() => {
                tracing::info!(
                    "[vct] resolve_generated_files_to_upstream: restored {} to HEAD \
                     (dropped local regeneration; the pull brings upstream's copy)",
                    path
                );
                restored.push(path.clone());
            }
            Ok(o) => tracing::warn!(
                "[vct] resolve_generated_files_to_upstream: git checkout HEAD -- {} failed \
                 ({}); leaving it in the risk set",
                path,
                String::from_utf8_lossy(&o.stderr).trim()
            ),
            Err(e) => tracing::warn!(
                "[vct] resolve_generated_files_to_upstream: git checkout HEAD -- {} spawn \
                 failed ({}); leaving it in the risk set",
                path,
                e
            ),
        }
    }
    outcome.restored_worktree = restored;
    outcome.theirs_sha = theirs.clone();

    // (6) MINOR-1: the audit-trail deferral is NOT emitted here. Emitting
    //     injects a reminder block into the TRACKED `<root>/CLAUDE.md`
    //     (`vco_lib/deferral_report.py`), which would dirty CLAUDE.md BETWEEN
    //     this reconcile and the subsequent `resolve_divergence_pull_plan` /
    //     pull — on an otherwise-clean fork that self-inflicts the exact
    //     pop-conflict modal this whole feature exists to avoid. The call-site
    //     emits `emit_generated_reconcile_deferrals(install_path, &outcome)`
    //     AFTER the pull decision is resolved (mirroring how
    //     `write_launcher_update_diverged_deferral` is timed post-decision).
    outcome
}

/// v0.2.89 — audit-trail emitter (§6.2). Writes an informational
/// `generated_files_reconciled` deferral naming every reconciled path, its
/// action, the short theirs-sha, and the recovery text (§6.1). Mirrors the
/// best-effort posture + markdown shape of the other deferral emitters so
/// `vco_lib/deferral_report.py` round-trips it. A no-op when nothing was
/// reconciled. I/O failure logs + never blocks the update.
///
/// MINOR-1: called by the CALL-SITE AFTER the pull-plan decision / pull, NOT
/// inside `resolve_generated_files_to_upstream` — emitting injects a reminder
/// block into the tracked CLAUDE.md, and doing so pre-decision would dirty
/// CLAUDE.md and could self-inflict the divergence modal. The upstream tip is
/// read from `outcome.theirs_sha` (captured at reconcile time).
pub(crate) fn emit_generated_reconcile_deferrals(
    install_path: &Path,
    outcome: &GeneratedReconcileOutcome,
) {
    if outcome.took_upstream.is_empty() && outcome.restored_worktree.is_empty() {
        return; // nothing reconciled — no entry.
    }
    let (title, detected, why_deferred, command_to_apply) =
        build_generated_reconcile_deferral_text(outcome, &outcome.theirs_sha);
    let fields = crate::services::deferral::DeferralEntryFields {
        condition_id: "generated_files_reconciled",
        title: &title,
        detected: &detected,
        why_deferred: &why_deferred,
        command_to_apply: &command_to_apply,
        severity: "info",
    };
    if let Err(e) =
        crate::services::deferral::emit_deferral_entry(install_path, install_path, &fields)
    {
        tracing::warn!(
            "[vct] generated_files_reconciled: deferral emit failed: {} — deferral may be \
             missing, continuing",
            e
        );
    }
}

/// v0.2.89 MINOR-2 — true when a reconciled worktree path is a DERIVED artifact
/// (a lockfile or a build output) that a tool regenerates, vs a hand-authorable
/// MANIFEST (`launcher/package.json`). The audit text must not call a discarded
/// `package.json` edit a "derived artifact" — that would be false. Normalises
/// `\`→`/` for the same Windows-separator robustness the matchers use.
fn is_worktree_derived_artifact(rel_path: &str) -> bool {
    let p = rel_path.replace('\\', "/");
    // package.json is the ONE hand-authorable manifest in the allowlist; every
    // other entry (package-lock.json, Cargo.lock, launcher/dist/**) is derived.
    p != "launcher/package.json"
}

/// v0.2.89 — build the four free-form deferral fields (§6.1 recovery text).
/// Kept out of the emitter so the shape test can call it without spawning
/// Python. `short_theirs` is the 7-char upstream tip; per-path the entry names
/// the action + the recovery.
pub(crate) fn build_generated_reconcile_deferral_text(
    outcome: &GeneratedReconcileOutcome,
    theirs_sha: &str,
) -> (String, String, String, String) {
    let short_theirs = short_sha(theirs_sha);
    let n = outcome.took_upstream.len() + outcome.restored_worktree.len();
    let title = format!(
        "{} generated/release-controlled file{} reconciled to upstream (take-upstream)",
        n,
        if n == 1 { "" } else { "s" }
    );

    // Per-path bullets, capped to bound growth (same cap discipline as
    // build_deferral_text).
    const CAP: usize = 100;
    let mut bullets: Vec<String> = Vec::new();
    let mut shown = 0usize;
    for path in &outcome.took_upstream {
        if shown >= CAP {
            break;
        }
        bullets.push(format!(
            "  - `{}` — took-upstream @ {} (fork's committed blob replaced with upstream's; \
             folded into a synthetic reconcile commit)",
            path, short_theirs
        ));
        shown += 1;
    }
    // MINOR-2: a pre-restore sidecar preserves the dropped bytes under
    // `.claude/context/<basename>.pre-reconcile-<short-theirs>` — name it so the
    // recovery is discoverable. And be HONEST per-entry: `launcher/package.json`
    // is a hand-authorable manifest, NOT a "derived artifact"; only the
    // lockfiles / dist binaries are genuinely derived. Mislabelling a discarded
    // package.json hand edit as "derived" would be false.
    let mut any_worktree_manifest = false;
    for path in &outcome.restored_worktree {
        if shown >= CAP {
            break;
        }
        // Derive the sidecar name from the SAME builder that wrote it (relative
        // form under `.claude/context/`) so the recovery text always points at
        // the real file — re-review MINOR: the builder now flattens the full
        // rel-path (`/`→`__`) to avoid dist-basename collisions, so a
        // `file_name()`-only reconstruction here would name the wrong path.
        let sidecar_rel = {
            let flat = path.replace('\\', "/").replace('/', "__");
            let base = if flat.is_empty() { path.clone() } else { flat };
            format!(".claude/context/{}.pre-reconcile-{}", base, short_theirs)
        };
        let sidecar_name = sidecar_rel;
        if is_worktree_derived_artifact(path) {
            bullets.push(format!(
                "  - `{}` — dropped-local-regeneration (uncommitted regeneration of a DERIVED \
                 artifact discarded; the pull brought upstream's copy; pre-restore bytes saved to \
                 `{}` if you need them)",
                path, sidecar_name
            ));
        } else {
            any_worktree_manifest = true;
            bullets.push(format!(
                "  - `{}` — dropped-local-worktree-edit (uncommitted local change to a \
                 hand-authorable manifest discarded — NOT a derived artifact; the pull brought \
                 upstream's copy; pre-restore bytes saved to `{}` for recovery)",
                path, sidecar_name
            ));
        }
        shown += 1;
    }
    if n > CAP {
        bullets.push(format!("  - ... and {} more", n - CAP));
    }

    let detected = format!(
        "During an orchestrator update, {} generated / release-controlled file(s) had diverged \
         from upstream (committed history and/or an uncommitted local regeneration). These files \
         (package.json, package-lock.json, Cargo.lock, launcher/dist/**) carry no hand-authored \
         local value on an installed instance — upstream's copy is the CI-tested shipped \
         artifact — so VCO resolved them to upstream automatically (TAKE-UPSTREAM) rather than \
         surfacing the divergence modal:\n{}",
        n,
        bullets.join("\n"),
    );

    let mut why_deferred = String::from(
        "Take-upstream is not data loss here. For the COMMITTED case NOTHING is lost: the \
         reconcile commit's parent still holds the fork's content, and after the merge the \
         fork's original commits remain reachable ancestors — recover with `git log -- <path>` \
         then `git checkout <sha> -- <path>`. For the WORKTREE case the discarded content of a \
         DERIVED artifact (a lockfile from `npm install` / `cargo update`, or a locally rebuilt \
         dist binary) is acceptable precisely because it is derived: `npm install` / `cargo build` \
         / `install.py --update` re-derives it. The pre-restore bytes are ALSO saved best-effort \
         to `.claude/context/<basename>.pre-reconcile-<short-sha>` so even an uncommitted edit is \
         recoverable. This entry names exactly what was overwritten so the change is auditable.",
    );
    if any_worktree_manifest {
        why_deferred.push_str(
            " NOTE: one or more of the dropped worktree files is a hand-authorable MANIFEST \
             (`launcher/package.json`), NOT a derived artifact — its uncommitted local edit was \
             discarded in favour of upstream's copy. If that edit was intentional, recover it \
             from the `.pre-reconcile-<short-sha>` sidecar named above (git cannot recover an \
             uncommitted edit).",
        );
    }

    let mut cmd_lines: Vec<String> = vec![
        "# This reconcile requires NO action — the update proceeded normally.".to_string(),
        "# It self-clears on the next successful `install.py` run (imminent).".to_string(),
        "#".to_string(),
        "# To review what changed (committed take-upstream files):".to_string(),
    ];
    for path in &outcome.took_upstream {
        cmd_lines.push(format!(
            "#   git log --oneline -- {}      # the fork's original commit is still reachable",
            shell_quote(path)
        ));
        cmd_lines.push(format!(
            "#   git checkout <sha> -- {}     # restore a prior version if the local pins mattered",
            shell_quote(path)
        ));
    }
    if !outcome.restored_worktree.is_empty() {
        cmd_lines.push("#".to_string());
        cmd_lines.push(
            "# Dropped local regenerations are re-derived by the tools that produce them:"
                .to_string(),
        );
        cmd_lines
            .push("#   npm install        # regenerates launcher/package-lock.json".to_string());
        cmd_lines
            .push("#   cargo build        # regenerates launcher/src-tauri/Cargo.lock".to_string());
        cmd_lines
            .push("#   python install.py --update   # re-deploys launcher/dist/**".to_string());
    }
    let command_to_apply = cmd_lines.join("\n");

    (title, detected, why_deferred, command_to_apply)
}

// ---------------------------------------------------------------------------
// Launcher-side update divergence deferral (relocated v0.2.71 Sweep-A#3)
// ---------------------------------------------------------------------------
//
// RELOCATED from installer.rs (was installer.rs-private) so the two update
// surfaces of the time shared ONE durable-deferral writer. Since v0.2.100 its
// callers are the one pipeline: `update_pipeline` (non-FF / pull failures) and
// `update_run`'s post-install binary check (phase 11).
//
// Pre-Sweep-A#3 only the installer surface wrote a durable
// `UPDATE_DEFERRED.md` trace on a non-FF / git-pull failure; the self-update
// surface returned ONLY a transient serialized modal error, so a launcher
// self-update that failed left NO record a terminal Claude could find at
// session start (the asymmetry §A6 of the shared-code audit flagged). Both
// surfaces now call this ONE writer. Behaviour for the installer side is
// IDENTICAL byte-for-byte to the prior installer.rs-private copy (the body
// below is relocated verbatim) — only its home changed.

/// v0.2.55 (durable-logging fix): the distinct launcher-side update
/// failure shapes that `write_launcher_update_diverged_deferral` renders.
/// All three are the SAME condition_id (`launcher_update_diverged`) so the
/// deferral self-clears on the next successful `install.py --update` — they
/// differ only in the human/Claude-facing diagnosis text.
pub(crate) enum LauncherUpdateDivergedKind {
    /// `git pull --ff-only` failed because local `main` has diverged from
    /// upstream by committed history (NOT user-editable allowlisted paths —
    /// those are handled non-blocking by the A0 per-path 3-way merge). The
    /// GUI shows a Merge/Rebase/Cancel modal, but if the user cancels or
    /// the modal is dismissed there was — pre-v0.2.55 — NO durable record.
    NonFastForward {
        local_sha: Option<String>,
        remote_sha: Option<String>,
        detail: String,
    },
    /// The update pipeline's post-install binary check
    /// (`update_run::decide_binary_refresh`, `BinaryCheck::Partial`) found
    /// the dist launcher below the source version but NEWER than the running
    /// launcher — the pipeline relaunches into it anyway (v0.2.55 "update in
    /// any case"), and records that the update may be one step behind the
    /// absolute source target.
    PartialBinaryRefresh {
        running: String,
        on_disk: String,
        detail: String,
    },
    /// The update pipeline's post-install binary check
    /// (`update_run::decide_binary_refresh`, `BinaryCheck::NotPublished`)
    /// found NO binary newer than the running launcher on disk — the restart
    /// is (correctly) skipped because re-execing the same old binary helps
    /// nothing. The durable record makes the stuck
    /// state diagnosable at session start.
    BinaryRefreshTimeout {
        running: String,
        on_disk: String,
        detail: String,
    },
    /// v0.2.55 (audit R1): a git-pull failure that is neither a conflict
    /// nor a non-FF divergence (broken local git, detached HEAD, missing
    /// upstream remote, etc.). PRE-v0.2.55 these returned a GUI-only error
    /// string with no durable trace.
    GitPullFailed { detail: String },
}

/// v0.2.55 (durable-logging fix): write a `launcher_update_diverged`
/// entry into `.claude/context/UPDATE_DEFERRED.md` for launcher-side
/// update failures that PRE-v0.2.55 surfaced ONLY as a transient GUI
/// modal / a confusing "still offers update" loop.
///
/// WHY this exists: a 3rd-party user's Claude reads `UPDATE_DEFERRED.md`
/// at session start (per the project CLAUDE.md SESSION START rule). The
/// rebase/merge CONFLICT path already writes a deferral via
/// `write_resume_sentinel_and_deferral`; a plain non-FF divergence and a
/// binary-refresh timeout did NOT — so a stuck update was invisible to
/// the terminal Claude. This closes that asymmetry.
///
/// v0.2.71 Sweep-A#3: relocated from installer.rs to this shared module
/// (was installer.rs-private) so the launcher SELF-update surface of the
/// time could call the SAME writer rather than growing a second copy. Since
/// v0.2.100 the one update pipeline is its only caller family.
///
/// Standalone Rust writer (does NOT depend on install.py firing) — the
/// whole point is that install.py / the binary swap did NOT complete.
/// Markdown shape mirrors `vco_lib/deferral_report.py` (frontmatter +
/// `## <condition_id> (<severity>)` + Title/Detected/Why/To apply/For
/// your Claude assistant/Detected at), so `DeferralReport.read()`
/// round-trips it and treats it as resolved on the next successful
/// install.py run (install.py running IS the resolution). Best-effort:
/// any I/O failure is logged + swallowed — the caller MUST still surface
/// its own error / continue its own flow.
pub(crate) fn write_launcher_update_diverged_deferral(
    install_path: &Path,
    branch: &str,
    kind: LauncherUpdateDivergedKind,
) {
    let target = install_path.join(".claude/context/UPDATE_DEFERRED.md");
    let parent = match target.parent() {
        Some(p) => p,
        None => {
            tracing::warn!(
                "[vct] launcher_update_diverged: target has no parent: {}",
                target.display()
            );
            return;
        }
    };
    if let Err(e) = std::fs::create_dir_all(parent) {
        tracing::warn!(
            "[vct] launcher_update_diverged: mkdir {} failed: {} — skipping",
            parent.display(),
            e
        );
        return;
    }
    // v0.2.83 WP-B6: hold the shared UPDATE_DEFERRED lock across the tmp-write +
    // rename so this standalone read-merge-write serializes with every other writer
    // (Python `deferral_emit` writers, and the other Rust direct writers) on
    // `<install_path>/.claude/context/.update-deferred.lock`. Standalone by
    // design (install.py did NOT complete → Python cannot be assumed), so we
    // take the flock directly in Rust rather than route through Python.
    // Best-effort (real flock on POSIX, no-lock on Windows). Held until return.
    let _deferral_lock = vct_launcher_core::services::deferral_lock::lock_folder(install_path);
    let now = chrono::Utc::now().to_rfc3339();
    let install_root_display = install_path.display();

    // Per-kind diagnosis. `detected` + `why` + `claude` vary; the
    // condition_id, severity, and recovery commands are shared.
    let (title, detected, why, claude_note) = match &kind {
        LauncherUpdateDivergedKind::NonFastForward {
            local_sha,
            remote_sha,
            detail,
        } => {
            let l = local_sha.as_deref().unwrap_or("<unknown>");
            let r = remote_sha.as_deref().unwrap_or("<unknown>");
            (
                "Orchestrator update could not fast-forward (local history diverged)".to_string(),
                format!(
                    "`git pull --ff-only {branch}` failed: local `{branch}` (HEAD `{l}`) has \
                     diverged from upstream (`{r}`) by committed history. This is NOT the \
                     normal case of editing CLAUDE.md / CONTEXT_STATE.md / KG nodes — those \
                     are handled non-blocking (CLAUDE.md by the rendered-file reconcile, the \
                     rest by the per-path 3-way merge). It means real \
                     commits exist on your local `{branch}` that upstream doesn't have (e.g. \
                     a clone whose `origin` was repointed at a private fork, or local commits \
                     on `{branch}` instead of a feature branch). git said: `{d}`",
                    branch = branch,
                    l = l,
                    r = r,
                    d = detail.trim(),
                ),
                "The launcher cannot safely fast-forward over diverged history. It surfaced a \
                 Merge / Rebase / Cancel modal in the GUI; if that was dismissed, the update \
                 did not apply and the launcher still runs the old binary. This entry is the \
                 durable record so the state is recoverable from a terminal."
                    .to_string(),
                format!(
                    "The user's orchestrator update could not fast-forward: local `{branch}` \
                     has committed history upstream doesn't have. The update did NOT apply. \
                     Recommended: surface this at session start. The cleanest fix depends on \
                     WHY they diverged — if local commits belong on a feature branch, move \
                     them there and reset `{branch}` to upstream; if `origin` was repointed at \
                     a private fork, the public upstream is the pull source (the launcher \
                     pulls from its configured upstream remote, not `origin`). DO NOT blindly \
                     `git reset --hard` without confirming the local commits are backed up. \
                     Once `{branch}` can fast-forward, click Update again in the launcher.",
                    branch = branch,
                ),
            )
        }
        LauncherUpdateDivergedKind::PartialBinaryRefresh {
            running,
            on_disk,
            detail,
        } => (
            "Orchestrator updated, but the launcher binary may be one step behind target"
                .to_string(),
            format!(
                "After install.py finished, the update's binary check found the on-disk \
                 launcher binary below the source version, but NEWER than the running one \
                 (running v{running}, on-disk v{on_disk}), so the launcher restarted into it \
                 anyway (v0.2.55 \"update in any case\"). The remaining gap is usually the \
                 binary-refresh commit (`chore(binary): refresh … [skip ci]`) not yet pushed \
                 by the Release workflow. Underlying: `{d}`",
                running = running,
                on_disk = on_disk,
                d = detail.trim(),
            ),
            "Non-fatal: the launcher is now newer than before. The update may be a single \
             version behind the absolute target until the Release workflow's binary-refresh \
             commit lands; the next update closes the gap."
                .to_string(),
            format!(
                "The user's orchestrator update advanced the launcher (running was v{running}, \
                 on-disk now v{on_disk}) but may be one version behind the absolute target. \
                 This is expected briefly while the Release workflow finishes committing the \
                 refreshed dist binaries. Recommended: mention it's benign and self-resolving; \
                 if it persists across multiple update attempts over >15 min, the binary-refresh \
                 commit may have failed — check the repo's latest commit for a \
                 `chore(binary): refresh` and the Release workflow run.",
                running = running,
                on_disk = on_disk,
            ),
        ),
        LauncherUpdateDivergedKind::BinaryRefreshTimeout {
            running,
            on_disk,
            detail,
        } => {
            let od = if on_disk.is_empty() {
                "<unknown>"
            } else {
                on_disk
            };
            (
                "Orchestrator update did not deliver a new launcher binary".to_string(),
                format!(
                    "After install.py finished, the update's binary check found NO binary \
                     newer than the running launcher (v{running}) on disk (on-disk v{od}). \
                     Restarting was skipped because re-execing the same old binary would not \
                     help. This usually means the pulled source does not yet carry the \
                     binary-refresh commit (the Release workflow has not pushed the refreshed \
                     binaries yet). Underlying: `{d}`",
                    running = running,
                    od = od,
                    d = detail.trim(),
                ),
                "The launcher is still on the OLD binary. If a divergence blocked the pull, \
                 resolve it (see the non-FF guidance). If the binary-refresh commit simply \
                 hasn't shipped yet, waiting a few minutes and clicking Update again resolves \
                 it."
                .to_string(),
                format!(
                    "The user's orchestrator update failed to deliver a new launcher binary — \
                     it's still on v{running}. Recommended: surface at session start. Check (1) \
                     whether `git -C {root} status` shows a diverged/non-FF `{branch}` (then \
                     follow the non-FF recovery), and (2) whether the latest upstream commit \
                     includes a `chore(binary): refresh` (if not, the Release workflow may \
                     still be building — wait + retry). Re-run the update via the launcher GUI \
                     or `python install.py --update` once the pull can advance.",
                    running = running,
                    root = install_root_display,
                    branch = branch,
                ),
            )
        }
        LauncherUpdateDivergedKind::GitPullFailed { detail } => (
            "Orchestrator update could not pull from upstream".to_string(),
            format!(
                "`git pull` for the orchestrator update failed for a reason that is \
                 neither a merge conflict nor a fast-forward divergence (e.g. a broken \
                 local git repo, a detached HEAD, or a missing/misconfigured upstream \
                 remote). git said: `{d}`",
                d = detail.trim(),
            ),
            "The update did not apply — the launcher is unchanged. The git state needs \
             attention before the update can proceed."
                .to_string(),
            // v0.2.92 WP-13 — CORRECTED. This hint used to lead with
            // "detached HEAD (check out `{branch}`)". A detached HEAD does
            // NOT make `git pull --ff-only <remote> <branch>` fail — verified
            // empirically in a throwaway repo: the pull fast-forwards and
            // HEAD stays detached. The hint was inherited from the (also
            // wrong) comment at the emitting call site in installer.rs, and
            // it pointed a real user at a state that was not the cause of
            // their failure. Recovery text is shipped code and is reviewed
            // like code.
            format!(
                "The user's orchestrator update could not `git pull` from upstream (not a \
                 conflict, not a non-FF). Recommended: surface at session start, then \
                 inspect the repo state: `git -C {root} status`, `git -C {root} remote -v`. \
                 Common causes: a missing or misconfigured `vco_upstream` remote, an \
                 interrupted prior git op (look for `.git/MERGE_HEAD` / `.git/rebase-*`), no \
                 network / an auth failure reaching the remote, or an unreadable object \
                 store. Git's own message in **Detected** above names the actual cause — \
                 read it first. (A detached HEAD is NOT a cause: `git pull --ff-only` \
                 fast-forwards one fine. If `git -C {root} branch --show-current` prints \
                 nothing the clone IS detached, which is worth fixing on its own — the \
                 launcher's Preferences → Launcher updates page has a one-click reattach — \
                 but it is not why this pull failed.) Fix the git state, then click Update \
                 again or run `python install.py --update`.",
                root = install_root_display,
            ),
        ),
    };

    let content = format!(
        "---\n\
title: VCO Update Deferred\n\
generated_at: {now}\n\
condition_ids: [launcher_update_diverged]\n\
severity_max: warning\n\
---\n\
\n\
# VCO Update Deferred\n\
\n\
The last orchestrator update (run from the launcher GUI) hit a condition it could not \
auto-resolve safely. The section below names the condition and how to recover.\n\
\n\
## launcher_update_diverged (warning)\n\
\n\
**Title**: {title}\n\
\n\
**Detected**: {detected}\n\
\n\
**Why deferred**: {why}\n\
\n\
**To apply**:\n\
```bash\n\
# Option A (recommended): open the launcher GUI and click Update again\n\
# (top-right MenuBar). If the launcher shows a Merge/Rebase/Cancel modal,\n\
# choose Rebase to replay upstream cleanly (your local edits are kept).\n\
#\n\
# Option B (terminal): from the orchestrator install root, inspect + pull:\n\
cd {install_root_display}\n\
git status            # is `{branch}` diverged / non-fast-forward?\n\
git log --oneline -5  # do you have local commits upstream lacks?\n\
# Then either resolve the divergence (move local commits to a branch, or\n\
# pull --rebase from the configured upstream), or wait for the Release\n\
# workflow's `chore(binary): refresh` commit, then:\n\
python install.py --update\n\
# After install.py finishes, fully quit the launcher (tray -> Quit) and\n\
# relaunch so the freshly-staged binary loads.\n\
```\n\
\n\
**For your Claude assistant** (read this before continuing the user's task):\n\
{claude_note}\n\
\n\
**Detected at**: {now}\n\
\n\
---\n",
        now = now,
        title = title,
        detected = detected,
        why = why,
        claude_note = claude_note,
        install_root_display = install_root_display,
        branch = branch,
    );

    write_update_deferred_atomically(parent, &target, "launcher_update_diverged", &content);
}

/// Atomic tmp-write + rename of `UPDATE_DEFERRED.md`. Extracted in v0.2.92
/// (WP-13) so a SECOND standalone Rust emitter
/// ([`write_launcher_update_post_pull_unverified_deferral`]) reuses the write
/// mechanics rather than growing a copy of them. The THIRD standalone emitter,
/// `installer::write_update_resume_deferral`, joined in v0.2.100.
///
/// v0.2.100 (WP-15, owner rule F-W2-08(c)): the ledger is MERGED into, never
/// clobbered. `content` is the emitter's single-entry document; when the file
/// already holds entries, only its `## <condition_id> (` section is taken and
/// appended to the existing text after removing any older section for the same
/// condition ([`merge_deferral_section`]). Every caller already holds the
/// shared deferral lock, so the read and the rename cannot straddle another
/// writer.
///
/// Best-effort throughout: `condition_id` is used only to keep the log lines
/// attributable to the emitter that failed. Callers must not depend on the
/// write having happened.
pub(crate) fn write_update_deferred_atomically(
    parent: &Path,
    target: &Path,
    condition_id: &str,
    content: &str,
) {
    let existing = std::fs::read_to_string(target).ok();
    let merged = merge_deferral_section(existing.as_deref(), condition_id, content);
    let tmp = parent.join(format!("UPDATE_DEFERRED.md.tmp.{}", std::process::id()));
    if let Err(e) = std::fs::write(&tmp, merged.as_bytes()) {
        tracing::error!(
            "[vct] {}: write {} failed: {}",
            condition_id,
            tmp.display(),
            e
        );
        let _ = std::fs::remove_file(&tmp);
        return;
    }
    if let Err(e) = std::fs::rename(&tmp, target) {
        tracing::error!(
            "[vct] {}: rename {} → {} failed: {}",
            condition_id,
            tmp.display(),
            target.display(),
            e
        );
        let _ = std::fs::remove_file(&tmp);
    }
}

/// Merge one emitter's single-entry document into an existing ledger text.
///
/// Pure (unit-tested). No existing text, or an existing text with no entry
/// section (e.g. a pre-v0.2.100 zero-entry stub) → the emitter's document as
/// is. Otherwise: the existing text minus any section for `condition_id`
/// (`restart::strip_section`, the one section-stripper), plus the emitter's
/// section. Every other entry survives byte-for-byte.
pub(crate) fn merge_deferral_section(
    existing: Option<&str>,
    condition_id: &str,
    fresh_doc: &str,
) -> String {
    let header = format!("## {} (", condition_id);
    let (Some(existing), Some(idx)) = (existing, fresh_doc.find(&header)) else {
        return fresh_doc.to_string();
    };
    let has_entry = existing
        .lines()
        .any(|l| l.starts_with("## ") && !l.starts_with("## VCO Update"));
    if !has_entry {
        return fresh_doc.to_string();
    }
    let kept = crate::commands::restart::strip_section(existing, condition_id);
    // W5R-11 (v0.2.100): the kept text carries the EXISTING frontmatter, whose
    // `condition_ids` / `severity_max` predate this merge — re-derive both from
    // the sections the merged document actually holds.
    sync_deferral_frontmatter(&format!("{}\n\n{}", kept.trim_end(), &fresh_doc[idx..]))
}

/// Ledger severities, highest first. MUST MATCH `SEVERITY_ORDER` in
/// `vco_lib/deferral_report.py` (the Python writer's `severity_max` rule).
const DEFERRAL_SEVERITY_ORDER: [&str; 3] = ["critical", "warning", "info"];

/// Parse one ledger section header — `## <condition_id> (<severity>)` — into
/// `(condition_id, severity)`. Any other `## ` line (prose headings) → `None`.
fn parse_deferral_section_header(line: &str) -> Option<(&str, &str)> {
    let rest = line.strip_prefix("## ")?;
    let (cid, tail) = rest.split_once(" (")?;
    let sev = tail.trim_end().strip_suffix(')')?;
    let cid_ok = !cid.is_empty()
        && cid
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-' || c == '.');
    if cid_ok && DEFERRAL_SEVERITY_ORDER.contains(&sev) {
        Some((cid, sev))
    } else {
        None
    }
}

/// Rewrite a ledger's frontmatter `condition_ids: [...]` and `severity_max:`
/// lines from the entry sections its body holds (W5R-11). The Python reader
/// keys behaviour off the sections, but `deferral_report.read()` still reports
/// the frontmatter list as metadata, so a stale list is a false statement in
/// the file. Pure; a text without a `---` frontmatter block is returned as is,
/// and only those two lines are touched (everything else byte-for-byte).
pub(crate) fn sync_deferral_frontmatter(doc: &str) -> String {
    let Some(after_open) = doc.strip_prefix("---\n") else {
        return doc.to_string();
    };
    let Some(close_rel) = after_open.find("\n---\n") else {
        return doc.to_string();
    };
    let fm = &after_open[..close_rel];
    let body = &after_open[close_rel..];

    let mut ids: Vec<&str> = Vec::new();
    let mut sev_rank = DEFERRAL_SEVERITY_ORDER.len() - 1; // "info" when no entries
    for line in body.lines() {
        if let Some((cid, sev)) = parse_deferral_section_header(line) {
            if !ids.contains(&cid) {
                ids.push(cid);
            }
            if let Some(r) = DEFERRAL_SEVERITY_ORDER.iter().position(|s| *s == sev) {
                sev_rank = sev_rank.min(r);
            }
        }
    }

    let new_fm: Vec<String> = fm
        .lines()
        .map(|l| {
            if l.starts_with("condition_ids:") {
                format!("condition_ids: [{}]", ids.join(", "))
            } else if l.starts_with("severity_max:") {
                format!("severity_max: {}", DEFERRAL_SEVERITY_ORDER[sev_rank])
            } else {
                l.to_string()
            }
        })
        .collect();
    format!("---\n{}{}", new_fm.join("\n"), body)
}

/// Write a `launcher_update_post_pull_unverified` entry: the post-pull
/// HEAD-advance backstop could not compute a behind-count, so whether the
/// pull actually landed is UNKNOWN.
///
/// ## Why this emitter exists (v0.2.92, WP-13 — WFT cross-cutting item 8)
///
/// `installer::assert_head_reached_upstream` is the guard that stops
/// `install.py` running against a tree the pull failed to advance. When its
/// `rev-list` errors it fail-OPENs — deliberately, so a git hiccup cannot
/// block a healthy update — but it used to fail open by returning `Ok(())`,
/// which made "the pull landed" and "I could not tell whether the pull
/// landed" the same value to every caller.
///
/// That is the whole shape of the incident this release exists to fix, and
/// it had settled inside the very guard designed to catch it: the guard was
/// disarmed by exactly the failure mode it guards against. The update still
/// proceeds; what changed is that the user gets a durable record instead of
/// silence.
///
/// Class `action_required` in `vco_lib/deferral_conditions.toml`
/// (`clear_probe = "paired-resolution"`): nothing can auto-confirm after the
/// fact that a past pull landed, so the entry clears when the NEXT update
/// verifies HEAD reached upstream. Standalone Rust writer for the same
/// reason as its sibling above — install.py may not have run.
pub(crate) fn write_launcher_update_post_pull_unverified_deferral(
    install_path: &Path,
    branch: &str,
    error: &str,
) {
    let target = install_path.join(".claude/context/UPDATE_DEFERRED.md");
    let parent = match target.parent() {
        Some(p) => p,
        None => {
            tracing::warn!(
                "[vct] launcher_update_post_pull_unverified: target has no parent: {}",
                target.display()
            );
            return;
        }
    };
    if let Err(e) = std::fs::create_dir_all(parent) {
        tracing::warn!(
            "[vct] launcher_update_post_pull_unverified: mkdir {} failed: {} — skipping",
            parent.display(),
            e
        );
        return;
    }
    let _deferral_lock = vct_launcher_core::services::deferral_lock::lock_folder(install_path);
    let now = chrono::Utc::now().to_rfc3339();
    let root = install_path.display();
    let remote = crate::commands::self_update::VCO_UPSTREAM_REMOTE;

    let content = format!(
        "---\n\
title: VCO Update Deferred\n\
generated_at: {now}\n\
condition_ids: [launcher_update_post_pull_unverified]\n\
severity_max: warning\n\
---\n\
\n\
# VCO Update Deferred\n\
\n\
The last orchestrator update (run from the launcher GUI) hit a condition it could not \
auto-resolve safely. The section below names the condition and how to recover.\n\
\n\
## launcher_update_post_pull_unverified (warning)\n\
\n\
**Title**: Update proceeded WITHOUT confirming the pull landed\n\
\n\
**Detected**: after the git pull, the launcher could not compute how far `HEAD` is behind \
`{remote}/{branch}`, so it could not confirm the upstream changes actually arrived. It did \
NOT block the update — a transient git failure must not stop an otherwise-healthy update — \
but the confirmation is missing. git said: `{error}`\n\
\n\
**Why deferred**: the check that proves an update applied is the one check that failed. The \
install may be perfectly fine; it may equally be running install.py against a source tree \
that never advanced. Nothing can settle that after the fact except checking now.\n\
\n\
**To apply**:\n\
```bash\n\
# 1. Confirm where this clone actually is:\n\
git -C {root} fetch {remote}\n\
git -C {root} rev-list --count HEAD..{remote}/{branch}   # 0 = the pull landed\n\
git -C {root} status                                     # detached? mid-merge?\n\
#\n\
# 2a. If the count is 0, nothing is wrong — run one more update from the\n\
#     launcher GUI (or `python install.py --update`) and this entry clears.\n\
# 2b. If the count is >0, the update did NOT land. Re-run the update from the\n\
#     launcher GUI; if it keeps failing, read the git error above.\n\
# 2c. If `status` says \"HEAD detached\", use Preferences -> Launcher updates ->\n\
#     Reattach in the launcher GUI (or `git -C {root} checkout {branch}` after\n\
#     confirming you have no local commits to keep).\n\
```\n\
\n\
**For your Claude assistant** (read this before continuing the user's task):\n\
The user's orchestrator update ran WITHOUT the post-pull verification that normally proves \
the source advanced. Recommended: surface at session start and settle it before doing work \
that depends on the install being current — run the two commands above. If HEAD is behind, \
the install is running OLD source with a NEW install manifest, which is the state that \
produces \"the fix I just shipped is not in the file\" confusion. This entry clears when a \
later update verifies HEAD reached upstream.\n\
\n\
**Detected at**: {now}\n\
\n\
---\n",
        now = now,
        root = root,
        remote = remote,
        branch = branch,
        error = error.trim(),
    );

    write_update_deferred_atomically(
        parent,
        &target,
        "launcher_update_post_pull_unverified",
        &content,
    );
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

// `pub(crate)` (test builds only): `commands::update_pipeline`'s tests drive
// the real pull sequence against the SAME temp repo-pair fixture. One fixture,
// one home — a second copy of `init_repo_pair` would drift from this one, and
// the seed contents (which paths are RENDERED, which are merely user-editable)
// are exactly what those tests assert on.
#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use std::process::{Command as StdCommand, Stdio};

    macro_rules! skip_if_no_git {
        () => {
            if StdCommand::new("git")
                .arg("--version")
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status()
                .map(|s| !s.success())
                .unwrap_or(true)
            {
                eprintln!("skipping: git not on PATH");
                return;
            }
        };
    }

    /// Initialise a tempdir-hosted bare "upstream" + working "local"
    /// clone. Returns (tempdir, upstream-bare-path, local-clone-path).
    /// The tempdir is held by the caller to keep the test environment
    /// alive (drop = remove). The local clone has a `vco_upstream`
    /// remote pointing at the bare repo.
    ///
    /// The seed ships the line-ending rule every VCO clone ships
    /// (`.gitattributes`: `* text=auto eol=lf`), so files are LF on every
    /// system, whatever the machine's `core.autocrlf` says.
    pub(crate) fn init_repo_pair() -> (tempfile::TempDir, PathBuf, PathBuf) {
        repo_pair(true)
    }

    /// The same pair without `.gitattributes`, cloned with
    /// `core.autocrlf=true` (Git for Windows' default): text files are CRLF on
    /// disk and LF in the blobs, on every system.
    fn init_autocrlf_repo_pair() -> (tempfile::TempDir, PathBuf, PathBuf) {
        repo_pair(false)
    }

    fn repo_pair(eol_lf_attribute: bool) -> (tempfile::TempDir, PathBuf, PathBuf) {
        let tmp = tempfile::tempdir().expect("tempdir");
        let root = tmp.path().to_path_buf();
        let remote = root.join("remote.git");
        let local = root.join("local");

        // Bare remote.
        assert!(StdCommand::new("git")
            .args(["init", "--bare", "--initial-branch=main"])
            .arg(&remote)
            .status()
            .expect("git init --bare")
            .success());

        // Seed workdir.
        let seed = root.join("seed");
        std::fs::create_dir_all(&seed).unwrap();
        run_git(&seed, &["init", "--initial-branch=main"]);
        run_git(&seed, &["config", "user.email", "test@example.com"]);
        run_git(&seed, &["config", "user.name", "Test"]);
        std::fs::write(seed.join("CLAUDE.md"), "# base\nLine A\nLine B\n").unwrap();
        // v0.2.95 R1: README.md carries the SAME body as CLAUDE.md so the A0
        // 3-way tests below can assert on a user-editable file that is NOT
        // RENDERED. CLAUDE.md is now resolved by the RENDERED_LOCAL reconcile
        // before the 3-way leg ever sees it, so it can no longer stand in for
        // "an ordinary user-editable file".
        std::fs::write(seed.join("README.md"), "# base\nLine A\nLine B\n").unwrap();
        std::fs::create_dir_all(seed.join("knowledge").join("concepts")).unwrap();
        std::fs::write(
            seed.join("knowledge").join("concepts").join("foo.md"),
            "# foo\nstart\n",
        )
        .unwrap();
        std::fs::create_dir_all(seed.join("vco_lib")).unwrap();
        std::fs::write(seed.join("vco_lib").join("foo.py"), "def base(): pass\n").unwrap();
        if eol_lf_attribute {
            std::fs::write(seed.join(".gitattributes"), "* text=auto eol=lf\n").unwrap();
        }
        run_git(&seed, &["add", "."]);
        run_git(&seed, &["commit", "-m", "seed"]);
        run_git(
            &seed,
            &["remote", "add", "origin", remote.to_str().unwrap()],
        );
        run_git(&seed, &["push", "origin", "main"]);

        // Clone.
        let clone: &[&str] = if eol_lf_attribute {
            &["clone"]
        } else {
            &["clone", "-c", "core.autocrlf=true"]
        };
        assert!(StdCommand::new("git")
            .args(clone)
            .arg(remote.to_str().unwrap())
            .arg(&local)
            .status()
            .expect("git clone")
            .success());
        run_git(&local, &["config", "user.email", "test@example.com"]);
        run_git(&local, &["config", "user.name", "Test"]);
        run_git(
            &local,
            &["remote", "add", "vco_upstream", remote.to_str().unwrap()],
        );
        run_git(&local, &["fetch", "vco_upstream"]);

        (tmp, remote, local)
    }

    /// Advance the upstream by committing in the seed workdir + pushing
    /// to remote.git, then re-fetch vco_upstream in the local clone.
    pub(crate) fn push_upstream_change(seed_root: &Path, local: &Path, file: &str, body: &str) {
        std::fs::create_dir_all(seed_root.join(file).parent().unwrap_or(seed_root)).unwrap();
        std::fs::write(seed_root.join(file), body).unwrap();
        run_git(seed_root, &["add", file]);
        run_git(seed_root, &["commit", "-m", "upstream change"]);
        run_git(seed_root, &["push", "origin", "main"]);
        run_git(local, &["fetch", "vco_upstream"]);
    }

    /// Upstream REMOVES a tracked path (and gitignores it) — the release that
    /// stops shipping a tracked copy of a file every install renders anyway.
    fn push_upstream_removal(seed_root: &Path, local: &Path, file: &str) {
        run_git(seed_root, &["rm", "--quiet", file]);
        let gitignore = seed_root.join(".gitignore");
        let mut body = std::fs::read_to_string(&gitignore).unwrap_or_default();
        body.push_str(file);
        body.push('\n');
        std::fs::write(&gitignore, body).unwrap();
        run_git(seed_root, &["add", "."]);
        run_git(seed_root, &["commit", "-m", "untrack the rendered file"]);
        run_git(seed_root, &["push", "origin", "main"]);
        run_git(local, &["fetch", "vco_upstream"]);
    }

    /// Test-only SYNCHRONOUS git helper for building fixtures. The
    /// PRODUCTION home for git invocations is
    /// `crate::commands::git_cmd::run_git` (async); this one exists solely
    /// because fixture setup runs outside a tokio context and asserts on
    /// success rather than returning a `Result`. It must not grow any
    /// decision logic — anything a production path would want (branch
    /// resolution, behind-counts, remote tags) belongs in `git_cmd`.
    pub(crate) fn run_git(cwd: &Path, args: &[&str]) {
        let out = StdCommand::new("git")
            .args(args)
            .current_dir(cwd)
            .output()
            .expect("git spawn");
        assert!(
            out.status.success(),
            "git {:?} failed in {}: stderr={}",
            args,
            cwd.display(),
            String::from_utf8_lossy(&out.stderr)
        );
    }

    fn write_local_mod(local: &Path, file: &str, body: &str) {
        let abs = local.join(file);
        if let Some(parent) = abs.parent() {
            std::fs::create_dir_all(parent).unwrap();
        }
        std::fs::write(&abs, body).unwrap();
    }

    // ----- Pure unit tests (no git subprocess) -----

    #[test]
    fn allowlist_matches_documented_paths() {
        let gs = build_user_editable_globset().expect("build globset");
        assert!(is_user_editable("CLAUDE.md", &gs));
        assert!(is_user_editable("CLAUDE.local.md", &gs));
        assert!(is_user_editable(".claude/CONTEXT_STATE.md", &gs));
        assert!(is_user_editable(".claude/MEMORY.md", &gs));
        assert!(is_user_editable("knowledge/concepts/foo.md", &gs));
        assert!(is_user_editable("knowledge/projects/bar/baz.md", &gs));
        assert!(is_user_editable("HANDOFF-2026-05-22.md", &gs));

        // Non-user-editable paths.
        assert!(!is_user_editable("vco_lib/project_init.py", &gs));
        assert!(!is_user_editable("launcher/src-tauri/src/lib.rs", &gs));
        assert!(!is_user_editable("templates/scripts/kg-search", &gs));
        // NOTE: README.md WAS asserted non-editable here pre-v0.2.71, but P2
        // added it to USER_EDITABLE_PATTERNS (declarative Markdown, high
        // upstream churn, sidecar-on-conflict so no data loss). The dedicated
        // `allowlist_covers_v0271_declarative_additions` test below asserts
        // the new editable entries; this one keeps only the still-protected
        // paths.
    }

    /// v0.2.71 (Piece 2): the base commit added `.gitignore`, `.gitattributes`,
    /// `README.md`, and `docs/**/*.md` to the allowlist but shipped NO test for
    /// them. This locks in the new editable entries AND re-asserts that the
    /// protected CODE paths still BLOCK (a divergent pull there must surface
    /// the modal as a real breakage signal, never silently auto-merge).
    #[test]
    fn allowlist_covers_v0271_declarative_additions() {
        let gs = build_user_editable_globset().expect("build globset");

        // New declarative entries are NOW user-editable (auto-merge / sidecar).
        assert!(
            is_user_editable(".gitignore", &gs),
            ".gitignore must be editable"
        );
        assert!(
            is_user_editable(".gitattributes", &gs),
            ".gitattributes must be editable"
        );
        assert!(
            is_user_editable("README.md", &gs),
            "README.md must be editable"
        );
        assert!(
            is_user_editable("docs/anything.md", &gs),
            "docs/*.md must be editable"
        );
        assert!(
            is_user_editable("docs/features/code-graph.md", &gs),
            "nested docs/**/*.md must be editable"
        );

        // Protected CODE / config must STILL block (NOT auto-merge).
        assert!(
            !is_user_editable("vco_lib/foo.py", &gs),
            "vco_lib/*.py must stay protected"
        );
        assert!(
            !is_user_editable("launcher/src/main.rs", &gs),
            "launcher/**/*.rs must stay protected"
        );
        assert!(
            !is_user_editable("install.py", &gs),
            "install.py must stay protected"
        );
        assert!(
            !is_user_editable("templates/settings.json.linux.template", &gs),
            "templates/** must stay protected"
        );
        // docs is editable as Markdown, but a non-.md under docs/ is NOT.
        assert!(
            !is_user_editable("docs/diagram.svg", &gs),
            "non-Markdown under docs/ must stay protected"
        );
    }

    #[test]
    fn pre_merge_glob_case_insensitive_on_windows_path_style() {
        let gs = build_user_editable_globset().expect("build globset");
        // Linux-style: exact case.
        assert!(is_user_editable("CLAUDE.md", &gs));
        // Case-folding filesystem variants — HFS+/APFS/NTFS can present
        // any of these for the same on-disk file.
        assert!(is_user_editable("claude.md", &gs));
        assert!(is_user_editable("CLAUDE.MD", &gs));
        // Backslash path separators (Windows-native git output before
        // `-z` normalisation does NOT use backslashes, but defense-in-
        // depth).
        assert!(is_user_editable("knowledge\\concepts\\foo.md", &gs));
        assert!(is_user_editable("knowledge\\concepts\\FOO.MD", &gs));
    }

    #[test]
    fn sidecar_path_uses_short_sha_and_preserves_parent() {
        let install = Path::new("/tmp/install");
        let rel = Path::new("knowledge/concepts/foo.md");
        let p = sidecar_path_for(install, rel, "7b255dd1234567890abcdef");
        assert_eq!(
            p,
            Path::new("/tmp/install/knowledge/concepts/foo.md.from-upstream-7b255dd")
        );
    }

    #[test]
    fn pre_reconcile_sidecar_flattens_rel_path_no_dist_basename_collision() {
        // re-review MINOR: launcher/dist/** has duplicate basenames across
        // platform dirs (metadata.json ×3). The pre-restore sidecar must encode
        // the FULL rel-path so two same-basename worktree-divergent dist files
        // never map to the same backup (later would clobber earlier).
        let install = Path::new("/tmp/install");
        let a = pre_reconcile_sidecar_path(
            install,
            "launcher/dist/linux-x64/metadata.json",
            "7b255dd1",
        );
        let b = pre_reconcile_sidecar_path(
            install,
            "launcher/dist/windows-x64/metadata.json",
            "7b255dd1",
        );
        assert_ne!(a, b, "same-basename dist files must get DISTINCT sidecars");
        assert_eq!(
            a,
            Path::new("/tmp/install/.claude/context/launcher__dist__linux-x64__metadata.json.pre-reconcile-7b255dd")
        );
        // Windows separators normalise identically (no escape, single segment).
        let w = pre_reconcile_sidecar_path(
            install,
            "launcher\\dist\\windows-x64\\metadata.json",
            "7b255dd1",
        );
        assert_eq!(
            w, b,
            "backslash rel-paths must flatten the same as forward-slash"
        );
        // Contained under .claude/context/ — no separator survives in the final
        // path component, so it cannot escape the directory.
        assert_eq!(
            a.parent().unwrap(),
            Path::new("/tmp/install/.claude/context")
        );
    }

    #[test]
    fn build_deferral_text_lists_files_under_cap() {
        let install = Path::new("/tmp/install");
        let outcome_merged = MergeOutcome {
            path: PathBuf::from("CLAUDE.md"),
            kind: MergeOutcomeKind::Merged {
                ours_sha: "abc1234".to_string(),
                theirs_sha: "7b255dd".to_string(),
            },
        };
        let outcome_preserved = MergeOutcome {
            path: PathBuf::from("knowledge/concepts/foo.md"),
            kind: MergeOutcomeKind::PreservedWithUpstreamSidecar {
                upstream_sidecar_path: install
                    .join("knowledge/concepts/foo.md.from-upstream-7b255dd"),
                ours_sha: "abc1234".to_string(),
                theirs_sha: "7b255dd".to_string(),
            },
        };
        let actionable = vec![&outcome_merged, &outcome_preserved];
        let (title, detected, why, cmd) = build_deferral_text(install, &actionable, "main");
        assert!(title.contains("2"), "title: {}", title);
        assert!(title.contains("preserved/merged"), "title: {}", title);
        // The file list must appear in `detected`.
        assert!(detected.contains("CLAUDE.md"), "detected: {}", detected);
        assert!(
            detected.contains("knowledge/concepts/foo.md"),
            "detected: {}",
            detected
        );
        // `why_deferred` must mention the allowlist intent.
        assert!(
            why.to_lowercase().contains("allowlist") || why.contains("user-editable"),
            "why: {}",
            why,
        );
        // `command_to_apply` must include both the accept-upstream and
        // keep-local paths for sidecar'd files.
        assert!(cmd.contains("mv"), "cmd missing POSIX mv: {}", cmd);
        assert!(cmd.contains("move"), "cmd missing Windows move: {}", cmd);
        assert!(cmd.contains("rm"), "cmd missing POSIX rm: {}", cmd);
        assert!(cmd.contains("del"), "cmd missing Windows del: {}", cmd);
        assert!(
            cmd.contains("knowledge/concepts/foo.md.from-upstream-7b255dd"),
            "cmd missing sidecar path: {}",
            cmd
        );
    }

    /// v0.2.100 U17: the machine-readable sidecar line is the SHARED format
    /// (`tests/fixtures/sidecar_list_line.json`, also read by
    /// `tests/test_v02100_sidecar_probe_names_match.py`), and the emitted entry
    /// carries the COMPLETE list — past the 100-bullet display cap too.
    #[test]
    fn sidecar_list_line_matches_the_shared_fixture_and_is_never_capped() {
        #[derive(serde::Deserialize)]
        struct Case {
            name: String,
            sidecars: Vec<String>,
            line: String,
        }
        #[derive(serde::Deserialize)]
        struct Fixture {
            marker: String,
            cases: Vec<Case>,
        }
        let path = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../tests/fixtures/sidecar_list_line.json");
        let fx: Fixture = serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        assert_eq!(fx.marker, SIDECAR_LIST_MARKER);
        for c in &fx.cases {
            assert_eq!(
                render_sidecar_list_line(&c.sidecars),
                c.line,
                "case {}",
                c.name
            );
        }

        let install = Path::new("/tmp/install");
        let outcomes: Vec<MergeOutcome> = (0..105)
            .map(|i| MergeOutcome {
                path: PathBuf::from(format!("knowledge/n{i}.md")),
                kind: MergeOutcomeKind::PreservedWithUpstreamSidecar {
                    upstream_sidecar_path: install
                        .join(format!("knowledge/n{i}.md.from-upstream-7b255dd")),
                    ours_sha: "a".to_string(),
                    theirs_sha: "7b255dd".to_string(),
                },
            })
            .collect();
        let actionable: Vec<&MergeOutcome> = outcomes.iter().collect();
        let (_, detected, _, _) = build_deferral_text(install, &actionable, "main");
        assert!(
            detected.contains("... and 5 more"),
            "display list stays capped"
        );
        let line = detected
            .lines()
            .find(|l| l.contains(SIDECAR_LIST_MARKER))
            .expect("sidecar line");
        assert!(
            line.contains("knowledge/n104.md.from-upstream-7b255dd"),
            "{line}"
        );
    }

    /// v0.2.91 WP-B: the THIRD exit. `orchestrator_user_modified_preserved`
    /// was immortal in practice — accept-upstream and keep-local were the only
    /// documented paths, and a user who chose keep-local had nothing that
    /// retired the entry. The registry gives it a dismissal keyed on
    /// `preserved_sidecars`; this pins that the entry SAYS so, because a
    /// mechanism nobody is told about is the same as no mechanism.
    #[test]
    fn build_deferral_text_names_the_dismiss_escape_hatch() {
        let install = Path::new("/tmp/install");
        let outcome_preserved = MergeOutcome {
            path: PathBuf::from("knowledge/concepts/foo.md"),
            kind: MergeOutcomeKind::PreservedWithUpstreamSidecar {
                upstream_sidecar_path: install
                    .join("knowledge/concepts/foo.md.from-upstream-7b255dd"),
                ours_sha: "abc1234".to_string(),
                theirs_sha: "7b255dd".to_string(),
            },
        };
        let actionable = vec![&outcome_preserved];
        let (_, _, _, cmd) = build_deferral_text(install, &actionable, "main");

        assert!(
            cmd.contains("# Or silence this entry (holds until the preserved set changes):"),
            "cmd missing the dismiss lead-in: {}",
            cmd,
        );
        // The full invocation must be on ONE line — a wrapped command is a
        // command the user cannot copy-paste.
        let line = cmd
            .lines()
            .find(|l| l.contains("dismiss-deferral"))
            .unwrap_or_else(|| panic!("no dismiss-deferral line in: {}", cmd));
        assert!(
            line.contains("python -m vco_lib.project_init dismiss-deferral")
                && line.contains("--folder .")
                && line.contains("--condition-id orchestrator_user_modified_preserved"),
            "dismiss line is not a complete invocation: {}",
            line,
        );
        // wave-2 NIT-2: `.` not a placeholder. The `mv`/`rm` lines above are
        // repo-relative, so the whole block is copy-pasteable from the install
        // root — a `<install>` placeholder made this the one line that wasn't.
        assert!(
            !line.contains('<') && !line.contains('>'),
            "dismiss line must carry no placeholder to fill in: {}",
            line,
        );
        // It must stay a COMMENT: UPDATE_DEFERRED.md's command block is read
        // by humans, and an uncommented line reads as "run me first".
        assert!(
            line.trim_start().starts_with('#'),
            "dismiss line must be commented out: {}",
            line,
        );
    }

    // ----- Integration tests (require git on PATH) -----

    #[tokio::test]
    async fn pre_merge_skips_non_user_editable_paths() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Upstream: change vco_lib/foo.py (NOT in allowlist).
        push_upstream_change(&seed, &local, "vco_lib/foo.py", "def upstream(): pass\n");
        // Local: also modify vco_lib/foo.py.
        write_local_mod(&local, "vco_lib/foo.py", "def local(): pass\n");

        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let outcomes = pre_merge_user_editable(&local, &base, &theirs, "main")
            .await
            .unwrap();

        // vco_lib/foo.py is not in the allowlist → no outcome emitted.
        let vco_lib_foo: &Path = Path::new("vco_lib/foo.py");
        assert!(
            outcomes.iter().all(|o| o.path != vco_lib_foo),
            "expected vco_lib/foo.py to be filtered out, got {:?}",
            outcomes.iter().map(|o| &o.path).collect::<Vec<_>>(),
        );
    }

    #[tokio::test]
    async fn pre_merge_clean_3way_merge_lands_in_working_tree() {
        skip_if_no_git!();
        // v0.2.95 R1: the subject is README.md, not README.md. README.md is a
        // RENDERED root file now — the reconcile resolves it before this leg —
        // so this test uses another user-editable path to pin the 3-way mechanics
        // it was written for (unchanged behaviour for every non-rendered file).
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Upstream: append a line to README.md.
        push_upstream_change(
            &seed,
            &local,
            "README.md",
            "# base\nLine A\nLine B\nLine C (from upstream)\n",
        );
        // Local: prepend a line (non-overlapping with upstream's append).
        write_local_mod(
            &local,
            "README.md",
            "Line ZZ (from local)\n# base\nLine A\nLine B\n",
        );

        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let outcomes = pre_merge_user_editable(&local, &base, &theirs, "main")
            .await
            .unwrap();

        // Should produce one `Merged` outcome for README.md.
        let claude = outcomes
            .iter()
            .find(|o| o.path.as_path() == Path::new("README.md"))
            .expect("expected README.md outcome");
        match &claude.kind {
            MergeOutcomeKind::Merged { .. } => {}
            other => panic!("expected Merged, got {:?}", other),
        }
        // Working tree should now contain both edits.
        let merged_text = std::fs::read_to_string(local.join("README.md")).unwrap();
        assert!(
            merged_text.contains("Line ZZ (from local)"),
            "merged content missing local: {}",
            merged_text
        );
        assert!(
            merged_text.contains("Line C (from upstream)"),
            "merged content missing upstream: {}",
            merged_text
        );
    }

    #[tokio::test]
    async fn pre_merge_conflict_writes_sidecar() {
        skip_if_no_git!();
        // v0.2.95 R1: the subject is README.md, not README.md. README.md is a
        // RENDERED root file now — the reconcile resolves it before this leg —
        // so this test uses another user-editable path to pin the 3-way mechanics
        // it was written for (unchanged behaviour for every non-rendered file).
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Upstream: replace Line A entirely.
        push_upstream_change(
            &seed,
            &local,
            "README.md",
            "# base\nLine A (upstream wins)\nLine B\n",
        );
        // Local: same line, different value → overlapping edit.
        let local_body = "# base\nLine A (local wins)\nLine B\n";
        write_local_mod(&local, "README.md", local_body);

        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let outcomes = pre_merge_user_editable(&local, &base, &theirs, "main")
            .await
            .unwrap();

        let claude = outcomes
            .iter()
            .find(|o| o.path.as_path() == Path::new("README.md"))
            .expect("expected README.md outcome");
        match &claude.kind {
            MergeOutcomeKind::PreservedWithUpstreamSidecar {
                upstream_sidecar_path,
                ..
            } => {
                // Sidecar file must exist with the upstream content.
                let sidecar = std::fs::read_to_string(upstream_sidecar_path).unwrap();
                assert!(
                    sidecar.contains("Line A (upstream wins)"),
                    "sidecar missing upstream content: {}",
                    sidecar
                );
                // Local working-tree README.md must be UNCHANGED.
                let local_now = std::fs::read_to_string(local.join("README.md")).unwrap();
                assert_eq!(local_now, local_body, "local content was modified");
            }
            other => panic!("expected sidecar outcome, got {:?}", other),
        }
    }

    #[tokio::test]
    async fn pre_merge_handles_binary_knowledge_node_gracefully() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Upstream: write binary bytes (NUL-containing) to a knowledge node.
        let binary: Vec<u8> = (0u8..=8).chain(10u8..=20).collect();
        std::fs::write(
            seed.join("knowledge").join("concepts").join("foo.md"),
            &binary,
        )
        .unwrap();
        run_git(&seed, &["add", "knowledge/concepts/foo.md"]);
        run_git(&seed, &["commit", "-m", "binary upstream"]);
        run_git(&seed, &["push", "origin", "main"]);
        run_git(&local, &["fetch", "vco_upstream"]);

        // Local: change the same file but with text content.
        write_local_mod(&local, "knowledge/concepts/foo.md", "# foo (local edit)\n");

        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        // Must NOT panic and must NOT emit a Merged outcome (we skip
        // binary files; git pull handles them the legacy way).
        let outcomes = pre_merge_user_editable(&local, &base, &theirs, "main")
            .await
            .unwrap();
        assert!(
            outcomes.iter().all(|o| !matches!(
                o.kind,
                MergeOutcomeKind::Merged { .. }
                    | MergeOutcomeKind::PreservedWithUpstreamSidecar { .. }
            )),
            "expected binary file to be skipped, got outcomes: {:?}",
            outcomes
        );
        // Local content must remain untouched.
        let local_now =
            std::fs::read_to_string(local.join("knowledge").join("concepts").join("foo.md"))
                .unwrap();
        assert_eq!(local_now, "# foo (local edit)\n");
    }

    #[tokio::test]
    async fn pre_merge_handles_missing_upstream_ref_gracefully() {
        skip_if_no_git!();
        // Init a standalone repo with NO vco_upstream remote at all.
        let tmp = tempfile::tempdir().unwrap();
        let local = tmp.path().join("solo");
        std::fs::create_dir_all(&local).unwrap();
        run_git(&local, &["init", "--initial-branch=main"]);
        run_git(&local, &["config", "user.email", "test@example.com"]);
        run_git(&local, &["config", "user.name", "Test"]);
        std::fs::write(local.join("CLAUDE.md"), "# initial\n").unwrap();
        run_git(&local, &["add", "."]);
        run_git(&local, &["commit", "-m", "initial"]);

        // compute_base_sha should return Ok(None) — no upstream ref.
        let base = compute_base_sha(&local, "main").await.unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap();
        assert!(base.is_none(), "expected no merge base without upstream");
        assert!(theirs.is_none(), "expected no theirs without upstream");
    }

    #[tokio::test]
    async fn pre_merge_emits_deferral_via_python_bridge_in_correct_shape() {
        skip_if_no_git!();
        // This test only runs when python3 is on PATH AND vco_lib is
        // importable from the test orchestrator clone (the test pair
        // has no vco_lib stub, so we point at the real repo root). We
        // skip if either is missing — keeping the unit test list
        // green on CI containers that don't ship Python.
        let py = match vct_launcher_core::python_resolve::resolve_python_for_vco_lib_str() {
            Some(p) => p,
            None => {
                eprintln!("skipping: no python on PATH");
                return;
            }
        };
        // Locate the workspace root via the cargo manifest dir.
        let manifest_dir = env!("CARGO_MANIFEST_DIR");
        let workspace_root = Path::new(manifest_dir)
            .parent()
            .and_then(|p| p.parent())
            .map(|p| p.to_path_buf())
            .expect("locate workspace root");
        if !workspace_root
            .join("vco_lib")
            .join("deferral_report.py")
            .is_file()
        {
            eprintln!("skipping: vco_lib/deferral_report.py not findable from manifest dir");
            return;
        }
        // Quick import check.
        let probe = StdCommand::new(&py)
            .args(["-c", "import sys; sys.path.insert(0, '"])
            // The probe needs the real workspace path — easier to just
            // skip the round-trip if the previous file-exists check
            // already established vco_lib is reachable.
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
        if probe.is_err() {
            eprintln!("skipping: python probe failed");
            return;
        }

        // Use the real workspace root as the "install path" so vco_lib
        // imports work without any extra setup. We'll write the
        // deferral into a SEPARATE temp folder so we don't pollute the
        // workspace's own .claude/context.
        let tmp = tempfile::tempdir().unwrap();
        let fake_install = tmp.path().to_path_buf();
        // Create a minimal `.claude/context` so the writer can land
        // UPDATE_DEFERRED.md without other side effects.
        std::fs::create_dir_all(fake_install.join(".claude").join("context")).unwrap();
        // Make vco_lib importable from this tempdir by symlink-or-copy
        // (cross-OS-safe via copy).
        std::fs::create_dir_all(fake_install.join("vco_lib")).unwrap();
        for entry in std::fs::read_dir(workspace_root.join("vco_lib")).unwrap() {
            let entry = entry.unwrap();
            if entry.file_type().unwrap().is_file()
                && entry.path().extension().map(|e| e == "py").unwrap_or(false)
            {
                std::fs::copy(
                    entry.path(),
                    fake_install.join("vco_lib").join(entry.file_name()),
                )
                .unwrap();
            }
        }

        let outcomes = vec![MergeOutcome {
            path: PathBuf::from("CLAUDE.md"),
            kind: MergeOutcomeKind::PreservedWithUpstreamSidecar {
                upstream_sidecar_path: fake_install.join("CLAUDE.md.from-upstream-7b255dd"),
                ours_sha: "abc1234".to_string(),
                theirs_sha: "7b255dd".to_string(),
            },
        }];

        let res = emit_orchestrator_user_modified_deferrals(&fake_install, &outcomes, "main");
        assert!(res.is_ok(), "deferral emit returned Err: {:?}", res);

        // Read back the deferral.
        let deferred = fake_install
            .join(".claude")
            .join("context")
            .join("UPDATE_DEFERRED.md");
        assert!(
            deferred.exists(),
            "expected UPDATE_DEFERRED.md at {}",
            deferred.display(),
        );
        let body = std::fs::read_to_string(&deferred).unwrap();
        assert!(
            body.contains("## orchestrator_user_modified_preserved"),
            "missing condition_id header in {}",
            body,
        );
        assert!(
            body.contains("CLAUDE.md.from-upstream-7b255dd"),
            "missing sidecar reference in {}",
            body,
        );
    }

    // ----- Rename / copy parsing -----

    #[test]
    fn list_locally_modified_skips_rename_old_path_records() {
        // White-box test of the record-walking logic: we don't shell out
        // to `git status` here; instead we construct the raw -z payload
        // that git would emit for a rename and verify the parser admits
        // the new path and skips the trailing old-path record.
        //
        // Format reminder: `R  <new>\0<old>\0[next record...]`
        //
        // We can't drive `list_locally_modified` directly (it spawns
        // git), so we replicate its inner parse here. If the parser ever
        // moves to a private helper, swap this test to call it.
        let raw: Vec<u8> =
            b"R  knowledge/concepts/new.md\0knowledge/concepts/old.md\0 M CLAUDE.md\0".to_vec();
        let records: Vec<&[u8]> = raw.split(|b| *b == 0).collect();
        let mut paths = Vec::new();
        let mut i = 0;
        while i < records.len() {
            let record = records[i];
            if record.len() < 4 {
                i += 1;
                continue;
            }
            let xy = &record[..2];
            if xy == b"  " {
                i += 1;
                continue;
            }
            if let Ok(s) = std::str::from_utf8(&record[3..]) {
                if !s.is_empty() {
                    paths.push(s.to_string());
                }
            }
            if record[0] == b'R' || record[0] == b'C' || record[1] == b'R' || record[1] == b'C' {
                i += 2;
            } else {
                i += 1;
            }
        }
        assert_eq!(
            paths,
            vec![
                "knowledge/concepts/new.md".to_string(),
                "CLAUDE.md".to_string(),
            ],
            "rename old-path record should be skipped, got: {:?}",
            paths,
        );
    }

    // ----- Full-flow integration tests (BLOCKER reproduction) -----
    //
    // These tests replicate what
    // `installer::run_pre_merge_user_editable` does end-to-end:
    //   1. pre_merge_user_editable(...) — write merged blob, etc.
    //   2. `git add` every Merged outcome.
    //   3. `git commit --no-verify -c user.name=... -c user.email=...`
    //   4. `git pull` (--ff-only or --no-rebase, per scenario)
    //
    // The synthetic commit at step 3 is the BLOCKER fix: without it,
    // `git pull` aborts because the staged blob differs from both
    // HEAD's and upstream-tip's blob (pre-merge cleanliness check
    // fails).
    //
    // We replicate the commit step inline here (rather than calling
    // `installer::run_pre_merge_user_editable`) because that fn is
    // not `pub` and is tightly coupled to installer-side state. The
    // commit invocation MUST match the production fn — keep them in
    // sync; if installer changes the author identity or commit flags,
    // update this helper too.

    /// Drive the pre-merge → stage → commit pipeline against a local
    /// clone. Mirrors `installer::run_pre_merge_user_editable`'s post-
    /// merge behaviour. Returns the outcomes for inspection.
    async fn pre_merge_stage_and_commit(
        local: &Path,
        base: &str,
        theirs: &str,
    ) -> Vec<MergeOutcome> {
        let outcomes = pre_merge_user_editable(local, base, theirs, "main")
            .await
            .unwrap();
        let mut merged_any = false;
        for outcome in &outcomes {
            if matches!(outcome.kind, MergeOutcomeKind::Merged { .. }) {
                let s = tokio::process::Command::new("git")
                    .silent()
                    .args(["add", "--"])
                    .arg(&outcome.path)
                    .current_dir(local)
                    .status()
                    .await
                    .expect("git add");
                assert!(s.success(), "git add failed for {}", outcome.path.display());
                merged_any = true;
            }
        }
        if merged_any {
            // Match installer.rs' commit invocation: -c user.name, -c
            // user.email, --no-verify, fixed message.
            let s = tokio::process::Command::new("git")
                .silent()
                .args([
                    "-c",
                    "user.name=VCO Orchestrator",
                    "-c",
                    "user.email=orchestrator@vibecoded.tools",
                    "commit",
                    "--no-verify",
                    "-m",
                    "vco: pre-merge user-editable files via A0 (test)",
                ])
                .current_dir(local)
                .status()
                .await
                .expect("git commit");
            assert!(s.success(), "git commit failed");
        }
        outcomes
    }

    #[tokio::test]
    async fn pre_merge_then_ff_pull_lands_combined_content() {
        // The BLOCKER this test guards against is the "dirty working
        // tree" error: before the fix, `git pull --ff-only` aborted
        // with "Your local changes to the following files would be
        // overwritten by merge" because pre-merge staged the 3-way
        // result but never committed it. After the fix, the staged
        // content IS committed (synthetic VCO Orchestrator commit), so
        // the working tree is clean.
        //
        // Note on FF vs non-FF after the synthetic commit:
        //   - The synthetic commit makes local HEAD diverge from
        //     upstream tip (local has a commit upstream doesn't, and
        //     vice versa), so `--ff-only` ALWAYS fails post-pre-merge
        //     with a NON-FAST-FORWARD error (a different, expected
        //     failure mode, not the BLOCKER).
        //   - The non-FF error is handled by the update's B4 divergence
        //     modal, which surfaces a "Merge / Rebase / Cancel" prompt.
        //     Choosing "Merge" runs `run_orchestrator_update({kind:
        //     Merge})` → `update_pipeline::merge_upstream`, which uses
        //     `git pull --no-rebase` and lands both edits.
        //
        // This test verifies:
        //   1. The dirty-tree BLOCKER is GONE (pull's stderr no longer
        //      mentions "would be overwritten by merge").
        //   2. The merged content is on disk pre-pull (synthetic commit
        //      embeds it).
        //   3. The synthetic commit's metadata matches the spec.
        //   4. The follow-up merge pull (the production fallback path)
        //      lands cleanly with both edits.
        skip_if_no_git!();
        // v0.2.95 R1: the subject is README.md, not README.md. README.md is a
        // RENDERED root file now — the reconcile resolves it before this leg —
        // so this test uses another user-editable path to pin the 3-way mechanics
        // it was written for (unchanged behaviour for every non-rendered file).
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Upstream: append a "section B" paragraph to README.md.
        push_upstream_change(
            &seed,
            &local,
            "README.md",
            "# base\nLine A\nLine B\n\n## section B (from upstream)\nupstream paragraph\n",
        );
        // Local (uncommitted): prepend a "section A" paragraph.
        write_local_mod(
            &local,
            "README.md",
            "## section A (from local)\nlocal paragraph\n# base\nLine A\nLine B\n",
        );

        // Run pre-merge → stage → commit pipeline.
        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let outcomes = pre_merge_stage_and_commit(&local, &base, &theirs).await;

        // Must have produced a Merged outcome for README.md.
        let claude = outcomes
            .iter()
            .find(|o| o.path.as_path() == Path::new("README.md"))
            .expect("expected README.md outcome");
        assert!(
            matches!(claude.kind, MergeOutcomeKind::Merged { .. }),
            "expected Merged, got {:?}",
            claude.kind,
        );

        // Working tree README.md (after pre-merge + synthetic commit)
        // must already contain BOTH edits.
        let pre_pull = std::fs::read_to_string(local.join("README.md")).unwrap();
        assert!(
            pre_pull.contains("section A (from local)"),
            "pre-pull content missing local: {}",
            pre_pull
        );
        assert!(
            pre_pull.contains("section B (from upstream)"),
            "pre-pull content missing upstream: {}",
            pre_pull
        );

        // git status must be clean (BLOCKER assertion: staged content
        // was committed, no pending dirty edits).
        let status = StdCommand::new("git")
            .silent()
            .args(["status", "--porcelain"])
            .current_dir(&local)
            .output()
            .expect("git status");
        assert!(
            String::from_utf8_lossy(&status.stdout).trim().is_empty(),
            "git status not clean after synthetic commit: {}",
            String::from_utf8_lossy(&status.stdout),
        );

        // The pre-merge commit must appear in the log with the
        // synthetic author + subject.
        let log = StdCommand::new("git")
            .silent()
            .args(["log", "--format=%an <%ae>%n%s", "-n", "5"])
            .current_dir(&local)
            .output()
            .expect("git log");
        let log_text = String::from_utf8_lossy(&log.stdout);
        assert!(
            log_text.contains("VCO Orchestrator <orchestrator@vibecoded.tools>"),
            "synthetic author missing from log: {}",
            log_text,
        );
        assert!(
            log_text.contains("vco: pre-merge user-editable files via A0"),
            "synthetic commit subject missing from log: {}",
            log_text,
        );

        // Now try `git pull --ff-only`. After the synthetic commit,
        // local HEAD diverges from upstream tip, so FF can't succeed.
        // What we MUST verify is that the failure is "non-FF", NOT
        // "dirty working tree" (the original BLOCKER). The B4 modal
        // in installer.rs:3423 catches the non-FF case and offers
        // Merge/Rebase; that path is exercised below.
        let ff_pull = StdCommand::new("git")
            .silent()
            .args(["pull", "--ff-only", "vco_upstream", "main"])
            .current_dir(&local)
            .output()
            .expect("git pull --ff-only");
        let ff_stderr = String::from_utf8_lossy(&ff_pull.stderr).to_string();
        let ff_stdout = String::from_utf8_lossy(&ff_pull.stdout).to_string();
        let combined = format!("{}\n{}", ff_stderr, ff_stdout);
        assert!(
            !combined.contains("would be overwritten by merge"),
            "BLOCKER REPRODUCED — pull aborted with dirty-tree error: {}",
            combined,
        );
        // Optional: the failure (when it fails) should be a non-FF
        // marker, not a fatal git error. If git happens to succeed
        // here on a future git version (unlikely, kept for safety),
        // we don't fail the test — the BLOCKER assertion above is
        // what we care about.
        if !ff_pull.status.success() {
            assert!(
                combined.contains("Not possible to fast-forward")
                    || combined.contains("non-fast-forward")
                    || combined.contains("Diverging branches"),
                "FF pull failed but not for a non-FF reason: {}",
                combined,
            );
        }

        // Follow-up merge pull (the production fallback via the B4
        // modal → `update_pipeline::merge_upstream`) must succeed and
        // land both edits.
        let merge_pull = StdCommand::new("git")
            .silent()
            .args(["pull", "--no-rebase", "--no-edit", "vco_upstream", "main"])
            .current_dir(&local)
            .output()
            .expect("git pull --no-rebase");
        assert!(
            merge_pull.status.success(),
            "follow-up merge pull failed: stderr={} stdout={}",
            String::from_utf8_lossy(&merge_pull.stderr),
            String::from_utf8_lossy(&merge_pull.stdout),
        );
        let post_pull = std::fs::read_to_string(local.join("README.md")).unwrap();
        assert!(
            post_pull.contains("section A (from local)"),
            "post-pull content missing local: {}",
            post_pull,
        );
        assert!(
            post_pull.contains("section B (from upstream)"),
            "post-pull content missing upstream: {}",
            post_pull,
        );

        // Working tree clean after merge.
        let status = StdCommand::new("git")
            .silent()
            .args(["status", "--porcelain"])
            .current_dir(&local)
            .output()
            .expect("git status");
        assert!(
            String::from_utf8_lossy(&status.stdout).trim().is_empty(),
            "git status not clean after merge pull: {}",
            String::from_utf8_lossy(&status.stdout),
        );
    }

    #[tokio::test]
    async fn pre_merge_then_merge_pull_lands_combined_content() {
        skip_if_no_git!();
        // v0.2.95 R1: the subject is README.md, not README.md. README.md is a
        // RENDERED root file now — the reconcile resolves it before this leg —
        // so this test uses another user-editable path to pin the 3-way mechanics
        // it was written for (unchanged behaviour for every non-rendered file).
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Local: add an unrelated committed change to force a non-FF
        // pull. We touch a non-allowlisted file so it doesn't interact
        // with the pre-merge logic.
        std::fs::create_dir_all(local.join("vco_lib")).unwrap();
        std::fs::write(
            local.join("vco_lib").join("foo.py"),
            "def local_extra(): pass\n",
        )
        .unwrap();
        run_git(&local, &["add", "vco_lib/foo.py"]);
        run_git(
            &local,
            &["commit", "-m", "local: unrelated change forcing non-FF"],
        );

        // Upstream: change README.md.
        push_upstream_change(
            &seed,
            &local,
            "README.md",
            "# base\nLine A\nLine B\n\n## section B (from upstream)\nupstream paragraph\n",
        );
        // Local (uncommitted): change README.md non-overlappingly.
        write_local_mod(
            &local,
            "README.md",
            "## section A (from local)\nlocal paragraph\n# base\nLine A\nLine B\n",
        );

        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let outcomes = pre_merge_stage_and_commit(&local, &base, &theirs).await;

        let claude = outcomes
            .iter()
            .find(|o| o.path.as_path() == Path::new("README.md"))
            .expect("expected README.md outcome");
        assert!(
            matches!(claude.kind, MergeOutcomeKind::Merged { .. }),
            "expected Merged, got {:?}",
            claude.kind,
        );

        // Non-FF merge pull (matches `update_pipeline::merge_upstream`'s
        // invocation: --no-rebase --no-edit).
        let pull = StdCommand::new("git")
            .silent()
            .args(["pull", "--no-rebase", "--no-edit", "vco_upstream", "main"])
            .current_dir(&local)
            .output()
            .expect("git pull");
        assert!(
            pull.status.success(),
            "git pull (merge) FAILED: stderr={} stdout={}",
            String::from_utf8_lossy(&pull.stderr),
            String::from_utf8_lossy(&pull.stdout),
        );

        // Working tree must contain BOTH edits.
        let merged_text = std::fs::read_to_string(local.join("README.md")).unwrap();
        assert!(
            merged_text.contains("section A (from local)"),
            "post-pull content missing local: {}",
            merged_text,
        );
        assert!(
            merged_text.contains("section B (from upstream)"),
            "post-pull content missing upstream: {}",
            merged_text,
        );

        // git status must be clean.
        let status = StdCommand::new("git")
            .silent()
            .args(["status", "--porcelain"])
            .current_dir(&local)
            .output()
            .expect("git status");
        let status_text = String::from_utf8_lossy(&status.stdout);
        assert!(
            status_text.trim().is_empty(),
            "git status not clean after merge pull: {}",
            status_text,
        );
    }

    #[tokio::test]
    async fn pre_merge_conflict_then_pull_fails_as_expected_but_sidecar_exists() {
        skip_if_no_git!();
        // v0.2.95 R1: the subject is README.md, not README.md. README.md is a
        // RENDERED root file now — the reconcile resolves it before this leg —
        // so this test uses another user-editable path to pin the 3-way mechanics
        // it was written for (unchanged behaviour for every non-rendered file).
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Upstream + local both edit the SAME LINE of README.md →
        // forced 3-way conflict.
        push_upstream_change(
            &seed,
            &local,
            "README.md",
            "# base\nLine A (upstream wins)\nLine B\n",
        );
        let local_body = "# base\nLine A (local wins)\nLine B\n";
        write_local_mod(&local, "README.md", local_body);

        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let outcomes = pre_merge_stage_and_commit(&local, &base, &theirs).await;

        let claude = outcomes
            .iter()
            .find(|o| o.path.as_path() == Path::new("README.md"))
            .expect("expected README.md outcome");
        let sidecar_path = match &claude.kind {
            MergeOutcomeKind::PreservedWithUpstreamSidecar {
                upstream_sidecar_path,
                ..
            } => upstream_sidecar_path.clone(),
            other => panic!("expected sidecar outcome, got {:?}", other),
        };

        // Sidecar must exist with the upstream content.
        let sidecar = std::fs::read_to_string(&sidecar_path).unwrap();
        assert!(
            sidecar.contains("Line A (upstream wins)"),
            "sidecar missing upstream content: {}",
            sidecar,
        );
        // Local working-tree README.md must be unchanged.
        let local_now = std::fs::read_to_string(local.join("README.md")).unwrap();
        assert_eq!(local_now, local_body, "local content was modified");

        // No synthetic commit should land — sidecar paths are not
        // staged. The git log head must still be the original seed
        // commit (only one commit; clone seed = HEAD).
        let log_count = StdCommand::new("git")
            .silent()
            .args(["rev-list", "--count", "HEAD"])
            .current_dir(&local)
            .output()
            .expect("git rev-list");
        assert_eq!(
            String::from_utf8_lossy(&log_count.stdout).trim(),
            "1",
            "expected exactly 1 commit (no synthetic), got log: {}",
            String::from_utf8_lossy(&log_count.stdout),
        );

        // Now attempt git pull — it MUST fail (the working tree is
        // still dirty: local README.md still diverges from HEAD).
        // This is the expected behaviour; the B4 modal then surfaces
        // the conflict + the deferral entry (already on disk) tells
        // the user about the sidecar.
        let pull = StdCommand::new("git")
            .silent()
            .args(["pull", "--ff-only", "vco_upstream", "main"])
            .current_dir(&local)
            .output()
            .expect("git pull");
        assert!(
            !pull.status.success(),
            "git pull --ff-only unexpectedly succeeded with conflict on working tree: stdout={} stderr={}",
            String::from_utf8_lossy(&pull.stdout),
            String::from_utf8_lossy(&pull.stderr),
        );

        // Sidecar file must STILL exist after the failed pull.
        assert!(
            sidecar_path.exists(),
            "sidecar disappeared after failed pull: {}",
            sidecar_path.display(),
        );
    }

    // ----- v0.2.56: committed_divergence_merges_cleanly probe -----

    /// Commit a NEW local KG node (the universal 3rd-party scenario:
    /// Claude commits a knowledge node, advancing local HEAD past
    /// upstream) and push an UNRELATED upstream change. The probe must
    /// report the merge is conflict-free → caller auto-merges, no modal.
    #[tokio::test]
    async fn v0256_probe_reports_clean_for_committed_kg_node_vs_unrelated_upstream() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        // LOCAL: Claude commits a brand-new KG node (a real commit, not a
        // working-tree edit — this is what the pre-merge step is BLIND to).
        write_local_mod(
            &local,
            "knowledge/concepts/my-new-node.md",
            "# My New Node\nlearned something\n",
        );
        run_git(&local, &["add", "knowledge/concepts/my-new-node.md"]);
        run_git(&local, &["commit", "-m", "docs(kg): new node"]);

        // UPSTREAM: an unrelated source change (different file entirely).
        push_upstream_change(
            &seed,
            &local,
            "vco_lib/foo.py",
            "def base(): pass\ndef added_upstream(): pass\n",
        );

        // A bare --ff-only would now refuse (local HEAD diverged). But the
        // merge is trivially clean: probe must say so.
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let clean = committed_divergence_merges_cleanly(&local, &theirs)
            .await
            .expect("probe should not error");
        assert!(
            clean,
            "expected clean merge for committed KG node vs unrelated upstream change",
        );

        // Sanity: confirm --ff-only genuinely fails here (proves the probe
        // is solving a real non-FF, not a case git would FF anyway).
        let ff = StdCommand::new("git")
            .args(["merge-base", "--is-ancestor", "HEAD", &theirs])
            .current_dir(&local)
            .status()
            .expect("merge-base");
        assert!(
            !ff.success(),
            "test precondition: HEAD must NOT be an ancestor of upstream (i.e. non-FF)",
        );
    }

    /// Local and upstream edit the SAME line of the SAME file →
    /// genuine content conflict. The probe must report NOT clean so the
    /// caller keeps the modal for human resolution.
    #[tokio::test]
    async fn v0256_probe_reports_conflict_for_overlapping_edits() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        // LOCAL: commit an edit to line 2 of CLAUDE.md.
        write_local_mod(&local, "CLAUDE.md", "# base\nLine A (local edit)\nLine B\n");
        run_git(&local, &["add", "CLAUDE.md"]);
        run_git(&local, &["commit", "-m", "local edit"]);

        // UPSTREAM: edit the SAME line differently.
        push_upstream_change(
            &seed,
            &local,
            "CLAUDE.md",
            "# base\nLine A (upstream edit)\nLine B\n",
        );

        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let clean = committed_divergence_merges_cleanly(&local, &theirs)
            .await
            .expect("probe should not error");
        assert!(
            !clean,
            "expected CONFLICT (not clean) for overlapping same-line edits",
        );
    }

    // ───── v0.2.78 ITEM #0 — byte-identity classifier (F1 + F2) ─────

    /// F2 keystone: an UNTRACKED local file that is byte-identical to an
    /// incoming upstream-ADDED blob must classify as `identical` (safe to
    /// auto-remove so the merge brings in the tracked version). This is the
    /// exact shape of the live 2026-07-11 failure (stale vco_lib mirror files
    /// present locally untracked, identical to what 0.2.77 shipped).
    #[tokio::test]
    async fn v0278_untracked_collision_byte_identical_classifies_identical() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        // UPSTREAM adds a brand-new tracked file.
        let body = "def new_upstream_fn():\n    return 42\n";
        push_upstream_change(&seed, &local, "vco_lib/new_mod.py", body);

        // LOCAL has that SAME path present but UNTRACKED, byte-identical.
        write_local_mod(&local, "vco_lib/new_mod.py", body);

        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();

        // Helper-level assertions.
        assert!(
            upstream_added_paths(&local, &base, &theirs)
                .await
                .contains(&"vco_lib/new_mod.py".to_string()),
            "upstream_added_paths must include the new-in-release file",
        );
        assert!(
            list_untracked_files(&local)
                .await
                .contains(&"vco_lib/new_mod.py".to_string()),
            "the local copy must be seen as untracked",
        );
        assert!(
            local_matches_incoming_blob(&local, &theirs, "vco_lib/new_mod.py").await,
            "byte-identical local must match the incoming blob",
        );

        let c = classify_untracked_collisions(&local, &base, &theirs).await;
        assert_eq!(
            c.identical,
            vec!["vco_lib/new_mod.py".to_string()],
            "byte-identical untracked collision must classify as `identical`",
        );
        assert!(c.divergent.is_empty(), "no divergent collisions expected",);
    }

    /// F2: an UNTRACKED local file that DIFFERS from the incoming upstream
    /// blob must classify as `divergent` (never auto-removed; needs a
    /// keep-mine/take-upstream choice). Leave-alone half of the act/leave
    /// pair.
    #[tokio::test]
    async fn v0278_untracked_collision_divergent_classifies_divergent() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        push_upstream_change(
            &seed,
            &local,
            "vco_lib/new_mod.py",
            "def upstream_version():\n    return 1\n",
        );
        // LOCAL untracked copy with DIFFERENT content.
        write_local_mod(
            &local,
            "vco_lib/new_mod.py",
            "def my_local_hack():\n    return 999\n",
        );

        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();

        assert!(
            !local_matches_incoming_blob(&local, &theirs, "vco_lib/new_mod.py").await,
            "divergent local must NOT match the incoming blob",
        );
        let c = classify_untracked_collisions(&local, &base, &theirs).await;
        assert_eq!(
            c.divergent,
            vec!["vco_lib/new_mod.py".to_string()],
            "divergent untracked collision must classify as `divergent`",
        );
        assert!(c.identical.is_empty(), "no identical collisions expected",);
    }

    /// A file that is untracked locally but is NOT part of the upstream-added
    /// set (upstream didn't add it) is NOT a collision — must appear in
    /// neither bucket. Guards against over-eager removal of pure-local scratch
    /// (KG nodes, notes) that merely happens to be untracked.
    #[tokio::test]
    async fn v0278_untracked_non_collision_is_ignored() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        // UPSTREAM adds an unrelated file.
        push_upstream_change(&seed, &local, "vco_lib/added.py", "x = 1\n");
        // LOCAL untracked scratch that upstream never touched.
        write_local_mod(
            &local,
            "knowledge/concepts/my-scratch-note.md",
            "# scratch\npersonal\n",
        );

        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let c = classify_untracked_collisions(&local, &base, &theirs).await;
        assert!(
            c.identical.is_empty() && c.divergent.is_empty(),
            "a non-collision untracked file must not be classified as a collision \
             (identical={:?}, divergent={:?})",
            c.identical,
            c.divergent,
        );
    }

    // ───── v0.2.78 ITEM #0 (F1) — tracked byte-identical auto-restore ─────

    /// ACT: a TRACKED file locally modified to be byte-identical to what
    /// upstream changes it to is auto-restored (working-tree change discarded)
    /// and thereby DROPS from the pop-conflict-risk set → no modal. Data-safe:
    /// the discarded content equals the merge target.
    #[tokio::test]
    async fn v0278_f1_restores_byte_identical_tracked_mod() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        // UPSTREAM changes CLAUDE.md to a specific new content.
        let upstream_body = "# base\nLine A\nLine B\nLine C upstream\n";
        push_upstream_change(&seed, &local, "CLAUDE.md", upstream_body);

        // LOCAL modifies CLAUDE.md (uncommitted, tracked) to the EXACT same
        // bytes upstream will bring in.
        write_local_mod(&local, "CLAUDE.md", upstream_body);

        // Precondition: this file IS in the pop-conflict-risk set (tracked-mod
        // ∩ upstream-changed) → would force the modal without F1.
        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let risk_before = tracked_modified_overlapping_upstream(&local, &base, &theirs)
            .await
            .unwrap();
        assert!(
            risk_before.contains(&"CLAUDE.md".to_string()),
            "precondition: byte-identical tracked mod must start in the risk set",
        );

        // ACT.
        let restored = auto_restore_byte_identical_tracked_mods(&local, "main").await;
        assert_eq!(
            restored, 1,
            "the byte-identical tracked mod must be restored"
        );

        // The tree is now clean for CLAUDE.md → risk set no longer contains it.
        let risk_after = tracked_modified_overlapping_upstream(&local, &base, &theirs)
            .await
            .unwrap();
        assert!(
            !risk_after.contains(&"CLAUDE.md".to_string()),
            "after F1 restore, CLAUDE.md must no longer be a pop-conflict risk",
        );
    }

    /// LEAVE-ALONE: a TRACKED file locally modified to content that DIFFERS
    /// from the incoming upstream version is NOT restored (real divergence must
    /// keep forcing the modal). Data-safety: local edit preserved.
    #[tokio::test]
    async fn v0278_f1_leaves_divergent_tracked_mod_alone() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        push_upstream_change(&seed, &local, "CLAUDE.md", "# base\nLine A\nUPSTREAM\n");
        // LOCAL modifies the SAME file to DIFFERENT content.
        let my_edit = "# base\nLine A\nMY LOCAL EDIT\n";
        write_local_mod(&local, "CLAUDE.md", my_edit);

        let restored = auto_restore_byte_identical_tracked_mods(&local, "main").await;
        assert_eq!(restored, 0, "divergent tracked mod must NOT be restored");

        // Local edit preserved on disk.
        let on_disk = std::fs::read_to_string(local.join("CLAUDE.md")).unwrap();
        assert_eq!(
            on_disk, my_edit,
            "a divergent local edit must be left untouched (data-safety)",
        );

        // And it must STILL be in the risk set (modal still forced).
        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let risk = tracked_modified_overlapping_upstream(&local, &base, &theirs)
            .await
            .unwrap();
        assert!(
            risk.contains(&"CLAUDE.md".to_string()),
            "a divergent tracked mod must remain a pop-conflict risk",
        );
    }

    /// The probe must be STATELESS: a clean probe (and even a conflicting
    /// probe) must leave the working tree + index + HEAD untouched — no
    /// MERGE_HEAD, no staged changes. This is the whole reason we use
    /// `merge-tree --write-tree` instead of `git merge --no-commit`.
    #[tokio::test]
    async fn v0256_probe_is_stateless_no_working_tree_mutation() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        write_local_mod(&local, "knowledge/concepts/n.md", "# n\nbody\n");
        run_git(&local, &["add", "knowledge/concepts/n.md"]);
        run_git(&local, &["commit", "-m", "kg"]);
        push_upstream_change(&seed, &local, "vco_lib/bar.py", "x = 1\n");

        let head_before = StdCommand::new("git")
            .args(["rev-parse", "HEAD"])
            .current_dir(&local)
            .output()
            .unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let _ = committed_divergence_merges_cleanly(&local, &theirs)
            .await
            .unwrap();

        // HEAD unchanged.
        let head_after = StdCommand::new("git")
            .args(["rev-parse", "HEAD"])
            .current_dir(&local)
            .output()
            .unwrap();
        assert_eq!(
            head_before.stdout, head_after.stdout,
            "probe must not move HEAD",
        );
        // No merge in progress.
        assert!(
            !local.join(".git").join("MERGE_HEAD").exists(),
            "probe must not leave a MERGE_HEAD (it must be stateless)",
        );
        // Working tree + index clean (no staged/unstaged changes).
        let status = StdCommand::new("git")
            .args(["status", "--porcelain"])
            .current_dir(&local)
            .output()
            .unwrap();
        assert!(
            status.stdout.is_empty(),
            "probe must leave a clean working tree, got: {}",
            String::from_utf8_lossy(&status.stdout),
        );
    }

    /// End-to-end belt-and-suspenders: the shipped repo-root
    /// `.gitattributes` declares `knowledge/**/*.md merge=union`, a
    /// BUILT-IN driver that needs no `.git/config` registration. Prove a
    /// real `git merge` of append-divergent KG nodes resolves WITHOUT
    /// conflict markers and KEEPS BOTH additions. (This guards Defect B
    /// independently of the launcher Rust path.)
    #[tokio::test]
    async fn v0256_gitattributes_union_driver_merges_kg_appends_without_registration() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        // Ship the union driver in the LOCAL clone's .gitattributes
        // (mirrors the repo-root file we add in v0.2.56). NO
        // `git config merge.union.driver` — union is built-in.
        write_local_mod(&local, ".gitattributes", "knowledge/**/*.md merge=union\n");
        run_git(&local, &["add", ".gitattributes"]);
        run_git(&local, &["commit", "-m", "attrs"]);

        // Both sides APPEND a different line to the SAME existing KG file
        // (seed shipped knowledge/concepts/foo.md = "# foo\nstart\n").
        write_local_mod(
            &local,
            "knowledge/concepts/foo.md",
            "# foo\nstart\nLOCAL-NODE\n",
        );
        run_git(&local, &["add", "knowledge/concepts/foo.md"]);
        run_git(&local, &["commit", "-m", "local kg append"]);
        push_upstream_change(
            &seed,
            &local,
            "knowledge/concepts/foo.md",
            "# foo\nstart\nUPSTREAM-NODE\n",
        );

        // Real merge (the launcher's auto-merge path). Must succeed.
        let merge = StdCommand::new("git")
            .args(["merge", "--no-edit", "vco_upstream/main"])
            .current_dir(&local)
            .output()
            .expect("git merge");
        assert!(
            merge.status.success(),
            "union-driver merge must succeed: stdout={} stderr={}",
            String::from_utf8_lossy(&merge.stdout),
            String::from_utf8_lossy(&merge.stderr),
        );
        let merged = std::fs::read_to_string(local.join("knowledge/concepts/foo.md")).unwrap();
        assert!(
            merged.contains("LOCAL-NODE") && merged.contains("UPSTREAM-NODE"),
            "union merge must keep BOTH additions, got:\n{}",
            merged,
        );
        assert!(
            !merged.contains("<<<<<<<") && !merged.contains(">>>>>>>"),
            "union merge must NOT leave conflict markers, got:\n{}",
            merged,
        );
    }

    // ----- v0.2.58: tracked_modified_overlapping_upstream (precise gate) -----
    //
    // Replaces the v0.2.56 blunt `working_tree_is_clean` gate. The
    // auto-merge pop-conflict risk is ONLY `tracked-modified ∩
    // upstream-changed`; untracked files + tracked-modified-not-upstream-
    // changed are safe. These tests pin that contract.

    /// VCO_dev-shaped regression (the bug this fix exists for): MANY
    /// untracked files (user KG nodes + scratch) on a committed-divergent
    /// tree, upstream changed something ELSE → risk set EMPTY → safe to
    /// auto-merge. Under the old blunt gate this returned "dirty" → modal.
    #[tokio::test]
    async fn v0258_many_untracked_files_are_not_pop_conflict_risk() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        // Committed local divergence (a KG node) — the auto-merge case.
        write_local_mod(&local, "knowledge/concepts/mine.md", "# mine\n");
        run_git(&local, &["add", "knowledge/concepts/mine.md"]);
        run_git(&local, &["commit", "-m", "docs(kg): node"]);
        // Pile of UNTRACKED files (like 468 user KG nodes + scratch).
        for i in 0..20 {
            write_local_mod(
                &local,
                &format!("knowledge/concepts/untracked_{i}.md"),
                "# u\n",
            );
        }
        write_local_mod(&local, "scratch_output.txt", "junk\n");
        // Upstream changes an UNRELATED tracked file.
        push_upstream_change(
            &seed,
            &local,
            "vco_lib/foo.py",
            "def base(): pass\ndef up(): pass\n",
        );

        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let risk = tracked_modified_overlapping_upstream(&local, &base, &theirs)
            .await
            .unwrap();
        assert!(
            risk.is_empty(),
            "untracked files + a committed KG node must carry NO pop-conflict \
             risk (git stash skips untracked; the KG node is committed, not \
             working-tree-modified). got risk set: {:?}",
            risk,
        );
    }

    /// A tracked-modified file that upstream ALSO changed IS a pop-conflict
    /// risk → must appear in the set (so the caller bails to --ff-only/modal).
    #[tokio::test]
    async fn v0258_tracked_modified_overlapping_upstream_is_flagged() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        // Upstream changes vco_lib/foo.py (it exists in the seed).
        push_upstream_change(
            &seed,
            &local,
            "vco_lib/foo.py",
            "def base(): pass\ndef upstream(): pass\n",
        );
        // Locally leave an UNCOMMITTED (tracked) edit to the SAME file.
        write_local_mod(
            &local,
            "vco_lib/foo.py",
            "def base(): pass\ndef local_wip(): pass\n",
        );

        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let risk = tracked_modified_overlapping_upstream(&local, &base, &theirs)
            .await
            .unwrap();
        assert!(
            risk.iter().any(|p| p == "vco_lib/foo.py"),
            "a tracked file edited locally AND changed upstream MUST be flagged \
             as pop-conflict risk. got: {:?}",
            risk,
        );
    }

    /// A tracked-modified file upstream did NOT touch is NOT a risk (the
    /// autostash pop re-applies onto unchanged content → no conflict).
    #[tokio::test]
    async fn v0258_tracked_modified_not_upstream_changed_is_safe() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        // Upstream changes ONE file.
        push_upstream_change(
            &seed,
            &local,
            "vco_lib/foo.py",
            "def base(): pass\ndef up(): pass\n",
        );
        // Locally edit a DIFFERENT tracked file (CLAUDE.md exists in seed).
        write_local_mod(&local, "CLAUDE.md", "# base\nLine A\nLine B\nlocal edit\n");

        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let risk = tracked_modified_overlapping_upstream(&local, &base, &theirs)
            .await
            .unwrap();
        assert!(
            risk.is_empty(),
            "a tracked file edited locally but NOT changed upstream is safe \
             (no overlap). got risk set: {:?}",
            risk,
        );
    }

    /// CONCERN-2: a STAGED-only (`git add`, not committed) tracked file that
    /// upstream ALSO changed IS a pop-conflict risk (autostash stashes
    /// staged changes too) and must be flagged. Pins the parser's
    /// non-`?`/non-clean (X column) detection so a future refactor can't
    /// silently drop staged-only coverage.
    #[tokio::test]
    async fn v0258_staged_only_overlapping_upstream_is_flagged() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        push_upstream_change(
            &seed,
            &local,
            "vco_lib/foo.py",
            "def base(): pass\ndef up(): pass\n",
        );
        // Edit vco_lib/foo.py locally and STAGE it (git add) without committing.
        write_local_mod(
            &local,
            "vco_lib/foo.py",
            "def base(): pass\ndef staged_wip(): pass\n",
        );
        run_git(&local, &["add", "vco_lib/foo.py"]);

        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let risk = tracked_modified_overlapping_upstream(&local, &base, &theirs)
            .await
            .unwrap();
        assert!(
            risk.iter().any(|p| p == "vco_lib/foo.py"),
            "a STAGED-only tracked file changed upstream must be flagged (it \
             gets autostashed + can pop-conflict). got: {:?}",
            risk,
        );
    }

    // ----- v0.2.71 Piece 2: .gitignore clean-3way integration -----

    /// The user's EXACT reported case: a locally-modified tracked `.gitignore`
    /// that upstream ALSO changed (non-overlapping regions) must auto-merge via
    /// the A0 3-way fold — proving `.gitignore` (added to the allowlist in P2)
    /// now produces a `Merged` outcome, NOT a skip and NOT a conflict. Mirrors
    /// `pre_merge_clean_3way_merge_lands_in_working_tree` but for `.gitignore`.
    #[tokio::test]
    async fn pre_merge_gitignore_clean_3way_merge_folds() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Establish a base .gitignore that BOTH sides share at the merge-base
        // (the real-world case: forks inherit upstream's .gitignore). Use
        // enough lines that the start/end edits below land in well-separated
        // diff regions — a too-small file makes diff3 treat the whole thing as
        // one hunk and conflict. Push it upstream, then fast-forward `local` so
        // the base .gitignore is in local's HISTORY → it becomes the merge-base
        // content for the 3-way fold (without this, the merge-base lacks the
        // file, BASE reads empty, and both sides "add from nothing" → conflict).
        let base_ignore = "*.log\n*.tmp\n*.swp\n*.bak\n*.pyc\n";
        push_upstream_change(&seed, &local, ".gitignore", base_ignore);
        run_git(&local, &["pull", "--ff-only", "vco_upstream", "main"]);
        // Upstream APPENDS a rule at the END (separate region).
        push_upstream_change(
            &seed,
            &local,
            ".gitignore",
            "*.log\n*.tmp\n*.swp\n*.bak\n*.pyc\n.cache/\n",
        );
        // Local PREPENDS a different rule at the START (separate region) — git
        // merge-file folds non-overlapping start+end edits cleanly.
        write_local_mod(
            &local,
            ".gitignore",
            "node_modules/\n*.log\n*.tmp\n*.swp\n*.bak\n*.pyc\n",
        );

        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let outcomes = pre_merge_user_editable(&local, &base, &theirs, "main")
            .await
            .unwrap();

        let gitignore = outcomes
            .iter()
            .find(|o| o.path.as_path() == Path::new(".gitignore"))
            .expect("expected a .gitignore outcome (must NOT be skipped)");
        match &gitignore.kind {
            MergeOutcomeKind::Merged { .. } => {}
            other => panic!("expected Merged (clean 3-way fold), got {:?}", other),
        }
        // Working tree must contain BOTH the local prepend and upstream append.
        let merged = std::fs::read_to_string(local.join(".gitignore")).unwrap();
        assert!(
            merged.contains("node_modules/"),
            "merged .gitignore missing local rule: {}",
            merged
        );
        assert!(
            merged.contains(".cache/"),
            "merged .gitignore missing upstream rule: {}",
            merged
        );
    }

    /// v0.2.71 MED-2 (honest correction): the COMMON case the prior comment
    /// OVERSTATED — local appends an ignore rule at EOF AND upstream appends a
    /// DIFFERENT rule at EOF (an OVERLAPPING diff region). The A0 launcher path
    /// uses `git merge-file`, which does NOT consult `.gitattributes` drivers,
    /// so the repo-root `.gitignore merge=union` does NOT apply here: this
    /// CONFLICTS and A0 produces a `PreservedWithUpstreamSidecar` outcome (the
    /// upstream copy is written side-by-side + a deferral is emitted), NOT a
    /// clean `Merged` fold. The local working tree is left untouched (no data
    /// loss). The previous `.gitignore` test only proved the NON-overlapping
    /// (start+end) case folds; this proves the overlapping case does NOT — so
    /// the documented behaviour and the code agree.
    ///
    /// NOTE on union: a hand-run `git pull`/`git merge` WOULD union-fold this
    /// (those consult `.gitattributes`); the A0 `git merge-file` path does not.
    /// That asymmetry is exactly the accuracy point of MED-2.
    #[tokio::test]
    async fn pre_merge_gitignore_overlapping_append_conflicts() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Shared base .gitignore in BOTH histories (so the merge-base has the
        // file → BASE is non-empty for the 3-way). Push it upstream then
        // fast-forward local so it's the common ancestor content.
        let base_ignore = "*.log\n*.tmp\n*.swp\n*.bak\n*.pyc\n";
        push_upstream_change(&seed, &local, ".gitignore", base_ignore);
        run_git(&local, &["pull", "--ff-only", "vco_upstream", "main"]);

        // Upstream APPENDS its own rule at the END (the last region).
        push_upstream_change(
            &seed,
            &local,
            ".gitignore",
            "*.log\n*.tmp\n*.swp\n*.bak\n*.pyc\nupstream_rule/\n",
        );
        // Local ALSO appends a DIFFERENT rule at the SAME END region → the two
        // edits OVERLAP (both touch the trailing context after `*.pyc`), which
        // `git merge-file` cannot fold and marks as a conflict.
        let local_body = "*.log\n*.tmp\n*.swp\n*.bak\n*.pyc\nlocal_rule/\n";
        write_local_mod(&local, ".gitignore", local_body);

        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let outcomes = pre_merge_user_editable(&local, &base, &theirs, "main")
            .await
            .unwrap();

        let gitignore = outcomes
            .iter()
            .find(|o| o.path.as_path() == Path::new(".gitignore"))
            .expect("expected a .gitignore outcome (must NOT be skipped)");
        match &gitignore.kind {
            MergeOutcomeKind::PreservedWithUpstreamSidecar {
                upstream_sidecar_path,
                ..
            } => {
                // Sidecar must hold the UPSTREAM content (the rule git could
                // not fold into ours).
                let sidecar = std::fs::read_to_string(upstream_sidecar_path).unwrap();
                assert!(
                    sidecar.contains("upstream_rule/"),
                    "sidecar missing upstream content: {}",
                    sidecar
                );
            }
            other => panic!(
                "expected PreservedWithUpstreamSidecar (overlapping append is a \
                 conflict under merge-file; union would fold it but A0 does NOT), \
                 got {:?}",
                other
            ),
        }
        // The local working-tree .gitignore MUST be untouched — A0 never
        // clobbers OURS on a conflict (no data loss).
        let local_now = std::fs::read_to_string(local.join(".gitignore")).unwrap();
        assert_eq!(
            local_now, local_body,
            "local .gitignore was modified on a conflict — must stay OURS",
        );
        // And it must NOT have been silently union-folded (no upstream rule
        // merged into the local file).
        assert!(
            !local_now.contains("upstream_rule/"),
            "local .gitignore was union-folded — A0/merge-file must NOT do that, \
             got:\n{}",
            local_now,
        );
    }

    // ----- v0.2.71 BLOCKER-1: the ONE shared conflict classifier -----
    // (gates the destructive resync recovery on both update surfaces — the
    // project rule requires the destructive-decision branch to be tested.)

    #[test]
    fn is_pull_conflict_detects_merge_and_rebase_conflicts() {
        // git 2.34+ samples — these land on STDOUT, which is exactly why the
        // callers must feed combined stdout+stderr.
        assert!(is_pull_conflict(
            "CONFLICT (content): Merge conflict in .gitignore"
        ));
        assert!(is_pull_conflict(
            "Automatic merge failed; fix conflicts and then commit the result."
        ));
        assert!(is_pull_conflict(
            "error: could not apply abc123... Update README"
        ));
        assert!(is_pull_conflict(
            "Resolve all conflicts manually, mark them as resolved with"
        ));
    }

    #[test]
    fn is_pull_conflict_detects_dirty_tree_refusals() {
        assert!(is_pull_conflict(
            "error: Your local changes to the following files would be overwritten by merge:\n\t.gitignore\nPlease commit your changes or stash them before you merge."
        ));
        assert!(is_pull_conflict(
            "error: cannot rebase: You have unstaged changes."
        ));
        assert!(is_pull_conflict(
            "error: cannot pull with rebase: You have unstaged changes."
        ));
        assert!(is_pull_conflict(
            "error: Cannot merge with local modifications; please commit or stash them."
        ));
    }

    /// Git's report about the autostash says nothing about why the pull
    /// failed: it neither makes a conflict nor hides one, in any wording.
    #[test]
    fn is_pull_conflict_ignores_gits_autostash_report() {
        for report in crate::commands::update_autostash::tests::AUTOSTASH_REPORTS {
            let failed = format!("fatal: unable to write new index file\n{report}");
            assert!(!is_pull_conflict(&failed), "{failed}");
            let conflicted =
                format!("{report}\nCONFLICT (content): Merge conflict in update_autostash.rs");
            assert!(is_pull_conflict(&conflicted), "{conflicted}");
        }
    }

    #[test]
    fn is_pull_conflict_ignores_network_and_precondition_errors() {
        // The dangerous direction: a NON-conflict failure must NOT be classified
        // as a conflict (else a network blip would route to the conflict modal /
        // trigger a merge-abort on a tree with no merge in progress).
        assert!(!is_pull_conflict("fatal: not a git repository"));
        assert!(!is_pull_conflict("Could not resolve host: github.com"));
        assert!(!is_pull_conflict(""));
        assert!(!is_pull_conflict(
            "fatal: unable to access 'https://github.com/...': Failed to connect"
        ));
        assert!(!is_pull_conflict("error: Permission denied (publickey)."));
        // "Already up to date." is success wording, never a conflict.
        assert!(!is_pull_conflict("Already up to date."));
    }

    // ----- v0.2.93: merge-in-progress refusal classifier + fs probe -----

    /// The EXACT git 2.43 stderr from the field incident (2026-09-07): the
    /// second "Merge upstream" click after a launcher restart. Red-proof: with
    /// the classifier reverted this text is nothing to `is_pull_conflict`
    /// either, i.e. it falls through to the generic toast — the incident.
    #[test]
    fn merge_in_progress_refusal_classifies_the_field_incident_text_verbatim() {
        let field = "fatal: You have not concluded your merge (MERGE_HEAD exists).\n\
                     hint: Please, commit your changes before you merge.";
        assert!(is_merge_in_progress_refusal(field));
        // Documents WHY a separate classifier was needed: the older one does
        // not see this text as a conflict (no "conflict", and the hint's
        // wording is "Please, commit … before you merge", not "or stash").
        assert!(
            !is_pull_conflict(field),
            "if this ever starts matching, the pre-classifier ordering in the \
             callers still holds but the rationale comment is stale — update it"
        );
    }

    #[test]
    fn merge_in_progress_refusal_classifies_unmerged_index_and_rebase_shapes() {
        assert!(is_merge_in_progress_refusal(
            "error: Pulling is not possible because you have unmerged files.\n\
             hint: Fix them up in the work tree, and then use 'git add/rm <file>'\n\
             hint: as appropriate to mark resolution and make a commit.\n\
             fatal: Exiting because of an unresolved conflict."
        ));
        assert!(is_merge_in_progress_refusal(
            "error: you need to resolve your current index first"
        ));
        assert!(is_merge_in_progress_refusal(
            "fatal: It seems that there is already a rebase-merge directory, and\n\
             I wonder if you are in the middle of another rebase.  If that is the\n\
             case, please try\n\tgit rebase (--continue | --abort | --skip)"
        ));
        assert!(is_merge_in_progress_refusal(
            "fatal: It looks like 'git am' is in progress. Cannot rebase."
        ));
        // NIT-6: `git status` wording is NOT a refusal — a hook echoing status
        // into the pull output must not trip the classifier.
        assert!(!is_merge_in_progress_refusal(
            "rebase in progress; onto 1234abc"
        ));
        assert!(!is_merge_in_progress_refusal(
            "interactive rebase in progress; onto 1234abc\nLast command done (1 command done):"
        ));
        // Case-insensitive like its siblings.
        assert!(is_merge_in_progress_refusal(
            "FATAL: YOU HAVE NOT CONCLUDED YOUR MERGE (MERGE_HEAD EXISTS)."
        ));
    }

    /// The dangerous direction. The dirty-tree refusal ("please commit your
    /// changes OR STASH them") is the one `is_pull_conflict` owns and it must
    /// NOT be mistaken for a stalled merge: routing it here would write a
    /// resume sentinel for a merge that never started.
    #[test]
    fn merge_in_progress_refusal_ignores_dirty_tree_conflict_and_network_errors() {
        assert!(!is_merge_in_progress_refusal(
            "error: Your local changes to the following files would be overwritten by merge:\n\
             \t.gitignore\nPlease commit your changes or stash them before you merge."
        ));
        assert!(!is_merge_in_progress_refusal(
            "please commit your changes or stash them"
        ));
        assert!(!is_merge_in_progress_refusal(
            "CONFLICT (content): Merge conflict in CLAUDE.md\n\
             Automatic merge failed; fix conflicts and then commit the result."
        ));
        // git saying the OPPOSITE — a `merge --abort` with nothing to abort.
        assert!(!is_merge_in_progress_refusal(
            "fatal: There is no merge in progress (MERGE_HEAD missing)."
        ));
        assert!(!is_merge_in_progress_refusal("fatal: not a git repository"));
        assert!(!is_merge_in_progress_refusal(
            "Could not resolve host: github.com"
        ));
        assert!(!is_merge_in_progress_refusal("Already up to date."));
        assert!(!is_merge_in_progress_refusal(""));
    }

    /// The filesystem probe: one home for the three-path `.git` check. Both
    /// legs (act = Some, leave-alone = None) per the project rule.
    #[test]
    fn merge_or_rebase_in_progress_reads_the_git_state_dir() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let root = tmp.path();
        let git_dir = root.join(".git");
        std::fs::create_dir_all(&git_dir).unwrap();

        assert_eq!(merge_or_rebase_in_progress(root), None, "clean clone");

        std::fs::write(git_dir.join("MERGE_HEAD"), "abc\n").unwrap();
        assert_eq!(merge_or_rebase_in_progress(root), Some("merge"));
        std::fs::remove_file(git_dir.join("MERGE_HEAD")).unwrap();

        std::fs::create_dir_all(git_dir.join("rebase-merge")).unwrap();
        assert_eq!(merge_or_rebase_in_progress(root), Some("rebase"));
        std::fs::remove_dir_all(git_dir.join("rebase-merge")).unwrap();

        std::fs::create_dir_all(git_dir.join("rebase-apply")).unwrap();
        assert_eq!(merge_or_rebase_in_progress(root), Some("rebase"));
        std::fs::remove_dir_all(git_dir.join("rebase-apply")).unwrap();

        assert_eq!(merge_or_rebase_in_progress(root), None, "state cleared");
        // No `.git` at all (not a clone) is also "nothing in progress".
        assert_eq!(merge_or_rebase_in_progress(&root.join("nope")), None);
    }

    // ----- v0.2.88 (F2-followup): untracked-overwrite abort parser -----

    /// The EXACT field stderr from the live failed update (verbatim event).
    /// This is the load-bearing regression fixture — the parser MUST extract all
    /// three colliding paths from it, and the pre-fix path (conflict flow +
    /// `collect_conflicted_files`) yielded an EMPTY list, which is what the whole
    /// fix exists to correct.
    const FIELD_STDERR: &str = "error: The following untracked working tree files would be overwritten by merge:\n\tdocs/VCT_MODULE_MANIFEST_SPEC.md\n\ttests/test_dual_write_chunk_budget.py\n\ttests/test_wpr_arctic_num_ctx_batch_isolation.py\nPlease move or remove them before you merge.\nAborting\nMerge with strategy ort failed.\nApplied autostash.\n";

    #[test]
    fn untracked_overwrite_abort_is_classified() {
        assert!(is_untracked_overwrite_abort(FIELD_STDERR));
        // checkout variant
        assert!(is_untracked_overwrite_abort(
            "error: The following untracked working tree files would be overwritten by checkout:\n\tfoo.py\nPlease move or remove them before you switch branches.\nAborting"
        ));
        // NOT a tracked-modified refusal (that stays with is_pull_conflict).
        assert!(!is_untracked_overwrite_abort(
            "error: Your local changes to the following files would be overwritten by merge:\n\t.gitignore\nPlease commit your changes or stash them before you merge."
        ));
        assert!(!is_untracked_overwrite_abort(""));
        assert!(!is_untracked_overwrite_abort("fatal: not a git repository"));
    }

    #[test]
    fn parse_untracked_overwrite_files_extracts_field_paths() {
        let files = parse_untracked_overwrite_files(FIELD_STDERR);
        assert_eq!(
            files,
            vec![
                "docs/VCT_MODULE_MANIFEST_SPEC.md".to_string(),
                "tests/test_dual_write_chunk_budget.py".to_string(),
                "tests/test_wpr_arctic_num_ctx_batch_isolation.py".to_string(),
            ],
            "parser must extract exactly the three colliding paths from the field stderr",
        );
    }

    #[test]
    fn parse_untracked_overwrite_files_handles_checkout_variant() {
        let checkout = "error: The following untracked working tree files would be overwritten by checkout:\n\ta/one.py\n\tb/two.py\nPlease move or remove them before you switch branches.\nAborting\n";
        let files = parse_untracked_overwrite_files(checkout);
        assert_eq!(files, vec!["a/one.py".to_string(), "b/two.py".to_string()]);
    }

    #[test]
    fn parse_untracked_overwrite_files_empty_when_no_header() {
        // A stderr with no untracked-overwrite header → empty (conservative:
        // caller falls back to raw-error path).
        assert!(parse_untracked_overwrite_files("").is_empty());
        assert!(parse_untracked_overwrite_files("fatal: unable to access remote").is_empty());
        // Even a tracked-modified refusal (different shape) yields nothing — its
        // paths belong to the dirty-tree flow, not the untracked-collision flow.
        assert!(parse_untracked_overwrite_files(
            "error: Your local changes to the following files would be overwritten by merge:\n\t.gitignore\nPlease commit your changes or stash them before you merge."
        )
        .is_empty());
    }

    #[test]
    fn parse_untracked_overwrite_files_missing_trailer_stops_at_non_tab() {
        // Tolerate a missing "Please move or remove" trailer: collect tab lines
        // until the first non-tab, non-blank line.
        let s = "error: The following untracked working tree files would be overwritten by merge:\n\tone.py\n\ttwo.py\nAborting\n";
        let files = parse_untracked_overwrite_files(s);
        assert_eq!(files, vec!["one.py".to_string(), "two.py".to_string()]);
    }

    // ----- v0.2.71 Piece 3: PullPlan + shared decision -----

    #[test]
    fn pull_args_returns_exact_vectors_per_variant() {
        let remote = "vco_upstream";
        let branch = "main";

        assert_eq!(
            PullPlan::FfOnly.pull_args(remote, branch),
            vec!["pull", "--ff-only", "vco_upstream", "main"],
        );
        assert_eq!(
            PullPlan::RealMerge.pull_args(remote, branch),
            vec![
                "pull",
                "--no-rebase",
                "--no-edit",
                "--autostash",
                "vco_upstream",
                "main"
            ],
        );
        assert_eq!(
            PullPlan::RebaseAutostash.pull_args(remote, branch),
            vec![
                "pull",
                "--rebase",
                "--autostash",
                "--no-edit",
                "vco_upstream",
                "main"
            ],
        );
    }

    /// Commit a local-only change in the clone (creates COMMITTED divergence
    /// from upstream — the KG-node-commit case the RealMerge arm targets).
    fn commit_local_change(local: &Path, file: &str, body: &str) {
        write_local_mod(local, file, body);
        run_git(local, &["add", file]);
        run_git(local, &["commit", "-m", "local commit"]);
    }

    /// Re-fetch upstream so vco_upstream/<branch> reflects the latest push.
    fn refetch_upstream(local: &Path) {
        run_git(local, &["fetch", "vco_upstream"]);
    }

    /// pre_merge_committed=true → RebaseAutostash, regardless of repo state
    /// (the A0 rebase arm owns the advanced HEAD).
    #[tokio::test]
    async fn resolve_plan_pre_merge_committed_is_rebase() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let plan = resolve_divergence_pull_plan(&local, "main", true, false).await;
        assert_eq!(plan, PullPlan::RebaseAutostash);
    }

    /// Committed-clean divergence (local committed a NEW file upstream never
    /// touched) + empty pop-risk → RealMerge.
    #[tokio::test]
    async fn resolve_plan_committed_clean_divergence_is_real_merge() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Upstream advances on an UNRELATED file (so HEAD..theirs is non-empty
        // → not a fast-forward; a real merge is needed).
        push_upstream_change(&seed, &local, "vco_lib/foo.py", "def upstream(): pass\n");
        // Local commits a brand-new KG node upstream never touched → clean
        // merge, no overlap, no dirty tree.
        commit_local_change(
            &local,
            "knowledge/concepts/new_node.md",
            "# new local node\n",
        );
        refetch_upstream(&local);

        let plan = resolve_divergence_pull_plan(&local, "main", false, false).await;
        assert_eq!(
            plan,
            PullPlan::RealMerge,
            "conflict-free committed divergence with empty pop-risk must RealMerge"
        );
    }

    /// Pop-risk NON-empty (a tracked file is BOTH locally-modified AND
    /// upstream-changed) → FfOnly (never --autostash over a real overlap).
    #[tokio::test]
    async fn resolve_plan_pop_conflict_risk_is_ff_only() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Upstream changes vco_lib/foo.py.
        push_upstream_change(&seed, &local, "vco_lib/foo.py", "def upstream(): pass\n");
        // Local modifies the SAME tracked file (uncommitted) → in the
        // tracked-modified ∩ upstream-changed risk set.
        write_local_mod(&local, "vco_lib/foo.py", "def local_wip(): pass\n");

        let plan = resolve_divergence_pull_plan(&local, "main", false, false).await;
        assert_eq!(
            plan,
            PullPlan::FfOnly,
            "a tracked file both locally-modified and upstream-changed is a \
             pop-conflict risk → keep --ff-only"
        );
    }

    /// merge-tree reports a CONFLICT (local committed an overlapping edit to
    /// the same lines upstream changed) → FfOnly (modal surfaces on non-FF).
    #[tokio::test]
    async fn resolve_plan_merge_tree_conflict_is_ff_only() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Upstream rewrites CLAUDE.md line.
        push_upstream_change(
            &seed,
            &local,
            "CLAUDE.md",
            "# base\nUPSTREAM EDIT\nLine B\n",
        );
        // Local COMMITS a conflicting edit to the SAME line (clean tree, but
        // committed divergence that merge-tree will flag as conflicting).
        commit_local_change(&local, "CLAUDE.md", "# base\nLOCAL EDIT\nLine B\n");
        refetch_upstream(&local);

        let plan = resolve_divergence_pull_plan(&local, "main", false, false).await;
        assert_eq!(
            plan,
            PullPlan::FfOnly,
            "a genuine merge-tree conflict must keep --ff-only so the modal surfaces"
        );
    }

    /// Upstream tip unresolvable (no `vco_upstream` remote / never fetched) →
    /// FfOnly (conservative; the bare pull surfaces the real error).
    #[tokio::test]
    async fn resolve_plan_theirs_unresolvable_is_ff_only() {
        skip_if_no_git!();
        // A fresh repo with NO vco_upstream remote at all → compute_theirs_sha
        // returns Ok(None) (rev-parse fails) → FfOnly.
        let tmp = tempfile::tempdir().expect("tempdir");
        let repo = tmp.path().join("solo");
        std::fs::create_dir_all(&repo).unwrap();
        run_git(&repo, &["init", "--initial-branch=main"]);
        run_git(&repo, &["config", "user.email", "test@example.com"]);
        run_git(&repo, &["config", "user.name", "Test"]);
        std::fs::write(repo.join("CLAUDE.md"), "# base\n").unwrap();
        run_git(&repo, &["add", "."]);
        run_git(&repo, &["commit", "-m", "seed"]);

        let plan = resolve_divergence_pull_plan(&repo, "main", false, false).await;
        assert_eq!(
            plan,
            PullPlan::FfOnly,
            "unresolvable upstream tip must fall back to --ff-only"
        );
    }

    /// Clean COMMITTED divergence (the encouraged "your Claude committed a KG
    /// node" case) must fold via `RealMerge` rather than surfacing a modal.
    /// Pre-v0.2.71 only installer.rs had the probe; self_update.rs did a blind
    /// `--ff-only` and offered a hard reset on any divergence.
    ///
    /// REPLACES `resolve_plan_anti_drift_both_surfaces_agree` (v0.2.95 phase 2).
    /// That test called `resolve_divergence_pull_plan(&local, "main", false,
    /// false)` TWICE with identical arguments and asserted the two results
    /// equal — `f(x) == f(x)`, which cannot fail and so could not detect the
    /// drift it was named for. Worse, its own doc said the surfaces differ on
    /// `pre_merge_committed`, so the one axis it claimed to guard was the one
    /// axis both calls pinned to `false`.
    ///
    /// The real anti-drift assertion now lives where it can fail:
    /// `update_pipeline::tests::both_surfaces_render_the_same_pipeline_error_into_their_own_payload`
    /// drives the shared pipeline to a real divergence and renders the ONE
    /// resulting error through BOTH surfaces' serialisers. What survives here
    /// is this test's second, genuinely meaningful assertion.
    #[tokio::test]
    async fn resolve_plan_clean_committed_divergence_folds_via_real_merge() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        push_upstream_change(&seed, &local, "vco_lib/foo.py", "def upstream(): pass\n");
        commit_local_change(&local, "knowledge/concepts/drift_node.md", "# node\n");
        refetch_upstream(&local);

        // Both surfaces reach this with `pre_merge_committed=false`: the
        // installer surface when its A0 pre-merge synthesised no commit (the
        // common committed-KG-divergence case), the launcher surface always,
        // because the A0 step is not on its path.
        let plan = resolve_divergence_pull_plan(&local, "main", false, false).await;
        assert_eq!(
            plan,
            PullPlan::RealMerge,
            "clean committed divergence should fold via RealMerge, not surface a modal"
        );
    }

    // ───── v0.2.79 §A — pop-probe hardening ─────
    //
    // These tests pin the new behaviour: a NON-EMPTY pop-conflict-risk set no
    // longer short-circuits to FfOnly — the plan pop-probes whether the
    // `--autostash` POP would actually conflict, and RealMerges when it wouldn't.
    // They reuse init_repo_pair / push_upstream_change / write_local_mod.

    /// FAILING-FIRST (i): a tracked file locally-modified (uncommitted) in a
    /// region that DOESN'T overlap upstream's change is BOTH tracked-modified
    /// AND upstream-changed → in the risk set. Pre-v0.2.79 this returned FfOnly
    /// (modal) immediately. The pop-probe shows the POP merges cleanly →
    /// RealMerge. Fails on the pre-change code (which never pop-probed).
    #[tokio::test]
    async fn resolve_plan_dirty_but_pop_clean_is_real_merge() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Upstream edits the FIRST line of CLAUDE.md (base is "# base\nLine A\nLine B\n").
        push_upstream_change(
            &seed,
            &local,
            "CLAUDE.md",
            "# base UPSTREAM\nLine A\nLine B\n",
        );
        // Local edits a DIFFERENT, non-overlapping line (Line B) — uncommitted.
        // Same file → tracked-modified ∩ upstream-changed → NON-EMPTY risk set,
        // but the 3-way POP folds cleanly (disjoint regions).
        write_local_mod(&local, "CLAUDE.md", "# base\nLine A\nLine B LOCAL\n");

        let plan = resolve_divergence_pull_plan(&local, "main", false, false).await;
        assert_eq!(
            plan,
            PullPlan::RealMerge,
            "a tracked file locally-modified in a NON-overlapping region (pop-probes \
             clean) must RealMerge, NOT bail to the modal (v0.2.79 §A). This FAILS \
             on the pre-pop-probe code, which returned FfOnly for any non-empty risk set."
        );
    }

    /// (ii) dirty-AND-pop-conflicts: local edits the SAME line upstream changed
    /// (uncommitted) → the POP would conflict → FfOnly (modal preserved).
    #[tokio::test]
    async fn resolve_plan_dirty_and_pop_conflicts_is_ff_only() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Upstream rewrites Line A.
        push_upstream_change(
            &seed,
            &local,
            "CLAUDE.md",
            "# base\nLine A UPSTREAM\nLine B\n",
        );
        // Local rewrites the SAME line differently (uncommitted) → real POP conflict.
        write_local_mod(&local, "CLAUDE.md", "# base\nLine A LOCAL\nLine B\n");

        let plan = resolve_divergence_pull_plan(&local, "main", false, false).await;
        assert_eq!(
            plan,
            PullPlan::FfOnly,
            "an overlapping same-line local+upstream edit pop-probes CONFLICT → \
             keep --ff-only so the modal surfaces"
        );
    }

    /// (iii) byte-identical F1 fast-path → RealMerge. F1
    /// (auto_restore_byte_identical_tracked_mods) discards a tracked mod whose
    /// working bytes == the incoming blob BEFORE resolve_divergence_pull_plan.
    /// After F1 the tree is clean for that path, so the risk set is empty and
    /// the plan RealMerges. This composes with the pop-probe (A.4): F1 shrinks
    /// the risk set; the probe never sees the F1-restored file.
    #[tokio::test]
    async fn resolve_plan_byte_identical_f1_fastpath_is_real_merge() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Upstream changes CLAUDE.md to a specific new content.
        let incoming = "# base\nLine A\nLine B\nUPSTREAM ADDED\n";
        push_upstream_change(&seed, &local, "CLAUDE.md", incoming);
        // Local working tree happens to hold the EXACT incoming bytes (uncommitted)
        // — e.g. the user already pulled these via a previous build. F1 must
        // restore it (byte-identical) so it drops out of the risk set.
        write_local_mod(&local, "CLAUDE.md", incoming);

        // Run F1 exactly as both update surfaces do, BEFORE the plan.
        let restored = auto_restore_byte_identical_tracked_mods(&local, "main").await;
        assert_eq!(
            restored, 1,
            "F1 must restore the byte-identical tracked mod"
        );

        let plan = resolve_divergence_pull_plan(&local, "main", false, false).await;
        assert_eq!(
            plan,
            PullPlan::RealMerge,
            "after F1 discards the byte-identical mod, the tree is clean for that \
             path → empty risk set → RealMerge"
        );
    }

    /// (iv) REGRESSION GUARD: clean tree, non-FF, committed KG divergence,
    /// merge-tree clean, EMPTY risk set → RealMerge (the normal 3rd-party
    /// download-user case). Proves the pop-probe change didn't break the
    /// common path (this is the pre-v0.2.79 RealMerge case, must stay RealMerge).
    #[tokio::test]
    async fn resolve_plan_clean_tree_non_ff_merge_tree_clean_is_real_merge() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Upstream advances an unrelated tracked file (non-FF for local).
        push_upstream_change(
            &seed,
            &local,
            "vco_lib/foo.py",
            "def base(): pass\ndef up(): pass\n",
        );
        // Local COMMITS a brand-new KG node upstream never touched (clean tree).
        commit_local_change(&local, "knowledge/concepts/kguser.md", "# kg\nnode\n");
        refetch_upstream(&local);

        let plan = resolve_divergence_pull_plan(&local, "main", false, false).await;
        assert_eq!(
            plan,
            PullPlan::RealMerge,
            "clean tree + non-FF committed KG divergence with empty risk set must \
             still RealMerge (regression guard for the common download-user case)"
        );
    }

    /// (v) A.2 modify/delete: upstream DELETES a file that is locally-modified
    /// (uncommitted) in the working tree. merge-tree merges cleanly (deletes
    /// it), so the file is ABSENT from the merged tree → the A.2 tree-op guard
    /// classifies it CONFLICT (modify/delete) DIRECTLY → FfOnly.
    #[tokio::test]
    async fn resolve_plan_modify_delete_is_ff_only() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Upstream DELETES vco_lib/foo.py (it exists in the seed at merge-base).
        std::fs::remove_file(seed.join("vco_lib/foo.py")).unwrap();
        run_git(&seed, &["rm", "vco_lib/foo.py"]);
        run_git(&seed, &["commit", "-m", "upstream deletes foo.py"]);
        run_git(&seed, &["push", "origin", "main"]);
        run_git(&local, &["fetch", "vco_upstream"]);
        // Local MODIFIES the same file (uncommitted) → tracked-modified ∩
        // upstream-changed (delete counts as a change) → risk set.
        write_local_mod(
            &local,
            "vco_lib/foo.py",
            "def base(): pass\ndef local_wip(): pass\n",
        );

        let plan = resolve_divergence_pull_plan(&local, "main", false, false).await;
        assert_eq!(
            plan,
            PullPlan::FfOnly,
            "upstream-delete of a locally-modified file is a modify/delete conflict \
             (A.2 tree-op guard) → keep --ff-only"
        );
    }

    /// (v-bis) Direct A.2 tree-op guard unit: pop_probe_file returns Conflict
    /// when the file is deleted-by-merge (absent from the merged tree), WITHOUT
    /// feeding an empty side to merge-file. Pins the guard as DECIDED, not
    /// incidental (the review's A.2 concern).
    #[tokio::test]
    async fn pop_probe_file_modify_delete_is_conflict_via_tree_op_guard() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        std::fs::remove_file(seed.join("vco_lib/foo.py")).unwrap();
        run_git(&seed, &["rm", "vco_lib/foo.py"]);
        run_git(&seed, &["commit", "-m", "delete"]);
        run_git(&seed, &["push", "origin", "main"]);
        run_git(&local, &["fetch", "vco_upstream"]);
        write_local_mod(&local, "vco_lib/foo.py", "def base(): pass\nlocal\n");

        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let merged_oid = committed_divergence_merged_tree_oid(&local, &theirs)
            .await
            .unwrap()
            .expect("delete merges cleanly → Some(oid)");
        // The merged tree lacks vco_lib/foo.py → tree-op guard → Conflict.
        let probe = pop_probe_file(&local, "HEAD", &merged_oid, "vco_lib/foo.py").await;
        assert_eq!(
            probe,
            PopProbe::Conflict,
            "a deleted-by-merge file must be Conflict via the A.2 tree-op guard"
        );
    }

    /// (vi) A.3 BACKSTOP: the pop-probe is line-based and CAN false-CLEAN on a
    /// tree-aware divergence the real merge-ort pop would conflict on. We can't
    /// easily construct such a case in a unit test AND drive the full pull, so
    /// we assert the two load-bearing halves of the safety argument:
    ///   (a) the probe returns Clean for a non-overlapping content edit (the
    ///       optimisation works), AND
    ///   (b) the post-pull autostash-pop BACKSTOP exists on both surfaces
    ///       (installer.rs + self_update.rs) as the safety net of record — pinned
    ///       by a source-presence assertion so a future refactor that removes it
    ///       trips this test (the probe's false-CLEANs would then become silent).
    #[tokio::test]
    async fn resolve_plan_pop_probe_clean_and_backstop_is_present() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // (a) probe returns Clean for a non-overlapping edit.
        push_upstream_change(&seed, &local, "CLAUDE.md", "# base UP\nLine A\nLine B\n");
        write_local_mod(&local, "CLAUDE.md", "# base\nLine A\nLine B LOCAL\n");
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let merged_oid = committed_divergence_merged_tree_oid(&local, &theirs)
            .await
            .unwrap()
            .expect("non-overlapping edits merge cleanly");
        assert_eq!(
            pop_probe_file(&local, "HEAD", &merged_oid, "CLAUDE.md").await,
            PopProbe::Clean,
            "non-overlapping content edit must pop-probe Clean (the optimisation)"
        );

        // (b) the post-pull backstop is the safety net of record — assert the
        // ONE update pipeline (v0.2.100 WP-03b: `update_pipeline.rs`, which
        // replaced the per-surface pulls in installer.rs / self_update.rs)
        // still detects a conflicted autostash-pop after an exit-0 pull and
        // routes it to the pop deferral. Scanned on CODE ONLY (comments and
        // string literals blanked by the update_run allowlist scanner), so a
        // name surviving in a comment cannot satisfy it.
        let manifest_dir = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
        let code_only = crate::commands::update_run::tests::code_only;
        let pipeline_src = code_only(
            &std::fs::read_to_string(manifest_dir.join("src/commands/update_pipeline.rs")).unwrap(),
        );
        let installer_src = code_only(
            &std::fs::read_to_string(manifest_dir.join("src/commands/installer.rs")).unwrap(),
        );
        assert!(
            installer_src.contains("fn collect_conflicted_files("),
            "installer.rs must keep the unmerged-index reader the backstop uses"
        );
        for needle in [
            "collect_conflicted_files(&install_path)",
            "let pop_conflict_after_success = operation_concluded(&install_path);",
            "= stopped_on_pop_conflict(",
        ] {
            assert!(
                pipeline_src.contains(needle),
                "update_pipeline.rs must retain the post-pull autostash-pop conflict \
                 backstop (A.3 safety net of record for pop-probe false-CLEANs): \
                 `{needle}` missing from code"
            );
        }
    }

    /// (vii) A.6 dist-binary allowlist: a dirtied `launcher/dist/**` file is
    /// EXCLUDED from the risk set before probing (install.py regenerates it
    /// post-merge) → no modal. A dirtied NON-dist binary is NOT excluded and a
    /// binary 3-way Errs → conservative Conflict → modal.
    #[tokio::test]
    async fn resolve_plan_dirtied_dist_binary_no_modal_nondist_binary_modal() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Seed a tracked dist binary AND a tracked non-dist binary at the base,
        // then have upstream change BOTH (so both are upstream-changed), and
        // dirty BOTH locally with divergent BINARY content.
        let dist_rel = "launcher/dist/vct-launcher";
        let nondist_rel = "assets/blob.bin";
        // base versions (committed via seed → push).
        std::fs::create_dir_all(seed.join("launcher/dist")).unwrap();
        std::fs::create_dir_all(seed.join("assets")).unwrap();
        std::fs::write(seed.join(dist_rel), b"\x00BINbase\x00").unwrap();
        std::fs::write(seed.join(nondist_rel), b"\x00BLOBbase\x00").unwrap();
        run_git(&seed, &["add", "."]);
        run_git(&seed, &["commit", "-m", "seed binaries"]);
        run_git(&seed, &["push", "origin", "main"]);
        run_git(&local, &["fetch", "vco_upstream"]);
        run_git(&local, &["merge", "--ff-only", "vco_upstream/main"]);

        // Upstream changes BOTH binaries.
        std::fs::write(seed.join(dist_rel), b"\x00BINupstream\x00").unwrap();
        std::fs::write(seed.join(nondist_rel), b"\x00BLOBupstream\x00").unwrap();
        run_git(&seed, &["add", "."]);
        run_git(&seed, &["commit", "-m", "upstream binaries"]);
        run_git(&seed, &["push", "origin", "main"]);
        run_git(&local, &["fetch", "vco_upstream"]);

        // --- Case A: ONLY the dist binary is dirtied locally → excluded → the
        // risk set becomes empty after exclusion → RealMerge (no modal).
        write_local_mod(&local, dist_rel, "\x00BINlocal\x00");
        let plan_dist = resolve_divergence_pull_plan(&local, "main", false, false).await;
        assert_eq!(
            plan_dist,
            PullPlan::RealMerge,
            "a dirtied launcher/dist/** binary is regenerated by install.py post-merge \
             → excluded from the risk set → no modal (A.6)"
        );

        // --- Case B: also dirty the NON-dist binary → NOT excluded → binary
        // 3-way Errs → conservative Conflict → FfOnly (modal).
        write_local_mod(&local, nondist_rel, "\x00BLOBlocal\x00");
        let plan_nondist = resolve_divergence_pull_plan(&local, "main", false, false).await;
        assert_eq!(
            plan_nondist,
            PullPlan::FfOnly,
            "a dirtied NON-dist binary is not excluded; a binary 3-way can't prove \
             clean → conservative Conflict → modal (A.6 tight scope)"
        );
    }

    /// A.6 unit: the dist-binary exclusion predicate matches launcher/dist paths
    /// (incl. Windows separators) and NOT arbitrary binaries.
    #[test]
    fn dist_binary_exclude_predicate_is_tightly_scoped() {
        assert!(is_dist_binary_excluded("launcher/dist/vct-launcher"));
        assert!(is_dist_binary_excluded("launcher/dist/nested/vct-hub"));
        assert!(is_dist_binary_excluded("launcher\\dist\\vct-updater")); // Windows sep
                                                                         // NOT excluded — tight scope (not a broad *bin* / *.wasm glob).
        assert!(!is_dist_binary_excluded("assets/blob.bin"));
        assert!(!is_dist_binary_excluded(
            "launcher/src-tauri/target/release/x"
        ));
        assert!(!is_dist_binary_excluded("dist/foo")); // top-level dist, not launcher/dist
        assert!(!is_dist_binary_excluded("CLAUDE.md"));
    }

    // ─── launcher_update_diverged durable-logging writer ──────────────────
    //
    // RELOCATED v0.2.71 Sweep-A#3 from installer.rs (the writer + enum moved
    // to this shared module so BOTH update surfaces — the MenuBar-badge
    // orchestrator update AND the launcher SELF-update — emit the SAME
    // durable `UPDATE_DEFERRED.md` trace). The writer closes the gap where a
    // non-FF divergence / a binary-refresh timeout surfaced ONLY as a
    // transient GUI modal. These tests pin that all four kinds write a
    // parseable, comprehensive entry under the single `launcher_update_diverged`
    // condition_id.

    #[test]
    fn launcher_update_diverged_non_ff_shape_is_comprehensive() {
        let dir = tempfile::tempdir().expect("tempdir");
        let install = dir.path().to_path_buf();
        write_launcher_update_diverged_deferral(
            &install,
            "main",
            LauncherUpdateDivergedKind::NonFastForward {
                local_sha: Some("aaaa111".into()),
                remote_sha: Some("bbbb222".into()),
                detail: "fatal: Not possible to fast-forward, aborting.".into(),
            },
        );
        let target = install.join(".claude/context/UPDATE_DEFERRED.md");
        let body = std::fs::read_to_string(&target).expect("read");

        assert!(body.starts_with("---\n"), "YAML frontmatter required");
        assert!(
            body.contains("condition_ids: [launcher_update_diverged]"),
            "frontmatter must carry the condition_id"
        );
        assert!(body.contains("## launcher_update_diverged (warning)"));
        assert!(body.contains("**Title**:"));
        assert!(body.contains("**Detected**:"));
        assert!(body.contains("**Why deferred**:"));
        assert!(body.contains("**To apply**:"));
        assert!(body.contains("**For your Claude assistant**"));
        assert!(body.contains("**Detected at**:"));
        // The non-FF detail + SHAs should be embedded for diagnosis.
        assert!(body.contains("aaaa111"), "local sha must appear");
        assert!(body.contains("bbbb222"), "remote sha must appear");
        assert!(body.contains("python install.py --update"), "CLI recovery");
    }

    /// v0.2.100 (F-W2-08(c)): an existing ledger is MERGED into, never
    /// clobbered — the other entry survives, an older section for the same
    /// condition is replaced, and a zero-entry legacy stub is simply replaced.
    #[test]
    fn standalone_writer_merges_into_existing_ledger() {
        let dir = tempfile::tempdir().expect("tempdir");
        let install = dir.path().to_path_buf();
        let ctx = install.join(".claude/context");
        std::fs::create_dir_all(&ctx).expect("mkdir");
        let target = ctx.join("UPDATE_DEFERRED.md");
        std::fs::write(
            &target,
            "---\ncondition_ids: [schema_drift_rebuild_required, launcher_update_diverged]\n---\n\n\
             # VCO Update Deferred\n\n## schema_drift_rebuild_required (warning)\n\n\
             **Title**: keep me\n\n---\n\n## launcher_update_diverged (warning)\n\n\
             **Title**: OLD diverged entry\n\n---\n",
        )
        .expect("write");
        write_launcher_update_diverged_deferral(
            &install,
            "main",
            LauncherUpdateDivergedKind::NonFastForward {
                local_sha: Some("aaaa111".into()),
                remote_sha: Some("bbbb222".into()),
                detail: "fatal: Not possible to fast-forward".into(),
            },
        );
        let body = std::fs::read_to_string(&target).expect("read");
        assert!(
            body.contains("## schema_drift_rebuild_required (warning)"),
            "{body}"
        );
        assert!(body.contains("keep me"), "{body}");
        assert!(!body.contains("OLD diverged entry"), "{body}");
        assert_eq!(
            body.matches("## launcher_update_diverged (").count(),
            1,
            "{body}"
        );
        assert!(body.contains("aaaa111"), "{body}");
    }

    #[test]
    fn merge_deferral_section_replaces_a_zero_entry_text() {
        let fresh = "---\ncondition_ids: [x_cid]\n---\n\n# VCO Update Deferred\n\n## x_cid (warning)\n\nbody\n";
        let stub = "---\nstub: true\n---\n\n# No deferrals\n";
        assert_eq!(merge_deferral_section(Some(stub), "x_cid", fresh), fresh);
        assert_eq!(merge_deferral_section(None, "x_cid", fresh), fresh);
    }

    /// W5R-11: merging a new entry into a ledger that already holds another
    /// must list BOTH in the frontmatter (and raise `severity_max`), and
    /// re-merging an existing cid must not duplicate it.
    #[test]
    fn merge_deferral_section_keeps_frontmatter_condition_ids_in_sync() {
        let existing = "---\ntitle: VCO Update Deferred\ngenerated_at: t0\n\
condition_ids: [old_cid]\nseverity_max: info\n---\n\n# VCO Update Deferred\n\n\
## old_cid (info)\n\nold body\n";
        let fresh = "---\ntitle: VCO Update Deferred\ngenerated_at: t1\n\
condition_ids: [new_cid]\nseverity_max: warning\n---\n\n# VCO Update Deferred\n\n\
## new_cid (warning)\n\nnew body\n";
        let merged = merge_deferral_section(Some(existing), "new_cid", fresh);
        assert!(
            merged.contains("condition_ids: [old_cid, new_cid]\n"),
            "{merged}"
        );
        assert!(merged.contains("severity_max: warning\n"), "{merged}");
        assert!(merged.contains("## old_cid (info)\n\nold body"), "{merged}");
        assert!(
            merged.contains("## new_cid (warning)\n\nnew body"),
            "{merged}"
        );
        // Untouched frontmatter lines survive byte-for-byte.
        assert!(merged.contains("generated_at: t0\n"), "{merged}");

        // Re-merge the same cid: replaced, not duplicated.
        let again = merge_deferral_section(Some(&merged), "new_cid", fresh);
        assert!(
            again.contains("condition_ids: [old_cid, new_cid]\n"),
            "{again}"
        );
        assert_eq!(again.matches("## new_cid (").count(), 1, "{again}");
    }

    #[test]
    fn sync_deferral_frontmatter_ignores_prose_headings_and_no_frontmatter() {
        let doc = "---\ncondition_ids: []\nseverity_max: info\n---\n\n\
## Notes on this file\n\n## a_cid (critical)\n\nx\n";
        let out = sync_deferral_frontmatter(doc);
        assert!(out.contains("condition_ids: [a_cid]\n"), "{out}");
        assert!(out.contains("severity_max: critical\n"), "{out}");
        let plain = "# no frontmatter\n\n## a_cid (info)\n";
        assert_eq!(sync_deferral_frontmatter(plain), plain);
    }

    /// WP-B6 (v0.2.83): `write_launcher_update_diverged_deferral` must hold the
    /// shared UPDATE_DEFERRED flock across its tmp-write + rename. Observable
    /// proof: hold the SAME folder's flock on a background thread for a fixed
    /// window; the writer called on the main thread must BLOCK until release, so
    /// its wall-clock duration is >= the hold window. POSIX-only (no-op flock on
    /// Windows, symmetric with the Python side). ms-scaled.
    #[cfg(unix)]
    #[test]
    fn launcher_update_diverged_serializes_on_shared_lock() {
        use std::sync::mpsc;
        use std::time::{Duration, Instant};

        let dir = tempfile::tempdir().expect("tempdir");
        let install = dir.path().to_path_buf();
        // Materialise .claude/context so the lockfile's parent exists up-front
        // (the writer also mkdir's it, but the holder thread needs it first).
        std::fs::create_dir_all(install.join(".claude/context")).expect("mkdir");

        const HOLD: Duration = Duration::from_millis(300);
        let folder = install.clone();
        let (ready_tx, ready_rx) = mpsc::channel::<()>();
        let holder = std::thread::spawn(move || {
            let guard = vct_launcher_core::services::deferral_lock::lock_folder(&folder);
            ready_tx.send(()).expect("signal ready");
            std::thread::sleep(HOLD);
            drop(guard);
        });
        ready_rx
            .recv_timeout(Duration::from_secs(5))
            .expect("holder must acquire the lock");

        let started = Instant::now();
        write_launcher_update_diverged_deferral(
            &install,
            "main",
            LauncherUpdateDivergedKind::GitPullFailed {
                detail: "fatal: broken repo".into(),
            },
        );
        let waited = started.elapsed();

        assert!(
            waited >= HOLD - Duration::from_millis(80),
            "write_launcher_update_diverged_deferral did not block on the shared \
             lock (waited {waited:?}, expected >= ~{HOLD:?})",
        );
        // Write still landed once the lock was free.
        assert!(
            install.join(".claude/context/UPDATE_DEFERRED.md").is_file(),
            "deferral must be written after acquiring the lock"
        );
        holder.join().expect("holder joins");
    }

    #[test]
    fn launcher_update_diverged_partial_and_timeout_kinds_render() {
        let dir = tempfile::tempdir().expect("tempdir");
        let install = dir.path().to_path_buf();

        write_launcher_update_diverged_deferral(
            &install,
            "main",
            LauncherUpdateDivergedKind::PartialBinaryRefresh {
                running: "0.2.54".into(),
                on_disk: "0.2.55".into(),
                detail: "timeout".into(),
            },
        );
        let body =
            std::fs::read_to_string(install.join(".claude/context/UPDATE_DEFERRED.md")).unwrap();
        assert!(body.contains("condition_ids: [launcher_update_diverged]"));
        assert!(body.contains("running v0.2.54"));
        assert!(body.contains("on-disk v0.2.55"));

        // Overwrite with the timeout kind (single-entry writer).
        write_launcher_update_diverged_deferral(
            &install,
            "main",
            LauncherUpdateDivergedKind::BinaryRefreshTimeout {
                running: "0.2.54".into(),
                on_disk: String::new(), // unknown on-disk
                detail: "no newer binary".into(),
            },
        );
        let body2 =
            std::fs::read_to_string(install.join(".claude/context/UPDATE_DEFERRED.md")).unwrap();
        assert!(body2.contains("did not deliver a new launcher binary"));
        assert!(
            body2.contains("on-disk v<unknown>"),
            "empty on-disk must render as <unknown>; got: {body2}"
        );

        // v0.2.55 audit R1: the GitPullFailed kind renders under the
        // same condition_id with git-state recovery guidance.
        write_launcher_update_diverged_deferral(
            &install,
            "main",
            LauncherUpdateDivergedKind::GitPullFailed {
                detail: "fatal: not a git repository".into(),
            },
        );
        let body3 =
            std::fs::read_to_string(install.join(".claude/context/UPDATE_DEFERRED.md")).unwrap();
        assert!(body3.contains("condition_ids: [launcher_update_diverged]"));
        assert!(body3.contains("could not pull from upstream"));
        assert!(
            body3.contains("not a git repository"),
            "git detail must be embedded; got: {body3}"
        );
    }

    // ─── v0.2.71 Sweep-A#3: self_update surface durable-trace coverage ────
    //
    // The whole point of relocating the writer was that the launcher
    // SELF-update path could leave the SAME durable `UPDATE_DEFERRED.md`
    // trace the installer path did. v0.2.100: both are the one pipeline,
    // whose non-FF branch (`update_pipeline`, reached from the
    // `run_orchestrator_update` #[command] — AppHandle + a real checkout) is
    // not unit-testable end-to-end here. Instead we pin the contract it
    // relies on: the SHARED writer, called with the EXACT argument shapes the
    // pipeline's failure branches pass (a branch name + a NonFastForward
    // kind whose detail is the combined git output and whose SHAs come from
    // `current_sha` / `ls_remote_sha`), produces the frontmatter +
    // condition-id + recovery shape a terminal Claude can find. If this ever
    // regresses (e.g. the writer stops emitting the condition_id), the
    // self_update durable-trace promise breaks here rather than silently in
    // production.
    #[test]
    fn self_update_failure_branch_writes_findable_deferral() {
        let dir = tempfile::tempdir().expect("tempdir");
        let install = dir.path().to_path_buf();

        // Mirror exactly what the pipeline's non-FF / conflict return path
        // passes: a NonFastForward kind built from the combined
        // git output (`e`) + best-effort local/remote SHAs.
        let combined_git_output =
            "Auto-merging launcher/src\nCONFLICT (content): Merge conflict in launcher/src";
        write_launcher_update_diverged_deferral(
            &install,
            "main",
            LauncherUpdateDivergedKind::NonFastForward {
                local_sha: Some("deadbeef".into()),
                remote_sha: Some("cafef00d".into()),
                detail: combined_git_output.into(),
            },
        );

        let target = install.join(".claude/context/UPDATE_DEFERRED.md");
        let body = std::fs::read_to_string(&target)
            .expect("self_update failure path must leave a durable UPDATE_DEFERRED.md");

        // A terminal Claude keys off the frontmatter condition_id at session
        // start — that's the load-bearing promise this relocation delivers
        // to the self_update surface.
        assert!(body.starts_with("---\n"), "YAML frontmatter required");
        assert!(
            body.contains("condition_ids: [launcher_update_diverged]"),
            "self_update deferral must carry the same condition_id the installer uses"
        );
        assert!(body.contains("## launcher_update_diverged (warning)"));
        assert!(body.contains("**For your Claude assistant**"));
        // The combined git output (incl. the stdout-only CONFLICT marker) +
        // the SHAs must be embedded so the failure is diagnosable.
        assert!(
            body.contains("CONFLICT (content)"),
            "combined git output (incl. stdout markers) must be embedded; got: {body}"
        );
        assert!(body.contains("deadbeef"), "local sha must appear");
        assert!(body.contains("cafef00d"), "remote sha must appear");
        assert!(
            body.contains("python install.py --update"),
            "CLI recovery present"
        );
    }

    // ═════════════════════════════════════════════════════════════════════
    // v0.2.89 — generated/release-controlled reconcile (take-upstream) tests.
    //
    // Discipline: the differential-vs-baseline pattern — a baseline test
    // encodes today's modal behaviour, the paired test proves the flip, and a
    // control proves SOURCE files do NOT flip. init_repo_pair seeds
    // launcher/package-lock.json + launcher/dist/... so the allowlisted paths
    // exist at merge-base.
    // ═════════════════════════════════════════════════════════════════════

    /// Seed the allowlisted generated files into the repo pair at merge-base
    /// (both sides share them). Commits + pushes so the clone + upstream both
    /// have them, then re-fetches. `local` MUST already be a clone from
    /// init_repo_pair.
    fn seed_generated_files(seed_root: &Path, local: &Path) {
        std::fs::create_dir_all(seed_root.join("launcher")).unwrap();
        std::fs::write(
            seed_root.join("launcher").join("package-lock.json"),
            "{\n  \"name\": \"vct\",\n  \"lockfileVersion\": 3,\n  \"packages\": {}\n}\n",
        )
        .unwrap();
        std::fs::write(
            seed_root.join("launcher").join("package.json"),
            "{\n  \"name\": \"vct\",\n  \"version\": \"0.0.1\"\n}\n",
        )
        .unwrap();
        std::fs::create_dir_all(seed_root.join("launcher").join("src-tauri")).unwrap();
        std::fs::write(
            seed_root
                .join("launcher")
                .join("src-tauri")
                .join("Cargo.lock"),
            "# generated\n[[package]]\nname = \"vct\"\nversion = \"0.0.1\"\n",
        )
        .unwrap();
        std::fs::create_dir_all(seed_root.join("launcher").join("dist").join("linux-x64")).unwrap();
        std::fs::write(
            seed_root
                .join("launcher")
                .join("dist")
                .join("linux-x64")
                .join("vct-hub"),
            "BASE-BINARY-BYTES\n",
        )
        .unwrap();
        run_git(seed_root, &["add", "."]);
        run_git(seed_root, &["commit", "-m", "seed generated files"]);
        run_git(seed_root, &["push", "origin", "main"]);
        run_git(local, &["fetch", "vco_upstream"]);
        run_git(local, &["merge", "--ff-only", "vco_upstream/main"]);
    }

    async fn base_theirs(local: &Path) -> (String, String) {
        let base = compute_base_sha(local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(local, "main").await.unwrap().unwrap();
        (base, theirs)
    }

    // ───── Classify (pure) ─────

    /// (1) fork commits a lockfile bump; upstream ships a DIFFERENT lockfile →
    /// the path lands in `committed`.
    #[tokio::test]
    async fn classify_generated_committed_divergence_detected() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");
        seed_generated_files(&seed, &local);

        // Upstream ships a new lockfile.
        push_upstream_change(
            &seed,
            &local,
            "launcher/package-lock.json",
            "{\n  \"name\": \"vct\",\n  \"lockfileVersion\": 3,\n  \"upstream\": true\n}\n",
        );
        // Fork COMMITS a different lockfile bump.
        commit_local_change(
            &local,
            "launcher/package-lock.json",
            "{\n  \"name\": \"vct\",\n  \"lockfileVersion\": 3,\n  \"fork\": true\n}\n",
        );
        refetch_upstream(&local);

        let (base, theirs) = base_theirs(&local).await;
        let d = classify_generated_divergence(&local, &base, &theirs).await;
        assert!(
            d.committed
                .contains(&"launcher/package-lock.json".to_string()),
            "committed set must contain the diverged lockfile; got {:?}",
            d.committed
        );
    }

    /// (2) uncommitted lockfile mod overlapping upstream → the path lands in
    /// `worktree`.
    #[tokio::test]
    async fn classify_generated_worktree_divergence_detected() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");
        seed_generated_files(&seed, &local);

        push_upstream_change(
            &seed,
            &local,
            "launcher/package-lock.json",
            "{\n  \"upstream\": true\n}\n",
        );
        // Local, UNCOMMITTED regeneration of the same file.
        write_local_mod(
            &local,
            "launcher/package-lock.json",
            "{\n  \"local_wip\": true\n}\n",
        );

        let (base, theirs) = base_theirs(&local).await;
        let d = classify_generated_divergence(&local, &base, &theirs).await;
        assert!(
            d.worktree
                .contains(&"launcher/package-lock.json".to_string()),
            "worktree set must contain the uncommitted lockfile mod; got {:?}",
            d.worktree
        );
    }

    /// (3) committed-divergent `vco_lib/x.py` (non-allowlisted) → BOTH sets
    /// empty.
    #[tokio::test]
    async fn classify_ignores_non_allowlisted() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        push_upstream_change(&seed, &local, "vco_lib/foo.py", "def upstream(): pass\n");
        commit_local_change(&local, "vco_lib/foo.py", "def fork(): pass\n");
        refetch_upstream(&local);

        let (base, theirs) = base_theirs(&local).await;
        let d = classify_generated_divergence(&local, &base, &theirs).await;
        assert!(
            d.committed.is_empty() && d.worktree.is_empty(),
            "a non-allowlisted source file must never be classified; got committed={:?} worktree={:?}",
            d.committed,
            d.worktree
        );
    }

    /// (4) fork committed a lockfile bump, upstream did NOT touch the lockfile
    /// this cycle → empty (the §4.1 leave-alone decision).
    #[tokio::test]
    async fn classify_leaves_upstream_untouched_generated_alone() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");
        seed_generated_files(&seed, &local);

        // Upstream advances an UNRELATED file (not the lockfile).
        push_upstream_change(&seed, &local, "vco_lib/foo.py", "def upstream(): pass\n");
        // Fork commits a lockfile bump upstream never touched this cycle.
        commit_local_change(
            &local,
            "launcher/package-lock.json",
            "{\n  \"fork_only\": true\n}\n",
        );
        refetch_upstream(&local);

        let (base, theirs) = base_theirs(&local).await;
        let d = classify_generated_divergence(&local, &base, &theirs).await;
        assert!(
            d.committed.is_empty(),
            "a lockfile bump upstream did NOT touch this cycle must be left alone; got {:?}",
            d.committed
        );
    }

    /// (5) no upstream ref → conservative empty sets.
    #[tokio::test]
    async fn classify_conservative_on_unresolvable_refs() {
        skip_if_no_git!();
        // Solo repo with NO vco_upstream — compute_theirs_sha would return None,
        // but classify takes base/theirs directly, so we pass a bogus theirs
        // that git can't resolve → diff fails → empty sets.
        let tmp = tempfile::tempdir().expect("tempdir");
        let repo = tmp.path().join("solo");
        std::fs::create_dir_all(&repo).unwrap();
        run_git(&repo, &["init", "--initial-branch=main"]);
        run_git(&repo, &["config", "user.email", "test@example.com"]);
        run_git(&repo, &["config", "user.name", "Test"]);
        std::fs::write(repo.join("CLAUDE.md"), "# base\n").unwrap();
        run_git(&repo, &["add", "."]);
        run_git(&repo, &["commit", "-m", "seed"]);

        let d = classify_generated_divergence(&repo, "HEAD", "does-not-exist-ref").await;
        assert!(
            d.committed.is_empty() && d.worktree.is_empty(),
            "unresolvable theirs must yield empty sets; got committed={:?} worktree={:?}",
            d.committed,
            d.worktree
        );
    }

    /// (6) globset matches Windows separators + the dist glob; rejects
    /// look-alikes.
    #[test]
    fn generated_globset_matches_windows_separators_and_dist() {
        let gs = build_generated_release_controlled_globset().expect("build globset");
        // Windows separator normalisation.
        assert!(
            is_generated_release_controlled("launcher\\package-lock.json", &gs),
            "backslash lockfile must match"
        );
        assert!(is_generated_release_controlled(
            "launcher/package.json",
            &gs
        ));
        assert!(is_generated_release_controlled(
            "launcher/src-tauri/Cargo.lock",
            &gs
        ));
        // dist glob, both separators + nested.
        assert!(is_generated_release_controlled(
            "launcher/dist/linux-x64/vct-hub",
            &gs
        ));
        assert!(is_generated_release_controlled(
            "launcher\\dist\\windows-x64\\vct-hub.exe",
            &gs
        ));
        assert!(is_generated_release_controlled(
            "launcher/dist/linux-x64/vct-hub.metadata.json",
            &gs
        ));

        // Look-alikes must NOT match.
        assert!(
            !is_generated_release_controlled("launcher/distX/foo", &gs),
            "distX is not launcher/dist/"
        );
        assert!(
            !is_generated_release_controlled("launcher/package.json.bak", &gs),
            "a .bak sibling must not match"
        );
        assert!(
            !is_generated_release_controlled("launcher/src-tauri/Cargo.toml", &gs),
            "Cargo.toml is deliberately excluded (hand-authored manifest)"
        );
    }

    /// (7) the §3 disjointness invariant: NO path may match both allowlists.
    #[test]
    fn user_editable_and_generated_allowlists_are_disjoint() {
        let user = build_user_editable_globset().expect("user globset");
        let gen = build_generated_release_controlled_globset().expect("generated globset");

        // Representative probes for every generated entry + its glob members.
        let generated_probes = [
            "launcher/package.json",
            "launcher/package-lock.json",
            "launcher/src-tauri/Cargo.lock",
            "launcher/dist/linux-x64/vct-hub",
            "launcher/dist/macos-arm64/vct-launcher",
            "launcher/dist/windows-x64/vct-updater.exe",
            "launcher/dist/linux-x64/metadata.json",
            "launcher/dist/linux-x64/vct-hub.metadata.json",
        ];
        for p in generated_probes {
            assert!(
                is_generated_release_controlled(p, &gen),
                "{p} must match the generated allowlist (test self-check)"
            );
            assert!(
                !is_user_editable(p, &user),
                "{p} is in the take-upstream list — it must NOT also be user-editable \
                 (disjointness invariant)"
            );
        }

        // And every user-editable probe must NOT match the generated list.
        let user_probes = [
            "CLAUDE.md",
            "CLAUDE.local.md",
            ".claude/CONTEXT_STATE.md",
            ".claude/MEMORY.md",
            "knowledge/concepts/foo.md",
            "HANDOFF-2026-07-24.md",
            ".gitignore",
            ".gitattributes",
            "README.md",
            "docs/features/x.md",
        ];
        for p in user_probes {
            assert!(
                is_user_editable(p, &user),
                "{p} must match the user-editable allowlist (test self-check)"
            );
            assert!(
                !is_generated_release_controlled(p, &gen),
                "{p} is user-editable — it must NOT also be in the take-upstream list \
                 (disjointness invariant)"
            );
        }
    }

    // ───── Act ─────

    /// Read a path's blob at a rev as a String (test helper).
    fn blob_at(repo: &Path, rev: &str, path: &str) -> String {
        let out = StdCommand::new("git")
            .args(["show", &format!("{}:{}", rev, path)])
            .current_dir(repo)
            .output()
            .expect("git show");
        assert!(out.status.success(), "git show {}:{} failed", rev, path);
        String::from_utf8_lossy(&out.stdout).to_string()
    }

    /// (8) committed divergence → take-upstream + synthetic commit; the fork's
    /// original commit stays reachable (the data-safety assertion).
    #[tokio::test]
    async fn act_takes_upstream_and_commits_for_committed_divergence() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");
        seed_generated_files(&seed, &local);

        let upstream_lock = "{\n  \"upstream\": true\n}\n";
        push_upstream_change(&seed, &local, "launcher/package-lock.json", upstream_lock);
        let fork_lock = "{\n  \"fork\": true\n}\n";
        commit_local_change(&local, "launcher/package-lock.json", fork_lock);
        refetch_upstream(&local);

        // Capture the fork's original commit SHA (data-safety anchor).
        let fork_commit = {
            let out = StdCommand::new("git")
                .args(["rev-parse", "HEAD"])
                .current_dir(&local)
                .output()
                .unwrap();
            String::from_utf8_lossy(&out.stdout).trim().to_string()
        };

        let outcome = resolve_generated_files_to_upstream(&local, "main").await;
        assert!(
            outcome.reconcile_committed,
            "a synthetic commit must have been created"
        );
        assert!(
            outcome
                .took_upstream
                .contains(&"launcher/package-lock.json".to_string()),
            "the lockfile must be in took_upstream; got {:?}",
            outcome.took_upstream
        );

        // HEAD:lockfile blob == theirs:lockfile blob.
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        assert_eq!(
            blob_at(&local, "HEAD", "launcher/package-lock.json"),
            blob_at(&local, &theirs, "launcher/package-lock.json"),
            "HEAD's lockfile must now equal upstream's blob"
        );

        // Commit author is the mechanical VCO identity.
        let author = {
            let out = StdCommand::new("git")
                .args(["log", "-1", "--format=%an <%ae>"])
                .current_dir(&local)
                .output()
                .unwrap();
            String::from_utf8_lossy(&out.stdout).trim().to_string()
        };
        assert_eq!(author, "VCO Orchestrator <orchestrator@vibecoded.tools>");

        // DATA-SAFETY: the fork's original commit is still reachable — its
        // lockfile blob is the fork's content, recoverable via git.
        assert_eq!(
            blob_at(&local, &fork_commit, "launcher/package-lock.json"),
            fork_lock,
            "the fork's ORIGINAL committed lockfile must still be reachable in history"
        );
    }

    /// (9) worktree divergence → restored to HEAD; NO commit; the subsequent
    /// pull fast-forwards (FF preservation).
    #[tokio::test]
    async fn act_restores_head_for_worktree_divergence() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");
        seed_generated_files(&seed, &local);

        // Upstream advances the lockfile (FF-able for local: no local commits).
        push_upstream_change(
            &seed,
            &local,
            "launcher/package-lock.json",
            "{\n  \"up\": true\n}\n",
        );
        // Local UNCOMMITTED regeneration of the same file.
        write_local_mod(
            &local,
            "launcher/package-lock.json",
            "{\n  \"wip\": true\n}\n",
        );

        let head_before = {
            let out = StdCommand::new("git")
                .args(["rev-parse", "HEAD"])
                .current_dir(&local)
                .output()
                .unwrap();
            String::from_utf8_lossy(&out.stdout).trim().to_string()
        };

        let outcome = resolve_generated_files_to_upstream(&local, "main").await;
        assert!(
            !outcome.reconcile_committed,
            "no commit must be created for worktree-only"
        );
        assert!(
            outcome
                .restored_worktree
                .contains(&"launcher/package-lock.json".to_string()),
            "the lockfile must be restored; got {:?}",
            outcome.restored_worktree
        );

        // No new commit → HEAD unchanged.
        let head_after = {
            let out = StdCommand::new("git")
                .args(["rev-parse", "HEAD"])
                .current_dir(&local)
                .output()
                .unwrap();
            String::from_utf8_lossy(&out.stdout).trim().to_string()
        };
        assert_eq!(head_before, head_after, "HEAD must not move (no commit)");

        // The RECONCILED PATH is clean now (restored to HEAD). We scope the
        // check to that tracked path: the reconcile's audit deferral writes
        // untracked `.claude/context/` files, which are irrelevant to the
        // pop-conflict-risk set (git stash / a fast-forward never touch
        // untracked files) — asserting the whole tree is clean would wrongly
        // fail on that expected audit trail.
        let status = StdCommand::new("git")
            .args(["status", "--porcelain", "--", "launcher/package-lock.json"])
            .current_dir(&local)
            .output()
            .unwrap();
        assert!(
            String::from_utf8_lossy(&status.stdout).trim().is_empty(),
            "the reconciled path must be clean after the restore; got {}",
            String::from_utf8_lossy(&status.stdout)
        );
        // FF preservation: a plain --ff-only pull now succeeds.
        let pull = StdCommand::new("git")
            .args(["pull", "--ff-only", "vco_upstream", "main"])
            .current_dir(&local)
            .output()
            .unwrap();
        assert!(
            pull.status.success(),
            "after restoring the worktree the pull must fast-forward; stderr={}",
            String::from_utf8_lossy(&pull.stderr)
        );
    }

    /// (MINOR-2) a WORKTREE-divergent `launcher/package.json` (a hand-authorable
    /// manifest, not a derived artifact) → after the reconcile: (a) a
    /// pre-restore sidecar exists under `.claude/context/` carrying the dropped
    /// bytes; (b) the deferral text names it accurately and does NOT call
    /// package.json a "derived artifact".
    #[tokio::test]
    async fn worktree_package_json_sidecars_and_labels_honestly() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");
        seed_generated_files(&seed, &local);

        // Upstream advances package.json (so it's upstream-changed → in the risk
        // set when locally modified).
        push_upstream_change(
            &seed,
            &local,
            "launcher/package.json",
            "{\n  \"name\": \"vct\",\n  \"version\": \"0.2.89\"\n}\n",
        );
        // Local UNCOMMITTED HAND edit to package.json (a deliberate local pin —
        // NOT a regeneration).
        let hand_edit =
            "{\n  \"name\": \"vct\",\n  \"version\": \"0.0.1\",\n  \"myPin\": true\n}\n";
        write_local_mod(&local, "launcher/package.json", hand_edit);

        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let outcome = resolve_generated_files_to_upstream(&local, "main").await;
        assert!(
            outcome
                .restored_worktree
                .contains(&"launcher/package.json".to_string()),
            "package.json must be restored to HEAD; got {:?}",
            outcome.restored_worktree
        );

        // (a) the pre-restore sidecar exists with the dropped hand-edit bytes.
        let sidecar = pre_reconcile_sidecar_path(&local, "launcher/package.json", &theirs);
        assert!(
            sidecar.exists(),
            "a pre-restore sidecar must exist at {}",
            sidecar.display()
        );
        let recovered = std::fs::read_to_string(&sidecar).unwrap();
        assert_eq!(
            recovered, hand_edit,
            "the sidecar must carry the pre-restore hand edit verbatim"
        );

        // (b) the deferral text is honest: names package.json, does NOT call it a
        // derived artifact, points at the sidecar recovery.
        let (_title, detected, why, _cmd) =
            build_generated_reconcile_deferral_text(&outcome, &theirs);
        assert!(
            detected.contains("launcher/package.json"),
            "package.json must be named in the deferral; got {detected}"
        );
        assert!(
            detected.contains("hand-authorable manifest") || detected.contains("NOT a derived"),
            "package.json bullet must NOT claim 'derived artifact'; got {detected}"
        );
        assert!(
            detected.contains("pre-reconcile-"),
            "the deferral must name the sidecar recovery path; got {detected}"
        );
        assert!(
            why.contains("MANIFEST") || why.contains("hand-authorable"),
            "the why-text must flag the manifest-not-derived case; got {why}"
        );
    }

    /// (10) mixed: same path committed-divergent AND additionally
    /// worktree-dirty → ends with worktree+index+HEAD all == theirs blob.
    #[tokio::test]
    async fn act_mixed_committed_plus_worktree_same_path() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");
        seed_generated_files(&seed, &local);

        push_upstream_change(
            &seed,
            &local,
            "launcher/package-lock.json",
            "{\n  \"up\": true\n}\n",
        );
        // Fork COMMITS a bump...
        commit_local_change(
            &local,
            "launcher/package-lock.json",
            "{\n  \"forkcommit\": true\n}\n",
        );
        // ...AND has an additional UNCOMMITTED mod on the same path.
        write_local_mod(
            &local,
            "launcher/package-lock.json",
            "{\n  \"forkwip\": true\n}\n",
        );
        refetch_upstream(&local);

        let outcome = resolve_generated_files_to_upstream(&local, "main").await;
        assert!(
            outcome.reconcile_committed,
            "the committed divergence must reconcile-commit"
        );

        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let theirs_blob = blob_at(&local, &theirs, "launcher/package-lock.json");
        // HEAD == theirs.
        assert_eq!(
            blob_at(&local, "HEAD", "launcher/package-lock.json"),
            theirs_blob,
            "HEAD blob must equal theirs"
        );
        // Working tree == theirs (checkout <theirs> updated both index+worktree).
        let on_disk = std::fs::read_to_string(local.join("launcher/package-lock.json")).unwrap();
        assert_eq!(on_disk, theirs_blob, "working tree must equal theirs");
        // Index == theirs (nothing staged that differs → clean tree).
        let status = StdCommand::new("git")
            .args(["status", "--porcelain", "--", "launcher/package-lock.json"])
            .current_dir(&local)
            .output()
            .unwrap();
        assert!(
            String::from_utf8_lossy(&status.stdout).trim().is_empty(),
            "index+worktree must be clean for the reconciled path"
        );
    }

    /// (11) leave-alone control (mandatory per house rule): a divergent SOURCE
    /// file is NOT touched by the act fn.
    #[tokio::test]
    async fn act_leaves_divergent_source_files_alone() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Upstream + fork both change a SOURCE file (committed divergence).
        push_upstream_change(&seed, &local, "vco_lib/foo.py", "def upstream(): pass\n");
        commit_local_change(&local, "vco_lib/foo.py", "def fork(): pass\n");
        refetch_upstream(&local);

        let head_before = {
            let out = StdCommand::new("git")
                .args(["rev-parse", "HEAD"])
                .current_dir(&local)
                .output()
                .unwrap();
            String::from_utf8_lossy(&out.stdout).trim().to_string()
        };

        let outcome = resolve_generated_files_to_upstream(&local, "main").await;
        assert!(
            !outcome.reconcile_committed
                && outcome.took_upstream.is_empty()
                && outcome.restored_worktree.is_empty(),
            "a divergent SOURCE file must be left alone — no commit, no take, no restore"
        );
        // The fork's source content is untouched.
        assert_eq!(
            blob_at(&local, "HEAD", "vco_lib/foo.py"),
            "def fork(): pass\n",
            "the source file must retain the fork's committed content"
        );
        let head_after = {
            let out = StdCommand::new("git")
                .args(["rev-parse", "HEAD"])
                .current_dir(&local)
                .output()
                .unwrap();
            String::from_utf8_lossy(&out.stdout).trim().to_string()
        };
        assert_eq!(
            head_before, head_after,
            "HEAD must not move for a source-only divergence"
        );
    }

    /// Seed both lockfiles diverged (committed) between upstream and fork.
    /// Returns nothing; used by the two soft-fail tests below.
    fn seed_two_committed_lockfile_divergence(seed: &Path, local: &Path) {
        seed_generated_files(seed, local);
        // Upstream changes BOTH package-lock.json and Cargo.lock.
        std::fs::write(
            seed.join("launcher/package-lock.json"),
            "{\n  \"up\": true\n}\n",
        )
        .unwrap();
        std::fs::write(
            seed.join("launcher/src-tauri/Cargo.lock"),
            "# up\n[[package]]\nname = \"vct\"\nversion = \"9.9.9\"\n",
        )
        .unwrap();
        run_git(seed, &["add", "."]);
        run_git(seed, &["commit", "-m", "upstream changes both lockfiles"]);
        run_git(seed, &["push", "origin", "main"]);
        run_git(local, &["fetch", "vco_upstream"]);

        // Fork commits divergent bumps to BOTH.
        write_local_mod(
            local,
            "launcher/package-lock.json",
            "{\n  \"fork\": true\n}\n",
        );
        write_local_mod(
            local,
            "launcher/src-tauri/Cargo.lock",
            "# fork\n[[package]]\nname = \"vct\"\nversion = \"1.1.1\"\n",
        );
        run_git(local, &["add", "."]);
        run_git(local, &["commit", "-m", "fork bumps both lockfiles"]);
        refetch_upstream(local);
    }

    /// (12a — MINOR-3 checkout-failure arm) make ONE committed path
    /// un-checkout-able (chmod its parent dir read-only on POSIX) → that path
    /// stays divergent while the OTHER reconciles + commits. The leave-alone leg
    /// of the per-file soft-fail gate, delivered for real (no happy-path proxy).
    #[cfg(unix)]
    #[tokio::test]
    async fn act_soft_fails_when_one_checkout_cannot_write() {
        skip_if_no_git!();
        use std::os::unix::fs::PermissionsExt;
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");
        seed_two_committed_lockfile_divergence(&seed, &local);

        // Make `launcher/src-tauri/` read-only so `git checkout <theirs> --
        // launcher/src-tauri/Cargo.lock` cannot write the file. package-lock.json
        // (a different parent) still reconciles.
        let cargo_parent = local.join("launcher/src-tauri");
        let orig_perm = std::fs::metadata(&cargo_parent).unwrap().permissions();
        std::fs::set_permissions(&cargo_parent, std::fs::Permissions::from_mode(0o500)).unwrap();

        let outcome = resolve_generated_files_to_upstream(&local, "main").await;

        // Restore permissions before any assertion so a failure doesn't leak a
        // read-only dir into the tempdir cleanup.
        std::fs::set_permissions(&cargo_parent, orig_perm).unwrap();

        // The good path reconciled + committed.
        assert!(
            outcome.reconcile_committed,
            "the writable path must still reconcile-commit despite the other failing"
        );
        assert!(
            outcome
                .took_upstream
                .contains(&"launcher/package-lock.json".to_string()),
            "package-lock.json (writable parent) must reconcile; got {:?}",
            outcome.took_upstream
        );
        // The un-writable path was DROPPED from took_upstream and stays divergent.
        assert!(
            !outcome
                .took_upstream
                .contains(&"launcher/src-tauri/Cargo.lock".to_string()),
            "the un-checkout-able Cargo.lock must be dropped from took_upstream; got {:?}",
            outcome.took_upstream
        );
        // Cargo.lock at HEAD still holds the fork's committed content (untouched).
        assert_eq!(
            blob_at(&local, "HEAD", "launcher/src-tauri/Cargo.lock"),
            "# fork\n[[package]]\nname = \"vct\"\nversion = \"1.1.1\"\n",
            "the failed path must retain the fork's committed content (left divergent)"
        );
    }

    /// (12b — MINOR-3 commit-failure-revert arm) unit-test the revert seam
    /// directly (a clean cross-OS commit-failure injection into the full flow is
    /// fragile; the revert logic is the load-bearing leave-alone leg). Take
    /// upstream for a committed path (staging it), then invoke the revert seam
    /// and assert the working tree + index are restored to HEAD (the fork's
    /// original committed content) with no new commit.
    #[tokio::test]
    async fn revert_seam_restores_head_after_commit_failure() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");
        seed_generated_files(&seed, &local);

        push_upstream_change(
            &seed,
            &local,
            "launcher/package-lock.json",
            "{\n  \"up\": true\n}\n",
        );
        let fork_lock = "{\n  \"fork\": true\n}\n";
        commit_local_change(&local, "launcher/package-lock.json", fork_lock);
        refetch_upstream(&local);

        let head_before = {
            let out = StdCommand::new("git")
                .args(["rev-parse", "HEAD"])
                .current_dir(&local)
                .output()
                .unwrap();
            String::from_utf8_lossy(&out.stdout).trim().to_string()
        };

        // Simulate step 3: take upstream's blob into index+worktree (this is
        // exactly what precedes the synthetic commit).
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let take = StdCommand::new("git")
            .args(["checkout", &theirs, "--", "launcher/package-lock.json"])
            .current_dir(&local)
            .status()
            .unwrap();
        assert!(take.success(), "the take-upstream checkout must succeed");
        // Confirm the working tree is now upstream's (the state the commit would
        // have recorded).
        assert_eq!(
            std::fs::read_to_string(local.join("launcher/package-lock.json")).unwrap(),
            "{\n  \"up\": true\n}\n",
            "precondition: the working tree holds upstream's blob before the revert"
        );

        // Now the commit "fails" — invoke the revert seam directly.
        let reverted =
            revert_taken_checkouts_to_head(&local, &["launcher/package-lock.json".to_string()])
                .await;
        assert_eq!(
            reverted,
            vec!["launcher/package-lock.json".to_string()],
            "the revert must report the path it restored"
        );

        // The working tree + index are back to the fork's original (HEAD) content.
        assert_eq!(
            std::fs::read_to_string(local.join("launcher/package-lock.json")).unwrap(),
            fork_lock,
            "the revert must restore the fork's committed content to the working tree"
        );
        let status = StdCommand::new("git")
            .args(["status", "--porcelain", "--", "launcher/package-lock.json"])
            .current_dir(&local)
            .output()
            .unwrap();
        assert!(
            String::from_utf8_lossy(&status.stdout).trim().is_empty(),
            "the path must be clean (index+worktree == HEAD) after the revert; got {}",
            String::from_utf8_lossy(&status.stdout)
        );
        // No new commit was created (HEAD unchanged) — reconcile_committed=false
        // is the caller's semantics; the seam itself never commits.
        let head_after = {
            let out = StdCommand::new("git")
                .args(["rev-parse", "HEAD"])
                .current_dir(&local)
                .output()
                .unwrap();
            String::from_utf8_lossy(&out.stdout).trim().to_string()
        };
        assert_eq!(
            head_before, head_after,
            "the revert must not create a commit"
        );
    }

    /// (13) commit identity works WITHOUT any user.name/user.email git config
    /// (the `-c` flags carry the mechanical identity).
    #[tokio::test]
    async fn act_commit_identity_without_user_git_config() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");
        seed_generated_files(&seed, &local);

        push_upstream_change(
            &seed,
            &local,
            "launcher/package-lock.json",
            "{\n  \"up\": true\n}\n",
        );
        commit_local_change(
            &local,
            "launcher/package-lock.json",
            "{\n  \"fork\": true\n}\n",
        );
        refetch_upstream(&local);

        // Strip the repo-local identity so ONLY the `-c` flags supply it.
        let _ = StdCommand::new("git")
            .args(["config", "--unset", "user.name"])
            .current_dir(&local)
            .status();
        let _ = StdCommand::new("git")
            .args(["config", "--unset", "user.email"])
            .current_dir(&local)
            .status();

        let outcome = resolve_generated_files_to_upstream(&local, "main").await;
        assert!(
            outcome.reconcile_committed,
            "the reconcile commit must succeed via the -c identity flags even with no user.* config"
        );
        let author = {
            let out = StdCommand::new("git")
                .args(["log", "-1", "--format=%an <%ae>"])
                .current_dir(&local)
                .output()
                .unwrap();
            String::from_utf8_lossy(&out.stdout).trim().to_string()
        };
        assert_eq!(author, "VCO Orchestrator <orchestrator@vibecoded.tools>");
    }

    /// (MAJOR-1) the synthetic reconcile commit must be scoped to the taken
    /// pathspecs ONLY — an UNRELATED user-staged change must NOT be folded into
    /// it and must stay staged/uncommitted afterwards.
    #[tokio::test]
    async fn reconcile_commit_excludes_unrelated_staged_file() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");
        seed_generated_files(&seed, &local);

        // Upstream + fork diverge on the lockfile (the take-upstream class).
        push_upstream_change(
            &seed,
            &local,
            "launcher/package-lock.json",
            "{\n  \"up\": true\n}\n",
        );
        commit_local_change(
            &local,
            "launcher/package-lock.json",
            "{\n  \"fork\": true\n}\n",
        );
        refetch_upstream(&local);

        // The user STAGES an unrelated, non-allowlisted change BEFORE the
        // reconcile runs (e.g. WIP on a source file).
        write_local_mod(&local, "vco_lib/foo.py", "def user_wip(): pass\n");
        run_git(&local, &["add", "vco_lib/foo.py"]);

        let outcome = resolve_generated_files_to_upstream(&local, "main").await;
        assert!(
            outcome.reconcile_committed,
            "the lockfile divergence must reconcile-commit"
        );

        // (a) the reconcile commit must NOT include the unrelated file.
        let files_in_commit = {
            let out = StdCommand::new("git")
                .args(["show", "--name-only", "--format=", "HEAD"])
                .current_dir(&local)
                .output()
                .unwrap();
            String::from_utf8_lossy(&out.stdout).to_string()
        };
        assert!(
            files_in_commit.contains("launcher/package-lock.json"),
            "the reconcile commit must contain the taken lockfile; got {files_in_commit}"
        );
        assert!(
            !files_in_commit.contains("vco_lib/foo.py"),
            "the reconcile commit must NOT fold in the user-staged unrelated file; got {files_in_commit}"
        );

        // (b) the unrelated staged change is STILL staged/uncommitted after.
        let staged = {
            let out = StdCommand::new("git")
                .args(["diff", "--cached", "--name-only"])
                .current_dir(&local)
                .output()
                .unwrap();
            String::from_utf8_lossy(&out.stdout).to_string()
        };
        assert!(
            staged.contains("vco_lib/foo.py"),
            "the user's unrelated staged change must survive the reconcile; got staged={staged}"
        );
    }

    /// (MAJOR-1 second-attempt) a reconcile commit already exists AND an
    /// unrelated staged change is present → the second reconcile finds NOTHING
    /// generated to take, so `reconcile_committed` must be FALSE (the pathspec
    /// commit no-ops → fails → conservative arm) — it must NOT falsely claim a
    /// take-upstream that didn't happen.
    #[tokio::test]
    async fn reconcile_second_attempt_reports_false_when_nothing_taken() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");
        seed_generated_files(&seed, &local);

        push_upstream_change(
            &seed,
            &local,
            "launcher/package-lock.json",
            "{\n  \"up\": true\n}\n",
        );
        commit_local_change(
            &local,
            "launcher/package-lock.json",
            "{\n  \"fork\": true\n}\n",
        );
        refetch_upstream(&local);

        // First reconcile takes upstream + commits.
        let first = resolve_generated_files_to_upstream(&local, "main").await;
        assert!(first.reconcile_committed, "first reconcile must commit");
        // The lockfile now == upstream at HEAD, so a second reconcile finds NO
        // committed divergence (base..HEAD no longer modifies it vs base..theirs).

        // The user stages an unrelated change (the second-attempt false-positive
        // shape: nothing generated to take, but the index is non-empty).
        write_local_mod(&local, "vco_lib/foo.py", "def user_wip(): pass\n");
        run_git(&local, &["add", "vco_lib/foo.py"]);

        let head_before = {
            let out = StdCommand::new("git")
                .args(["rev-parse", "HEAD"])
                .current_dir(&local)
                .output()
                .unwrap();
            String::from_utf8_lossy(&out.stdout).trim().to_string()
        };

        let second = resolve_generated_files_to_upstream(&local, "main").await;
        assert!(
            !second.reconcile_committed,
            "a second reconcile with nothing generated to take must NOT report reconcile_committed"
        );
        assert!(
            second.took_upstream.is_empty(),
            "nothing may be reported as taken on the second attempt; got {:?}",
            second.took_upstream
        );

        // HEAD must not move — no spurious reconcile commit folding the user's
        // unrelated staged file under the mechanical identity.
        let head_after = {
            let out = StdCommand::new("git")
                .args(["rev-parse", "HEAD"])
                .current_dir(&local)
                .output()
                .unwrap();
            String::from_utf8_lossy(&out.stdout).trim().to_string()
        };
        assert_eq!(
            head_before, head_after,
            "the second attempt must not create a commit (nothing generated to take)"
        );
        // And the user's unrelated staged change survives untouched.
        let staged = {
            let out = StdCommand::new("git")
                .args(["diff", "--cached", "--name-only"])
                .current_dir(&local)
                .output()
                .unwrap();
            String::from_utf8_lossy(&out.stdout).to_string()
        };
        assert!(
            staged.contains("vco_lib/foo.py"),
            "the user's unrelated staged change must survive the second attempt; got {staged}"
        );
    }

    /// (MINOR-4) an in-progress merge (`.git/MERGE_HEAD` present) → the
    /// reconcile must be a NO-OP: no commit, `reconcile_committed=false`. A
    /// leftover in-progress operation must be concluded by the existing flow,
    /// never silently wrapped up as a mislabelled reconcile commit.
    #[tokio::test]
    async fn reconcile_bails_on_in_progress_merge() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");
        seed_generated_files(&seed, &local);

        // A committed lockfile divergence exists (the class the reconcile WOULD
        // otherwise take) — proving the bail is about the merge state, not an
        // empty classification.
        push_upstream_change(
            &seed,
            &local,
            "launcher/package-lock.json",
            "{\n  \"up\": true\n}\n",
        );
        commit_local_change(
            &local,
            "launcher/package-lock.json",
            "{\n  \"fork\": true\n}\n",
        );
        refetch_upstream(&local);

        // Simulate a leftover in-progress merge by writing a MERGE_HEAD sentinel
        // (the only thing the bail probe checks). Point it at the fetched tip.
        let their_sha = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        std::fs::write(
            local.join(".git").join("MERGE_HEAD"),
            format!("{}\n", their_sha),
        )
        .unwrap();

        let head_before = {
            let out = StdCommand::new("git")
                .args(["rev-parse", "HEAD"])
                .current_dir(&local)
                .output()
                .unwrap();
            String::from_utf8_lossy(&out.stdout).trim().to_string()
        };

        let outcome = resolve_generated_files_to_upstream(&local, "main").await;
        assert!(
            !outcome.reconcile_committed
                && outcome.took_upstream.is_empty()
                && outcome.restored_worktree.is_empty(),
            "a reconcile over an in-progress merge must be a total no-op; got {:?}",
            (
                outcome.reconcile_committed,
                &outcome.took_upstream,
                &outcome.restored_worktree
            )
        );
        let head_after = {
            let out = StdCommand::new("git")
                .args(["rev-parse", "HEAD"])
                .current_dir(&local)
                .output()
                .unwrap();
            String::from_utf8_lossy(&out.stdout).trim().to_string()
        };
        assert_eq!(
            head_before, head_after,
            "the reconcile must not create a commit while a merge is in progress"
        );
    }

    // ───── Differential (MODAL → AUTO-RESOLVED) ─────

    /// Build the incident repo state: seeded generated files, upstream ships a
    /// new lockfile, the fork COMMITTED a divergent lockfile bump. Returns the
    /// clone. Used by tests 14/15.
    fn incident_committed_lockfile_divergence(tmp: &tempfile::TempDir, local: &Path) {
        let seed = tmp.path().join("seed");
        seed_generated_files(&seed, local);
        push_upstream_change(
            &seed,
            local,
            "launcher/package-lock.json",
            "{\n  \"immutable\": \"4.3.9\",\n  \"upstream\": true\n}\n",
        );
        commit_local_change(
            local,
            "launcher/package-lock.json",
            "{\n  \"mermaid\": \"11.16.0\",\n  \"fork\": true\n}\n",
        );
        refetch_upstream(local);
    }

    /// (14) BASELINE — WITHOUT the reconcile, committed lockfile divergence is
    /// FfOnly (pins today's modal behaviour).
    #[tokio::test]
    async fn plan_baseline_generated_committed_divergence_is_ffonly() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        incident_committed_lockfile_divergence(&_tmp, &local);

        // No reconcile run. Both committed sides changed the same block →
        // merge-tree conflicts → FfOnly (the modal, today).
        let plan = resolve_divergence_pull_plan(&local, "main", false, false).await;
        assert_eq!(
            plan,
            PullPlan::FfOnly,
            "WITHOUT the reconcile, committed lockfile divergence must be FfOnly (today's modal)"
        );
    }

    /// (15) FLIP — after the reconcile, RealMerge; executing pull_args succeeds,
    /// the lockfile == upstream, and the fork's commit is an ancestor of the
    /// merge commit.
    #[tokio::test]
    async fn plan_after_reconcile_is_realmerge_and_pull_succeeds() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        incident_committed_lockfile_divergence(&_tmp, &local);

        let fork_commit = {
            let out = StdCommand::new("git")
                .args(["rev-parse", "HEAD"])
                .current_dir(&local)
                .output()
                .unwrap();
            String::from_utf8_lossy(&out.stdout).trim().to_string()
        };

        // Run the reconcile (incident shape: no A0 commit).
        let outcome = resolve_generated_files_to_upstream(&local, "main").await;
        assert!(
            outcome.reconcile_committed,
            "reconcile must commit for the incident shape"
        );

        // Plan now flips to RealMerge.
        let plan =
            resolve_divergence_pull_plan(&local, "main", false, outcome.reconcile_committed).await;
        assert_eq!(
            plan,
            PullPlan::RealMerge,
            "after reconcile the plan must RealMerge"
        );

        // Execute the pull_args → exit 0.
        let args = plan.pull_args(crate::commands::self_update::VCO_UPSTREAM_REMOTE, "main");
        let pull = StdCommand::new("git")
            .args(&args)
            .current_dir(&local)
            .output()
            .unwrap();
        assert!(
            pull.status.success(),
            "the RealMerge pull must succeed; stdout={} stderr={}",
            String::from_utf8_lossy(&pull.stdout),
            String::from_utf8_lossy(&pull.stderr)
        );

        // lockfile now == upstream's shipped copy (carries the immutable pin).
        let on_disk = std::fs::read_to_string(local.join("launcher/package-lock.json")).unwrap();
        assert!(
            on_disk.contains("immutable") && on_disk.contains("4.3.9"),
            "the merged lockfile must be upstream's (security pin present); got {on_disk}"
        );

        // The fork's original commit is an ancestor of the new HEAD (merge
        // commit) — data-safety preserved through the merge.
        let anc = StdCommand::new("git")
            .args(["merge-base", "--is-ancestor", &fork_commit, "HEAD"])
            .current_dir(&local)
            .status()
            .unwrap();
        assert!(
            anc.success(),
            "the fork's original commit must remain an ancestor of HEAD"
        );
    }

    /// (16) A0 commit + generated reconcile commit → plan ≠ RebaseAutostash; a
    /// clean A0 fold routes RealMerge (pins the §5 end-tree reasoning).
    #[tokio::test]
    async fn a0_commit_plus_generated_reconcile_routes_probe_not_rebase() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");
        seed_generated_files(&seed, &local);

        // Upstream ships: a new lockfile AND a NON-overlapping edit to a
        // user-editable file (knowledge/concepts/foo.md, first line) — the A0
        // case where the user's edit and upstream's edit sit in disjoint
        // regions (clean fold). We deliberately use a KG node, NOT CLAUDE.md:
        // the reconcile's audit deferral injects a reminder block into CLAUDE.md
        // (a side-effect of the emitter), which would spuriously re-dirty
        // CLAUDE.md and contaminate the §5 decision this test isolates.
        std::fs::write(
            seed.join("launcher/package-lock.json"),
            "{\n  \"upstream\": true\n}\n",
        )
        .unwrap();
        // base is "# foo\nstart\n". Upstream rewrites ONLY line 1 (the header),
        // leaving "start" untouched.
        std::fs::write(
            seed.join("knowledge/concepts/foo.md"),
            "# foo UPSTREAM\nstart\n",
        )
        .unwrap();
        run_git(&seed, &["add", "."]);
        run_git(&seed, &["commit", "-m", "upstream: lockfile + kg header"]);
        run_git(&seed, &["push", "origin", "main"]);
        run_git(&local, &["fetch", "vco_upstream"]);

        // Fork COMMITS: a divergent lockfile bump AND a non-overlapping APPEND
        // to the SAME KG node (keeps line 1 + "start", appends a new tail line)
        // — the disjoint-region case A0 folds cleanly (upstream touched line 1,
        // fork touched the tail; git 3-way merges both).
        write_local_mod(
            &local,
            "launcher/package-lock.json",
            "{\n  \"fork\": true\n}\n",
        );
        write_local_mod(
            &local,
            "knowledge/concepts/foo.md",
            "# foo\nstart\nFORK APPEND\n",
        );
        run_git(&local, &["add", "."]);
        run_git(
            &local,
            &["commit", "-m", "fork: lockfile bump + A0-style kg edit"],
        );
        refetch_upstream(&local);

        // Reconcile the generated lockfile (creates the take-upstream commit).
        let outcome = resolve_generated_files_to_upstream(&local, "main").await;
        assert!(
            outcome.reconcile_committed,
            "the generated reconcile must commit"
        );

        // pre_merge_committed=true (A0 committed) + reconcile_committed=true →
        // must NOT short-circuit to RebaseAutostash; the end-trees are clean
        // (identical lockfile blobs both sides, disjoint CLAUDE.md regions) →
        // RealMerge.
        let plan = resolve_divergence_pull_plan(&local, "main", true, true).await;
        assert_ne!(
            plan,
            PullPlan::RebaseAutostash,
            "compound A0+reconcile must fall through to the merge-tree probe, not the rebase arm"
        );
        assert_eq!(
            plan,
            PullPlan::RealMerge,
            "with a clean A0 fold and reconciled generated blobs the probe must RealMerge (§5)"
        );
    }

    /// (17) differential control on the signature change: pre_merge_committed
    /// true + reconcile false → RebaseAutostash (unchanged rebase arm).
    #[tokio::test]
    async fn rebase_arm_unchanged_without_reconcile() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let plan = resolve_divergence_pull_plan(&local, "main", true, false).await;
        assert_eq!(
            plan,
            PullPlan::RebaseAutostash,
            "pre_merge_committed=true with NO reconcile commit must still route to the rebase arm"
        );
    }

    /// (18) source-conflict control: BOTH a generated lockfile divergence AND a
    /// committed SOURCE-file conflict → reconcile the lockfile, plan STAYS
    /// FfOnly (the divergent SOURCE file keeps the modal).
    #[tokio::test]
    async fn plan_source_conflict_stays_ffonly_after_reconcile() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");
        seed_generated_files(&seed, &local);

        // Upstream: new lockfile + a same-line CLAUDE.md rewrite (a real source
        // conflict against the fork).
        std::fs::write(
            seed.join("launcher/package-lock.json"),
            "{\n  \"up\": true\n}\n",
        )
        .unwrap();
        std::fs::write(seed.join("CLAUDE.md"), "# base\nUPSTREAM LINE\nLine B\n").unwrap();
        run_git(&seed, &["add", "."]);
        run_git(
            &seed,
            &["commit", "-m", "upstream: lockfile + conflicting source"],
        );
        run_git(&seed, &["push", "origin", "main"]);
        run_git(&local, &["fetch", "vco_upstream"]);

        // Fork COMMITS: a lockfile bump AND a conflicting same-line CLAUDE.md edit.
        write_local_mod(
            &local,
            "launcher/package-lock.json",
            "{\n  \"fork\": true\n}\n",
        );
        write_local_mod(&local, "CLAUDE.md", "# base\nFORK LINE\nLine B\n");
        run_git(&local, &["add", "."]);
        run_git(
            &local,
            &["commit", "-m", "fork: lockfile + conflicting source"],
        );
        refetch_upstream(&local);

        let outcome = resolve_generated_files_to_upstream(&local, "main").await;
        assert!(
            outcome.reconcile_committed,
            "the lockfile must reconcile-commit"
        );

        // Even after reconciling the lockfile, the source conflict keeps FfOnly.
        let plan =
            resolve_divergence_pull_plan(&local, "main", false, outcome.reconcile_committed).await;
        assert_eq!(
            plan,
            PullPlan::FfOnly,
            "a genuine committed SOURCE-file conflict must keep the modal (FfOnly) even after \
             the generated files reconcile"
        );
    }

    /// (19) committed-divergent blob under launcher/dist/** → baseline FfOnly,
    /// post-reconcile RealMerge (closes the committed-dist case).
    #[tokio::test]
    async fn dist_committed_divergence_reconciles() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");
        seed_generated_files(&seed, &local);

        let dist_rel = "launcher/dist/linux-x64/vct-hub";
        // Upstream ships a refreshed binary.
        push_upstream_change(&seed, &local, dist_rel, "UPSTREAM-BINARY-v2\n");
        // Fork COMMITS a locally-rebuilt binary (byte-different).
        commit_local_change(&local, dist_rel, "FORK-REBUILT-BINARY\n");
        refetch_upstream(&local);

        // Baseline: FfOnly (committed binary divergence → merge-tree conflict).
        let baseline = resolve_divergence_pull_plan(&local, "main", false, false).await;
        assert_eq!(
            baseline,
            PullPlan::FfOnly,
            "committed dist divergence must be FfOnly WITHOUT the reconcile (today's B4 modal)"
        );

        // Reconcile → RealMerge.
        let outcome = resolve_generated_files_to_upstream(&local, "main").await;
        assert!(
            outcome.reconcile_committed,
            "the committed dist binary must reconcile-commit; took={:?}",
            outcome.took_upstream
        );
        assert!(
            outcome.took_upstream.contains(&dist_rel.to_string()),
            "the dist binary must be in took_upstream; got {:?}",
            outcome.took_upstream
        );
        let plan =
            resolve_divergence_pull_plan(&local, "main", false, outcome.reconcile_committed).await;
        assert_eq!(
            plan,
            PullPlan::RealMerge,
            "after reconciling the committed dist binary the plan must RealMerge"
        );
    }

    /// (MINOR-1) upstream changed CLAUDE.md (top region) AND the fork has a
    /// committed lockfile divergence. The reconcile must (a) still auto-resolve
    /// the lockfile (RealMerge, not the modal), and (b) NOT self-inflict a
    /// CLAUDE.md-driven modal by dirtying the tracked CLAUDE.md via a pre-pull
    /// deferral emit — the fix moved the emit to the CALL-SITE (post-pull). We
    /// prove the reconcile fn leaves CLAUDE.md un-dirtied and the plan flips to
    /// RealMerge; the emit is invoked explicitly AFTER, mirroring the real flow.
    #[tokio::test]
    async fn reconcile_does_not_self_inflict_claude_md_modal() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");
        seed_generated_files(&seed, &local);

        // Upstream ships a NEW lockfile (the take-upstream class) AND rewrites
        // the FIRST line of CLAUDE.md — the exact incident's top-region churn.
        std::fs::write(
            seed.join("launcher/package-lock.json"),
            "{\n  \"up\": true\n}\n",
        )
        .unwrap();
        std::fs::write(
            seed.join("CLAUDE.md"),
            "# UPSTREAM HEADER\nLine A\nLine B\n",
        )
        .unwrap();
        run_git(&seed, &["add", "."]);
        run_git(
            &seed,
            &["commit", "-m", "upstream: lockfile + CLAUDE.md header"],
        );
        run_git(&seed, &["push", "origin", "main"]);
        run_git(&local, &["fetch", "vco_upstream"]);

        // Fork COMMITS ONLY a divergent lockfile bump (CLAUDE.md is UNCHANGED
        // locally — a clean fork on that file). This isolates the self-inflict
        // hazard: if the reconcile emitted a deferral pre-pull it would inject a
        // reminder block into CLAUDE.md, making the otherwise-clean CLAUDE.md
        // tracked-modified and contaminating the pop-conflict-risk set.
        commit_local_change(
            &local,
            "launcher/package-lock.json",
            "{\n  \"fork\": true\n}\n",
        );
        refetch_upstream(&local);

        // Baseline: WITHOUT the reconcile the committed lockfile divergence is
        // FfOnly (today's modal).
        let baseline = resolve_divergence_pull_plan(&local, "main", false, false).await;
        assert_eq!(
            baseline,
            PullPlan::FfOnly,
            "baseline must be FfOnly (the modal)"
        );

        // Run the reconcile. It must NOT dirty CLAUDE.md (the emit is deferred to
        // the call-site).
        let outcome = resolve_generated_files_to_upstream(&local, "main").await;
        assert!(
            outcome.reconcile_committed,
            "the lockfile must reconcile-commit"
        );

        // (b) CLAUDE.md must be un-dirtied by the reconcile fn — no self-inflicted
        // pop-conflict-risk contribution.
        let claude_status = StdCommand::new("git")
            .args(["status", "--porcelain", "--", "CLAUDE.md"])
            .current_dir(&local)
            .output()
            .unwrap();
        assert!(
            String::from_utf8_lossy(&claude_status.stdout)
                .trim()
                .is_empty(),
            "the reconcile must NOT dirty CLAUDE.md (self-inflicted modal risk); got {}",
            String::from_utf8_lossy(&claude_status.stdout)
        );

        // (a) the plan flips to RealMerge — the lockfile auto-resolves, no modal.
        let plan =
            resolve_divergence_pull_plan(&local, "main", false, outcome.reconcile_committed).await;
        assert_eq!(
            plan,
            PullPlan::RealMerge,
            "after reconciling the lockfile the plan must RealMerge even with upstream CLAUDE.md \
             churn (no self-inflicted CLAUDE.md modal)"
        );

        // The real pull the plan produces must exit 0 (upstream's CLAUDE.md
        // fast-forwards onto the fork's unchanged CLAUDE.md — no conflict).
        let args = plan.pull_args(crate::commands::self_update::VCO_UPSTREAM_REMOTE, "main");
        let pull = StdCommand::new("git")
            .args(&args)
            .current_dir(&local)
            .output()
            .unwrap();
        assert!(
            pull.status.success(),
            "the RealMerge pull must exit 0; stdout={} stderr={}",
            String::from_utf8_lossy(&pull.stdout),
            String::from_utf8_lossy(&pull.stderr)
        );

        // The call-site emit runs AFTER the pull (dirtying CLAUDE.md now is
        // harmless — the pull is done, install.py --update self-clears it).
        emit_generated_reconcile_deferrals(&local, &outcome);
    }

    // ───── Audit (22) ─────

    /// (22) the deferral names each path, action, short theirs-sha, and recovery
    /// text; parses under the DeferralReport shape. The text builder is tested
    /// directly (no Python), and the full emit round-trip is tested via the
    /// vco_lib bridge when Python is available.
    #[test]
    fn reconcile_deferral_text_names_paths_action_and_recovery() {
        let outcome = GeneratedReconcileOutcome {
            took_upstream: vec!["launcher/package-lock.json".to_string()],
            restored_worktree: vec!["launcher/src-tauri/Cargo.lock".to_string()],
            reconcile_committed: true,
            theirs_sha: "7b255dd1234567890".to_string(),
        };
        let (title, detected, why, cmd) =
            build_generated_reconcile_deferral_text(&outcome, "7b255dd1234567890");

        assert!(title.contains("2"), "title must count both paths: {title}");
        assert!(
            title.contains("take-upstream"),
            "title names the bias: {title}"
        );
        // Each path appears.
        assert!(
            detected.contains("launcher/package-lock.json"),
            "committed path in detected"
        );
        assert!(
            detected.contains("launcher/src-tauri/Cargo.lock"),
            "worktree path in detected"
        );
        // Action labels.
        assert!(
            detected.contains("took-upstream @ 7b255dd"),
            "took-upstream action + short sha"
        );
        assert!(
            detected.contains("dropped-local-regeneration"),
            "dropped-local-regeneration action label"
        );
        // Recovery text (§6.1).
        assert!(
            why.contains("git checkout <sha> -- <path>") || why.contains("git log -- <path>"),
            "committed-case recovery must be named: {why}"
        );
        assert!(
            cmd.contains("npm install") && cmd.contains("cargo build"),
            "worktree-case regeneration commands must be named: {cmd}"
        );
    }

    /// (22-bridge) the full emit round-trip through vco_lib.deferral_emit —
    /// asserts the entry lands under the DeferralReport shape (frontmatter
    /// condition_id + section) and names the paths. Skipped when Python /
    /// vco_lib is unavailable (mirrors
    /// `pre_merge_emits_deferral_via_python_bridge_in_correct_shape`).
    #[test]
    fn reconcile_writes_deferral_naming_paths_and_recovery() {
        if vct_launcher_core::python_resolve::resolve_python_for_vco_lib_str().is_none() {
            eprintln!("skipping: no python on PATH");
            return;
        }
        let manifest_dir = env!("CARGO_MANIFEST_DIR");
        let workspace_root = Path::new(manifest_dir)
            .parent()
            .and_then(|p| p.parent())
            .map(|p| p.to_path_buf())
            .expect("locate workspace root");
        if !workspace_root
            .join("vco_lib")
            .join("deferral_report.py")
            .is_file()
        {
            eprintln!("skipping: vco_lib/deferral_report.py not findable from manifest dir");
            return;
        }

        // Write into a temp folder that has vco_lib importable (copy the .py).
        let tmp = tempfile::tempdir().unwrap();
        let fake_install = tmp.path().to_path_buf();
        std::fs::create_dir_all(fake_install.join(".claude").join("context")).unwrap();
        std::fs::create_dir_all(fake_install.join("vco_lib")).unwrap();
        for entry in std::fs::read_dir(workspace_root.join("vco_lib")).unwrap() {
            let entry = entry.unwrap();
            if entry.file_type().unwrap().is_file()
                && entry.path().extension().map(|e| e == "py").unwrap_or(false)
            {
                std::fs::copy(
                    entry.path(),
                    fake_install.join("vco_lib").join(entry.file_name()),
                )
                .unwrap();
            }
        }

        let outcome = GeneratedReconcileOutcome {
            took_upstream: vec!["launcher/package-lock.json".to_string()],
            restored_worktree: vec!["launcher/dist/linux-x64/vct-hub".to_string()],
            reconcile_committed: true,
            theirs_sha: "7b255dd1234567890".to_string(),
        };
        emit_generated_reconcile_deferrals(&fake_install, &outcome);

        let deferred = fake_install
            .join(".claude")
            .join("context")
            .join("UPDATE_DEFERRED.md");
        assert!(
            deferred.exists(),
            "expected UPDATE_DEFERRED.md at {}",
            deferred.display()
        );
        let body = std::fs::read_to_string(&deferred).unwrap();
        assert!(
            body.contains("## generated_files_reconciled"),
            "missing condition_id header in {body}"
        );
        assert!(
            body.contains("condition_ids: [generated_files_reconciled]"),
            "frontmatter must carry the condition id in {body}"
        );
        assert!(
            body.contains("launcher/package-lock.json"),
            "committed path must appear in {body}"
        );
        assert!(
            body.contains("launcher/dist/linux-x64/vct-hub"),
            "worktree path must appear in {body}"
        );
        assert!(
            body.contains("took-upstream @ 7b255dd"),
            "action + short sha in {body}"
        );
    }

    // ───── Integration (Phase 3): end-to-end incident repro ─────

    /// Copy the workspace's `vco_lib/*.py` into `dest/vco_lib/` so the
    /// deferral emitter (which shells `python -c "import vco_lib..."` with
    /// `sys_path_root = install_path`) can resolve the namespace package from
    /// inside the scratch clone. Returns false when Python or the source
    /// `vco_lib` are unavailable (caller then skips the deferral assertion).
    /// Mirrors the setup in `reconcile_writes_deferral_naming_paths_and_recovery`.
    fn install_vco_lib_into(dest: &Path) -> bool {
        if vct_launcher_core::python_resolve::resolve_python_for_vco_lib_str().is_none() {
            return false;
        }
        let manifest_dir = env!("CARGO_MANIFEST_DIR");
        let workspace_root = match Path::new(manifest_dir).parent().and_then(|p| p.parent()) {
            Some(p) => p.to_path_buf(),
            None => return false,
        };
        let src = workspace_root.join("vco_lib");
        if !src.join("deferral_report.py").is_file() {
            return false;
        }
        let dest_lib = dest.join("vco_lib");
        if std::fs::create_dir_all(&dest_lib).is_err() {
            return false;
        }
        for entry in std::fs::read_dir(&src).unwrap() {
            let entry = entry.unwrap();
            if entry.file_type().unwrap().is_file()
                && entry.path().extension().map(|e| e == "py").unwrap_or(false)
            {
                let _ = std::fs::copy(entry.path(), dest_lib.join(entry.file_name()));
            }
        }
        true
    }

    fn head_sha(repo: &Path) -> String {
        let out = StdCommand::new("git")
            .args(["rev-parse", "HEAD"])
            .current_dir(repo)
            .output()
            .unwrap();
        String::from_utf8_lossy(&out.stdout).trim().to_string()
    }

    /// (Integration) The FULL v0.2.87 → v0.2.88 incident reproduced end-to-end
    /// against real git: a fork with COMMITTED dep-bump divergence on BOTH
    /// `launcher/package.json` + `launcher/package-lock.json`, an upstream that
    /// advanced with a CONFLICTING lockfile/package.json refresh AND a
    /// `launcher/dist/**` binary blob, run through the REAL update-flow
    /// functions in order:
    ///   `auto_restore_byte_identical_tracked_mods` (F1)
    ///   → `resolve_generated_files_to_upstream` (the reconcile)
    ///   → `resolve_divergence_pull_plan(.., false, reconcile_committed)`
    ///   → execute the resulting `pull_args`.
    ///
    /// UNIQUE vs the Phase-1 unit tests (do NOT duplicate them):
    ///   - test 15 (`plan_after_reconcile_is_realmerge_and_pull_succeeds`) runs
    ///     the reconcile→plan→pull chain for a SINGLE lockfile only, and does
    ///     NOT run F1 first nor assert the deferral;
    ///   - test 19 (`dist_committed_divergence_reconciles`) covers a committed
    ///     dist blob but stops at the plan (no real pull, no history check);
    ///   - test 18 (`plan_source_conflict_stays_ffonly_after_reconcile`) is the
    ///     source-conflict control on a lockfile-only shape.
    /// This test is the one place the WHOLE incident shape (multi-file committed
    /// bumps + a dist refresh) goes through the REAL flow order (F1 included),
    /// executes the REAL pull, verifies the fork's ORIGINAL commit stays
    /// reachable in history, AND checks the audit deferral was written — the
    /// commit-real-bumps → real-pull → real-history-check the unit tests don't.
    #[tokio::test]
    async fn integration_incident_generated_divergence_auto_resolves_end_to_end() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");
        seed_generated_files(&seed, &local);

        // (1) Advance UPSTREAM: a conflicting lockfile refresh carrying the
        //     immutable HIGH-advisory pin, a conflicting package.json version
        //     bump, and a launcher/dist/** binary blob refresh — all in one
        //     release commit (the v0.2.88 shape).
        std::fs::write(
            seed.join("launcher/package-lock.json"),
            "{\n  \"name\": \"vct\",\n  \"lockfileVersion\": 3,\n  \
             \"immutable\": \"4.3.9\",\n  \"upstream\": true\n}\n",
        )
        .unwrap();
        std::fs::write(
            seed.join("launcher/package.json"),
            "{\n  \"name\": \"vct\",\n  \"version\": \"0.2.88\",\n  \
             \"dependencies\": {\n    \"mermaid\": \"11.15.0\"\n  }\n}\n",
        )
        .unwrap();
        std::fs::write(
            seed.join("launcher/dist/linux-x64/vct-hub"),
            "UPSTREAM-BINARY-v0.2.88\n",
        )
        .unwrap();
        run_git(&seed, &["add", "."]);
        run_git(
            &seed,
            &[
                "commit",
                "-m",
                "upstream v0.2.88: lockfile + package.json + dist refresh",
            ],
        );
        run_git(&seed, &["push", "origin", "main"]);
        run_git(&local, &["fetch", "vco_upstream"]);

        // (2) Fork COMMITS the field-observed local divergence: mermaid/supabase/
        //     marked-style dep bumps on the SAME lines, different content from
        //     upstream — no release rationale, exactly the incident.
        std::fs::write(
            local.join("launcher/package-lock.json"),
            "{\n  \"name\": \"vct\",\n  \"lockfileVersion\": 3,\n  \
             \"mermaid\": \"11.16.0\",\n  \"fork\": true\n}\n",
        )
        .unwrap();
        std::fs::write(
            local.join("launcher/package.json"),
            "{\n  \"name\": \"vct\",\n  \"version\": \"0.2.87\",\n  \
             \"dependencies\": {\n    \"mermaid\": \"11.16.0\",\n    \
             \"@supabase/supabase-js\": \"2.110.7\",\n    \"marked\": \"18.0.6\"\n  }\n}\n",
        )
        .unwrap();
        run_git(&local, &["add", "."]);
        run_git(
            &local,
            &[
                "commit",
                "-m",
                "fork: local dep bumps (mermaid/supabase/marked)",
            ],
        );
        refetch_upstream(&local);

        // Capture the fork's ORIGINAL divergence commit (the data-safety anchor)
        // and its blobs BEFORE any reconcile.
        let fork_commit = head_sha(&local);
        let fork_lock_blob = blob_at(&local, &fork_commit, "launcher/package-lock.json");
        let fork_pkg_blob = blob_at(&local, &fork_commit, "launcher/package.json");

        // Make the deferral (assertion e) checkable by putting vco_lib inside
        // the scratch clone (best-effort; assertion skipped if Python absent).
        let deferral_checkable = install_vco_lib_into(&local);

        // ── BASELINE (test-14 discipline): on THIS exact repo state, WITHOUT
        //    running the reconcile, the plan is FfOnly (the pre-fix B4 modal).
        //    Both sides changed the same committed generated blocks → the
        //    merge-tree probe conflicts → FfOnly. Evaluating the plan is pure
        //    (no mutation), so computing it here does not perturb the real flow
        //    executed below on the same clone.
        let baseline_plan = resolve_divergence_pull_plan(&local, "main", false, false).await;
        assert_eq!(
            baseline_plan,
            PullPlan::FfOnly,
            "BASELINE: without the reconcile the committed generated divergence must be FfOnly \
             (the pre-fix B4 modal) — proving the flip below is real"
        );

        // ── REAL FLOW, in order ──────────────────────────────────────────────

        // (F1) byte-identical restore first. The incident blobs are byte-
        //      DIFFERENT + committed, so F1 restores nothing — but it runs in
        //      the live flow, so it runs here (must not error / must not
        //      un-diverge anything on its own).
        let f1_restored = auto_restore_byte_identical_tracked_mods(&local, "main").await;
        assert_eq!(
            f1_restored, 0,
            "F1 is byte-identity + uncommitted-only gated; the byte-different committed \
             incident files are structurally beyond it"
        );

        // (reconcile) take-upstream for the committed generated files, folded
        //             into ONE synthetic commit.
        let outcome = resolve_generated_files_to_upstream(&local, "main").await;
        assert!(
            outcome.reconcile_committed,
            "the reconcile must create a take-upstream commit for the committed generated \
             divergence; took={:?}",
            outcome.took_upstream
        );
        assert!(
            outcome
                .took_upstream
                .contains(&"launcher/package-lock.json".to_string())
                && outcome
                    .took_upstream
                    .contains(&"launcher/package.json".to_string()),
            "both incident files must be taken from upstream; got {:?}",
            outcome.took_upstream
        );

        // (plan) — the incident shape (no A0 commit): reconcile committed →
        //         end-trees clean → RealMerge.
        let plan =
            resolve_divergence_pull_plan(&local, "main", false, outcome.reconcile_committed).await;
        // ASSERT (a): plan == RealMerge (NOT the pre-fix FfOnly).
        assert_eq!(
            plan,
            PullPlan::RealMerge,
            "after the reconcile the incident plan must flip to RealMerge (was FfOnly)"
        );

        // (execute) the REAL pull the plan produces.
        let args = plan.pull_args(crate::commands::self_update::VCO_UPSTREAM_REMOTE, "main");
        let pull = StdCommand::new("git")
            .args(&args)
            .current_dir(&local)
            .output()
            .unwrap();
        // ASSERT (b): the real `git pull` exits 0 — no conflict, no modal.
        assert!(
            pull.status.success(),
            "the RealMerge pull must exit 0 (no conflict); stdout={} stderr={}",
            String::from_utf8_lossy(&pull.stdout),
            String::from_utf8_lossy(&pull.stderr)
        );

        // (emit) v0.2.89 MINOR-1: the call-site emits the audit deferral AFTER
        // the pull succeeds (mirroring the real update surfaces) — NOT inside
        // resolve_generated_files_to_upstream. Assertion (e) below checks it.
        emit_generated_reconcile_deferrals(&local, &outcome);

        // ASSERT (c): after the pull, package-lock.json + package.json blobs ==
        //             upstream's shipped copies (the security pin + upstream
        //             version present).
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let merged_lock =
            std::fs::read_to_string(local.join("launcher/package-lock.json")).unwrap();
        let merged_pkg = std::fs::read_to_string(local.join("launcher/package.json")).unwrap();
        assert_eq!(
            merged_lock,
            blob_at(&local, &theirs, "launcher/package-lock.json"),
            "the merged lockfile must equal upstream's shipped blob"
        );
        assert_eq!(
            merged_pkg,
            blob_at(&local, &theirs, "launcher/package.json"),
            "the merged package.json must equal upstream's shipped blob"
        );
        assert!(
            merged_lock.contains("immutable") && merged_lock.contains("4.3.9"),
            "upstream's security pin must be present after the merge; got {merged_lock}"
        );

        // ASSERT (d): the fork's ORIGINAL dep-bump commit is still reachable in
        //             history — the data-safety guarantee. `git log` finds it
        //             AND it is an ancestor of the new (merge) HEAD.
        let log_finds_fork = StdCommand::new("git")
            .args(["log", "--format=%H"])
            .current_dir(&local)
            .output()
            .unwrap();
        assert!(
            String::from_utf8_lossy(&log_finds_fork.stdout).contains(&fork_commit),
            "the fork's original commit must remain reachable via git log (data-safety)"
        );
        let is_ancestor = StdCommand::new("git")
            .args(["merge-base", "--is-ancestor", &fork_commit, "HEAD"])
            .current_dir(&local)
            .status()
            .unwrap();
        assert!(
            is_ancestor.success(),
            "the fork's original commit must remain an ancestor of the merged HEAD"
        );
        // And the fork's original blobs are still recoverable from that commit.
        assert_eq!(
            blob_at(&local, &fork_commit, "launcher/package-lock.json"),
            fork_lock_blob,
            "the fork's original lockfile blob must be recoverable from history"
        );
        assert_eq!(
            blob_at(&local, &fork_commit, "launcher/package.json"),
            fork_pkg_blob,
            "the fork's original package.json blob must be recoverable from history"
        );

        // ASSERT (e): a `generated_files_reconciled` deferral entry was written
        //             naming the reconciled paths (skipped if Python absent).
        if deferral_checkable {
            let deferred = local
                .join(".claude")
                .join("context")
                .join("UPDATE_DEFERRED.md");
            assert!(
                deferred.exists(),
                "the reconcile must write UPDATE_DEFERRED.md at {}",
                deferred.display()
            );
            let body = std::fs::read_to_string(&deferred).unwrap();
            assert!(
                body.contains("## generated_files_reconciled"),
                "the deferral must carry the generated_files_reconciled condition id; got {body}"
            );
            assert!(
                body.contains("launcher/package-lock.json")
                    && body.contains("launcher/package.json"),
                "the deferral must name both reconciled incident paths; got {body}"
            );
            assert!(
                body.contains("took-upstream @ "),
                "the deferral must record the take-upstream action; got {body}"
            );
        } else {
            eprintln!(
                "skipping deferral assertion (e): python/vco_lib unavailable in scratch clone"
            );
        }
    }

    /// (Integration CONTROL) A repo whose committed divergence is on a SOURCE
    /// file (`vco_lib/foo.py`) — NOT an allowlisted generated file — still
    /// returns FfOnly AFTER the reconcile runs. Source stays modal: the
    /// reconcile touches nothing outside its allowlist, so a genuine source
    /// breakage signal is never silently swallowed. (This is the source-side
    /// counterpart to the differential flip proven above; test 18 covers the
    /// MIXED lockfile+source shape, this isolates the pure-source case through
    /// the real reconcile call.)
    #[tokio::test]
    async fn integration_committed_source_divergence_stays_modal_after_reconcile() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let seed = _tmp.path().join("seed");

        // Upstream + fork both change the SAME line of a protected source file.
        push_upstream_change(
            &seed,
            &local,
            "vco_lib/foo.py",
            "def upstream(): return 1\n",
        );
        commit_local_change(&local, "vco_lib/foo.py", "def fork(): return 2\n");
        refetch_upstream(&local);

        // Run the reconcile — it must find nothing to do (source is not in the
        // generated allowlist) and must NOT create a commit.
        let outcome = resolve_generated_files_to_upstream(&local, "main").await;
        assert!(
            !outcome.reconcile_committed,
            "the reconcile must NOT commit for a pure committed-source divergence; took={:?}",
            outcome.took_upstream
        );
        assert!(
            outcome.took_upstream.is_empty() && outcome.restored_worktree.is_empty(),
            "the reconcile must leave the source file untouched; took={:?} restored={:?}",
            outcome.took_upstream,
            outcome.restored_worktree
        );

        // Plan STILL FfOnly → the modal is the honest surface for the real
        // source breakage.
        let plan =
            resolve_divergence_pull_plan(&local, "main", false, outcome.reconcile_committed).await;
        assert_eq!(
            plan,
            PullPlan::FfOnly,
            "a committed SOURCE-file divergence must keep the modal (FfOnly) even after the \
             generated reconcile runs"
        );
    }

    // -----------------------------------------------------------------
    // v0.2.95 R1 — RENDERED_LOCAL (keep-local + re-render) tests
    // -----------------------------------------------------------------

    /// The rendered body an install writes over the tracked stub: the user's own
    /// text OUTSIDE the AUTO markers plus the rendered template between them.
    /// That outside text is uncommitted and exists NOWHERE else, which is what
    /// makes keeping the working-tree copy load-bearing.
    fn rendered_claude_md(auto_body: &str) -> String {
        format!(
            "# My project rules\n\nNEVER lose this line.\n\n\
             <!-- BEGIN: AUTO (rendered) -->\n{}\n<!-- END: AUTO -->\n\n\
             ## My tail section\n",
            auto_body
        )
    }

    /// Does `git status --porcelain` show an unmerged (`UU`/`AA`/...) entry?
    fn has_unmerged_entry(repo: &Path) -> bool {
        let out = StdCommand::new("git")
            .args(["status", "--porcelain"])
            .current_dir(repo)
            .output()
            .expect("git status");
        String::from_utf8_lossy(&out.stdout).lines().any(|l| {
            let b = l.as_bytes();
            b.len() >= 2 && (b[0] == b'U' || b[1] == b'U' || (b[0] == b'A' && b[1] == b'A'))
        })
    }

    #[test]
    fn rendered_root_files_table_parses() {
        // The table is compile-time embedded, so a defect here can only be a
        // source defect — which is precisely why it must fail in `cargo test`
        // rather than at a user's update.
        let files = rendered_root_files();
        assert!(
            !files.is_empty(),
            "the table must declare at least one entry"
        );
        assert!(
            files.iter().any(|e| e.path == "CLAUDE.md"),
            "CLAUDE.md is the canonical rendered root file; table: {:?}",
            files
        );
        let claude = files.iter().find(|e| e.path == "CLAUDE.md").unwrap();
        assert_eq!(
            claude.template, "templates/ORCHESTRATOR-CLAUDE.md.template",
            "the template path is what the deferral row names"
        );
        assert!(
            rendered_state_file_rel_path().starts_with(".claude/state/"),
            "the hand-off state file must live under the gitignored .claude/state/ \
             so writing it cannot dirty the tree the pull is about to merge; got {}",
            rendered_state_file_rel_path()
        );
        // Case/separator folding matches vco_lib/rendered_root_files.py.
        assert!(is_rendered_root_file("CLAUDE.md"));
        assert!(is_rendered_root_file("claude.md"));
        assert!(!is_rendered_root_file("README.md"));
        assert!(!is_rendered_root_file("knowledge/concepts/foo.md"));
    }

    #[test]
    fn rendered_and_generated_classes_are_disjoint() {
        // One path, one bias. RENDERED_LOCAL keeps the working-tree copy;
        // GENERATED_RELEASE_CONTROLLED discards it. A path in both would mean
        // the take-upstream leg silently dropping user content.
        let generated = build_generated_release_controlled_globset().expect("globset");
        for entry in rendered_root_files() {
            assert!(
                !is_generated_release_controlled(&entry.path, &generated),
                "{} is RENDERED (keep-local) and must never be classified \
                 generated/release-controlled (take-upstream)",
                entry.path
            );
        }
    }

    #[tokio::test]
    async fn rendered_reconcile_keeps_local_and_the_pull_then_lands_without_conflict() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        // The install renders CLAUDE.md over the tracked stub (uncommitted —
        // the universal state of an installed clone).
        let rendered = rendered_claude_md("AUTO v1 body");
        std::fs::write(local.join("CLAUDE.md"), &rendered).unwrap();

        // Upstream edits the tracked stub — the 0.2.93→0.2.94 shape.
        push_upstream_change(&seed, &local, "CLAUDE.md", "# stub v2\nPointer only.\n");

        let outcome = resolve_rendered_files_keep_local(&local, "main").await;
        assert_eq!(
            outcome.reconciled,
            vec!["CLAUDE.md".to_string()],
            "the rendered file must be reconciled"
        );
        assert!(
            outcome.committed,
            "the take-upstream blob must be committed"
        );

        // The user's rendered copy is untouched on disk...
        assert_eq!(
            std::fs::read_to_string(local.join("CLAUDE.md")).unwrap(),
            rendered,
            "the working-tree copy (with the user's non-AUTO text) must survive"
        );
        // ...while HEAD now carries upstream's tracked stub.
        let head_blob = read_blob_at_rev(&local, "HEAD", "CLAUDE.md")
            .await
            .unwrap()
            .expect("HEAD blob");
        assert_eq!(
            String::from_utf8_lossy(&head_blob),
            "# stub v2\nPointer only.\n",
            "HEAD must hold upstream's tracked copy so the merge has nothing to change"
        );

        // The hand-off state file records what install.py's renderer needs.
        let state = local.join(rendered_state_file_rel_path());
        let payload: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&state).unwrap()).unwrap();
        assert_eq!(payload["files"][0]["path"], "CLAUDE.md");
        assert_eq!(payload["branch"], "main");
        assert!(payload["base"].as_str().unwrap().len() >= 7);
        assert!(payload["theirs"].as_str().unwrap().len() >= 7);

        // THE POINT: the pull the update would now run lands with no modal.
        let plan = resolve_divergence_pull_plan(&local, "main", false, false).await;
        assert_eq!(
            plan,
            PullPlan::RealMerge,
            "with the rendered blob reconciled the plan must be a real merge, \
             not the --ff-only arm that surfaces the divergence modal"
        );
        let args = plan.pull_args(crate::commands::self_update::VCO_UPSTREAM_REMOTE, "main");
        let refs: Vec<&str> = args.iter().map(|s| s.as_str()).collect();
        let out = StdCommand::new("git")
            .args(&refs)
            .current_dir(&local)
            .output()
            .expect("git pull");
        assert!(
            out.status.success(),
            "the pull must succeed: stdout={} stderr={}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        assert!(
            !local.join(".git").join("MERGE_HEAD").exists() && !has_unmerged_entry(&local),
            "no conflict state may be left behind"
        );
        assert_eq!(
            std::fs::read_to_string(local.join("CLAUDE.md")).unwrap(),
            rendered,
            "the pull must not have replaced the rendered copy (install.py re-renders \
             only the AUTO block afterwards)"
        );
        // And no A0 sidecar was manufactured for it.
        assert!(
            !std::fs::read_dir(&local)
                .unwrap()
                .filter_map(|e| e.ok())
                .any(|e| e
                    .file_name()
                    .to_string_lossy()
                    .starts_with("CLAUDE.md.from-upstream-")),
            "a rendered file must not collect .from-upstream- sidecars any more"
        );
    }

    #[tokio::test]
    async fn rendered_reconcile_handles_a_clone_several_releases_behind() {
        skip_if_no_git!();
        // R26: the trigger is STATE (is this path rendered, did upstream change
        // it between base and theirs), never "how many releases behind".
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        let rendered = rendered_claude_md("AUTO v1 body");
        std::fs::write(local.join("CLAUDE.md"), &rendered).unwrap();

        push_upstream_change(&seed, &local, "CLAUDE.md", "# stub v2\n");
        push_upstream_change(&seed, &local, "docs/other.md", "unrelated\n");
        push_upstream_change(&seed, &local, "CLAUDE.md", "# stub v3\nthird release\n");

        let outcome = resolve_rendered_files_keep_local(&local, "main").await;
        assert_eq!(outcome.reconciled, vec!["CLAUDE.md".to_string()]);
        let head_blob = read_blob_at_rev(&local, "HEAD", "CLAUDE.md")
            .await
            .unwrap()
            .expect("HEAD blob");
        assert_eq!(
            String::from_utf8_lossy(&head_blob),
            "# stub v3\nthird release\n",
            "three releases of stub churn collapse into ONE take-upstream"
        );
        assert_eq!(
            std::fs::read_to_string(local.join("CLAUDE.md")).unwrap(),
            rendered
        );

        // Idempotent: a second run finds HEAD already at upstream and does nothing.
        let again = resolve_rendered_files_keep_local(&local, "main").await;
        assert!(
            again.reconciled.is_empty() && !again.committed,
            "a re-run must not manufacture a second commit"
        );
    }

    #[tokio::test]
    async fn rendered_reconcile_is_a_noop_when_upstream_left_the_file_alone() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        let rendered = rendered_claude_md("AUTO v1 body");
        std::fs::write(local.join("CLAUDE.md"), &rendered).unwrap();
        push_upstream_change(&seed, &local, "vco_lib/foo.py", "def v2(): pass\n");

        let head_before = StdCommand::new("git")
            .args(["rev-parse", "HEAD"])
            .current_dir(&local)
            .output()
            .unwrap();
        let outcome = resolve_rendered_files_keep_local(&local, "main").await;
        let head_after = StdCommand::new("git")
            .args(["rev-parse", "HEAD"])
            .current_dir(&local)
            .output()
            .unwrap();

        assert!(outcome.reconciled.is_empty() && !outcome.committed);
        assert_eq!(
            head_before.stdout, head_after.stdout,
            "a local-only divergence is not this class's business — no commit"
        );
        assert!(
            !local.join(rendered_state_file_rel_path()).exists(),
            "no reconcile ⇒ no hand-off state file ⇒ no deferral row"
        );
    }

    /// THE INVARIANT THAT MATTERS MOST. Upstream stops tracking the rendered
    /// file (the root fix for this whole class — a file every install
    /// overwrites has no business being tracked). Without this arm `git`
    /// ABORTS the pull: a tracked file that is locally modified and deleted by
    /// the incoming commit yields "Your local changes to the following files
    /// would be overwritten by merge", and since the next install re-renders
    /// the same modification the abort repeats forever.
    ///
    /// After the reconcile the user's content — including the text OUTSIDE the
    /// AUTO markers, which is uncommitted and exists nowhere else — must still
    /// be on disk, and the pull must land.
    #[tokio::test]
    async fn rendered_file_removed_upstream_is_untracked_and_the_content_survives() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        let rendered = rendered_claude_md("AUTO v1 body");
        std::fs::write(local.join("CLAUDE.md"), &rendered).unwrap();
        push_upstream_removal(&seed, &local, "CLAUDE.md");

        let outcome = resolve_rendered_files_keep_local(&local, "main").await;
        assert_eq!(outcome.reconciled, vec!["CLAUDE.md".to_string()]);
        assert!(outcome.committed);

        // The user's bytes are still on disk, byte for byte.
        assert_eq!(
            std::fs::read_to_string(local.join("CLAUDE.md")).unwrap(),
            rendered,
            "the working-tree copy (with the user's non-AUTO text) must survive"
        );
        assert!(
            rendered.contains("NEVER lose this line."),
            "fixture sanity: the body carries out-of-marker user text"
        );
        // HEAD no longer tracks it — which is what lets the merge through.
        assert!(
            read_blob_at_rev(&local, "HEAD", "CLAUDE.md")
                .await
                .unwrap()
                .is_none(),
            "the index entry must be gone so the incoming removal is a no-op"
        );
        // The hand-off record distinguishes this from a take-upstream.
        let payload: serde_json::Value = serde_json::from_slice(
            &std::fs::read(local.join(rendered_state_file_rel_path())).unwrap(),
        )
        .unwrap();
        assert_eq!(payload["files"][0]["action"], "untracked");

        // THE POINT: the pull now lands, and the content is STILL there.
        let plan = resolve_divergence_pull_plan(&local, "main", false, false).await;
        let args = plan.pull_args("vco_upstream", "main");
        let refs: Vec<&str> = args.iter().map(|s| s.as_str()).collect();
        let out = StdCommand::new("git")
            .args(&refs)
            .current_dir(&local)
            .output()
            .expect("git pull");
        assert!(
            out.status.success(),
            "the pull must land; stderr was: {}",
            String::from_utf8_lossy(&out.stderr)
        );
        assert!(!has_unmerged_entry(&local), "no conflict markers");
        assert_eq!(
            std::fs::read_to_string(local.join("CLAUDE.md")).unwrap(),
            rendered,
            "AFTER the pull the user's content must still be exactly as they left it"
        );
    }

    /// v0.2.95 MINOR-B — the `Untracked` COMMIT-FAILURE branch, exercised.
    ///
    /// It is dormant until the untrack release ships, which is precisely what
    /// makes it a good hiding place for a latent defect: nobody would run it
    /// for a whole cycle. The contract it must honour is the strongest one in
    /// this module — a failed reconcile leaves the tree EXACTLY as it found
    /// it, so the existing modal flow takes over and nothing is lost.
    ///
    /// The failure is induced at the narrowest possible point: `refs/heads` is
    /// made read-only, so `git rm --cached` (index only) still succeeds while
    /// the commit cannot lock the ref. Unix-only — it is the permission model
    /// that makes the injection precise.
    #[cfg(unix)]
    #[tokio::test]
    async fn a_failed_untrack_commit_restores_the_tree_exactly() {
        skip_if_no_git!();
        use std::os::unix::fs::PermissionsExt as _;

        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");
        let rendered = rendered_claude_md("AUTO v1 body");
        std::fs::write(local.join("CLAUDE.md"), &rendered).unwrap();
        push_upstream_removal(&seed, &local, "CLAUDE.md");

        let refs_heads = local.join(".git").join("refs").join("heads");
        let restore = std::fs::metadata(&refs_heads).unwrap().permissions();
        std::fs::set_permissions(&refs_heads, std::fs::Permissions::from_mode(0o555)).unwrap();

        let outcome = resolve_rendered_files_keep_local(&local, "main").await;

        std::fs::set_permissions(&refs_heads, restore).unwrap();

        assert!(
            outcome.reconciled.is_empty() && !outcome.committed,
            "a failed commit must report nothing reconciled"
        );
        // The user's bytes are back on disk, untouched.
        assert_eq!(
            std::fs::read_to_string(local.join("CLAUDE.md")).unwrap(),
            rendered,
            "the working-tree copy must be restored byte for byte"
        );
        // HEAD still tracks it, and so does the INDEX — the `git rm --cached`
        // was undone, so the tree is not left holding a staged deletion.
        assert!(
            read_blob_at_rev(&local, "HEAD", "CLAUDE.md")
                .await
                .unwrap()
                .is_some(),
            "HEAD must still carry the tracked copy"
        );
        let staged = StdCommand::new("git")
            .args(["diff", "--cached", "--name-only"])
            .current_dir(&local)
            .output()
            .expect("git diff --cached");
        assert!(
            !String::from_utf8_lossy(&staged.stdout).contains("CLAUDE.md"),
            "the index removal must have been reverted, leaving no staged deletion"
        );
        // No hand-off state file ⇒ install.py writes no deferral row for a
        // reconcile that did not happen.
        assert!(
            !local.join(rendered_state_file_rel_path()).exists(),
            "a failed reconcile must not claim one happened"
        );
    }

    /// Leave-alone half: a PRISTINE copy (working tree == tracked blob) needs
    /// no protection — the merge removes it cleanly and install.py re-creates
    /// it from the template. Acting anyway would mint a pointless commit.
    #[tokio::test]
    async fn a_pristine_copy_removed_upstream_is_left_to_the_merge() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");
        push_upstream_removal(&seed, &local, "CLAUDE.md");

        let outcome = resolve_rendered_files_keep_local(&local, "main").await;
        assert!(
            outcome.reconciled.is_empty() && !outcome.committed,
            "an unmodified copy is not this class's business"
        );
    }

    // ----- Line endings: a file git calls unchanged is not an edit -----

    fn crlf(text: &str) -> String {
        text.replace('\n', "\r\n")
    }

    async fn base_and_theirs(local: &Path) -> (String, String) {
        (
            compute_base_sha(local, "main").await.unwrap().unwrap(),
            compute_theirs_sha(local, "main").await.unwrap().unwrap(),
        )
    }

    /// The same leave-alone decision where the checkout wrote CRLF: every byte
    /// comparison with the blob differs, and the file is still untouched.
    #[tokio::test]
    async fn a_pristine_crlf_checkout_removed_upstream_is_left_to_the_merge() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_autocrlf_repo_pair();
        let on_disk = std::fs::read(local.join("CLAUDE.md")).unwrap();
        assert!(has_crlf(&on_disk), "fixture: the checkout is CRLF");
        push_upstream_removal(&tmp.path().join("seed"), &local, "CLAUDE.md");

        let outcome = resolve_rendered_files_keep_local(&local, "main").await;
        assert!(
            outcome.reconciled.is_empty() && !outcome.committed,
            "an unmodified copy is not this class's business"
        );

        // ACT half: a real edit in the same checkout is still protected.
        std::fs::write(local.join("CLAUDE.md"), "# mine\r\n").unwrap();
        let outcome = resolve_rendered_files_keep_local(&local, "main").await;
        assert_eq!(outcome.reconciled, vec!["CLAUDE.md".to_string()]);
        assert_eq!(
            std::fs::read(local.join("CLAUDE.md")).unwrap(),
            b"# mine\r\n",
            "kept byte for byte"
        );
    }

    /// An untracked CRLF copy of a file the release adds is the same file; a
    /// copy with another word in it is not.
    #[tokio::test]
    async fn an_untracked_crlf_copy_of_an_incoming_file_is_identical() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_autocrlf_repo_pair();
        let seed = tmp.path().join("seed");
        push_upstream_change(&seed, &local, "vco_lib/a.py", "a = 1\nb = 2\n");
        push_upstream_change(&seed, &local, "vco_lib/b.py", "a = 1\nb = 2\n");
        write_local_mod(&local, "vco_lib/a.py", "a = 1\r\nb = 2\r\n");
        write_local_mod(&local, "vco_lib/b.py", "a = 1\r\nb = 3\r\n");

        let (base, theirs) = base_and_theirs(&local).await;
        let found = classify_untracked_collisions(&local, &base, &theirs).await;
        assert_eq!(found.identical, vec!["vco_lib/a.py".to_string()]);
        assert_eq!(found.divergent, vec!["vco_lib/b.py".to_string()]);
    }

    /// A user's edit in a CRLF checkout folds with an upstream change to other
    /// lines, and the file keeps its CRLF; no `.from-upstream-` copy.
    #[tokio::test]
    async fn an_edit_in_a_crlf_checkout_merges_and_keeps_its_line_endings() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_autocrlf_repo_pair();
        let seed = tmp.path().join("seed");
        let body = "# base\nLine A\nLine B\nLine C\nLine D\n";
        push_upstream_change(&seed, &local, "README.md", body);
        run_git(&local, &["merge", "--ff-only", "-q", "vco_upstream/main"]);
        write_local_mod(&local, "README.md", &crlf(&format!("My line\n{body}")));
        push_upstream_change(
            &seed,
            &local,
            "README.md",
            &format!("{body}Upstream line\n"),
        );

        let (base, theirs) = base_and_theirs(&local).await;
        let outcomes = pre_merge_user_editable(&local, &base, &theirs, "main")
            .await
            .unwrap();
        assert_eq!(outcomes.len(), 1, "{outcomes:?}");
        assert!(
            matches!(outcomes[0].kind, MergeOutcomeKind::Merged { .. }),
            "{outcomes:?}"
        );
        assert_eq!(
            std::fs::read_to_string(local.join("README.md")).unwrap(),
            crlf(&format!("My line\n{body}Upstream line\n"))
        );
    }

    /// The upstream copy put beside a conflicting CRLF file has CRLF too, so
    /// comparing the two shows the change and not every line.
    #[tokio::test]
    async fn the_upstream_copy_of_a_crlf_conflict_has_the_same_line_endings() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_autocrlf_repo_pair();
        let seed = tmp.path().join("seed");
        write_local_mod(&local, "README.md", "# base\r\nMINE\r\nLine B\r\n");
        push_upstream_change(&seed, &local, "README.md", "# base\nTHEIRS\nLine B\n");

        let (base, theirs) = base_and_theirs(&local).await;
        let outcomes = pre_merge_user_editable(&local, &base, &theirs, "main")
            .await
            .unwrap();
        let MergeOutcomeKind::PreservedWithUpstreamSidecar {
            upstream_sidecar_path,
            ..
        } = &outcomes[0].kind
        else {
            panic!("{outcomes:?}");
        };
        assert_eq!(
            std::fs::read_to_string(upstream_sidecar_path).unwrap(),
            "# base\r\nTHEIRS\r\nLine B\r\n"
        );
        assert_eq!(
            std::fs::read_to_string(local.join("README.md")).unwrap(),
            "# base\r\nMINE\r\nLine B\r\n",
            "the user's copy is left alone"
        );
    }

    /// Whether the set-aside edits would conflict is asked about the content
    /// git stashes, not about the CRLF on disk.
    #[tokio::test]
    async fn the_pop_probe_of_a_crlf_edit_conflicts_only_on_the_same_lines() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_autocrlf_repo_pair();
        let seed = tmp.path().join("seed");
        let file = "vco_lib/foo.py";
        push_upstream_change(&seed, &local, file, "a\nb\nc\nd\ne\n");
        run_git(&local, &["merge", "--ff-only", "-q", "vco_upstream/main"]);
        push_upstream_change(&seed, &local, file, "a\nb\nc\nd\nUPSTREAM\n");

        write_local_mod(&local, file, "MINE\r\nb\r\nc\r\nd\r\ne\r\n");
        assert_eq!(
            pop_probe_file(&local, "HEAD", "vco_upstream/main", file).await,
            PopProbe::Clean
        );
        write_local_mod(&local, file, "a\r\nb\r\nc\r\nd\r\nMINE\r\n");
        assert_eq!(
            pop_probe_file(&local, "HEAD", "vco_upstream/main", file).await,
            PopProbe::Conflict
        );
    }

    /// Where git leaves CRLF alone, so does the comparison: a repository that
    /// tracks CRLF, and one that converts nothing.
    #[tokio::test]
    async fn crlf_git_does_not_convert_still_counts() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_autocrlf_repo_pair();
        let raw = b"a\r\nb\r\n";
        assert_eq!(
            as_git_stores_it(&local, "x.md", raw, b"a\nb\n").await,
            b"a\nb\n"
        );
        assert_eq!(
            as_git_stores_it(&local, "x.md", raw, b"a\r\nc\r\n").await,
            raw,
            "the tracked copy holds CRLF"
        );
        run_git(&local, &["config", "core.autocrlf", "false"]);
        assert_eq!(
            as_git_stores_it(&local, "x.md", raw, b"a\nb\n").await,
            raw,
            "nothing is converted here"
        );
    }

    /// An `eol=lf` file saved with CRLF is listed as modified until it is
    /// settled; an edited, a deleted and a conflicted file are left alone.
    #[tokio::test]
    async fn only_files_that_differ_in_line_endings_are_settled() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        write_local_mod(&local, "README.md", "# base\r\nLine A\r\nLine B\r\n");
        write_local_mod(&local, "CLAUDE.md", "# base\r\nMINE\r\nLine B\r\n");
        std::fs::remove_file(local.join("vco_lib").join("foo.py")).unwrap();
        assert!(
            list_locally_modified(&local)
                .await
                .unwrap()
                .contains(&"README.md".to_string()),
            "fixture: git lists it as modified"
        );

        // LEAVE-ALONE: a merge is in progress.
        let merge_head = local.join(".git").join("MERGE_HEAD");
        std::fs::write(&merge_head, "x\n").unwrap();
        assert!(settle_line_ending_only_changes(&local).await.is_empty());
        std::fs::remove_file(&merge_head).unwrap();

        assert_eq!(
            settle_line_ending_only_changes(&local).await,
            vec!["README.md".to_string()]
        );
        assert_eq!(
            list_locally_modified(&local).await.unwrap(),
            vec!["CLAUDE.md".to_string(), "vco_lib/foo.py".to_string()]
        );
        assert_eq!(
            std::fs::read_to_string(local.join("README.md")).unwrap(),
            "# base\r\nLine A\r\nLine B\r\n",
            "the file on disk is not touched"
        );
        let staged = StdCommand::new("git")
            .args(["diff", "--cached", "--name-only"])
            .current_dir(&local)
            .output()
            .unwrap();
        assert!(staged.stdout.is_empty(), "nothing is staged");
    }

    fn staged_names(repo: &Path) -> String {
        let out = StdCommand::new("git")
            .args(["diff", "--cached", "--name-only"])
            .current_dir(repo)
            .output()
            .unwrap();
        String::from_utf8(out.stdout).unwrap()
    }

    /// An edit saved between the listing and the `git add` is not staged, and
    /// what the user had staged stays staged as it was.
    #[tokio::test]
    async fn an_edit_saved_while_settling_is_not_staged() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        let paths = vec!["README.md".to_string(), "CLAUDE.md".to_string()];
        write_local_mod(&local, "CLAUDE.md", "STAGED\n");
        run_git(&local, &["add", "CLAUDE.md"]);
        write_local_mod(&local, "CLAUDE.md", "EDITED LATER\n");
        write_local_mod(&local, "README.md", "# base\nEDITED\nLine B\n");

        assert!(add_unchanged(&local, &paths).await.is_empty());
        assert_eq!(staged_names(&local), "CLAUDE.md\n");
        let kept = StdCommand::new("git")
            .args(["show", ":CLAUDE.md"])
            .current_dir(&local)
            .output()
            .unwrap();
        assert_eq!(kept.stdout, b"STAGED\n");
        assert_eq!(
            std::fs::read_to_string(local.join("README.md")).unwrap(),
            "# base\nEDITED\nLine B\n"
        );
    }

    /// The launcher's own `git status` can hold the index lock for a moment.
    #[tokio::test]
    async fn settling_waits_for_a_held_index_lock() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_repo_pair();
        write_local_mod(&local, "README.md", "# base\r\nLine A\r\nLine B\r\n");
        let lock = local.join(".git").join("index.lock");
        std::fs::write(&lock, "").unwrap();
        let held = lock.clone();
        let release = tokio::spawn(async move {
            tokio::time::sleep(std::time::Duration::from_millis(400)).await;
            std::fs::remove_file(held).unwrap();
        });
        assert_eq!(
            settle_line_ending_only_changes(&local).await,
            vec!["README.md".to_string()]
        );
        release.await.unwrap();
    }

    /// An attribute that changes more than line endings: compared as it is on
    /// disk, never written back in git's form.
    #[tokio::test]
    async fn a_form_that_differs_in_more_than_line_endings_is_not_used() {
        skip_if_no_git!();
        let (_tmp, _remote, local) = init_autocrlf_repo_pair();
        let info = local.join(".git").join("info");
        std::fs::create_dir_all(&info).unwrap();
        std::fs::write(info.join("attributes"), "x.md ident\n").unwrap();
        let raw = b"$Id: 1234 $\r\nb\r\n";
        assert_eq!(
            as_git_stores_it(&local, "x.md", raw, b"$Id$\nb\n").await,
            raw
        );
    }

    #[test]
    fn merged_text_gets_the_line_endings_most_lines_had() {
        let new = b"a\nb\nc\n";
        let crlf = b"a\r\nb\r\nc\r\n";
        for (raw, want) in [
            (&b"a\r\nb\r\n"[..], &crlf[..]),
            (&b"a\r\nb\r\nc\n"[..], &crlf[..]),
            (&b"a\r\nb\nc\n"[..], &new[..]),
            (&b"a\nb\n"[..], &new[..]),
        ] {
            assert_eq!(with_line_endings_of(raw, &without_crlf(raw), new), want);
        }
    }

    /// A path upstream never tracked at the merge base is not a removal, and
    /// must not be untracked on that basis.
    #[tokio::test]
    async fn a_path_absent_on_both_sides_is_not_treated_as_a_removal() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");
        // Remove it upstream FIRST, pull, so both sides agree it is gone...
        push_upstream_removal(&seed, &local, "CLAUDE.md");
        let _ = resolve_rendered_files_keep_local(&local, "main").await;
        run_git(&local, &["pull", "--no-rebase", "vco_upstream", "main"]);
        // ...then an unrelated upstream commit. Re-running must be a no-op.
        push_upstream_change(&seed, &local, "README.md", "# readme v2\n");

        let outcome = resolve_rendered_files_keep_local(&local, "main").await;
        assert!(
            outcome.reconciled.is_empty() && !outcome.committed,
            "idempotent: nothing left to untrack"
        );
    }

    #[tokio::test]
    async fn rendered_reconcile_refuses_over_an_in_progress_merge() {
        skip_if_no_git!();
        // R17 "already damaged": a tree left mid-conflict by a halted update
        // belongs to the existing conflict/resume flow (update_resume_required +
        // abort_orchestrator_merge_or_rebase). Concluding someone else's merge
        // with our bare pathspec commit would mislabel it.
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        let rendered = rendered_claude_md("AUTO v1 body");
        std::fs::write(local.join("CLAUDE.md"), &rendered).unwrap();
        push_upstream_change(&seed, &local, "CLAUDE.md", "# stub v2\n");

        let head_sha = StdCommand::new("git")
            .args(["rev-parse", "HEAD"])
            .current_dir(&local)
            .output()
            .unwrap();
        std::fs::write(
            local.join(".git").join("MERGE_HEAD"),
            String::from_utf8_lossy(&head_sha.stdout).trim(),
        )
        .unwrap();

        let outcome = resolve_rendered_files_keep_local(&local, "main").await;
        assert!(
            outcome.reconciled.is_empty() && !outcome.committed,
            "must no-op while a merge is in progress"
        );
        assert_eq!(
            std::fs::read_to_string(local.join("CLAUDE.md")).unwrap(),
            rendered,
            "and must not touch the working tree either"
        );

        // Once the stalled operation is concluded, the SAME mechanism resolves it.
        std::fs::remove_file(local.join(".git").join("MERGE_HEAD")).unwrap();
        let after = resolve_rendered_files_keep_local(&local, "main").await;
        assert_eq!(after.reconciled, vec!["CLAUDE.md".to_string()]);
    }

    #[tokio::test]
    async fn a0_pre_merge_skips_the_rendered_file_and_still_sidecars_a_real_conflict() {
        skip_if_no_git!();
        // Leave-alone pin: a genuinely user-edited NON-rendered file keeps the
        // existing 3-way + sidecar + modal-forcing behaviour, while the rendered
        // file is resolved by the new class within the SAME pre-merge call.
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");

        let rendered = rendered_claude_md("AUTO v1 body");
        std::fs::write(local.join("CLAUDE.md"), &rendered).unwrap();
        // A KG node the user edited on the same lines upstream did.
        std::fs::write(
            local.join("knowledge").join("concepts").join("foo.md"),
            "# foo\nLOCAL rewrite of the same line\n",
        )
        .unwrap();

        push_upstream_change(&seed, &local, "CLAUDE.md", "# stub v2\n");
        push_upstream_change(
            &seed,
            &local,
            "knowledge/concepts/foo.md",
            "# foo\nUPSTREAM rewrite of the same line\n",
        );

        let base = compute_base_sha(&local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(&local, "main").await.unwrap().unwrap();
        let outcomes = pre_merge_user_editable(&local, &base, &theirs, "main")
            .await
            .unwrap();

        assert!(
            !outcomes
                .iter()
                .any(|o| o.path == PathBuf::from("CLAUDE.md")),
            "the rendered file is handled by the reconcile, not by the 3-way leg"
        );
        let foo = outcomes
            .iter()
            .find(|o| o.path == PathBuf::from("knowledge/concepts/foo.md"))
            .expect("the non-rendered user-editable file must still be processed");
        match &foo.kind {
            MergeOutcomeKind::PreservedWithUpstreamSidecar {
                upstream_sidecar_path,
                ..
            } => assert!(
                upstream_sidecar_path.exists(),
                "the upstream copy must still be sidecar'd for a real conflict"
            ),
            other => panic!("expected a sidecar-preserved outcome, got {:?}", other),
        }
        assert_eq!(
            std::fs::read_to_string(local.join("knowledge").join("concepts").join("foo.md"))
                .unwrap(),
            "# foo\nLOCAL rewrite of the same line\n",
            "the user's content stays in place for the non-rendered file"
        );
        // That genuine conflict still forces the conservative arm (the modal),
        // which is the behaviour this change must NOT widen.
        assert_eq!(
            resolve_divergence_pull_plan(&local, "main", false, false).await,
            PullPlan::FfOnly,
            "a real user-content conflict must still route to --ff-only/modal"
        );
    }

    // -----------------------------------------------------------------
    // v0.2.97 — rendered files never get a .from-upstream- sidecar
    // -----------------------------------------------------------------

    fn root_entries_starting_with(dir: &Path, prefix: &str) -> Vec<String> {
        let mut v: Vec<String> = std::fs::read_dir(dir)
            .unwrap()
            .filter_map(|e| e.ok())
            .map(|e| e.file_name().to_string_lossy().to_string())
            .filter(|n| n.starts_with(prefix))
            .collect();
        v.sort();
        v
    }

    /// Put the clone in the state where the RENDERED_LOCAL reconcile DECLINES
    /// for CLAUDE.md: HEAD already carries upstream's stub (a re-run after an
    /// earlier update committed it but never pulled), so the path falls through
    /// to the user-editable 3-way leg. Returns (base, theirs).
    async fn rendered_reconcile_declines(
        tmp: &tempfile::TempDir,
        local: &Path,
        upstream_stub: &str,
        worktree: &str,
    ) -> (String, String) {
        let seed = tmp.path().join("seed");
        commit_local_change(local, "CLAUDE.md", upstream_stub);
        push_upstream_change(&seed, local, "CLAUDE.md", upstream_stub);
        std::fs::write(local.join("CLAUDE.md"), worktree).unwrap();
        let base = compute_base_sha(local, "main").await.unwrap().unwrap();
        let theirs = compute_theirs_sha(local, "main").await.unwrap().unwrap();
        (base, theirs)
    }

    /// ACT leg. The rendered file conflicts in the fallback 3-way. Before
    /// v0.2.97 that parked `CLAUDE.md.from-upstream-<sha>` — upstream's
    /// placeholder, which adopting would have destroyed the rendered file
    /// with. Now: no sidecar, rendered copy untouched, and a
    /// `RenderedConflictKeptLocal` outcome (v0.2.97 review F12 — the first
    /// cut recorded NO outcome, so the divergence dialog that follows had no
    /// audit line at all). Sidecars an older launcher parked are left to
    /// install.py's re-render (`rendered_root_files.reap_stale_sidecars`), the
    /// one reaper.
    ///
    /// LEAVE-ALONE leg in the same run: an ordinary user-editable file in
    /// conflict gets its sidecar exactly as before.
    #[tokio::test]
    async fn a0_pre_merge_writes_no_sidecar_for_a_rendered_conflict() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");
        let rendered = rendered_claude_md("AUTO v1 body");
        std::fs::write(local.join("CLAUDE.md.from-upstream-89a5530"), "# base\n").unwrap();
        push_upstream_change(
            &seed,
            &local,
            "knowledge/concepts/foo.md",
            "# foo\nUPSTREAM rewrite of the same line\n",
        );
        std::fs::write(
            local.join("knowledge").join("concepts").join("foo.md"),
            "# foo\nLOCAL rewrite of the same line\n",
        )
        .unwrap();
        let (base, theirs) =
            rendered_reconcile_declines(&tmp, &local, "# stub v2\nPointer only.\n", &rendered)
                .await;

        let outcomes = pre_merge_user_editable(&local, &base, &theirs, "main")
            .await
            .unwrap();

        let claude = outcomes
            .iter()
            .find(|o| o.path == Path::new("CLAUDE.md"))
            .expect("a rendered conflict must be RECORDED as an outcome (F12)");
        assert!(
            matches!(
                claude.kind,
                MergeOutcomeKind::RenderedConflictKeptLocal { .. }
            ),
            "expected RenderedConflictKeptLocal, got {:?}",
            claude.kind
        );
        assert!(
            claude.is_actionable_for_deferral(),
            "it must reach the deferral entry"
        );
        assert_eq!(
            root_entries_starting_with(&local, "CLAUDE.md.from-upstream-"),
            vec!["CLAUDE.md.from-upstream-89a5530".to_string()],
            "no fresh sidecar for the rendered file; the pre-existing one is install.py's to reap"
        );
        assert_eq!(
            std::fs::read_to_string(local.join("CLAUDE.md")).unwrap(),
            rendered
        );

        let foo = outcomes
            .iter()
            .find(|o| o.path == Path::new("knowledge/concepts/foo.md"))
            .expect("the non-rendered file must still be processed");
        match &foo.kind {
            MergeOutcomeKind::PreservedWithUpstreamSidecar {
                upstream_sidecar_path,
                ..
            } => {
                assert_eq!(
                    upstream_sidecar_path,
                    &sidecar_path_for(&local, Path::new("knowledge/concepts/foo.md"), &theirs)
                );
                assert_eq!(
                    std::fs::read_to_string(upstream_sidecar_path).unwrap(),
                    "# foo\nUPSTREAM rewrite of the same line\n"
                );
            }
            other => panic!("expected a sidecar-preserved outcome, got {:?}", other),
        }
    }

    /// F12 (v0.2.97 review). A rendered-file conflict with NO other outcome:
    /// before the fix the pre-merge returned an empty list, so the update
    /// emitted nothing and the pull below still stopped at the divergence
    /// dialog — on a file with no audit line anywhere. Pins (a) the outcome is
    /// recorded, (b) it renders into the `orchestrator_user_modified_preserved`
    /// text naming the kept copy WITHOUT any backticked `.from-upstream-` path
    /// (the clear probe would read one as outstanding work), and (c) the pull
    /// routing it leads to, executed: no synthetic commit, so no rebase arm;
    /// in this state (both sides committed the same stub) the autostash
    /// pop-probe is clean, so the plan is a real merge — and the pull lands
    /// with the rendered copy byte-identical.
    #[tokio::test]
    async fn a0_rendered_conflict_is_recorded_and_the_pull_keeps_the_local_copy() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        let rendered = rendered_claude_md("AUTO v1 body");
        let (base, theirs) =
            rendered_reconcile_declines(&tmp, &local, "# stub v2\nPointer only.\n", &rendered)
                .await;

        let outcomes = pre_merge_user_editable(&local, &base, &theirs, "main")
            .await
            .unwrap();
        assert_eq!(
            outcomes.len(),
            1,
            "exactly the rendered file: {:?}",
            outcomes
        );
        assert!(matches!(
            outcomes[0].kind,
            MergeOutcomeKind::RenderedConflictKeptLocal { .. }
        ));
        assert_eq!(
            std::fs::read_to_string(local.join("CLAUDE.md")).unwrap(),
            rendered
        );
        assert!(root_entries_starting_with(&local, "CLAUDE.md.from-upstream-").is_empty());

        // (b) the audit line.
        let actionable: Vec<&MergeOutcome> = outcomes
            .iter()
            .filter(|o| o.is_actionable_for_deferral())
            .collect();
        assert_eq!(
            actionable.len(),
            1,
            "the kept rendered copy must reach the entry"
        );
        let (title, detected, _why, command) = build_deferral_text(&local, &actionable, "main");
        assert!(title.starts_with("1 orchestrator-root file "), "{}", title);
        assert!(
            detected
                .contains("`CLAUDE.md` — conflict on a RENDERED file; your local copy was kept"),
            "detected must name the kept rendered copy: {}",
            detected
        );
        assert!(
            command.contains("Rendered file(s) kept as they are: CLAUDE.md"),
            "{}",
            command
        );
        for text in [&detected, &command] {
            for token in text.split('`').skip(1).step_by(2) {
                assert!(
                    !token.contains(".from-upstream-"),
                    "a rendered conflict must name no sidecar path, found `{}` in: {}",
                    token,
                    text
                );
            }
            assert!(
                !text.contains("mv "),
                "nothing to adopt, so no mv line: {}",
                text
            );
        }

        // (c) the routing, executed. Nothing was staged or committed.
        assert!(!any_outcome_produced_synthetic_commit(&outcomes));
        let plan = resolve_divergence_pull_plan(&local, "main", false, false).await;
        assert_eq!(
            plan,
            PullPlan::RealMerge,
            "identical committed stubs + a clean autostash pop fold in without the dialog"
        );
        let args = plan.pull_args("vco_upstream", "main");
        let refs: Vec<&str> = args.iter().map(|s| s.as_str()).collect();
        let out = StdCommand::new("git")
            .args(&refs)
            .current_dir(&local)
            .output()
            .expect("git pull");
        assert!(
            out.status.success(),
            "the pull must land; stderr was: {}",
            String::from_utf8_lossy(&out.stderr)
        );
        assert!(!has_unmerged_entry(&local), "no conflict markers");
        assert_eq!(
            std::fs::read_to_string(local.join("CLAUDE.md")).unwrap(),
            rendered,
            "the kept rendered copy survives the pull byte-for-byte"
        );
    }

    /// Item: is a CLEAN 3-way merge of a rendered file harmful? It can only be
    /// clean when upstream's placeholder hunks touch lines the rendered file
    /// still shares, byte-for-byte, with the base placeholder — i.e. text the
    /// user never changed. This pins what such a merge does: every line the
    /// user wrote and the whole AUTO block survive in order, and the only
    /// change is upstream's edit to a placeholder line the user kept verbatim.
    /// install.py then replaces the AUTO block
    /// (`test_v0297_rendered_file_sidecars.py::CleanMergeThenRerenderTests`
    /// renders these exact bytes). No sidecar either way.
    #[tokio::test]
    async fn a0_clean_merge_of_a_rendered_file_keeps_user_text_and_auto_block() {
        skip_if_no_git!();
        let (tmp, _remote, local) = init_repo_pair();
        // Seed placeholder is "# base\nLine A\nLine B\n"; the user kept it
        // above their own note and the AUTO block.
        let worktree = "# base\nLine A\nLine B\n\nMy own note.\n\n\
                        <!-- BEGIN: AUTO (rendered) -->\nAUTO v1 body\n<!-- END: AUTO -->\n";
        let (base, theirs) =
            rendered_reconcile_declines(&tmp, &local, "# base\nLine A2\nLine B\n", worktree).await;

        let outcomes = pre_merge_user_editable(&local, &base, &theirs, "main")
            .await
            .unwrap();
        let claude = outcomes
            .iter()
            .find(|o| o.path == Path::new("CLAUDE.md"))
            .expect("the fallback 3-way ran");
        assert!(
            matches!(claude.kind, MergeOutcomeKind::Merged { .. }),
            "expected a clean merge, got {:?}",
            claude.kind
        );
        let merged = std::fs::read_to_string(local.join("CLAUDE.md")).unwrap();
        assert_eq!(
            merged,
            "# base\nLine A2\nLine B\n\nMy own note.\n\n\
             <!-- BEGIN: AUTO (rendered) -->\nAUTO v1 body\n<!-- END: AUTO -->\n"
        );
        assert!(root_entries_starting_with(&local, "CLAUDE.md.from-upstream-").is_empty());
    }
}
