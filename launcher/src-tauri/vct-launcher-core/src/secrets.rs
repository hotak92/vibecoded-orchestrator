//! OS keychain wrapper for module secrets.
//!
//! Primary store: keychain (macOS Keychain / Windows Credential Manager /
//! Linux libsecret). Service namespace: `vct.{scope}.{module_id}.{key}`
//! where scope is `{project_id}` for per-project secrets, `global` for
//! machine-wide, `{project_id}.shared` for cross-module-per-project.
//!
//! ─── Architecture note (post-Fix-#3 cleanup, 0.1.7) ──────────────────
//!
//! Earlier in 0.1.7 (PR #171, "Fix #3") this module also mirrored a
//! hard-coded allowlist of well-known shared keys (`github_pat`,
//! `OPENAI_API_KEY`, etc.) to `~/.vct-secrets/<key>` files so bundled
//! MCP wrappers and hooks could read them with `cat`. That was an
//! escape hatch for wrappers that pre-dated the launcher's keychain
//! layer; it was rejected by the project owner because:
//!
//!   * It hard-codes a set of "blessed" keys that bypass the per-project
//!     active-flag gate (Lifecycle B). A paused secret in the launcher
//!     GUI was still readable on disk.
//!   * It materialises secret values to disk for any tool that scans
//!     `~/.vct-secrets/`, weakening the "keychain is authoritative"
//!     contract.
//!   * It scales by a hard-coded allowlist, not by the per-project
//!     access matrix the launcher already maintains.
//!
//! Replacement: the launcher's hub HTTP server (port 7700, see
//! `crate::hub::modules_api::project_env`) exposes
//! `GET /api/v1/projects/{id}/env`, which returns the active set of
//! (key, value) pairs the project is entitled to — keychain resolution
//! + active-flag gating + cross-launcher pause check, all in one
//! place. Bundled wrappers consume that endpoint via the shared
//! resolver helper at `templates/scripts/vct_secrets_resolve.sh`
//! (Bash) / `.ps1` (PowerShell). See `docs/VCT_SECRETS_PRIMITIVE.md`.
//!
//! Reads in this module go through the keychain only. There is no
//! file-side mirror anywhere in the launcher's set/delete paths.
//! One consumer path still writes file artefacts under `~/.vct-secrets/`,
//! an INTENTIONAL exception that's outside the launcher's runtime:
//!
//!   * `tools/vct-secrets/` — the user-facing `vct` CLI for set/get
//!     of arbitrary file-based secrets. This is a Phase 1 primitive
//!     used by external scripts that don't talk to the hub; it stays
//!     as-is.
//!
//! ─── 0.1.7 fork-readiness sweep (2026-05-08) ─────────────────────────
//!
//! `commands::installer::register_github_pat` previously wrote the
//! onboarding-wizard PAT to `~/.vct-secrets/shared/github_pat` instead
//! of going through this module. That was the one remaining
//! "the launcher writes a secret in plaintext to a file" path, flagged
//! as fork-blocking by the secrets-architecture audit. It now uses
//! `secrets::set(SecretScope::Shared { project_id: SENTINEL_SHARED },
//! "user", "github_pat", &token)` — see the doc comment on the
//! `register_github_pat` block in `commands/installer.rs` for the
//! migration semantics (`migrate_github_pat_file_to_keychain`,
//! gated behind the `app_state` flag `github_pat.file_to_keychain.v1`,
//! plus `migrate_github_pat_installer_to_user_module_id` gated behind
//! `github_pat.installer_to_user_module_id.v1`).
//!
//! 2026-05-10 (post-0.2.0 backlog #6): the module_id segment changed
//! from `"installer"` (which only `register_github_pat` used) to
//! `"user"` (the canonical user-bucket the SecretsPanel "Shared (this
//! user)" tab also writes to). Both writers now share one keychain
//! row, eliminating the stale-shadow row that appeared when a user
//! used both UI flows over time.
//!
//! That tuple is also what the launcher's PAT resolver
//! (`commands/installer.rs::resolve_github_pat`, behind the PAT status
//! surfaces) reads. No env writer emits `GITHUB_TOKEN` into project files
//! since v0.2.73 — consumers resolve it at need through the hub.
//!
//! `commands::installer::*` is the only path that calls into this
//! module from outside `commands/secrets_cmd.rs`. This module remains
//! pure keychain.
//!
//! ─── Concurrency model (test vs runtime, 2026-05-08) ─────────────────
//!
//! Real-world keychain access from this module is concurrency-safe:
//! libsecret + gnome-keyring-daemon (Linux), Keychain Services (macOS),
//! and Credential Manager (Windows) all serialise their own internal
//! state, and reads are independent — two processes calling
//! `secrets::get` on different (or same) entries don't race. Writes
//! happen at GUI-rate (a user clicking "Save" in SecretsPanel, or the
//! OnboardingWizard registering a PAT once), so contention in
//! production is bounded by user click-rate, not parallelism.
//!
//! TESTS are different. `cargo test --lib` defaults to ~8 parallel
//! threads; multiple test modules write/delete the same keychain
//! entries (most pressingly `vct._user_shared_.shared.user/github_pat`
//! — and, for the module_id-consolidation migration tests, the legacy
//! `vct._user_shared_.shared.installer/github_pat` slot too)
//! within a few hundred milliseconds. The daemon side handles each
//! D-Bus request atomically, but under that write rate gnome-keyring
//! has been seen to return `keyring::Error::PlatformFailure` and to
//! SIGTRAP-crash, taking the SSH-agent integration down with it
//! (observed: 2026-05-08 and 2026-05-13 — the latter happened on the
//! user's machine DURING this very mitigation work and is what drove
//! the four-layer defence below).
//!
//! Four-layer defence:
//!
//!   1. **Single-threaded test execution** (`scripts/test-keychain-safe
//!      .{sh,ps1}`) — the canonical way to run the test suite locally
//!      AND in CI. Pinned via `RUST_TEST_THREADS=1` (forwarded as
//!      `-- --test-threads=1` to the test binary). The other three
//!      layers exist for defence-in-depth, but this is the load-bearing
//!      one — with parallel test execution, even the pacing + retry
//!      below have been seen to be insufficient because
//!      `keyring::Entry::new()` probe calls and `keyring_available()`
//!      helpers bypass the in-crate pacing layer.
//!
//!   2. **Test-side mutex** (`test_serialize::keychain_serialize_lock`,
//!      below) — process-wide mutex serialising every keychain-touching
//!      test in the launcher binary. Even with `--test-threads=1` this
//!      is still useful: it documents the contract at the call site and
//!      protects against accidental re-introduction of parallelism via
//!      `#[tokio::test(flavor = "multi_thread")]` or a future tooling
//!      change. Tests in `commands::dashboard`, `commands::installer::
//!      github_pat_keychain_tests`, `commands::desktop_shortcut`,
//!      `commands::secrets_cmd`, and `hub::modules_api` all acquire
//!      that mutex.
//!
//!   3. **Runtime rate-limit** (`paced_call`) — every `set`/`get`/
//!      `delete` call goes through a process-wide mutex that enforces
//!      ≥150ms between consecutive calls. This caps the rate at which
//!      the launcher hits the OS daemon to ~6.7 ops/sec — well below
//!      the threshold at which gnome-keyring 46.x has been observed to
//!      crash under repeated load. Pacing is invisible to single-shot
//!      callers (mutex contention adds <1ms for sparse callers) and is
//!      essential for the burst case (a watcher tick that re-reads 20
//!      project envs in succession). This protects PRODUCTION too —
//!      the launcher shares the daemon with the user's other apps.
//!
//!   4. **Retry with backoff** (`retry_with_backoff`) — on
//!      `PlatformFailure` (the daemon-hiccup error), up to THREE
//!      retries with progressive backoff (50ms, 250ms, 1000ms). The 1s
//!      tail gives the daemon time to respawn fully after a SIGTRAP
//!      before we give up. Permanent errors (`NoEntry`, `BadEncoding`,
//!      `TooLong`, `Invalid`, `Ambiguous`, `NoStorageAccess`) are NOT
//!      retried — retrying won't change their outcome.
//!
//! Layer 1 (single-threaded tests) is mandatory. Layers 2–4 are
//! defence-in-depth: they don't fully prevent a SIGTRAP under parallel
//! load (the keyring crate's `Entry::new()` and direct `set_password`/
//! `get_password` calls in test probe helpers bypass the pacing layer),
//! but they make local development less fragile and they harden the
//! production runtime against the same class of daemon-overload bug.
//!
//! Worst-case added latency on the failure path: 150ms pacing + 50ms
//! + 250ms + 1000ms = ~1.45s before propagating an error.

use crate::secret_value_shape;
// `keyring::Entry` remains the keychain primitive on Windows / macOS (their
// native backends do not exhibit the connect-per-op daemon fragility the Linux
// arm mitigates). On Linux the hot-path builds a `KeychainEntry` (below) that
// routes through the process-wide persistent Secret-Service connection instead.
#[cfg(not(target_os = "linux"))]
use keyring::Entry;

// v0.2.102 (review N2): the in-process pacing, cross-process flock pacing and
// bounded keychain-worker machinery moved WHOLESALE to `secrets_worker` (pure
// move, no behaviour change). The re-exports below keep every existing
// `secrets::…` path — and this file's own call sites and tests — resolving;
// `cross_process_pace` stays reachable for `test_serialize` and the tests.
#[cfg(all(unix, any(test, debug_assertions)))]
pub(crate) use crate::secrets_worker::cross_process_pace;
#[cfg(all(unix, any(test, debug_assertions)))]
pub use crate::secrets_worker::TestPacePathGuard;
#[cfg(any(test, debug_assertions))]
pub use crate::secrets_worker::{
    abandoned_keychain_worker_outstanding, TestKeychainTimeoutGuard, TestSpacingGuard,
};
pub use crate::secrets_worker::{is_keychain_unavailable_detail, KeychainTimeout};
pub(crate) use crate::secrets_worker::{
    paced_call, run_keychain_with_timeout, run_keychain_with_timeout_ctx, with_cross_process_pace,
};

const SERVICE_PREFIX: &str = "vct";

/// The service-string prefix in force for the CURRENT thread.
///
/// Production: always [`SERVICE_PREFIX`] (`"vct"`) — there is no way to reach
/// anything else, because the only writer of the alternative is the test-only
/// [`for_tests::KeychainNamespaceGuard`], which nothing in a shipped code path
/// constructs.
///
/// Test/debug builds (`cfg(any(test, debug_assertions))` — the same gate the
/// mock-keychain seam uses): while a test holds
/// [`test_serialize::keychain_serialize_lock`] the prefix becomes
/// `vct-test-<pid>`, so keychain entries the test writes land BESIDE the real
/// user's entries instead of ON them. The (scope, module_id, key) tuple the
/// test passes is unchanged — same production constants, same call path, same
/// real OS keychain — only the OS-level service namespace moves. See the
/// "Hermetic keychain namespace" section in [`for_tests`] for the incident
/// this closes.
fn current_service_prefix() -> std::borrow::Cow<'static, str> {
    #[cfg(any(test, debug_assertions))]
    {
        if let Some(ns) = for_tests::active_keychain_namespace() {
            return std::borrow::Cow::Owned(ns);
        }
    }
    std::borrow::Cow::Borrowed(SERVICE_PREFIX)
}

// ─── Keychain primitive abstraction (v0.3.0 WP-K) ─────────────────────────────
//
// The `set`/`get`/`delete` hot paths construct a `KeychainEntry` INSIDE the
// `retry_with_backoff` closure (the P9 invariant: construction shares the same
// paced_call + backoff as the op). `KeychainEntry` has one job — present the
// exact `new(&service, &key)? -> { set_password / get_password /
// delete_credential }` shape both platform arms need, so the closure spelling
// (and the P9 structural pin) is identical everywhere:
//
//   * Linux  → delegates to `secrets_ss_connection`, which reuses ONE
//              process-wide D-Bus Secret-Service session for get/set/delete AND
//              the Background lock probe (K-2), so connect-per-op churn is cut,
//              not merely halved. Errors are mapped to `keyring::Error` so the
//              caller's transient/permanent classification (`is_transient`),
//              retry loop, and `NoEntry` handling are byte-identical to the
//              pre-persistent-connection path.
//   * others → a thin newtype over `keyring::Entry` (unchanged behaviour).
//
// The methods return `keyring::Result<…>` so `retry_with_backoff`'s
// `FnMut() -> keyring::Result<T>` closure signature is unchanged on both arms.
// The raw keychain write primitive `.set_password(` therefore still appears
// ONLY in this file (the Linux D-Bus writer in `secrets_ss_connection` uses the
// dbus `Item::set_secret`, a different needle), preserving the A4 chokepoint
// guard.

/// A single keychain entry handle for one `(service, key)` pair. See the module
/// section comment above for the two platform arms.
struct KeychainEntry {
    #[cfg(target_os = "linux")]
    service: String,
    #[cfg(target_os = "linux")]
    key: String,
    #[cfg(not(target_os = "linux"))]
    inner: Entry,
}

/// Map a persistent-connection op error to the `keyring::Error` the caller's
/// retry/classification layer already understands. A transient failure becomes
/// `PlatformFailure` (retried by `retry_with_backoff`); a permanent failure
/// becomes `NoStorageAccess` (NON-transient — never retried, so a locked /
/// prompt-dismissed store can't re-pop the dialog via a retry, exactly as the
/// keyring path behaves). `NoEntry` maps to `keyring::Error::NoEntry` so the
/// get/delete `NoEntry` arms fire unchanged.
#[cfg(target_os = "linux")]
fn ss_error_to_keyring(err: crate::secrets_ss_connection::SsOpError) -> keyring::Error {
    use crate::secrets_ss_connection::SsOpError;
    match err {
        SsOpError::NoEntry => keyring::Error::NoEntry,
        SsOpError::Transient(_) => keyring::Error::PlatformFailure(Box::new(err)),
        SsOpError::Permanent(_) => keyring::Error::NoStorageAccess(Box::new(err)),
    }
}

impl KeychainEntry {
    /// Construct a handle for `(service, key)`. On Linux this is cheap (it just
    /// owns the two strings — the D-Bus session is the shared persistent one,
    /// touched only when an op runs); on other platforms it builds a
    /// `keyring::Entry` exactly as before.
    #[cfg(target_os = "linux")]
    fn new(service: &str, key: &str) -> keyring::Result<Self> {
        Ok(Self {
            service: service.to_string(),
            key: key.to_string(),
        })
    }

    #[cfg(not(target_os = "linux"))]
    fn new(service: &str, key: &str) -> keyring::Result<Self> {
        Ok(Self {
            inner: Entry::new(service, key)?,
        })
    }

    #[cfg(target_os = "linux")]
    fn set_password(&self, value: &str) -> keyring::Result<()> {
        crate::secrets_ss_connection::write_secret(&self.service, &self.key, value)
            .map_err(ss_error_to_keyring)
    }

    #[cfg(not(target_os = "linux"))]
    fn set_password(&self, value: &str) -> keyring::Result<()> {
        self.inner.set_password(value)
    }

    #[cfg(target_os = "linux")]
    fn get_password(&self) -> keyring::Result<String> {
        crate::secrets_ss_connection::read_secret(&self.service, &self.key)
            .map_err(ss_error_to_keyring)
    }

    #[cfg(not(target_os = "linux"))]
    fn get_password(&self) -> keyring::Result<String> {
        self.inner.get_password()
    }

    #[cfg(target_os = "linux")]
    fn delete_credential(&self) -> keyring::Result<()> {
        crate::secrets_ss_connection::remove_secret(&self.service, &self.key)
            .map_err(ss_error_to_keyring)
    }

    #[cfg(not(target_os = "linux"))]
    fn delete_credential(&self) -> keyring::Result<()> {
        self.inner.delete_credential()
    }
}

/// Best-effort graceful close of the persistent keychain connection. On Linux
/// this drains the process-wide Secret-Service session (one clean disconnect at
/// a controlled moment, instead of an abrupt teardown mid-op). No-op elsewhere.
/// Called from the hub shutdown path and the launcher exit event.
///
/// Exit is BOUNDED, not unconditional: `secrets_ss_connection::shutdown` uses a
/// `try_lock` with a short (≤900ms) deadline — long enough for a normally
/// finishing in-flight op to complete and get a clean close (v0.2.110), but if
/// the keychain worker is still mid-op past it — including parked on a user
/// unlock prompt, which is itself bounded only at
/// `SHARED_MAX_PROMPT_TIMEOUT_SECS` (120s) — the drain is SKIPPED and the
/// process teardown closes the socket abruptly (today's
/// pre-persistent-connection behaviour). It therefore never stalls exit waiting
/// on a prompt. No-op on Windows / macOS.
pub fn shutdown_keychain_connection() {
    #[cfg(target_os = "linux")]
    crate::secrets_ss_connection::shutdown();
}

/// Interactive UNLOCK of the Linux login collection — the primitive behind
/// the launcher's "Unlock keychain" button (v0.2.110). Returns the POST-action
/// lock state from a fresh probe: `Some(true)` still locked, `Some(false)`
/// unlocked, `None` unknown.
///
/// Secret Service `Unlock` + `Prompt.Prompt` on the ONE shared persistent
/// connection (`secrets_ss_connection::unlock_default_collection`), run on the
/// keychain worker with its interactive caller budget. It deliberately does
/// NOT hold the cross-process pace flock while a human answers the prompt:
/// doing so stalls sibling processes' secret reads. A process sitting on the
/// modal prompt generates no daemon traffic, so there is no burst to pace;
/// ordinary non-interactive operations keep their cross-process pacing.
///
/// The caller budget is `KEYCHAIN_INTERACTIVE_STUCK_AFTER` (150s) — it must
/// outlast the shared connection's 120s prompt bound so a person typing a
/// passphrase is never cut off by the 10s background op timeout. The OS dialog
/// handles the password; nothing here reads, logs or stores it.
///
/// The platform dispatch (Windows's no-lock refusal and macOS's lack of a
/// read-only lock probe) lives in the app crate's `commands::keychain_unlock`,
/// beside the offer decision — this file stays the Linux chokepoint.
#[cfg(target_os = "linux")]
fn run_interactive_secret_service_unlock<F>(unlock: F) -> Result<Option<bool>, KeychainError>
where
    F: FnOnce() -> Result<(), crate::secrets_ss_connection::SsOpError> + Send + 'static,
{
    let result = crate::secrets_worker::run_keychain_with_timeout_ctx_within(
        CallContext::Interactive,
        crate::secrets_worker::KEYCHAIN_INTERACTIVE_STUCK_AFTER,
        unlock,
    );
    match result {
        Ok(Ok(())) => Ok(probe_default_collection_locked()),
        Ok(Err(e)) => Err(KeychainError::Other(format!("keychain unlock: {e}"))),
        Err(to) => Err(KeychainError::Other(format!("keychain unlock: {to}"))),
    }
}

pub fn unlock_login_collection_interactive() -> Result<Option<bool>, KeychainError> {
    // Hermeticity (mirrors the lock probe): the thread-local mock store cannot
    // be locked, and a mocked test must never reach the host's real daemon.
    #[cfg(any(test, debug_assertions))]
    if for_tests::mock_is_active() {
        return Ok(Some(false));
    }
    #[cfg(target_os = "linux")]
    {
        run_interactive_secret_service_unlock(
            crate::secrets_ss_connection::unlock_default_collection,
        )
    }
    #[cfg(not(target_os = "linux"))]
    {
        Err(KeychainError::Other(
            "the Secret Service unlock path is Linux-only".into(),
        ))
    }
}

/// The `project_id` slot of a `shared`-scope secret — in the keychain
/// (`SecretScope::Shared { project_id: SENTINEL_SHARED }` →
/// `vct._user_shared_.shared.<module>`) and in `secret_active_state`. THE one
/// definition (R7b F15: until v0.2.97 seven files each declared their own
/// copy); every writer and reader imports it from here.
pub const SENTINEL_SHARED: &str = "_user_shared_";
/// The `project_id` slot of a `global`-scope secret in `secret_active_state`
/// (the keychain's `Global` scope carries no project). The one definition.
pub const SENTINEL_GLOBAL: &str = "_global_";

#[derive(Debug, Clone, Copy)]
pub enum SecretScope<'a> {
    /// Per-project secret: one value per (project, module).
    PerProject { project_id: &'a str },
    /// Machine-wide secret shared across all projects.
    Global,
    /// Shared across modules within a single project.
    Shared { project_id: &'a str },
}

impl<'a> SecretScope<'a> {
    /// Build the full keychain service string for a (scope, module, key).
    ///
    /// Keychain backends key off (service, username). We use `service` as
    /// the full namespace and `username` as the secret key to keep entries
    /// discoverable in the OS credential manager UI.
    pub fn service_name(&self, module_id: &str) -> String {
        let prefix = current_service_prefix();
        match self {
            SecretScope::PerProject { project_id } => {
                format!("{}.{}.{}", prefix, project_id, module_id)
            }
            SecretScope::Global => {
                format!("{}.global.{}", prefix, module_id)
            }
            SecretScope::Shared { project_id } => {
                format!("{}.{}.shared.{}", prefix, project_id, module_id)
            }
        }
    }
}

// ─── Per-request secret-read session (v0.2.84 D8.2, memory-only) ─────────────
//
// The P7 gnome-keyring SIGTRAP reproduced under `install-bundle --update` +
// `Update all projects`, where the hub `/env` route resolves EVERY active
// secret key ONCE PER PROJECT — so a shared key like `github_pat` is read from
// the daemon N times per update-all (once per project), all back-to-back. A
// per-REQUEST read-through memo collapses the module/bundled/user loops'
// overlapping keys down to ONE daemon read per distinct key per request,
// cutting the daemon traffic that drove the crash.
//
// Hard invariants (pinned by `session_is_memory_only_no_persistence`):
//   * MEMORY-ONLY. The memo lives in a thread-local `SessionState`; it is
//     NEVER written to any file, NEVER stored in a `static` beyond the session
//     object, and NEVER survives the request. A persistent or cross-run secret
//     cache is FORBIDDEN — a stale secret served after a rotation is a
//     correctness AND security defect.
//   * WRITE-THROUGH HONEST. A module-level generation counter is bumped by
//     every successful `set`/`delete`. Each memo entry records the generation
//     it was cached at; a lookup is a HIT only when the recorded generation
//     still equals the current one. So a `set`/`delete` anywhere (this session
//     or another thread) invalidates the memo — a subsequent read re-hits the
//     keychain and sees the new value.
//   * REQUEST-SCOPED. `SecretReadSession` is RAII: `new()` installs a fresh
//     empty memo (saving any outer one for nesting); `Drop` restores the outer
//     value, dropping this session's memo. Outside any session, reads behave
//     exactly as pre-v0.2.84 (no memo consulted, no entry recorded).
//   * ERRORS ARE NOT MEMOIZED. Only a successful `Ok(Some)` / `Ok(None)` is
//     cached. A transient keychain `Err` must stay retryable and must keep
//     flipping the hub's honest `keychain_degraded` flag on every occurrence.
//   * LOCK POSTURE UNCHANGED. The memo is consulted AFTER the Background
//     lock-probe gate (G5/T18 posture byte-identical): a locked Background call
//     still short-circuits to `KeychainError::Locked` and never serves a cached
//     value. The memo only skips the Entry construction + daemon round-trip on
//     an already-successful read within the same request.

/// Process-wide monotonic generation counter. Bumped by every successful
/// keychain `set`/`delete`. `SecretReadSession` memo entries are tagged with
/// the generation at which they were cached and are only served while that tag
/// still matches — so any write/delete transparently invalidates the memo
/// (write-through honesty). Never reset; wraps far beyond any realistic run.
static SECRET_GENERATION: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);

/// Read the current secret generation (see [`SECRET_GENERATION`]).
#[inline]
fn current_secret_generation() -> u64 {
    SECRET_GENERATION.load(std::sync::atomic::Ordering::SeqCst)
}

/// Bump the secret generation, invalidating every outstanding memo entry.
/// Called from the `set`/`delete` chokepoints on a SUCCESSFUL write/delete
/// (both the real keychain path and the test mock path).
#[inline]
fn bump_secret_generation() {
    SECRET_GENERATION.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
}

/// A single cached read outcome: the resolved value (`Some`) or a genuine
/// key-not-present miss (`None`), tagged with the generation at which it was
/// captured. Errors are never cached, so only successful outcomes appear here.
#[derive(Clone)]
struct MemoEntry {
    /// `Some(value)` for a resolved secret; `None` for a genuine miss.
    value: Option<String>,
    /// Generation counter value at capture time; the entry is a valid hit
    /// only while this equals [`current_secret_generation`].
    gen: u64,
}

/// The per-session read-through memo. Keyed by `(service_name, key)` — the same
/// (scope, module_id) → service string + key tuple that uniquely identifies a
/// keychain row.
#[derive(Default)]
struct SessionState {
    memo: std::collections::HashMap<(String, String), MemoEntry>,
    /// v0.2.102: set when a read in this session failed because the keychain
    /// was UNAVAILABLE (worker busy / op timed out / backend stuck) rather
    /// than erroring — lets the hub answer `keychain_unavailable` (retry)
    /// instead of `keychain_error`, and never a `key_not_active` miss. A
    /// boolean only: no key name, no value.
    unavailable: bool,
    /// v0.2.102: the request's one definite lock-probe answer, reused by every
    /// Background read in the session.
    lock_probe: Option<Option<bool>>,
}

thread_local! {
    /// The ambient session for the current thread, if any. `Some` for the
    /// lifetime of a [`SecretReadSession`] guard; `None` otherwise (reads then
    /// behave exactly as pre-v0.2.84). Held in a `RefCell` so the read hot-path
    /// can both consult and populate it. NEVER a global `static` value store —
    /// the whole point is that it is torn down per request.
    static SECRET_SESSION: std::cell::RefCell<Option<SessionState>> =
        const { std::cell::RefCell::new(None) };
}

/// RAII per-request secret-read session. While alive, every
/// [`get_with_context`] call on this thread consults (and populates) a
/// memory-only read-through memo, so repeated reads of the same
/// `(scope, module_id, key)` within one request hit the OS keychain exactly
/// ONCE. Dropping the guard tears the memo down (nothing persists).
///
/// Nesting is supported: a `new()` saves any outer session and restores it on
/// `Drop`, so an inner scope gets a fresh memo without corrupting the outer
/// one. The hub creates exactly one per `/env` request; there is no other
/// caller today.
///
/// The guard is intentionally `!Send` (it borrows a thread-local): a session
/// is valid only for a contiguous synchronous read sequence on one thread,
/// which is exactly how the hub `/env` handler uses it (no `.await` between the
/// resolution loops). Do NOT hold one across an `.await`.
#[must_use = "a SecretReadSession only memoizes reads while it is alive"]
pub struct SecretReadSession {
    /// The outer session (if any) to restore on drop — supports nesting.
    prev: Option<SessionState>,
    /// A `SecretReadSession` must not cross threads (it borrows a thread-local).
    _not_send: std::marker::PhantomData<*const ()>,
}

impl SecretReadSession {
    /// Begin a fresh memory-only read session on the current thread. Any
    /// existing session is saved and restored on drop (nesting).
    pub fn new() -> Self {
        let prev = SECRET_SESSION.with(|cell| cell.borrow_mut().replace(SessionState::default()));
        Self {
            prev,
            _not_send: std::marker::PhantomData,
        }
    }

    /// v0.2.102: did any read in THIS thread's active session fail because the
    /// keychain was unavailable (busy / timed out / stuck)? `false` when no
    /// session is active.
    pub fn saw_unavailable() -> bool {
        SECRET_SESSION.with(|cell| cell.borrow().as_ref().is_some_and(|s| s.unavailable))
    }

    /// Test-only: how many distinct `(service, key)` entries this thread's
    /// active session has memoized. `None` when no session is active.
    #[cfg(any(test, debug_assertions))]
    pub fn memoized_len() -> Option<usize> {
        SECRET_SESSION.with(|cell| cell.borrow().as_ref().map(|s| s.memo.len()))
    }
}

impl Default for SecretReadSession {
    fn default() -> Self {
        Self::new()
    }
}

impl Drop for SecretReadSession {
    fn drop(&mut self) {
        // Restore the outer session (or clear to None). This DROPS this
        // session's memo — the memory-only guarantee: nothing survives the
        // request.
        SECRET_SESSION.with(|cell| {
            *cell.borrow_mut() = self.prev.take();
        });
    }
}

/// Record that a read in the active session hit keychain UNAVAILABILITY. No-op
/// without an active session.
fn session_note_unavailable() {
    SECRET_SESSION.with(|cell| {
        if let Some(session) = cell.borrow_mut().as_mut() {
            session.unavailable = true;
        }
    });
}

/// The active session's stored lock-probe answer, if any (`None` = no session
/// or not probed yet).
#[cfg_attr(not(target_os = "linux"), allow(dead_code))]
fn session_lock_probe_get() -> Option<Option<bool>> {
    SECRET_SESSION.with(|cell| cell.borrow().as_ref().and_then(|s| s.lock_probe))
}

/// Remember the request's lock-probe answer. No-op without a session.
#[cfg_attr(not(target_os = "linux"), allow(dead_code))]
fn session_lock_probe_put(answer: Option<bool>) {
    SECRET_SESSION.with(|cell| {
        if let Some(session) = cell.borrow_mut().as_mut() {
            session.lock_probe = Some(answer);
        }
    });
}

/// Look up `(service, key)` in the active session's memo, if any. Returns
/// `Some(value)` only for a still-current entry (generation matches). A missing
/// entry, a stale entry (generation bumped by a `set`/`delete`), or no active
/// session all yield `None` → the caller performs a real keychain read.
fn session_memo_lookup(service: &str, key: &str) -> Option<Option<String>> {
    SECRET_SESSION.with(|cell| {
        let session = cell.borrow();
        let session = session.as_ref()?;
        let entry = session.memo.get(&(service.to_string(), key.to_string()))?;
        if entry.gen == current_secret_generation() {
            Some(entry.value.clone())
        } else {
            None
        }
    })
}

/// Record a SUCCESSFUL read outcome (`Some(value)` or a genuine `None` miss)
/// into the active session's memo, tagged with `read_gen` — the generation
/// SNAPSHOTTED BY THE CALLER *before* the underlying keychain read began. No-op
/// when no session is active. Errors are never recorded here (callers only call
/// this on `Ok`).
///
/// v0.2.84 (review F2 — TOCTOU close): the entry MUST carry the PRE-READ
/// generation, never `current_secret_generation()` read here at store time. If a
/// concurrent `set`/`delete` bumps the generation DURING the read (between the
/// caller's snapshot and this store), tagging with the post-bump value would make
/// the stale pre-write outcome look CURRENT — a subsequent `session_memo_lookup`
/// (which compares `entry.gen == current_secret_generation()`) would then serve
/// the value the caller read *before* the concurrent write. Tagging with the
/// pre-read snapshot means the mid-read bump leaves `entry.gen < current`, so the
/// entry reads as stale and the next lookup re-hits the keychain. Write-through
/// honesty holds even across a read that races a write.
fn session_memo_store(service: &str, key: &str, value: &Option<String>, read_gen: u64) {
    SECRET_SESSION.with(|cell| {
        if let Some(session) = cell.borrow_mut().as_mut() {
            session.memo.insert(
                (service.to_string(), key.to_string()),
                MemoEntry {
                    value: value.clone(),
                    gen: read_gen,
                },
            );
        }
    });
}

// ─── Short cross-request value cache (v0.2.102 R1, owner 2026-10-07) ─────────
//
// The cache sits ABOVE the store switch in `get_with_context`: one lookup
// before the store is consulted, one store after it answered — whether that
// store is the OS keychain or the test mock. So the hermetic mock tests
// exercise the production cache code, not a copy of it.

/// Default lifetime of a cached resolved value: ~30 s (owner ruling: keep it
/// simple — one map, fixed TTL, no sweeper, no persistence).
const SECRET_VALUE_CACHE_TTL_SECS_DEFAULT: u64 = 30;

// Thread-local (W6-P): a TTL pinned by one test never changes the cache
// behaviour another concurrently running test observes.
#[cfg(any(test, debug_assertions))]
thread_local! {
    static TEST_VALUE_CACHE_TTL_OVERRIDE: std::cell::Cell<Option<std::time::Duration>> =
        const { std::cell::Cell::new(None) };
}

/// The value-cache TTL in force: the test override, else `VCT_HUB_SECRET_CACHE_SECS`
/// (whole seconds; `0` DISABLES the cache), else the 30 s default. `None` = disabled.
///
/// While the test mock is the store on this thread and no TTL is pinned, the
/// cache is OFF: the many mock tests that drive the store directly (one-shot
/// read failures, unavailability, mid-read hooks) assume every read reaches
/// it. A test that exercises the cache pins a TTL with
/// [`TestValueCacheTtlGuard`] and then runs the very lookup/store code
/// production runs.
#[cfg(any(test, debug_assertions))]
fn current_value_cache_ttl() -> Option<std::time::Duration> {
    if let Some(ttl) = TEST_VALUE_CACHE_TTL_OVERRIDE.with(|c| c.get()) {
        return (ttl.as_nanos() > 0).then_some(ttl);
    }
    if for_tests::mock_is_active() {
        return None;
    }
    production_value_cache_ttl()
}

#[cfg(not(any(test, debug_assertions)))]
fn current_value_cache_ttl() -> Option<std::time::Duration> {
    production_value_cache_ttl()
}

fn production_value_cache_ttl() -> Option<std::time::Duration> {
    static TTL: std::sync::OnceLock<Option<std::time::Duration>> = std::sync::OnceLock::new();
    *TTL.get_or_init(|| {
        match std::env::var("VCT_HUB_SECRET_CACHE_SECS") {
            Ok(raw) => match raw.trim().parse::<u64>() {
                Ok(secs) => (secs > 0).then(|| std::time::Duration::from_secs(secs)),
                Err(_) => {
                    tracing::debug!(
                        value = %raw,
                        "VCT_HUB_SECRET_CACHE_SECS is not a whole number of seconds —                          using the 30s default"
                    );
                    Some(std::time::Duration::from_secs(SECRET_VALUE_CACHE_TTL_SECS_DEFAULT))
                }
            },
            Err(_) => Some(std::time::Duration::from_secs(SECRET_VALUE_CACHE_TTL_SECS_DEFAULT)),
        }
    })
}

/// Test-only RAII guard pinning the value-cache TTL for THIS thread (`0`
/// disables). Restores the previous override on drop. Under the test mock the
/// cache is active only while such a guard is held.
#[cfg(any(test, debug_assertions))]
pub struct TestValueCacheTtlGuard {
    prev: Option<std::time::Duration>,
}

#[cfg(any(test, debug_assertions))]
impl TestValueCacheTtlGuard {
    pub fn new(ttl: std::time::Duration) -> Self {
        let prev = TEST_VALUE_CACHE_TTL_OVERRIDE.with(|c| c.replace(Some(ttl)));
        Self { prev }
    }
}

#[cfg(any(test, debug_assertions))]
impl Drop for TestValueCacheTtlGuard {
    fn drop(&mut self) {
        TEST_VALUE_CACHE_TTL_OVERRIDE.with(|c| c.set(self.prev));
    }
}

/// One cached resolved value, tagged with the secret generation at which it
/// was read (any successful `set`/`delete` bumps the generation, so a write
/// anywhere invalidates every entry — a superset of "drop the written key",
/// and the simplest correct rule).
///
/// The generation is PER-PROCESS: a write through this process (the hub's own
/// `/env` writes, migrations) drops entries immediately; a change made through
/// the launcher GUI (the launcher process) reaches the hub after at most the
/// TTL. Pausing needs no invalidation at all — the active/paused gate is
/// upstream of `get_with_context` and re-read on every request, so a paused
/// key is never served from here, cached or not.
struct SecretValueCacheEntry {
    value: String,
    fetched_at: std::time::Instant,
    gen: u64,
}

/// THE cache: `(service, key)` → last resolved value. Process-wide, memory
/// only, never persisted, never encrypted (owner 2026-10-07: the machine's
/// user owns these secrets — the infrastructure protects values from AI
/// agents reading/committing them, not from the local user). No background
/// sweeper: an expired entry is dropped lazily when its key is next read.
static SECRET_VALUE_CACHE: std::sync::OnceLock<
    std::sync::Mutex<std::collections::HashMap<(String, String), SecretValueCacheEntry>>,
> = std::sync::OnceLock::new();

/// The one cache handle (`HashMap::new` is not `const`, hence the `OnceLock`).
fn secret_value_cache(
) -> &'static std::sync::Mutex<std::collections::HashMap<(String, String), SecretValueCacheEntry>> {
    SECRET_VALUE_CACHE.get_or_init(|| std::sync::Mutex::new(std::collections::HashMap::new()))
}

/// The cache slot for `(service, key)` in the store currently answering reads.
/// In production that is always the OS keychain, so the slot is the plain
/// `(service, key)`. In test/debug builds a thread whose store is the test
/// mock gets its own namespace (the mock is a per-thread store), so a value one
/// thread's mock holds is never served to a thread reading the keychain or a
/// different mock.
fn value_cache_slot(service: &str, key: &str) -> (String, String) {
    #[cfg(any(test, debug_assertions))]
    if for_tests::mock_is_active() {
        return (
            format!("{}{}", for_tests::mock_value_cache_namespace(), service),
            key.to_string(),
        );
    }
    (service.to_string(), key.to_string())
}

/// Drop every value-cache entry whose slot starts with `namespace` (test seam:
/// a mock store that is cleared or disabled takes its cached values with it).
#[cfg(any(test, debug_assertions))]
fn value_cache_forget_namespace(namespace: &str) {
    if let Some(cache) = SECRET_VALUE_CACHE.get() {
        cache
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .retain(|(service, _), _| !service.starts_with(namespace));
    }
}

/// Look up a still-fresh value. `None` when the cache is disabled, the key is
/// absent, the entry expired, or a `set`/`delete` bumped the generation since
/// it was stored (the stale entry is dropped on the spot).
fn value_cache_lookup(service: &str, key: &str) -> Option<String> {
    let ttl = current_value_cache_ttl()?;
    let slot = value_cache_slot(service, key);
    let mut cache = secret_value_cache()
        .lock()
        .unwrap_or_else(|p| p.into_inner());
    let fresh = |e: &SecretValueCacheEntry| {
        e.gen == current_secret_generation() && e.fetched_at.elapsed() <= ttl
    };
    match cache.get(&slot) {
        Some(e) if fresh(e) => Some(e.value.clone()),
        Some(_) => {
            cache.remove(&slot);
            None
        }
        None => None,
    }
}

/// Store a SUCCESSFULLY resolved value (`Ok(Some(_))` only — misses and
/// errors are never cached), tagged with the PRE-read generation snapshot so
/// a write that raced the read invalidates the entry (same F2 rule the
/// session memo obeys).
fn value_cache_store(service: &str, key: &str, value: String, read_gen: u64) {
    if current_value_cache_ttl().is_none() {
        return;
    }
    secret_value_cache()
        .lock()
        .unwrap_or_else(|p| p.into_inner())
        .insert(
            value_cache_slot(service, key),
            SecretValueCacheEntry {
                value,
                fetched_at: std::time::Instant::now(),
                gen: read_gen,
            },
        );
}

// v0.2.72 (P9) rationale (kept for the maintainer): `Entry::new` is itself a
// D-Bus Secret-Service negotiation on Linux (`sync-secret-service`).
// Constructing it OUTSIDE the pacing layer meant a burst of N secret ops fired
// N unpaced D-Bus calls, which crashed gnome-keyring 46.1 on Ubuntu 24.04 under
// concurrency (SIGTRAP, apport-mislabelled "SSH Key Agent closed unexpectedly").
// NOT a leak — VCO's retry recovered, but the crash still popped a dialog. So
// `set`/`get`/`delete` build the `Entry::new(&service, &key)` INSIDE their
// `retry_with_backoff` closure, routing construction through the same
// `paced_call` (150ms process-wide spacing) + progressive backoff as the op.
// v0.2.76 (A4): the shared `entry_result` construction helper was inlined into
// those closures so each owns its `service` String and the whole closure is
// 'static + Send for the bounded-timeout worker; the structural guard
// `p9_source_shape_entry_construction_inside_retried_closure` pins the shape.

// ─── Call context + lock-state honesty (v0.2.82 WP-4a / G5) ───────────────
//
// The four-layer defence above (single-threaded tests + mutex + pacing +
// backoff + bounded worker) prevents/rides-out a gnome-keyring SIGTRAP under
// burst. It does NOT address the SECOND half of the G5 incident: after the
// daemon crash-restarts, the login collection comes back LOCKED, and the next
// Secret-Service access from ANY code path pops the OS unlock dialog. A
// BACKGROUND path (daily weights poll, hub `/env` resolution for hooks/MCPs,
// coordination page-mount fetch) that trips that dialog does so with zero user
// context — the user sees a bare "unlock your keyring" prompt they can't place.
// keyring-rs maps a dismissed prompt to `Error::Prompt` → `NoStorageAccess`,
// which `is_transient` correctly treats as NON-transient (no retry storm), but
// the dialog still popped and the caller still failed opaquely.
//
// Fix: classify every call as Interactive or Background. A Background call on
// Linux PROBES the default collection's `Locked` property FIRST — a pure D-Bus
// property read (`org.freedesktop.Secret.Collection.Locked`) that never
// prompts and never attempts an unlock — and, when locked, returns the
// distinct `KeychainError::Locked` state IMMEDIATELY, WITHOUT constructing a
// `keyring::Entry` (Entry construction is itself a session negotiation that a
// background read must not perform against a locked store). Interactive calls
// skip the probe and proceed exactly as before — a user who just clicked
// "reveal secret" has the context to answer an unlock dialog.
//
// No new retry / auto-unlock / auto-heal is added (standing rule): a locked
// keychain is an honest terminal state surfaced to the caller, not something
// this layer tries to fix.

/// Whether a keychain access originates from an explicit user action on a
/// secrets-bearing surface (`Interactive`) or from a background poll / spawn /
/// hub-resolution / page-mount fetch (`Background`).
///
/// The distinction drives ONE behavioural difference: a `Background` call on
/// Linux probes the collection lock state first and short-circuits to
/// `KeychainError::Locked` (no Entry construction, no prompt) when the store is
/// locked. `Interactive` never probes — the user is present and can answer an
/// OS unlock dialog if one appears.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CallContext {
    /// Explicit user click on a secrets-bearing action (SecretsPanel
    /// save/reveal, OnboardingWizard, license activation). May prompt.
    Interactive,
    /// Poll / spawn / hub-resolution / page-mount fetch. Must never prompt;
    /// probes lock state and soft-fails `Locked` instead.
    Background,
}

/// The ONE Rust source for the locked-keychain remedy. The hub imports this
/// constant so its 503 and `KeychainError::Locked` cannot drift. The launcher
/// button is Linux-only: macOS has no read-only lock probe here.
pub const KEYCHAIN_LOCKED_REMEDY: &str = "on Linux, click Unlock keychain in the launcher or unlock it from your desktop's Passwords app; on macOS, unlock it in Keychain Access; then retry";

/// A keychain access outcome that distinguishes a LOCKED store from every
/// other failure, so callers (and the hub `/env` route) can surface honest
/// states — `keychain_locked` vs `keychain_error` vs the ordinary
/// key-not-present miss — instead of collapsing them all into one opaque
/// `Err(String)`.
///
/// This is deliberately NOT `keyring::Error` (which isn't uniformly `Send`
/// across the bounded-timeout worker channel and carries no launcher-level
/// "locked" notion — a dismissed prompt is `NoStorageAccess`, indistinguishable
/// at that layer from an access-denied ACL).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum KeychainError {
    /// The OS keychain / login collection is LOCKED. A background read
    /// detected this via the lock-state probe and refused to prompt. The
    /// remedy is a user unlock, not a retry.
    Locked,
    /// Any other keychain failure (daemon error after retries, timeout,
    /// worker wedged, shape error). Carries a human-readable detail string;
    /// NEVER a secret value.
    Other(String),
}

impl std::fmt::Display for KeychainError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            KeychainError::Locked => {
                write!(f, "OS keychain is locked — {KEYCHAIN_LOCKED_REMEDY}")
            }
            KeychainError::Other(detail) => write!(f, "{}", detail),
        }
    }
}

impl std::error::Error for KeychainError {}

/// Probe whether the OS default Secret-Service collection is currently LOCKED,
/// WITHOUT constructing a `keyring::Entry` and WITHOUT ever prompting.
///
/// Returns:
///   * `Some(true)`  — collection is locked (a background read must soft-fail).
///   * `Some(false)` — collection is unlocked (proceed).
///   * `None`        — UNKNOWN: the probe could not determine lock state
///                     (no Secret-Service backend, D-Bus unreachable, non-Linux
///                     platform). Callers proceed as before — we cannot be
///                     stricter without breaking non-SecretService setups.
///
/// Implementation (Linux): fetches the default collection and reads its
/// `Locked` D-Bus property. Both are plain reads (`ReadAlias` + `Get Locked`) —
/// they neither unlock nor prompt. v0.3.0 (K-2): the reads go through the SHARED
/// persistent Secret-Service session (the one get/set/delete reuse), so a
/// Background probe no longer opens a fresh throw-away session per read; only if
/// that shared connect fails does it fall back to a fresh
/// `EncryptionType::Plain` + ZERO-max-prompt-timeout session. The whole probe
/// runs inside the bounded-timeout worker so a wedged D-Bus daemon yields `None`
/// (UNKNOWN) rather than hanging.
///
/// macOS / Windows: always `None` (Unlocked-equivalent → proceed). The
/// apple-native ACL prompt model and Windows Credential Manager have different
/// semantics that need their own investigation (see DEFERRALS D4 in the
/// v0.2.82 plan). Documented here so a future maintainer doesn't mistake the
/// `None` for an oversight.
#[cfg(target_os = "linux")]
pub fn probe_default_collection_locked() -> Option<bool> {
    // Allow tests to inject a deterministic lock state without a live D-Bus.
    // An EXPLICIT override always wins — including over the mock check
    // below — so a test that forces LOCKED while the mock is active (the
    // T18 shape) keeps asserting exactly what it asserts.
    #[cfg(any(test, debug_assertions))]
    if let Some(forced) = test_probe_override() {
        return forced;
    }
    // v0.2.91 (WP-D item 3) — HERMETICITY. When the thread-local mock
    // keychain is active, the mock IS the store: get/set/delete never
    // touch the host's Secret Service, so this probe must not either.
    // Without this, a LOCKED host login keyring made every mocked
    // Background read return `Err(Locked)` before the mock was
    // consulted (4 `db::secret_active` resolver tests red locally,
    // green in CI's ephemeral-keyring environment — an ambient-state
    // dependency, not a real signal). The mock store cannot be locked,
    // so the honest answer is "unlocked". Inert in production: the
    // predicate is false unless a test enabled the mock on this thread.
    #[cfg(any(test, debug_assertions))]
    if for_tests::mock_is_active() {
        return Some(false);
    }
    // v0.2.102: inside a `SecretReadSession` (one hub `/env` request) the lock
    // state is probed ONCE and reused by every read of that request. Before,
    // each Background read ran its own probe as a separate worker job — one
    // probe per KEY, ahead of the per-request memo — half of the worker load
    // behind the hub keychain storm. Outside a session nothing changes.
    if let Some(answer) = session_lock_probe_get() {
        return answer;
    }
    // Run the D-Bus property read on the bounded-timeout worker: a wedged
    // Secret Service must not hang the probe. A timeout / worker-stuck →
    // UNKNOWN (None), the conservative "proceed as today" default; only a
    // definite answer is kept for the rest of the request.
    let answer =
        run_keychain_with_timeout(probe_default_collection_locked_blocking).unwrap_or(None);
    if answer.is_some() {
        session_lock_probe_put(answer);
    }
    answer
}

/// Test-only: replace the probe's D-Bus BODY (not the whole probe, unlike
/// `TestProbeGuard`) so the session reuse and the worker path still run.
#[cfg(all(target_os = "linux", any(test, debug_assertions)))]
static TEST_PROBE_BODY_OVERRIDE: std::sync::Mutex<Option<Option<bool>>> =
    std::sync::Mutex::new(None);

/// RAII guard for [`TEST_PROBE_BODY_OVERRIDE`].
#[cfg(all(target_os = "linux", any(test, debug_assertions)))]
pub struct TestProbeBodyGuard {
    prev: Option<Option<bool>>,
}

#[cfg(all(target_os = "linux", any(test, debug_assertions)))]
impl TestProbeBodyGuard {
    pub fn new(answer: Option<bool>) -> Self {
        let mut slot = TEST_PROBE_BODY_OVERRIDE
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        let prev = *slot;
        *slot = Some(answer);
        Self { prev }
    }
}

#[cfg(all(target_os = "linux", any(test, debug_assertions)))]
impl Drop for TestProbeBodyGuard {
    fn drop(&mut self) {
        *TEST_PROBE_BODY_OVERRIDE
            .lock()
            .unwrap_or_else(|p| p.into_inner()) = self.prev;
    }
}

/// Test-only: number of REAL lock probes run (probes that reached the
/// worker). Lets a test prove N Background reads cost one probe, not N.
#[cfg(any(test, debug_assertions))]
pub static LOCK_PROBE_RUNS: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);

/// The blocking body of the Linux lock probe (runs on the worker thread).
/// Separated so the timeout wrapper stays thin and the D-Bus calls are all in
/// one place. Any error in the negotiation / property read → `None` (UNKNOWN).
///
/// v0.3.0 (K-2): route the probe through the SHARED persistent connection first,
/// so a Background read no longer opens a fresh throw-away Secret-Service
/// session per probe (the connect/disconnect churn WP-K exists to cut). The
/// probe is two pure D-Bus reads (`ReadAlias` + `Get Locked`) that can NEVER
/// unlock or prompt (see `secrets_ss_connection::probe_default_collection_locked`),
/// so the shared connection's no-max-prompt-timeout does not risk a dialog. If
/// the shared connect itself fails (transient/permanent), fall back to the
/// ORIGINAL ephemeral 0-timeout session so the probe is no less capable than
/// before.
#[cfg(target_os = "linux")]
fn probe_default_collection_locked_blocking() -> Option<bool> {
    #[cfg(any(test, debug_assertions))]
    LOCK_PROBE_RUNS.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
    #[cfg(any(test, debug_assertions))]
    if let Some(forced) = *TEST_PROBE_BODY_OVERRIDE
        .lock()
        .unwrap_or_else(|p| p.into_inner())
    {
        return forced;
    }
    // Preferred path: reuse the shared session. `Ok(Some/None)` is a definite
    // answer / UNKNOWN; `Err(_)` (shared connect or D-Bus failure) drops through
    // to the ephemeral fallback below.
    match crate::secrets_ss_connection::probe_default_collection_locked() {
        Ok(answer) => return answer,
        Err(_) => { /* fall through to the ephemeral probe */ }
    }
    probe_default_collection_locked_ephemeral()
}

/// Fallback lock probe on a fresh, isolated 0-max-prompt-timeout session — the
/// original WP-4a probe. Used only when the shared connection is unavailable
/// (so we never leave the Background gate blind just because the persistent
/// session could not be established). `Plain` avoids a Diffie-Hellman handshake;
/// timeout 0 guarantees no unlock prompt can appear (belt-and-suspenders, since
/// the reads here also cannot prompt).
#[cfg(target_os = "linux")]
fn probe_default_collection_locked_ephemeral() -> Option<bool> {
    use dbus_secret_service::{EncryptionType, SecretService};
    let ss = SecretService::connect_with_max_prompt_timeout(EncryptionType::Plain, 0).ok()?;
    let collection = ss.get_default_collection().ok()?;
    // `is_locked()` is a pure `Get` of the `Locked` property — no unlock, no
    // prompt. An error here (e.g. no default collection) → UNKNOWN.
    collection.is_locked().ok()
}

/// Non-Linux platforms have no Secret-Service `Locked` probe. Always UNKNOWN →
/// callers proceed as before. (macOS apple-native / Windows Credential Manager
/// prompt semantics are out of scope this release — DEFERRALS D4.)
///
/// The test seam is honoured here exactly as on Linux: the gates that consult
/// this probe (`background_lock_gate`, the hub's full-env handler) are
/// platform-independent code, and a `TestProbeGuard` that only the Linux body
/// reads made their tests assert nothing on Windows and macOS (five of them
/// went red there, v0.2.112).
#[cfg(not(target_os = "linux"))]
pub fn probe_default_collection_locked() -> Option<bool> {
    #[cfg(any(test, debug_assertions))]
    if let Some(forced) = test_probe_override() {
        return forced;
    }
    None
}

/// Test seam: force the lock probe to a fixed answer so the Background-context
/// path can be exercised without a live D-Bus. `Some(Some(true))` = locked,
/// `Some(Some(false))` = unlocked, `Some(None)` = UNKNOWN, `None` = no override
/// (use the real probe). RAII guard is [`TestProbeGuard`].
#[cfg(any(test, debug_assertions))]
static TEST_PROBE_OVERRIDE: std::sync::Mutex<Option<Option<bool>>> = std::sync::Mutex::new(None);

#[cfg(any(test, debug_assertions))]
fn test_probe_override() -> Option<Option<bool>> {
    *TEST_PROBE_OVERRIDE
        .lock()
        .unwrap_or_else(|p| p.into_inner())
}

/// Test-only RAII guard forcing [`probe_default_collection_locked`] to a fixed
/// answer for the guard's lifetime. Restores the previous value on drop.
#[cfg(any(test, debug_assertions))]
pub struct TestProbeGuard {
    prev: Option<Option<bool>>,
}

#[cfg(any(test, debug_assertions))]
impl TestProbeGuard {
    /// `locked`: `Some(true)` = locked, `Some(false)` = unlocked, `None` =
    /// UNKNOWN (probe indeterminate).
    pub fn new(locked: Option<bool>) -> Self {
        let mut slot = TEST_PROBE_OVERRIDE
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        let prev = *slot;
        *slot = Some(locked);
        Self { prev }
    }
}

#[cfg(any(test, debug_assertions))]
impl Drop for TestProbeGuard {
    fn drop(&mut self) {
        let mut slot = TEST_PROBE_OVERRIDE
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        *slot = self.prev;
    }
}

/// Test seam: counts `keyring::Entry` constructions inside the guarded get/set/
/// delete hot paths. A Background call that short-circuits on a locked probe
/// must NOT increment this (T18). Only compiled in test/debug builds.
#[cfg(any(test, debug_assertions))]
pub static ENTRY_CONSTRUCTION_COUNT: std::sync::atomic::AtomicUsize =
    std::sync::atomic::AtomicUsize::new(0);

/// Record one `Entry::new` construction (test/debug builds only). Called from
/// the production hot-path closures so the count reflects real construction,
/// not a test double.
#[cfg(any(test, debug_assertions))]
#[inline]
fn note_entry_construction() {
    ENTRY_CONSTRUCTION_COUNT.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
}

/// 0.1.7 H1 (2026-05-08): retry on transient daemon-hiccup errors.
/// 2026-05-13 upgrade: 1 retry → 3 attempts with progressive backoff
/// after a fresh SIGTRAP crash on the user's machine confirmed the
/// 1-retry budget wasn't enough to ride out a daemon respawn.
///
/// Only `keyring::Error::PlatformFailure` is treated as transient.
/// `NoStorageAccess` (credential store locked / access-denied),
/// `NoEntry` (semantic miss), `BadEncoding` / `TooLong` / `Invalid`
/// / `Ambiguous` (permanent shape errors) all propagate immediately —
/// retrying any of them won't change the outcome and would just add
/// latency to every error.
///
/// v0.2.82 (WP-4a / G5c) — WHY the prompt path can't be reached by a retry:
/// keyring-rs maps a DISMISSED OS unlock prompt to `Error::Prompt` →
/// `NoStorageAccess`. Because `NoStorageAccess` is NON-transient here, a
/// dismissed prompt (or a locked store) propagates on the FIRST attempt — the
/// `PlatformFailure` retry loop is never entered for it, so no retry can
/// re-pop the unlock dialog. (Prompts arise only from unlock ATTEMPTS; the
/// lock-state probe added in WP-4a reads the `Locked` property and never
/// attempts an unlock, so it can't prompt either.) A dismissed prompt is a
/// final answer. Pinned by `is_transient_no_storage_access_is_not_retried_g5c`.
fn is_transient(err: &keyring::Error) -> bool {
    matches!(err, keyring::Error::PlatformFailure(_))
}

/// Progressive backoff schedule for `retry_with_backoff`. The last entry
/// (1000ms) is long enough for the OS daemon to respawn after a SIGTRAP
/// — observed respawn time on Linux + gnome-keyring 46.1 is ~200-400ms,
/// so 1s leaves comfortable headroom.
///
/// Total worst-case wait across all backoffs: 50 + 250 + 1000 = 1300ms.
/// On top of that the call itself may take up to ~1s waiting for D-Bus,
/// so the failure-path budget is ~2.5s before propagating.
const BACKOFF_SCHEDULE: [std::time::Duration; 3] = [
    std::time::Duration::from_millis(50),
    std::time::Duration::from_millis(250),
    std::time::Duration::from_millis(1000),
];

/// Run `f` with rate-limiting + progressive-backoff retries on transient
/// `keyring::Error`. Each attempt goes through `paced_call`, so the
/// daemon sees a steady-state ≤6.7 ops/sec even when many callers are
/// active concurrently.
///
/// Attempt budget = `BACKOFF_SCHEDULE.len() + 1` = 4 (1 initial + 3
/// retries). The schedule is consumed in order; on attempt N (1-indexed,
/// N > 1) we sleep `BACKOFF_SCHEDULE[N - 2]` before running `f` again.
///
/// The closure is `FnMut` because each call re-issues a D-Bus / native
/// API call — there is no shared state captured between attempts.
/// Test seam: callers can pass a closure whose body counts invocations
/// to verify "at most 4 attempts" without standing up a real keychain.
pub(crate) fn retry_with_backoff<T>(
    mut f: impl FnMut() -> keyring::Result<T>,
) -> keyring::Result<T> {
    let mut last_err: Option<keyring::Error> = None;
    for attempt in 0..=BACKOFF_SCHEDULE.len() {
        if attempt > 0 {
            std::thread::sleep(BACKOFF_SCHEDULE[attempt - 1]);
        }
        match paced_call(&mut f) {
            Ok(v) => return Ok(v),
            Err(e) if is_transient(&e) => {
                last_err = Some(e);
                continue;
            }
            Err(e) => return Err(e),
        }
    }
    // All attempts exhausted on transient errors. Propagate the last one.
    Err(last_err.expect("loop runs at least once"))
}

/// ONE shared probe for TESTS: is the OS keychain backend reachable *and
/// responsive*? Writes + deletes a canary under a private namespace, bounded
/// by the same timeout primitive (a wedged Secret Service → `false`, the
/// conservative default). Replaces the three duplicated `keyring_available()`
/// test copies (installer.rs / openai_cmd.rs / vct-hub modules_api.rs).
///
/// v0.2.102: this is NOT a production policy input any more. It WRITES to the
/// keychain and it answers `false` whenever the worker is merely busy — which
/// is how the hub's memoized "backend available" flag got pinned to `false`
/// for a whole process (every degraded read then answered `key_not_active`).
/// Production asks [`keychain_backend_available`], which is read-only.
pub fn keyring_probe_available() -> bool {
    run_keychain_with_timeout_ctx(CallContext::Interactive, || {
        // v0.3.0 (WP-K): the probe uses the SAME `KeychainEntry` primitive as
        // the real ops, so on Linux it exercises the persistent Secret-Service
        // connection (and reflects its reachability) rather than opening a
        // separate one-shot session.
        let entry = match KeychainEntry::new("vct.probe.keyring_available", "probe") {
            Ok(e) => e,
            Err(_) => return false,
        };
        if entry.set_password("canary").is_err() {
            return false;
        }
        let _ = entry.delete_credential();
        true
    })
    .unwrap_or(false)
}

// ─── Backend availability (v0.2.82 CI fix; read-only + definite-only v0.2.102) ─
//
// "keychain_degraded" (hub /env → 503) means a keychain that NORMALLY WORKS
// failed a read. On hosts with NO Secret Service backend at all (headless CI,
// servers), every keychain read errors by construction — that is not
// degradation, it is the pre-v0.2.82 no-keychain reality: consumers must fall
// through to the legacy miss path (file store / `key_not_active`).
//
// v0.2.102: the answer comes from a READ-ONLY session-bus question (is
// `org.freedesktop.secrets` owned or activatable?) — never a canary write, and
// never routed through the keychain worker, so a busy worker cannot answer it.
// Only a DEFINITE "no backend" is memoized for the process; "present" and
// "could not tell" are re-asked each time and both count as available — the
// conservative direction, because wrongly claiming "no backend" turns an
// honest 503 into a false `key_not_active`.

#[cfg(any(test, debug_assertions))]
static TEST_BACKEND_AVAILABILITY_OVERRIDE: std::sync::Mutex<Option<bool>> =
    std::sync::Mutex::new(None);

/// Test-only RAII guard forcing `keychain_backend_available()` to a fixed
/// value (mirrors `TestProbeGuard`). Lets degraded-state tests assert the
/// 503 envelopes on headless CI where the real backend is absent, and lets
/// the no-backend regression test simulate headless on a desktop.
#[cfg(any(test, debug_assertions))]
pub struct TestBackendAvailabilityGuard {
    prev: Option<bool>,
}

#[cfg(any(test, debug_assertions))]
impl TestBackendAvailabilityGuard {
    pub fn new(available: bool) -> Self {
        let mut slot = TEST_BACKEND_AVAILABILITY_OVERRIDE
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        let prev = *slot;
        *slot = Some(available);
        Self { prev }
    }
}

#[cfg(any(test, debug_assertions))]
impl Drop for TestBackendAvailabilityGuard {
    fn drop(&mut self) {
        let mut slot = TEST_BACKEND_AVAILABILITY_OVERRIDE
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        *slot = self.prev;
    }
}

/// Whether this host has a WORKING keychain backend at all. Read-only; only a
/// definite "no backend" is memoized (see the section comment above).
pub fn keychain_backend_available() -> bool {
    #[cfg(any(test, debug_assertions))]
    {
        if let Some(v) = *TEST_BACKEND_AVAILABILITY_OVERRIDE
            .lock()
            .unwrap_or_else(|p| p.into_inner())
        {
            return v;
        }
    }
    #[cfg(any(test, debug_assertions))]
    {
        let forced = *TEST_BACKEND_PRESENCE_OVERRIDE
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        if let Some(presence) = forced {
            // Policy exercised against a fixed probe answer, private memo.
            return backend_availability_decision(&std::sync::OnceLock::new(), || presence);
        }
    }
    static DEFINITELY_ABSENT: std::sync::OnceLock<()> = std::sync::OnceLock::new();
    if DEFINITELY_ABSENT.get().is_some() {
        return false;
    }
    backend_availability_decision(&DEFINITELY_ABSENT, backend_presence)
}

#[cfg(any(test, debug_assertions))]
static TEST_BACKEND_PRESENCE_OVERRIDE: std::sync::Mutex<Option<BackendPresence>> =
    std::sync::Mutex::new(None);

/// Test-only RAII guard fixing the read-only presence probe's answer (unlike
/// [`TestBackendAvailabilityGuard`], the memo POLICY still runs).
#[cfg(any(test, debug_assertions))]
pub struct TestBackendPresenceGuard {
    prev: Option<BackendPresence>,
}

#[cfg(any(test, debug_assertions))]
impl TestBackendPresenceGuard {
    pub fn new(presence: BackendPresence) -> Self {
        let mut slot = TEST_BACKEND_PRESENCE_OVERRIDE
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        let prev = *slot;
        *slot = Some(presence);
        Self { prev }
    }
}

#[cfg(any(test, debug_assertions))]
impl Drop for TestBackendPresenceGuard {
    fn drop(&mut self) {
        *TEST_BACKEND_PRESENCE_OVERRIDE
            .lock()
            .unwrap_or_else(|p| p.into_inner()) = self.prev;
    }
}

/// Outcome of the read-only backend-presence question.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BackendPresence {
    /// The Secret Service name is owned or activatable on the session bus.
    Present,
    /// Definitely no backend: no session bus, or the bus answered and the name
    /// is neither owned nor activatable.
    Absent,
    /// The question could not be answered (bus call failed / timed out).
    Unknown,
}

/// The memo policy, separated from the probe so it is unit-testable: only
/// `Absent` is recorded; `Present` and `Unknown` answer `true` unrecorded.
pub fn backend_availability_decision(
    memo: &std::sync::OnceLock<()>,
    probe: impl FnOnce() -> BackendPresence,
) -> bool {
    match probe() {
        BackendPresence::Absent => {
            let _ = memo.set(());
            false
        }
        BackendPresence::Present | BackendPresence::Unknown => true,
    }
}

/// Read-only probe: ask the session bus whether `org.freedesktop.secrets` is
/// owned (running) or activatable (starts on demand). Two plain bus-daemon
/// method calls with a 2s timeout each — the Secret Service itself is never
/// contacted, nothing is written, nothing can prompt.
#[cfg(target_os = "linux")]
fn backend_presence() -> BackendPresence {
    use dbus::blocking::Connection;
    const NAME: &str = "org.freedesktop.secrets";
    let conn = match Connection::new_session() {
        Ok(c) => c,
        // No session bus at all (headless CI / server): definitely no backend.
        Err(_) => return BackendPresence::Absent,
    };
    let bus = conn.with_proxy(
        "org.freedesktop.DBus",
        "/org/freedesktop/DBus",
        std::time::Duration::from_secs(2),
    );
    let owned: Result<(bool,), dbus::Error> =
        bus.method_call("org.freedesktop.DBus", "NameHasOwner", (NAME,));
    let owned = match owned {
        Ok((o,)) => o,
        Err(_) => return BackendPresence::Unknown,
    };
    if owned {
        return BackendPresence::Present;
    }
    let activatable: Result<(Vec<String>,), dbus::Error> =
        bus.method_call("org.freedesktop.DBus", "ListActivatableNames", ());
    match activatable {
        Ok((names,)) if names.iter().any(|n| n == NAME) => BackendPresence::Present,
        Ok(_) => BackendPresence::Absent,
        Err(_) => BackendPresence::Unknown,
    }
}

/// macOS / Windows always have their native keychain backend.
#[cfg(not(target_os = "linux"))]
fn backend_presence() -> BackendPresence {
    BackendPresence::Present
}

// ─── Write chokepoint (v0.2.80 A4) ────────────────────────────────────────
//
// Every production keychain write funnels through `set` on every OS. Before
// v0.2.80 the shape guard lived only at the app-crate READ boundaries; the
// actual writers (GUI `set_secret_v2`, hub `/migrate`, ~35 call-sites) reached
// `set` unguarded, so a blob pasted in the GUI or POSTed to `/migrate` was
// laundered into the keychain. Guarding per-call-site is the N-copies
// anti-pattern; instead the guard lives HERE, at the one function every writer
// must pass through, so it is structurally unbypassable.
//
//   * `set`                    — the default write: refuses a blob-shaped value.
//   * `set_allowing_multiline` — the opt-out for a caller that has vouched the
//                                value legitimately spans multiple lines (a
//                                manifest-declared multi-line secret). It still
//                                rejects control chars + an over-long github_pat
//                                (allow_multiline does NOT bypass those).
//   * `set_raw`                — PRIVATE. The bare keychain write, no shape
//                                guard. Only `set` / `set_allowing_multiline`
//                                may reach it, so no writer can skip the guard.
//
// The value NEVER appears in an error: the guard surfaces the reason slug +
// byte-length only.

/// Guarded keychain write — the default write path for a single-well-formed
/// secret. Rejects a blob-shaped value (embedded newline with no recognised
/// structure, a `KEY=value` continuation line, a control char, or an over-long
/// `github_pat`) BEFORE it can reach the OS keychain, returning a metadata-only
/// error (reason slug + byte-length, never the value).
///
/// A legit multi-line secret (PEM/cert/OpenSSH — matched by the predicate's
/// allowlist) passes. A caller that must store a *non-allowlisted* multi-line
/// value it has independently vouched for uses [`set_allowing_multiline`].
pub fn set(scope: SecretScope<'_>, module_id: &str, key: &str, value: &str) -> Result<(), String> {
    if let Err(reason) = secret_value_shape::is_single_line_secret(value, false, key) {
        // Metadata only: reason slug + byte-length. NEVER the value.
        return Err(format!(
            "keyring set refused: value shape {} ({} bytes)",
            reason,
            value.len()
        ));
    }
    // Writes are Interactive in practice (a user saved a secret). No Background
    // write site exists today; if one appears, add a `set_with_context` twin
    // rather than defaulting a background write to Interactive.
    set_raw(scope, module_id, key, value, CallContext::Interactive).map_err(|e| e.to_string())
}

/// Guarded keychain write for a caller-vouched MULTI-LINE value.
///
/// Same as [`set`] but passes `allow_multiline = true` to the shape predicate:
/// an unrecognised multi-line value (one that isn't a PEM/cert the allowlist
/// already accepts) is permitted because the CALLER has established, out of
/// band, that a multi-line value is legitimate here (e.g. a module manifest
/// whose `validation_regex` matched the pasted value). The control-char and
/// over-long-`github_pat` gates are NOT bypassed by `allow_multiline` — a
/// control char or a 200+char single-line github_pat is still refused. Use this
/// ONLY where a multi-line value is provably legitimate; the default
/// [`set`] is the safe choice everywhere else.
pub fn set_allowing_multiline(
    scope: SecretScope<'_>,
    module_id: &str,
    key: &str,
    value: &str,
) -> Result<(), String> {
    if let Err(reason) = secret_value_shape::is_single_line_secret(value, true, key) {
        // Metadata only: reason slug + byte-length. NEVER the value.
        return Err(format!(
            "keyring set refused: value shape {} ({} bytes)",
            reason,
            value.len()
        ));
    }
    set_raw(scope, module_id, key, value, CallContext::Interactive).map_err(|e| e.to_string())
}

/// The bare keychain write — PRIVATE, no shape guard. Reached ONLY through the
/// guarded [`set`] / [`set_allowing_multiline`] wrappers, so every writer pays
/// the guard. The `mock_set` early-return is here (not in the wrappers) so it
/// fires for BOTH guarded paths and so a guard-failure `Err` from the wrappers
/// short-circuits before any mock/keychain interaction.
///
/// v0.2.82 (WP-4a): honours `ctx`. A `Background` write against a LOCKED store
/// short-circuits to `KeychainError::Locked` BEFORE any Entry construction.
/// (Writes are almost always `Interactive` in practice — a user saved a
/// secret — but the parameter is threaded uniformly so the whole surface obeys
/// the same lock policy.)
fn set_raw(
    scope: SecretScope<'_>,
    module_id: &str,
    key: &str,
    value: &str,
    ctx: CallContext,
) -> Result<(), KeychainError> {
    // Lock gate FIRST — a locked Background write short-circuits before any
    // keychain-access stage (mock or real).
    if let Some(locked) = background_lock_gate(ctx) {
        return Err(locked);
    }
    // 2026-09-17: refuse a test write to the real user's PAT slot. BEFORE the
    // mock branch so an un-namespaced test panics instead of reaching either
    // backing store.
    #[cfg(any(test, debug_assertions))]
    for_tests::assert_not_production_pat_slot(scope, module_id, key, "write");
    #[cfg(any(test, debug_assertions))]
    note_entry_construction();
    #[cfg(any(test, debug_assertions))]
    if let Some(result) = for_tests::mock_set(scope, module_id, key, value) {
        result.map_err(KeychainError::Other)?;
        // v0.2.84 (D8.2): a successful write bumps the generation so any live
        // session memo entry for this (or any) key is invalidated — write-
        // through honesty on the mock path too.
        bump_secret_generation();
        return Ok(());
    }
    // v0.2.76 (A4): own the (service, key, value) so the job closure is
    // 'static + Send, then run it on the bounded-timeout worker. The timeout
    // wraps OUTSIDE pacing/backoff — the closure IS the full retry_with_backoff
    // call (v0.2.72 P9 semantics unchanged inside). v0.2.82 (WP-4a): the
    // cross-process flock wraps OUTSIDE retry_with_backoff so the lock is held
    // across every attempt but INSIDE the timeout worker so a wedged flock is
    // still bounded.
    let service = scope.service_name(module_id);
    let key = key.to_string();
    let value = value.to_string();
    run_keychain_with_timeout_ctx(ctx, move || {
        with_cross_process_pace(|| {
            // v0.2.72 (P9): build the entry INSIDE the closure so construction
            // shares the same paced_call + backoff as the op. v0.3.0 (WP-K): on
            // Linux `KeychainEntry` routes through the persistent Secret-Service
            // connection (no per-op connect); elsewhere it wraps `keyring::Entry`.
            retry_with_backoff(|| KeychainEntry::new(&service, &key)?.set_password(&value))
                .map_err(|err| format!("keyring set: {}", err))
        })
    })
    .map_err(|to| KeychainError::Other(format!("keyring set: {}", to)))?
    .map_err(KeychainError::Other)?;
    // v0.2.84 (D8.2): successful real write — invalidate outstanding memo
    // entries (write-through honesty). Reached only after both `?` above pass.
    bump_secret_generation();
    Ok(())
}

/// Lock-state gate for a `Background` call. Returns `Some(KeychainError::Locked)`
/// when the context is `Background` AND the lock probe reports LOCKED — so the
/// caller short-circuits WITHOUT constructing a `keyring::Entry` and WITHOUT
/// prompting. `Interactive` calls, and `Background` calls where the probe is
/// UNKNOWN (`None`) or reports unlocked, return `None` → proceed as before.
///
/// A `None` probe result (no Secret-Service backend, D-Bus unreachable,
/// non-Linux) means we cannot be stricter without breaking non-SecretService
/// setups, so we proceed and let the ordinary error path handle any failure.
fn background_lock_gate(ctx: CallContext) -> Option<KeychainError> {
    if ctx != CallContext::Background {
        return None;
    }
    match probe_default_collection_locked() {
        Some(true) => Some(KeychainError::Locked),
        // Unlocked → proceed. UNKNOWN → proceed (can't be stricter); a debug
        // line aids diagnosis without spamming production logs.
        Some(false) => None,
        None => {
            // v0.2.91: was `#[cfg(debug_assertions)] eprintln!`. Now a
            // DEBUG-level event, so the same diagnostic is reachable in a
            // RELEASE build by setting VCO_LOG_LEVEL=debug — which is the
            // build a user actually runs when they need it. Build-profile
            // gating meant the line existed only where nobody was looking.
            tracing::debug!(
                "[vct-secrets] lock-state probe indeterminate; proceeding with \
                 background keychain read"
            );
            None
        }
    }
}

/// Read a secret, choosing the [`CallContext`]. A `Background` read against a
/// LOCKED store returns `Err(KeychainError::Locked)` WITHOUT constructing an
/// `Entry` or prompting; `Interactive` reads proceed unconditionally.
///
/// Returns `Ok(None)` for a genuine key-not-present miss (distinct from
/// `Err(Locked)` / `Err(Other)`).
pub fn get_with_context(
    scope: SecretScope<'_>,
    module_id: &str,
    key: &str,
    ctx: CallContext,
) -> Result<Option<String>, KeychainError> {
    // Lock gate FIRST — a Background read against a locked store must not even
    // reach the keychain-access stage (mock or real). This ordering is what
    // T18's construction-counting seam pins: a locked Background call leaves
    // the count at 0. The gate stays BEFORE the session memo (v0.2.84 D8.4):
    // a locked store is an honest terminal state, never overridden by a cached
    // value, so the resilience posture is byte-identical.
    if let Some(locked) = background_lock_gate(ctx) {
        return Err(locked);
    }
    // v0.2.84 (D8.2): per-request read-through memo. A HIT returns the cached
    // outcome WITHOUT constructing an Entry or hitting the daemon — so a memo
    // hit does NOT increment the entry-construction count (correct: no keychain
    // access happened). Consulted AFTER the lock gate (posture unchanged) and
    // only when a `SecretReadSession` is active on this thread; outside a
    // session `session_memo_lookup` is always `None` → pre-v0.2.84 behaviour.
    // 2026-09-17: a READ of the production PAT slot is not destructive, but it
    // hands a test the real user's token — which then reaches assertion
    // messages and CI logs. Same tripwire, same reasoning.
    #[cfg(any(test, debug_assertions))]
    for_tests::assert_not_production_pat_slot(scope, module_id, key, "read");
    let service = scope.service_name(module_id);
    if let Some(cached) = session_memo_lookup(&service, key) {
        return Ok(cached);
    }
    // v0.2.102 (R1, owner 2026-10-07): short cross-request value cache.
    // Background reads only — the hub `/env`, `?key=` and spawn resolution
    // paths, every one of which has ALREADY passed its permission gate
    // (active/paused flag) before reaching this read; the gate is upstream of
    // `get_with_context` and runs on EVERY call, so a paused key is never
    // served from here. Consulted AFTER the lock gate and the request memo and
    // BEFORE the store switch below (mock or OS keychain), so the hermetic
    // mock tests prove this exact code. A hit reads no store at all (pinned by
    // `value_cache_second_read_within_ttl_skips_the_store`).
    let value_cache_eligible = ctx == CallContext::Background;
    if value_cache_eligible {
        if let Some(v) = value_cache_lookup(&service, key) {
            return Ok(Some(v));
        }
    }
    // v0.2.84 (review F2 — TOCTOU close): SNAPSHOT the generation NOW, BEFORE the
    // underlying keychain read starts, and tag the memo entry with this value.
    // A concurrent `set`/`delete` that bumps the generation DURING the read then
    // leaves `read_gen < current_secret_generation()`, so the entry is stale on
    // the next `session_memo_lookup` and the following read re-hits the keychain
    // — the memo can never serve a value the read observed *before* a racing
    // write. (Tagging at store time would capture the post-bump generation and
    // mis-classify the stale value as current.)
    let read_gen = current_secret_generation();
    // Test/debug seam: past the lock gate + memo miss we have committed to a
    // keychain access (mock OR real Entry construction). Placed BEFORE the mock
    // check so it fires on both the mock-proceed and real-proceed paths; T18
    // asserts it stays 0 for a locked Background call and increments once for a
    // proceeding call.
    #[cfg(any(test, debug_assertions))]
    note_entry_construction();
    // THE store switch (W6-P): the test mock when it is active on this thread,
    // else the OS keychain. Both arms produce `outcome`; the mid-read hook, the
    // session memo store and the value-cache store below run once, for either
    // arm — so the mock tests exercise exactly the production post-read path.
    #[cfg(any(test, debug_assertions))]
    let mock_result = for_tests::mock_get(scope, module_id, key);
    #[cfg(not(any(test, debug_assertions)))]
    let mock_result: Option<Result<Option<String>, String>> = None;
    let outcome = match mock_result {
        // v0.2.102: a mock error carrying an unavailability detail is
        // classified exactly like the real worker path's (session flag set).
        Some(result) => result.map_err(|e| {
            if is_keychain_unavailable_detail(&e) {
                session_note_unavailable();
            }
            KeychainError::Other(e)
        })?,
        None => read_keychain_value(ctx, &service, key, read_gen)?,
    };
    // v0.2.84 (review F2): fire the mid-read hook AFTER the value has been
    // read but BEFORE the memo store — the exact TOCTOU window. A test
    // installs a hook that performs a concurrent `set`/`delete` (bumping the
    // generation) to prove the entry, tagged with the PRE-read generation, is
    // invalidated even though `outcome` already captured the pre-write value.
    // No-op in prod / when unarmed.
    #[cfg(any(test, debug_assertions))]
    for_tests::fire_mid_read_hook();
    // Memoize the SUCCESSFUL outcome only (errors already propagated via `?`, so
    // they are never cached — a transient failure stays retryable and keeps
    // flipping the hub's honest degraded flag on every occurrence). Tagged with
    // the PRE-read generation snapshot (F2) so a write that raced this read
    // invalidates the entry rather than being masked by it.
    session_memo_store(&service, key, &outcome, read_gen);
    if value_cache_eligible {
        if let Some(v) = outcome.as_ref() {
            value_cache_store(&service, key, v.clone(), read_gen);
        }
    }
    Ok(outcome)
}

/// The OS-keychain arm of `get_with_context`'s store switch: one bounded,
/// paced, retried `get_password`. `Ok(None)` is a genuine key-not-present miss.
///
/// v0.2.102 (W6-AB, owner rule "never terminate something that is working,
/// just slowly"): the caller waits at most `KEYCHAIN_OP_TIMEOUT` for the
/// result, but the read itself keeps running on the worker. A Background read
/// that completes AFTER its caller gave up stores its value in the value cache
/// from the worker thread — tagged with the caller's PRE-read generation
/// (`read_gen`, the F2 rule), so a write that raced it still invalidates it —
/// and the client's one retry is answered from there instead of queueing a
/// second slow read. Before, the late value was dropped with the result
/// channel. Interactive reads are never value-cached (unchanged).
fn read_keychain_value(
    ctx: CallContext,
    service: &str,
    key: &str,
    read_gen: u64,
) -> Result<Option<String>, KeychainError> {
    let keep_completed = ctx == CallContext::Background;
    // v0.2.76 (A4): own (service, key) → 'static + Send job → bounded-timeout
    // worker. keyring::Error is not Send-safe to carry across the channel
    // uniformly, so classify NoEntry INSIDE the job and return a plain
    // Result<Option<String>, String>. The closure gets its OWN shadowed owned
    // copies of `service` / `key` (spelling `Entry::new(&service, &key)`
    // preserved verbatim for the P9 structural guard).
    let outcome = {
        let service = service.to_string();
        let key = key.to_string();
        run_keychain_with_timeout_ctx(ctx, move || {
            let read: Result<Option<String>, String> = with_cross_process_pace(|| {
                // Test seam (W6-AB): a slow stand-in for the keychain call, so
                // the late-completion path below is provable without an OS
                // keychain. Inert unless a test installed one.
                #[cfg(any(test, debug_assertions))]
                if let Some(body) = for_tests::get_body_override() {
                    return body(&service, &key);
                }
                // v0.2.72 (P9): build the entry INSIDE the closure. v0.3.0
                // (WP-K): `KeychainEntry` = persistent connection on Linux.
                match retry_with_backoff(|| KeychainEntry::new(&service, &key)?.get_password()) {
                    Ok(v) => Ok(Some(v)),
                    Err(keyring::Error::NoEntry) => Ok(None),
                    Err(err) => Err(format!("keyring get: {}", err)),
                }
            });
            // W6-AB: keep a completed value even when the caller already gave
            // up (see the doc comment). The caller's own store after a timely
            // answer is then a same-value overwrite.
            if keep_completed {
                if let Ok(Some(v)) = &read {
                    value_cache_store(&service, &key, v.clone(), read_gen);
                }
            }
            read
        })
        .map_err(|to| {
            // v0.2.102: tell the active request session the keychain was
            // UNAVAILABLE (busy / timed out / stuck) — the hub answers
            // `keychain_unavailable` for it, never a miss.
            session_note_unavailable();
            KeychainError::Other(format!("keyring get: {}", to))
        })?
        .map_err(KeychainError::Other)?
    };
    Ok(outcome)
}

/// Presence check with an explicit [`CallContext`]. `Background` against a
/// locked store → `Err(KeychainError::Locked)` (NOT `Ok(false)` — a locked
/// store cannot honestly claim a key is absent).
pub fn is_set_with_context(
    scope: SecretScope<'_>,
    module_id: &str,
    key: &str,
    ctx: CallContext,
) -> Result<bool, KeychainError> {
    Ok(get_with_context(scope, module_id, key, ctx)?.is_some())
}

/// Delete with an explicit [`CallContext`]. `Background` against a locked store
/// → `Err(KeychainError::Locked)` (deletes are essentially always Interactive,
/// but the surface is uniform).
pub fn delete_with_context(
    scope: SecretScope<'_>,
    module_id: &str,
    key: &str,
    ctx: CallContext,
) -> Result<(), KeychainError> {
    // Lock gate FIRST — a locked Background delete short-circuits before any
    // keychain-access stage (mock or real).
    if let Some(locked) = background_lock_gate(ctx) {
        return Err(locked);
    }
    // 2026-09-17: this is the operation that destroyed the maintainer's PAT.
    // Refuse it from any un-namespaced test. See `for_tests`.
    #[cfg(any(test, debug_assertions))]
    for_tests::assert_not_production_pat_slot(scope, module_id, key, "delete");
    #[cfg(any(test, debug_assertions))]
    note_entry_construction();
    #[cfg(any(test, debug_assertions))]
    if for_tests::mock_delete(scope, module_id, key) {
        // v0.2.84 (D8.2): a successful delete bumps the generation so any live
        // session memo entry is invalidated (write-through honesty, mock path).
        bump_secret_generation();
        return Ok(());
    }
    // v0.2.76 (A4): own (service, key) → 'static + Send job → bounded-timeout
    // worker. NoEntry (already gone) is treated as success INSIDE the job.
    let service = scope.service_name(module_id);
    let key = key.to_string();
    run_keychain_with_timeout_ctx(ctx, move || {
        with_cross_process_pace(|| {
            // v0.2.72 (P9): build the entry INSIDE the closure. v0.3.0 (WP-K):
            // `KeychainEntry` = persistent connection on Linux.
            match retry_with_backoff(|| KeychainEntry::new(&service, &key)?.delete_credential()) {
                Ok(()) => Ok(()),
                Err(keyring::Error::NoEntry) => Ok(()), // already gone — treat as success
                Err(err) => Err(format!("keyring delete: {}", err)),
            }
        })
    })
    .map_err(|to| KeychainError::Other(format!("keyring delete: {}", to)))?
    .map_err(KeychainError::Other)?;
    // v0.2.84 (D8.2): successful real delete — invalidate outstanding memo
    // entries (write-through honesty). Reached only after both `?` above pass.
    bump_secret_generation();
    Ok(())
}

/// Read a secret (Interactive context — the back-compat default). Existing
/// call-sites keep working unchanged; Background call-sites are migrated to
/// [`get_with_context`] explicitly (see the WP-4a call-site classification).
pub fn get(scope: SecretScope<'_>, module_id: &str, key: &str) -> Result<Option<String>, String> {
    get_with_context(scope, module_id, key, CallContext::Interactive).map_err(|e| e.to_string())
}

/// Presence check (Interactive context — back-compat default).
pub fn is_set(scope: SecretScope<'_>, module_id: &str, key: &str) -> Result<bool, String> {
    is_set_with_context(scope, module_id, key, CallContext::Interactive).map_err(|e| e.to_string())
}

/// Delete (Interactive context — back-compat default).
pub fn delete(scope: SecretScope<'_>, module_id: &str, key: &str) -> Result<(), String> {
    delete_with_context(scope, module_id, key, CallContext::Interactive).map_err(|e| e.to_string())
}

/// Return a masked preview of a non-sensitive value (never for sensitive
/// secrets — those must return only presence booleans).
pub fn mask_preview(value: &str) -> String {
    let trimmed = value.chars().collect::<Vec<_>>();
    if trimmed.len() <= 8 {
        return "•".repeat(trimmed.len().max(4));
    }
    let head: String = trimmed[..4].iter().collect();
    let tail: String = trimmed[trimmed.len().saturating_sub(3)..].iter().collect();
    format!("{}•••{}", head, tail)
}

// ─── Test serialisation ──────────────────────────────────────────────────
//
// 0.1.7 H1 fork-readiness sweep (2026-05-08): multiple test modules
// (`commands::installer::github_pat_keychain_tests`,
// `commands::dashboard::tests`, `hub::modules_api::tests`) all write
// to overlapping OS-keychain slots — most prominently
// `vct._user_shared_.shared.user/github_pat` (post-2026-05-10 unification;
// pre-fix this was `installer/github_pat`), which is the canonical slot
// every github_pat consumer reads from. Running those modules' tests
// in parallel makes the keychain reads non-deterministic: test A writes
// canary X, test B writes canary Y, test A asserts and reads back B's
// canary.
//
// Each module previously used its OWN private `static SERIALIZE` mutex,
// which only solved within-module races. To close the cross-module gap
// we expose a single process-wide mutex here. Tests that touch any
// keychain slot the launcher's runtime code reads — most pressingly
// the github_pat slot — should call `tests::keychain_serialize_lock()`
// (or use the convenience `with_keychain_lock` wrapper) before any
// `secrets::set/get/delete`.
//
// Why a TEST-ONLY mutex instead of locking inside `secrets::set/get`:
// the runtime keychain ops are inherently atomic (one D-Bus / Keychain
// API call each), and adding a runtime mutex would needlessly serialise
// independent secret reads in production. The race is purely a
// test-isolation problem.
//
// v0.2.14 (2026-05-17): cross-process file-lock layer added on top of
// the in-process mutex. Reproducer: running `cargo test --lib` three
// times in parallel (e.g. from three terminals during release validation,
// or from a developer's worktree-per-agent workflow) spawns three
// separate test binaries. Each binary has its own copy of
// KEYCHAIN_SERIALIZE — so the in-process mutex serialises within one
// binary but does nothing across binaries. The OS keychain itself is
// shared per-OS-user (libsecret on Linux, Keychain on macOS, Credential
// Manager on Windows), so the three binaries trample each other's
// canaries on the `vct._user_shared_.shared.user/github_pat` slot.
//
// The fix layers an `flock(LOCK_EX)` on `/tmp/vct-keychain-test.lock`
// (Unix) / `%TEMP%\vct-keychain-test.lock` (Windows) on top of the
// in-process mutex. Two binaries running concurrently now serialise at
// the kernel level: only the holder of the file lock can run keychain
// tests; the others block on `flock` until released.
//
// Failure handling: if `flock` itself fails (extremely rare — would
// require `/tmp` to be unwritable), we degrade to in-process-only
// serialisation and log a one-line warning to stderr. Tests still run;
// they just MAY flake under cross-process parallelism on that broken
// host. We chose this over a hard panic so a misconfigured developer
// laptop doesn't break every test in the binary.

// v0.2.21 Step 3d: gated on `cfg(test)` OR `cfg(feature = "test-support")`
// so launcher's test crate (a separate compilation unit) can still
// access this module via the `test-support` feature flag declared in
// its dev-dependencies. Production builds (no features, not test
// profile) still exclude this entirely.
#[cfg(any(test, debug_assertions))]
pub mod test_serialize {
    use std::sync::{Mutex, MutexGuard};

    static KEYCHAIN_SERIALIZE: Mutex<()> = Mutex::new(());

    /// Combined guard holding the in-process mutex and the test-only
    /// cross-process file lock, plus two redirects: the hermetic keychain
    /// namespace and (v0.2.102 W6-KC) the test pace file.
    ///
    /// It NEVER touches the production `<vct_root>/keyring.pace`. v0.2.83
    /// (T-1) held that production flock for the whole test, to serialize
    /// against a running launcher writing the same `github_pat` slot; the
    /// hermetic namespace removed the shared slot (2026-09-17), and holding
    /// the production flock for a whole test stalled the user's live hub
    /// (its keychain ops waited up to 30s for the flock but answered callers
    /// after 10s). Now the test's keychain ops pace on
    /// `<temp_dir>/vct-keychain-test.pace`, one op at a time, so concurrent
    /// test binaries still space their daemon calls against each other and a
    /// running launcher or hub never waits on a test.
    ///
    /// Drop order in Rust is field-declaration order — `_namespace` drops first
    /// (2026-09-17: restores the production service prefix while this thread
    /// still holds every baton), then `_pace_baton` (the pace-file redirect,
    /// cleared while the in-process mutex is still held so the next holder
    /// installs it on a clean slot), then `_proc_lock` (releases the in-process
    /// mutex), then `_file_lock` (the test lockfile) LAST.
    pub struct KeychainGuard {
        /// 2026-09-17: FIRST field on purpose — Rust drops in declaration
        /// order, so the hermetic `vct-test-<pid>` namespace is restored
        /// BEFORE any baton is handed on. Every holder of this guard therefore
        /// runs against a test namespace instead of the real user's keychain
        /// slots; see `for_tests`'s "Hermetic keychain namespace" section.
        _namespace: super::for_tests::KeychainNamespaceGuard,
        /// v0.2.102 W6-KC: this process's keychain ops pace on the test pace
        /// file while held (unix only — the `cross_process_pace` module is
        /// `cfg(unix)`; elsewhere there is no cross-process pacing at all).
        #[cfg(unix)]
        _pace_baton: super::cross_process_pace::TestBatonPaceGuard,
        _proc_lock: MutexGuard<'static, ()>,
        _file_lock: Option<file_lock::FileLock>,
    }

    /// Acquire the process-wide keychain-test mutex. Recovers from
    /// poisoning (a prior test panic mid-keychain-write leaves the
    /// mutex poisoned but the keychain itself is consistent — this
    /// matches the pattern used by `paths.rs::tests::SERIALIZE`).
    ///
    /// Hold for the duration of any test that mutates a keychain slot
    /// the launcher's runtime code reads (currently the most contended
    /// is `vct._user_shared_.shared.user/github_pat`, post-2026-05-10
    /// module_id unification — pre-fix this was the `installer/` slot).
    /// Release happens automatically on drop.
    ///
    /// 2026-09-17: the guard ALSO installs the hermetic `vct-test-<pid>`
    /// service namespace for the calling thread, so a test holding it can no
    /// longer address the real user's keychain slots at all — the serialisation
    /// above stops tests clobbering EACH OTHER, the namespace stops them
    /// clobbering the USER. Take this guard on any test that touches the
    /// keychain; nothing else is needed, and
    /// `for_tests::assert_not_production_pat_slot` panics on a test that
    /// forgets.
    ///
    /// Returns a [`KeychainGuard`] (not a raw `MutexGuard`) since
    /// v0.2.14 (2026-05-17) — the guard also holds a cross-process
    /// file lock so concurrent `cargo test` invocations from different
    /// terminals don't race on the OS-shared keychain slot.
    ///
    /// The return type is opaque (`KeychainGuard` only exposes Drop),
    /// so callers that previously held a `MutexGuard<'static, ()>`
    /// continue to work as long as they only relied on the Drop
    /// behaviour. The struct deliberately does NOT impl `Deref<Target=()>`
    /// because the value `()` is uninteresting; if a caller needs to
    /// pattern-match on the guard type, the field is also called `_lock`
    /// in the test modules' EnvGuard structs which take this by value.
    pub fn keychain_serialize_lock() -> KeychainGuard {
        // Acquire the cross-process test lockfile first. If we acquired
        // the in-process mutex first and then blocked on flock(), we'd
        // hold the in-process mutex across the blocking-syscall wait,
        // pinning every other sibling-test thread in the same binary
        // for no reason. flock-first inverts that: only the thread
        // that's about to run gets the in-process mutex.
        let file_lock = file_lock::acquire();
        let proc_lock = KEYCHAIN_SERIALIZE.lock().unwrap_or_else(|p| p.into_inner());
        // Both redirects are installed only now, while this thread holds the
        // in-process mutex (so they cover only the window in which it holds
        // the baton, and a waiting thread can never clear the holder's), and
        // are dropped before it is released (field order above).
        #[cfg(unix)]
        let pace_baton = super::cross_process_pace::TestBatonPaceGuard::install();
        let namespace = super::for_tests::KeychainNamespaceGuard::install();
        KeychainGuard {
            _namespace: namespace,
            #[cfg(unix)]
            _pace_baton: pace_baton,
            _proc_lock: proc_lock,
            _file_lock: file_lock,
        }
    }

    // ── Cross-process file lock (v0.2.14, 2026-05-17) ──────────────────
    //
    // Minimal flock-on-/tmp implementation. Why not pull in `fs2` or
    // `file-lock` from crates.io: both are single-purpose ~200-line
    // crates that wrap `flock(2)`/`LockFileEx`, and our launcher already
    // has `libc` as a Unix dep. The 40-line direct-libc wrapper here
    // costs less than an added crate and stays test-only.
    pub(super) mod file_lock {
        /// RAII guard for an exclusive cross-process lock on a well-known
        /// path. Dropping the guard releases the lock.
        pub struct FileLock {
            #[cfg(unix)]
            _file: std::fs::File,
            #[cfg(unix)]
            fd: std::os::unix::io::RawFd,
            #[cfg(windows)]
            _file: std::fs::File,
        }

        #[cfg(unix)]
        impl Drop for FileLock {
            fn drop(&mut self) {
                // LOCK_UN explicitly releases; the kernel also releases
                // on fd close, but explicit unlock makes the release
                // happen before the file handle's drop reordering.
                unsafe {
                    libc::flock(self.fd, libc::LOCK_UN);
                }
            }
        }

        /// Acquire the cross-process lock. Returns None on platforms
        /// or hosts where flock fails — tests then fall back to
        /// in-process-only serialisation with a logged warning.
        #[cfg(unix)]
        pub fn acquire() -> Option<FileLock> {
            use std::os::unix::io::AsRawFd;
            use std::path::PathBuf;

            let lock_path: PathBuf = std::env::temp_dir().join("vct-keychain-test.lock");
            // OpenOptions::create(true).write(true) lets every test
            // binary on this host share the same lockfile regardless
            // of who created it first. World-writable mode would be
            // a security concern on multi-user hosts, but `/tmp` is
            // already sticky+world-writable; we don't relax that.
            let file = match std::fs::OpenOptions::new()
                .create(true)
                .write(true)
                .truncate(false)
                .open(&lock_path)
            {
                Ok(f) => f,
                Err(e) => {
                    eprintln!(
                        "[vct-tests] WARN: cannot open keychain lockfile {:?}: {} \
                         (falling back to in-process-only serialisation; \
                         cross-process tests may flake)",
                        lock_path, e,
                    );
                    return None;
                }
            };
            let fd = file.as_raw_fd();
            // LOCK_EX = exclusive lock; blocks until acquired. Cargo
            // tests have no inherent wall-clock budget per test, so
            // blocking is acceptable — the alternative (LOCK_NB +
            // busy-poll) would just burn CPU.
            let rc = unsafe { libc::flock(fd, libc::LOCK_EX) };
            if rc != 0 {
                let err = std::io::Error::last_os_error();
                eprintln!(
                    "[vct-tests] WARN: flock(LOCK_EX) failed on {:?}: {} \
                     (falling back to in-process-only serialisation; \
                     cross-process tests may flake)",
                    lock_path, err,
                );
                return None;
            }
            Some(FileLock { _file: file, fd })
        }

        #[cfg(windows)]
        impl Drop for FileLock {
            fn drop(&mut self) {
                // Closing the file handle releases the Windows lock.
                // Explicit no-op here; relying on `_file`'s Drop.
            }
        }

        /// Windows variant — uses `LockFileEx`. NOTE: keychain tests
        /// are primarily run on Linux CI; on Windows the launcher
        /// uses Credential Manager which has different concurrency
        /// semantics. We still implement cross-process locking on
        /// Windows for parity, since developers running `cargo test`
        /// on Windows from multiple terminals would hit the same
        /// class of race.
        #[cfg(windows)]
        pub fn acquire() -> Option<FileLock> {
            use std::os::windows::io::AsRawHandle;
            use std::path::PathBuf;

            let lock_path: PathBuf = std::env::temp_dir().join("vct-keychain-test.lock");
            let file = match std::fs::OpenOptions::new()
                .create(true)
                .write(true)
                .truncate(false)
                .open(&lock_path)
            {
                Ok(f) => f,
                Err(e) => {
                    eprintln!(
                        "[vct-tests] WARN: cannot open keychain lockfile {:?}: {} \
                         (falling back to in-process-only serialisation)",
                        lock_path, e,
                    );
                    return None;
                }
            };
            let handle = file.as_raw_handle();
            // LockFileEx LOCKFILE_EXCLUSIVE_LOCK = 0x2.
            // Locking range: 0 to u32::MAX bytes (covers entire file).
            #[repr(C)]
            #[derive(Default)]
            struct Overlapped {
                internal: usize,
                internal_high: usize,
                offset: u32,
                offset_high: u32,
                event: *mut std::ffi::c_void,
            }
            extern "system" {
                fn LockFileEx(
                    h: *mut std::ffi::c_void,
                    flags: u32,
                    reserved: u32,
                    n_bytes_low: u32,
                    n_bytes_high: u32,
                    overlapped: *mut Overlapped,
                ) -> i32;
            }
            const LOCKFILE_EXCLUSIVE_LOCK: u32 = 0x2;
            let mut ov = Overlapped {
                event: std::ptr::null_mut(),
                ..Default::default()
            };
            let ok = unsafe {
                LockFileEx(
                    handle as *mut _,
                    LOCKFILE_EXCLUSIVE_LOCK,
                    0,
                    u32::MAX,
                    0,
                    &mut ov,
                )
            };
            if ok == 0 {
                let err = std::io::Error::last_os_error();
                eprintln!(
                    "[vct-tests] WARN: LockFileEx failed on {:?}: {} \
                     (falling back to in-process-only serialisation)",
                    lock_path, err,
                );
                return None;
            }
            Some(FileLock { _file: file })
        }
    }
}

// ─── Test mock keychain seam ──────────────────────────────────────────────
//
// v0.2.42 W5-TEST3a: a thread-local in-memory HashMap that shadows the OS
// keychain for tests. The production code path is completely unchanged —
// the `#[cfg(any(test, debug_assertions))]` guards in `get`/`set`/`delete`
// above are the only intrusion into the production functions, and they only
// divert when the thread-local mock is active (i.e., after `enable_mock()`).
//
// Gated on `cfg(any(test, debug_assertions))` (matching `test_serialize`'s
// gate) so that when `vct-launcher-core` is compiled as a debug-mode
// dependency of the main launcher test binary, the module is visible and
// the mock intercept in get/set/delete is active. Pure production release
// builds (no debug_assertions) exclude this entirely.
//
// Map key: `(service_name(module_id), key)` — identical to what the OS
// keychain uses as its (service, username) pair — so the mock faithfully
// mirrors the keychain namespace without needing to store SecretScope
// (which carries a lifetime and can't live in a static).
//
// Usage:
//   secrets::for_tests::enable_mock();
//   secrets::for_tests::clear_mock();
//   // ... call secrets::get / set / delete — all go through the map ...
//   secrets::for_tests::disable_mock();
//
// RAII pattern (preferred):
//   let _g = secrets::for_tests::MockGuard::new();

#[cfg(any(test, debug_assertions))]
pub mod for_tests {
    use super::SecretScope;
    use std::cell::RefCell;
    use std::collections::{HashMap, HashSet};
    use std::sync::atomic::{AtomicBool, Ordering};

    /// A stand-in for the OS-keychain `get_password` call inside
    /// `read_keychain_value` (v0.2.102, W6-AB). Process-global (the call runs
    /// on the keychain WORKER thread, so a thread-local could not reach it).
    pub type GetBody = fn(&str, &str) -> Result<Option<String>, String>;

    static GET_BODY_OVERRIDE: std::sync::Mutex<Option<GetBody>> = std::sync::Mutex::new(None);

    pub(super) fn get_body_override() -> Option<GetBody> {
        *GET_BODY_OVERRIDE.lock().unwrap_or_else(|p| p.into_inner())
    }

    /// RAII guard installing a [`GetBody`] stand-in; restores the previous
    /// one on drop.
    pub struct TestGetBodyGuard {
        prev: Option<GetBody>,
    }

    impl TestGetBodyGuard {
        pub fn new(body: GetBody) -> Self {
            let mut slot = GET_BODY_OVERRIDE.lock().unwrap_or_else(|p| p.into_inner());
            let prev = slot.replace(body);
            Self { prev }
        }
    }

    impl Drop for TestGetBodyGuard {
        fn drop(&mut self) {
            *GET_BODY_OVERRIDE.lock().unwrap_or_else(|p| p.into_inner()) = self.prev;
        }
    }

    /// True when an error string positively identifies a keychain-op
    /// timeout / worker unavailability — the deterministic `Display`
    /// strings of [`super::KeychainTimeout`], embedded verbatim in the
    /// error details by `set_raw` / `get_with_context` /
    /// `delete_with_context`. No other error source produces these
    /// substrings, so matching them is positive identification.
    ///
    /// ONE home (v0.2.97 flaky-keychain-test sweep, 2026-09-25) for the
    /// predicate every keychain-touching test module uses to separate
    /// "Secret Service too slow under load → SKIP the test" from "real
    /// failure → panic with the error" — instead of `.ok().flatten()`
    /// swallowing the error and the assert blaming the product.
    /// Consumers: `commands::installer::github_pat_keychain_tests`,
    /// `commands::secrets_cmd` / `commands::dashboard` real-keychain
    /// tests, `vct-hub::modules_api` resolver tests.
    pub fn is_keychain_unavailable_err(e: &str) -> bool {
        // v0.2.102: delegates to the production predicate (one home).
        super::is_keychain_unavailable_detail(e)
    }

    // ─── Hermetic keychain namespace (2026-09-17) ────────────────────────
    //
    // WHY THIS EXISTS. `commands::installer`'s github_pat tests addressed the
    // REAL slot `vct._user_shared_.shared.user/github_pat` — the slot a user's
    // GitHub PAT occupies — and called `delete` on it at test entry AND exit.
    // The surrounding fixture redirects `HOME`, but the Linux Secret Service is
    // a per-session D-Bus daemon, NOT a `$HOME`-scoped file: redirecting HOME
    // isolates nothing. So `cargo test` on any machine with a populated
    // keychain DESTROYED the developer's stored PAT. The same fixed slot was
    // also shared by several tests, so they raced each other.
    //
    // THE FIX IS ISOLATION, NOT LESS COVERAGE. These tests genuinely need the
    // real keychain path, so nothing here mocks or skips: while a test holds
    // `test_serialize::keychain_serialize_lock()`, `SecretScope::service_name`
    // resolves its prefix to `vct-test-<pid>` instead of `vct`. The test still
    // passes the production `(Shared{_user_shared_}, "user", "github_pat")`
    // tuple through the production API to a real OS keychain — only the
    // OS-level service namespace moves. `vct-test-<pid>` can never collide with
    // a production `vct.` service (the separator after `vct` differs), and it is
    // per-PROCESS, so two test binaries running concurrently under
    // `cargo test --workspace` no longer share one slot.
    //
    // It rides on the keychain baton rather than on a second thing each test
    // must remember: one home, no opt-in, impossible to forget.

    thread_local! {
        /// The namespace in force on this thread. `None` outside tests.
        static KEYCHAIN_NAMESPACE: RefCell<Option<String>> = const { RefCell::new(None) };
    }

    /// Flipped the first time ANY namespace is installed in this process, which
    /// only a test can do. Arms [`assert_not_production_pat_slot`]; in a shipped
    /// build it stays `false` forever, so the tripwire is inert there.
    static NAMESPACE_EVER_INSTALLED: AtomicBool = AtomicBool::new(false);

    /// The production PAT slot this module refuses to let a test address:
    /// `(module_id, legacy_module_id, key)`.
    ///
    /// MUST MATCH `commands::installer::{GITHUB_PAT_MODULE_ID,
    /// GITHUB_PAT_LEGACY_MODULE_ID, GITHUB_PAT_KEY}` in the launcher crate.
    /// A mirror (rule C) because that crate depends on this one, not the other
    /// way round; the parity is pinned by
    /// `commands::installer::…::protected_pat_slot_mirror_matches_production_constants`.
    pub const PROTECTED_PAT_SLOT: (&str, &str, &str) = ("user", "installer", "github_pat");

    /// Per-process namespace string. Stable WITHIN a process on purpose: a test
    /// run then leaves at most a couple of entries behind (which the tests' own
    /// `delete` cleanup removes) rather than one fresh orphan per test.
    fn namespace_for_this_process() -> String {
        format!("{}-test-{}", super::SERVICE_PREFIX, std::process::id())
    }

    /// The namespace in force on this thread, if any. Read by
    /// `super::current_service_prefix`.
    pub(super) fn active_keychain_namespace() -> Option<String> {
        KEYCHAIN_NAMESPACE.with(|c| c.borrow().clone())
    }

    /// RAII installer for the hermetic namespace. Held as the FIRST field of
    /// `test_serialize::KeychainGuard`, so it is dropped (namespace restored)
    /// BEFORE the in-process mutex and the cross-process flocks are released —
    /// the next holder of the baton always starts from a clean prefix.
    pub struct KeychainNamespaceGuard {
        prev: Option<String>,
    }

    impl KeychainNamespaceGuard {
        /// Install the namespace for this thread. Re-entrant: the previous
        /// value is restored on drop, so nesting degrades to a no-op rather
        /// than to a surprise.
        pub fn install() -> Self {
            let ns = namespace_for_this_process();
            let prev = KEYCHAIN_NAMESPACE.with(|c| c.borrow_mut().replace(ns));
            NAMESPACE_EVER_INSTALLED.store(true, Ordering::SeqCst);
            Self { prev }
        }
    }

    impl Drop for KeychainNamespaceGuard {
        fn drop(&mut self) {
            let prev = self.prev.take();
            KEYCHAIN_NAMESPACE.with(|c| *c.borrow_mut() = prev);
        }
    }

    /// Behavioural tripwire: once ANY test in this process has gone hermetic,
    /// a keychain read/write/delete that addresses the PRODUCTION GitHub-PAT
    /// slot from a thread with NO namespace installed is a bug — it means a new
    /// test reached the real user's credential. Panic loudly instead of
    /// destroying it.
    ///
    /// Deliberately NOT exempt for the thread-local mock. The mock would
    /// indeed absorb the op, but "hold the keychain baton before you touch the
    /// PAT tuple" is one rule a reader can apply without first working out
    /// which backing store a given test happens to be on — and a test that
    /// starts mock-backed and later grows a real-keychain assertion would
    /// otherwise silently lose its protection.
    ///
    /// Inert in shipped builds: `NAMESPACE_EVER_INSTALLED` is set only by
    /// [`KeychainNamespaceGuard::install`] and [`enable_mock`], neither of
    /// which any shipped code path calls. Checked BEFORE the mock branch and
    /// before any `KeychainEntry` construction, so it fires whether or not a
    /// keychain backend exists.
    pub(super) fn assert_not_production_pat_slot(
        scope: SecretScope<'_>,
        module_id: &str,
        key: &str,
        op: &str,
    ) {
        if !NAMESPACE_EVER_INSTALLED.load(Ordering::SeqCst) {
            return;
        }
        let (prod_module, legacy_module, pat_key) = PROTECTED_PAT_SLOT;
        if key != pat_key || !matches!(scope, SecretScope::Shared { .. }) {
            return;
        }
        if module_id != prod_module && module_id != legacy_module {
            return;
        }
        if active_keychain_namespace().is_some() {
            return;
        }
        panic!(
            "[vct-tests] refusing to {op} the PRODUCTION github_pat keychain slot \
             (shared/{module_id}/{key}) from a test: this is the slot a real \
             user's GitHub PAT occupies, and `HOME` redirection does not isolate \
             the OS keychain. Hold \
             `secrets::test_serialize::keychain_serialize_lock()` for the \
             duration of the test — it installs the hermetic `vct-test-<pid>` \
             namespace automatically."
        );
    }

    // Thread-local store: Some(map) when mock is active, None when inactive.
    thread_local! {
        static MOCK_STORE: RefCell<Option<HashMap<(String, String), String>>> =
            const { RefCell::new(None) };

        // Keys registered to fail on the next `mock_set` call.
        // Entry is consumed (one-shot) when the failure fires.
        static MOCK_FAIL_KEYS: RefCell<HashSet<String>> =
            RefCell::new(HashSet::new());

        // v0.2.82 (WP-4a): keys registered to make the next `mock_get` return
        // a NON-lock keychain Err (models a transient daemon read failure mid-
        // request). One-shot, consumed on fire. Used to drive the hub `/env`
        // `keychain_error` (503) vs `key_not_active` (404) distinction (T19).
        static MOCK_FAIL_GET_KEYS: RefCell<HashSet<String>> =
            RefCell::new(HashSet::new());

        // v0.2.102: keys whose next mock `get` fails as keychain
        // UNAVAILABILITY (op timed out) — the hub `/env` `keychain_unavailable`
        // (503) path. One-shot, consumed on fire.
        static MOCK_UNAVAILABLE_GET_KEYS: RefCell<HashSet<String>> =
            RefCell::new(HashSet::new());

        // W6-P: how many reads reached the mock STORE on this thread (every
        // `mock_get` while the mock is active, injected failures included).
        // The hermetic "did this read touch the store?" probe — thread-local,
        // so concurrently running tests never perturb each other's count.
        // Reset by `MockGuard::new` / `clear_mock`.
        static MOCK_READ_COUNT: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };

        // v0.2.84 (review F2): a one-shot callback fired by `get_with_context`
        // in the TOCTOU window between its pre-read generation snapshot and the
        // memo store. A test installs a hook that performs a concurrent
        // `set`/`delete` (bumping the generation) to prove the entry, tagged
        // with the PRE-read generation, is invalidated. Consumed on fire so it
        // only perturbs ONE read.
        #[allow(clippy::type_complexity)]
        static MID_READ_HOOK: RefCell<Option<Box<dyn FnOnce()>>> =
            const { RefCell::new(None) };
    }

    /// Register a one-shot callback to run inside `get_with_context`'s TOCTOU
    /// window (after it snapshots the generation, before it stores the memo
    /// entry). Models a concurrent write landing DURING a read. Consumed on
    /// fire. Test-only.
    pub fn set_mid_read_hook(hook: Box<dyn FnOnce()>) {
        MID_READ_HOOK.with(|cell| {
            *cell.borrow_mut() = Some(hook);
        });
    }

    /// Fire (and consume) the registered mid-read hook, if any. Called from
    /// `get_with_context` under `cfg(any(test, debug_assertions))`; a no-op when
    /// no hook is registered.
    pub(super) fn fire_mid_read_hook() {
        let hook = MID_READ_HOOK.with(|cell| cell.borrow_mut().take());
        if let Some(hook) = hook {
            hook();
        }
    }

    /// Enable the thread-local mock keychain for this thread.
    ///
    /// After this call, `secrets::get/set/delete` on this thread will
    /// operate on the in-memory map instead of the OS keychain. Calling
    /// `enable_mock` when the mock is already active is a no-op (preserves
    /// any entries already in the map).
    pub fn enable_mock() {
        // 2026-09-17: arming the PAT tripwire here as well as in
        // `KeychainNamespaceGuard::install` makes it engage as early as
        // possible in a test binary — `for_tests` and `test_serialize` are the
        // only two test-only entry points into this module, and no shipped code
        // path calls either, so the tripwire still cannot fire in production.
        // (Residual: a test that touches the PAT slot BEFORE any test in the
        // process has used either seam is unguarded. Nothing observed does.)
        NAMESPACE_EVER_INSTALLED.store(true, Ordering::SeqCst);
        MOCK_STORE.with(|cell| {
            let mut slot = cell.borrow_mut();
            if slot.is_none() {
                *slot = Some(HashMap::new());
            }
        });
    }

    /// Disable the thread-local mock keychain for this thread.
    ///
    /// After this call, `secrets::get/set/delete` fall through to the OS
    /// keychain again. Safe to call when the mock isn't active. Also clears
    /// any pending fail-keys so they don't leak to subsequent mock sessions.
    pub fn disable_mock() {
        MOCK_STORE.with(|cell| {
            *cell.borrow_mut() = None;
        });
        // W6-P: values this thread's mock put in the value cache go with it.
        super::value_cache_forget_namespace(&mock_value_cache_namespace());
        MOCK_FAIL_KEYS.with(|cell| cell.borrow_mut().clear());
        MOCK_FAIL_GET_KEYS.with(|cell| cell.borrow_mut().clear());
        MOCK_UNAVAILABLE_GET_KEYS.with(|cell| cell.borrow_mut().clear());
        // v0.2.84 (F2): drop any un-fired mid-read hook so it never leaks into
        // a subsequent mock session on this thread.
        MID_READ_HOOK.with(|cell| *cell.borrow_mut() = None);
    }

    /// Empty the thread-local mock store without disabling it.
    ///
    /// Also clears any pending fail-keys registered via `fail_next_set`.
    ///
    /// Useful for resetting state between test cases that share a mock
    /// lifecycle, without the overhead of `disable_mock` + `enable_mock`.
    pub fn clear_mock() {
        MOCK_STORE.with(|cell| {
            if let Some(map) = cell.borrow_mut().as_mut() {
                map.clear();
            }
        });
        // W6-P: an emptied store must not keep answering from the value cache.
        super::value_cache_forget_namespace(&mock_value_cache_namespace());
        MOCK_READ_COUNT.with(|c| c.set(0));
        MOCK_FAIL_KEYS.with(|cell| cell.borrow_mut().clear());
        MOCK_FAIL_GET_KEYS.with(|cell| cell.borrow_mut().clear());
        MOCK_UNAVAILABLE_GET_KEYS.with(|cell| cell.borrow_mut().clear());
        // v0.2.84 (F2): also drop any pending mid-read hook.
        MID_READ_HOOK.with(|cell| *cell.borrow_mut() = None);
    }

    /// v0.2.102: register `key` so the **next** mock `secrets::get` targeting it
    /// fails exactly as a real read does when the keychain is UNAVAILABLE (the
    /// same `KeychainTimeout::TimedOut` detail, the same session flag). One-shot.
    pub fn make_next_get_unavailable(key: &str) {
        MOCK_UNAVAILABLE_GET_KEYS.with(|cell| {
            cell.borrow_mut().insert(key.to_string());
        });
    }

    /// Register `key` to make the **next** `secrets::get` (any context) targeting
    /// it return a NON-lock keychain `Err` (a `KeychainError::Other`). Models a
    /// transient daemon read failure DURING a request — distinct from a
    /// key-not-present miss. One-shot: consumed when it fires.
    ///
    /// The mock must be active. Used by the hub `/env` tests (T19) to drive the
    /// `keychain_error` (503) vs `key_not_active` (404) distinction.
    pub fn fail_next_get(key: &str) {
        MOCK_FAIL_GET_KEYS.with(|cell| {
            cell.borrow_mut().insert(key.to_string());
        });
    }

    /// Register `key` (keychain username) to fail on the **next** `secrets::set`
    /// call that targets it. The failure is one-shot: after firing it is
    /// removed from the fail-set. Subsequent `secrets::set` calls with the
    /// same key succeed normally.
    ///
    /// The mock must already be active (call after `enable_mock()` or inside a
    /// `MockGuard` scope). Registering a fail-key when the mock is inactive is
    /// a no-op — the `secrets::set` path that checks the fail-set is only
    /// reached when `MOCK_STORE` is `Some`.
    ///
    /// # Usage
    /// ```no_run
    /// use vct_launcher_core::secrets::{self, SecretScope};
    /// let _g = secrets::for_tests::MockGuard::new();
    /// secrets::for_tests::fail_next_set("vct.mod.username");
    /// let result = secrets::set(SecretScope::Global, "mod", "username", "val");
    /// assert!(result.is_err(), "keychain write must fail");
    /// ```
    pub fn fail_next_set(key: &str) {
        MOCK_FAIL_KEYS.with(|cell| {
            cell.borrow_mut().insert(key.to_string());
        });
    }

    /// Whether the thread-local mock keychain is active on THIS thread.
    ///
    /// v0.2.91 (WP-D item 3): the mock intercepts `get`/`set`/`delete`,
    /// but the Background LOCK PROBE that runs BEFORE them
    /// (`probe_default_collection_locked`) used to reach the host's real
    /// Secret Service even inside a `MockGuard` scope. On a machine whose
    /// login keyring is LOCKED the probe answered `Some(true)`, so four
    /// hermetic `db::secret_active` tests failed with
    /// `KeychainError::Locked` before the mock was ever consulted — they
    /// passed only where a live UNLOCKED (or absent) Secret Service
    /// happened to exist, which is exactly why CI's ephemeral keyring
    /// masked it. This predicate lets the probe recognise "the mock IS
    /// the store" and skip the host entirely.
    pub fn mock_is_active() -> bool {
        MOCK_STORE.with(|cell| cell.borrow().is_some())
    }

    /// W6-P: number of reads that reached the mock STORE on this thread since
    /// the last `MockGuard::new` / `clear_mock` — a read served by the value
    /// cache (or the session memo) does not count. The hermetic replacement
    /// for counting real `keyring::Entry` constructions.
    pub fn mock_read_count() -> usize {
        MOCK_READ_COUNT.with(|c| c.get())
    }

    /// W6-P: the value-cache namespace of this thread's mock store. The mock
    /// is a per-thread store, so its cached values are keyed apart from the OS
    /// keychain's and from every other thread's mock (`ThreadId`s are never
    /// reused within a process). The leading NUL cannot start a real service
    /// name.
    pub(super) fn mock_value_cache_namespace() -> String {
        format!("\u{0}mock-{:?}\u{0}", std::thread::current().id())
    }

    /// Snapshot all entries currently in the mock store.
    ///
    /// Returns `None` when the mock isn't active. Useful for assertions
    /// that need to inspect the full state of the in-memory keychain.
    pub fn snapshot() -> Option<Vec<((String, String), String)>> {
        MOCK_STORE.with(|cell| {
            cell.borrow()
                .as_ref()
                .map(|map| map.iter().map(|(k, v)| (k.clone(), v.clone())).collect())
        })
    }

    /// RAII guard: enables the mock on construction, disables+clears on drop.
    ///
    /// ```no_run
    /// use vct_launcher_core::secrets;
    /// let _g = secrets::for_tests::MockGuard::new();
    /// // mock is active for the duration of this scope
    /// ```
    pub struct MockGuard;

    impl MockGuard {
        pub fn new() -> Self {
            enable_mock();
            clear_mock();
            MockGuard
        }
    }

    impl Drop for MockGuard {
        fn drop(&mut self) {
            disable_mock();
        }
    }

    // ── Internal helpers called from secrets::get/set/delete ──────────────

    /// Called from `secrets::set` when `cfg(test)`.
    ///
    /// Returns:
    /// - `None`       — mock is inactive; caller falls through to the real keychain.
    /// - `Some(Ok(()))` — mock was active and handled the write successfully.
    /// - `Some(Err(…))` — mock was active and injected a failure (key was in
    ///   the fail-set via `fail_next_set`). The fail entry is consumed (one-shot).
    pub(super) fn mock_set(
        scope: SecretScope<'_>,
        module_id: &str,
        key: &str,
        value: &str,
    ) -> Option<Result<(), String>> {
        MOCK_STORE.with(|cell| {
            let mut slot = cell.borrow_mut();
            match slot.as_mut() {
                None => None,
                Some(map) => {
                    let service = scope.service_name(module_id);
                    // Check if this key has a registered failure (one-shot).
                    let should_fail =
                        MOCK_FAIL_KEYS.with(|fail_cell| fail_cell.borrow_mut().remove(key));
                    if should_fail {
                        return Some(Err(format!(
                            "mock keychain set failure injected for key: {key}"
                        )));
                    }
                    map.insert((service, key.to_string()), value.to_string());
                    Some(Ok(()))
                }
            }
        })
    }

    /// Called from `secrets::get` when `cfg(test)`. Returns `Some(Ok(…))`
    /// / `Some(Ok(None))` when the mock is active; `None` when inactive
    /// (caller falls through to the real keychain).
    pub(super) fn mock_get(
        scope: SecretScope<'_>,
        module_id: &str,
        key: &str,
    ) -> Option<Result<Option<String>, String>> {
        MOCK_STORE.with(|cell| {
            let slot = cell.borrow();
            slot.as_ref().map(|map| {
                MOCK_READ_COUNT.with(|c| c.set(c.get() + 1));
                // v0.2.82: injected one-shot read failure (models a transient
                // daemon error mid-request, NOT a miss). Consumed on fire.
                let unavailable = MOCK_UNAVAILABLE_GET_KEYS.with(|fc| fc.borrow_mut().remove(key));
                if unavailable {
                    return Err(format!("keyring get: {}", super::KeychainTimeout::TimedOut));
                }
                let should_fail = MOCK_FAIL_GET_KEYS.with(|fc| fc.borrow_mut().remove(key));
                if should_fail {
                    return Err(format!("mock keychain get failure injected for key: {key}"));
                }
                let service = scope.service_name(module_id);
                Ok(map.get(&(service, key.to_string())).cloned())
            })
        })
    }

    /// Called from `secrets::delete` when `cfg(test)`. Returns `true` if
    /// the mock was active and handled the delete (caller must return
    /// Ok(())). Returns `false` when the mock is inactive.
    pub(super) fn mock_delete(scope: SecretScope<'_>, module_id: &str, key: &str) -> bool {
        MOCK_STORE.with(|cell| {
            let mut slot = cell.borrow_mut();
            match slot.as_mut() {
                None => false,
                Some(map) => {
                    let service = scope.service_name(module_id);
                    map.remove(&(service, key.to_string()));
                    true
                }
            }
        })
    }
}

// ─── Tests ───────────────────────────────────────────────────────────────
//
// Pure-function tests for keychain plumbing. The previous Fix #3 test
// module (`bridge_tests::*`) was removed alongside the bridge — those
// tests pinned behaviour that no longer exists.
//
// Keychain-touching round-trip tests live in `commands::secrets_cmd::tests`
// and `hub::modules_api::tests`; replicating them here would just
// duplicate the same `keyring_available()` short-circuit.

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn service_name_per_project_includes_project_id() {
        let scope = SecretScope::PerProject { project_id: "p1" };
        assert_eq!(scope.service_name("mod"), "vct.p1.mod");
    }

    // ─── Hermetic keychain namespace (2026-09-17) ────────────────────────

    /// The isolation itself: while the keychain baton is held, the service
    /// string a test resolves is NOT the production one, and the moment the
    /// baton is dropped it is again. Pure + deterministic — no keychain
    /// backend needed, so it also runs on headless CI where the keychain
    /// tests skip.
    #[test]
    fn keychain_baton_redirects_service_away_from_the_production_namespace() {
        let production = "vct._user_shared_.shared.user";
        let scope = SecretScope::Shared {
            project_id: "_user_shared_",
        };
        assert_eq!(
            scope.service_name("user"),
            production,
            "outside a test baton the prefix must be the production one",
        );

        let hermetic = {
            let _lock = test_serialize::keychain_serialize_lock();
            let s = scope.service_name("user");
            assert_ne!(
                s, production,
                "a test holding the keychain baton must NOT address the real \
                 user's github_pat slot",
            );
            assert!(
                s.starts_with(&format!("{}-test-", SERVICE_PREFIX)),
                "expected the vct-test-<pid> namespace, got {s}",
            );
            s
        };
        // `vct-test-…` and `vct.…` can never be the same string: the character
        // after `vct` differs, so no namespace can shadow a production service.
        assert!(!hermetic.starts_with(&format!("{}.", SERVICE_PREFIX)));

        assert_eq!(
            scope.service_name("user"),
            production,
            "dropping the baton must restore the production prefix",
        );
    }

    /// The guard that stops a FUTURE test re-introducing the defect: an
    /// un-namespaced write to the production PAT slot panics rather than
    /// reaching the user's credential. `MockGuard` is held so that IF the
    /// tripwire ever regressed, this test would write to a thread-local map
    /// rather than to the real OS keychain.
    #[test]
    #[should_panic(expected = "PRODUCTION github_pat keychain slot")]
    fn un_namespaced_write_to_the_production_pat_slot_panics() {
        // Arm the tripwire: it only engages once this process has gone
        // hermetic at least once (so it can never fire in a shipped build).
        drop(test_serialize::keychain_serialize_lock());
        let _mock = for_tests::MockGuard::new();
        let _ = set(
            SecretScope::Shared {
                project_id: "_user_shared_",
            },
            "user",
            "github_pat",
            "ghp_0123456789abcdef0123456789abcdef0123", // vco-secret-scan: test-placeholder
        );
    }

    /// Same tripwire on the DELETE arm — the operation that actually destroyed
    /// the maintainer's PAT.
    #[test]
    #[should_panic(expected = "PRODUCTION github_pat keychain slot")]
    fn un_namespaced_delete_of_the_legacy_pat_slot_panics() {
        drop(test_serialize::keychain_serialize_lock());
        let _mock = for_tests::MockGuard::new();
        let _ = delete(
            SecretScope::Shared {
                project_id: "_user_shared_",
            },
            "installer",
            "github_pat",
        );
    }

    /// A namespaced write to the SAME tuple is allowed — the tripwire gates on
    /// hermeticity, not on the tuple, so coverage of the production slot's
    /// semantics is fully preserved.
    #[test]
    fn namespaced_write_to_the_same_pat_tuple_is_allowed() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _mock = for_tests::MockGuard::new();
        let scope = SecretScope::Shared {
            project_id: "_user_shared_",
        };
        set(
            scope,
            "user",
            "github_pat",
            "ghp_0123456789abcdef0123456789abcdef0123",
        ) // vco-secret-scan: test-placeholder
        .expect("a hermetic write at the production tuple must succeed");
        assert!(get(scope, "user", "github_pat").unwrap().is_some());
        delete(scope, "user", "github_pat").expect("hermetic delete");
    }

    // ─── v0.3.0 (WP-K): persistent Secret-Service connection surface ──────────

    /// The graceful-close entry point exists and is a safe no-op to call
    /// repeatedly (idempotent), so the hub-shutdown and launcher-exit call sites
    /// can invoke it unconditionally. On Linux it drains the persistent
    /// connection (the module's own test pins the slot-clearing); on other
    /// platforms it is a no-op. Here we prove it is callable and idempotent from
    /// the public surface without touching a real keychain.
    #[test]
    fn shutdown_keychain_connection_is_idempotent_public_noop_safe() {
        // Serialize with keychain tests: on Linux this touches the module's
        // process-wide connection slot, which other tests may lazily populate.
        let _lock = test_serialize::keychain_serialize_lock();
        shutdown_keychain_connection();
        shutdown_keychain_connection();
        #[cfg(target_os = "linux")]
        {
            // After the drain the module's connection slot is empty (a
            // subsequent real op would lazily reconnect). We assert via the
            // module's own idempotent shutdown, which leaves the slot cleared.
            crate::secrets_ss_connection::shutdown();
        }
    }

    /// A locked Background read STILL short-circuits to `Locked` without any
    /// keychain access, regardless of the persistent-connection routing — the
    /// lock-probe gate sits BEFORE `KeychainEntry` construction on every arm, so
    /// WP-K did not weaken the G5 lock posture. (Mock-backed; no real daemon.)
    #[test]
    fn wpk_lock_gate_still_precedes_persistent_connection_path() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _g = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        set(scope, "mod", "k", "v").unwrap();
        ENTRY_CONSTRUCTION_COUNT.store(0, std::sync::atomic::Ordering::SeqCst);
        let _probe = TestProbeGuard::new(Some(true)); // locked
        assert_eq!(
            get_with_context(scope, "mod", "k", CallContext::Background),
            Err(KeychainError::Locked),
            "a locked Background read must still short-circuit under WP-K"
        );
        assert_eq!(
            ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst),
            0,
            "the lock gate must precede any KeychainEntry construction"
        );
    }

    #[test]
    fn service_name_global_uses_global_segment() {
        let scope = SecretScope::Global;
        assert_eq!(scope.service_name("mod"), "vct.global.mod");
    }

    #[test]
    fn service_name_shared_includes_shared_segment() {
        let scope = SecretScope::Shared { project_id: "p1" };
        assert_eq!(scope.service_name("mod"), "vct.p1.shared.mod");
    }

    #[test]
    fn mask_preview_short_value_is_fully_masked() {
        assert_eq!(mask_preview(""), "••••");
        assert_eq!(mask_preview("abc"), "••••");
        assert_eq!(mask_preview("12345678"), "••••••••");
    }

    #[test]
    fn mask_preview_long_value_keeps_head_and_tail() {
        let masked = mask_preview("ghp_1234567890abcdef");
        // 4 head chars + bullets + 3 tail chars
        assert!(masked.starts_with("ghp_"));
        assert!(masked.ends_with("def"));
        assert!(masked.contains("•••"));
        // Raw value must not appear verbatim.
        assert!(!masked.contains("ghp_1234567890abcdef"));
    }

    // ─── Retry / rate-limit pins (2026-05-13 upgrade) ─────────────────────
    //
    // Pin the retry + rate-limit contract independently of any real
    // keychain backend. Tests drive `retry_with_backoff` with a counter-
    // backed closure and use `TestSpacingGuard` to compress the 150ms
    // production spacing to a near-zero value so test wall-clock cost
    // stays bounded.

    /// `is_transient` only fires for `PlatformFailure` — the exact error
    /// class gnome-keyring returns when the daemon is overloaded /
    /// mid-respawn. Permanent errors (`NoEntry`, `BadEncoding`, …)
    /// must NOT be classified as transient or every NoEntry lookup
    /// would pay 1+ seconds of retry penalty.
    #[test]
    fn is_transient_only_matches_platform_failure() {
        let boxed: Box<dyn std::error::Error + Send + Sync> = "test daemon hiccup".into();
        assert!(is_transient(&keyring::Error::PlatformFailure(boxed)));
        assert!(!is_transient(&keyring::Error::NoEntry));
        assert!(!is_transient(&keyring::Error::BadEncoding(vec![
            0xff, 0xfe
        ])));
        assert!(!is_transient(&keyring::Error::TooLong(
            "service".into(),
            255,
        )));
        assert!(!is_transient(&keyring::Error::Invalid(
            "service".into(),
            "empty".into(),
        )));
        let boxed_nsa: Box<dyn std::error::Error + Send + Sync> = "store locked".into();
        assert!(!is_transient(&keyring::Error::NoStorageAccess(boxed_nsa)));
    }

    /// `retry_with_backoff`: an Ok on the first attempt is returned
    /// without invoking the closure a second time.
    #[test]
    fn retry_with_backoff_returns_first_ok_without_retry() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _g = TestSpacingGuard::new(std::time::Duration::from_millis(0));
        let mut calls = 0;
        let result: keyring::Result<i32> = retry_with_backoff(|| {
            calls += 1;
            Ok(42)
        });
        assert_eq!(result.unwrap(), 42);
        assert_eq!(calls, 1, "Ok on first attempt must not retry");
    }

    /// `retry_with_backoff`: recovers from a SINGLE transient error on
    /// the first attempt. Returns on the second attempt's Ok.
    #[test]
    fn retry_with_backoff_recovers_from_one_transient() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _g = TestSpacingGuard::new(std::time::Duration::from_millis(0));
        let mut calls = 0;
        let result: keyring::Result<&'static str> = retry_with_backoff(|| {
            calls += 1;
            if calls == 1 {
                let boxed: Box<dyn std::error::Error + Send + Sync> = "first hiccup".into();
                Err(keyring::Error::PlatformFailure(boxed))
            } else {
                Ok("recovered")
            }
        });
        assert_eq!(result.unwrap(), "recovered");
        assert_eq!(calls, 2, "one transient → one retry → Ok");
    }

    /// `retry_with_backoff`: recovers from THREE consecutive transient
    /// errors on the fourth attempt. This is the worst-case happy path
    /// the 2026-05-13 upgrade exists to handle — a SIGTRAP'd daemon
    /// that takes the full backoff schedule (50+250+1000ms) to respawn.
    #[test]
    fn retry_with_backoff_recovers_from_three_transients() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _g = TestSpacingGuard::new(std::time::Duration::from_millis(0));
        let mut calls = 0;
        let result: keyring::Result<&'static str> = retry_with_backoff(|| {
            calls += 1;
            if calls <= 3 {
                let boxed: Box<dyn std::error::Error + Send + Sync> = "hiccup".into();
                Err(keyring::Error::PlatformFailure(boxed))
            } else {
                Ok("recovered")
            }
        });
        assert_eq!(result.unwrap(), "recovered");
        assert_eq!(calls, 4, "three transients + one Ok = 4 attempts");
    }

    /// `retry_with_backoff`: FOUR consecutive transients propagates the
    /// last error. Caps the attempt budget — no infinite retry loop.
    /// 4 attempts = 1 initial + len(BACKOFF_SCHEDULE) retries.
    #[test]
    fn retry_with_backoff_caps_at_attempt_budget() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _g = TestSpacingGuard::new(std::time::Duration::from_millis(0));
        let mut calls = 0;
        let result: keyring::Result<()> = retry_with_backoff(|| {
            calls += 1;
            let msg = format!("hiccup #{}", calls);
            let boxed: Box<dyn std::error::Error + Send + Sync> = msg.into();
            Err(keyring::Error::PlatformFailure(boxed))
        });
        assert!(matches!(result, Err(keyring::Error::PlatformFailure(_))));
        assert_eq!(
            calls,
            BACKOFF_SCHEDULE.len() + 1,
            "exactly {} attempts on persistent transient failure",
            BACKOFF_SCHEDULE.len() + 1
        );
    }

    /// Permanent errors take exactly ONE attempt — no backoff cost.
    /// `NoEntry` is the dominant outcome for `is_set(unwritten_key)`;
    /// retrying any of these would burn wall-clock for no benefit.
    #[test]
    fn retry_with_backoff_does_not_retry_permanent_error() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _g = TestSpacingGuard::new(std::time::Duration::from_millis(0));
        // The lock + 0ms override together prevent any prior test's
        // LAST_KEYRING_CALL from causing pacing delay here — current
        // spacing is 0ms, so paced_call returns immediately regardless
        // of how recent the prior call was.
        let mut calls = 0;
        let start = std::time::Instant::now();
        let result: keyring::Result<i32> = retry_with_backoff(|| {
            calls += 1;
            Err(keyring::Error::NoEntry)
        });
        let elapsed = start.elapsed();
        assert!(matches!(result, Err(keyring::Error::NoEntry)));
        assert_eq!(calls, 1, "permanent error must not retry");
        // Generous bound — even on a slow CI runner a single closure
        // call + paced_call mutex acquisition should complete in <100ms.
        assert!(
            elapsed < std::time::Duration::from_millis(100),
            "permanent-error path must not pay the backoff cost; got {:?}",
            elapsed
        );
    }

    /// Backoff schedule shape is fixed: 3 entries, monotonically
    /// increasing, last entry ≥1s. Catches a regression where someone
    /// shortens the tail and the daemon-respawn case stops being covered.
    #[test]
    fn backoff_schedule_shape_is_pinned() {
        assert_eq!(BACKOFF_SCHEDULE.len(), 3);
        for w in BACKOFF_SCHEDULE.windows(2) {
            assert!(w[0] < w[1], "backoff must be monotonically increasing");
        }
        assert!(
            BACKOFF_SCHEDULE[BACKOFF_SCHEDULE.len() - 1] >= std::time::Duration::from_millis(1000),
            "tail must be ≥1s to cover gnome-keyring SIGTRAP respawn"
        );
    }

    // ─── Mock keychain seam tests (v0.2.42 W5-TEST3a) ─────────────────────
    //
    // These tests pin the in-memory mock layer WITHOUT touching the OS
    // keychain. They are the ground-truth for `for_tests::enable_mock` /
    // `disable_mock` / `clear_mock` / `snapshot` contract.

    /// get-after-set returns the stored value.
    #[test]
    fn mock_get_after_set_returns_value() {
        let _g = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        set(scope, "mod", "k1", "secret_value").unwrap();
        let v = get(scope, "mod", "k1").unwrap();
        assert_eq!(v.as_deref(), Some("secret_value"));
    }

    /// delete removes the entry; subsequent get returns None.
    #[test]
    fn mock_delete_removes_entry() {
        let _g = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        set(scope, "mod", "k2", "to_delete").unwrap();
        delete(scope, "mod", "k2").unwrap();
        let v = get(scope, "mod", "k2").unwrap();
        assert!(v.is_none(), "entry must be gone after delete");
    }

    /// disable_mock causes get/set/delete to fall through (no longer
    /// intercepted). Verified by checking that `snapshot()` returns None
    /// after disable — the mock map is gone.
    #[test]
    fn mock_disabled_snapshot_returns_none() {
        for_tests::enable_mock();
        for_tests::clear_mock();
        let snap = for_tests::snapshot();
        assert!(snap.is_some(), "mock active → snapshot Some");
        for_tests::disable_mock();
        let snap = for_tests::snapshot();
        assert!(snap.is_none(), "mock inactive → snapshot None");
    }

    /// clear_mock empties the map without disabling it.
    #[test]
    fn mock_clear_resets_entries_while_keeping_mock_active() {
        let _g = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        set(scope, "mod", "k3", "v3").unwrap();
        assert!(get(scope, "mod", "k3").unwrap().is_some());
        for_tests::clear_mock();
        assert!(
            get(scope, "mod", "k3").unwrap().is_none(),
            "entry must be gone after clear"
        );
        // Mock still active — snapshot is Some([]).
        assert_eq!(for_tests::snapshot().unwrap().len(), 0);
    }

    /// PerProject and Global scopes store entries independently — the
    /// service_name differs, so no cross-scope collision.
    #[test]
    fn mock_scope_isolation_per_project_vs_global() {
        let _g = for_tests::MockGuard::new();
        let per = SecretScope::PerProject {
            project_id: "proj_iso",
        };
        let global = SecretScope::Global;
        set(per, "mod", "key", "per_val").unwrap();
        set(global, "mod", "key", "global_val").unwrap();
        assert_eq!(get(per, "mod", "key").unwrap().as_deref(), Some("per_val"));
        assert_eq!(
            get(global, "mod", "key").unwrap().as_deref(),
            Some("global_val")
        );
    }

    /// snapshot returns all entries currently in the mock store.
    #[test]
    fn mock_snapshot_enumerates_all_entries() {
        let _g = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        set(scope, "m", "a", "1").unwrap();
        set(scope, "m", "b", "2").unwrap();
        let snap = for_tests::snapshot().expect("mock active");
        assert_eq!(snap.len(), 2);
    }

    // ─── fail_next_set tests (v0.2.42 D2) ─────────────────────────────────

    /// fail_next_set causes the next secrets::set for that key to return Err.
    /// The entry is one-shot: a subsequent set for the same key succeeds.
    #[test]
    fn mock_fail_next_set_is_one_shot() {
        let _g = for_tests::MockGuard::new();
        let scope = SecretScope::Global;

        for_tests::fail_next_set("target_key");

        // First call fails (failure consumed).
        let first = set(scope, "mod", "target_key", "val1");
        assert!(first.is_err(), "first set must fail after fail_next_set");

        // Second call succeeds (fail-set is now empty for this key).
        let second = set(scope, "mod", "target_key", "val2");
        assert!(
            second.is_ok(),
            "second set must succeed (one-shot exhausted)"
        );

        // Entry was written by the successful second call.
        assert_eq!(
            get(scope, "mod", "target_key").unwrap().as_deref(),
            Some("val2")
        );
    }

    /// fail_next_set is key-scoped: only the targeted key fails; other keys
    /// in the same mock session are unaffected.
    #[test]
    fn mock_fail_next_set_scoped_to_targeted_key() {
        let _g = for_tests::MockGuard::new();
        let scope = SecretScope::Global;

        for_tests::fail_next_set("fail_key");

        // Unregistered key succeeds normally.
        set(scope, "mod", "ok_key", "ok_val").unwrap();
        assert_eq!(
            get(scope, "mod", "ok_key").unwrap().as_deref(),
            Some("ok_val"),
            "ok_key must not be affected by fail registered for fail_key"
        );

        // Registered key still fails (not yet consumed).
        let result = set(scope, "mod", "fail_key", "val");
        assert!(result.is_err(), "fail_key must fail as registered");

        // Failure doesn't write to the store.
        assert!(
            get(scope, "mod", "fail_key").unwrap().is_none(),
            "failed write must not leave a stale entry"
        );
    }

    // ─── P9: Entry::new() D-Bus construction is paced (v0.2.72) ───────────
    //
    // Before P9, `set`/`get`/`delete` did `let e = entry(...)?;` OUTSIDE
    // the pacing layer, then only paced the op. A burst of N ops fired N
    // UNPACED `Entry::new()` D-Bus calls → crashed gnome-keyring 46.1 on
    // Ubuntu 24.04. The fix builds the Entry INSIDE the `retry_with_backoff`
    // closure so construction AND op share one `paced_call`. The real
    // keychain can't be hit deterministically in unit tests, so these pin
    // the STRUCTURAL property via a counting seam that mirrors the
    // production hot-path shape (construct-then-op inside the paced
    // closure), matching the pattern of `retry_with_backoff_caps_at_*`.

    /// A burst of N hot-path calls (each = construct-then-op inside ONE
    /// paced closure) incurs exactly N `paced_call` gates, and the
    /// min-spacing contract holds across the construction+op pair. If
    /// construction were unpaced (pre-P9), the wall-clock floor below
    /// could be met with fewer gates; here we prove every closure
    /// invocation — which now wraps BOTH the D-Bus construction and the
    /// op — pays the spacing.
    #[test]
    fn p9_burst_paces_construction_and_op_together() {
        let _lock = test_serialize::keychain_serialize_lock();
        let spacing = std::time::Duration::from_millis(20);
        let _g = TestSpacingGuard::new(spacing);

        // Model the post-P9 hot-path closure: construction (a D-Bus call)
        // followed by the op (a second D-Bus call), BOTH inside the single
        // closure that `retry_with_backoff` drives through `paced_call`.
        let construct_calls = std::cell::Cell::new(0usize);
        let op_calls = std::cell::Cell::new(0usize);
        let hot_path = || -> keyring::Result<()> {
            // construction seam (stands in for `entry_result(...)?`)
            construct_calls.set(construct_calls.get() + 1);
            // op seam (stands in for e.set_password / get_password / …)
            op_calls.set(op_calls.get() + 1);
            Ok(())
        };

        // Establish the pacing baseline, then time a burst of 4.
        let n = 4usize;
        paced_call(|| 0); // burn first slot so the first timed call pays spacing
        let start = std::time::Instant::now();
        for _ in 0..n {
            retry_with_backoff(hot_path).unwrap();
        }
        let elapsed = start.elapsed();

        // Construction and op are invoked once per successful call, in
        // lock-step — proving they live inside the SAME closure (if
        // construction had stayed outside, op_calls could diverge under
        // retry).
        assert_eq!(construct_calls.get(), n, "one construction per call");
        assert_eq!(op_calls.get(), n, "one op per call");
        assert_eq!(
            construct_calls.get(),
            op_calls.get(),
            "construction and op must be paced together (same closure)"
        );

        // N paced closure invocations after the burned baseline means at
        // least N spacing gaps of `spacing` each. Allow 5ms/gate jitter
        // slack on slow CI.
        let min_expected = spacing
            .checked_mul(n as u32)
            .unwrap()
            .saturating_sub(std::time::Duration::from_millis(5 * n as u64));
        assert!(
            elapsed >= min_expected,
            "burst of {} paced closures must take ≥{:?}; got {:?}",
            n,
            min_expected,
            elapsed
        );
    }

    /// A construction error inside the hot-path closure is a retryable
    /// `keyring::Error` — the `?` on `entry_result(...)?` propagates it as
    /// the closure's return, so a TRANSIENT construction failure (the
    /// D-Bus negotiation hiccuping mid-respawn) rides the same backoff as
    /// a transient op failure. Pins that the closure signature
    /// (`FnMut() -> keyring::Result<T>`) carries construction errors and
    /// that `Entry::new`-shaped `PlatformFailure` is retried, not dropped.
    #[test]
    fn p9_transient_construction_error_is_retried() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _g = TestSpacingGuard::new(std::time::Duration::from_millis(0));

        let mut attempts = 0;
        // Mirror the hot path: the construction step fails transiently on
        // the first attempt (as `entry_result(...)?` would), succeeds
        // after, then the op runs.
        let result: keyring::Result<&'static str> = retry_with_backoff(|| {
            attempts += 1;
            if attempts == 1 {
                // construction hiccup — same class gnome-keyring returns
                let boxed: Box<dyn std::error::Error + Send + Sync> =
                    "Entry::new D-Bus negotiation hiccup".into();
                return Err(keyring::Error::PlatformFailure(boxed));
            }
            // construction succeeded → op runs
            Ok("stored")
        });

        assert_eq!(result.unwrap(), "stored");
        assert_eq!(
            attempts, 2,
            "transient construction error must be retried, then op runs"
        );
    }

    /// A PERMANENT construction error (e.g. `Invalid` service name) takes
    /// exactly one attempt — it is not retried, matching how a permanent
    /// op error behaves. Pins that routing construction through the retry
    /// layer does NOT accidentally start retrying permanent shape errors.
    #[test]
    fn p9_permanent_construction_error_not_retried() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _g = TestSpacingGuard::new(std::time::Duration::from_millis(0));

        let mut attempts = 0;
        let result: keyring::Result<()> = retry_with_backoff(|| {
            attempts += 1;
            Err(keyring::Error::Invalid("service".into(), "empty".into()))
        });

        assert!(matches!(result, Err(keyring::Error::Invalid(_, _))));
        assert_eq!(attempts, 1, "permanent construction error must not retry");
    }

    // ─── v0.2.76 (A4): bounded-timeout worker primitive ───────────────────

    /// The shared probe returns `false` (conservative default) when the
    /// underlying op exceeds the bound — driven by a blocking closure under a
    /// short bound through the same primitive (no OS keychain touched).
    #[test]
    fn keychain_probe_timeout_is_false() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _tg = TestKeychainTimeoutGuard::new(std::time::Duration::from_millis(80));
        let (release_tx, release_rx) = std::sync::mpsc::channel::<()>();
        let release_rx = std::sync::Mutex::new(release_rx);
        let probe = run_keychain_with_timeout(move || {
            let _ = release_rx.lock().unwrap().recv();
            true
        })
        .unwrap_or(false);
        assert!(!probe, "a probe that exceeds the bound must be false");
        release_tx.send(()).unwrap();
        crate::secrets_worker::tests::wait_worker_recovered();
    }

    /// v0.2.102 — an Interactive op may sit on a user unlock prompt for the
    /// shared connection's prompt bound; it must never be treated as hung
    /// before that bound expires. Kept HERE (not in `secrets_worker`) because
    /// it pins a cross-module relationship — the worker's stuck threshold vs
    /// `secrets_ss_connection`'s prompt bound — and the K-3 guard confines
    /// the `secrets_ss_connection::` path to this file.
    #[cfg(target_os = "linux")]
    #[test]
    fn interactive_stuck_threshold_outlasts_prompt_bound() {
        use crate::secrets_worker::{KEYCHAIN_INTERACTIVE_STUCK_AFTER, KEYCHAIN_OP_TIMEOUT};
        assert!(
            KEYCHAIN_INTERACTIVE_STUCK_AFTER.as_secs()
                > crate::secrets_ss_connection::SHARED_MAX_PROMPT_TIMEOUT_SECS,
            "the Interactive stuck threshold must exceed the prompt bound"
        );
        assert!(KEYCHAIN_INTERACTIVE_STUCK_AFTER > KEYCHAIN_OP_TIMEOUT);
    }

    /// v0.2.102 T5 — the "has a keychain backend" memo records ONLY a definite
    /// absence (red-first: pre-v0.2.102 a busy worker made the probe answer
    /// `false`, memoized for the process, so every degraded read thereafter
    /// answered `key_not_active`). Unknown and Present answer `true`, unmemoized.
    #[test]
    fn backend_availability_memoizes_only_definite_absence() {
        let memo = std::sync::OnceLock::new();
        assert!(backend_availability_decision(&memo, || {
            BackendPresence::Unknown
        }));
        assert!(
            memo.get().is_none(),
            "a transient/unknown answer must never be memoized"
        );
        assert!(backend_availability_decision(&memo, || {
            BackendPresence::Present
        }));
        assert!(memo.get().is_none(), "presence is re-asked, never pinned");
        assert!(!backend_availability_decision(&memo, || {
            BackendPresence::Absent
        }));
        assert!(memo.get().is_some(), "a definite absence is memoized");
    }

    /// v0.2.102 T5b — the backend check never touches the keychain worker or
    /// writes a canary: it answers while the worker is parked on a hung op
    /// (red-first: pre-v0.2.102 it went through the busy worker and got
    /// `false`). With the presence probe overridden to Present, a hung worker
    /// must not change the answer.
    #[test]
    fn backend_available_is_independent_of_a_busy_worker() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _tg = TestKeychainTimeoutGuard::new(std::time::Duration::from_millis(100));
        let _presence = TestBackendPresenceGuard::new(BackendPresence::Present);
        let (release_tx, release_rx) = std::sync::mpsc::channel::<()>();
        let parked = std::thread::spawn(move || {
            run_keychain_with_timeout(crate::secrets_worker::tests::parked_op(release_rx, 0))
        });
        std::thread::sleep(std::time::Duration::from_millis(20));
        assert!(
            keychain_backend_available(),
            "a busy/hung worker must not make the host look keychain-less"
        );
        let _ = parked.join();
        release_tx.send(()).unwrap();
        crate::secrets_worker::tests::wait_worker_recovered();
    }

    /// v0.2.102 T7 — inside one `SecretReadSession` (one hub request) the lock
    /// state is probed ONCE, however many Background reads follow (red-first:
    /// pre-v0.2.102 every read ran its own probe job). Outside a session each
    /// call still probes (unchanged behaviour).
    #[cfg(target_os = "linux")]
    #[test]
    fn lock_state_probed_once_per_session() {
        use std::sync::atomic::Ordering;
        let _lock = test_serialize::keychain_serialize_lock();
        let _body = TestProbeBodyGuard::new(Some(false));
        let base = LOCK_PROBE_RUNS.load(Ordering::SeqCst);
        {
            let _session = SecretReadSession::new();
            for _ in 0..5 {
                assert_eq!(probe_default_collection_locked(), Some(false));
            }
        }
        assert_eq!(
            LOCK_PROBE_RUNS.load(Ordering::SeqCst) - base,
            1,
            "five reads in one session must cost ONE lock probe"
        );
        let base = LOCK_PROBE_RUNS.load(Ordering::SeqCst);
        for _ in 0..3 {
            assert_eq!(probe_default_collection_locked(), Some(false));
        }
        assert_eq!(LOCK_PROBE_RUNS.load(Ordering::SeqCst) - base, 3);
    }

    /// v0.2.102 (W6-AB) — a SLOW keychain read is waited for, not dropped.
    /// The caller's bounded wait (`KEYCHAIN_OP_TIMEOUT`) gives up on a read
    /// that is still running; the read itself completes on the worker. Its
    /// value must land in the hub's value cache so the client's ONE retry
    /// (`agent_secrets._hub_get`, the shell/PS resolvers) is answered
    /// without a second keychain round-trip. Red-first: before W6-AB the late
    /// result was discarded with the dropped result channel and the retry had
    /// to queue another slow read. Drives the REAL `get_with_context` →
    /// `read_keychain_value` → worker path; only the keychain call itself is
    /// replaced by a slow stand-in (no OS keychain is touched).
    #[cfg(unix)]
    #[test]
    fn slow_background_read_lands_in_the_value_cache_after_its_caller_gave_up() {
        use std::sync::atomic::{AtomicUsize, Ordering};
        static BODY_CALLS: AtomicUsize = AtomicUsize::new(0);
        fn slow_body(_service: &str, _key: &str) -> Result<Option<String>, String> {
            BODY_CALLS.fetch_add(1, Ordering::SeqCst);
            std::thread::sleep(std::time::Duration::from_millis(300));
            Ok(Some("w6ab-synthetic-late-value".to_string()))
        }
        let dir = tempfile::tempdir().unwrap();
        let _pace = TestPacePathGuard::new(dir.path().join("keyring.pace"));
        let _probe = TestProbeGuard::new(Some(false));
        let _ttl = TestValueCacheTtlGuard::new(std::time::Duration::from_secs(60));
        let _body = for_tests::TestGetBodyGuard::new(slow_body);
        let _tg = TestKeychainTimeoutGuard::new(std::time::Duration::from_millis(60));
        let module = "w6ab-late-read-module";
        let key = "W6AB_LATE_READ_KEY";
        BODY_CALLS.store(0, Ordering::SeqCst);

        let first = get_with_context(SecretScope::Global, module, key, CallContext::Background);
        let err = first.expect_err("the caller must give up on a read slower than its wait");
        assert!(
            is_keychain_unavailable_detail(&err.to_string()),
            "got: {err}"
        );

        // Let the read finish on the worker, then ask again: answered from the
        // value cache, no second keychain call.
        std::thread::sleep(std::time::Duration::from_millis(600));
        let second = get_with_context(SecretScope::Global, module, key, CallContext::Background)
            .expect("the retry must be served the late value");
        assert_eq!(second.as_deref(), Some("w6ab-synthetic-late-value"));
        assert_eq!(
            BODY_CALLS.load(Ordering::SeqCst),
            1,
            "the retry must not re-read the keychain"
        );
        drop(_tg);
        crate::secrets_worker::tests::wait_worker_recovered();
    }

    /// The leave-alone case: an INTERACTIVE read (a user click) is never
    /// value-cached, late or not — the cache is for Background reads only.
    #[cfg(unix)]
    #[test]
    fn slow_interactive_read_is_not_kept_in_the_value_cache() {
        fn slow_body(_service: &str, _key: &str) -> Result<Option<String>, String> {
            std::thread::sleep(std::time::Duration::from_millis(200));
            Ok(Some("w6ab-synthetic-interactive".to_string()))
        }
        let dir = tempfile::tempdir().unwrap();
        let _pace = TestPacePathGuard::new(dir.path().join("keyring.pace"));
        let _ttl = TestValueCacheTtlGuard::new(std::time::Duration::from_secs(60));
        let _body = for_tests::TestGetBodyGuard::new(slow_body);
        let _tg = TestKeychainTimeoutGuard::new(std::time::Duration::from_millis(40));
        let module = "w6ab-interactive-module";
        let key = "W6AB_INTERACTIVE_KEY";
        assert!(
            get_with_context(SecretScope::Global, module, key, CallContext::Interactive).is_err()
        );
        std::thread::sleep(std::time::Duration::from_millis(500));
        let service = SecretScope::Global.service_name(module);
        assert!(value_cache_lookup(&service, key).is_none());
        drop(_tg);
        crate::secrets_worker::tests::wait_worker_recovered();
    }

    /// v0.2.102 — a mock read failing as UNAVAILABILITY flags the active
    /// session (the hub turns that into 503 `keychain_unavailable`); an
    /// ordinary read error does not.
    #[test]
    fn unavailable_read_flags_the_session_but_plain_error_does_not() {
        let _g = for_tests::MockGuard::new();
        {
            let _session = SecretReadSession::new();
            for_tests::fail_next_get("plain");
            assert!(
                get_with_context(SecretScope::Global, "m", "plain", CallContext::Background)
                    .is_err()
            );
            assert!(!SecretReadSession::saw_unavailable());
            for_tests::make_next_get_unavailable("busy");
            let err = get_with_context(SecretScope::Global, "m", "busy", CallContext::Background)
                .unwrap_err();
            assert!(is_keychain_unavailable_detail(&err.to_string()));
            assert!(SecretReadSession::saw_unavailable());
        }
        assert!(!SecretReadSession::saw_unavailable(), "no session → false");
    }

    /// K-2 STRUCTURAL PIN: the Background lock probe must route through the
    /// SHARED persistent connection FIRST, and only fall back to a fresh
    /// ephemeral session when the shared connect fails — so a Background read no
    /// longer opens a throw-away Secret-Service session per probe (the churn WP-K
    /// exists to cut). A behavioural pin needs a live daemon (the env-gated
    /// wiring test in the persistent-connection module covers that); this
    /// daemon-free source-shape pin asserts the SHIPPED routing: the blocking
    /// probe body CALLS the shared-connection probe fn (a genuine call site,
    /// counted after stripping comments) and preserves the ephemeral fallback fn.
    ///
    /// The scan strips `//` comments per line (so doc-comment mentions of the
    /// name don't count) and the two needles are assembled from split literals
    /// that never appear contiguously in this test's own source — so the ONLY
    /// contiguous CODE occurrences are the real production call site and the real
    /// fallback fn definition. FAIL-ON-REVERT: dropping the shared-connection
    /// call and going straight to a per-probe ephemeral connect (the pre-K-2
    /// shape) removes the only counted call site → 0 → reds this test.
    #[cfg(target_os = "linux")]
    #[test]
    fn k2_lock_probe_routes_through_shared_connection_before_ephemeral() {
        let src = include_str!("secrets.rs");

        // Strip each line's `//` comment tail, then whitespace-flatten the CODE.
        // (Doc comments mentioning the probe fn name must NOT count as call
        // sites.)
        fn code_before_line_comment(line: &str) -> &str {
            match line.find("//") {
                Some(idx) => &line[..idx],
                None => line,
            }
        }
        let code_flat: String = src
            .lines()
            .map(code_before_line_comment)
            .collect::<String>()
            .chars()
            .filter(|c| !c.is_whitespace())
            .collect();

        // Needle for the shared-connection call SITE (note the trailing `(` — a
        // call, not a mention). Assembled from split literals so no line in THIS
        // test's own code can form it contiguously.
        let shared_call_needle =
            String::from("secrets_ss_") + "connection::probe_default_collection_" + "locked(";
        let shared_hits = code_flat.matches(shared_call_needle.as_str()).count();
        assert_eq!(
            shared_hits, 1,
            "the Background lock probe must CALL the shared persistent-connection \
             probe fn exactly once (found {shared_hits} call sites, expected 1); \
             without it the probe reopens a throw-away session per read — the \
             connect/disconnect churn K-2 removes"
        );

        // The ephemeral 0-timeout session must survive as a named FALLBACK fn
        // (not inlined onto the hot path). Needle assembled from split literals.
        let ephemeral_fn_needle = String::from("fnprobe_default_collection_") + "locked_ephemeral(";
        assert!(
            code_flat.contains(ephemeral_fn_needle.as_str()),
            "the ephemeral 0-timeout probe session must be preserved as a named \
             FALLBACK fn so the probe is never left blind when the shared connect \
             fails"
        );
    }

    /// P9 STRUCTURAL GUARD (v0.2.72 pre-gate audit F4; v0.2.76 A4 reshaped).
    /// The pacing tests above drive `retry_with_backoff` with STAND-IN
    /// closures, so reverting the P9 fix in the production fns (hoisting the
    /// Entry construction back OUT of the retried closure) would keep them
    /// green. This test pins the SHIPPED source shape instead: every
    /// Entry-construction call site in `set`/`get`/`delete` must appear
    /// INSIDE a `retry_with_backoff` closure.
    ///
    /// v0.2.76 A4 changed the spelling: `set`/`get`/`delete` now own the
    /// service string and build `Entry::new(&service, &key)?` directly inside
    /// the retried closure (the whole `retry_with_backoff(...)` is itself run
    /// on the bounded-timeout worker). The invariant pinned is unchanged —
    /// "construction lives INSIDE the paced+retried closure" — only the needle
    /// tracks the new spelling. Whitespace is stripped so rustfmt reflows
    /// can't break the match; the needle is assembled from SPLIT literals so
    /// this test's own source can never match it.
    #[test]
    fn p9_source_shape_entry_construction_inside_retried_closure() {
        let src = include_str!("secrets.rs");
        let flat: String = src.chars().filter(|c| !c.is_whitespace()).collect();

        // The retried closure constructs the entry as its first act, one per
        // hot-path fn. Needle assembled from SPLIT literals (never contiguous
        // in this test's own source) so the whitespace-stripped scan below
        // cannot match THIS line. v0.3.0 (WP-K): the construction spelling is
        // now `KeychainEntry::new` (the platform-abstracting primitive that, on
        // Linux, routes through the persistent Secret-Service connection); the
        // pinned invariant — "construction lives INSIDE the paced+retried
        // closure" — is unchanged, only the needle tracks the new spelling.
        let paced_needle =
            String::from("retry_with_backoff(||KeychainEntry::new(&service,") + "&key)?";

        let paced = flat.matches(paced_needle.as_str()).count();
        assert_eq!(
            paced, 3,
            "set/get/delete must each construct the KeychainEntry INSIDE \
             the retry_with_backoff closure (found {paced} paced \
             construction sites, expected 3) — an unpaced entry-construction \
             burst is the exact gnome-keyring crash P9 fixed"
        );
    }

    // ─── v0.2.80 A4: the `set` write chokepoint is guarded ────────────────
    //
    // These pin the INVARIANT the A4 refactor exists to enforce: every
    // production keychain write funnels through the guarded `set` /
    // `set_allowing_multiline`, and a blob is refused BEFORE it reaches the
    // keychain. The unit legs drive the guard through the thread-local mock
    // (no OS keychain). The source-scan leg proves the guard is structurally
    // unbypassable — no production code outside this file writes the keychain
    // via the raw `keyring` primitive.

    /// The default guarded `set` refuses a blob (a `KEY=value` continuation
    /// line after a token on line 0) with a metadata-only error — reason slug
    /// present, value ABSENT — and does NOT write the mock store. A plain
    /// single-line value and a legit PEM both pass and DO write.
    #[test]
    fn set_refuses_blob_and_accepts_single_line_and_pem() {
        let _g = for_tests::MockGuard::new();
        let scope = SecretScope::Global;

        // ACT: a blob is refused before it reaches the keychain.
        let blob = "tok\nKEY=v";
        let err = set(scope, "mod", "blob_key", blob)
            .expect_err("blob-shaped value must be refused by the guard");
        assert!(
            err.contains("blob_key_eq_continuation"),
            "error must carry the reason slug; got {err:?}"
        );
        assert!(
            !err.contains("KEY=v") && !err.contains("tok"),
            "the value must NEVER appear in the error; got {err:?}"
        );
        // Refusal happens before the write — nothing landed in the store.
        assert!(
            get(scope, "mod", "blob_key").unwrap().is_none(),
            "a refused blob must not be written to the keychain"
        );

        // LEAVE-ALONE: a plain single-line value passes and is written.
        set(scope, "mod", "plain", "plain-token-123").unwrap();
        assert_eq!(
            get(scope, "mod", "plain").unwrap().as_deref(),
            Some("plain-token-123")
        );

        // LEAVE-ALONE: a legit multi-line PEM passes the allowlist under the
        // DEFAULT guard (no opt-out needed) and is written verbatim.
        let pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIB\nAAAA\n-----END RSA PRIVATE KEY-----"; // vco-secret-scan: test-placeholder
        set(scope, "deploy", "deploy_key", pem).unwrap();
        assert_eq!(
            get(scope, "deploy", "deploy_key").unwrap().as_deref(),
            Some(pem)
        );
    }

    /// `set_allowing_multiline` accepts a caller-vouched multi-line value that
    /// the default guard would refuse — BUT it still rejects a control char and
    /// an over-long `github_pat` (those gates are not bypassed by
    /// `allow_multiline`).
    #[test]
    fn set_allowing_multiline_accepts_vouched_but_still_blocks_control_and_long_pat() {
        let _g = for_tests::MockGuard::new();
        let scope = SecretScope::Global;

        // A non-allowlisted multi-line value: refused by default `set`,
        // accepted by the opt-out.
        let vouched = "line-one\nline-two-no-blob-signature";
        assert!(
            set(scope, "mod", "ml_default", vouched).is_err(),
            "default set must refuse an unrecognised multi-line value"
        );
        set_allowing_multiline(scope, "mod", "ml_optout", vouched)
            .expect("opt-out must accept a caller-vouched multi-line value");
        assert_eq!(
            get(scope, "mod", "ml_optout").unwrap().as_deref(),
            Some(vouched)
        );

        // Control char: STILL refused under the opt-out.
        let ctrl = "a\u{7}b";
        let err = set_allowing_multiline(scope, "mod", "ctrl", ctrl)
            .expect_err("control char must be refused even under allow_multiline");
        assert!(
            err.contains("control_char"),
            "control-char refusal must carry its slug; got {err:?}"
        );
        assert!(get(scope, "mod", "ctrl").unwrap().is_none());

        // Over-long single-line github_pat: STILL refused under the opt-out.
        let long_pat = "ghp_".to_string() + &"A".repeat(210);
        let err = set_allowing_multiline(scope, "mod", "github_pat", &long_pat)
            .expect_err("over-long github_pat must be refused even under allow_multiline");
        assert!(
            err.contains("github_pat_over_200"),
            "over-long github_pat refusal must carry its slug; got {err:?}"
        );
        assert!(get(scope, "mod", "github_pat").unwrap().is_none());
    }

    /// STRUCTURAL ENFORCEMENT (v0.2.80 A4 / audit §5.1). The unit legs above
    /// drive `set`; but a future edit could re-introduce a raw keychain write
    /// that bypasses the guard entirely — `keyring::Entry::new(..).set_password`
    /// straight to the OS store. This test walks the WHOLE launcher Rust source
    /// (app crate + vct-launcher-core + vct-hub) and asserts that the ONLY file
    /// which calls the raw keychain-write primitive `.set_password(` is THIS
    /// file (`secrets.rs`). Every other production write must go through
    /// `secrets::set` / `secrets::set_allowing_multiline`, which are guarded.
    ///
    /// How the negative is guaranteed: if someone adds
    /// `Entry::new(svc, k)?.set_password(v)` in, say, `secrets_cmd.rs` to skip
    /// the guard, that file now contains `.set_password(` and the scan below
    /// pushes it into `offenders`, failing the test. (Verified while writing
    /// this test by temporarily grepping for `.set_password(` across the tree:
    /// the only production match is in `secrets.rs`; comments elsewhere say
    /// `set_password` WITHOUT the `(` and so don't match the `.set_password(`
    /// needle.)
    #[test]
    fn set_password_is_only_called_from_secrets_rs() {
        use std::path::{Path, PathBuf};

        // `CARGO_MANIFEST_DIR` for this crate = launcher/src-tauri/vct-launcher-core.
        // The three crate source roots live under launcher/src-tauri/{src,
        // vct-launcher-core/src, vct-hub/src}. Walk up one level to the
        // src-tauri root, then scan each crate's `src`.
        let core_manifest = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        let src_tauri_root = core_manifest
            .parent()
            .expect("vct-launcher-core has a parent (src-tauri)")
            .to_path_buf();

        let scan_roots = [
            src_tauri_root.join("src"), // app crate
            src_tauri_root.join("vct-launcher-core").join("src"),
            src_tauri_root.join("vct-hub").join("src"),
        ];

        // The raw keychain-write primitive. A `.set_password(` call is a
        // DIRECT keychain write; the only legitimate site is this file's
        // `set_raw` + `keyring_probe_available` canary.
        const RAW_WRITE_NEEDLE: &str = ".set_password(";
        // The one file allowed to contain it.
        const ALLOWED_FILE: &str = "secrets.rs";

        fn collect_rs_files(dir: &Path, out: &mut Vec<PathBuf>) {
            let entries = match std::fs::read_dir(dir) {
                Ok(e) => e,
                Err(_) => return,
            };
            for entry in entries.flatten() {
                let path = entry.path();
                if path.is_dir() {
                    collect_rs_files(&path, out);
                } else if path.extension().and_then(|e| e.to_str()) == Some("rs") {
                    out.push(path);
                }
            }
        }

        let mut files: Vec<PathBuf> = Vec::new();
        for root in &scan_roots {
            collect_rs_files(root, &mut files);
        }
        assert!(
            files.len() > 50,
            "source scan found only {} .rs files — the scan roots are wrong \
             ({:?}); refusing to pass a scan that walked nothing",
            files.len(),
            scan_roots
        );

        // Detect the needle only in CODE, not in `//` line comments or `///`
        // doc comments (several files mention the historical
        // `Entry::new(..).set_password("canary")` shape in prose). For each
        // line we scan only the portion before the first `//`. This is a
        // deliberately simple lexer — it does not model string literals that
        // themselves contain `//` — which is sound here because a real keychain
        // write is `expr.set_password(arg)` code, never buried inside a string,
        // and this file's own `RAW_WRITE_NEEDLE` literal lives after a `//`-free
        // `const` line (so `secrets.rs` still self-matches as the allowed site).
        fn code_before_line_comment(line: &str) -> &str {
            match line.find("//") {
                Some(idx) => &line[..idx],
                None => line,
            }
        }

        let mut offenders: Vec<String> = Vec::new();
        let mut saw_allowed = false;
        for path in &files {
            let is_allowed = path.file_name().and_then(|n| n.to_str()) == Some(ALLOWED_FILE);
            let text = match std::fs::read_to_string(path) {
                Ok(t) => t,
                Err(_) => continue,
            };
            let has_code_write = text
                .lines()
                .any(|line| code_before_line_comment(line).contains(RAW_WRITE_NEEDLE));
            if has_code_write {
                if is_allowed {
                    saw_allowed = true;
                } else {
                    offenders.push(path.display().to_string());
                }
            }
        }

        assert!(
            saw_allowed,
            "expected `{}` in {} (the guarded chokepoint's own keychain write) \
             — scan may be reading the wrong tree",
            RAW_WRITE_NEEDLE, ALLOWED_FILE
        );
        assert!(
            offenders.is_empty(),
            "raw keychain write `{}` found OUTSIDE {} — every production write \
             must go through the guarded `secrets::set` / \
             `secrets::set_allowing_multiline` chokepoint, not a bare \
             `keyring::Entry` primitive. Offending files:\n  {}",
            RAW_WRITE_NEEDLE,
            ALLOWED_FILE,
            offenders.join("\n  ")
        );
    }

    /// K-3 CHOKEPOINT EROSION GUARD. `secrets_ss_connection` introduced a SECOND
    /// raw keychain-write path on Linux — `Item::set_secret(` (update in place)
    /// and `Collection::create_item(` (create). Those needles are NOT the
    /// `.set_password(` primitive the A4 scan above pins, so without this test a
    /// future caller in vct-hub or the app crate could acquire an unguarded
    /// write path (bypassing the value-shape guard, pacing, backoff, lock gate,
    /// memo invalidation, and the test mock) and the A4 scan would not see it —
    /// exactly the erosion the v0.2.80 secrets-set-chokepoint lesson locked
    /// against. This test asserts two invariants across the WHOLE launcher Rust
    /// tree:
    ///   1. the raw dbus write primitives `.set_secret(` / `create_item(` appear
    ///      ONLY in `secrets_ss_connection.rs`;
    ///   2. the `secrets_ss_connection::` module path is referenced ONLY from
    ///      `secrets.rs` (the guarded chokepoint) and `lib.rs` (the `mod`
    ///      declaration) — so the module cannot grow a caller elsewhere.
    /// Needles are assembled from SPLIT literals (never contiguous in this test's
    /// own source) so this file cannot self-match its own scan.
    #[test]
    fn raw_ss_write_primitives_and_module_confined_to_secrets_and_lib() {
        use std::path::{Path, PathBuf};

        let core_manifest = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        let src_tauri_root = core_manifest
            .parent()
            .expect("vct-launcher-core has a parent (src-tauri)")
            .to_path_buf();
        let scan_roots = [
            src_tauri_root.join("src"), // app crate
            src_tauri_root.join("vct-launcher-core").join("src"),
            src_tauri_root.join("vct-hub").join("src"),
        ];

        fn collect_rs_files(dir: &Path, out: &mut Vec<PathBuf>) {
            let entries = match std::fs::read_dir(dir) {
                Ok(e) => e,
                Err(_) => return,
            };
            for entry in entries.flatten() {
                let path = entry.path();
                if path.is_dir() {
                    collect_rs_files(&path, out);
                } else if path.extension().and_then(|e| e.to_str()) == Some("rs") {
                    out.push(path);
                }
            }
        }
        fn code_before_line_comment(line: &str) -> &str {
            match line.find("//") {
                Some(idx) => &line[..idx],
                None => line,
            }
        }

        let mut files: Vec<PathBuf> = Vec::new();
        for root in &scan_roots {
            collect_rs_files(root, &mut files);
        }
        assert!(
            files.len() > 50,
            "source scan found only {} .rs files — the scan roots are wrong ({:?})",
            files.len(),
            scan_roots
        );

        // Needles assembled from split literals so this test's own source never
        // matches them. `set_secret_needle` = ".set_secret(" ; `create_item_needle`
        // = "create_item(" ; `module_needle` = "secrets_ss_connection::".
        let set_secret_needle = String::from(".set_") + "secret(";
        let create_item_needle = String::from("create_") + "item(";
        let module_needle = String::from("secrets_ss_") + "connection::";

        // The one file allowed to contain the raw dbus write primitives.
        const WRITE_ALLOWED: &str = "secrets_ss_connection.rs";
        // The only two files allowed to reference the module path.
        const MODULE_ALLOWED: [&str; 2] = ["secrets.rs", "lib.rs"];

        let mut write_offenders: Vec<String> = Vec::new();
        let mut module_offenders: Vec<String> = Vec::new();
        let mut saw_write_allowed = false;
        let mut saw_module_ref = false;
        for path in &files {
            let name = path.file_name().and_then(|n| n.to_str()).unwrap_or("");
            let text = match std::fs::read_to_string(path) {
                Ok(t) => t,
                Err(_) => continue,
            };
            let has_raw_write = text.lines().any(|line| {
                let code = code_before_line_comment(line);
                code.contains(set_secret_needle.as_str())
                    || code.contains(create_item_needle.as_str())
            });
            if has_raw_write {
                if name == WRITE_ALLOWED {
                    saw_write_allowed = true;
                } else {
                    write_offenders.push(path.display().to_string());
                }
            }
            let has_module_ref = text
                .lines()
                .any(|line| code_before_line_comment(line).contains(module_needle.as_str()));
            if has_module_ref {
                saw_module_ref = true;
                if !MODULE_ALLOWED.contains(&name) {
                    module_offenders.push(path.display().to_string());
                }
            }
        }

        assert!(
            saw_write_allowed,
            "expected the raw dbus write primitive in {WRITE_ALLOWED} (the Linux \
             persistent-connection writer's own site) — scan may be reading the \
             wrong tree"
        );
        assert!(
            write_offenders.is_empty(),
            "raw dbus keychain write primitive (the persistent-connection \
             item-set / collection-create-item calls) found OUTSIDE \
             {WRITE_ALLOWED} — every production write must go through the guarded \
             `secrets::set` chokepoint, not a bare persistent-connection \
             primitive. Offending files:\n  {}",
            write_offenders.join("\n  ")
        );
        assert!(
            saw_module_ref,
            "expected `secrets_ss_connection::` to be referenced from \
             `secrets.rs` — scan may be reading the wrong tree"
        );
        assert!(
            module_offenders.is_empty(),
            "`secrets_ss_connection::` referenced OUTSIDE {MODULE_ALLOWED:?} — the \
             persistent-connection module is `pub(crate)` and must only be reached \
             from the guarded `secrets` chokepoint (its `lib.rs` `mod` decl \
             aside). Offending files:\n  {}",
            module_offenders.join("\n  ")
        );
    }

    // ─── v0.2.82 WP-4a (G5): lock-state honesty + cross-process pacing ────────

    /// T18 — the headline. A `Background` read against a FAKE-LOCKED store
    /// returns `KeychainError::Locked` WITHOUT reaching the keychain-access
    /// stage — proven by the construction-counting seam staying at 0. The
    /// SAME fake lock under `Interactive` PROCEEDS (skips the probe), reaching
    /// the access stage (count increments) and resolving via the mock.
    ///
    /// FAIL-ON-BASE: base has no `CallContext` / no probe — a background read
    /// would construct an Entry (or hit the mock) regardless of lock state, so
    /// `Locked` is unreachable there. This test does not compile on base
    /// (the API doesn't exist), which IS the fail-on-base proof for the new
    /// surface; the behavioural fail-on-base is demonstrated in the throwaway
    /// base worktree run recorded in the WP-4a report.
    #[test]
    fn background_read_on_locked_store_short_circuits_without_entry() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _g = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        // Seed a value so a proceeding read would find something.
        set(scope, "mod", "k", "v").unwrap();

        // ACT: fake the store LOCKED, do a Background read.
        ENTRY_CONSTRUCTION_COUNT.store(0, std::sync::atomic::Ordering::SeqCst);
        let _probe = TestProbeGuard::new(Some(true)); // locked
        let bg = get_with_context(scope, "mod", "k", CallContext::Background);
        assert_eq!(
            bg,
            Err(KeychainError::Locked),
            "background read on a locked store must return Locked"
        );
        assert_eq!(
            ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst),
            0,
            "a locked Background read must NOT reach the keychain-access stage \
             (no Entry construction / no mock hit)"
        );

        // LEAVE-ALONE: Interactive with the SAME fake lock proceeds — it does
        // not probe, reaches the access stage (count increments), resolves via
        // the mock.
        let inter = get_with_context(scope, "mod", "k", CallContext::Interactive);
        assert_eq!(inter, Ok(Some("v".to_string())));
        assert_eq!(
            ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst),
            1,
            "an Interactive read proceeds to the access stage exactly once"
        );
    }

    /// A Background read where the probe reports UNLOCKED proceeds normally.
    #[test]
    fn background_read_on_unlocked_store_proceeds() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _g = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        set(scope, "mod", "k2", "v2").unwrap();
        let _probe = TestProbeGuard::new(Some(false)); // unlocked
        assert_eq!(
            get_with_context(scope, "mod", "k2", CallContext::Background),
            Ok(Some("v2".to_string())),
        );
    }

    /// A Background read where the probe is INDETERMINATE (UNKNOWN → None)
    /// proceeds — we cannot be stricter without breaking non-SecretService
    /// setups.
    #[test]
    fn background_read_on_unknown_probe_proceeds() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _g = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        set(scope, "mod", "k3", "v3").unwrap();
        let _probe = TestProbeGuard::new(None); // UNKNOWN
        assert_eq!(
            get_with_context(scope, "mod", "k3", CallContext::Background),
            Ok(Some("v3".to_string())),
        );
    }

    /// `is_set_with_context` under a locked Background probe returns
    /// `Err(Locked)` — NOT `Ok(false)`. A locked store cannot honestly claim a
    /// key is absent (that would be a silent downgrade).
    #[test]
    fn background_is_set_on_locked_store_is_locked_not_false() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _g = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        let _probe = TestProbeGuard::new(Some(true));
        assert_eq!(
            is_set_with_context(scope, "mod", "absent", CallContext::Background),
            Err(KeychainError::Locked),
        );
    }

    /// v0.2.91 (WP-D item 3) HERMETICITY PIN — ACT half: with the mock
    /// keychain active and NO explicit probe override, a `Background` read
    /// must resolve from the mock regardless of the HOST's Secret-Service
    /// lock state. Pre-fix this test's outcome depended on the developer's
    /// login keyring: a LOCKED keyring made the probe answer `Some(true)`
    /// and the read returned `Err(Locked)` before the mock was consulted
    /// (that is what red-ed four `db::secret_active` resolver tests
    /// locally while CI's ephemeral keyring hid it).
    ///
    /// FAIL-ON-REVERT: drop the `mock_is_active()` short-circuit in
    /// `probe_default_collection_locked` and this test goes back to
    /// answering with whatever the host keyring happens to be.
    #[test]
    fn mock_active_makes_background_read_independent_of_host_keyring() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _g = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        set(scope, "mod", "hermetic", "hv").unwrap();
        // No TestProbeGuard here on purpose — the ambient host is the
        // variable this pin removes.
        assert_eq!(
            get_with_context(scope, "mod", "hermetic", CallContext::Background),
            Ok(Some("hv".to_string())),
            "a mocked Background read must not consult the host keychain's \
             lock state",
        );
        #[cfg(target_os = "linux")]
        assert_eq!(
            probe_default_collection_locked(),
            Some(false),
            "with the mock active the mock IS the store, and it is never locked",
        );
    }

    /// v0.2.91 (WP-D item 3) HERMETICITY PIN — LEAVE-ALONE half: an
    /// EXPLICIT `TestProbeGuard` override still wins over the mock
    /// short-circuit, so tests that deliberately force a LOCKED store
    /// while mocking the keychain keep asserting exactly what they assert.
    #[test]
    fn explicit_probe_override_still_wins_over_mock_short_circuit() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _g = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        set(scope, "mod", "forced", "fv").unwrap();
        let _probe = TestProbeGuard::new(Some(true));
        assert_eq!(
            get_with_context(scope, "mod", "forced", CallContext::Background),
            Err(KeychainError::Locked),
            "an explicit forced-locked override must not be masked by the \
             mock short-circuit",
        );
    }

    /// Back-compat: the un-suffixed `get` behaves as `Interactive` — it does
    /// NOT probe, so a fake-locked store still resolves via the mock.
    #[test]
    fn plain_get_is_interactive_and_ignores_lock_probe() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _g = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        set(scope, "mod", "bc", "bcv").unwrap();
        let _probe = TestProbeGuard::new(Some(true)); // locked, but Interactive ignores it
        assert_eq!(get(scope, "mod", "bc").unwrap().as_deref(), Some("bcv"));
    }

    /// `KeychainError::Locked` renders an honest, actionable message; the
    /// `Other` variant carries its detail verbatim.
    #[test]
    fn keychain_error_display_is_honest() {
        let rendered = KeychainError::Locked.to_string();
        assert!(rendered.contains("keychain is locked"));
        assert!(
            rendered.contains(KEYCHAIN_LOCKED_REMEDY),
            "the error must carry both platform remedies: {rendered}"
        );
        assert_eq!(KeychainError::Other("boom".into()).to_string(), "boom");
    }

    /// T22 — `is_transient` matrix pin, extended for the G5c invariant:
    /// `NoStorageAccess` (where keyring maps a dismissed unlock Prompt) is
    /// NON-transient, so the PlatformFailure retry path can NEVER be reached by
    /// a locked/prompt-dismissed store — no retry can re-pop the dialog.
    #[test]
    fn is_transient_no_storage_access_is_not_retried_g5c() {
        let nsa: Box<dyn std::error::Error + Send + Sync> =
            "store locked / prompt dismissed".into();
        assert!(
            !is_transient(&keyring::Error::NoStorageAccess(nsa)),
            "NoStorageAccess (dismissed-prompt / locked) must be NON-transient \
             so no retry re-pops the unlock dialog (G5c)"
        );
        let pf: Box<dyn std::error::Error + Send + Sync> = "daemon hiccup".into();
        assert!(
            is_transient(&keyring::Error::PlatformFailure(pf)),
            "only PlatformFailure is transient"
        );
        assert!(!is_transient(&keyring::Error::NoEntry));
    }

    /// K-2: the interactive unlock waits on a human, so it must NOT hold the
    /// cross-process pace flock. While the fake prompt is parked, a sibling
    /// reader (a separate open file description, exactly like another process)
    /// must acquire the flock promptly instead of waiting for its deadline.
    /// The forced post-action probe keeps the test hermetic.
    #[cfg(all(target_os = "linux", unix))]
    #[test]
    fn interactive_unlock_does_not_hold_the_cross_process_pace_lock() {
        use crate::secrets_worker::{TestPacePathGuard, TestSpacingGuard};

        let _serialize = test_serialize::keychain_serialize_lock();
        let _probe = TestProbeGuard::new(Some(true));
        let dir = tempfile::tempdir().expect("tempdir");
        let pace = TestPacePathGuard::new(dir.path().join("keyring.pace"));
        let _spacing = TestSpacingGuard::new(std::time::Duration::ZERO);
        let deadline = std::time::Duration::from_secs(1);
        let _deadline = cross_process_pace::TestPaceDeadlineGuard::new(deadline);
        let (prompt_started_tx, prompt_started_rx) = std::sync::mpsc::channel();
        let (release_prompt_tx, release_prompt_rx) = std::sync::mpsc::channel();

        let unlock = std::thread::spawn(move || {
            run_interactive_secret_service_unlock(move || {
                prompt_started_tx.send(()).expect("fake prompt started");
                release_prompt_rx
                    .recv_timeout(std::time::Duration::from_secs(5))
                    .expect("test releases the fake prompt");
                Ok(())
            })
        });
        prompt_started_rx
            .recv_timeout(std::time::Duration::from_secs(5))
            .expect("unlock reaches the fake prompt");

        let reader = std::thread::spawn(|| {
            let start = std::time::Instant::now();
            with_cross_process_pace(|| ());
            start.elapsed()
        });
        let reader_elapsed = reader.join().expect("reader joins");

        // Always release and join before asserting, so a regression cannot
        // leave the worker parked after the test has failed.
        release_prompt_tx.send(()).expect("release fake prompt");
        let post_lock = unlock.join().expect("unlock joins");
        assert_eq!(post_lock.expect("fake unlock succeeds"), Some(true));
        assert!(
            reader_elapsed < deadline,
            "a sibling reader waited {reader_elapsed:?} behind the human prompt"
        );
        assert_eq!(
            pace.warn_count(),
            0,
            "the sibling reader must acquire normally, not degrade after contention"
        );
    }

    /// PROMPT-TIMEOUT SEMANTICS (the second half of the P0 fix). When the
    /// shared Secret-Service connection's `SHARED_MAX_PROMPT_TIMEOUT_SECS`
    /// expires, dbus-secret-service returns `Error::Prompt`, which
    /// `secrets_ss_connection::classify` maps to `Permanent` (pinned by that
    /// module's `classify_matches_keyring_decode_error_split`). This test pins
    /// the REST of the production chain: that a `Permanent` reaches the caller
    /// as a clean, NON-transient failure attempted EXACTLY ONCE — so an expired
    /// prompt frees the keychain worker instead of parking it, and no retry
    /// re-pops the dialog the user just failed to answer.
    ///
    /// RED-PROOF: map `SsOpError::Permanent` to `PlatformFailure` in
    /// `ss_error_to_keyring` and the attempt count becomes 4.
    #[cfg(target_os = "linux")]
    #[test]
    fn expired_unlock_prompt_fails_once_and_never_re_prompts() {
        use crate::secrets_ss_connection::SsOpError;
        let _sp = TestSpacingGuard::new(std::time::Duration::from_millis(1));

        let mapped =
            ss_error_to_keyring(SsOpError::Permanent("unlock prompt was dismissed".into()));
        assert!(
            matches!(mapped, keyring::Error::NoStorageAccess(_)),
            "an expired/dismissed prompt is a storage-access failure, not a \
             daemon hiccup"
        );
        assert!(
            !is_transient(&mapped),
            "it must be classified NON-transient so the retry loop leaves it alone"
        );

        let mut attempts = 0u32;
        let out: keyring::Result<()> = retry_with_backoff(|| {
            attempts += 1;
            Err(ss_error_to_keyring(SsOpError::Permanent(
                "unlock prompt was dismissed".into(),
            )))
        });
        assert!(out.is_err(), "the op fails rather than hanging");
        assert_eq!(
            attempts, 1,
            "an expired unlock prompt must fail the op ONCE — retrying would \
             re-raise the dialog and re-park the worker for another full \
             prompt timeout"
        );
    }

    /// v0.2.102 W6-KC (replaces the v0.2.83 T-1 pin, which asserted the
    /// opposite): a keychain test holding `keychain_serialize_lock()` NEVER
    /// holds the production `keyring.pace` flock, so a running hub or launcher
    /// is never made to wait on a test (the 2026-10-13 stall: the hub waited up
    /// to 30s for the flock a test held for its whole duration, and answered
    /// its callers "keychain busy" after 10s).
    ///
    /// Proved three ways while the guard is held: (a) this process's keychain
    /// ops resolve the TEST pace file; (b) the wrapper `secrets::set/get/delete`
    /// run on the worker (`with_cross_process_pace`) runs and stamps that test
    /// file — pacing is kept, per op, not skipped; (c) Linux: the kernel's lock
    /// table (`/proc/locks`) shows NO flock on the production file held by this
    /// process. Red on the T-1 code: (c) finds this process's pid on it.
    ///
    /// (c) reads the lock table instead of contending for the flock, because a
    /// contention probe cannot tell WHO holds it: on a machine whose live hub is
    /// itself mid-keychain-op (or wedged on one — observed while writing this
    /// test), a probe would blame the test for the hub's own hold. It inspects
    /// the production file as this test's environment resolves it — the file a
    /// live hub locks — without opening or locking it.
    #[cfg(unix)]
    #[test]
    fn keychain_serialize_lock_never_holds_the_production_pace_lock() {
        let _guard = test_serialize::keychain_serialize_lock();

        // (a) the redirect is in force.
        let test_file = cross_process_pace::test_baton_pace_file_path();
        let production = cross_process_pace::production_pace_file_path();
        assert_ne!(
            test_file, production,
            "the test pace file must not be the production one"
        );
        assert_eq!(
            cross_process_pace::pace_file_path(),
            test_file,
            "while a keychain test holds the baton, keychain ops pace on the test file"
        );

        // (b) a nested paced op runs and stamps the TEST file.
        let before = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let mut ran = false;
        with_cross_process_pace(|| ran = true);
        assert!(ran, "the paced op must run under the held guard");
        let stamp = std::fs::read_to_string(&test_file)
            .ok()
            .and_then(|s| s.trim().parse::<u128>().ok());
        assert!(
            matches!(stamp, Some(t) if t >= before),
            "the op's completion stamp must land in the test pace file {test_file:?}; got {stamp:?}"
        );

        // (c) no flock on the production file belongs to this process.
        #[cfg(target_os = "linux")]
        {
            use std::os::unix::fs::MetadataExt;
            let Ok(meta) = std::fs::metadata(&production) else {
                return; // absent: nothing can hold a lock on it
            };
            let me = std::process::id();
            let holders = flock_holder_pids(meta.dev(), meta.ino());
            assert!(
                !holders.contains(&me),
                "this process (pid {me}) holds the production pace flock {production:?} while a \
                 keychain test holds its guard — a live hub would stall on it (holders: {holders:?})"
            );
        }
    }

    /// Pids holding a granted FLOCK on device `dev` + inode `ino`, from
    /// `/proc/locks` (`<n>: FLOCK  ADVISORY  WRITE <pid> <maj>:<min>:<ino> 0
    /// EOF`; blocked waiters are `<n>: -> FLOCK …` lines and are not
    /// holders). BOTH the device (maj:min) and the inode must match:
    /// inode numbers are unique only per-filesystem, so an inode-only
    /// match can blame an unrelated lock on a file with the same inode on
    /// another device (W6-KC R3, K3).
    #[cfg(target_os = "linux")]
    fn flock_holder_pids(dev: u64, ino: u64) -> Vec<u32> {
        // `libc::major` / `minor` are safe `const fn`s (pure bit arithmetic
        // on a dev_t) — no `unsafe` block needed.
        let (want_maj, want_min) = (
            libc::major(dev as libc::dev_t),
            libc::minor(dev as libc::dev_t),
        );
        let table = std::fs::read_to_string("/proc/locks").expect("read /proc/locks");
        table
            .lines()
            .filter_map(|line| {
                let f: Vec<&str> = line.split_whitespace().collect();
                if f.len() < 6 || f[1] != "FLOCK" {
                    return None;
                }
                let id: Vec<&str> = f[5].split(':').collect();
                if id.len() != 3 {
                    return None;
                }
                let (Ok(line_maj), Ok(line_min), Ok(line_ino)) = (
                    id[0].parse::<u32>(),
                    id[1].parse::<u32>(),
                    id[2].parse::<u64>(),
                ) else {
                    return None;
                };
                if line_maj == want_maj && line_min == want_min && line_ino == ino {
                    f[4].parse().ok()
                } else {
                    None
                }
            })
            .collect()
    }

    /// v0.2.102 W6-KC: production code keeps the production lock. With no test
    /// layer installed, the pace file resolves to `$VCT_STATE_DIR/keyring.pace`
    /// when that is set and to `~/.vct/keyring.pace` otherwise — the one file
    /// every shipped VCO process paces on (a release build has no test layer
    /// to install: `pace_file_path` compiles to `production_pace_file_path`).
    /// Also pins the layer order: an explicit test pin beats the keychain-test
    /// baton, which beats production.
    ///
    /// Uses the pure resolver so another thread's baton cannot race the "no
    /// layer installed" case. Takes the keychain baton before the env lock —
    /// the workspace's established order.
    #[cfg(unix)]
    #[test]
    fn production_pace_lock_resolves_to_vct_root_keyring_pace() {
        use cross_process_pace::{production_pace_file_path, resolve_pace_file_path};

        let _guard = test_serialize::keychain_serialize_lock();
        {
            let sd = crate::test_env::state_dir_guard();
            let want = sd.path().join("keyring.pace");
            assert_eq!(production_pace_file_path(), want);
            assert_eq!(
                resolve_pace_file_path(None, None),
                want,
                "no test layer → production"
            );

            let pin = std::path::PathBuf::from("/tmp/pin.pace");
            let baton = std::path::PathBuf::from("/tmp/baton.pace");
            assert_eq!(resolve_pace_file_path(None, Some(baton.clone())), baton);
            assert_eq!(resolve_pace_file_path(Some(pin.clone()), Some(baton)), pin);
        }
        {
            let home = tempfile::tempdir().expect("tempdir");
            let home_str = home.path().to_str().expect("utf-8 temp path");
            // The test home is what steers `vct_root_dir`'s fallback on
            // every OS (v0.2.112); `HOME` stays for what reads it directly.
            let _env = crate::test_env::env_guard(&[
                ("VCT_STATE_DIR", None),
                ("HOME", Some(home_str)),
                (crate::test_env::TEST_HOME_ENV, Some(home_str)),
            ]);
            let want = home.path().join(".vct").join("keyring.pace");
            assert_eq!(production_pace_file_path(), want);
            assert_eq!(
                resolve_pace_file_path(None, None),
                want,
                "no test layer → ~/.vct/keyring.pace"
            );
        }
    }

    /// The Linux lock probe, run for real against whatever Secret-Service (if
    /// any) is on the test host, must NEVER panic and must return one of the
    /// three documented states. Ignored in headless CI (no D-Bus session);
    /// run locally with `--ignored` for a live check.
    #[cfg(target_os = "linux")]
    #[test]
    #[ignore = "requires a live D-Bus session bus; run locally with --ignored"]
    fn live_lock_probe_returns_a_tristate() {
        let _lock = test_serialize::keychain_serialize_lock();
        // No override → the real D-Bus probe. Must be Some(true)/Some(false)/None.
        let r = probe_default_collection_locked();
        assert!(
            matches!(r, Some(true) | Some(false) | None),
            "probe returned an impossible value: {r:?}"
        );
    }

    // ─── v0.2.84 (D8.2): SecretReadSession memo tests ─────────────────────────

    /// Dedupe: the SAME (scope, module_id, key) requested twice inside one
    /// session performs exactly ONE underlying keychain read (Entry
    /// construction). The second read is served from the memo — proven by the
    /// entry-construction counter staying flat across the second call.
    #[test]
    fn session_dedupes_repeated_reads_one_underlying_read() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _mock = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        set(scope, "mod", "k1", "v1").unwrap();

        let session = SecretReadSession::new();
        // Counter baseline AFTER opening the session (the set above and any
        // prior activity are excluded).
        let base = ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst);

        let first = get(scope, "mod", "k1").unwrap();
        assert_eq!(first.as_deref(), Some("v1"));
        let after_first = ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst);
        assert_eq!(
            after_first - base,
            1,
            "first read in a session must perform exactly one underlying read"
        );

        let second = get(scope, "mod", "k1").unwrap();
        assert_eq!(second.as_deref(), Some("v1"));
        let after_second = ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst);
        assert_eq!(
            after_second, after_first,
            "second read of the same key in one session must be served from the \
             memo (zero additional underlying reads)"
        );
        assert_eq!(SecretReadSession::memoized_len(), Some(1));
        drop(session);
    }

    /// A genuine key-not-present MISS is also memoized: two reads of a missing
    /// key perform one underlying read, and both return `Ok(None)`.
    #[test]
    fn session_memoizes_genuine_miss() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _mock = for_tests::MockGuard::new();
        let scope = SecretScope::Global;

        let _session = SecretReadSession::new();
        let base = ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst);
        assert_eq!(get(scope, "mod", "absent").unwrap(), None);
        assert_eq!(get(scope, "mod", "absent").unwrap(), None);
        let delta = ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst) - base;
        assert_eq!(delta, 1, "a memoized miss reads the keychain exactly once");
    }

    /// Generation bump: a `set` DURING an active session invalidates the memo,
    /// so the NEXT read of that key hits the keychain again and sees the new
    /// value (write-through honesty).
    #[test]
    fn session_set_bumps_generation_and_invalidates_memo() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _mock = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        set(scope, "mod", "k1", "v1").unwrap();

        let _session = SecretReadSession::new();
        assert_eq!(get(scope, "mod", "k1").unwrap().as_deref(), Some("v1"));

        // Rotate the value mid-session — this must bump the generation and make
        // the cached "v1" stale.
        set(scope, "mod", "k1", "v2").unwrap();

        let base = ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst);
        let after = get(scope, "mod", "k1").unwrap();
        let delta = ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst) - base;
        assert_eq!(
            after.as_deref(),
            Some("v2"),
            "post-write read must see the rotated value, not the stale memo"
        );
        assert_eq!(
            delta, 1,
            "the stale memo entry must force a fresh underlying read after a set"
        );
    }

    /// A `delete` mid-session likewise bumps the generation; the next read
    /// re-hits the keychain and now observes the miss.
    #[test]
    fn session_delete_bumps_generation_and_invalidates_memo() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _mock = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        set(scope, "mod", "k1", "v1").unwrap();

        let _session = SecretReadSession::new();
        assert_eq!(get(scope, "mod", "k1").unwrap().as_deref(), Some("v1"));
        delete(scope, "mod", "k1").unwrap();
        assert_eq!(
            get(scope, "mod", "k1").unwrap(),
            None,
            "after a delete the memo is invalidated and the read observes the miss"
        );
    }

    /// v0.2.84 (review F2 — TOCTOU): a concurrent `set` that lands DURING a read
    /// (between the pre-read generation snapshot and the memo store) must
    /// INVALIDATE the entry, so the NEXT read re-hits the keychain and sees the
    /// rotated value — the memo can never serve the value the read observed
    /// *before* the racing write. FAILS WITHOUT THE FIX: if the memo entry were
    /// tagged with the generation read at STORE time, it would capture the
    /// post-bump generation and mask the rotation (the second read would serve
    /// the stale "v1").
    #[test]
    fn session_concurrent_set_mid_read_invalidates_memo_toctou() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _mock = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        set(scope, "mod", "k1", "v1").unwrap();

        let _session = SecretReadSession::new();

        // Arm a one-shot hook that fires INSIDE get_with_context's TOCTOU window
        // (value already read into `outcome`, not yet stored). It rotates the
        // value — a concurrent write landing mid-read — which bumps the
        // generation. The first read still returns the pre-write "v1" (it was
        // captured before the hook fired), but the memo entry must be tagged
        // with the PRE-read generation, so it is stale immediately.
        for_tests::set_mid_read_hook(Box::new(|| {
            set(SecretScope::Global, "mod", "k1", "v2").unwrap();
        }));

        // First read: returns the value observed at read time ("v1"), then the
        // hook rotates to "v2" before the store commits.
        let first = get(scope, "mod", "k1").unwrap();
        assert_eq!(
            first.as_deref(),
            Some("v1"),
            "the read captured the pre-write value (hook fires after the read)"
        );

        // The memo entry, tagged with the PRE-read generation, is now stale
        // (the hook bumped the generation). The next read MUST re-hit the
        // keychain and observe the rotated value.
        let base = ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst);
        let second = get(scope, "mod", "k1").unwrap();
        let delta = ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst) - base;
        assert_eq!(
            second.as_deref(),
            Some("v2"),
            "a write that raced the read must invalidate the memo — the next \
             read must see the rotated value, not the stale pre-write outcome"
        );
        assert_eq!(
            delta, 1,
            "the stale (pre-read-generation-tagged) entry must force a fresh \
             underlying read after the mid-read write"
        );
    }

    /// F2 companion — the mid-read write need not touch the SAME key. Because the
    /// generation counter is process-wide, a concurrent write to ANY secret
    /// during our read of `k1` bumps it; the pre-read-generation tag then marks
    /// our `k1` entry stale. Proves the invalidation is generation-driven (not
    /// value-diff-driven) and that a racing write to a sibling key does not
    /// silently poison the memo with a value tagged as current.
    #[test]
    fn session_concurrent_sibling_write_mid_read_invalidates_memo() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _mock = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        set(scope, "mod", "k1", "v1").unwrap();

        let _session = SecretReadSession::new();

        // Hook writes a DIFFERENT key mid-read of k1 — still bumps the global
        // generation. k1's value is unchanged, but its memo entry (pre-read gen)
        // must still be invalidated by the generation bump.
        for_tests::set_mid_read_hook(Box::new(|| {
            set(SecretScope::Global, "mod", "sibling", "sv").unwrap();
        }));

        assert_eq!(get(scope, "mod", "k1").unwrap().as_deref(), Some("v1"));

        let base = ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst);
        assert_eq!(get(scope, "mod", "k1").unwrap().as_deref(), Some("v1"));
        let delta = ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst) - base;
        assert_eq!(
            delta, 1,
            "a generation bump from a sibling-key write during the read must \
             invalidate the k1 entry (generation-driven, not value-driven)"
        );
    }

    /// Drop clears the session: after the guard drops, a repeated read of the
    /// same key performs a FRESH underlying read (the memo did not persist).
    /// Also proves a NEW session snapshots the CURRENT generation.
    #[test]
    fn session_drop_clears_memo() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _mock = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        set(scope, "mod", "k1", "v1").unwrap();

        {
            let _session = SecretReadSession::new();
            assert_eq!(get(scope, "mod", "k1").unwrap().as_deref(), Some("v1"));
            assert_eq!(SecretReadSession::memoized_len(), Some(1));
        } // session dropped here

        // No active session → memo helpers report None and reads are un-memoized.
        assert_eq!(SecretReadSession::memoized_len(), None);

        let session2 = SecretReadSession::new();
        let base = ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst);
        assert_eq!(get(scope, "mod", "k1").unwrap().as_deref(), Some("v1"));
        let delta = ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst) - base;
        assert_eq!(
            delta, 1,
            "a fresh session must re-read the keychain (the prior session's memo \
             did not survive its Drop)"
        );
        drop(session2);
    }

    /// Outside any session, reads are NEVER memoized: two consecutive reads of
    /// the same key each perform an underlying read (pre-v0.2.84 behaviour).
    #[test]
    fn no_session_means_no_memoization() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _mock = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        set(scope, "mod", "k1", "v1").unwrap();
        // No SecretReadSession in scope.
        let base = ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst);
        assert_eq!(get(scope, "mod", "k1").unwrap().as_deref(), Some("v1"));
        assert_eq!(get(scope, "mod", "k1").unwrap().as_deref(), Some("v1"));
        let delta = ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst) - base;
        assert_eq!(delta, 2, "without a session, each read hits the keychain");
    }

    /// Nesting: an inner session gets a fresh memo and restores the outer one on
    /// drop — the outer memo is not corrupted.
    #[test]
    fn session_nesting_restores_outer() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _mock = for_tests::MockGuard::new();
        let scope = SecretScope::Global;
        set(scope, "mod", "outer", "vo").unwrap();

        let _outer = SecretReadSession::new();
        assert_eq!(get(scope, "mod", "outer").unwrap().as_deref(), Some("vo"));
        assert_eq!(SecretReadSession::memoized_len(), Some(1));
        {
            let _inner = SecretReadSession::new();
            // Fresh memo for the inner scope.
            assert_eq!(SecretReadSession::memoized_len(), Some(0));
            assert_eq!(get(scope, "mod", "outer").unwrap().as_deref(), Some("vo"));
            assert_eq!(SecretReadSession::memoized_len(), Some(1));
        }
        // Outer memo restored intact (still has its single entry).
        assert_eq!(SecretReadSession::memoized_len(), Some(1));
    }

    /// A3 (non-root + per-project): the memo is keyed by the FULL
    /// `(service, key)` tuple, so within one session two DIFFERENT per-project
    /// scopes (distinct project ids, e.g. non-root projects) that share a key
    /// NAME do NOT collide — each resolves to its own value with its own single
    /// underlying read. Guards against a memo keyed on the bare key name (which
    /// would bleed one project's secret into another).
    #[test]
    fn session_keys_on_full_scope_no_cross_project_collision() {
        let _lock = test_serialize::keychain_serialize_lock();
        let _mock = for_tests::MockGuard::new();
        // Two distinct NON-ROOT per-project scopes, same key name.
        let scope_a = SecretScope::PerProject {
            project_id: "non-root-proj-a",
        };
        let scope_b = SecretScope::PerProject {
            project_id: "non-root-proj-b",
        };
        set(scope_a, "user", "TOKEN", "value-A").unwrap();
        set(scope_b, "user", "TOKEN", "value-B").unwrap();

        let _session = SecretReadSession::new();
        // First reads: two distinct tuples → two underlying reads, correct values.
        assert_eq!(
            get(scope_a, "user", "TOKEN").unwrap().as_deref(),
            Some("value-A")
        );
        assert_eq!(
            get(scope_b, "user", "TOKEN").unwrap().as_deref(),
            Some("value-B")
        );
        assert_eq!(
            SecretReadSession::memoized_len(),
            Some(2),
            "distinct per-project scopes must occupy distinct memo slots"
        );

        // Repeat reads: served from memo, each still its OWN value (no bleed).
        let base = ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst);
        assert_eq!(
            get(scope_a, "user", "TOKEN").unwrap().as_deref(),
            Some("value-A")
        );
        assert_eq!(
            get(scope_b, "user", "TOKEN").unwrap().as_deref(),
            Some("value-B")
        );
        let delta = ENTRY_CONSTRUCTION_COUNT.load(std::sync::atomic::Ordering::SeqCst) - base;
        assert_eq!(
            delta, 0,
            "both repeat reads must be memo hits (zero new reads)"
        );
    }

    /// STRUCTURAL never-persist pin (D8.2 hard invariant): the session module
    /// stores secret values ONLY inside the thread-local `SECRET_SESSION`
    /// `SessionState` — never in a file, never in a value-bearing `static`. This
    /// pin greps the SOURCE of this module so a future edit that persists the
    /// memo (a file write, or a `static` value store) trips it. It complements
    /// the behavioural Drop-clears test above with a source-shape guarantee.
    #[test]
    fn session_is_memory_only_no_persistence() {
        let src = include_str!("secrets.rs");

        // Analyse ONLY the session region between two source sentinels, so this
        // test's own body (which necessarily names the forbidden tokens) is
        // excluded from every scan. The region spans the `struct SessionState`
        // declaration through the end-of-session marker; every session helper
        // (memo lookup/store, the `SecretReadSession` RAII guard, the
        // thread_local slot) lives inside it.
        let start = src
            .find("struct SessionState")
            .expect("SessionState marker present");
        let end = src
            .find("// v0.2.72 (P9) rationale")
            .expect("end-of-session-region marker present");
        assert!(end > start, "session region markers must be ordered");
        let session_region = &src[start..end];

        // Guard 1: the session memo store must be a THREAD-LOCAL, not a plain
        // cross-thread `static`. The only `SECRET_SESSION:` declaration in the
        // region must sit INSIDE a `thread_local!` block (a plain module-level
        // `static SECRET_SESSION: RefCell<…>` wouldn't even compile — RefCell is
        // !Sync — but the source pin documents the intent explicitly). Needle
        // assembled from SPLIT literals so this test's own body can't match the
        // scan (mirrors the P9 guard idiom).
        let tl_idx = session_region
            .find("thread_local!")
            .expect("the session memo must live in a thread_local! block");
        let decl_needle = String::from("SECRET_SESSION") + ":";
        let decl_idx = session_region
            .find(decl_needle.as_str())
            .expect("SECRET_SESSION slot must be declared in the region");
        assert!(
            tl_idx < decl_idx,
            "SECRET_SESSION must be declared INSIDE the thread_local! block \
             (a plain cross-thread `static` would outlive the request and cross \
             threads — forbidden)"
        );

        // Guard 2: no file-write / filesystem API is used anywhere in the
        // SESSION machinery. The pace file legitimately writes a TIMESTAMP (not
        // a secret) but that lives OUTSIDE this region; the session helpers must
        // touch no filesystem — a secret memo is MEMORY-ONLY.
        for forbidden in [
            "std::fs::",
            "File::",
            "OpenOptions",
            "write!(",
            "fs::write",
            ".flush()",
        ] {
            assert!(
                !session_region.contains(forbidden),
                "session region must not perform filesystem I/O; found {forbidden:?} \
                 — a secret memo must be MEMORY-ONLY (D8.2)"
            );
        }

        // Guard 3: the generation counter exists (write-through invalidation is
        // wired) and set/delete bump it. Split-literal needle so the assert text
        // itself can't satisfy the whole-file scan.
        let gen_static_needle = String::from("static ") + "SECRET_GENERATION";
        assert!(
            src.contains(gen_static_needle.as_str()) && src.contains("fn bump_secret_generation"),
            "the write-through generation counter must exist and be bumped"
        );
    }

    // ─── v0.2.102 R1 (owner 2026-10-07): short cross-request value cache ──────
    //
    // W6-P: hermetic. The test mock is the store (no OS keychain, no D-Bus),
    // and the cache sits ABOVE the store switch in `get_with_context`, so
    // these tests drive the production cache code. Under the mock the cache is
    // off unless a TTL is pinned, so every test pins one; the "did this read
    // reach the store?" probe is `for_tests::mock_read_count()`.

    /// The TTL the cache tests pin: the production default.
    fn default_cache_ttl() -> TestValueCacheTtlGuard {
        TestValueCacheTtlGuard::new(std::time::Duration::from_secs(
            SECRET_VALUE_CACHE_TTL_SECS_DEFAULT,
        ))
    }

    /// WITHIN the TTL a second Background read of the same key must not touch
    /// the store at all.
    #[test]
    fn value_cache_second_read_within_ttl_skips_the_store() {
        let _mock = for_tests::MockGuard::new();
        let _ttl = default_cache_ttl();
        let scope = SecretScope::PerProject {
            project_id: "p-r1cache",
        };
        set(scope, "r1mod", "K", "v1").unwrap();
        let base = for_tests::mock_read_count();
        let first = get_with_context(scope, "r1mod", "K", CallContext::Background).unwrap();
        assert_eq!(first.as_deref(), Some("v1"));
        let after_first = for_tests::mock_read_count();
        assert_eq!(
            after_first,
            base + 1,
            "precondition: the first read hit the store"
        );
        let second = get_with_context(scope, "r1mod", "K", CallContext::Background).unwrap();
        assert_eq!(second.as_deref(), Some("v1"));
        assert_eq!(
            for_tests::mock_read_count(),
            after_first,
            "a read within the TTL must be served from the value cache — no store read"
        );
    }

    /// The cache serves Background reads only: an Interactive read always
    /// reaches the store, even with a fresh cached value present.
    #[test]
    fn value_cache_never_serves_an_interactive_read() {
        let _mock = for_tests::MockGuard::new();
        let _ttl = default_cache_ttl();
        let scope = SecretScope::PerProject {
            project_id: "p-r1cache",
        };
        set(scope, "r1mod", "K", "v1").unwrap();
        get_with_context(scope, "r1mod", "K", CallContext::Background).unwrap();
        let after_bg = for_tests::mock_read_count();
        assert_eq!(
            get_with_context(scope, "r1mod", "K", CallContext::Interactive)
                .unwrap()
                .as_deref(),
            Some("v1")
        );
        assert_eq!(
            for_tests::mock_read_count(),
            after_bg + 1,
            "an Interactive read must reach the store"
        );
    }

    /// AFTER the TTL the next read refetches (same value, fresh store read).
    #[test]
    fn value_cache_refetches_after_the_ttl_expires() {
        let _mock = for_tests::MockGuard::new();
        let _ttl = TestValueCacheTtlGuard::new(std::time::Duration::from_millis(60));
        let scope = SecretScope::PerProject {
            project_id: "p-r1cache",
        };
        set(scope, "r1mod", "K", "v1").unwrap();
        assert_eq!(
            get_with_context(scope, "r1mod", "K", CallContext::Background)
                .unwrap()
                .as_deref(),
            Some("v1")
        );
        let after_first = for_tests::mock_read_count();
        std::thread::sleep(std::time::Duration::from_millis(120));
        assert_eq!(
            get_with_context(scope, "r1mod", "K", CallContext::Background)
                .unwrap()
                .as_deref(),
            Some("v1")
        );
        assert_eq!(
            for_tests::mock_read_count(),
            after_first + 1,
            "an expired entry must be refetched from the store"
        );
    }

    /// A write or a delete of the key drops its entry: the next read sees the
    /// NEW reality, never a stale cached value.
    #[test]
    fn value_cache_write_or_delete_drops_the_entry() {
        let _mock = for_tests::MockGuard::new();
        let _ttl = default_cache_ttl();
        let scope = SecretScope::PerProject {
            project_id: "p-r1cache",
        };
        set(scope, "r1mod", "K", "v1").unwrap();
        assert_eq!(
            get_with_context(scope, "r1mod", "K", CallContext::Background)
                .unwrap()
                .as_deref(),
            Some("v1")
        );
        set(scope, "r1mod", "K", "v2").unwrap();
        assert_eq!(
            get_with_context(scope, "r1mod", "K", CallContext::Background)
                .unwrap()
                .as_deref(),
            Some("v2"),
            "a write must drop the cached entry — the new value must be served"
        );
        delete(scope, "r1mod", "K").unwrap();
        assert_eq!(
            get_with_context(scope, "r1mod", "K", CallContext::Background).unwrap(),
            None,
            "a delete must drop the cached entry — a miss must be observed"
        );
    }

    /// Negative results are never cached: a miss stays a fresh store read.
    #[test]
    fn value_cache_never_caches_a_miss() {
        let _mock = for_tests::MockGuard::new();
        let _ttl = default_cache_ttl();
        let scope = SecretScope::PerProject {
            project_id: "p-r1cache",
        };
        assert_eq!(
            get_with_context(scope, "r1mod", "ABSENT", CallContext::Background).unwrap(),
            None
        );
        let after_first = for_tests::mock_read_count();
        assert_eq!(
            get_with_context(scope, "r1mod", "ABSENT", CallContext::Background).unwrap(),
            None
        );
        assert_eq!(
            for_tests::mock_read_count(),
            after_first + 1,
            "a miss must not be cached — the second read hits the store again"
        );
    }

    /// `VCT_HUB_SECRET_CACHE_SECS=0` (TTL 0) disables the cache entirely.
    #[test]
    fn value_cache_zero_ttl_disables_the_cache() {
        let _mock = for_tests::MockGuard::new();
        let _ttl = TestValueCacheTtlGuard::new(std::time::Duration::from_secs(0));
        let scope = SecretScope::PerProject {
            project_id: "p-r1cache",
        };
        set(scope, "r1mod", "K", "v1").unwrap();
        assert!(get_with_context(scope, "r1mod", "K", CallContext::Background).is_ok());
        let after_first = for_tests::mock_read_count();
        assert_eq!(
            get_with_context(scope, "r1mod", "K", CallContext::Background)
                .unwrap()
                .as_deref(),
            Some("v1")
        );
        assert_eq!(
            for_tests::mock_read_count(),
            after_first + 1,
            "with the TTL at 0 every read must hit the store"
        );
    }

    /// The lock gate stays BEFORE the cache (D8.4 posture): a locked store is
    /// an honest terminal state, never overridden by a cached value — even a
    /// fresh one that is served again the moment the store unlocks.
    #[cfg(target_os = "linux")]
    #[test]
    fn value_cache_serves_nothing_while_the_store_is_locked() {
        let _mock = for_tests::MockGuard::new();
        let _ttl = default_cache_ttl();
        let scope = SecretScope::PerProject {
            project_id: "p-r1cache",
        };
        set(scope, "r1mod", "K", "v1").unwrap();
        assert!(get_with_context(scope, "r1mod", "K", CallContext::Background).is_ok());
        let after_fill = for_tests::mock_read_count();
        {
            let _probe = TestProbeGuard::new(Some(true));
            assert!(
                matches!(
                    get_with_context(scope, "r1mod", "K", CallContext::Background),
                    Err(KeychainError::Locked)
                ),
                "a locked Background read must never be answered from any cache"
            );
        }
        assert_eq!(
            get_with_context(scope, "r1mod", "K", CallContext::Background)
                .unwrap()
                .as_deref(),
            Some("v1")
        );
        assert_eq!(
            for_tests::mock_read_count(),
            after_fill,
            "precondition: the value was cached all along (served after unlock \
             with no store read), so the Locked answer above beat a live entry"
        );
    }

    /// The cache is keyed per store: a value cached from one thread's mock is
    /// never served to a read against a different mock store, and clearing a
    /// mock store drops what it had cached.
    #[test]
    fn value_cache_is_scoped_to_the_store_that_answered() {
        let _mock = for_tests::MockGuard::new();
        let _ttl = default_cache_ttl();
        let scope = SecretScope::PerProject {
            project_id: "p-r1cache",
        };
        set(scope, "r1mod", "K", "v1").unwrap();
        get_with_context(scope, "r1mod", "K", CallContext::Background).unwrap();
        let other = std::thread::spawn(move || {
            let _mock = for_tests::MockGuard::new();
            let _ttl = default_cache_ttl();
            get_with_context(scope, "r1mod", "K", CallContext::Background).unwrap()
        })
        .join()
        .unwrap();
        assert_eq!(
            other, None,
            "another store's cached value must never be served"
        );
        for_tests::clear_mock();
        assert_eq!(
            get_with_context(scope, "r1mod", "K", CallContext::Background).unwrap(),
            None,
            "a cleared store must not keep answering from the value cache"
        );
    }
}
