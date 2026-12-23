// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! Long reads on their own read-only connection (v0.2.112).
//!
//! Every `Db` caller shares ONE `Mutex<Connection>`, so a read that takes
//! minutes (a retention pass over a multi-GB `rl_events`) shut everyone else
//! out. launcher.db is in WAL mode, where a second connection reads a
//! consistent snapshot without blocking the writer:
//! [`Db::with_read_conn`] runs a read there and leaves the mutex free.
//!
//! THE UPDATE WINDOW: [`Db::close_for_update`] promises that this process
//! holds no handle on launcher.db (Windows cannot replace an open file). The
//! readers opened here are therefore registered per database file;
//! [`close_readers`] refuses new ones, interrupts the running ones and waits
//! for them to be closed. An interrupted read is an `Err` to its caller, and
//! no caller deletes anything after a failed read.

use std::collections::HashMap;
use std::sync::{Condvar, Mutex, MutexGuard, OnceLock};
use std::time::{Duration, Instant};

use rusqlite::{Connection, InterruptHandle, OpenFlags};

use super::{off_worker, Db, DbStandby};

/// How long [`close_readers`] waits for interrupted readers. SQLite honours an
/// interrupt at the next VM step, so only a stuck disk gets near this.
const CLOSE_READERS_TIMEOUT: Duration = Duration::from_secs(10);

/// The readers of one database file.
#[derive(Default)]
struct FileReaders {
    /// True inside the update window: no new reader may open.
    closed: bool,
    next_id: u64,
    running: HashMap<u64, InterruptHandle>,
}

/// Process-wide, because the promise is about the process: a second `Db` on
/// the same file must honour the update window too.
struct Registry {
    files: Mutex<HashMap<String, FileReaders>>,
    reader_closed: Condvar,
}

impl Registry {
    fn files(&self) -> MutexGuard<'_, HashMap<String, FileReaders>> {
        self.files.lock().unwrap_or_else(|p| p.into_inner())
    }
}

fn registry() -> &'static Registry {
    static REGISTRY: OnceLock<Registry> = OnceLock::new();
    REGISTRY.get_or_init(|| Registry {
        files: Mutex::new(HashMap::new()),
        reader_closed: Condvar::new(),
    })
}

/// A registered read-only connection. Dropping it closes the connection first
/// and only then tells [`close_readers`] that it is gone.
struct Reader {
    conn: Option<Connection>,
    path: String,
    id: u64,
}

impl Reader {
    fn open(path: &str) -> Result<Self, String> {
        // Opened under the registry lock, so the window cannot start between
        // the `closed` check and the registration.
        let mut files = registry().files();
        let entry = files.entry(path.to_string()).or_default();
        if entry.closed {
            return Err(DbStandby.into());
        }
        let conn = Connection::open_with_flags(
            path,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )
        .map_err(|e| format!("open read-only {}: {}", path, e))?;
        entry.next_id += 1;
        let id = entry.next_id;
        entry.running.insert(id, conn.get_interrupt_handle());
        Ok(Reader {
            conn: Some(conn),
            path: path.to_string(),
            id,
        })
    }

    fn conn(&self) -> &Connection {
        self.conn.as_ref().expect("reader is open until dropped")
    }
}

impl Drop for Reader {
    fn drop(&mut self) {
        drop(self.conn.take());
        let reg = registry();
        if let Some(entry) = reg.files().get_mut(&self.path) {
            entry.running.remove(&self.id);
        }
        reg.reader_closed.notify_all();
    }
}

/// Refuse new readers of `path`, interrupt the running ones and wait until
/// they are closed. Pair with [`allow_readers`].
pub(super) fn close_readers(path: &str) {
    let reg = registry();
    let deadline = Instant::now() + CLOSE_READERS_TIMEOUT;
    let mut files = reg.files();
    loop {
        let entry = files.entry(path.to_string()).or_default();
        entry.closed = true;
        if entry.running.is_empty() {
            return;
        }
        if Instant::now() >= deadline {
            tracing::warn!(
                readers = entry.running.len(),
                "[db] close_for_update: read-only connections still open after {:?}",
                CLOSE_READERS_TIMEOUT
            );
            return;
        }
        // Repeated: an interrupt stops only the statement running NOW, and a
        // reader between two statements would start the next one.
        for handle in entry.running.values() {
            handle.interrupt();
        }
        files = reg
            .reader_closed
            .wait_timeout(files, Duration::from_millis(20))
            .unwrap_or_else(|p| p.into_inner())
            .0;
    }
}

/// End the update window for `path`.
pub(super) fn allow_readers(path: &str) {
    if let Some(entry) = registry().files().get_mut(path) {
        entry.closed = false;
    }
}

/// Test probe: how many readers `path` has had so far.
#[cfg(test)]
pub(super) fn readers_opened(path: &str) -> u64 {
    registry().files().get(path).map(|e| e.next_id).unwrap_or(0)
}

/// The file behind `conn`; `None` for an in-memory database.
pub(super) fn file_of(conn: &Connection) -> Option<String> {
    conn.path().filter(|p| !p.is_empty()).map(str::to_string)
}

impl Db {
    /// Run the read `f` on a read-only connection of its own, inside ONE read
    /// transaction: every statement of `f` sees the same snapshot, and the
    /// shared mutex is held only to learn the file name.
    ///
    /// An in-memory database (unit tests) exists in its one connection only,
    /// so there `f` runs on that one, under the mutex. In the update window
    /// this is the typed [`DbStandby`] error.
    pub(crate) fn with_read_conn<T>(
        &self,
        f: impl FnOnce(&Connection) -> Result<T, String>,
    ) -> Result<T, String> {
        let path = {
            let guard = self.lock_live()?;
            match file_of(&guard) {
                Some(path) => path,
                None => return f(&guard),
            }
        };
        // Off the async workers as a whole: these reads used to queue on the
        // mutex, one at a time; now each may wait for the disk on its own.
        off_worker::run(|| {
            let reader = Reader::open(&path)?;
            let snapshot = reader
                .conn()
                .busy_timeout(Duration::from_millis(5000))
                .and_then(|()| reader.conn().unchecked_transaction())
                .map_err(|e| format!("begin read on {}: {}", path, e))?;
            f(&snapshot)
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::test_env::with_state_dir;
    use std::sync::mpsc;

    /// The point of the module: the shared mutex is free while a read runs,
    /// and the connection cannot write.
    #[test]
    fn a_read_leaves_the_shared_lock_free_and_is_read_only() {
        with_state_dir(|_root| {
            let db = Db::open().expect("open");
            db.app_state_set("k", "v").expect("seed");
            db.with_read_conn(|conn| {
                assert!(
                    db.0.try_lock().is_ok(),
                    "the shared mutex must be free during a long read"
                );
                let v: String = conn
                    .query_row("SELECT value FROM app_state WHERE key = 'k'", [], |r| {
                        r.get(0)
                    })
                    .expect("committed data is visible");
                assert_eq!(v, "v");
                assert!(conn.execute("DELETE FROM app_state", []).is_err());
                Ok(())
            })
            .expect("read");
        });
    }

    /// One snapshot: a row committed by the writer mid-read is not half seen.
    #[test]
    fn a_read_sees_one_snapshot() {
        with_state_dir(|_root| {
            let db = Db::open().expect("open");
            let count = |conn: &Connection| -> i64 {
                conn.query_row(
                    "SELECT COUNT(*) FROM app_state WHERE key = 'late'",
                    [],
                    |r| r.get(0),
                )
                .unwrap()
            };
            db.with_read_conn(|conn| {
                assert_eq!(count(conn), 0);
                db.app_state_set("late", "x").expect("the writer is free");
                assert_eq!(count(conn), 0, "same read, same snapshot");
                Ok(())
            })
            .unwrap();
            assert_eq!(db.with_read_conn(|c| Ok(count(c))).unwrap(), 1);
        });
    }

    /// The update window: a running read is interrupted and closed before
    /// `close_for_update` returns, new reads get the typed standby error, and
    /// reads work again after the reopen.
    #[test]
    fn close_for_update_ends_a_running_read_and_refuses_new_ones() {
        with_state_dir(|_root| {
            let db = Db::open().expect("open");
            let path = file_of(&db.lock()).expect("file-backed");
            let running = |p: &str| {
                registry()
                    .files()
                    .get(p)
                    .map(|e| e.running.len())
                    .unwrap_or(0)
            };
            let (started_tx, started_rx) = mpsc::channel();
            std::thread::scope(|s| {
                let reader = s.spawn(|| {
                    db.with_read_conn(|conn| {
                        started_tx.send(()).unwrap();
                        // Many seconds, unless interrupted.
                        conn.query_row(
                            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n
                                                     LIMIT 50000000)
                             SELECT COUNT(*) FROM n",
                            [],
                            |r| r.get::<_, i64>(0),
                        )
                        .map_err(|e| e.to_string())
                    })
                });
                started_rx.recv().unwrap();
                assert_eq!(running(&path), 1);
                db.close_for_update().expect("close_for_update");
                assert_eq!(running(&path), 0, "no handle may outlive the close");
                let err = reader.join().unwrap().unwrap_err();
                assert!(err.contains("interrupted"), "{err}");
            });
            let standby: String = DbStandby.into();
            assert_eq!(db.with_read_conn(|_| Ok(())).unwrap_err(), standby);
            // Another `Db` on the same file is refused as well.
            assert_eq!(Reader::open(&path).err(), Some(standby));

            db.reopen_after_update().expect("reopen");
            assert!(db.with_read_conn(|_| Ok(())).is_ok());
        });
    }
}
