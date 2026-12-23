// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! The user's uncommitted changes across an update's git operation.
//!
//! `--autostash` sets them aside and re-applies them. When the re-apply fails
//! git keeps them as a stash entry and still EXITS 0; only a real conflict
//! leaves unmerged files. A held `index.lock` or a file written meanwhile
//! leaves none, which this pipeline used to read as "restored" (measured on a
//! 0.2.111 -> 0.2.112 update: four edited files gone from the working tree,
//! one log line). So the stash decides: an entry the operation created and
//! that is still listed was NOT restored. One that is not listed is checked
//! too: git may have failed even to store it (`refs/stash` held).
//!
//! Every git operation of the pipeline that can carry an autostash settles it
//! here: the pull, the merge and rebase kinds ([`Watch`]), and what concludes
//! a stopped merge or rebase (one-click commit / `--continue`, abort, resume,
//! `ResetHard`: [`pending_autostash`] + [`settle_recorded`]). The restore
//! itself, the ledger row and its command are Python's
//! (`vco_lib.update_autostash`, also run by the doctor at launcher start).

use std::path::Path;

use crate::commands::git_cmd::run_git_raw_env;
use crate::commands::installer::{
    collect_conflicted_files, read_update_resume_sentinel, write_autostash_pop_conflict_deferral,
    write_update_resume_sentinel_for,
};
use crate::commands::update_pipeline::UpdatePipelineError;
use crate::services::vco_lib_bridge;

/// What became of the user's changes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum Settled {
    /// Git put them back itself, or there were none.
    Nothing,
    /// Git had not; they are back now, and nothing is left in the stash.
    Restored,
    /// Unmerged files: the autostash-pop modal's case. The entry is kept.
    Conflict { sha: String, files: Vec<String> },
    /// Something is still in the stash: changes that could not go back, or a
    /// copy of changes that did. `note` tells the user what and where.
    Kept { note: String },
}

impl Settled {
    /// The sentence the update's final message must carry, if any.
    pub(crate) fn note(self) -> Option<String> {
        match self {
            Settled::Kept { note } => Some(note),
            _ => None,
        }
    }
}

/// Every stash entry's commit, newest first. `None`: git could not say.
async fn stash_shas(repo: &Path) -> Option<Vec<String>> {
    let out = run_git_raw_env(repo, &["stash", "list", "--format=%H"], &[("LC_ALL", "C")])
        .await
        .ok()?;
    out.status.success().then(|| {
        String::from_utf8_lossy(&out.stdout)
            .split_whitespace()
            .map(str::to_string)
            .collect()
    })
}

/// The stash as it was before a git operation that carries `--autostash`.
pub(crate) struct Watch {
    before: Option<Vec<String>>,
}

impl Watch {
    pub(crate) async fn start(repo: &Path) -> Self {
        Self {
            before: stash_shas(repo).await,
        }
    }

    /// Settle what the operation kept. `output`: its combined stdout/stderr,
    /// run with `LC_ALL=C`. Call it on EVERY exit: a pull git refuses after it
    /// created the autostash can fail to re-apply it just the same.
    pub(crate) async fn settle(self, repo: &Path, surface: &str, output: &str) -> Settled {
        let Some(now) = stash_shas(repo).await else {
            return Settled::Nothing;
        };
        // A stopped merge/rebase still holds its autostash: not kept, pending.
        let created = match pending_autostash(repo).await {
            Some(_) => None,
            None => created_autostash(output),
        };
        // No Python for an operation that set nothing aside and kept nothing.
        // One that did set changes aside is always checked: git not listing
        // them means it applied them, or that it could not store them.
        let grew = self
            .before
            .as_ref()
            .is_some_and(|b| now.first().is_some_and(|tip| !b.contains(tip)));
        if created.is_none() && !grew {
            return Settled::Nothing;
        }
        let before_tip = self
            .before
            .as_ref()
            .map(|b| b.first().map_or("none", String::as_str).to_string());
        let entry = created
            .or(now.first().map(String::as_str))
            .unwrap_or_default();
        run_settle(
            repo,
            surface,
            before_tip,
            created.map(str::to_string),
            false,
            entry,
        )
        .await
    }
}

/// `output` without what git reports about the autostash itself, so a
/// classifier reads only why the operation failed. The ONE matcher of that
/// text, and only a filter: whether the changes came back is decided from the
/// stash. Wordings: git 2.43 ("Applying autostash resulted in
/// conflicts.") and git 2.56 ("could not apply autostash; ...", or two lines of
/// which the second starts "resulted in conflicts.").
pub(crate) fn without_autostash_report(output: &str) -> String {
    const STARTS: &[&str] = &[
        "Created autostash:",
        "Applied autostash.",
        "Applying autostash resulted in conflicts",
        "Autostash exists;",
        "error: could not apply autostash",
        "Your local changes are stashed, however applying them",
        "resulted in conflicts.",
    ];
    output
        .lines()
        .filter(|line| !STARTS.iter().any(|s| line.trim_start().starts_with(s)))
        .collect::<Vec<_>>()
        .join("\n")
}

/// The commit git named in "Created autostash: <abbreviated id>" (the same in
/// git 2.43 and 2.56). A hint that makes the match exact; without it the entry
/// is found from the stash tip recorded before.
fn created_autostash(output: &str) -> Option<&str> {
    let id = output
        .split_once("Created autostash: ")?
        .1
        .split_whitespace()
        .next()?;
    (id.len() >= 4 && id.bytes().all(|b| b.is_ascii_hexdigit())).then_some(id)
}

/// The autostash a stopped merge/rebase holds: git applies it when the
/// operation is concluded or aborted. Read it BEFORE doing either.
///
/// A merge keeps it in the ref `MERGE_AUTOSTASH`, asked through git: only the
/// `files` ref format has a file of that name. A rebase keeps it in a plain
/// file of its state directory in every format.
pub(crate) async fn pending_autostash(repo: &Path) -> Option<String> {
    let merge = run_git_raw_env(
        repo,
        &["rev-parse", "--verify", "--quiet", "MERGE_AUTOSTASH"],
        &[("LC_ALL", "C")],
    )
    .await
    .ok()
    .filter(|out| out.status.success())
    .map(|out| String::from_utf8_lossy(&out.stdout).trim().to_string())
    .filter(|sha| !sha.is_empty());
    if merge.is_some() {
        return merge;
    }
    let git = repo.join(".git");
    [
        git.join("rebase-merge").join("autostash"),
        git.join("rebase-apply").join("autostash"),
    ]
    .iter()
    .filter_map(|p| std::fs::read_to_string(p).ok())
    .map(|s| s.trim().to_string())
    .find(|s| !s.is_empty())
}

/// The user's changes the operation IN PROGRESS has set aside: what git still
/// holds, else what the resume record named when it stopped. Git 2.56 can
/// forget them: `git merge --abort` drops `MERGE_AUTOSTASH` before it finds the
/// index held by another command, and stops there.
pub(crate) async fn set_aside(repo: &Path) -> Option<String> {
    crate::commands::git_user_editable_merge::merge_or_rebase_in_progress(repo)?;
    match pending_autostash(repo).await {
        Some(sha) => Some(sha),
        None => {
            read_update_resume_sentinel(repo)
                .filter(|s| s.operation != "autostash-pop")?
                .autostash
        }
    }
}

/// After an abort git refused: make sure something still holds `sha`, so the
/// next abort (here or in a terminal) puts the changes back. `false`: nothing
/// does, and the user must be given the commit id.
pub(crate) async fn hold_again(repo: &Path, sha: &str) -> bool {
    if pending_autostash(repo).await.as_deref() == Some(sha) {
        return true;
    }
    // Git's own place first: then git itself re-applies them. Else VCO's ref,
    // which the doctor reports.
    let own = format!("{VCO_REFS}{sha}");
    for name in ["MERGE_AUTOSTASH", own.as_str()] {
        let done = run_git_raw_env(repo, &["update-ref", name, sha], &[("LC_ALL", "C")]).await;
        if done.is_ok_and(|out| out.status.success()) {
            tracing::warn!(
                "[vct] the refused abort dropped the set-aside changes {}; held again as {}",
                sha,
                name
            );
            return true;
        }
    }
    false
}

/// VCO's own refs to set-aside commits. Must match `PIN_REFS` in
/// `vco_lib/update_autostash.py`, which reports, restores and removes them.
const VCO_REFS: &str = "refs/vco/autostash/";

/// Settle one autostash known by its full commit id, right after VCO concluded
/// or aborted the operation that held it.
pub(crate) async fn settle_recorded(repo: &Path, surface: &str, sha: Option<&str>) -> Settled {
    match sha {
        Some(sha) => run_settle(repo, surface, None, Some(sha.to_string()), false, sha).await,
        None => Settled::Nothing,
    }
}

/// [`settle_recorded`] some time after the operation was concluded, possibly
/// by the user in a terminal. An entry the stash lists is put back. One it does
/// not list, whose edits are not in the files, is kept and reported but not
/// applied: leaving them out may have been the user's own choice.
async fn settle_late(repo: &Path, surface: &str, sha: Option<&str>) -> Settled {
    match sha {
        Some(sha) => run_settle(repo, surface, None, Some(sha.to_string()), true, sha).await,
        None => Settled::Nothing,
    }
}

/// One `vco_lib.update_autostash` call, off the async runtime.
async fn python<F>(repo: &Path, call: F) -> Result<serde_json::Value, String>
where
    F: FnOnce(&Path) -> Result<serde_json::Value, String> + Send + 'static,
{
    let repo = repo.to_path_buf();
    tokio::task::spawn_blocking(move || call(&repo))
        .await
        .map_err(|e| format!("the task failed: {e}"))?
}

/// `entry`: how to name the stash entry when Python cannot answer.
async fn run_settle(
    repo: &Path,
    surface: &str,
    before_tip: Option<String>,
    created: Option<String>,
    late: bool,
    entry: &str,
) -> Settled {
    let reply = python(repo, move |repo| {
        vco_lib_bridge::update_autostash_settle(
            repo,
            before_tip.as_deref(),
            created.as_deref(),
            late,
        )
    })
    .await;
    settled_from(repo, surface, reply, entry)
}

/// What Python's answer (or its absence) means for the user.
fn settled_from(
    repo: &Path,
    surface: &str,
    reply: Result<serde_json::Value, String>,
    entry: &str,
) -> Settled {
    let reply = match reply {
        Ok(reply) => reply,
        // The edits are still in the stash; say so with a command that needs
        // nothing but git.
        Err(e) => {
            tracing::error!(
                "[vct] {}: could not check that the autostash {} is back: {}",
                surface,
                entry,
                e
            );
            return Settled::Kept {
                note: format!(
                    "VCO could not check that your local changes came back after the update \
                     ({e}). Look at `git status` in {}. If they are missing, run \
                     `git stash apply {entry}` there: that commit holds them.",
                    repo.display()
                ),
            };
        }
    };
    let text = |key: &str| reply[key].as_str().unwrap_or_default().to_string();
    let files: Vec<String> = reply["files"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|f| f.as_str().map(str::to_string))
        .collect();
    if text("status") != "none" {
        tracing::warn!(
            "[vct] {}: git did not put the autostash {} back: {} {}",
            surface,
            entry,
            text("status"),
            text("message")
        );
    }
    match text("status").as_str() {
        "restored" if reply["dropped"].as_bool() == Some(true) => Settled::Restored,
        "restored" => Settled::Kept {
            note: text("message"),
        },
        "conflict" => Settled::Conflict {
            sha: text("sha"),
            files,
        },
        "kept" => Settled::Kept {
            note: text("message"),
        },
        _ => Settled::Nothing,
    }
}

/// The merge/rebase landed and only the user's changes conflict: the deferral,
/// the resume record (`autostash-pop`, with the entry to drop once the user
/// has chosen) and the condition the pop modal renders. `sha_before`: HEAD
/// before the operation, so a resume sees that HEAD advanced.
pub(crate) fn stopped_on_pop_conflict(
    install_path: &Path,
    surface: &str,
    branch: &str,
    sha_before: Option<&str>,
    autostash: Option<&str>,
    conflicted: Vec<String>,
    detail: &str,
) -> UpdatePipelineError {
    write_autostash_pop_conflict_deferral(install_path, branch, &conflicted, autostash);
    let sentinel_written = sha_before.is_some_and(|before| {
        write_update_resume_sentinel_for(
            install_path,
            "autostash-pop",
            branch,
            before,
            autostash.map(str::to_string),
        )
    });
    crate::commands::installer::log_conflict_payload_return(
        surface,
        "autostash-pop",
        &conflicted,
        sentinel_written,
    );
    UpdatePipelineError::AutostashPopConflict {
        branch: branch.to_string(),
        conflicted,
        detail: detail.trim().to_string(),
        record_binary_clobber_averted: false,
    }
}

/// The changes a stopped merge/rebase had set aside, checked when the update
/// resumes: the user may have concluded it in a terminal, where git could not
/// re-apply them either. `Ok`: what the final message must say. Reads the
/// resume record, so it runs before that is cleared.
pub(crate) async fn settle_resume(
    repo: &Path,
    surface: &str,
    branch: &str,
) -> Result<Option<String>, UpdatePipelineError> {
    // An `autostash-pop` record names an entry the user has already decided on.
    let Some(record) = read_update_resume_sentinel(repo).filter(|s| s.operation != "autostash-pop")
    else {
        return Ok(None);
    };
    match settle_late(repo, surface, record.autostash.as_deref()).await {
        Settled::Conflict { sha, files } => Err(stopped_on_pop_conflict(
            repo,
            surface,
            branch,
            Some(&record.sha_at_conflict),
            Some(&sha),
            files,
            "The update is merged; restoring your uncommitted changes conflicted.",
        )),
        settled => Ok(settled.note()),
    }
}

/// A resume refused because of conflict markers: are they the user's set-aside
/// changes, which git re-applied when the merge was concluded in a terminal?
/// Then the pop modal is the way on, not "commit the fix".
pub(crate) async fn unresolved_pop(repo: &Path, surface: &str) -> Option<UpdatePipelineError> {
    if crate::commands::git_user_editable_merge::merge_or_rebase_in_progress(repo).is_some()
        || collect_conflicted_files(repo).await.is_empty()
    {
        return None;
    }
    let branch = read_update_resume_sentinel(repo)?.branch;
    settle_resume(repo, surface, &branch).await.err()
}

/// Drop exactly `sha` from the stash. `false`: it is still listed.
pub(crate) async fn drop_autostash(repo: &Path, sha: &str) -> bool {
    let wanted = sha.to_string();
    match python(repo, move |repo| {
        vco_lib_bridge::update_autostash_drop(repo, &wanted)
    })
    .await
    {
        Ok(reply) => reply["dropped"].as_bool() == Some(true),
        Err(e) => {
            tracing::warn!("[vct] could not drop the stash entry {}: {}", sha, e);
            false
        }
    }
}

/// The entry to drop once a pop conflict is resolved: the recorded one, or,
/// for a record written before v0.2.113, the newest entry if it is an
/// autostash. Never just "whatever is on top".
pub(crate) async fn resolved_pop_entry(repo: &Path, recorded: Option<String>) -> Option<String> {
    if recorded.is_some() {
        return recorded;
    }
    let out = run_git_raw_env(
        repo,
        &["stash", "list", "-1", "--format=%H %gs"],
        &[("LC_ALL", "C")],
    )
    .await
    .ok()?;
    let line = String::from_utf8_lossy(&out.stdout).trim().to_string();
    let (sha, subject) = line.split_once(' ')?;
    (subject == "autostash").then(|| sha.to_string())
}

/// `ResetHard` discards the working tree on purpose, but its backup is taken
/// before the abort, when the changes a stopped merge/rebase had set aside
/// are in no file. Keep them as a stash entry (git's own subject, so every
/// reader recognises it) and report it.
pub(crate) async fn keep_over_reset(repo: &Path, sha: &str) -> Result<(), String> {
    if stash_shas(repo)
        .await
        .is_some_and(|now| now.iter().any(|s| s == sha))
    {
        return Ok(());
    }
    let out = run_git_raw_env(
        repo,
        &["stash", "store", "-m", "autostash", sha],
        &[("LC_ALL", "C")],
    )
    .await?;
    if out.status.success() {
        return Ok(());
    }
    Err(String::from_utf8_lossy(&out.stderr).trim().to_string())
}

/// Write the ledger row for what the stash holds now (after a reset).
pub(crate) async fn report(repo: &Path) -> Option<String> {
    match python(repo, vco_lib_bridge::update_autostash_report).await {
        Ok(reply) if reply["stashes"].as_array().is_some_and(|a| !a.is_empty()) => {
            reply["message"].as_str().map(str::to_string)
        }
        Ok(_) => None,
        Err(e) => {
            tracing::warn!("[vct] could not report the kept local changes: {}", e);
            None
        }
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use std::path::{Path, PathBuf};

    use serde_json::json;

    use crate::services::vco_lib_bridge;

    use crate::commands::git_user_editable_merge::tests::{
        init_repo_pair, push_upstream_change, run_git,
    };
    use crate::commands::update_pipeline::{
        merge_upstream, pull_to_upstream, rebase_onto_upstream, PrePullRenames,
        UpdatePipelineError, UpdatePipelineOptions,
    };

    /// Git's own words about an autostash: 2.43 (failed, any reason), 2.56
    /// (could not apply), 2.56 (conflict), and the ones both print.
    pub(crate) const AUTOSTASH_REPORTS: &[&str] = &[
        "Created autostash: 0375d18\nApplied autostash.",
        "Applying autostash resulted in conflicts.\nYour changes are safe in the stash.\n\
         You can run \"git stash pop\" or \"git stash drop\" at any time.",
        "error: could not apply autostash; your changes are safe in the stash",
        "Your local changes are stashed, however applying them\nresulted in conflicts.  You can \
         either resolve the conflicts\nand then discard the stash with \"git stash drop\", or, if \
         you\ndo not want to resolve them now, run \"git reset --hard\" and\napply the local \
         changes later by running \"git stash pop\".",
    ];

    const EDITED: &str = "vco_lib/foo.py";
    const GONE: &str = "src/gone.txt";
    const MINE: &str = "def base(): pass\n# my edit\n";

    fn out(repo: &Path, args: &[&str]) -> String {
        let o = std::process::Command::new("git")
            .args(args)
            .current_dir(repo)
            .env("LC_ALL", "C")
            .output()
            .expect("git");
        String::from_utf8_lossy(&o.stdout).trim().to_string()
    }

    fn stashes(repo: &Path) -> Vec<String> {
        out(repo, &["stash", "list", "--format=%H"])
            .lines()
            .map(str::to_string)
            .collect()
    }

    fn read(repo: &Path, rel: &str) -> String {
        std::fs::read_to_string(repo.join(rel)).unwrap_or_default()
    }

    /// One-shot hook: when git reaches `hook`, `body` runs once.
    fn hook_once(repo: &Path, hook: &str, body: &str) {
        hook_once_when(repo, hook, ":", body);
    }

    /// When `git merge --abort` has reset the tree and moved HEAD, and is about
    /// to re-apply the autostash. (Git 2.56 drops `MERGE_AUTOSTASH` BEFORE the
    /// reset, 2.43 after it, so the first ref change is not the same moment.)
    fn hook_after_abort_reset(repo: &Path, body: &str) {
        let head_moved = "[ \"$1\" = committed ] && grep -q 'HEAD$'";
        hook_once_when(repo, "reference-transaction", head_moved, body);
    }

    fn hook_once_when(repo: &Path, hook: &str, when: &str, body: &str) {
        let dir = repo.join(".git").join("hooks");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(repo.join(".git").join("vco-once"), "").unwrap();
        let path = dir.join(hook);
        std::fs::write(
            &path,
            format!("#!/bin/sh\n[ -f .git/vco-once ] || exit 0\n{when} || exit 0\nrm .git/vco-once\n{body}\n"),
        )
        .unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).unwrap();
        }
    }

    /// Another git process owns `.git/index.lock` when git re-applies the
    /// autostash — the measured 0.2.111 -> 0.2.112 failure.
    const TAKE_LOCK: &str = ": > .git/index.lock";

    /// Another process owns the index and the stash ref: git can neither apply
    /// the autostash nor store it, and only prints the commit's id.
    #[cfg(unix)]
    const TAKE_BOTH: &str = ": > .git/index.lock; : > .git/refs/stash.lock";

    fn release_lock_soon(repo: &Path) -> std::thread::JoinHandle<()> {
        let lock = repo.join(".git").join("index.lock");
        std::thread::spawn(move || {
            for _ in 0..600 {
                if lock.exists() {
                    std::thread::sleep(std::time::Duration::from_millis(1200));
                    let _ = std::fs::remove_file(&lock);
                    return;
                }
                std::thread::sleep(std::time::Duration::from_millis(50));
            }
        })
    }

    /// A clone with one local commit, a release waiting upstream, and the
    /// user's uncommitted work: one edited and one deleted file, neither
    /// touched by the release.
    fn clone_with_wip() -> (tempfile::TempDir, PathBuf) {
        let (tmp, _remote, local) = init_repo_pair();
        let seed = tmp.path().join("seed");
        push_upstream_change(&seed, &local, GONE, "to be deleted\n");
        run_git(&local, &["merge", "--ff-only", "-q", "vco_upstream/main"]);
        std::fs::write(local.join("mine.txt"), "committed locally\n").unwrap();
        run_git(&local, &["add", "mine.txt"]);
        run_git(&local, &["commit", "-qm", "local"]);
        push_upstream_change(&seed, &local, "release.txt", "new\n");
        std::fs::write(local.join(EDITED), MINE).unwrap();
        std::fs::remove_file(local.join(GONE)).unwrap();
        (tmp, local)
    }

    fn assert_files_are_back(repo: &Path) {
        assert_eq!(read(repo, EDITED), MINE, "the edit is back");
        assert!(!repo.join(GONE).exists(), "the deletion is back");
    }

    /// The files are back while another git command still holds the index: it
    /// could undo them, so one copy stays (listed, or under VCO's own ref).
    fn assert_wip_is_back_and_copied(repo: &Path) {
        assert_files_are_back(repo);
        assert_eq!(stashes(repo).len() + pins(repo).len(), 1, "one copy stays");
    }

    fn pins(repo: &Path) -> Vec<String> {
        out(
            repo,
            &[
                "for-each-ref",
                "--format=%(objectname)",
                "refs/vco/autostash/",
            ],
        )
        .lines()
        .map(str::to_string)
        .collect()
    }

    fn assert_wip_is_back(repo: &Path) {
        assert_files_are_back(repo);
        assert_eq!(pins(repo), Vec::<String>::new(), "no ref left behind");
        assert_eq!(stashes(repo), Vec::<String>::new(), "nothing left behind");
    }

    async fn pull_ff(
        local: &Path,
    ) -> Result<crate::commands::update_pipeline::PulledToUpstream, UpdatePipelineError> {
        let label = local.display().to_string();
        let opts = UpdatePipelineOptions {
            surface: "test_autostash",
            emit_progress_to: None,
            install_path_label: &label,
            start_branch: "main",
            head_sha_before: Some(out(local, &["rev-parse", "HEAD"])),
            update_start_ms: 0,
        };
        pull_to_upstream(local, &opts, &PrePullRenames::default()).await
    }

    #[tokio::test]
    async fn pull_restores_the_users_changes_once_the_lock_is_released() {
        let (_tmp, local) = clone_with_wip();
        hook_once(&local, "post-merge", TAKE_LOCK);
        let release = release_lock_soon(&local);
        assert!(pull_ff(&local).await.is_ok());
        release.join().unwrap();
        assert_eq!(read(&local, "release.txt").trim(), "new");
        assert_wip_is_back(&local);
    }

    #[tokio::test]
    async fn merge_kind_restores_the_users_changes_under_a_lock_never_released() {
        let (_tmp, local) = clone_with_wip();
        hook_once(&local, "post-merge", TAKE_LOCK);
        let Ok(done) = merge_upstream(&local, "test_autostash", None).await else {
            panic!("the update goes on");
        };
        assert!(local.join(".git/index.lock").exists(), "still held");
        let note = done.local_changes_note.expect("the user hears of the copy");
        assert!(
            note.contains("were put back") && note.contains(" restore "),
            "{note}"
        );
        assert_wip_is_back_and_copied(&local);
    }

    #[tokio::test]
    async fn rebase_kind_restores_the_users_changes() {
        let (_tmp, local) = clone_with_wip();
        hook_once(&local, "post-rewrite", TAKE_LOCK);
        let release = release_lock_soon(&local);
        assert!(rebase_onto_upstream(&local, "test_autostash", None)
            .await
            .is_ok());
        release.join().unwrap();
        assert_wip_is_back(&local);
    }

    /// Local and upstream both committed README.md, so a merge stops with the
    /// user's uncommitted work parked in `MERGE_AUTOSTASH`.
    async fn stalled_merge_with_wip() -> (tempfile::TempDir, PathBuf) {
        let (tmp, local) = clone_with_wip();
        let seed = tmp.path().join("seed");
        push_upstream_change(&seed, &local, "README.md", "# up\n");
        std::fs::write(local.join("README.md"), "# mine\n").unwrap();
        run_git(&local, &["commit", "-qm", "readme", "README.md"]);
        assert!(matches!(
            merge_upstream(&local, "test_autostash", None).await,
            Err(UpdatePipelineError::Conflict { .. })
        ));
        assert!(super::pending_autostash(&local).await.is_some());
        assert_ne!(read(&local, EDITED), MINE);
        (tmp, local)
    }

    #[tokio::test]
    async fn aborting_a_stalled_merge_restores_the_users_changes() {
        let (_tmp, local) = stalled_merge_with_wip().await;
        hook_after_abort_reset(&local, TAKE_LOCK);
        crate::commands::installer::abort_merge_or_rebase_unclaimed(&local)
            .await
            .expect("aborted");
        assert!(local.join(".git/index.lock").exists(), "the hook ran");
        assert_wip_is_back_and_copied(&local);
    }

    /// An abort that git refuses (another command holds the index) must not cost
    /// the set-aside changes: git 2.56 has already dropped `MERGE_AUTOSTASH`
    /// when it finds the lock, and neither applies nor stores the commit.
    #[tokio::test]
    async fn a_refused_abort_keeps_the_users_changes_for_the_next_one() {
        let (_tmp, local) = stalled_merge_with_wip().await;
        let set_aside = super::pending_autostash(&local).await;
        let lock = local.join(".git/index.lock");
        std::fs::write(&lock, "").unwrap();
        let refused = crate::commands::installer::abort_merge_or_rebase_unclaimed(&local).await;
        assert!(refused.is_err(), "the index is held");
        assert!(local.join(".git/MERGE_HEAD").exists());
        assert_eq!(super::pending_autostash(&local).await, set_aside);
        std::fs::remove_file(&lock).unwrap();
        crate::commands::installer::abort_merge_or_rebase_unclaimed(&local)
            .await
            .expect("aborted");
        assert_wip_is_back(&local);
    }

    /// The same refusal in the user's terminal: VCO's resume record still names
    /// the commit, so the launcher's next step brings the changes back.
    #[tokio::test]
    async fn an_abort_refused_in_a_terminal_does_not_cost_the_changes() {
        let (_tmp, local) = stalled_merge_with_wip().await;
        // What git 2.56 leaves behind; done by hand so every git tests it.
        run_git(&local, &["update-ref", "-d", "MERGE_AUTOSTASH"]);
        crate::commands::installer::abort_merge_or_rebase_unclaimed(&local)
            .await
            .expect("aborted");
        assert_wip_is_back(&local);
    }

    /// `ResetHard` over a stalled merge: the backup is taken before the abort,
    /// when the uncommitted work exists only in `MERGE_AUTOSTASH`.
    #[tokio::test]
    async fn reset_hard_keeps_the_changes_a_stalled_merge_had_set_aside() {
        let (tmp, local) = stalled_merge_with_wip().await;
        std::fs::write(
            local.join("vct-module.json"),
            r#"{"id":"orchestrator","version":"0.2.100","description":"x"}"#,
        )
        .unwrap();
        let done = crate::commands::update_run::reset_hard_git_op(
            &local,
            &tmp.path().join("backups"),
            &|_: &str| {},
        )
        .await;
        let _done = done.unwrap_or_else(|f| panic!("{}", f.error.message()));
        let kept = stashes(&local);
        assert_eq!(kept.len(), 1, "the set-aside work is still reachable");
        let sha = &kept[0];
        assert_eq!(
            out(&local, &["show", &format!("{sha}:{EDITED}")]),
            MINE.trim()
        );
    }

    /// The merge landed and only the user's edit conflicts: every kind reaches
    /// the autostash-pop modal (the merge/rebase modal's buttons refuse, no
    /// merge being in progress).
    #[tokio::test]
    async fn a_real_conflict_reaches_the_pop_modal_from_the_merge_kind() {
        let (tmp, local) = clone_with_wip();
        let seed = tmp.path().join("seed");
        push_upstream_change(&seed, &local, EDITED, "def upstream(): pass\n");
        match merge_upstream(&local, "test_autostash", None).await {
            Err(UpdatePipelineError::AutostashPopConflict { conflicted, .. }) => {
                assert_eq!(conflicted, vec![EDITED.to_string()]);
            }
            _ => panic!("expected the autostash-pop condition"),
        }
        assert_eq!(stashes(&local).len(), 1, "kept until the user chose");
    }

    #[tokio::test]
    async fn what_cannot_go_back_is_kept_and_the_user_is_told() {
        let (_tmp, local) = clone_with_wip();
        hook_once(
            &local,
            "post-merge",
            &format!("{TAKE_LOCK}\nprintf 'def another_chat(): pass\\n' > {EDITED}"),
        );
        let Ok(done) = pull_ff(&local).await else {
            panic!("the update goes on");
        };
        let note = done.local_changes_note.expect("the user is told");
        let kept = stashes(&local);
        assert_eq!(kept.len(), 1, "never dropped");
        assert!(
            note.contains(EDITED) && note.contains(&kept[0][..10]),
            "{note}"
        );
        assert_eq!(read(&local, EDITED), "def another_chat(): pass\n");
        assert!(!local.join(GONE).exists(), "the rest is back");
        let ledger = read(&local, ".claude/context/UPDATE_DEFERRED.md");
        assert!(ledger.contains("update_local_changes_in_stash"), "{ledger}");
    }

    /// Without a Python that has vco_lib nothing can be restored: the note
    /// still names the entry and a plain git command.
    #[test]
    fn an_unavailable_helper_is_reported_not_swallowed() {
        let (_tmp, local) = clone_with_wip();
        run_git(&local, &["stash", "push", "-qm", "x"]);
        let sha = stashes(&local)[0].clone();
        let before = vco_lib_bridge::set_no_venv_for_tests(true);
        let python = vco_lib_bridge::vco_lib_python();
        vco_lib_bridge::set_no_venv_for_tests(before);
        let settled =
            super::settled_from(&local, "test_autostash", python.map(|_| json!({})), &sha);
        let note = settled.note().expect("told");
        assert!(note.contains(&format!("git stash apply {sha}")), "{note}");
    }

    #[tokio::test]
    async fn a_one_click_resolution_restores_the_users_changes() {
        let (_tmp, local) = stalled_merge_with_wip().await;
        let sentinel =
            crate::commands::installer::read_update_resume_sentinel(&local).expect("written");
        assert_eq!(sentinel.autostash, super::pending_autostash(&local).await);
        assert!(sentinel.autostash.is_some());
        run_git(&local, &["checkout", "--ours", "--", "README.md"]);
        run_git(&local, &["add", "README.md"]);
        hook_once(&local, "post-commit", TAKE_LOCK);
        crate::commands::installer::conclude_stopped_operation(&local, true, &sentinel)
            .await
            .expect("concluded");
        assert!(local.join(".git/index.lock").exists(), "the hook ran");
        assert_wip_is_back_and_copied(&local);
    }

    /// Concluding the merge can surface a REAL conflict of the set-aside
    /// changes, in the launcher or in a terminal: both reach the pop modal,
    /// with the entry to drop recorded.
    #[tokio::test]
    async fn a_pop_conflict_after_the_resolution_reaches_the_pop_modal() {
        for in_terminal in [false, true] {
            let (tmp, local) = clone_with_wip();
            let seed = tmp.path().join("seed");
            push_upstream_change(&seed, &local, "README.md", "# up\n");
            push_upstream_change(&seed, &local, EDITED, "def upstream(): pass\n");
            std::fs::write(local.join("README.md"), "# mine\n").unwrap();
            run_git(&local, &["commit", "-qm", "readme", "README.md"]);
            let _ = merge_upstream(&local, "test_autostash", None).await;
            let sentinel = crate::commands::installer::read_update_resume_sentinel(&local).unwrap();
            run_git(&local, &["checkout", "--ours", "--", "README.md"]);
            run_git(&local, &["add", "README.md"]);
            if in_terminal {
                run_git(&local, &["commit", "-q", "--no-edit"]);
                let e = super::unresolved_pop(&local, "test_autostash").await;
                assert!(matches!(
                    e,
                    Some(UpdatePipelineError::AutostashPopConflict { .. })
                ));
            } else {
                let e =
                    crate::commands::installer::conclude_stopped_operation(&local, true, &sentinel)
                        .await
                        .unwrap_err();
                assert!(e.contains("orchestrator_autostash_pop_conflict"), "{e}");
            }
            let now = crate::commands::installer::read_update_resume_sentinel(&local).unwrap();
            assert_eq!(now.operation, "autostash-pop");
            assert_eq!(now.sha_at_conflict, sentinel.sha_at_conflict);
            assert_eq!(now.autostash.as_deref(), Some(stashes(&local)[0].as_str()));
        }
    }

    /// Resolving a pop conflict drops the recorded entry, never the newest.
    #[tokio::test]
    async fn the_resolved_entry_is_found_by_commit() {
        let (_tmp, local) = clone_with_wip();
        let ours = out(&local, &["stash", "create", "autostash"]);
        run_git(&local, &["stash", "store", "-m", "autostash", &ours]);
        assert_eq!(
            super::resolved_pop_entry(&local, None).await,
            Some(ours.clone())
        );
        run_git(&local, &["stash", "push", "-qm", "another session"]);
        let theirs = stashes(&local)[0].clone();
        assert_eq!(super::resolved_pop_entry(&local, None).await, None);
        let entry = super::resolved_pop_entry(&local, Some(ours.clone())).await;
        assert_eq!(entry, Some(ours.clone()));
        assert!(super::drop_autostash(&local, &ours).await);
        assert_eq!(stashes(&local), vec![theirs]);
    }

    #[test]
    fn the_created_autostash_id_is_read_from_gits_output() {
        let out = "From x\nCreated autostash: 0375d18\nMerge made by the 'ort' strategy.\n";
        assert_eq!(super::created_autostash(out), Some("0375d18"));
        assert_eq!(super::created_autostash("Already up to date.\n"), None);
        assert_eq!(super::created_autostash("Created autostash: --all\n"), None);
    }

    /// Run `f` with a `git` that hides what the real one says about the
    /// autostash (`says` replaces it), as another git version would.
    #[cfg(unix)]
    fn with_other_wording<F: std::future::Future>(dir: &Path, says: &str, f: F) -> F::Output {
        use std::os::unix::fs::PermissionsExt;
        let real = vct_launcher_core::paths::which_on_path("git").expect("git");
        let bin = dir.join("fake-bin");
        std::fs::create_dir_all(&bin).unwrap();
        std::fs::write(bin.join("says"), says).unwrap();
        let script = format!(
            "#!/bin/sh\ncase \"$1\" in pull|rebase) ;; *) exec '{real}' \"$@\" ;; esac\n\
             '{real}' \"$@\" >'{bin}/out' 2>'{bin}/err'; rc=$?\n\
             grep -vi stash '{bin}/out'\ngrep -vi stash '{bin}/err' >&2\n\
             cat '{bin}/says' >&2\nexit $rc\n",
            real = real.display(),
            bin = bin.display(),
        );
        std::fs::write(bin.join("git"), script).unwrap();
        std::fs::set_permissions(bin.join("git"), std::fs::Permissions::from_mode(0o755)).unwrap();
        let mut dirs = vec![bin];
        dirs.extend(std::env::split_paths(
            &vct_launcher_core::paths::lookup_path().unwrap(),
        ));
        let path = std::env::join_paths(dirs).unwrap();
        vct_launcher_core::paths::with_lookup_path(Some(&path), || {
            tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .unwrap()
                .block_on(f)
        })
    }

    /// The outcome comes from the stash and the index, whatever git prints:
    /// the 2.56 wordings, or not a word about the autostash.
    #[cfg(unix)]
    #[test]
    fn the_outcome_does_not_depend_on_gits_wording() {
        for says in ["", AUTOSTASH_REPORTS[2], AUTOSTASH_REPORTS[3]] {
            let (tmp, local) = clone_with_wip();
            hook_once(&local, "post-merge", TAKE_LOCK);
            let done = with_other_wording(tmp.path(), says, pull_ff(&local));
            assert!(done.is_ok(), "pull: {says}");
            assert_wip_is_back_and_copied(&local);

            let (tmp, local) = clone_with_wip();
            hook_once(&local, "post-merge", TAKE_LOCK);
            let done = with_other_wording(
                tmp.path(),
                says,
                merge_upstream(&local, "test_autostash", None),
            );
            assert!(done.is_ok(), "merge: {says}");
            assert_wip_is_back_and_copied(&local);

            let (tmp, local) = clone_with_wip();
            hook_once(&local, "post-merge", COMMIT_OVER_EDIT);
            let done = with_other_wording(tmp.path(), says, pull_ff(&local));
            assert_pop_conflict(&local, done.err());
        }
    }

    /// Someone commits the edited file while the pull is finishing, so the
    /// user's edit really conflicts although the pre-check saw no overlap.
    const COMMIT_OVER_EDIT: &str =
        "printf 'def upstream(): pass\\n' > vco_lib/foo.py; git add vco_lib/foo.py; git commit -qm race";

    fn assert_pop_conflict(local: &Path, error: Option<UpdatePipelineError>) {
        match error {
            Some(UpdatePipelineError::AutostashPopConflict { conflicted, .. }) => {
                assert_eq!(conflicted, vec![EDITED.to_string()]);
            }
            other => panic!(
                "expected the autostash-pop condition, got {:?}; status:\n{}",
                other.map(|e| crate::commands::update_failure::from_pipeline_error(e)
                    .0
                    .to_json()),
                out(local, &["status", "-sb"])
            ),
        }
        assert_eq!(stashes(local).len(), 1, "kept until the user chose");
    }

    #[tokio::test]
    async fn a_real_conflict_reaches_the_pop_modal_from_the_pull() {
        let (_tmp, local) = clone_with_wip();
        hook_once(&local, "post-merge", COMMIT_OVER_EDIT);
        assert_pop_conflict(&local, pull_ff(&local).await.err());
    }

    /// Git could not even store the set-aside changes: every operation that
    /// carries them still brings them back.
    #[cfg(unix)]
    #[tokio::test]
    async fn changes_git_could_not_store_are_restored() {
        for merge in [false, true] {
            let (_tmp, local) = clone_with_wip();
            hook_once(&local, "post-merge", TAKE_BOTH);
            if merge {
                assert!(merge_upstream(&local, "test_autostash", None).await.is_ok());
            } else {
                assert!(pull_ff(&local).await.is_ok());
            }
            assert!(local.join(".git/refs/stash.lock").exists(), "still held");
            assert_wip_is_back_and_copied(&local);
        }
        let (_tmp, local) = stalled_merge_with_wip().await;
        hook_after_abort_reset(&local, TAKE_BOTH);
        crate::commands::installer::abort_merge_or_rebase_unclaimed(&local)
            .await
            .expect("aborted");
        assert!(local.join(".git/refs/stash.lock").exists(), "the hook ran");
        assert_wip_is_back_and_copied(&local);
    }

    /// ... and what cannot go back is named by its commit and kept by a ref.
    #[cfg(unix)]
    #[tokio::test]
    async fn changes_git_could_not_store_are_never_lost() {
        let (_tmp, local) = clone_with_wip();
        hook_once(
            &local,
            "post-merge",
            &format!("{TAKE_BOTH}\nprintf 'def another_chat(): pass\\n' > {EDITED}"),
        );
        let Ok(done) = pull_ff(&local).await else {
            panic!("the update goes on");
        };
        let note = done.local_changes_note.expect("the user is told");
        assert_eq!(stashes(&local), Vec::<String>::new());
        let pinned = out(
            &local,
            &[
                "for-each-ref",
                "--format=%(objectname)",
                "refs/vco/autostash/",
            ],
        );
        assert_eq!(pinned.len(), 40, "one ref keeps it: {pinned}");
        assert!(
            note.contains(&pinned) && note.contains(" restore "),
            "{note}"
        );
        assert!(read(&local, ".claude/context/UPDATE_DEFERRED.md").contains(&pinned));
    }

    /// `MERGE_AUTOSTASH` is asked from git. In the `reftable` ref format there
    /// is no such file; older gits (no `git refs migrate`) stop at the first
    /// half, where a stand-in git is the only one that knows the ref.
    #[cfg(unix)]
    #[test]
    fn the_pending_autostash_is_read_through_git() {
        use std::os::unix::fs::PermissionsExt;
        let tmp = tempfile::tempdir().unwrap();
        let git = tmp.path().join("git");
        std::fs::write(
            &git,
            "#!/bin/sh\n[ \"$1 $4\" = 'rev-parse MERGE_AUTOSTASH' ] && echo abc123\n",
        )
        .unwrap();
        std::fs::set_permissions(&git, std::fs::Permissions::from_mode(0o755)).unwrap();
        let rt = || {
            tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .unwrap()
        };
        let found =
            vct_launcher_core::paths::with_lookup_path(Some(tmp.path().as_os_str()), || {
                rt().block_on(super::pending_autostash(tmp.path()))
            });
        assert_eq!(found.as_deref(), Some("abc123"));

        rt().block_on(async {
            let (_tmp, local) = clone_with_wip();
            let migrated = std::process::Command::new("git")
                .args(["refs", "migrate", "--ref-format=reftable"])
                .current_dir(&local)
                .output()
                .unwrap();
            if !migrated.status.success() {
                eprintln!("this git cannot migrate to reftable; second half skipped");
                return;
            }
            let seed = _tmp.path().join("seed");
            push_upstream_change(&seed, &local, "README.md", "# up\n");
            std::fs::write(local.join("README.md"), "# mine\n").unwrap();
            run_git(&local, &["commit", "-qm", "readme", "README.md"]);
            let stopped = merge_upstream(&local, "test_autostash", None).await;
            assert!(matches!(stopped, Err(UpdatePipelineError::Conflict { .. })));
            assert!(!local.join(".git/MERGE_AUTOSTASH").exists());
            let sha = super::pending_autostash(&local).await;
            assert!(sha.is_some());
            let record =
                crate::commands::installer::read_update_resume_sentinel(&local).expect("written");
            assert_eq!(record.autostash, sha);
            crate::commands::installer::abort_merge_or_rebase_unclaimed(&local)
                .await
                .expect("aborted");
            assert_wip_is_back(&local);
        });
    }

    /// Refused in a terminal, then concluded there: git never re-applies the
    /// changes. The resume does not decide for the user, but says so.
    #[tokio::test]
    async fn a_resume_reports_changes_no_one_put_back() {
        let (_tmp, local) = stalled_merge_with_wip().await;
        run_git(&local, &["update-ref", "-d", "MERGE_AUTOSTASH"]);
        run_git(&local, &["checkout", "--ours", "--", "README.md"]);
        run_git(&local, &["add", "README.md"]);
        run_git(&local, &["commit", "-q", "--no-edit"]);
        let Ok(note) = super::settle_resume(&local, "test_autostash", "main").await else {
            panic!("the resume goes on");
        };
        let note = note.expect("the user is told");
        let kept = stashes(&local);
        assert_eq!(kept.len(), 1, "kept as an ordinary entry");
        assert!(note.contains(EDITED) && note.contains(&kept[0]), "{note}");
        assert_ne!(
            read(&local, EDITED),
            MINE,
            "not applied behind the user's back"
        );
    }

    #[test]
    fn vcos_own_refs_are_the_ones_python_reads() {
        let python = std::fs::read_to_string(
            Path::new(env!("CARGO_MANIFEST_DIR")).join("../../vco_lib/update_autostash.py"),
        )
        .unwrap();
        assert!(python.contains(&format!("PIN_REFS = \"{}\"", super::VCO_REFS)));
    }
}
