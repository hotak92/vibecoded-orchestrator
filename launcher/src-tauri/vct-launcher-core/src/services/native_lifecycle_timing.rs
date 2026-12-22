// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! Timing contract for the hub-held native local model server and the
//! launcher's HTTP call that drives it. Both crates read these constants so a
//! slower stop/probe budget cannot silently outgrow the client timeout.

use std::time::Duration;

/// SIGTERM-to-SIGKILL grace for one native server tree.
pub const STOP_GRACE_MS: u64 = 5_000;
/// Post-SIGKILL confirmation budget in `child_supervision`.
pub const STOP_CONFIRM_MS: u64 = 2_000;
/// One loopback health/port probe.
pub const HEALTH_PROBE_MS: u64 = 1_500;
/// One process creation (`Command::spawn`: fork/exec, `CreateProcess`), the
/// start-token capture and the pid record that follow a native spawn. A
/// TERM, not a bound: the spawn call has no timeout of its own, and this is
/// the allowance each one is given.
pub const SPAWN_ALLOWANCE_MS: u64 = 5_000;
/// Loopback HTTP, scheduling and slow-machine margin, and the file-system
/// and DB writes the supervisor makes under its lock (the pid record, the
/// log bounding, the paused flag, the endpoint row). Those are local I/O
/// with no bound of their own: an allowance, not a covered step.
pub const IPC_MARGIN_MS: u64 = 10_000;
/// One kill-and-reap: `SIGKILL`/`TerminateProcess` followed by the `wait`
/// that reaps the process (`process::kill_tree`, the two tree stops). A
/// TERM, not a bound — `Child::wait` cannot be given a deadline. A killed
/// process is reaped in milliseconds; one stuck in uninterruptible sleep
/// (a hung disk mount) is not reaped until the kernel releases it, and
/// that is NOT covered by the timeouts below.
pub const KILL_REAP_MS: u64 = 2_000;
/// The Windows tree-kill run (`taskkill /PID <pid> /T /F`), bounded by the
/// common runner (`process::output_bounded`) — this IS that run's limit.
/// Counted on every OS, so the contract is one number everywhere.
pub const TASKKILL_BUDGET_MS: u64 = 10_000;
pub const TASKKILL_BUDGET: Duration = Duration::from_millis(TASKKILL_BUDGET_MS);
/// What ONE tree stop can take (`child_supervision::stop_child_tree` / `stop_adopted_tree`):
/// the SIGTERM grace, the post-SIGKILL confirmation, the Windows tree-kill
/// run and one kill-and-reap.
pub const TREE_STOP_MS: u64 = STOP_GRACE_MS + STOP_CONFIRM_MS + TASKKILL_BUDGET_MS + KILL_REAP_MS;
/// Tree stops one worst Restart sits through (the sequence is spelled out
/// on [`ACTION_CLIENT_TIMEOUT_MS`]).
pub const TREE_STOPS_PER_RESTART: u64 = 3;

pub const STOP_GRACE: Duration = Duration::from_millis(STOP_GRACE_MS);
pub const STOP_CONFIRM: Duration = Duration::from_millis(STOP_CONFIRM_MS);
pub const HEALTH_PROBE: Duration = Duration::from_millis(HEALTH_PROBE_MS);

/// How long [`process::output_bounded`] waits for ONE output pipe to reach
/// EOF after the child's exit or its deadline, when a detached grandchild
/// still holds it. The runner's own grace IS this constant, so the contract
/// below and the runner cannot drift apart (pinned by the runner's own test
/// with a child that keeps both pipes open).
pub const PIPE_DRAIN_GRACE_MS: u64 = 2_000;
pub const PIPE_DRAIN_GRACE: Duration = Duration::from_millis(PIPE_DRAIN_GRACE_MS);
/// Both pipes (stdout and stderr), each waited for once.
pub const PIPE_DRAIN_MS: u64 = 2 * PIPE_DRAIN_GRACE_MS;

/// One `launch preset --json` run: the Python write of `models.ini` the hub
/// performs before EVERY native spawn, with the supervisor held. This is the
/// write's own limit too (`local_models_key::write_native_preset` runs under
/// it), so the contract below and the writer cannot drift apart.
pub const PRESET_WRITE_BUDGET_MS: u64 = 30_000;
/// How many preset writes one worst Restart can run: the in-flight tick's
/// spawn and the explicit start's. No start path writes twice, and a refused
/// start writes once at most.
pub const PRESET_WRITES_PER_RESTART: u64 = 2;
pub const PRESET_WRITES_MS: u64 = PRESET_WRITES_PER_RESTART * PRESET_WRITE_BUDGET_MS;
pub const PRESET_WRITE_BUDGET: Duration = Duration::from_millis(PRESET_WRITE_BUDGET_MS);

/// One `launch paths --json` run: Python answering the launch descriptor's
/// paths, which the hub's native supervisor asks for before a start, with
/// the supervisor held (`HubHost::paths`). This is the run's own limit too
/// (`local_models_key::launch_paths_reply` runs under it), so the contract
/// below and the runner cannot drift apart.
pub const PATHS_RESOLVE_BUDGET_MS: u64 = 30_000;
/// How many `launch paths` runs one worst Restart can perform, each on a
/// DIFFERENT `HubHost` (a success is cached per instance, never shared):
///
/// 1. the in-flight tick's start, on the supervisor loop's host. That host
///    resolves cold at most once per hub process (a hub just started), so
///    a Restart arriving behind its very first tick waits for this run.
/// 2. the explicit start, on the host `service_action` builds for this one
///    call: always cold, so always exactly one run. No start path resolves
///    twice, and a failed run is not retried inside the action.
///
/// The loop's host and the action's are two instances, so neither run can
/// serve the other.
pub const PATHS_RUNS_PER_RESTART: u64 = 2;
pub const PATHS_RUNS_MS: u64 = PATHS_RUNS_PER_RESTART * PATHS_RESOLVE_BUDGET_MS;
pub const PATHS_RESOLVE_BUDGET: Duration = Duration::from_millis(PATHS_RESOLVE_BUDGET_MS);

/// One `python -c` deferral payload (emit or resolve): the hub writes or
/// clears the `local_models_native_unsupervised` row through
/// `deferral_bridge`, with the supervisor held. This is the payload runner's
/// own limit (`deferral_bridge::DEFERRAL_PAYLOAD_TIMEOUT` IS this constant),
/// so the contract below and the runner cannot drift apart.
pub const DEFERRAL_PAYLOAD_BUDGET_MS: u64 = 30_000;
/// How many deferral payloads ONE tick can perform: one. Every path that
/// writes the row (`first_start`: descriptor refused, row/descriptor port
/// mismatch, unproven or unstoppable listener, preset write refused;
/// `supervise_entry`: row port moved; `give_up`) returns right after that one
/// write, and the one path that clears it (`watch_alive` on a healthy server)
/// returns right after that one read. No tick writes twice, and no tick both
/// writes and clears.
pub const DEFERRAL_PAYLOADS_PER_TICK: u64 = 1;
/// How many deferral payloads one worst Restart can sit through, each on the
/// tick that performs it:
///
/// 1. the in-flight tick's, on the supervisor loop's host: at most one write
///    (a refusal or a `give_up`) or one clear.
/// 2. the explicit start's own tick: `start_for_user` rearms the flags
///    (`deferral_emitted`, `resolved` and both attempt counters), so the
///    action's tick can perform one more payload the in-flight tick's cannot
///    cover — at most one write on its Refused / PortTaken paths.
///
/// An explicit Stop performs none.
pub const DEFERRAL_PAYLOADS_PER_RESTART: u64 = 2;
pub const DEFERRAL_PAYLOADS_MS: u64 = DEFERRAL_PAYLOADS_PER_RESTART * DEFERRAL_PAYLOAD_BUDGET_MS;
pub const DEFERRAL_PAYLOAD_BUDGET: Duration = Duration::from_millis(DEFERRAL_PAYLOAD_BUDGET_MS);

/// The bounded runner's own overhead around a run's limit
/// (`process::output_bounded`, the ONE runner of every paths, preset,
/// deferral and tree-kill run). Past the limit it spends up to
/// [`PIPE_DRAIN_MS`] draining two pipes a detached grandchild may still
/// hold, then one kill-and-reap ([`KILL_REAP_MS`]); before the limit, the
/// run's process creation has no bound of its own either and is given the
/// spawn allowance. Pinned by the runner's own test, not by arithmetic only.
pub const BOUNDED_RUN_OVERHEAD_MS: u64 = SPAWN_ALLOWANCE_MS + PIPE_DRAIN_MS + KILL_REAP_MS;
/// Bounded runs one worst Restart can sit through: one `launch paths` run,
/// one preset write and at most one deferral payload on each of its two
/// ticks (the in-flight one and the explicit start's own).
pub const BOUNDED_RUNS_PER_RESTART: u64 =
    PATHS_RUNS_PER_RESTART + PRESET_WRITES_PER_RESTART + DEFERRAL_PAYLOADS_PER_RESTART;
pub const BOUNDED_RUNS_OVERHEAD_MS: u64 = BOUNDED_RUNS_PER_RESTART * BOUNDED_RUN_OVERHEAD_MS;
/// Native spawns one worst Restart can attempt: the in-flight tick's
/// (`first_start`, or the respawn in `supervise_entry`) and the explicit
/// start's. Each is preceded by one preset write and one `launch paths` run.
pub const SPAWNS_PER_RESTART: u64 = 2;

/// Worst explicit Restart, step by step — every step under the supervisor
/// lock is either bounded by its own limit or carries a named term:
///
/// | step | count | each | covered by |
/// |---|---|---|---|
/// | tree stop | [`TREE_STOPS_PER_RESTART`] | [`TREE_STOP_MS`] | grace + confirmation + `taskkill` bound + [`KILL_REAP_MS`] term |
/// | port/`/health` probe | 3 | [`HEALTH_PROBE_MS`] | the probe's own timeout |
/// | native spawn | [`SPAWNS_PER_RESTART`] | [`SPAWN_ALLOWANCE_MS`] | term (process creation, token, pid record) |
/// | `launch paths` run | 2 | [`PATHS_RESOLVE_BUDGET_MS`] | the run's own limit |
/// | preset write | 2 | [`PRESET_WRITE_BUDGET_MS`] | the run's own limit |
/// | deferral payload | 2 | [`DEFERRAL_PAYLOAD_BUDGET_MS`] | the run's own limit |
/// | runner overhead | [`BOUNDED_RUNS_PER_RESTART`] | [`BOUNDED_RUN_OVERHEAD_MS`] | pipe drain (bounded) + kill-and-reap and process creation (terms) |
/// | margin | 1 | [`IPC_MARGIN_MS`] | loopback HTTP, scheduling, local file/DB writes (terms) |
///
/// The sequence: the Restart waits behind an in-flight tick that may replace
/// an orphan (one tree stop, one probe) or respawn its child (paths, preset,
/// spawn); it then stops the held child (one tree stop), and its own start
/// probes and replaces a proven orphan (one probe, one tree stop) before its
/// own paths run, preset write and spawn (one more probe is the health read
/// of the entry it finds alive). Each of the two ticks can also perform one
/// deferral payload (a write on its refusal paths, a clear on a healthy
/// server). Six bounded runs and two spawn attempts is the most any valid
/// sequence reaches; no sequence reaches every maximum at once, so the sum
/// is an upper bound. NOT covered: a process stuck in uninterruptible sleep
/// at its kill (see [`KILL_REAP_MS`]), and anything outside the hub (the
/// launcher's HTTP round trip beyond the margin). The launcher must not time
/// out while the hub is still acting.
pub const ACTION_CLIENT_TIMEOUT_MS: u64 = TREE_STOPS_PER_RESTART * TREE_STOP_MS
    + 3 * HEALTH_PROBE_MS
    + SPAWNS_PER_RESTART * SPAWN_ALLOWANCE_MS
    + PATHS_RUNS_MS
    + PRESET_WRITES_MS
    + DEFERRAL_PAYLOADS_MS
    + BOUNDED_RUNS_OVERHEAD_MS
    + IPC_MARGIN_MS;
pub const ACTION_CLIENT_TIMEOUT: Duration = Duration::from_millis(ACTION_CLIENT_TIMEOUT_MS);

/// `vct-hub --stop` waits for an in-flight native action to release the
/// supervisor mutex, then for hub shutdown to stop its own child tree: one
/// more tree stop ([`TREE_STOP_MS`]) and one more margin. The wait is
/// bounded but never shorter than that legitimate sequence. The wait is the
/// same on every OS: the hub runs that sequence for SIGTERM (Unix) and for
/// the shutdown request (Windows, [`SHUTDOWN_REQUEST_MS`]), and the CLI
/// adds one [`SHUTDOWN_REQUEST_MS`] for the request itself.
pub const HUB_STOP_TIMEOUT_MS: u64 = ACTION_CLIENT_TIMEOUT_MS + TREE_STOP_MS + IPC_MARGIN_MS;
pub const HUB_STOP_TIMEOUT: Duration = Duration::from_millis(HUB_STOP_TIMEOUT_MS);

/// One shutdown request: `vct-hub --stop` → `POST /api/v1/internal/shutdown`
/// over a raw loopback `TcpStream` (`vct_hub::stop_request`), no HTTP client
/// behind it. This is the bound of EACH step — the connect, the write, the
/// read of the answer — and not of the three together: Windows refuses a
/// connect to a closed loopback port only after about two seconds, so half
/// of it would not do for one connect. In the stop's budget it is counted
/// once: a hub that accepts the connection answers at once (before it begins
/// shutting down), so at most one step runs near its bound. A request that
/// did run several steps long takes that time from the wait for the exit —
/// the deadline is measured from the start of the stop — so
/// [`HUB_STOP_CLI_BOUND_MS`] holds either way.
pub const SHUTDOWN_REQUEST_MS: u64 = 2 * HEALTH_PROBE_MS;
pub const SHUTDOWN_REQUEST: Duration = Duration::from_millis(SHUTDOWN_REQUEST_MS);

/// What ONE `vct-hub --stop` can spend inside itself, on Windows:
///
/// | step | covered by |
/// |---|---|
/// | the shutdown request (connect, the answer) | [`SHUTDOWN_REQUEST_MS`] |
/// | waiting for the hub to exit | [`HUB_STOP_TIMEOUT_MS`] |
/// | confirming the exit after a last-resort termination at that deadline | [`STOP_CONFIRM_MS`] |
///
/// (plus the 100 ms poll granularity and the lockfile, port and token reads
/// that precede the request — the caller's spawn slack covers those). A
/// request the hub did not acknowledge is not waited for: the stop goes to
/// the termination at once, inside this same bound. The subprocess bound the
/// Python callers give the CLI (`vco_lib.native_lifecycle_timing`) is derived
/// from this number.
pub const HUB_STOP_CLI_BOUND_MS: u64 = SHUTDOWN_REQUEST_MS + HUB_STOP_TIMEOUT_MS + STOP_CONFIRM_MS;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn client_timeout_covers_the_computed_worst_restart() {
        // The derivation, step by step. Each line is one row of the table on
        // `ACTION_CLIENT_TIMEOUT_MS`; the running total is pinned so a moved
        // term is a deliberate decision.
        let one_tree_stop = STOP_GRACE_MS + STOP_CONFIRM_MS;
        assert_eq!(
            TREE_STOP_MS,
            one_tree_stop + TASKKILL_BUDGET_MS + KILL_REAP_MS
        );
        let required = TREE_STOPS_PER_RESTART * TREE_STOP_MS + 3 * HEALTH_PROBE_MS;
        assert_eq!(TREE_STOPS_PER_RESTART, 3);
        assert_eq!(required, 61_500, "three tree stops and three probes");
        // One spawn allowance per spawn attempt: the in-flight tick's and the
        // explicit start's — the old derivation named two spawns and counted
        // one.
        assert_eq!(SPAWNS_PER_RESTART, 2);
        let required = required + SPAWNS_PER_RESTART * SPAWN_ALLOWANCE_MS;
        assert_eq!(required, 71_500, "with both spawn allowances");
        // One preset write before each of the two spawns, each as slow as
        // its own budget allows.
        let required = required + PRESET_WRITES_MS;
        assert_eq!(PRESET_WRITES_MS, 2 * PRESET_WRITE_BUDGET_MS);
        assert_eq!(required, 131_500, "with the preset writes");
        // One `launch paths` run before each of the two spawns — the
        // in-flight tick's on the loop's host, the explicit start's on the
        // action's own — each as slow as its own budget allows.
        let required = required + PATHS_RUNS_MS;
        assert_eq!(PATHS_RUNS_MS, 2 * PATHS_RESOLVE_BUDGET_MS);
        assert_eq!(required, 191_500, "with the launch paths runs");
        // One deferral payload per tick — at most one write OR one clear,
        // never both — on each of the two ticks, each as slow as its budget
        // allows.
        let required = required + DEFERRAL_PAYLOADS_MS;
        assert_eq!(DEFERRAL_PAYLOADS_PER_TICK, 1);
        assert_eq!(DEFERRAL_PAYLOADS_PER_RESTART, 2);
        assert_eq!(DEFERRAL_PAYLOADS_MS, 2 * DEFERRAL_PAYLOAD_BUDGET_MS);
        assert_eq!(required, 251_500, "with the deferral payloads");
        // The runner's overhead around each of those six runs: process
        // creation, two pipe drains, one kill-and-reap.
        assert_eq!(BOUNDED_RUNS_PER_RESTART, 6);
        assert_eq!(
            BOUNDED_RUN_OVERHEAD_MS,
            SPAWN_ALLOWANCE_MS + 2 * PIPE_DRAIN_GRACE_MS + KILL_REAP_MS
        );
        let required = required + BOUNDED_RUNS_OVERHEAD_MS;
        assert_eq!(required, 317_500, "with the runner's overhead");
        let required = required + IPC_MARGIN_MS;
        assert_eq!(required, 327_500);
        assert_eq!(ACTION_CLIENT_TIMEOUT_MS, required);
        // The formula must contain every named term: a term that is declared
        // and not counted makes this differ from the written sum.
        let written = TREE_STOPS_PER_RESTART * TREE_STOP_MS
            + 3 * HEALTH_PROBE_MS
            + SPAWNS_PER_RESTART * SPAWN_ALLOWANCE_MS
            + PATHS_RUNS_MS
            + PRESET_WRITES_MS
            + DEFERRAL_PAYLOADS_MS
            + BOUNDED_RUNS_OVERHEAD_MS
            + IPC_MARGIN_MS;
        assert_eq!(ACTION_CLIENT_TIMEOUT_MS, written);
        assert!(ACTION_CLIENT_TIMEOUT > Duration::from_secs(8));
    }

    #[test]
    fn hub_stop_waits_for_an_in_flight_action_and_the_final_child_stop() {
        let final_child_stop = TREE_STOP_MS;
        assert_eq!(ACTION_CLIENT_TIMEOUT_MS, 327_500);
        assert_eq!(HUB_STOP_TIMEOUT_MS, 356_500);
        assert_eq!(
            HUB_STOP_TIMEOUT,
            ACTION_CLIENT_TIMEOUT + Duration::from_millis(final_child_stop + IPC_MARGIN_MS)
        );
    }

    /// v0.2.112 (fix wave C): the shutdown request has its own bound, and
    /// the CLI's whole bound is request + hub-stop wait + the confirmation
    /// after a last-resort termination. `HUB_STOP_TIMEOUT_MS` itself is
    /// unchanged — the hub's sequence did not grow.
    #[test]
    fn the_cli_bound_is_the_request_the_wait_and_the_final_confirmation() {
        assert_eq!(SHUTDOWN_REQUEST_MS, 2 * HEALTH_PROBE_MS);
        assert_eq!(SHUTDOWN_REQUEST_MS, 3_000);
        assert_eq!(HUB_STOP_TIMEOUT_MS, 356_500, "unchanged by the request");
        assert_eq!(
            HUB_STOP_CLI_BOUND_MS,
            SHUTDOWN_REQUEST_MS + HUB_STOP_TIMEOUT_MS + STOP_CONFIRM_MS
        );
        assert_eq!(HUB_STOP_CLI_BOUND_MS, 361_500);
        assert!(HUB_STOP_CLI_BOUND_MS > HUB_STOP_TIMEOUT_MS);
    }
}
