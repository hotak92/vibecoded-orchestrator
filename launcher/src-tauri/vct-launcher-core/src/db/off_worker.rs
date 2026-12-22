// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! Run a blocking wait without taking a tokio worker thread out of service.
//!
//! Database access is synchronous and most async handlers do it inline. A
//! handful of them waiting on one std mutex (or on the disk) used to park
//! every worker of the hub's runtime, and then nothing ran any more: not
//! `/api/v1/health`, not even `accept` (v0.2.112). [`run`] is the one place
//! that prevents it, for the launcher and the hub alike.

use tokio::runtime::{Handle, RuntimeFlavor};

/// Run `f` on the current thread. On a multi-thread tokio runtime the thread
/// first hands its worker role to another one (`block_in_place`), so tasks
/// that need no database keep running however long `f` blocks. Off a runtime,
/// and on a current-thread runtime (which has no other thread to hand to),
/// this is a plain call.
pub(crate) fn run<R>(f: impl FnOnce() -> R) -> R {
    match Handle::try_current().map(|h| h.runtime_flavor()) {
        Ok(RuntimeFlavor::MultiThread) => tokio::task::block_in_place(f),
        _ => f(),
    }
}

#[cfg(test)]
mod tests {
    use super::run;

    /// Every way a caller reaches the database: a worker, a blocking-pool
    /// thread, `block_on` on a plain thread (the command-line paths), a
    /// current-thread runtime, no runtime at all. None may panic.
    #[test]
    fn it_runs_wherever_it_is_called_from() {
        assert_eq!(run(|| 1), 1);
        let multi = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(1)
            .build()
            .unwrap();
        assert_eq!(multi.block_on(async { run(|| 2) }), 2);
        assert_eq!(
            multi.block_on(async { tokio::spawn(async { run(|| 3) }).await.unwrap() }),
            3
        );
        assert_eq!(
            multi.block_on(async { tokio::task::spawn_blocking(|| run(|| 4)).await.unwrap() }),
            4
        );
        let current = tokio::runtime::Builder::new_current_thread()
            .build()
            .unwrap();
        assert_eq!(current.block_on(async { run(|| 5) }), 5);
    }
}
