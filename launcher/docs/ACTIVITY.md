# Activity registry and tray panel

The launcher has ONE place where long-running operations report what they
are doing: the activity registry. The tray icon (dot + tooltip), the tray's
activity panel and the in-page two-line progress display all read it.

This page is for whoever wires a new operation into it.

## The pieces

| Piece | Where | What it does |
|---|---|---|
| Registry | `launcher/src-tauri/vct-launcher-core/src/activity/mod.rs` | State machine (`queued → running → done / failed`), 1 hour of recent items, throttled emit. Process-wide, no `AppHandle` needed. |
| Tray decisions | `…/activity/tray_view.rs` | Pure functions: dot colour, tooltip, menu label, panel position, click toggle. |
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
pub fn start(spec: ActivitySpec) -> bool;                // running (queued before or not)
pub fn progress(id: &str, progress: Progress) -> bool;   // replaces the previous report
pub fn finish_ok(id: &str) -> bool;
pub fn finish_err(id: &str, error: impl Display) -> bool;
pub fn finish<T, E: Display>(id: &str, result: &Result<T, E>) -> bool;
pub fn snapshot() -> ActivitySnapshot;
pub fn get(id: &str) -> Option<Activity>;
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
- `kind` — machine name: `code_graph_build`, `module_install`,
  `module_update`, `image_pull`, `kg_sync`, `update_bundle`, `install_step`,
  `model_download`, … (free text; pick one per operation type).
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
is scheduled and `activity::start(spec)` (same id) when it begins.

Make sure every path ends the activity — the easy way is one wrapper around
the operation that calls `finish(&id, &result)`, as `installer_engine::tracked`
does. An activity that is never finished stays "running" in the panel.

## GUI API

- Event `activity://changed` — payload: the full `ActivitySnapshot`
  (`running`, `queued`, `recent`, `unseen_failures`, `counts_label`, `seq`).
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

## Tray behaviour

- **Dot** (bottom-right of the icon): red = a failure not looked at yet
  (cleared when the panel opens), blue = something is running or queued,
  amber = an orchestrator update is waiting, none = idle. Priority in that
  order. The amber source is `tray.rs::update_attention`; return a short
  text from there to make another condition draw it. The dot is static (no
  pulse): an animated tray icon means re-encoding the icon several times a
  second for as long as work runs.
- **Tooltip**: `VCT: 1 running, 3 queued - Code graph MyProject 1,120/3,310`,
  cut at 120 characters; idle: `VibeCoded Tools Launcher`.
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
