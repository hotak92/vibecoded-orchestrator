// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

//! The hub's ONE in-process shutdown trigger.
//!
//! Two callers set it and nothing else decides that the hub shuts down:
//!
//! * the signal path — `wait_for_shutdown_signal()` in `main.rs` (SIGTERM /
//!   SIGINT on Unix, Ctrl-C on Windows);
//! * `POST /api/v1/internal/shutdown`, the request `vct-hub --stop` sends on
//!   Windows, where the hub is spawned detached and no console signal can
//!   reach it.
//!
//! Both set THIS trigger; `main.rs` waits on it and then runs the one
//! graceful sequence (in-flight native local model server action finishes
//! within its own budget, `local_models_native::shutdown` stops the hub's
//! child, the keychain closes, the lockfile is released, exit 0). The
//! sequence has a single caller, so a signal and a request arriving together
//! cannot run it twice.
//!
//! Once the trigger is set the hub starts no new native local model server
//! action: Start and Restart answer 503 (`lifecycle_api`), and the
//! supervisor's loop stops ticking. In-flight HTTP requests are not cut off
//! by the trigger itself — the server keeps serving until the sequence's
//! final `exit(0)`.
//!
//! The acknowledgement of the shutdown route itself is the one response that
//! may not be written before that exit (the sequence can finish in
//! microseconds when the hub holds no child). `lifecycle::stop` therefore
//! treats a request that was sent but not answered as accepted: it waits for
//! the exit it would wait for after a 202 anyway.

use std::sync::{Arc, OnceLock};

use tokio::sync::watch;

/// A flag the hub's main task can wait on. `Clone` shares the same flag.
#[derive(Clone)]
pub struct ShutdownTrigger(Arc<Inner>);

struct Inner {
    flagged: watch::Sender<bool>,
    observed: watch::Receiver<bool>,
}

impl ShutdownTrigger {
    pub fn new() -> Self {
        let (flagged, observed) = watch::channel(false);
        Self(Arc::new(Inner { flagged, observed }))
    }

    /// Set the trigger. Idempotent; wakes every waiter.
    pub fn request(&self) {
        // `send` errs only when no receiver is left; this trigger keeps its
        // own, and a second request that changes nothing errs nowhere.
        let _ = self.0.flagged.send(true);
    }

    /// Has the trigger been set?
    pub fn is_requested(&self) -> bool {
        *self.0.observed.borrow()
    }

    /// Resolve once the trigger is set — immediately when it already is.
    pub async fn wait(&self) {
        let mut observed = self.0.observed.clone();
        let _ = observed.wait_for(|flagged| *flagged).await;
    }
}

impl Default for ShutdownTrigger {
    fn default() -> Self {
        Self::new()
    }
}

static TRIGGER: OnceLock<ShutdownTrigger> = OnceLock::new();

/// The hub process's trigger: the one `main.rs` waits on, the route sets and
/// the native gate reads.
pub fn trigger() -> &'static ShutdownTrigger {
    TRIGGER.get_or_init(ShutdownTrigger::new)
}

/// [`ShutdownTrigger::is_requested`] on the hub process's trigger.
pub fn is_requested() -> bool {
    trigger().is_requested()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_new_trigger_is_not_requested_and_request_sets_it_once_for_every_clone() {
        let trigger = ShutdownTrigger::new();
        let clone = trigger.clone();
        assert!(!trigger.is_requested());
        assert!(!clone.is_requested());
        clone.request();
        assert!(trigger.is_requested());
        trigger.request();
        assert!(clone.is_requested());
    }

    #[tokio::test]
    async fn wait_returns_at_once_when_the_trigger_is_already_set() {
        let trigger = ShutdownTrigger::new();
        trigger.request();
        // No sleep and no timeout: a wait that did not resolve would hang
        // the test.
        trigger.wait().await;
    }

    #[tokio::test]
    async fn wait_is_woken_by_a_request_made_while_waiting() {
        let trigger = ShutdownTrigger::new();
        let waiter = trigger.clone();
        let waited = tokio::spawn(async move {
            waiter.wait().await;
            waiter.is_requested()
        });
        // Let the waiter register, then set the flag from another task.
        tokio::task::yield_now().await;
        trigger.request();
        assert!(tokio::time::timeout(std::time::Duration::from_secs(5), waited)
            .await
            .expect("the waiter is woken by the request")
            .unwrap());
        assert!(trigger.is_requested());
    }

    #[test]
    fn the_process_trigger_is_one_shared_flag() {
        // Read-only: other tests in this binary share it, so none sets it.
        assert!(std::ptr::eq(trigger(), trigger()));
        assert_eq!(trigger().is_requested(), is_requested());
    }
}
