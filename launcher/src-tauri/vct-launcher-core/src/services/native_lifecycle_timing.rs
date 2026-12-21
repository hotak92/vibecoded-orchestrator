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
/// Allowance for process creation, start-token capture and the pid record.
pub const SPAWN_ALLOWANCE_MS: u64 = 5_000;
/// Loopback HTTP, scheduling and slow-machine margin.
pub const IPC_MARGIN_MS: u64 = 10_000;

pub const STOP_GRACE: Duration = Duration::from_millis(STOP_GRACE_MS);
pub const STOP_CONFIRM: Duration = Duration::from_millis(STOP_CONFIRM_MS);
pub const HEALTH_PROBE: Duration = Duration::from_millis(HEALTH_PROBE_MS);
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

/// Worst explicit Restart: wait behind an in-flight tick that may replace an
/// orphan, stop the held child, then probe and replace a proven orphan before
/// spawning. Three tree stops and three probes therefore precede the spawn
/// allowance, and each of the two spawns is preceded by one preset write and
/// one `launch paths` run (the tick's on the loop's host, the start's on the
/// action's own). Each of the two ticks can also perform one deferral payload
/// (a write on its refusal paths, a clear on a healthy server). The launcher
/// must not time out while the hub is still acting.
pub const ACTION_CLIENT_TIMEOUT_MS: u64 = 3 * (STOP_GRACE_MS + STOP_CONFIRM_MS)
    + 3 * HEALTH_PROBE_MS
    + SPAWN_ALLOWANCE_MS
    + PRESET_WRITES_MS
    + PATHS_RUNS_MS
    + DEFERRAL_PAYLOADS_MS
    + IPC_MARGIN_MS;
pub const ACTION_CLIENT_TIMEOUT: Duration = Duration::from_millis(ACTION_CLIENT_TIMEOUT_MS);

/// `vct-hub --stop` waits for an in-flight native action to release the
/// supervisor mutex, then for hub shutdown to stop its own child tree. The
/// wait is bounded but never shorter than that legitimate sequence.
pub const HUB_STOP_TIMEOUT_MS: u64 =
    ACTION_CLIENT_TIMEOUT_MS + STOP_GRACE_MS + STOP_CONFIRM_MS + IPC_MARGIN_MS;
pub const HUB_STOP_TIMEOUT: Duration = Duration::from_millis(HUB_STOP_TIMEOUT_MS);

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn client_timeout_covers_the_computed_worst_restart() {
        let one_tree_stop = STOP_GRACE_MS + STOP_CONFIRM_MS;
        let in_flight_tick = one_tree_stop + HEALTH_PROBE_MS;
        let explicit_stop = one_tree_stop;
        let orphan_probe_and_replacement = HEALTH_PROBE_MS + one_tree_stop;
        let final_health_probe = HEALTH_PROBE_MS;
        let required = in_flight_tick
            + explicit_stop
            + orphan_probe_and_replacement
            + final_health_probe
            + SPAWN_ALLOWANCE_MS
            + IPC_MARGIN_MS;
        assert_eq!(required, 40_500, "the sequence without the preset writes");
        // One preset write before each of the two spawns, each as slow as
        // its own budget allows.
        let required = required + PRESET_WRITES_MS;
        assert_eq!(PRESET_WRITES_MS, 2 * PRESET_WRITE_BUDGET_MS);
        assert_eq!(required, 100_500, "without the launch paths runs");
        // One `launch paths` run before each of the two spawns — the
        // in-flight tick's on the loop's host, the explicit start's on the
        // action's own — each as slow as its own budget allows.
        let required = required + PATHS_RUNS_MS;
        assert_eq!(PATHS_RUNS_MS, 2 * PATHS_RESOLVE_BUDGET_MS);
        assert_eq!(required, 160_500, "without the deferral payloads");
        // One deferral payload per tick — at most one write OR one clear,
        // never both — on each of the two ticks (the in-flight one and the
        // explicit start's own), each as slow as its budget allows.
        let required = required + DEFERRAL_PAYLOADS_MS;
        assert_eq!(DEFERRAL_PAYLOADS_PER_TICK, 1);
        assert_eq!(DEFERRAL_PAYLOADS_PER_RESTART, 2);
        assert_eq!(DEFERRAL_PAYLOADS_MS, 2 * DEFERRAL_PAYLOAD_BUDGET_MS);
        assert_eq!(required, 220_500);
        assert_eq!(ACTION_CLIENT_TIMEOUT_MS, required);
        assert!(ACTION_CLIENT_TIMEOUT > Duration::from_secs(8));
    }

    #[test]
    fn hub_stop_waits_for_an_in_flight_action_and_the_final_child_stop() {
        let final_child_stop = STOP_GRACE_MS + STOP_CONFIRM_MS;
        assert_eq!(ACTION_CLIENT_TIMEOUT_MS, 220_500);
        assert_eq!(HUB_STOP_TIMEOUT_MS, 237_500);
        assert_eq!(
            HUB_STOP_TIMEOUT,
            ACTION_CLIENT_TIMEOUT + Duration::from_millis(final_child_stop + IPC_MARGIN_MS)
        );
    }
}
