# Activity registry and tray panel

The launcher has ONE place where long-running operations report what they
are doing: the activity registry. The tray icon (dot + tooltip), the tray's
activity panel and the in-page two-line progress display all read it.

This page is for whoever wires a new operation into it.

## The pieces

| Piece | Where | What it does |
|---|---|---|
| Registry | `launcher/src-tauri/vct-launcher-core/src/activity/mod.rs` | State machine (`queued → running → done / warning / failed`), 1 hour of recent items, throttled emit, the drop guard. Process-wide, no `AppHandle` needed. |
| Update all | `…/activity/update_all.rs` | The Update all run as one activity: the pure run state and the tracker the command and the per-project steps report through. |
| Tray decisions | `…/activity/tray_view.rs` | Pure functions: dot colour, tooltip, menu label, panel position, click toggle. |
| Panel show/hide | `…/activity/panel_state.rs` | Pure state machine: the panel is shown once its page reports itself loaded (`activity_panel_ready`), a focus loss right after a show is checked again, the second click of a double click keeps it open. |
| Bridge + panel window | `launcher/src-tauri/src/activity_panel.rs` | Registry → `activity://changed` event and tray; commands; the frameless panel window. |
| Tray | `launcher/src-tauri/src/tray.rs` | Left click = panel, right click = menu, `apply_activity` sets dot / tooltip / "Activity (…)" label. |
| Store | `launcher/src/lib/stores/activity.ts` | `activity` (Svelte readable of the snapshot), `refreshActivity()`. |
| Display | `launcher/src/lib/components/ProgressLines.svelte` | The two-line progress display. |
| Panel | `launcher/src/routes/activity/+page.svelte` | Running / Queued / Recent, "Open Launcher". |

## The two-line rule

Every running operation shows the same shape:

- **line 1** — the STEP: `Building image - step 18/34`
- **line 2** — what is really happening now, from live output:
  `Downloading torch-2.11.0 (2.4 GB)`
- **bar** — only when there is a real `done` / `total`.

Two things a caller never does:

- **Never invent a total.** No real total → pass none → no bar. A counter
  without a total is fine (`Progress::step(..).count(1120)`).
- **Never write elapsed time into the text.** The display appends
  `- 6 min` to line 2, computed from the activity's start time.

## Rust API (`vct_launcher_core::activity`)

```rust
pub struct ActivitySpec { pub id: String, pub kind: String, pub subject: String, pub title: String }
impl ActivitySpec { pub fn new(id, kind, subject, title) -> Self }   // each: impl Into<String>

pub struct Progress { pub line1: Option<String>, pub line2: Option<String>,
                      pub done: Option<u64>, pub total: Option<u64> }
impl Progress {
    pub fn step(line1: impl Into<String>) -> Self;       // line 1
    pub fn detail(self, line2: impl Into<String>) -> Self; // line 2
    pub fn of(self, done: u64, total: u64) -> Self;      // counter with a real total (bar)
    pub fn count(self, done: u64) -> Self;               // counter, total unknown (no bar)
}

pub fn queue(spec: ActivitySpec) -> bool;                // waiting for its turn
pub fn withdraw(id: &str) -> bool;                       // a queued one that will not run: removed
pub fn requeue(id: &str) -> bool;                        // a running one has to wait: queued again
pub fn resume(id: &str) -> bool;                         // its turn came: running, same start time
pub async fn queued_while(id, grace, wait) -> F::Output; // queued for as long as `wait` really lasts
pub fn start(spec: ActivitySpec) -> bool;                // running (queued before or not)
pub fn start_at(spec: ActivitySpec, started_at_ms: i64) -> bool; // found already running
pub fn progress(id: &str, progress: Progress) -> bool;   // replaces the previous report
pub fn finish_ok(id: &str) -> bool;
pub fn finish_warn(id: &str, warning: impl Display) -> bool; // done, with a warning
pub fn finish_err(id: &str, error: impl Display) -> bool;
pub fn finish<T, E: Display>(id: &str, result: &Result<T, E>) -> bool;
pub fn snapshot() -> ActivitySnapshot;
pub fn get(id: &str) -> Option<Activity>;

pub struct ActivityGuard;                                // ends its activity when dropped
impl ActivityGuard {
    pub fn start(spec: ActivitySpec) -> Self;
    pub fn interrupted_as(self, error: impl Into<String>) -> Self; // wording of a drop
    pub fn progress(&self, progress: Progress) -> bool;
    pub fn finish_ok(self) -> bool;
    pub fn finish_warn(self, warning: impl Display) -> bool;
    pub fn finish_err(self, error: impl Display) -> bool;
    pub fn finish<T, E: Display>(self, result: &Result<T, E>) -> bool;
}
```

Each call returns whether it changed anything. All of them are safe from any
thread, never panic, and return at once: the GUI event and the tray update
happen on another task, at most 4 times a second, and the last state is
always delivered.

- `id` — chosen by the caller, stable for the operation, unique among live
  operations: `"<kind-prefix>:<project id>[:<what>]"`, for example
  `module:<project_id>:<module_id>` (see `installer_engine::module_activity_id`).
  Starting or queueing an id that already FINISHED begins a new run in its
  place; one that is still queued or running is left as it is.
- `kind` — machine name, one per operation type (free text). The kinds in
  use are listed under "Operations wired today" below.
- `subject` — the project or module name the user knows.
- `title` — the operation in a few words: `Code graph`, `Module update`.
- `progress` replaces the previous report WHOLE: a report without a detail or
  a total clears them. It applies only to a running activity (it never
  starts or revives one).

### Example

```rust
use vct_launcher_core::activity::{self, ActivitySpec, Progress};

let id = format!("code_graph:{project_id}");
activity::start(ActivitySpec::new(&id, "code_graph_build", project_name, "Code graph"));
activity::progress(&id, Progress::step("Code graph: analysing files").detail(file).of(seen, total));
let result = run_the_build().await;
activity::finish(&id, &result);   // Ok → done, Err(e) → failed with e's text
```

For work that waits behind other work, call `activity::queue(spec)` when it
is scheduled and `activity::start(spec)` (same id) when it begins. A queued
activity that will not run after all is removed with `withdraw(id)` (it never
started, so it is not listed as finished). An operation that is already
running and then has to wait for a lane wraps the wait in
`queued_while(id, grace, wait)`: it is listed as queued only if the wait
lasts longer than `grace`, and is running again when the wait ends or is
dropped.

What is queued today:

- **Update all**: every chosen project that has not started yet
  (`update_bundle:<project id>`, queued by `RunHandle::queue` in
  `activity/update_all.rs`). A project the run passes over or never reaches
  is withdrawn.
- **Code-graph build**: while it waits for the embed-admission lane (other
  indexing is running), `commands/codegraph.rs`.
- **Knowledge sync**: while it waits for that lane or for another project's
  sync, `commands/kg_sync.rs`.

Not in the registry: the owed-work queue (jobs the machine still owes after
an install or an update). The launcher reads it only on demand, through a
Python status command, for Preferences > Services, which is where it is
shown.

Make sure every path ends the activity. An activity that is never finished
stays "running" in the panel, so an operation HOLDS an `ActivityGuard` (see
below) from its start to its result: `let job = ActivityGuard::start(spec)`,
then `job.finish(&result)`. A bare `start` ... `finish` pair is not enough:
a task that is dropped between the two (its caller went away) or that panics
never reaches the `finish`.

### Done with a warning

`finish_warn(id, text)` ends a run whose work IS usable but left something
the user should know: the status is `warning`, the text is in the activity's
`warning` field (`error` stays empty). It is amber in the panel
("done with a warning", the text under the row) and on the tray dot, never
red, and it is counted in the snapshot's `unseen_warnings` (not in
`unseen_failures`) until the panel is opened. The bar is left where it was
(a `finish_ok` fills it).

Use it when the result is still good to use; use `finish_err` when it is
not. Today:

- the module catalog fetch that gave up after its retries (the saved catalog
  is shown) — `module_catalog_client::fetch_module_catalog`;
- a module start whose default-weights download left
  `weights_download_deferred` set (the module runs, without its default
  weights) — `commands/modules.rs`;
- an Update all in which some projects failed and others were updated;
- a knowledge sync that stored some files and not others, and summaries that
  were not written because no summary service was available
  (`commands/knowledge_activity.rs`).

### The drop guard

`ActivityGuard::start(spec)` starts the activity and returns a value that
ends it when it goes away:

```rust
let job = ActivityGuard::start(ActivitySpec::new(id, "volume_migration", "VCO data", "Moving volumes"))
    .interrupted_as("the volume migration did not complete (Preferences > Volume location shows why)");
job.progress(Progress::step("Copying"));
copy_everything()?;          // an early return drops `job` → failed, with the text above
job.finish_ok();             // the one successful exit
```

- Dropped while the activity is still running — an early return (`?`), a
  cancelled task, a panic — the activity ends as FAILED with the error
  `interrupted` (`activity::INTERRUPTED`), or with the caller's own wording
  when `interrupted_as(..)` gave one.
- `finish_ok` / `finish_warn` / `finish_err` / `finish(&result)` consume the
  guard and record the real result; nothing more happens on drop.
- A guard created for an id that was ALREADY running does not own that run
  (`owns_run()` is false): it reports nothing and ends nothing.

Every operation the launcher runs itself holds one (the table under
"Operations wired today"). The one exception is a detached code-graph walk
(`commands/codegraph_detached_watch.rs`): the launcher does not run it, it
follows the walk's `code_graph_builds` row on a timer, and ends the activity
when the row stops being `running`.

### An operation found already running

`start_at(spec, started_at_ms)` is `start` for work that began before the
launcher noticed it — a detached code-graph walk started by the installer or
by the owed-work worker. The activity's start time is the operation's own
(the `code_graph_builds` row's `started_at`), so the elapsed minutes on line 2
are the walk's, not the time since the launcher was opened. A start time in
the future is "now"; an id that is already running keeps the start it has.
`commands/codegraph_detached_watch.rs` uses it.

## Operations wired today

Every `kind` and `id` in the code (`grep -rn "ActivitySpec::new"` under
`launcher/src-tauri`). Update all queues its projects, and a code-graph build
or a knowledge sync is queued while it waits for other indexing (see "What is queued today"
above); every other operation goes straight to `running`.

| Operation | `kind` | `id` | Title | Where |
|---|---|---|---|---|
| Module install | `module_install` | `module:<project id>:<module id>` | Module install | `installer_engine.rs` (`tracked`) |
| Module update | `module_update` | `module:<project id>:<module id>` | Module update | `installer_engine.rs` (`tracked`) |
| Module start (image rebuild, container start, default weights) | `module_start` | `module:<project id>:<module id>` (the same row as the install it follows) | Module start | `commands/module_start_progress.rs`, ended in `commands/modules.rs` / `commands/module_service.rs` |
| Module catalog fetch, from its first retry | `catalog_fetch` | `module_catalog` | Module catalog | `commands/module_catalog_client.rs` |
| Local model download (model ensure) | `model_download` | `model_ensure:<project id>` or `model_ensure:global` | Model download | `commands/dual_flags.rs` |
| Code-graph build, launcher-run or detached walk | `code_graph_build` | `code_graph:<project id>` | Code graph | `commands/codegraph.rs`, `commands/codegraph_detached_watch.rs` |
| Code-graph re-analyze (the "Re-analyze code graph" button) | `code_graph_reanalyze` | `code_graph_reanalyze:<project id>` | Code graph re-analyze | `commands/codegraph_reanalyze.rs` |
| Extra code folders: "Sync" on one folder, the re-index after a change | `code_graph_extras` | `code_graph_extras:<project id>` | Extra code folders | `commands/project_codegraph_extras.rs` |
| Code-graph parsers install | `codegraph_parsers_install` | `codegraph_parsers:install` | Code-graph parsers | `commands/codegraph_parsers.rs` |
| Knowledge sync ("Re-sync KG", a new project, an update) | `kg_sync` | `kg_sync:<project id>` | Knowledge sync | `commands/knowledge_activity.rs`, held in `commands/kg_sync.rs` |
| Knowledge summaries ("Re-build KG summaries") | `kg_summaries` | `kg_summaries:<project id>` | Knowledge summaries | `commands/knowledge_activity.rs`, held in `commands/kg_summary.rs` |
| KG duplicate scan | `kg_duplicates` | `kg_duplicates:<project id>` | Duplicate scan | `commands/orchestrator_core.rs` |
| Orchestrator install / update (`install.py`) | `install_step` | `orchestrator:install` | Orchestrator install / Orchestrator update | `commands/update_pipeline.rs` |
| Starting the services | `services_start` | `services:start` | Starting services | `commands/lifecycle.rs` |
| Volume migration | `volume_migration` | `volumes:migrate` | Moving volumes | `commands/storage_ux.rs` |
| Bundle update of one project | `update_bundle` | `update_bundle:<project id>` | Update bundle | `commands/projects_v2.rs` (`update_project_v2`) |
| Update all (the whole run) | `update_all` | `update_all` | Update all | `commands/projects_v2.rs` (`update_all_projects`), `activity/update_all.rs` |

Several ids are read by the GUI by name; each has a "must match" comment on
both sides (`codeGraphActivityId`, `bundleUpdateActivityId`,
`modelEnsureActivityId`, `duplicateScanActivityId`,
`MODULE_CATALOG_ACTIVITY_ID`, `UPDATE_ALL_ACTIVITY_ID`).

### Update all

`update_all_projects` is the one command behind the Projects page's
"Update all" button and the pop-up after an orchestrator update, so the run
is reported there, once:

- line 1 `Updating projects - 2 / 5`, with a real bar: finished projects
  (updated, failed or skipped) of chosen projects;
- line 2 the project being updated and its step: `MyProject - copying files`
  (each `update_bundle` step is forwarded by `report_bundle_step`);
- the end: done; done with a warning when some projects failed and at least
  one was updated; failed when projects failed and none was updated; failed
  `interrupted` when the command exits early.

Each project's own `update_bundle:<project id>` activity still runs under
it. `UpdateAllProjectsModal` shows the same two lines and bar at its top
(`overallProgress` in `update-all-progress.ts`).

## GUI API

- Event `activity://changed` — payload: the full `ActivitySnapshot`
  (`running`, `queued`, `recent`, `unseen_failures`, `unseen_warnings`,
  `counts_label`, `seq`). An activity's `status` is `queued`, `running`,
  `done`, `warning` or `failed`; `error` is set on `failed`, `warning` on
  `warning`.
- Command `activity_snapshot` — the same snapshot on demand.
- Types and helpers: `launcher/src/lib/activity/activity.ts`.

To show an operation's two lines on a page:

```svelte
<script lang="ts">
  import ProgressLines from '$lib/components/ProgressLines.svelte';
  import { activity } from '$lib/stores/activity';
  const job = $derived($activity.running.find((a) => a.id === `code_graph:${projectId}`));
</script>

{#if job}
  <ProgressLines line1={job.line1} line2={job.line2} done={job.done} total={job.total}
                 startedAtMs={job.started_at_ms} fallback={job.title} />
{/if}
```

`ProgressLines` does not depend on the registry: a component that already
has its own event (the module tile uses `module://install-progress`) passes
the same five values from there.

## Dialogs that can run in the background

"Re-analyze code graph" (`CodeGraphReanalysisModal.svelte`) and "Update all"
(`UpdateAllProjectsModal.svelte`) can be put away while they run. The shared
state and decisions are `src/lib/activity/minimized-runs.ts` (pure, tested in
`minimized-runs.test.ts`):

- **Minimise**: the "Run in background" button, and Escape or a click
  outside while the operation runs. The dialog hides (`DialogRoot` closed)
  but stays mounted with its state; a dismissal never CLOSES it mid-run.
- **Chip**: `MinimizedRunsHost.svelte` (root layout) shows one chip per
  minimised dialog, "<what> - in progress" then "<what> - finished".
- **Reopen**: the chip, the "Show" link on the operation's running row in the
  tray panel, or "Details" on its Recent row. The panel calls
  `activity_open_item` (`activity_panel.rs`), which brings the main window
  forward and emits `vct-activity-open` `{id}`; the host calls `openRun(id)`.
- **The dialog is gone** (the page that hosted it was left): `openRun` asks
  the host, which mounts the dialog with `attach`. An attached dialog never
  starts an operation: it shows the two lines of the running activity and,
  at the end, the outcome the registry recorded. A dialog opened by its own
  button while the operation is already running attaches the same way.

Which activities have such a dialog is `reopenableRun` (kinds `update_all`
and `code_graph_reanalyze`; a Rust test in `activity_panel.rs` keeps the
names in step). The orchestrator update's own dialog is deliberately not
one of them: the launcher restarts at the end of that update.

## Code graph: which button is which activity

Every way the launcher walks a project's code graph is an activity; the id,
kind and title of each are decided in one place,
`commands/codegraph_build_progress.rs::WalkEntry`, and a test there checks
that each entry point reaches the registry.

| What the user does | Command / path | Activity id | Shown as |
|---|---|---|---|
| Project page header: **Re-build code graph** | `rebuild_code_graph` → `spawn_build` → `run_build_task` | `code_graph:<project id>` | Code graph |
| Code-graph banner: **Retry build** / **Rebuild** | `rebuild_code_graph` (same path) | `code_graph:<project id>` | Code graph |
| Legacy collections dialog: rebuild after cleanup | `rebuild_code_graph` (same path) | `code_graph:<project id>` | Code graph |
| A new project, **Update bundle**, **Update all** (the build each project's update queues when its HEAD moved or a full walk is owed) | `projects_v2` → `spawn_build` → `run_build_task` | `code_graph:<project id>` | Code graph |
| Launcher start with builds left pending | `resume_pending_builds` → `spawn_resumed_build` → `run_build_task` | `code_graph:<project id>` | Code graph |
| A walk another process runs (the resync after an install or an update, the owed-work worker) | `codegraph_detached_watch` (follows the `code_graph_builds` row) | `code_graph:<project id>` | Code graph |
| Project page, Knowledge & code graph tab: **Re-analyze code graph** | `reanalyze_code_graph` | `code_graph_reanalyze:<project id>` | Code graph re-analyze |
| Extra code folders: **Sync** on a folder; adding, removing or toggling a folder | `sync_project_codegraph_extra_path` / `reindex_project_codegraph_after_extras_change` | `code_graph_extras:<project id>` | Extra code folders |

Re-analyze and the extras sync do not write a `running` row to
`code_graph_builds` (Re-analyze writes none, the extras sync writes its
result at the end), so that table is not where to look for them while they
run: the activity panel is.

## Database migration 056

The progress of a detached code-graph walk is stored in
`code_graph_builds.progress_json`, added by migration
`056_code_graph_build_progress.sql`. The number 056 is reserved for this
change by the maintainer (2026-12-23, confirmed again when v0.2.113 shipped
with 055 as its last migration; the next free number is 057).

The migration runner applies a migration only when its number is above the
database's `MAX(version)`, and `install.py --update` reports a
`launcher_db_table_set` stored above the code's version as a refused
downgrade. So a `launcher.db` that a build of this branch opened (stamped
56) must be brought back to 55 before a release without 056 is installed on
the same machine: drop the column
(`ALTER TABLE code_graph_builds DROP COLUMN progress_json`) and delete the
`_schema_migrations` row 56, with the launcher and the hub stopped and a
copy of the database kept. A build of this branch applies 056 again.

## Tray behaviour

- **Dot** (bottom-right of the icon): red = a failure not looked at yet
  (cleared when the panel opens), blue = something is running or queued,
  amber = a run that finished with a warning and was not looked at yet
  (cleared when the panel opens) or an orchestrator update is waiting,
  none = idle. Priority in that order. The standing amber source is
  `tray.rs::update_attention`; return a short text from there to make
  another condition draw it. The dot is static (no
  pulse): an animated tray icon means re-encoding the icon several times a
  second for as long as work runs.
- **Tooltip**: `VCT: 1 running, 3 queued - Code graph MyProject 1,120/3,310`,
  cut at 120 characters; with nothing running, `VCT: 1 failed - <what>`, else
  `VCT: 1 with a warning - <what>`, else the standing condition
  (`VCT: update available`); idle: `VibeCoded Tools Launcher`.
- **Left click**: opens the panel above the icon, a second click or a click
  anywhere else closes it. **Right click**: the menu, whose
  `Activity (N running, M queued)` item opens the same panel. On Linux the
  tray icon reports no clicks, so the menu item is the way in, and the panel
  opens in the bottom-right corner of the primary monitor.

## Reference wiring

Module install and module update (`launcher/src-tauri/src/installer_engine.rs`):
`tracked(..)` starts and finishes the activity around `run_install` /
`run_upgrade`; `emit_progress_lines` is the one exit that sends each report
both to the registry and to the `module://install-progress` event. An image
build reports `Building image - step n/m` on line 1, the step's own output
(or its command) on line 2, and `n/m` as the bar
(`services::container_build::build_progress_message`).
