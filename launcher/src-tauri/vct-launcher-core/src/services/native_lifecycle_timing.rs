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

/// Worst explicit Restart: wait behind an in-flight tick that may replace an
/// orphan, stop the held child, then probe and replace a proven orphan before
/// spawning. Three tree stops and three probes therefore precede the spawn
/// allowance. The launcher must not time out while the hub is still acting.
pub const ACTION_CLIENT_TIMEOUT_MS: u64 = 3 * (STOP_GRACE_MS + STOP_CONFIRM_MS)
    + 3 * HEALTH_PROBE_MS
    + SPAWN_ALLOWANCE_MS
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
        assert_eq!(required, 40_500);
        assert_eq!(ACTION_CLIENT_TIMEOUT_MS, required);
        assert!(ACTION_CLIENT_TIMEOUT > Duration::from_secs(8));
    }

    #[test]
    fn hub_stop_waits_for_an_in_flight_action_and_the_final_child_stop() {
        let final_child_stop = STOP_GRACE_MS + STOP_CONFIRM_MS;
        assert_eq!(ACTION_CLIENT_TIMEOUT_MS, 40_500);
        assert_eq!(HUB_STOP_TIMEOUT_MS, 57_500);
        assert_eq!(
            HUB_STOP_TIMEOUT,
            ACTION_CLIENT_TIMEOUT + Duration::from_millis(final_child_stop + IPC_MARGIN_MS)
        );
    }
}
