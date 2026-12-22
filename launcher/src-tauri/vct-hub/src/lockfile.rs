//! Single-instance lockfile + atomic start/stop state machine.
//!
//! v0.2.21 Step 5. The hub writes its PID to
//! `<vct_root_dir>/hub.pid` on startup and refuses to start if another
//! live PID owns the file. `vct-hub --start-if-not-running` is the
//! canonical entry point — exits 0 whether the hub started fresh OR
//! was already running.
//!
//! Failure model:
//! - PID file missing → no hub running, claim it.
//! - PID file present, owner alive → another hub running; exit 0 if
//!   `--start-if-not-running`, error otherwise.
//! - PID file present, owner dead → stale; remove + reclaim.
//! - PID file present, unreadable → stale-equivalent; remove + reclaim
//!   (file was corrupted by a partial write).
//!
//! We deliberately do NOT use OS file-lock advisory locks (flock /
//! LockFileEx). Those are released on process death by the OS, so a
//! crashed hub leaves no trace — defeating the purpose of using the
//! lockfile to detect "is the hub still around" from outside. Plain
//! "PID file with liveness probe" is more debuggable: a user can
//! `cat ~/.vct/hub.pid` and see whether the PID matches.
//!
//! **Atomicity (F-6, v0.2.73)**: `acquire()`'s read→decide→write section
//! is serialised across processes by an `O_CREAT|O_EXCL` sidecar
//! (`hub.pid.claim`, RAII `ClaimGuard`), so concurrent starters (the
//! install.py post-step + session-start hook + launcher GUI trio) cannot
//! double-claim inside the read→write gap. The hub's own shutdown paths
//! release via `release_owned()` (pid-checked) so a losing starter can
//! never delete a healthy winner's lockfile.
//!
//! The lockfile is written with mode 0o600 on Unix — same posture as
//! `hub.token`. **Format (v0.2.69):**
//!   * LINE 1 — the integer PID. Always present; every reader takes the
//!     first line only (`read_pid`, `hub_status.rs`, `installer.rs`,
//!     install.py's `_hub_pid_from_lockfile`). A pre-v0.2.69 lockfile is
//!     exactly this single line + a newline — still valid.
//!   * LINE 2 — (added v0.2.69, hub-staleness home #3) the build IDENTITY
//!     string: `"<version>+<git-sha>[-dirty]"` (or bare `<version>` when no
//!     git SHA was baked). Lets a start path tell whether an already-running
//!     hub is the CURRENT binary or a stale/foreign one even off-Linux. A
//!     lockfile with NO second line = identity unknown = treated as OLDER
//!     (must-restart) ONLY in combination with the inode check; on its own,
//!     an absent identity falls back conservatively (never a false kill).
//!
//! Forward-compat: the FIRST line stays the PID for every existing parser.

use std::path::PathBuf;

use vct_launcher_core::paths::vct_root_dir;
use vct_launcher_core::process::pid_is_alive;
// Only used by the Windows write path (owner-only DACL tighten). On Unix
// the mode(0o600) open handles restriction, so this import would be dead.
#[cfg(not(unix))]
use vct_launcher_core::services::boot_token::restrict_file_to_owner_windows;

/// File where the hub persists its PID on startup.
pub const PID_FILE: &str = "hub.pid";

/// Path to the lockfile under the launcher's state-root.
pub fn pid_path() -> PathBuf {
    vct_root_dir().join(PID_FILE)
}

/// Outcome of attempting to acquire the lockfile.
#[derive(Debug, PartialEq, Eq)]
pub enum AcquireOutcome {
    /// We claimed the lockfile; safe to start the server.
    Claimed,
    /// Another live hub already holds the lockfile AND it is the current
    /// binary (same inode on Linux, or same/newer-or-unknown identity
    /// elsewhere) — nothing to do.
    AlreadyRunning { pid: u32 },
    /// A live hub holds the lockfile but it is a STALE or FOREIGN binary
    /// (different executable inode on Linux, or a positively-different
    /// recorded identity elsewhere). The caller should stop it gracefully,
    /// then re-`acquire` to claim + start the current binary.
    /// `recorded_identity` is the lockfile's line-2 string (or `None` for a
    /// pre-v0.2.69 lockfile) for logging.
    StaleVersion {
        pid: u32,
        recorded_identity: Option<String>,
    },
}

/// Read the PID currently recorded in the lockfile, if any.
///
/// Returns `None` if the file is missing, empty, or unparseable. The
/// caller is responsible for the alive-vs-stale decision. Reads the FIRST
/// line only — a v0.2.69 two-line lockfile still parses correctly here.
pub fn read_pid() -> Option<u32> {
    let raw = std::fs::read_to_string(pid_path()).ok()?;
    let first = raw.lines().next()?.trim();
    if first.is_empty() {
        return None;
    }
    first.parse::<u32>().ok()
}

/// Read the build-identity string recorded on the lockfile's second line.
///
/// Returns `None` for a pre-v0.2.69 single-line lockfile, an empty second
/// line, or a missing/unreadable file.
pub fn read_identity() -> Option<String> {
    let raw = std::fs::read_to_string(pid_path()).ok()?;
    let second = raw.lines().nth(1)?.trim();
    if second.is_empty() {
        None
    } else {
        Some(second.to_string())
    }
}

/// Decide whether the live hub recorded as `pid` is STALE relative to the
/// CURRENT binary (ours). Ported from the launcher's
/// `hub_launcher::running_hub_is_stale` so the hub's own start path is
/// identity-aware, not only the launcher-GUI boot path.
///
///   * **Linux** — authoritative. Compare the inode `/proc/<pid>/exe`
///     resolves to (the file the process is actually executing, valid even
///     after an in-place replace) against OUR `current_exe()` inode.
///     Different inode ⇒ stale (catches both a different-path hub AND an
///     older build at the same path); identical inode ⇒ definitively fresh.
///   * **Other OSes / `/proc` unavailable** — fall back to the recorded
///     build IDENTITY string (lockfile line 2). v0.2.70 made this fire on
///     the common upgrade case without needing a baked git SHA:
///       1. Recorded identity present AND its VERSION component differs from
///          ours ⇒ **STALE**. This is the `v0.2.X → v0.2.X+1` upgrade — now
///          caught on Windows because every identity string starts with the
///          crate version (`fingerprint_or_version` contract), so a version
///          mismatch is positive confirmation of a different binary.
///       2. Recorded identity present AND same version: stay conservative.
///          Only escalate to stale when BOTH sides carry a real git SHA
///          (`has_git_fingerprint`) AND the full fingerprints differ — a
///          same-version, different-commit dev/hotfix rebuild. If either
///          side lacks a SHA the comparison is inconclusive ⇒ NOT stale
///          (never false-kill a healthy same-version hub).
///       3. Recorded identity ABSENT (pre-v0.2.69 single-line lockfile, no
///          line 2) ⇒ cannot compare ⇒ NOT stale. A pre-v0.2.69 hub has no
///          recorded version; it is caught instead by Home #2 (install.py
///          `--update` stops the hub before the binary swap), so this is a
///          different home, not a hole.
///
/// Strictly conservative: returns `false` whenever staleness cannot be
/// POSITIVELY confirmed, so a hub we cannot identify is never killed. A
/// DIFFERENT version IS positive confirmation; same-version-can't-tell is
/// NOT.
// `pid` is consumed only by the /proc identity probe (linux branch); other
// OSes conservatively return false below (v0.2.80 windows-warning sweep).
#[cfg_attr(not(target_os = "linux"), allow(unused_variables))]
pub fn running_hub_is_stale(pid: u32, recorded_identity: Option<&str>) -> bool {
    #[cfg(target_os = "linux")]
    {
        use std::os::unix::fs::MetadataExt;
        if let Ok(our_exe) = std::env::current_exe() {
            let proc_exe = format!("/proc/{}/exe", pid);
            if let (Ok(run), Ok(ours)) = (std::fs::metadata(&proc_exe), std::fs::metadata(&our_exe))
            {
                return run.dev() != ours.dev() || run.ino() != ours.ino();
            }
            // metadata failed (pid gone, restricted /proc) — fall through
            // to the identity-string comparison below.
        }
    }

    // Cross-OS fallback (also the Linux fallback when /proc metadata is
    // unavailable). Compare the recorded build identity against ours.
    let recorded = match recorded_identity {
        Some(recorded) => recorded,
        // Pre-v0.2.69 lockfile: no recorded identity ⇒ cannot positively
        // confirm staleness here ⇒ conservative not-stale. Caught by Home #2
        // (install.py --update stops the hub) instead.
        None => return false,
    };

    let ours = crate::identity::fingerprint_or_version();

    // Step 1 — VERSION mismatch is positive confirmation of a different
    // binary, regardless of whether a git SHA was baked. Catches the
    // v0.2.X → v0.2.X+1 upgrade on every OS, no fingerprint needed.
    let recorded_version = crate::identity::version_component(recorded);
    let our_version = crate::identity::version_component(&ours);
    if recorded_version != our_version {
        return true;
    }

    // Step 2 — same version: only a real, differing git fingerprint on BOTH
    // sides escalates to stale (same-version, different-commit rebuild).
    // Anything inconclusive (either side lacks a SHA) ⇒ NOT stale.
    if crate::identity::has_git_fingerprint() && recorded.contains('+') {
        return recorded != ours.as_str();
    }

    // Same version, cannot positively distinguish the commit ⇒ conservative.
    false
}

/// Sidecar file serialising `acquire()`'s read→decide→write critical
/// section across processes (F-6, v0.2.73).
const CLAIM_FILE: &str = "hub.pid.claim";

/// How long a contender waits for a concurrent `acquire()` to finish
/// before giving up. The guarded section is pure file I/O (milliseconds);
/// a hold longer than this means the holder is wedged or its pid was
/// recycled — the mtime-based staleness check below reclaims those.
const CLAIM_MAX_WAIT: std::time::Duration = std::time::Duration::from_secs(2);

/// A claim file older than this is stale no matter what pid it records
/// (covers pid-recycling: the real holder died, an unrelated process now
/// owns the pid, and the liveness probe alone would wait forever).
const CLAIM_STALE_AGE: std::time::Duration = std::time::Duration::from_secs(60);

/// RAII guard: `O_CREAT|O_EXCL` on `<vct_root_dir>/hub.pid.claim`.
///
/// Why this exists (F-6): the pre-v0.2.73 `acquire()` was read-then-write
/// with NO mutual exclusion. Two hubs whose reads landed inside the
/// milliseconds-scale read→write gap BOTH returned `Claimed`, and the
/// design comment claimed the port bind would reveal the duplicate — but
/// `server.rs::try_bind`'s port ladder silently moved the loser to
/// port+1 and let it RUN, yielding two live hubs / a hub.port paired
/// with the other hub's hub.token. Serialising the critical section
/// makes the claim atomic; a loser now deterministically observes the
/// winner's pid and returns `AlreadyRunning`.
///
/// Failure model:
/// * claim file exists + recorded pid dead → stale (holder crashed
///   mid-acquire); remove + retry.
/// * claim file exists + older than `CLAIM_STALE_AGE` → stale regardless
///   of pid (recycled-pid case); remove + retry.
/// * claim file exists + unparseable → creator is mid-write (µs window);
///   wait. If STILL unparseable at `CLAIM_MAX_WAIT`, it is a corrupt
///   leftover — remove + retry once more.
/// * otherwise contended past `CLAIM_MAX_WAIT` → error (honest surface;
///   the winner's acquire completes in milliseconds, so a long hold is
///   itself a defect worth seeing).
struct ClaimGuard {
    path: PathBuf,
}

impl ClaimGuard {
    fn acquire() -> Result<Self, String> {
        let path = vct_root_dir().join(CLAIM_FILE);
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)
                .map_err(|e| format!("create_dir_all {}: {}", parent.display(), e))?;
        }
        let start = std::time::Instant::now();
        let mut removed_corrupt_once = false;
        loop {
            let mut opts = std::fs::OpenOptions::new();
            opts.write(true).create_new(true);
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;
                opts.mode(0o600);
            }
            match opts.open(&path) {
                Ok(mut f) => {
                    use std::io::Write;
                    let _ = writeln!(f, "{}", std::process::id());
                    return Ok(ClaimGuard { path });
                }
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
                    // Stale-claim cleanup: dead recorded pid, or too old.
                    let recorded_dead = std::fs::read_to_string(&path)
                        .ok()
                        .and_then(|c| c.lines().next().map(|l| l.trim().to_string()))
                        .and_then(|l| l.parse::<u32>().ok())
                        .map(|pid| !pid_is_alive(pid));
                    let too_old = claim_too_old(&path);
                    if recorded_dead == Some(true) || too_old {
                        // v0.2.75 P2: rename-to-unique → re-verify → delete
                        // (reap_stale_claim). A plain remove_file here raced:
                        // between the staleness read above and the delete,
                        // another contender could reap the stale file AND
                        // create a fresh LIVE claim at the same path — the
                        // delete then destroyed the winner's live claim.
                        // The reap helper re-judges AFTER the atomic rename
                        // and restores a live claim untouched. A repeated
                        // I/O failure is bounded by the wait budget so a
                        // permanently unreapable file can't spin us forever.
                        match reap_stale_claim(&path, false) {
                            ReapOutcome::IoError if start.elapsed() > CLAIM_MAX_WAIT => {
                                return Err(format!(
                                    "hub lockfile claim at {} judged stale but could \
                                     not be reaped (I/O error) — remove the file and \
                                     retry",
                                    path.display()
                                ));
                            }
                            ReapOutcome::IoError => {
                                std::thread::sleep(std::time::Duration::from_millis(10));
                            }
                            _ => {}
                        }
                        continue;
                    }
                    if start.elapsed() > CLAIM_MAX_WAIT {
                        if recorded_dead.is_none() && !removed_corrupt_once {
                            // Unparseable for the whole wait budget: the
                            // creator's `writeln!` trails its create by
                            // microseconds, so this is a corrupt leftover
                            // (e.g. SIGKILL between create and write).
                            // Same rename-then-verify protocol: if the file
                            // became a parseable LIVE claim since we judged
                            // it corrupt, it is restored, not removed.
                            removed_corrupt_once = true;
                            let _ = reap_stale_claim(&path, true);
                            continue;
                        }
                        return Err(format!(
                            "hub lockfile claim at {} is held by another process; \
                             a concurrent vct-hub start should win in milliseconds — \
                             if this persists, remove the file and retry",
                            path.display()
                        ));
                    }
                    std::thread::sleep(std::time::Duration::from_millis(10));
                }
                Err(e) => return Err(format!("claim {}: {}", path.display(), e)),
            }
        }
    }
}

impl Drop for ClaimGuard {
    fn drop(&mut self) {
        // v0.2.75 P2: pid-checked removal, mirroring `release_owned`.
        // Pre-fix this removed UNCONDITIONALLY — if our claim had been
        // (wrongly or rightly) reaped and a different contender had since
        // created its own claim at the same path, our Drop deleted the
        // other process's LIVE claim and re-opened the double-start
        // window. Conservative on every non-positive read: absent,
        // unreadable, or foreign-pid claim files are left untouched (a
        // leftover from our own kill -9 is reaped by the next acquire's
        // dead-owner arm anyway).
        let owner = std::fs::read_to_string(&self.path)
            .ok()
            .and_then(|c| c.lines().next().map(|l| l.trim().to_string()))
            .and_then(|l| l.parse::<u32>().ok());
        if owner == Some(std::process::id()) {
            let _ = std::fs::remove_file(&self.path);
        }
    }
}

/// Monotonic per-process nonce for reap-sidecar names (two threads of the
/// same process reaping concurrently must not collide on the temp name).
static REAP_NONCE: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);

/// Outcome of [`reap_stale_claim`]. Every arm leaves the filesystem in a
/// consistent state; no arm ever deletes a claim that re-verified LIVE.
#[derive(Debug, PartialEq, Eq)]
enum ReapOutcome {
    /// The renamed file re-verified as stale (dead pid / too old /
    /// still-corrupt when `allow_corrupt`) and was removed.
    Reaped,
    /// The claim vanished before we could rename it — another contender
    /// reaped it first, or the holder released. Nothing removed by us.
    Vanished,
    /// The renamed file re-verified as LIVE (the stale file was swapped
    /// for a fresh claim between the caller's judgement and our rename).
    /// It was restored; nothing removed.
    RestoredLive,
    /// Rename/IO error — claim left as-is.
    IoError,
}

/// True when the claim file's mtime is older than `CLAIM_STALE_AGE`.
/// `rename(2)` preserves mtime, so this judgement is stable across the
/// reap protocol's rename step.
fn claim_too_old(path: &std::path::Path) -> bool {
    std::fs::metadata(path)
        .and_then(|m| m.modified())
        .ok()
        .and_then(|t| t.elapsed().ok())
        .map(|age| age > CLAIM_STALE_AGE)
        .unwrap_or(false)
}

/// Remove a claim file the caller judged stale — safely (v0.2.75 P2).
///
/// Protocol: rename-to-unique → re-verify on the renamed file → delete
/// (stale confirmed) or restore (live). The rename is atomic, so exactly
/// one contender can win the reap for a given file; the re-verification
/// happens on a file no other process can touch, closing the pre-fix
/// judge→delete race where waiter A deleted winner C's fresh LIVE claim
/// that had replaced the stale file in between.
///
/// `allow_corrupt=true` (the CLAIM_MAX_WAIT corrupt-leftover arm) also
/// reaps a renamed file that is still unparseable; with `false` an
/// unparseable file is treated as a mid-write creator and restored.
///
/// Restore is no-clobber: `hard_link` fails with `AlreadyExists` when a
/// third contender has already created a fresh claim at the path (its
/// claim wins; our stolen copy is dropped — the superseded holder's
/// pid-checked `Drop` will leave the new claim alone). Filesystems
/// without hard-link support fall back to a best-effort rename.
fn reap_stale_claim(path: &std::path::Path, allow_corrupt: bool) -> ReapOutcome {
    let nonce = REAP_NONCE.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let file_name = path
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_else(|| "claim".to_string());
    let reap_path = path.with_file_name(format!(
        "{}.reap.{}.{}",
        file_name,
        std::process::id(),
        nonce
    ));

    match std::fs::rename(path, &reap_path) {
        Ok(()) => {}
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return ReapOutcome::Vanished,
        Err(_) => return ReapOutcome::IoError,
    }

    // Re-judge on the renamed file — authoritative: nobody else can be
    // mutating it now.
    let recorded_pid = std::fs::read_to_string(&reap_path)
        .ok()
        .and_then(|c| c.lines().next().map(|l| l.trim().to_string()))
        .and_then(|l| l.parse::<u32>().ok());
    let stale = match recorded_pid {
        Some(pid) => !pid_is_alive(pid) || claim_too_old(&reap_path),
        // Unparseable: corrupt-leftover arm may reap; the normal arm only
        // reaps when the mtime independently proves staleness.
        None => allow_corrupt || claim_too_old(&reap_path),
    };

    if stale {
        let _ = std::fs::remove_file(&reap_path);
        return ReapOutcome::Reaped;
    }

    // LIVE — we stole a fresh claim; put it back without clobbering.
    match std::fs::hard_link(&reap_path, path) {
        Ok(()) => {
            let _ = std::fs::remove_file(&reap_path);
        }
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
            // A third contender claimed the path meanwhile — its claim
            // stands; the stolen copy is superseded.
            let _ = std::fs::remove_file(&reap_path);
        }
        Err(_) => {
            // hard_link unsupported on this filesystem — best-effort
            // rename (tiny TOCTOU window, still strictly better than the
            // pre-fix unconditional delete).
            let _ = std::fs::rename(&reap_path, path);
        }
    }
    ReapOutcome::RestoredLive
}

/// Is `pid` a running hub? The rule is
/// [`pid_is_hub`](vct_launcher_core::services::hub_identity::pid_is_hub); a
/// process running THIS executable is a hub whatever the file is called.
pub fn owner_is_running_hub(pid: u32) -> bool {
    use vct_launcher_core::{process::process_exe, services::hub_identity::pid_is_hub};
    pid_is_hub(pid)
        || (pid_is_alive(pid)
            && process_exe(pid).is_some_and(|exe| std::env::current_exe().ok() == Some(exe)))
}

/// Try to claim the lockfile for the current process.
///
/// Sequence (under the cross-process `ClaimGuard` mutex — F-6, v0.2.73):
/// 1. Read existing PID. If absent → write our PID+identity, return Claimed.
/// 2. If present + a running hub + CURRENT binary → AlreadyRunning. Don't touch it.
/// 3. If present + a running hub + STALE binary → StaleVersion (caller stops + retries).
/// 4. If present + dead, or alive but not a hub ([`owner_is_running_hub`]: the
///    pid was reused after a crash or a reboot), or unreadable → overwrite
///    with our PID+identity, return Claimed.
///
/// History: pre-v0.2.73 this was an UNGUARDED read-then-write, and the
/// comment here declared the read→write race "harmless" because
/// "EADDRINUSE on the bind reveals the duplicate". That premise was
/// defeated by `server.rs::try_bind`'s port ladder (the losing duplicate
/// silently bound port+1 and RAN — audit finding F-6). The claim is now
/// genuinely atomic: contenders serialise on `hub.pid.claim`, so exactly
/// one process can transition the lockfile per critical section and a
/// loser deterministically sees the winner's live pid → AlreadyRunning.
pub fn acquire() -> Result<AcquireOutcome, String> {
    let _guard = ClaimGuard::acquire()?;
    if let Some(existing_pid) = read_pid() {
        if owner_is_running_hub(existing_pid) {
            let recorded = read_identity();
            if running_hub_is_stale(existing_pid, recorded.as_deref()) {
                return Ok(AcquireOutcome::StaleVersion {
                    pid: existing_pid,
                    recorded_identity: recorded,
                });
            }
            return Ok(AcquireOutcome::AlreadyRunning { pid: existing_pid });
        }
        // Dead, or not a hub — stale lockfile. Fall through to overwrite (safe: we hold
        // the claim guard, no concurrent acquire can interleave).
    }
    write_pid(std::process::id())?;
    Ok(AcquireOutcome::Claimed)
}

/// Persist a PID (line 1) + the current build identity (line 2) to the
/// lockfile with mode 0o600 on Unix. This is the canonical writer since
/// v0.2.69.
///
/// Same write-pattern as `hub.token` (single syscall O_CREAT|O_TRUNC|
/// O_WRONLY with the mode set in `OpenOptions::mode`, avoiding the
/// chmod-after-create TOCTOU window).
pub fn write_pid(pid: u32) -> Result<(), String> {
    write_pid_and_identity(pid, &crate::identity::fingerprint_or_version())
}

/// Persist `pid` (line 1) + an explicit `identity` (line 2). Split out so
/// tests can seed a chosen identity; production calls `write_pid` which
/// supplies the compile-time fingerprint.
pub fn write_pid_and_identity(pid: u32, identity: &str) -> Result<(), String> {
    let path = pid_path();
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)
            .map_err(|e| format!("create_dir_all {}: {}", parent.display(), e))?;
    }

    let body = format!("{}\n{}\n", pid, identity);

    #[cfg(unix)]
    {
        use std::io::Write;
        use std::os::unix::fs::OpenOptionsExt;

        let mut f = std::fs::OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o600)
            .open(&path)
            .map_err(|e| format!("open {}: {}", path.display(), e))?;
        f.write_all(body.as_bytes())
            .map_err(|e| format!("write {}: {}", path.display(), e))?;
    }

    #[cfg(not(unix))]
    {
        std::fs::write(&path, body).map_err(|e| format!("write {}: {}", path.display(), e))?;
        // Best-effort owner-only DACL on Windows (defense-in-depth on top
        // of the user-profile default ACL). Shared helper with the token
        // writer so the lockfile and token surfaces can't drift; soft-fails
        // without touching the write result. See boot_token.rs.
        restrict_file_to_owner_windows(&path);
    }

    Ok(())
}

/// Remove the lockfile while it still names `pid`, whose hub the caller has
/// confirmed gone (or never was one): the cleanup arms of `lifecycle::stop` /
/// `lifecycle::start_if_not_running`. The stopped hub released its own claim,
/// so a file naming another pid is a hub started since — left alone.
pub fn release_naming(pid: u32) -> Result<(), String> {
    let path = pid_path();
    vct_launcher_core::services::hub_identity::remove_lockfile_naming(&path, pid)
        .map_err(|e| format!("remove {}: {}", path.display(), e))
}

/// Remove the lockfile ONLY when it still records OUR pid (F-6,
/// v0.2.73). The hub binary's own failure/shutdown paths
/// (`main.rs::run_foreground`) use this:
/// pre-fix, a hub that failed its port bind released the lockfile
/// UNCONDITIONALLY — by that point the file could record a different,
/// HEALTHY hub (e.g. after a stale-version takeover), so the release
/// deleted the winner's claim and re-opened the double-start window.
///
/// Conservative on every non-positive read: an absent, unreadable, or
/// foreign-pid lockfile is left untouched (do nothing rather than guess).
/// A leftover file from our own kill -9 is detected at the next
/// `acquire()` as dead-owner-stale anyway.
pub fn release_owned() -> Result<(), String> {
    release_naming(std::process::id())
}

#[cfg(test)]
mod tests {
    use super::*;
    use vct_launcher_core::test_env::with_state_dir;
    // v0.2.92: `with_state_dir` + the file-local SERIALIZE mutex used to
    // be defined here — one of five near-identical copies. Every copy
    // ended by UNSETTING `VCT_STATE_DIR` instead of restoring the prior
    // value, which destroyed any outer redirect for every test that ran
    // after it in the same binary. The shared helper restores, and its
    // `GLOBAL_ENV_MUTEX` serialises across the whole workspace rather
    // than only within this file.

    #[test]
    fn read_pid_returns_none_when_file_absent() {
        with_state_dir(|_root| {
            assert_eq!(read_pid(), None);
        });
    }

    #[test]
    fn write_then_read_pid_round_trips() {
        with_state_dir(|root| {
            write_pid(12345).expect("write");
            assert_eq!(read_pid(), Some(12345));
            let raw = std::fs::read_to_string(root.join(PID_FILE)).unwrap();
            assert!(
                raw.starts_with("12345"),
                "first token must be pid: {:?}",
                raw
            );

            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                let mode = std::fs::metadata(root.join(PID_FILE))
                    .unwrap()
                    .permissions()
                    .mode()
                    & 0o777;
                assert_eq!(mode, 0o600, "pid file must be 0o600, got {:o}", mode);
            }
        });
    }

    #[test]
    fn read_pid_ignores_trailing_garbage() {
        with_state_dir(|root| {
            std::fs::write(root.join(PID_FILE), "999\nextra-line-future-format\n").unwrap();
            assert_eq!(read_pid(), Some(999));
        });
    }

    #[test]
    fn read_pid_returns_none_on_empty_file() {
        with_state_dir(|root| {
            std::fs::write(root.join(PID_FILE), "").unwrap();
            assert_eq!(read_pid(), None);
        });
    }

    #[test]
    fn read_pid_returns_none_on_unparseable_content() {
        with_state_dir(|root| {
            std::fs::write(root.join(PID_FILE), "not-a-pid\n").unwrap();
            assert_eq!(read_pid(), None);
        });
    }

    #[test]
    fn acquire_claims_when_no_lockfile() {
        with_state_dir(|_root| {
            let outcome = acquire().expect("acquire");
            assert_eq!(outcome, AcquireOutcome::Claimed);
            // Our PID should now be in the file.
            assert_eq!(read_pid(), Some(std::process::id()));
        });
    }

    #[test]
    fn acquire_reports_already_running_when_owner_alive() {
        with_state_dir(|_root| {
            // Our own pid is, by definition, alive — and the running exe is
            // OUR exe, so on Linux the /proc/<me>/exe inode equals our
            // current_exe() inode ⇒ not stale ⇒ AlreadyRunning. Off-Linux
            // the recorded identity (written by write_pid) equals ours ⇒
            // also AlreadyRunning.
            let me = std::process::id();
            write_pid(me).expect("seed pid");
            match acquire().expect("acquire") {
                AcquireOutcome::AlreadyRunning { pid } => assert_eq!(pid, me),
                other => panic!(
                    "Should have reported already-running for our own pid {}; got {:?}",
                    me, other
                ),
            }
        });
    }

    // ── v0.2.69 identity-aware decision matrix ──────────────────────────

    #[test]
    fn write_pid_records_identity_on_second_line() {
        with_state_dir(|root| {
            write_pid(4242).expect("write");
            let raw = std::fs::read_to_string(root.join(PID_FILE)).unwrap();
            let mut lines = raw.lines();
            assert_eq!(lines.next(), Some("4242"), "line 1 must be the pid");
            let identity = lines.next().expect("line 2 = identity");
            assert!(!identity.trim().is_empty(), "identity line must be present");
            // read_identity should round-trip the same string.
            assert_eq!(
                read_identity().as_deref(),
                Some(identity.trim()),
                "read_identity must return line 2"
            );
            // read_pid still works on the 2-line file.
            assert_eq!(read_pid(), Some(4242));
        });
    }

    #[test]
    fn read_identity_none_for_single_line_lockfile() {
        with_state_dir(|root| {
            // Pre-v0.2.69 lockfile: pid only, no identity line.
            std::fs::write(root.join(PID_FILE), "777\n").unwrap();
            assert_eq!(read_pid(), Some(777));
            assert_eq!(
                read_identity(),
                None,
                "single-line lockfile has no identity"
            );
        });
    }

    #[test]
    fn write_explicit_identity_round_trips() {
        with_state_dir(|_root| {
            write_pid_and_identity(13, "0.2.69+deadbeef1234").expect("write");
            assert_eq!(read_pid(), Some(13));
            assert_eq!(read_identity().as_deref(), Some("0.2.69+deadbeef1234"));
        });
    }

    #[test]
    fn running_hub_is_stale_false_for_own_live_pid() {
        // Our own pid is alive and runs OUR exe. On Linux the /proc inode
        // matches current_exe() ⇒ not stale. Off-Linux a None recorded
        // identity is treated conservatively ⇒ not stale. Either way false.
        with_state_dir(|_root| {
            assert!(
                !running_hub_is_stale(std::process::id(), None),
                "own live pid must never be reported stale (no false kill)"
            );
        });
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn running_hub_is_stale_true_when_proc_exe_differs() {
        // A dead pid makes /proc/<pid>/exe stat fail → the Linux branch
        // falls through to the identity comparison. The recorded identity
        // carries version "0.0.1", which differs from OUR crate version, so
        // the v0.2.70 version-mismatch rule (step 1) reports STALE
        // unconditionally — no git fingerprint required. (Pre-v0.2.70 this
        // only fired when our build carried a git SHA.)
        with_state_dir(|_root| {
            let recorded = Some("0.0.1+0000000aaaaa");
            assert!(
                running_hub_is_stale(u32::MAX, recorded),
                "different recorded version ⇒ stale on the cross-OS fallback"
            );
        });
    }

    #[test]
    fn running_hub_is_stale_true_on_version_mismatch() {
        // The PRIMARY v0.2.70 fix: an older recorded VERSION (the upgrade
        // case) is positively stale on EVERY OS, no git SHA needed. Use a
        // dead sentinel pid so the Linux /proc branch falls through to the
        // version-comparing fallback.
        with_state_dir(|_root| {
            assert!(
                running_hub_is_stale(u32::MAX, Some("0.0.1")),
                "bare older version ⇒ stale (upgrade case, no fingerprint)"
            );
            assert!(
                running_hub_is_stale(u32::MAX, Some("0.0.1+abc123def456")),
                "older version with a SHA ⇒ stale via version mismatch"
            );
        });
    }

    #[test]
    fn running_hub_is_stale_false_same_version_no_git_sha() {
        // Same version on both sides with NO git SHA recorded ⇒ inconclusive
        // ⇒ conservative not-stale (never false-kill a healthy same-version
        // hub). Seed the recorded identity with OUR exact crate version (bare,
        // no '+') over a dead sentinel pid.
        with_state_dir(|_root| {
            let our_version = env!("CARGO_PKG_VERSION");
            assert!(
                !running_hub_is_stale(u32::MAX, Some(our_version)),
                "same version, no SHA ⇒ conservative not-stale"
            );
        });
    }

    #[test]
    fn running_hub_is_stale_true_same_version_differing_git_sha() {
        // Same version but a DIFFERENT committed SHA ⇒ stale ONLY when our
        // build also carries a real git fingerprint to compare against.
        // Construct the recorded identity as "<our-version>+<foreign-sha>"
        // so the version matches but the SHA differs. When our build has no
        // baked SHA (released tarball test run) the comparison is
        // inconclusive → not stale; assert accordingly.
        with_state_dir(|_root| {
            let recorded = format!("{}+deadbeefcafe", env!("CARGO_PKG_VERSION"));
            let our_fp = crate::identity::fingerprint_or_version();
            // Only positively stale when our build has a git SHA AND it
            // differs from the foreign one we recorded.
            let expected = crate::identity::has_git_fingerprint() && our_fp != recorded;
            assert_eq!(
                running_hub_is_stale(u32::MAX, Some(&recorded)),
                expected,
                "same-version differing-SHA stale iff our build carries a git fingerprint"
            );
        });
    }

    #[test]
    fn running_hub_is_stale_false_when_recorded_identity_absent() {
        // A pre-v0.2.69 lockfile (no identity) over a pid whose exe we
        // cannot inode-compare must NOT be reported stale on the fallback
        // path — conservative, never a false kill. Caught instead by Home #2
        // (install.py --update stops the hub). Use a dead sentinel pid so the
        // Linux /proc branch falls through to the fallback.
        with_state_dir(|_root| {
            assert!(
                !running_hub_is_stale(u32::MAX, None),
                "absent identity + uninspectable exe ⇒ conservative not-stale"
            );
        });
    }

    /// v0.2.112 (renamed from `acquire_reports_stale_version_for_alive_
    /// foreign_identity`, which claimed an outcome the body never asserted).
    /// Own live pid + OUR recorded identity ⇒ `AlreadyRunning`, on every OS.
    ///
    /// The old name and seed (`0.2.69+…`) passed on Linux only through the
    /// `/proc/<pid>/exe` shortcut in `running_hub_is_stale`, which answers
    /// "fresh" before the identity is read. Every other OS takes the
    /// identity rule, where `0.2.69` against our version is POSITIVE
    /// confirmation of stale — the documented behaviour — so the test was red
    /// on Windows for a correct answer. "Stale version on a version
    /// mismatch" is pinned where it can be honest, in
    /// `running_hub_is_stale_true_on_version_mismatch` above.
    #[test]
    fn acquire_maps_own_live_exe_and_own_identity_to_already_running() {
        with_state_dir(|_root| {
            let me = std::process::id();
            write_pid_and_identity(me, &crate::identity::fingerprint_or_version()).expect("seed");
            // Own pid + own exe + own identity ⇒ AlreadyRunning (never
            // StaleVersion for the binary that is actually running).
            match acquire().expect("acquire") {
                AcquireOutcome::AlreadyRunning { pid } => assert_eq!(pid, me),
                other => panic!("own live exe must map to AlreadyRunning; got {:?}", other),
            }
        });
    }

    /// PIN (v0.2.112): this crate's test binary starts ON the state-dir
    /// floor — `VCT_STATE_DIR` set by the `[env]` row of
    /// `launcher/src-tauri/.cargo/config.toml`, and not the real `~/.vct`.
    /// Lives beside the lockfile tests because the hub's `hub.pid` /
    /// `hub.token` / `launcher.db` writes are the ones the floor keeps off
    /// the real state dir. Red-proof: delete the row, this fails. Sibling
    /// pin in `vct-launcher-core`: `paths::tests::
    /// this_test_binary_starts_on_the_state_dir_floor`.
    #[test]
    fn this_test_binary_starts_on_the_state_dir_floor() {
        assert_eq!(
            vct_launcher_core::test_env::state_dir_floor_problem(),
            None,
            "the VCT_STATE_DIR test-isolation floor does not hold in this binary"
        );
    }

    #[test]
    fn acquire_reclaims_when_owner_dead() {
        with_state_dir(|root| {
            // u32::MAX is rejected by pid_is_alive as a sentinel → "dead"
            // → acquire should reclaim.
            write_pid(u32::MAX).expect("seed stale");
            let outcome = acquire().expect("acquire");
            assert_eq!(outcome, AcquireOutcome::Claimed);
            assert_eq!(
                read_pid(),
                Some(std::process::id()),
                "lockfile at {} should now hold our pid",
                root.join(PID_FILE).display()
            );
        });
    }

    // ── F-6 (v0.2.73): atomic claim + pid-owned release ─────────────────

    /// THE regression test for the double-claim entry window (VERIFICATION
    /// refinement: the hazard is `acquire()`'s ms-scale read→write gap).
    /// Pre-fix, N concurrent acquires whose reads landed inside the gap
    /// ALL returned `Claimed` (each overwrote the file). Post-fix the
    /// `hub.pid.claim` sidecar serialises the critical section: exactly
    /// one contender wins; every loser deterministically observes the
    /// winner's live pid and reports `AlreadyRunning`.
    #[test]
    fn acquire_concurrent_claims_exactly_one_winner() {
        with_state_dir(|root| {
            const CONTENDERS: usize = 8;
            let barrier = std::sync::Arc::new(std::sync::Barrier::new(CONTENDERS));
            let mut handles = Vec::new();
            for _ in 0..CONTENDERS {
                let b = barrier.clone();
                handles.push(std::thread::spawn(move || {
                    // Barrier maximises the chance every read lands
                    // inside the (pre-fix) read→write gap.
                    b.wait();
                    acquire()
                }));
            }
            let outcomes: Vec<AcquireOutcome> = handles
                .into_iter()
                .map(|h| h.join().expect("thread").expect("acquire"))
                .collect();

            let claimed = outcomes
                .iter()
                .filter(|o| matches!(o, AcquireOutcome::Claimed))
                .count();
            let already = outcomes
                .iter()
                .filter(|o| matches!(o, AcquireOutcome::AlreadyRunning { .. }))
                .count();
            assert_eq!(
                claimed, 1,
                "exactly ONE contender may claim the lockfile; got {} (outcomes: {:?})",
                claimed, outcomes
            );
            assert_eq!(
                already,
                CONTENDERS - 1,
                "every loser must observe the winner as AlreadyRunning: {:?}",
                outcomes
            );
            // All contenders share this test process's pid, so the file
            // records it — and the claim sidecar must be gone (RAII).
            assert_eq!(read_pid(), Some(std::process::id()));
            assert!(
                !root.join(CLAIM_FILE).exists(),
                "hub.pid.claim must be removed once acquire() returns"
            );
        });
    }

    /// A corrupt (unparseable) hub.pid is stale-equivalent per the module
    /// contract — acquire() overwrites it (now safely, under the claim
    /// guard).
    #[test]
    fn acquire_reclaims_corrupt_lockfile() {
        with_state_dir(|root| {
            std::fs::write(root.join(PID_FILE), "not-a-pid\ngarbage\n").unwrap();
            let outcome = acquire().expect("acquire");
            assert_eq!(outcome, AcquireOutcome::Claimed);
            assert_eq!(read_pid(), Some(std::process::id()));
        });
    }

    /// A stale claim SIDECAR left by a crashed contender (dead recorded
    /// pid) must not wedge acquire() — the guard cleans it and proceeds.
    #[test]
    fn acquire_cleans_stale_claim_sidecar() {
        with_state_dir(|root| {
            // u32::MAX is rejected by pid_is_alive as a sentinel → "dead".
            std::fs::write(root.join(CLAIM_FILE), format!("{}\n", u32::MAX)).unwrap();
            let outcome = acquire().expect("acquire");
            assert_eq!(outcome, AcquireOutcome::Claimed);
            assert!(
                !root.join(CLAIM_FILE).exists(),
                "stale claim sidecar must be cleaned up"
            );
        });
    }

    /// release_owned removes the lockfile when it records OUR pid…
    #[test]
    fn release_owned_removes_own_lockfile() {
        with_state_dir(|_root| {
            write_pid(std::process::id()).unwrap();
            release_owned().expect("release_owned");
            assert_eq!(read_pid(), None, "own lockfile must be removed");
        });
    }

    /// …and leaves a FOREIGN hub's lockfile strictly alone (the F-6
    /// wrongful-release hazard: a losing starter must never delete a
    /// healthy winner's claim). Also conservative on absent/corrupt.
    #[test]
    fn release_owned_leaves_foreign_lockfile_alone() {
        with_state_dir(|root| {
            // Foreign pid (not ours — sentinel is fine, ownership check is
            // a pid comparison, not a liveness probe).
            write_pid(u32::MAX).unwrap();
            release_owned().expect("release_owned is a no-op, not an error");
            assert_eq!(
                read_pid(),
                Some(u32::MAX),
                "foreign lockfile must survive release_owned"
            );
            // Corrupt file: also left alone (cannot positively confirm
            // ownership → do nothing).
            std::fs::write(root.join(PID_FILE), "not-a-pid\n").unwrap();
            release_owned().expect("release_owned on corrupt file");
            assert!(
                root.join(PID_FILE).exists(),
                "corrupt lockfile left in place"
            );
            // Absent: still Ok.
            std::fs::remove_file(root.join(PID_FILE)).unwrap();
            release_owned().expect("release_owned on absent file");
        });
    }

    #[test]
    fn release_is_idempotent() {
        with_state_dir(|_root| {
            release_naming(42).expect("release on absent");
            write_pid(42).expect("write");
            release_naming(42).expect("release on present");
            assert_eq!(read_pid(), None);
            release_naming(42).expect("release on absent again");
        });
    }

    // ── v0.2.75 P2: rename-then-verify reap + pid-checked Drop ────────

    /// The judge→delete race: a caller judged the claim stale, but the
    /// file was swapped for a LIVE claim before the reap ran. The reap
    /// must detect the live content post-rename and RESTORE it — never
    /// remove another process's live claim.
    #[test]
    fn reap_restores_live_claim_swapped_in_after_stale_judgement() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let path = tmp.path().join("hub.pid.claim");
        // A LIVE claim: our own pid, fresh mtime (simulates winner C's
        // fresh claim replacing the stale file after the judge read).
        std::fs::write(&path, format!("{}\n", std::process::id())).unwrap();

        let outcome = reap_stale_claim(&path, false);
        assert_eq!(outcome, ReapOutcome::RestoredLive);
        assert!(path.exists(), "live claim must be restored at its path");
        let content = std::fs::read_to_string(&path).unwrap();
        assert!(
            content.starts_with(&std::process::id().to_string()),
            "restored claim must carry the live owner's pid"
        );
        // No reap sidecar leftovers.
        let leftovers: Vec<_> = std::fs::read_dir(tmp.path())
            .unwrap()
            .flatten()
            .filter(|e| e.file_name().to_string_lossy().contains(".reap."))
            .collect();
        assert!(leftovers.is_empty(), "no .reap. sidecars may remain");
    }

    /// A genuinely stale claim (dead recorded pid) is reaped: renamed,
    /// re-verified, removed.
    #[test]
    fn reap_removes_genuinely_stale_claim() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let path = tmp.path().join("hub.pid.claim");
        // u32::MAX is the dead-pid sentinel (pid_is_alive rejects it).
        std::fs::write(&path, format!("{}\n", u32::MAX)).unwrap();

        assert_eq!(reap_stale_claim(&path, false), ReapOutcome::Reaped);
        assert!(!path.exists(), "stale claim must be removed");
    }

    /// A claim that vanished between judgement and reap (another
    /// contender won the rename) reports Vanished — nothing to remove.
    #[test]
    fn reap_reports_vanished_when_claim_already_gone() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let path = tmp.path().join("hub.pid.claim");
        assert_eq!(reap_stale_claim(&path, false), ReapOutcome::Vanished);
    }

    /// Corrupt-leftover arm: unparseable content reaps ONLY with
    /// allow_corrupt; the normal arm restores it (mid-write creator).
    /// And even the corrupt arm restores a live swap.
    #[test]
    fn reap_corrupt_arm_reaps_unparseable_but_restores_live_swap() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let path = tmp.path().join("hub.pid.claim");

        // Unparseable + fresh mtime, normal arm → restored (creator may
        // be mid-write).
        std::fs::write(&path, "garbage-not-a-pid\n").unwrap();
        assert_eq!(reap_stale_claim(&path, false), ReapOutcome::RestoredLive);
        assert!(path.exists());

        // Unparseable, corrupt arm → reaped.
        assert_eq!(reap_stale_claim(&path, true), ReapOutcome::Reaped);
        assert!(!path.exists());

        // LIVE content, corrupt arm → still restored, never removed.
        std::fs::write(&path, format!("{}\n", std::process::id())).unwrap();
        assert_eq!(reap_stale_claim(&path, true), ReapOutcome::RestoredLive);
        assert!(path.exists());
    }

    /// Drop with a FOREIGN claim at our path leaves the file intact —
    /// the pid-checked Drop mirrors `release_owned` (only remove what
    /// records OUR pid).
    #[test]
    fn claim_guard_drop_leaves_foreign_claim_intact() {
        with_state_dir(|root| {
            let guard = ClaimGuard::acquire().expect("claim");
            let claim_path = root.join(CLAIM_FILE);
            // Simulate: our claim was reaped and a foreign contender
            // claimed the path while our guard was still alive.
            std::fs::write(&claim_path, format!("{}\n", u32::MAX)).unwrap();
            drop(guard);
            assert!(
                claim_path.exists(),
                "foreign claim must survive our guard's Drop"
            );
            let content = std::fs::read_to_string(&claim_path).unwrap();
            assert!(content.starts_with(&u32::MAX.to_string()));
            std::fs::remove_file(&claim_path).ok();
        });
    }

    /// Drop with OUR OWN claim still removes it (the RAII contract the
    /// rest of acquire() depends on is preserved).
    #[test]
    fn claim_guard_drop_removes_own_claim() {
        with_state_dir(|root| {
            let guard = ClaimGuard::acquire().expect("claim");
            let claim_path = root.join(CLAIM_FILE);
            assert!(claim_path.exists(), "acquire writes the claim file");
            drop(guard);
            assert!(!claim_path.exists(), "own claim removed on Drop");
        });
    }
}
