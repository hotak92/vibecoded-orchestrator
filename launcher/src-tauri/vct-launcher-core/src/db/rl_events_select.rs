// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! Index-only access paths over `rl_events` for reads that span projects
//! (v0.2.112).
//!
//! No index of `rl_events` leads with `ts`; they are `(project_id, ts)`,
//! `(event_type, ts)`, `(embedding_source, ts)` and `(task_id)`. A query that
//! orders or bounds by `ts` with no project therefore reads the whole table,
//! and that table is tens of GB on a busy install: one retention batch took
//! ~100 s. An index on `ts` would have to be built by exactly such a scan, at
//! start-up. So a read over all projects is instead one `(project_id, ts)`
//! range per project, MERGED in `(ts, id)` order here.
//!
//! `quarantined_at` is stored after `payload_json`, so testing it on a row
//! reads that row's whole payload. Counts go through the partial index on it
//! instead.
//!
//! Every function takes a plain `&Connection`: the callers pass the one
//! [`Db::with_read_conn`](super::Db::with_read_conn) lends them.

use std::collections::HashSet;

use rusqlite::{params, Connection, OptionalExtension, Row, ToSql};

use super::rl_events::{PruneScope, RlEvent};

/// `NULL` (events written before their project was registered) is a scope.
type Scope = Option<String>;

/// A row's `(ts, id)` and its value.
type Keyed<T> = ((i64, i64), T);

pub(super) type SqlParams = Vec<Box<dyn ToSql>>;

/// The columns [`event_from_row`] reads, in its order.
pub(super) const EVENT_COLUMNS: &str =
    "id, event_type, schema_version, ts, project_id, project_name, \
     task_id, task_type, embedding_source, embedding_dim, \
     embedding_model, payload_json, quarantined_at, quarantine_reason";

const FIRST_PROJECT_SQL: &str = "SELECT project_id FROM rl_events
      WHERE project_id IS NOT NULL ORDER BY project_id LIMIT 1";
const NEXT_PROJECT_SQL: &str = "SELECT project_id FROM rl_events
      WHERE project_id > ?1 ORDER BY project_id LIMIT 1";

/// Whether `project` is a row of `projects` (its primary key).
const REGISTERED_SQL: &str = "SELECT 1 FROM projects WHERE id = ?1";

fn is_registered(conn: &Connection, project: &str) -> Result<bool, String> {
    Ok(conn
        .query_row(REGISTERED_SQL, params![project], |_| Ok(()))
        .optional()
        .map_err(|e| format!("rl_events projects: {}", e))?
        .is_some())
}

/// One scope's rows, oldest first. `IS` also matches the NULL scope, and
/// SQLite uses the index for it like for `=`.
const OLDEST_FIRST_SQL: &str = "SELECT ts, id, task_id FROM rl_events
      WHERE project_id IS ?1 ORDER BY ts, id";

pub(super) fn event_from_row(row: &Row<'_>) -> rusqlite::Result<RlEvent> {
    Ok(RlEvent {
        id: row.get(0)?,
        event_type: row.get(1)?,
        schema_version: row.get(2)?,
        ts_ms: row.get(3)?,
        project_id: row.get(4)?,
        project_name: row.get(5)?,
        task_id: row.get(6)?,
        task_type: row.get(7)?,
        embedding_source: row.get(8)?,
        embedding_dim: row.get(9)?,
        embedding_model: row.get(10)?,
        payload_json: row.get(11)?,
        quarantined_at: row.get(12)?,
        quarantine_reason: row.get(13)?,
    })
}

/// `?,?,…` for an `IN` list of `n` values.
pub(super) fn placeholders(n: usize) -> String {
    vec!["?"; n].join(",")
}

/// Every `project_id` present in `rl_events` plus the NULL scope, found by
/// skipping through the `(project_id, ts)` index: one search per project.
/// Read from `rl_events`, not from `projects`: events outlive their project.
pub(super) fn all_scopes(conn: &Connection) -> Result<Vec<Scope>, String> {
    let err = |e: rusqlite::Error| format!("rl_events projects: {}", e);
    let mut scopes: Vec<Scope> = vec![None];
    let mut next: Option<String> = conn
        .query_row(FIRST_PROJECT_SQL, [], |r| r.get(0))
        .optional()
        .map_err(err)?;
    while let Some(project) = next {
        next = conn
            .query_row(NEXT_PROJECT_SQL, params![project], |r| r.get(0))
            .optional()
            .map_err(err)?;
        scopes.push(Some(project));
    }
    Ok(scopes)
}

/// Run `queries`, each returning rows already sorted by `(ts, id)`, and hand
/// the rows to `visit` in that order across all of them (`newest_first`:
/// descending), until it returns `false`. `read` yields a row's `(ts, id)` and
/// value. Rows are fetched lazily: one ahead per query.
pub(super) fn merge_by_ts<T>(
    conn: &Connection,
    queries: &[(String, SqlParams)],
    newest_first: bool,
    read: fn(&Row<'_>) -> rusqlite::Result<Keyed<T>>,
    mut visit: impl FnMut((i64, i64), T) -> bool,
) -> Result<(), String> {
    let err = |e: rusqlite::Error| format!("rl_events read: {}", e);
    let mut stmts = Vec::with_capacity(queries.len());
    for (sql, _) in queries {
        stmts.push(conn.prepare(sql).map_err(err)?);
    }
    let mut cursors = Vec::with_capacity(queries.len());
    for (stmt, (_, p)) in stmts.iter_mut().zip(queries) {
        let refs: Vec<&dyn ToSql> = p.iter().map(|b| b.as_ref()).collect();
        let mut rows = stmt.query_map(refs.as_slice(), read).map_err(err)?;
        if let Some(head) = rows.next().transpose().map_err(err)? {
            cursors.push((head, rows));
        }
    }
    loop {
        let positions = cursors.iter().enumerate().map(|(i, c)| (c.0 .0, i));
        let next = if newest_first {
            positions.max()
        } else {
            positions.min()
        };
        let Some((_, i)) = next else { return Ok(()) };
        let following = cursors[i].1.next().transpose().map_err(err)?;
        let (key, value) = match following {
            Some(row) => std::mem::replace(&mut cursors[i].0, row),
            None => cursors.swap_remove(i).0,
        };
        if !visit(key, value) {
            return Ok(());
        }
    }
}

/// `SELECT COUNT(*)` for one filter combination. `project` is `None` when the
/// caller does not filter by project at all.
fn count_query(
    project: Option<&Scope>,
    event_type: Option<&str>,
    since_ms: Option<i64>,
    only_quarantined: bool,
) -> (String, SqlParams) {
    let mut sql = String::from("SELECT COUNT(*) FROM rl_events");
    let mut p: SqlParams = Vec::new();
    if only_quarantined {
        // Named, or a project filter makes SQLite prefer `(project_id, ts)`
        // and read every payload of the project for `quarantined_at`.
        sql.push_str(" INDEXED BY idx_rl_events_quarantined WHERE quarantined_at IS NOT NULL");
    } else {
        sql.push_str(" WHERE 1=1");
    }
    if let Some(scope) = project {
        sql.push_str(" AND project_id IS ?");
        p.push(Box::new(scope.clone()));
    }
    if let Some(et) = event_type {
        sql.push_str(" AND event_type = ?");
        p.push(Box::new(et.to_string()));
    }
    if let Some(s) = since_ms {
        sql.push_str(" AND ts >= ?");
        p.push(Box::new(s));
    }
    (sql, p)
}

/// The queries whose counts add up to the filtered count: one, or one per
/// project when neither a project nor an event type narrows it to an index.
fn count_queries(
    conn: &Connection,
    project_id: Option<&str>,
    event_type: Option<&str>,
    since_ms: Option<i64>,
    only_quarantined: bool,
) -> Result<Vec<(String, SqlParams)>, String> {
    let one = |s: Option<&Scope>| count_query(s, event_type, since_ms, only_quarantined);
    Ok(match project_id {
        Some(pid) => vec![one(Some(&Some(pid.to_string())))],
        None if event_type.is_some() || only_quarantined => vec![one(None)],
        None => all_scopes(conn)?.iter().map(|s| one(Some(s))).collect(),
    })
}

/// Count events; `only_quarantined` counts just the marked ones.
pub(super) fn count(
    conn: &Connection,
    project_id: Option<&str>,
    event_type: Option<&str>,
    since_ms: Option<i64>,
    only_quarantined: bool,
) -> Result<i64, String> {
    let mut total = 0i64;
    for (sql, p) in count_queries(conn, project_id, event_type, since_ms, only_quarantined)? {
        let refs: Vec<&dyn ToSql> = p.iter().map(|b| b.as_ref()).collect();
        total += conn
            .query_row(&sql, refs.as_slice(), |r| r.get::<_, i64>(0))
            .map_err(|e| format!("count_rl_events: {}", e))?;
    }
    Ok(total)
}

/// Choose a prune batch and read it: the up to `max_tasks` task groups with
/// the oldest rows outside the bounds, every row of each inside `scope`. The
/// bounds are those of `Db::prune_rl_events`; a non-positive `max_rows` is
/// "no row cap", never "keep nothing".
///
/// Both bounds cover a PREFIX of the rows in `(ts, id)` order — `ts <
/// cutoff_ms`, and all but the newest `max_rows` — so one walk from the oldest
/// row serves both and stops at the first row neither covers.
///
/// `conn` must show one snapshot throughout: the row count and the walk belong
/// together.
pub(super) fn select_victims(
    conn: &Connection,
    cutoff_ms: Option<i64>,
    max_rows: Option<i64>,
    scope: &PruneScope,
    max_tasks: usize,
) -> Result<Vec<RlEvent>, String> {
    let scopes = scopes_of(conn, scope)?;
    // Rows outside the newest `keep`, counted from the oldest.
    let excess = match max_rows.filter(|&k| k > 0) {
        Some(keep) => count_scopes(conn, &scopes)? - keep,
        None => 0,
    };
    let queries: Vec<(String, SqlParams)> = scopes
        .into_iter()
        .map(|s| (OLDEST_FIRST_SQL.to_string(), vec![Box::new(s) as _]))
        .collect();

    let mut task_ids: Vec<String> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    let mut rank = 0i64;
    merge_by_ts(
        conn,
        &queries,
        false,
        |r| Ok(((r.get(0)?, r.get(1)?), r.get::<_, String>(2)?)),
        |(ts, _id), task| {
            if !(cutoff_ms.is_some_and(|c| ts < c) || rank < excess) {
                return false;
            }
            rank += 1;
            if seen.insert(task.clone()) {
                task_ids.push(task);
            }
            task_ids.len() < max_tasks
        },
    )
    .map_err(|e| format!("prune_rl_events (select): {}", e))?;

    rows_of_tasks(conn, &task_ids, scope)
}

/// The `(project_id, ts)` index ranges a walk over `scope` reads. `Unowned`
/// keeps the NULL scope and every project that is no longer registered.
fn scopes_of(conn: &Connection, scope: &PruneScope) -> Result<Vec<Scope>, String> {
    Ok(match scope {
        PruneScope::Project(pid) => vec![Some(pid.clone())],
        PruneScope::All => all_scopes(conn)?,
        PruneScope::Unowned => {
            let mut scopes = Vec::new();
            for s in all_scopes(conn)? {
                match &s {
                    None => scopes.push(s),
                    Some(p) if !is_registered(conn, p)? => scopes.push(s),
                    Some(_) => {}
                }
            }
            scopes
        }
    })
}

/// Rows in these scopes.
fn count_scopes(conn: &Connection, scopes: &[Scope]) -> Result<i64, String> {
    let mut total = 0i64;
    for s in scopes {
        let (sql, p) = count_query(Some(s), None, None, false);
        let refs: Vec<&dyn ToSql> = p.iter().map(|b| b.as_ref()).collect();
        total += conn
            .query_row(&sql, refs.as_slice(), |r| r.get::<_, i64>(0))
            .map_err(|e| format!("count_rl_events: {}", e))?;
    }
    Ok(total)
}

/// `task_id IN (…)` and the rows it must stay inside: the task is completed
/// only within `scope`, so a task that spans two projects moves the part the
/// scope owns and leaves the rest.
fn rows_of_tasks_sql(n: usize, scope: &PruneScope) -> String {
    // Unary `+` keeps the project filter off the index: SQLite would else
    // walk the whole project rather than look the tasks up.
    let scope = match scope {
        PruneScope::Project(_) => " AND +project_id = ?",
        PruneScope::Unowned => {
            " AND (project_id IS NULL OR NOT EXISTS \
             (SELECT 1 FROM projects WHERE id = rl_events.project_id))"
        }
        PruneScope::All => "",
    };
    format!(
        "SELECT {} FROM rl_events WHERE task_id IN ({}){} ORDER BY id ASC",
        EVENT_COLUMNS,
        placeholders(n),
        scope
    )
}

/// EVERY row of `task_ids` inside `scope`, so the archive carries whole
/// retrieval↔citation pairs.
fn rows_of_tasks(
    conn: &Connection,
    task_ids: &[String],
    scope: &PruneScope,
) -> Result<Vec<RlEvent>, String> {
    let err = |e: rusqlite::Error| format!("prune_rl_events (victim rows): {}", e);
    let mut out: Vec<RlEvent> = Vec::new();
    for chunk in task_ids.chunks(400) {
        let mut stmt = conn
            .prepare(&rows_of_tasks_sql(chunk.len(), scope))
            .map_err(err)?;
        let mut p: Vec<&dyn ToSql> = chunk.iter().map(|t| t as &dyn ToSql).collect();
        if let PruneScope::Project(pid) = scope {
            p.push(pid);
        }
        for row in stmt.query_map(p.as_slice(), event_from_row).map_err(err)? {
            out.push(row.map_err(err)?);
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::super::rl_events::{count_ids_sql, delete_ids_sql, list_queries};
    use super::super::Db;
    use super::*;

    /// SQLite's plan for `sql`, one line per step.
    fn plan(conn: &Connection, sql: &str) -> Vec<String> {
        let mut stmt = conn
            .prepare(&format!("EXPLAIN QUERY PLAN {sql}"))
            .unwrap_or_else(|e| panic!("{sql}: {e}"));
        // The plan does not depend on the values; unbound parameters are NULL.
        let mut rows = stmt.raw_query();
        let mut out = Vec::new();
        while let Some(r) = rows.next().unwrap() {
            out.push(r.get::<_, String>(3).unwrap());
        }
        out
    }

    fn assert_no_scan(conn: &Connection, sql: &str) -> Vec<String> {
        let steps = plan(conn, sql);
        assert!(!steps.is_empty(), "no plan for {sql}");
        assert!(
            !steps.iter().any(|s| s.contains("SCAN rl_events")),
            "{sql}\nreads the whole table: {steps:?}"
        );
        steps
    }

    /// The selection as it was before v0.2.112, verbatim: the reference.
    fn old_victim_tasks(
        conn: &Connection,
        cutoff: Option<i64>,
        keep: Option<i64>,
        project: Option<&str>,
        cap: usize,
    ) -> Vec<String> {
        let mut out: Vec<String> = Vec::new();
        let mut run = |sql: &str, p: &[&dyn ToSql]| {
            let mut stmt = conn.prepare(sql).unwrap();
            for t in stmt.query_map(p, |r| r.get::<_, String>(0)).unwrap() {
                let t = t.unwrap();
                if !out.contains(&t) {
                    out.push(t);
                }
            }
        };
        let cap_i = cap as i64;
        if let Some(c) = cutoff {
            match project {
                Some(pid) => run(OLD_CUTOFF_SCOPED, params![c, pid, cap_i]),
                None => run(OLD_CUTOFF_ALL, params![c, cap_i]),
            }
        }
        if let Some(k) = keep.filter(|&k| k > 0) {
            match project {
                Some(pid) => run(OLD_ROWCAP_SCOPED, params![pid, k, cap_i]),
                None => run(OLD_ROWCAP_ALL, params![k, cap_i]),
            }
        }
        out.truncate(cap);
        out
    }

    const OLD_CUTOFF_SCOPED: &str = "SELECT task_id FROM rl_events
          WHERE ts < ?1 AND project_id = ?2
          GROUP BY task_id ORDER BY MIN(ts) ASC LIMIT ?3";
    const OLD_CUTOFF_ALL: &str = "SELECT task_id FROM rl_events
          WHERE ts < ?1
          GROUP BY task_id ORDER BY MIN(ts) ASC LIMIT ?2";
    const OLD_ROWCAP_SCOPED: &str = "SELECT task_id FROM rl_events
          WHERE project_id = ?1
            AND id NOT IN (SELECT id FROM rl_events WHERE project_id = ?1
                            ORDER BY ts DESC, id DESC LIMIT ?2)
          GROUP BY task_id ORDER BY MIN(ts) ASC LIMIT ?3";
    const OLD_ROWCAP_ALL: &str = "SELECT task_id FROM rl_events
          WHERE id NOT IN (SELECT id FROM rl_events
                            ORDER BY ts DESC, id DESC LIMIT ?1)
          GROUP BY task_id ORDER BY MIN(ts) ASC LIMIT ?2";

    /// 300 rows, 3 projects + NULL, ~110 tasks of 1..n rows, some spanning two
    /// projects, timestamps unique and unrelated to the insert order.
    fn seed_mixed(db: &Db) {
        let guard = db.lock();
        for i in 0..300i64 {
            let ts = 1_000 + (i * 7_919) % 300; // 7919 is coprime with 300
            let project = [None, Some("pa"), Some("pb"), Some("pc")][(i % 11 % 4) as usize];
            guard
                .execute(
                    "INSERT INTO rl_events (event_type, ts, project_id, task_id, payload_json,
                                            quarantined_at)
                     VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
                    params![
                        if i % 3 == 0 { "citation" } else { "retrieval" },
                        ts,
                        project,
                        format!("t{}", (i * 13) % 110),
                        format!("{{\"i\":{i}}}"),
                        (i % 17 == 0).then_some(5i64),
                    ],
                )
                .unwrap();
        }
    }

    #[test]
    fn no_prune_query_reads_the_whole_table() {
        let db = Db::open_in_memory().unwrap();
        seed_mixed(&db);
        let conn = db.lock();
        // The reference really has the defect this test is about.
        assert!(plan(&conn, OLD_CUTOFF_ALL)
            .iter()
            .any(|s| s.contains("SCAN rl_events")));

        for sql in [FIRST_PROJECT_SQL, NEXT_PROJECT_SQL] {
            assert_no_scan(&conn, sql);
        }
        let walk = assert_no_scan(&conn, OLDEST_FIRST_SQL);
        assert!(walk[0].contains("idx_rl_events_project_ts"), "{walk:?}");
        assert!(
            !walk.iter().any(|s| s.contains("TEMP B-TREE")),
            "the index must already deliver the order: {walk:?}"
        );
        let scopes = [
            PruneScope::All,
            PruneScope::Unowned,
            PruneScope::Project("pa".to_string()),
        ];
        for scope in &scopes {
            let steps = assert_no_scan(&conn, &rows_of_tasks_sql(3, scope));
            assert!(steps[0].contains("idx_rl_events_task_id"), "{steps:?}");
        }
        assert_no_scan(&conn, REGISTERED_SQL);
        for (sql, _) in count_queries(&conn, None, None, None, false).unwrap() {
            let steps = assert_no_scan(&conn, &sql);
            assert!(steps[0].contains("COVERING INDEX"), "{steps:?}");
        }
        for sql in [delete_ids_sql(3), count_ids_sql(3)] {
            let steps = assert_no_scan(&conn, &sql);
            assert!(steps[0].contains("INTEGER PRIMARY KEY"), "{steps:?}");
        }
    }

    /// The hub's GET routes reach these with any combination of filters.
    #[test]
    fn no_count_or_list_filter_reads_the_whole_table() {
        let db = Db::open_in_memory().unwrap();
        seed_mixed(&db);
        let conn = db.lock();
        for project in [None, Some("pa")] {
            for event_type in [None, Some("citation")] {
                for since in [None, Some(1_100)] {
                    for quarantined in [false, true] {
                        for (sql, _) in
                            count_queries(&conn, project, event_type, since, quarantined).unwrap()
                        {
                            assert_no_scan(&conn, &sql);
                        }
                        let lists = list_queries(
                            &conn,
                            project,
                            event_type,
                            since,
                            None,
                            Some((1_200, 7)),
                            10,
                            quarantined,
                        )
                        .unwrap();
                        for (sql, _) in lists {
                            let steps = assert_no_scan(&conn, &sql);
                            assert!(
                                !steps.iter().any(|s| s.contains("TEMP B-TREE")),
                                "{sql}\nsorts payloads: {steps:?}"
                            );
                        }
                    }
                }
            }
        }
    }

    /// Same victims as the old queries: every bound, scope and batch size.
    #[test]
    fn victims_equal_the_old_selection() {
        let db = Db::open_in_memory().unwrap();
        seed_mixed(&db);
        let conn = db.lock();
        let bounds = [
            (Some(1_120), None),
            (None, Some(200)),
            (Some(1_050), Some(100)),
            (Some(1_250), Some(280)),
            (Some(0), None),
            (None, Some(10_000)),
            (Some(9_999), None),
            (Some(1_050), Some(0)),
        ];
        let mut checked = 0;
        for (project, scope) in [
            (None, PruneScope::All),
            (Some("pa"), PruneScope::Project("pa".to_string())),
            (Some("pc"), PruneScope::Project("pc".to_string())),
            (Some("unknown"), PruneScope::Project("unknown".to_string())),
        ] {
            for (cutoff, keep) in bounds {
                for cap in [1, 7, 60, 500] {
                    let tasks = old_victim_tasks(&conn, cutoff, keep, project, cap);
                    let mut want: Vec<i64> = Vec::new();
                    for t in &tasks {
                        let mut stmt = conn
                            .prepare(
                                "SELECT id FROM rl_events
                                  WHERE task_id = ?1 AND (?2 IS NULL OR project_id = ?2)",
                            )
                            .unwrap();
                        want.extend(
                            stmt.query_map(params![t, project], |r| r.get::<_, i64>(0))
                                .unwrap()
                                .map(|r| r.unwrap()),
                        );
                    }
                    want.sort_unstable();
                    let mut got: Vec<i64> = select_victims(&conn, cutoff, keep, &scope, cap)
                        .unwrap()
                        .iter()
                        .map(|e| e.id)
                        .collect();
                    got.sort_unstable();
                    assert_eq!(
                        got, want,
                        "project={project:?} cutoff={cutoff:?} keep={keep:?} cap={cap}"
                    );
                    checked += want.len();
                }
            }
        }
        assert!(checked > 1_000, "the comparison must not be vacuous");
    }

    /// The whole prune on a launcher.db file, all projects at once: exactly the
    /// old victims are archived and deleted, every other row stays, and each
    /// read (selection, count, list) used its own connection rather than the
    /// shared one.
    #[test]
    fn unscoped_prune_moves_exactly_the_old_victims() {
        use std::collections::BTreeSet;
        use std::io::BufRead;
        crate::test_env::with_state_dir(|_root| {
            let db = Db::open().expect("open");
            seed_mixed(&db);
            let path = crate::db::read_conn::file_of(&db.lock()).unwrap();
            let opened = || crate::db::read_conn::readers_opened(&path);

            let (victims, others): (BTreeSet<i64>, BTreeSet<i64>) = {
                let conn = db.lock();
                let tasks = old_victim_tasks(&conn, Some(1_050), None, None, 500);
                let mut stmt = conn.prepare("SELECT id, task_id FROM rl_events").unwrap();
                let rows: Vec<(i64, String)> = stmt
                    .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))
                    .unwrap()
                    .map(|r| r.unwrap())
                    .collect();
                let (v, o): (Vec<_>, Vec<_>) =
                    rows.into_iter().partition(|(_, t)| tasks.contains(t));
                (
                    v.into_iter().map(|r| r.0).collect(),
                    o.into_iter().map(|r| r.0).collect(),
                )
            };
            assert!(!victims.is_empty() && !others.is_empty());

            let arch = tempfile::tempdir().unwrap();
            let before = opened();
            let deleted = db
                .prune_rl_events(Some(1_050), None, &PruneScope::All, arch.path())
                .unwrap();
            assert_eq!(opened(), before + 1, "the selection has its own connection");
            assert_eq!(deleted as usize, victims.len());

            let mut archived = BTreeSet::new();
            let mut projects = BTreeSet::new();
            for file in std::fs::read_dir(arch.path()).unwrap() {
                let gz = flate2::read::GzDecoder::new(
                    std::fs::File::open(file.unwrap().path()).unwrap(),
                );
                for line in std::io::BufReader::new(gz).lines() {
                    let row: serde_json::Value = serde_json::from_str(&line.unwrap()).unwrap();
                    assert!(archived.insert(row["id"].as_i64().unwrap()));
                    projects.insert(row["project_id"].to_string());
                }
            }
            assert_eq!(archived, victims);
            assert_eq!(projects.len(), 4, "NULL and all three: {projects:?}");

            let before = opened();
            let left = db
                .list_rl_events(None, None, None, None, 1_000, true)
                .unwrap();
            assert_eq!(left.iter().map(|e| e.id).collect::<BTreeSet<_>>(), others);
            assert_eq!(
                db.count_rl_events(None, None, None, None).unwrap() as usize,
                others.len()
            );
            assert_eq!(opened(), before + 2);
        });
    }

    /// Counts and lists give what one plain query over the table gives.
    #[test]
    fn counts_and_lists_equal_a_plain_query() {
        let db = Db::open_in_memory().unwrap();
        seed_mixed(&db);
        const WHERE: &str = "(?1 IS NULL OR project_id = ?1) AND (?2 IS NULL OR event_type = ?2)
               AND (?3 IS NULL OR ts >= ?3)
               AND (?4 IS NULL OR (quarantined_at IS NOT NULL) = ?4)";
        for project in [None, Some("pb")] {
            for et in [None, Some("retrieval")] {
                for since in [None, Some(1_150)] {
                    for quarantined in [None, Some(true), Some(false)] {
                        let want: i64 = db
                            .lock()
                            .query_row(
                                &format!("SELECT COUNT(*) FROM rl_events WHERE {WHERE}"),
                                params![project, et, since, quarantined],
                                |r| r.get(0),
                            )
                            .unwrap();
                        let got = db.count_rl_events(project, et, since, quarantined).unwrap();
                        assert_eq!(got, want, "{project:?} {et:?} {since:?} {quarantined:?}");
                    }
                    let want: Vec<i64> = {
                        let guard = db.lock();
                        let mut stmt = guard
                            .prepare(&format!(
                                "SELECT id FROM rl_events WHERE {WHERE}
                                  ORDER BY ts DESC, id DESC LIMIT 40"
                            ))
                            .unwrap();
                        let rows = stmt
                            .query_map(params![project, et, since, Some(false)], |r| r.get(0))
                            .unwrap();
                        rows.map(|r| r.unwrap()).collect()
                    };
                    let got: Vec<i64> = db
                        .list_rl_events(project, et, since, None, 40, false)
                        .unwrap()
                        .iter()
                        .map(|e| e.id)
                        .collect();
                    assert_eq!(got, want, "{project:?} {et:?} {since:?}");
                }
            }
        }
    }

    /// Four kinds of rows: two registered projects, no project, and a project
    /// that is no longer registered.
    fn seed_scopes(db: &Db) {
        seed_mixed(db);
        for id in ["pa", "pb"] {
            db.insert_project(
                id,
                id,
                &format!("/tmp/{id}"),
                crate::db::models::ProjectHost::Base,
                id,
            )
            .unwrap();
        }
    }

    /// The rows left after a prune with these bounds, by scope: NULL, `pa`,
    /// `pb` (registered) and `pc` (not registered).
    fn left_by_scope(db: &Db) -> Vec<usize> {
        [
            "project_id IS NULL",
            "project_id = 'pa'",
            "project_id = 'pb'",
            "project_id = 'pc'",
        ]
        .into_iter()
        .map(|cond| {
            db.lock()
                .query_row(
                    &format!("SELECT COUNT(*) FROM rl_events WHERE {cond}"),
                    [],
                    |r| r.get::<_, i64>(0),
                )
                .unwrap() as usize
        })
        .collect()
    }

    /// Each scope moves only its own rows and leaves every other row alone:
    /// `Unowned` (what a session with no known project may prune) takes the
    /// NULL and the unregistered rows and never a registered project's.
    #[test]
    fn each_scope_moves_exactly_its_rows() {
        let db = Db::open_in_memory().unwrap();
        seed_scopes(&db);
        let before = left_by_scope(&db);
        assert!(before.iter().all(|&n| n > 0), "{before:?}");
        let arch = tempfile::tempdir().unwrap();
        let bounds = [
            (Some(1_150), None),
            (None, Some(120)),
            (Some(1_150), Some(120)),
        ];

        // Unowned: NULL and pc shrink, pa and pb are untouched.
        for (cutoff, keep) in bounds {
            let db = Db::open_in_memory().unwrap();
            seed_scopes(&db);
            let mut deleted = 0;
            for _ in 0..50 {
                let n = db
                    .prune_rl_events(cutoff, keep, &PruneScope::Unowned, arch.path())
                    .unwrap();
                deleted += n;
                if n == 0 {
                    break;
                }
            }
            let after = left_by_scope(&db);
            assert_eq!(after[1], before[1], "registered pa lost rows: {after:?}");
            assert_eq!(after[2], before[2], "registered pb lost rows: {after:?}");
            assert!(after[0] < before[0] && after[3] < before[3], "{after:?}");
            assert_eq!(
                deleted as usize,
                before[0] + before[3] - after[0] - after[3],
                "the count is the rows that moved"
            );
        }

        // Project pa: only pa shrinks.
        let db = Db::open_in_memory().unwrap();
        seed_scopes(&db);
        let n = db
            .prune_rl_events(
                Some(1_150),
                None,
                &PruneScope::Project("pa".to_string()),
                arch.path(),
            )
            .unwrap();
        let after = left_by_scope(&db);
        assert_eq!(n as usize, before[1] - after[1]);
        assert_eq!(after[0], before[0]);
        assert_eq!(after[2], before[2]);
        assert_eq!(after[3], before[3]);

        // All: every scope shrinks.
        let db = Db::open_in_memory().unwrap();
        seed_scopes(&db);
        let mut deleted = 0;
        for _ in 0..50 {
            let n = db
                .prune_rl_events(Some(1_150), None, &PruneScope::All, arch.path())
                .unwrap();
            deleted += n;
            if n == 0 {
                break;
            }
        }
        let after = left_by_scope(&db);
        assert!(after.iter().zip(&before).all(|(a, b)| a < b), "{after:?}");
        assert_eq!(
            deleted as usize,
            before.iter().sum::<usize>() - after.iter().sum::<usize>()
        );
    }

    /// The row cap counts the scope's own rows: `Unowned` with a cap of one
    /// keeps at most one unowned row, and no registered row moves to satisfy
    /// it (a cap counted over every project would take them all).
    #[test]
    fn unowned_row_cap_leaves_registered_rows_alone() {
        let db = Db::open_in_memory().unwrap();
        seed_scopes(&db);
        let before = left_by_scope(&db);
        let arch = tempfile::tempdir().unwrap();
        let mut deleted = 0;
        for _ in 0..50 {
            let n = db
                .prune_rl_events(None, Some(1), &PruneScope::Unowned, arch.path())
                .unwrap();
            deleted += n;
            if n == 0 {
                break;
            }
        }
        let after = left_by_scope(&db);
        assert!(after[0] + after[3] <= 1, "{after:?}");
        assert_eq!(&after[1..3], &before[1..3], "{after:?}");
        assert_eq!(
            deleted as usize,
            before[0] + before[3] - after[0] - after[3]
        );
    }

    /// A task that spans an unowned and a registered project moves only its
    /// unowned rows: the task is completed inside the scope, never outside.
    /// Not being able to read `projects` is an error, never "nobody is
    /// registered": nothing is archived or deleted.
    #[test]
    fn unowned_prune_without_a_readable_projects_table_deletes_nothing() {
        let db = Db::open_in_memory().unwrap();
        seed_scopes(&db);
        let before = left_by_scope(&db);
        db.lock()
            .execute_batch("PRAGMA foreign_keys = OFF; ALTER TABLE projects RENAME TO gone;")
            .unwrap();
        let arch = tempfile::tempdir().unwrap();
        assert!(db
            .prune_rl_events(Some(i64::MAX), None, &PruneScope::Unowned, arch.path())
            .is_err());
        assert_eq!(left_by_scope(&db), before);
        assert_eq!(std::fs::read_dir(arch.path()).unwrap().count(), 0);
    }

    #[test]
    fn unowned_scope_completes_a_task_inside_the_scope() {
        let db = Db::open_in_memory().unwrap();
        seed_scopes(&db);
        db.lock()
            .execute(
                "INSERT INTO rl_events (event_type, ts, project_id, task_id, payload_json)
                 VALUES ('retrieval', 1_050, 'pc', 'span', '{}'),
                        ('citation',  1_060, NULL,  'span', '{}'),
                        ('citation',  1_100, 'pa',  'span', '{}')",
                [],
            )
            .unwrap();
        let ids = |cond: &str| -> Vec<i64> {
            let guard = db.lock();
            let mut stmt = guard
                .prepare(&format!(
                    "SELECT id FROM rl_events WHERE task_id = 'span' AND {cond}"
                ))
                .unwrap();
            let mut v: Vec<i64> = stmt
                .query_map([], |r| r.get(0))
                .unwrap()
                .map(|r| r.unwrap())
                .collect();
            v.sort_unstable();
            v
        };
        let registered = ids("project_id = 'pa'");
        let unowned = ids("(project_id IS NULL OR project_id = 'pc')");
        assert_eq!((registered.len(), unowned.len()), (1, 2));

        let arch = tempfile::tempdir().unwrap();
        let deleted = db
            .prune_rl_events(Some(1_150), None, &PruneScope::Unowned, arch.path())
            .unwrap();
        assert!(deleted > 0);
        assert_eq!(
            ids("project_id = 'pa'"),
            registered,
            "the registered row stayed"
        );
        assert!(ids("(project_id IS NULL OR project_id = 'pc')").is_empty());

        let mut archived: Vec<i64> = Vec::new();
        for file in std::fs::read_dir(arch.path()).unwrap() {
            let gz =
                flate2::read::GzDecoder::new(std::fs::File::open(file.unwrap().path()).unwrap());
            for line in std::io::BufRead::lines(std::io::BufReader::new(gz)) {
                let row: serde_json::Value = serde_json::from_str(&line.unwrap()).unwrap();
                if row["task_id"] == "span" {
                    archived.push(row["id"].as_i64().unwrap());
                }
            }
        }
        archived.sort_unstable();
        assert_eq!(archived, unowned, "the whole unowned part moved");
    }

    /// The archive name says which scope it holds.
    #[test]
    fn archive_name_names_the_scope() {
        for (scope, tag) in [
            (PruneScope::Unowned, "unowned"),
            (PruneScope::All, "all"),
            (PruneScope::Project("pa".to_string()), "pa"),
        ] {
            let db = Db::open_in_memory().unwrap();
            seed_scopes(&db);
            let arch = tempfile::tempdir().unwrap();
            let n = db
                .prune_rl_events(Some(1_150), None, &scope, arch.path())
                .unwrap();
            assert!(n > 0, "{tag}");
            let names: Vec<String> = std::fs::read_dir(arch.path())
                .unwrap()
                .map(|e| e.unwrap().file_name().to_string_lossy().to_string())
                .collect();
            assert_eq!(names.len(), 1, "{tag}: {names:?}");
            assert!(names[0].contains(&format!("-{tag}-")), "{names:?}");
        }
    }
}
