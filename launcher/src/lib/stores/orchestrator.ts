import { writable, derived } from 'svelte/store';
import {
  EMPTY_INSTALL_LINES,
  foldInstallLines,
  type InstallLinesView,
} from '$lib/install-progress-lines';
import { invoke as tauriInvoke, safeInvoke, listen as tauriListenWrapper } from '$lib/tauri';
// Type-only (erased at build): the run-kind + outcome shapes are declared once,
// in the updater store that owns the ONE update action.
import type { UpdateRunKind, UpdateOutcome } from './updater';

async function tauriListen<T>(event: string, handler: (e: { payload: T }) => void) {
  await tauriListenWrapper<T>(event, handler);
}

// ---------------------------------------------------------------------------
// Types (mirror Rust types)
// ---------------------------------------------------------------------------

export interface SystemDetection {
  os: string;
  arch: string;
  has_nvidia_gpu: boolean;
  gpu_name: string;
  has_apple_silicon: boolean;
  has_docker: boolean;
  has_podman: boolean;
  has_python: boolean;
  python_version: string;
  python_cmd: string;
  has_claude_cli: boolean;
  has_git: boolean;
  has_node: boolean;
}

export interface InstallConfig {
  install_path: string;
  use_gpu: boolean;
  cpu_only: boolean;
  openai_key: string | null;
  container_runtime: string | null;
  skip_containers: boolean;
  /**
   * v0.2.97 (lane Y): ruling-Q1 service adoption choices, each
   * `<weaviate|local_models|code_embed>=<adopt:container:<name>|adopt:url:<url>|vco[:<port>]`,
   * forwarded to install.py as `--service` flags. `null`/absent = no
   * adoption flags (older wizard payloads).
   */
  service_choices?: string[] | null;
}

export interface InstallProgress {
  stage: string;
  /** The step (line 1 of the two-line display). */
  message: string;
  percentage: number;
  error: string | null;
  /** What is happening inside the step now (line 2); absent when nothing said so. */
  detail?: string | null;
}

export interface InstallResult {
  success: boolean;
  install_path: string;
  message: string;
  system: SystemDetection;
}

/**
 * v0.2.16 (W4 / 0.5): three-state update status surfaced by the
 * `UpdateBadge` banner. Mirror of Rust `commands::installer::UpdateStatus`.
 *
 * The banner renders the highest-priority state when more than one flag
 * is true — the order is `updater.ts::pickKind` (the one home; pinned by
 * its tests).
 *
 * Each flag's resolver is `updater.ts::actionForKind` (v0.2.100, AD-1):
 * - remote_ahead   → updater.run('PullFf')    // run_orchestrator_update
 * - install_stale  → updater.run('ApplyOnly') // install.py only, no pull
 * - binary_stale   → updater.runRestart()     // re-exec dist binary
 */
export interface UpdateStatus {
  remote_ahead: boolean;
  install_stale: boolean;
  binary_stale: boolean;
  /** v0.2.51 (Bug A): a prior orchestrator update (pull / merge / rebase —
   *  since v0.2.100 `run_orchestrator_update`) surfaced a conflict modal and the user resolved the conflict outside
   *  the launcher (CLI `git add` + `git commit`) without re-entering the
   *  install flow. Detected via a sentinel file at
   *  `.claude/state/orchestrator-update-resume-needed.json` AND absence of
   *  `.git/MERGE_HEAD`. Highest-priority kind in the UpdateBadge — leaving
   *  this unattended ships a stale install manifest, hook bundle, and
   *  possibly a stale launcher binary.
   *  Optional for backwards-compat with pre-v0.2.51 Rust returns. */
  merge_resolved_incomplete?: boolean;
  /** v0.2.51: which operation hit the conflict. One of `"merge"`,
   *  `"rebase"`, or empty string when no resume is pending. */
  resume_operation?: string;
  /** v0.2.51: branch the conflict happened on (typically `main`). */
  resume_branch?: string;
  source_version: string;
  installed_version: string;
  running_version: string;
  on_disk_binary_version: string;
  /** v0.2.92 (WP-13): what the remote-currency probe actually established.
   *  Mirror of Rust `vct_launcher_core::check_state::CheckState`.
   *
   *  Replaces the v0.2.83 `remote_check_ok: boolean` + `remote_check_error`
   *  pair. Two changes matter:
   *
   *  1. **`not_applicable` is now sayable.** A non-git install has no remote
   *     and never will; the bool pair had to report that as `ok: true`, and
   *     this file's readers then rendered it green — "checked, fine" for a
   *     check that never ran.
   *  2. **There is no missing-field case to guess at.** The pair was
   *     OPTIONAL, and readers here treated ABSENT as healthy. That was a
   *     defensible compat choice at the time and it is now removed: the Rust
   *     enum always serialises its `state` tag, the GUI and the binary ship
   *     together, and "the field is missing so assume everything is fine" is
   *     the exact instinct this whole work package exists to delete. */
  remote_check: CheckState;
  /** v0.2.92 (WP-13): `true` when the install's clone has a detached HEAD.
   *  Rendered explicitly rather than shown as `Branch: main`, which is what
   *  the normalisation used to leave behind. */
  head_detached?: boolean;
  /** v0.2.93 (field incident 2026-09-07): the install clone is MID-MERGE —
   *  `.git/MERGE_HEAD` (or a rebase directory) exists because an
   *  orchestrator merge/rebase stopped at a conflict and nothing has
   *  resolved or aborted it since (e.g. the launcher was restarted while
   *  the conflict modal was up). HIGHEST-priority badge kind: every other
   *  signal is meaningless while the tree is mid-merge. The badge action
   *  fetches the conflict payload via `get_pending_conflict_payload` and
   *  reopens the conflict modal. Optional: pre-v0.2.93 Rust omits it. */
  merge_in_progress?: boolean;
  /** v0.2.93: the RUNNING launcher binary is newer than the last completed
   *  install (a binary refresh landed but `install.py --update` never
   *  finished). Rendered as a warning line in the badge popover.
   *  Optional: pre-v0.2.93 Rust omits it. */
  binary_ahead_of_install?: boolean;
  /** v0.2.106: the last launcher-driven `install.py --update` failed after
   *  the git operation had advanced the tree (the root ledger carries
   *  `update_install_phase_failed`). Implies `install_stale`; lets the badge
   *  say "the last update did not finish" when the versions agree.
   *  Optional: pre-v0.2.106 Rust omits it. */
  install_incomplete?: boolean;
}

/** What a probe actually established. Mirror of Rust
 *  `vct_launcher_core::check_state::CheckState` (internally tagged on
 *  `state`).
 *
 *  Three states because two are not enough — see `check_state.rs` for the
 *  full rationale. In short: a check that cannot distinguish "I could not
 *  determine this" from "this is fine" is not a check, and "there is nothing
 *  here to check" is a third, different truth. */
export type CheckState =
  | { state: 'ok' }
  | { state: 'not_applicable' }
  | { state: 'unknown'; error: string };

/** How a surface should render a {@link CheckState}. One helper so the badge,
 *  the Updates page and the tray copy cannot drift into three different
 *  interpretations of the same three states — which is the file-level version
 *  of the mistake that produced the incident (two SUBSYSTEMS interpreting one
 *  git question differently). */
export type CheckRendering = 'ok' | 'not_applicable' | 'unknown';

/** Narrow a {@link CheckState} to its rendering. A missing or malformed value
 *  is `'unknown'`, NEVER `'ok'`: an absent field means we did not hear an
 *  answer, and the only safe reading of silence is that we do not know. */
export function renderCheck(state: CheckState | null | undefined): CheckRendering {
  if (!state || typeof state !== 'object') return 'unknown';
  if (state.state === 'ok') return 'ok';
  if (state.state === 'not_applicable') return 'not_applicable';
  return 'unknown';
}

/** The reason a check could not complete, or `null` when it did (or did not
 *  apply). Surfaces show this verbatim — it is git's own message, which is
 *  more useful to a user pasting it into an issue than any paraphrase. */
export function checkError(state: CheckState | null | undefined): string | null {
  if (state && typeof state === 'object' && state.state === 'unknown') {
    return state.error || null;
  }
  return null;
}

type OrchestratorStatus = 'unknown' | 'not_installed' | 'installed' | 'installing' | 'updating' | 'error';

interface OrchestratorState {
  status: OrchestratorStatus;
  installPath: string;
  version: string;
  /** Derived: any of the three update signals is true. Kept for backward
   *  compat with consumers that just want a bool. New code should read
   *  `updateStatus` directly to get the per-signal breakdown. */
  updateAvailable: boolean;
  /** v0.2.16 (W4 / 0.5): full three-state update status. Null until
   *  the first `checkStatus()` resolves. */
  updateStatus: UpdateStatus | null;
  /** v0.2.83 (N-4): explicit last-remote-check outcome, decoupled from
   *  `updateStatus` (which is set to `null` when the check itself soft-fails,
   *  losing the "the check FAILED" signal). Values:
   *    - `null`  — no completed check yet (before the first attempt); the
   *                amber "couldn't check" badge must NOT render (no startup
   *                flash);
   *    - `true`  — the last COMPLETED check ended with `updateStatus === null`
   *                (command soft-failed) OR `remote_check.state === 'unknown'`
   *                (the probe couldn't determine remote state);
   *    - `false` — the last completed check succeeded (or there was no remote
   *                to check, e.g. not_installed).
   *  `updater.ts::doSync` derives its `remoteCheckFailed` from THIS, so the
   *  amber badge renders after ANY failed check — including a null-status one
   *  the old `!!us && ...` derivation silently dropped. */
  lastCheckFailed: boolean | null;
  system: SystemDetection | null;
  progress: InstallProgress | null;
  /** `progress` as the two lines to show, with the current step's start time
   *  (`foldInstallLines`); empty whenever `progress` is null. */
  progressLines: InstallLinesView;
  error: string | null;
}

// ---------------------------------------------------------------------------
// Remote-check retry scheduling (v0.2.83, WP-A2 / D3)
// ---------------------------------------------------------------------------
//
// When a `checkStatus()` lands `remote_check.state === 'unknown'`, the remote
// signal is UNKNOWN — not "up to date". Rather than wait up to an hour for the
// next poll (A-RC2), the store schedules a short burst of retries.
//
// Policy (D3):
//   - delays 30s → 90s → 300s, capped at 3 retries per failure episode;
//   - single-flight: at most ONE pending timer. Scheduling again while a
//     timer is armed is a no-op (no stacking); a manual check cancels +
//     replaces the pending timer;
//   - an episode RESETS (retry counter → 0, pending timer cleared) the moment
//     a check lands anything other than `unknown` — `ok` (it worked) or
//     `not_applicable` (there is nothing here to check, so retrying is
//     pointless). Only `unknown` keeps the episode alive.
//     v0.2.92 (WP-13): the old "MISSING field ⇒ treated as ok" branch is
//     gone. An absent value now reads as `unknown` via `renderCheck` — the
//     Rust enum always emits its tag, so absence means we heard no answer,
//     and inferring health from silence is the defect this release closes.
//
// The timer lives at module scope (not in the store value) so it survives
// store subscription churn and so `cancelScheduledRetry()` — exported for
// tests and for `manualCheck()`'s "cancel + replace" contract — can reach it.

const RETRY_DELAYS_MS = [30_000, 90_000, 300_000] as const;
const MAX_RETRIES = RETRY_DELAYS_MS.length; // cap 3 per episode

let retryTimer: ReturnType<typeof setTimeout> | null = null;
let retryAttempt = 0; // 0-based index into RETRY_DELAYS_MS for the NEXT retry

/** Cancel any pending remote-check retry and reset the episode counter.
 *  Idempotent. Exported for `manualCheck()` (cancel + replace) and tests. */
export function cancelScheduledRetry(): void {
  if (retryTimer !== null) {
    clearTimeout(retryTimer);
    retryTimer = null;
  }
  retryAttempt = 0;
}

/** Arm the next remote-check retry if the episode has budget left. Honors
 *  single-flight: does nothing when a timer is already pending. Called by
 *  `checkStatus()` after a failed remote check. */
function scheduleRemoteCheckRetry(): void {
  if (retryTimer !== null) return; // single-flight: never stack timers
  if (retryAttempt >= MAX_RETRIES) return; // episode budget exhausted
  const delay = RETRY_DELAYS_MS[retryAttempt];
  retryAttempt += 1;
  retryTimer = setTimeout(() => {
    retryTimer = null;
    // The retry itself re-runs the full status check. If it fails again,
    // checkStatus() re-arms the next tier (up to the cap); if it succeeds,
    // checkStatus() resets the episode.
    void orchestrator.checkStatus();
  }, delay);
}

// ---------------------------------------------------------------------------
// Store
// ---------------------------------------------------------------------------

function createOrchestratorStore() {
  const { subscribe, set, update } = writable<OrchestratorState>({
    status: 'unknown',
    installPath: '',
    version: '',
    updateAvailable: false,
    updateStatus: null,
    // v0.2.83 (N-4): null = no completed check yet → no amber flash at startup.
    lastCheckFailed: null,
    system: null,
    progress: null,
    progressLines: EMPTY_INSTALL_LINES,
    error: null,
  });

  // Listen for install_progress events from Rust backend
  tauriListen<InstallProgress>('install_progress', (event) => {
    update((s) => ({
      ...s,
      progress: event.payload,
      progressLines: foldInstallLines(s.progressLines, event.payload, Date.now()),
    }));
  });

  return {
    subscribe,

    /** Detect system capabilities — soft-no-op in browser mode */
    async detectSystem(): Promise<SystemDetection | null> {
      const system = await safeInvoke<SystemDetection>('detect_system');
      const defaultPath = await safeInvoke<string>('get_default_install_path');

      if (!system) return null;

      update((s) => ({ ...s, system, installPath: s.installPath || defaultPath || '' }));
      return system;
    },

    /** Check if orchestrator is installed and get version — soft-no-op in browser mode.
     *
     * Bug A (v0.2.5): probes `get_known_install_path` FIRST. That command
     * walks app_state + the launcher binary's ancestor tree looking for a
     * real install — so a user who installed VCO at, say,
     * `/home/x/code/orch/` is no longer told "Not installed"
     * because the hard-coded `$HOME/vibecoded-orchestrator` happens to be
     * empty. Falls back to `get_default_install_path` (used as a SUGGESTION
     * for the install wizard pre-fill, NOT as the probed location) when no
     * existing install is discoverable.
     */
    async checkStatus(): Promise<void> {
      // v0.2.83 (WP-A2 / A-F3): belt-and-braces try/catch. safeInvoke already
      // maps a rejected command to null (A-RC4 fix), so each step below is
      // individually null-guarded — but wrapping the whole body means that
      // even an UNEXPECTED throw (a bug in one of these steps, a non-invoke
      // exception) degrades this ONE poll instead of rejecting into the
      // fire-and-forget caller (`void orchestrator.checkStatus()` at mount /
      // hourly poll / retry timer) and silently killing the store update.
      // One failed step degrades one signal only; the store is never left in
      // a half-updated inconsistent state by an escaping exception.
      try {
        // 1. Known-install discovery. Returns a real path (Some) or null when
        //    no install is detected. Tauri-less environments (browser mode)
        //    return null from safeInvoke — treat the same as "no install".
        const knownPath = await safeInvoke<string | null>('get_known_install_path');

        // 2. Default-path probe — used both as the wizard pre-fill and as a
        //    Tauri-availability gate. Browser mode short-circuits here.
        const defaultPath = await safeInvoke<string>('get_default_install_path');
        if (defaultPath === null) return;

        let currentPath = knownPath ?? '';

        if (!currentPath) {
          // No discoverable install — fall back to the stored installPath
          // (if user already picked one in the wizard) or the OS-aware
          // default. This matches the old behavior for fresh-install users.
          let stored = '';
          const unsub = subscribe((s) => { stored = s.installPath; });
          unsub();
          currentPath = stored || defaultPath;
        }

        // Push the resolved path through the store so the wizard pre-fills
        // correctly (Bug A's UX requirement: the install_path must flow from
        // discovery → store → wizard input).
        update((s) => ({ ...s, installPath: currentPath }));

        const installed = await safeInvoke<boolean>('check_install_status', { path: currentPath });
        if (installed === null) return;

        if (installed) {
          const version = await safeInvoke<string>('get_installed_version', { path: currentPath });
          // v0.2.16 (W4 / 0.5): check_for_updates now returns the full
          // UpdateStatus struct. Keep the legacy boolean as a derived
          // any-of-three signal for old consumers that only care about
          // "is there something to do?".
          const updateStatus = await safeInvoke<UpdateStatus>('check_for_updates', { path: currentPath });
          const updateAvailable = updateStatus
            ? (updateStatus.remote_ahead
                || updateStatus.install_stale
                || updateStatus.binary_stale
                || !!updateStatus.merge_resolved_incomplete
                || !!updateStatus.merge_in_progress)
            : false;

          // v0.2.83 (WP-A2 / D3 + N-4) → v0.2.92 (WP-13): remote-check retry
          // episode management, now driven by the tri-state.
          //
          // `unknown` is a failed check and retries. `not_applicable` is NOT
          // a failure — there is no remote here, so retrying would be a
          // pointless storm — and it is NOT a success either; it just does
          // not schedule anything. A null updateStatus (the command itself
          // soft-failed via safeInvoke) is a failed check for the same reason
          // an `unknown` is: we could not determine remote state, so we
          // retry rather than pretend "up to date".
          //
          // The v0.2.83 "MISSING field ⇒ healthy" branch is GONE. The field
          // is now always present (the Rust enum serialises its tag), the GUI
          // ships in the same binary as the Rust, and an absent value means
          // "no answer heard" — which reads as `unknown` via `renderCheck`.
          const remoteCheckFailed =
            updateStatus === null || renderCheck(updateStatus.remote_check) === 'unknown';

          update((s) => ({
            ...s,
            status: 'installed',
            version: version ?? s.version,
            updateAvailable,
            updateStatus: updateStatus ?? null,
            // N-4: persist the EXPLICIT last-check outcome so the amber badge
            // can render even when updateStatus is null (which would otherwise
            // erase the "check failed" signal). This is a COMPLETED check, so
            // it is never left at the pre-check `null`.
            lastCheckFailed: remoteCheckFailed,
            installPath: currentPath,
          }));

          if (remoteCheckFailed) {
            scheduleRemoteCheckRetry();
          } else {
            // Successful (or not-applicable) remote check ⇒ end the episode.
            cancelScheduledRetry();
          }
        } else {
          // N-4: not installed ⇒ there is no remote to check → the check did
          // not FAIL (lastCheckFailed=false, so no amber badge), and any
          // pending retry episode ends.
          update((s) => ({
            ...s,
            status: 'not_installed',
            installPath: currentPath,
            updateStatus: null,
            lastCheckFailed: false,
          }));
          cancelScheduledRetry();
        }
      } catch (err) {
        // An unexpected throw slipped past the per-step null guards. Log a
        // breadcrumb and leave the store as-is; the next poll (or a manual
        // check) retries. We deliberately do NOT schedule a remote-check
        // retry here — this path is an internal error, not a "remote is
        // unknown" health signal, so it must not masquerade as one.
        console.error('checkStatus', err);
      }
    },

    /** Set install path */
    setInstallPath(path: string) {
      update((s) => ({ ...s, installPath: path }));
    },

    /**
     * v0.2.93: drop the last `install_progress` snapshot. Called by
     * `updater.beginOp()` so the progress overlay starts every update-class
     * operation (merge / rebase / keep-local / accept-upstream / abort /
     * resume / update / install / restart) at a clean 0% instead of
     * replaying the previous op's final "done 100%" tick.
     */
    resetProgress() {
      update((s) => ({ ...s, progress: null, progressLines: EMPTY_INSTALL_LINES }));
    },

    /** Install orchestrator */
    async install(config: InstallConfig): Promise<InstallResult> {
      update((s) => ({ ...s, status: 'installing', error: null, progress: null, progressLines: EMPTY_INSTALL_LINES }));

      try {
        const result = await tauriInvoke<InstallResult>('install_orchestrator', { config });
        update((s) => ({
          ...s,
          status: 'installed',
          installPath: result.install_path,
          system: result.system,
          error: null,
        }));
        return result;
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err);
        update((s) => ({ ...s, status: 'error', error: message }));
        throw err;
      }
    },

    /**
     * v0.2.100 (WP-08, AD-1): the ONE invoker of the backend update command
     * `run_orchestrator_update`. Every update kind goes through here, so the
     * store's `status` is `updating` for all of them (L3-F07: the old resume
     * path invoked its command directly and never set it). Rejections are
     * re-thrown UNWRAPPED — the updater's `routeUpdateError` parses the raw
     * typed-error JSON.
     *
     * Callers: `updater.run(kind)` only. Components call the updater.
     */
    async runUpdate(kind: UpdateRunKind): Promise<UpdateOutcome | null> {
      update((s) => ({ ...s, status: 'updating', error: null, progress: null, progressLines: EMPTY_INSTALL_LINES }));
      try {
        const outcome = await tauriInvoke<UpdateOutcome | null>('run_orchestrator_update', { kind });
        update((s) => ({ ...s, status: 'installed', updateAvailable: false, error: null }));
        return outcome ?? null;
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err);
        update((s) => ({ ...s, status: 'installed', error: message }));
        throw err;
      }
    },

    /** Clear error */
    clearError() {
      update((s) => ({ ...s, error: null }));
    },
  };
}

export const orchestrator = createOrchestratorStore();

/** The periodic status poll cadence (the slow backstop; the remote-check
 *  retry burst above is the fast recovery). */
export const STATUS_POLL_INTERVAL_MS = 60 * 60 * 1000;

/**
 * v0.2.100 (WP-08, L3-F09): one PERIODIC status poll tick. Honours the
 * "Check for updates automatically" preference (`get_auto_check_enabled` —
 * the same setting the daily background check reads), which the hourly poll
 * used to ignore. An unreadable preference counts as ON (the backend
 * default) so a transient IPC hiccup never silences checks. The launch-time
 * check and every manual check are NOT gated: they are the user opening the
 * app or asking.
 */
export async function scheduledStatusCheck(): Promise<void> {
  const enabled = await safeInvoke<boolean>('get_auto_check_enabled');
  if (enabled === false) return;
  await orchestrator.checkStatus();
}

/**
 * v0.2.100 (WP-08, L3-F13): start the status polling — an immediate
 * `checkStatus()` plus the hourly {@link scheduledStatusCheck}. Returns the
 * teardown. `+layout.svelte` calls this FIRST in `onMount`, so nothing that
 * runs before it can skip the registration. The timer is the global
 * `setInterval` CALLED directly (never a detached reference — the v0.2.97
 * "Illegal invocation" class).
 */
export function startStatusPolling(): () => void {
  void orchestrator.checkStatus();
  const handle = setInterval(() => void scheduledStatusCheck(), STATUS_POLL_INTERVAL_MS);
  return () => clearInterval(handle);
}

/** Derived: is the orchestrator in a working state? */
export const isOrchestratorReady = derived(orchestrator, ($o) => $o.status === 'installed');

/** Derived: is an operation in progress? */
export const isOrchestratorBusy = derived(
  orchestrator,
  ($o) => $o.status === 'installing' || $o.status === 'updating'
);
