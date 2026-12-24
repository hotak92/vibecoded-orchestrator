<script lang="ts">
  // 0.2.x backlog #4 (2026-05-10): Update-all-projects modal.
  //
  // Sequential update of every registered project. Shows a confirmation
  // step first (project count + "this will rerun the bundle install for
  // each"), then a live-progress phase where each project's status
  // transitions running → done / failed.
  //
  // Sequential — NOT fan-out: the backend iterates projects one at a
  // time. The UX rationale lives in `commands/projects_v2.rs` at the
  // ─── 0.2.x backlog #4 ─── header. While the iteration runs, the user
  // can't interrupt mid-list cleanly because the per-project work
  // (bundle install + schema bootstrap) is non-trivial to roll back.
  // Best we offer is "close this dialog after it finishes".
  //
  // The dialog does not hold the user while the run goes: "Run in
  // background" (and Escape, and a click outside) put it away. The run keeps
  // going, stays listed in the tray's activity panel and as a chip in the
  // main window, and a click on either brings this dialog back with its live
  // rows or its report (`$lib/activity/minimized-runs`). Putting it away is
  // NOT closing it: `open` stays true, so nothing is reset and no second run
  // can be started from here.
  //
  // When an Update all is ALREADY running as the dialog opens (the page that
  // started it was left and its dialog went with it), the dialog ATTACHES to
  // that run instead of offering a second one: it shows the run's lines from
  // the activity registry and how it ended.

  import { invoke, listen } from '$lib/tauri';
  import { projects } from '$lib/stores/projects';
  import { toast } from '$lib/stores/toast';
  import { isErrorWarning } from '$lib/warning-severity';
  import {
    type UpdateAllProgress,
    type ProgressState,
    type KgSyncProgress,
    type CodeGraphBuildProgress,
    type BackgroundActivity,
    emptyProgressState,
    emptyBackgroundActivity,
    applyProgressEvent,
    applySubProgress,
    applyBackgroundActivity,
    backgroundActivityLines,
    kgSyncSubLabel,
    codeGraphSubLabel,
    progressTotal as computeProgressTotal,
    progressIcon,
    updateAllModalDismissable,
    overallProgress,
    UPDATE_ALL_ACTIVITY_ID,
  } from './update-all-progress';
  import { onDestroy } from 'svelte';
  import DialogRoot from '$lib/components/DialogRoot.svelte';
  import ProgressLines from '$lib/components/ProgressLines.svelte';
  import { activity } from '$lib/stores/activity';
  import { get } from 'svelte/store';
  import {
    attachedOutcome,
    registerRun,
    runIsLive,
    setMinimized,
  } from '$lib/activity/minimized-runs';
  import { codeGraphActivityId } from './codegraph-build-banner-logic';
  import RegenerateOrDeferModal, {
    type StaleDerivedArtifact,
  } from '$lib/components/RegenerateOrDeferModal.svelte';
  import type {
    UpdateAllReport,
    UpdateAllProjectEntry,
  } from '$lib/types/launcher';

  import type { UpdateAllOutcome } from '$lib/bundle-staleness';
  import {
    REPORT_FILTERS,
    defaultFilter,
    detailCount,
    filterCounts,
    matchesFilter,
    type ReportFilter,
  } from './update-all-report-filter';

  // `onFinished` fires exactly once per run, when the modal reaches its
  // `done` phase — on success, on a partial run, and when the run itself
  // throws — and NEVER for a dialog closed or cancelled from `confirm`,
  // where nothing ran. The host re-takes the bundle-staleness census from
  // it: a run changes bundle state, and the Projects page used to keep
  // reporting "8 stale of 9" after a successful run because nothing told
  // it the run had happened. Every `phase = 'done'` goes through
  // `finishRun`, which is what makes "reaches done ⇒ host is told" hold
  // by construction (pinned by `$lib/bundle-staleness.wiring.test.ts`).
  //
  // `projectIds` (optional) limits the run to those projects — the
  // post-orchestrator-update prompt passes the stale ones the user chose.
  // Absent = every registered project (the Projects page, unchanged).
  // `autoStart` skips the confirm phase: the caller has already asked.
  let {
    open = $bindable<boolean>(false),
    onFinished,
    projectIds,
    autoStart = false,
    attach = false,
  }: {
    open: boolean;
    onFinished?: (outcome: UpdateAllOutcome) => void;
    projectIds?: string[];
    autoStart?: boolean;
    /** Never offer or start a run: follow the one that is (or was) running.
     *  Set by the layout's host when the dialog is reopened from the
     *  activity panel after the page that started the run was left. */
    attach?: boolean;
  } = $props();

  // v0.2.71 Track T-C-modal / Gap A: a model-switch (or any schema change with
  // no data-preserving migration) during Update-all silently leaves stale
  // embeddings unless we probe. After the run completes we probe each SUCCEEDED
  // project for POLICY-STEP-3 stale-derived collections (the SAME read-only
  // `probe_stale_derived_collections` the per-project SettingsTab flow uses) and
  // surface a per-project "needs re-sync → Resolve" action. Clicking Resolve
  // opens the EXISTING RegenerateOrDeferModal scoped to that project — no
  // shortcut toast, the real interactive Regenerate/Defer choice.
  //
  // Keyed by project_id → the stale artifacts found for it. Absent key = not
  // probed yet or nothing pending. Empty array is possible (probed, clean) and
  // is treated the same as absent for the "needs resolve" check.
  let staleByProject = $state<Record<string, StaleDerivedArtifact[]>>({});
  let probing = $state(false);
  // The project currently open in the scoped RegenerateOrDeferModal (id+name),
  // or null when no resolve modal is up.
  let resolveTarget = $state<{ id: string; name: string } | null>(null);

  // Three phases:
  //   "confirm" — initial prompt + count of projects to update.
  //   "running" — Tauri call in flight. The backend now streams a
  //               per-project `update_all_progress` event at each boundary
  //               (v0.2.73), so we render a LIVE checklist that fills in as
  //               each project starts/finishes instead of a static spinner.
  //   "done"    — report received. Per-project rows rendered.
  let phase = $state<'confirm' | 'running' | 'done'>('confirm');
  /** The dialog is put away; its run (or its report) is still held here. */
  let minimized = $state(false);
  /** The dialog follows a run it did not start. */
  let attached = $state(false);
  /** How that run ended, for the done phase (it has no per-project report). */
  let attachedNote = $state<string | null>(null);
  let unregisterRun: (() => void) | null = null;

  function minimize() {
    minimized = true;
    setMinimized(UPDATE_ALL_ACTIVITY_ID, { label: 'Update all', running: phase === 'running' });
  }

  /** Escape, a click outside, or DialogRoot's own close. */
  function onDismiss() {
    if (updateAllModalDismissable(phase)) close();
    else minimize();
  }

  // The chip follows the run: it says "finished" once the run is over.
  $effect(() => {
    if (minimized) {
      setMinimized(UPDATE_ALL_ACTIVITY_ID, { label: 'Update all', running: phase === 'running' });
    }
  });

  // An attached dialog learns the outcome from the activity registry.
  $effect(() => {
    if (!attached || phase !== 'running') return;
    const outcome = attachedOutcome(UPDATE_ALL_ACTIVITY_ID, $activity);
    if (!outcome) return;
    finishAttachedRun(
      outcome.status === 'failed',
      outcome.note ?? (outcome.status === 'failed' ? 'Update all failed.' : 'Update all finished.'),
    );
  });

  /** The end of a run this dialog FOLLOWED (it did not start it): the done
   *  phase shows what the activity registry recorded. Through `finishRun`,
   *  like every other way into `done`, so the host is told. */
  function finishAttachedRun(failed: boolean, note: string) {
    if (failed) runError = note;
    else attachedNote = note;
    finishRun(failed ? 'errored' : 'completed');
  }
  let stopOnError = $state(true);
  let report = $state<UpdateAllReport | null>(null);
  // Done-phase list: one line per project plus a filter; a project's lines
  // open on demand (update-all-report-filter.ts). `reportFilter` null = the
  // default for this report (the problems when there are any, else all).
  let reportFilter = $state<ReportFilter | null>(null);
  let expandedRows = $state<Set<string>>(new Set());
  const counts = $derived(
    filterCounts(report?.updated ?? [], (id) => staleFor(id).length),
  );
  const activeFilter = $derived(reportFilter ?? defaultFilter(counts));
  const shownRows = $derived(
    (report?.updated ?? []).filter((r) =>
      matchesFilter(r, activeFilter, staleFor(r.project_id).length),
    ),
  );
  function toggleRow(projectId: string) {
    const next = new Set(expandedRows);
    if (next.has(projectId)) next.delete(projectId);
    else next.add(projectId);
    expandedRows = next;
  }
  let runError = $state<string | null>(null);

  const projectCount = $derived(projectIds ? projectIds.length : $projects.projects.length);

  // ── Live per-project progress (v0.2.73) ───────────────────────────────
  //
  // The reducer + types live in `./update-all-progress.ts` (pure, unit-tested
  // in the pure-node vitest env). Here we hold the reactive snapshot and feed
  // each `update_all_progress` event through the pure `applyProgressEvent`.
  //
  // Event payload mirrors the Rust `UpdateAllProgressEvent` — the EVENT
  // CONTRACT doc-comment on `UPDATE_ALL_PROGRESS_EVENT` in
  // `commands/projects_v2.rs` is the source of truth.
  let progress = $state<ProgressState>(emptyProgressState());
  const progressRows = $derived(progress.rows);
  // The code-graph build of a project, as the activity registry reports it
  // (line 1 = files n / N, line 2 = the file being read, a real bar).
  function codeGraphJob(projectId: string) {
    return $activity.running.find((a) => a.id === codeGraphActivityId(projectId));
  }
  // Total count carried by the events (falls back to the confirm-phase count
  // before the first event arrives).
  const progressTotal = $derived(computeProgressTotal(progress, projectCount));
  // The run as a whole: "Updating projects - k / N" with a real bar, and the
  // project and step in progress. The backend reports the run as ONE activity
  // (the tray panel shows the same lines); until it is there the block is
  // derived from this modal's own event rows.
  const overall = $derived(
    overallProgress(
      progress,
      projectCount,
      $activity.running.find((a) => a.id === UPDATE_ALL_ACTIVITY_ID),
    ),
  );

  // Background-activity footer (v0.2.89 review MAJOR-2): kg-sync / codegraph
  // work is spawned fire-and-forget by the backend and mostly runs AFTER a
  // project's `finished` boundary — its sub-events arrive against TERMINAL
  // rows, which `applySubProgress` correctly drops. This map is the second
  // surface: it accepts sub-events for ANY project regardless of row status
  // and renders as footer lines ("background: Alpha — syncing docs 35/120")
  // that stay live through phase === 'done' until the modal closes.
  let background = $state<BackgroundActivity>(emptyBackgroundActivity());
  const backgroundLines = $derived(
    backgroundActivityLines(background, progress.rows),
  );

  // Unlisten handles. The BOUNDARY listener is cleared when the run resolves;
  // the two SUB-EVENT listeners stay alive through phase === 'done' (the
  // background embeds keep streaming after the run resolves — MAJOR-2) and
  // are only cleared when the modal closes / re-opens / unmounts:
  //   - `update_all_progress`          → per-project boundary (started/finished)
  //   - `kg-sync-progress`             → intra-project KG/docs sub-progress (v0.2.89)
  //   - `code-graph-build-progress`    → intra-project codegraph sub-progress (v0.2.89)
  let unlistenProgress: (() => void) | null = null;
  let unlistenKgSync: (() => void) | null = null;
  let unlistenCodeGraph: (() => void) | null = null;

  // v0.2.89 review MINOR-8: set when the component unmounts. Each `await
  // listen(...)` re-checks it before stashing the handle — if the unmount
  // raced the setup, onDestroy's teardown already ran with a null handle, so
  // the freshly-resolved unlisten must be invoked IMMEDIATELY or it leaks.
  let destroyed = false;

  function teardownBoundaryListener() {
    if (unlistenProgress) {
      unlistenProgress();
      unlistenProgress = null;
    }
  }

  function teardownSubListeners() {
    if (unlistenKgSync) {
      unlistenKgSync();
      unlistenKgSync = null;
    }
    if (unlistenCodeGraph) {
      unlistenCodeGraph();
      unlistenCodeGraph = null;
    }
  }

  function teardownAllListeners() {
    teardownBoundaryListener();
    teardownSubListeners();
  }

  onDestroy(() => {
    destroyed = true;
    teardownAllListeners();
    unregisterRun?.();
  });

  // Reset state every time the modal opens. Without this, a second
  // "Update all" click would render the previous report's state until
  // the new run completes. On CLOSE (open → false, any path: Close button,
  // DialogRoot backdrop/esc) tear down ALL listeners — the sub-event
  // listeners deliberately outlive the run (MAJOR-2), so the modal close is
  // their teardown point.
  $effect(() => {
    if (open) {
      phase = 'confirm';
      report = null;
      runError = null;
      staleByProject = {};
      resolveTarget = null;
      probing = false;
      progress = emptyProgressState();
      background = emptyBackgroundActivity();
      minimized = false;
      attachedNote = null;
      teardownAllListeners();
      unregisterRun?.();
      unregisterRun = registerRun(UPDATE_ALL_ACTIVITY_ID, () => {
        minimized = false;
      });
      // A run that is already going is followed, never doubled (`get`: read
      // once, outside this effect's tracking).
      const live = runIsLive(UPDATE_ALL_ACTIVITY_ID, get(activity));
      attached = attach || live;
      if (attached) {
        phase = 'running';
        if (!live && !attachedOutcome(UPDATE_ALL_ACTIVITY_ID, get(activity))) {
          // Neither running nor in the last hour's results. (A microtask:
          // the host's callback must not run inside this effect.)
          queueMicrotask(() =>
            finishAttachedRun(
              false,
              'This run is no longer listed. Its result was shown when it finished.',
            ),
          );
        }
      } else if (autoStart) {
        // Outside the effect's tracking context: the run reads and writes
        // state this effect must not subscribe to.
        queueMicrotask(() => void runUpdateAll());
      }
    } else {
      teardownAllListeners();
      unregisterRun?.();
      unregisterRun = null;
      minimized = false;
    }
  });

  async function runUpdateAll() {
    phase = 'running';
    runError = null;
    progress = emptyProgressState();
    background = emptyBackgroundActivity();

    // Subscribe to per-project progress BEFORE invoking so we don't miss the
    // first project's `started` event. `listen` is a no-op outside the Tauri
    // runtime (returns a no-op unlisten), so tests / browser preview just
    // render the indeterminate fallback. Soft-fail: a listener-setup error
    // must not block the actual update.
    try {
      const un = await listen<UpdateAllProgress>('update_all_progress', (e) => {
        progress = applyProgressEvent(progress, e.payload);
      });
      // MINOR-8: unmounted while `await listen` was in flight → onDestroy's
      // teardown already ran with a null handle; release this one NOW.
      if (destroyed) {
        un();
      } else {
        unlistenProgress = un;
      }
    } catch (listenErr) {
      console.warn('update_all_progress listener setup failed:', listenErr);
      unlistenProgress = null;
    }

    // Intra-project sub-progress (v0.2.89): the SAME KG-sync / codegraph events
    // the per-project views use also stream during Update-all (each carries the
    // owning `project_id`). Fold a condensed label into the running row so a
    // slow project (docs re-embed, codegraph build) visibly advances instead of
    // showing a static spinner that "looks frozen" — AND into the
    // background-activity map (MAJOR-2), which unlike the row rule accepts
    // events for terminal rows (the post-`finished` fire-and-forget embeds).
    // Soft-fail: a listener-setup error must not block the update; the row
    // just falls back to "updating…".
    try {
      const un = await listen<KgSyncProgress>('kg-sync-progress', (e) => {
        const label = kgSyncSubLabel(e.payload);
        progress = applySubProgress(progress, e.payload.project_id, label, 'kg_sync');
        background = applyBackgroundActivity(
          background,
          e.payload.project_id,
          label,
        );
      });
      if (destroyed) {
        un(); // MINOR-8 — same race as above
      } else {
        unlistenKgSync = un;
      }
    } catch (listenErr) {
      console.warn('kg-sync-progress listener setup failed:', listenErr);
      unlistenKgSync = null;
    }

    try {
      const un = await listen<CodeGraphBuildProgress>(
        'code-graph-build-progress',
        (e) => {
          const label = codeGraphSubLabel(e.payload);
          progress = applySubProgress(progress, e.payload.project_id, label, 'code_graph');
          background = applyBackgroundActivity(
            background,
            e.payload.project_id,
            label,
          );
        },
      );
      if (destroyed) {
        un(); // MINOR-8 — same race as above
      } else {
        unlistenCodeGraph = un;
      }
    } catch (listenErr) {
      console.warn('code-graph-build-progress listener setup failed:', listenErr);
      unlistenCodeGraph = null;
    }

    try {
      const r = await projects.updateAll(
        projectIds
          ? { stop_on_error: stopOnError, project_ids: [...projectIds] }
          : { stop_on_error: stopOnError },
      );
      report = r;
      reportFilter = null;
      expandedRows = new Set();
      finishRun('completed');
      // MAJOR-2: only the BOUNDARY listener is done (no more started/finished
      // events will come). The two sub-event listeners stay ALIVE — kg-sync /
      // codegraph embeds are fire-and-forget backend spawns that keep
      // streaming after the run resolves; the done-phase footer renders them
      // until the modal closes.
      teardownBoundaryListener();

      // Surface a summary toast so the user sees the result even after
      // closing the modal.
      const parts: string[] = [];
      if (r.total_succeeded > 0) parts.push(`${r.total_succeeded} updated`);
      if (r.total_failed > 0) parts.push(`${r.total_failed} failed`);
      if (r.total_skipped > 0) parts.push(`${r.total_skipped} skipped`);
      const line = parts.length > 0 ? parts.join(', ') : 'no changes';
      if (r.total_failed > 0) {
        toast.error(`Update all finished: ${line}.`);
      } else {
        toast.success(`Update all finished: ${line}.`);
      }

      // Gap A (v0.2.71): probe succeeded projects for stale-derived
      // collections needing a re-sync (per-project, read-only). Non-blocking:
      // the report is already shown; the resolve rows appear as probing
      // completes. A probe failure for one project just means no resolve row
      // for it (soft-fail), never an error on the whole run.
      void probeStaleForReport(r);
    } catch (e) {
      runError = e instanceof Error ? e.message : String(e);
      finishRun('errored');
      // Same split as the success path: sub-event listeners stay alive so
      // any in-flight background embeds remain visible in the done phase.
      teardownBoundaryListener();
      toast.error(`Update all failed: ${runError}`);
    }
  }

  /**
   * The ONLY place the modal enters `done`. Tells the host the run is over
   * (see `onFinished` above). A throwing host callback is logged and
   * contained: the report is already on screen and must stay reachable.
   */
  function finishRun(outcome: UpdateAllOutcome) {
    phase = 'done';
    try {
      onFinished?.(outcome);
    } catch (hostErr) {
      console.warn('UpdateAllProjectsModal onFinished handler failed:', hostErr);
    }
  }

  /**
   * Gap A: after Update-all, probe each SUCCEEDED project for POLICY-STEP-3
   * stale-derived collections (`probe_stale_derived_collections` — the same
   * read-only check the per-project SettingsTab update flow runs). Populates
   * `staleByProject` so the report renders a per-project "needs re-sync →
   * Resolve" action. Sequential (small N, avoids a Weaviate probe storm);
   * each project soft-fails independently.
   */
  async function probeStaleForReport(r: UpdateAllReport) {
    probing = true;
    try {
      for (const entry of r.updated) {
        if (entry.status !== 'succeeded') continue;
        try {
          const pending = await invoke<StaleDerivedArtifact[]>(
            'probe_stale_derived_collections',
            { projectId: entry.project_id },
          );
          if (pending && pending.length > 0) {
            staleByProject = { ...staleByProject, [entry.project_id]: pending };
          }
        } catch (probeErr) {
          // Soft-fail per project: no resolve row, no error toast.
          console.warn(
            `probe_stale_derived_collections failed for ${entry.project_name}:`,
            probeErr,
          );
        }
      }
    } finally {
      probing = false;
    }
  }

  function openResolve(projectId: string, projectName: string) {
    resolveTarget = { id: projectId, name: projectName };
  }

  /**
   * The scoped RegenerateOrDeferModal closed. Re-probe the just-resolved
   * project so a fully-resolved project drops its "needs re-sync" row (the
   * user may have Regenerated some/all artifacts, or Deferred — Defer keeps
   * the row so it's still visible as an outstanding item; only Regenerate
   * clears it). Cheap single-project re-probe, soft-fail.
   */
  async function closeResolve() {
    const target = resolveTarget;
    resolveTarget = null;
    if (!target) return;
    try {
      const pending = await invoke<StaleDerivedArtifact[]>(
        'probe_stale_derived_collections',
        { projectId: target.id },
      );
      if (pending && pending.length > 0) {
        staleByProject = { ...staleByProject, [target.id]: pending };
      } else {
        // Fully resolved — drop the row.
        const next = { ...staleByProject };
        delete next[target.id];
        staleByProject = next;
      }
    } catch {
      // Leave the existing row as-is on a re-probe failure.
    }
  }

  function staleFor(projectId: string): StaleDerivedArtifact[] {
    return staleByProject[projectId] ?? [];
  }

  function close() {
    open = false;
  }

  // Render-helpers for the per-row status indicator. Kept in the script
  // section so the markup stays readable; the icons are unicode so we
  // don't pull a font/icon dep just for three glyphs.
  function statusIcon(s: UpdateAllProjectEntry['status']): string {
    if (s === 'succeeded') return '✓';
    if (s === 'failed') return '✗';
    return '–';
  }
  function statusLabel(s: UpdateAllProjectEntry['status']): string {
    if (s === 'succeeded') return 'updated';
    if (s === 'failed') return 'failed';
    return 'skipped';
  }
</script>

<!-- v0.2.91 decision #26: a dismissal (Escape / backdrop) never CLOSES the
     dialog while the run is in flight — closing and reopening mid-run was
     the ordinary way to start a second concurrent run over the same project
     folders. `updateAllModalDismissable` is that decision. Since 2026-12 a
     dismissal mid-run is not ignored either: it PUTS THE DIALOG AWAY
     (`onDismiss` → `minimize`). `open` stays true, so nothing is reset and
     this dialog cannot start a second run; the run stays reachable from the
     tray's activity panel and the main window's chip. Terminal states
     (`done`, succeeded or errored) and `confirm` close as before. -->
<DialogRoot
  open={open && !minimized}
  width="640px"
  onClose={onDismiss}
>
  {#snippet header()}
    <h3 class="ua-title">
      {#if phase === 'confirm'}{projectIds ? 'Update projects' : 'Update all projects'}{/if}
      {#if phase === 'running'}Updating projects…{/if}
      {#if phase === 'done'}Update-all report{/if}
    </h3>
  {/snippet}

  {#snippet body()}
    {#if phase === 'confirm'}
      <p class="ua-desc">
        Re-runs the bundle install (hooks, scripts, agents, skills, infrastructure
        templates) on {projectIds ? 'each chosen' : 'every registered'} project. Your <code>knowledge/</code> notes are
        never overwritten. Other files you have edited are backed up to
        <code>.claude/backups/bundle-adoptions/&lt;timestamp&gt;/</code> and replaced with
        the shipped version, so your edit stays recoverable but is not what runs.
      </p>
      <p class="ua-count">
        <strong>{projectCount}</strong>
        {projectCount === 1 ? 'project' : 'projects'} will be updated, one at a time.
      </p>
      <label class="ua-toggle">
        <input type="checkbox" bind:checked={stopOnError} />
        <span>Stop at first failure (recommended)</span>
      </label>
      <p class="ua-hint">
        Unchecking continues past failures so every project is attempted. Failed
        projects appear in the report regardless.
      </p>
    {/if}

    {#if phase === 'running'}
      <div class="ua-running">
        <!-- The run as a whole: finished projects of chosen projects (a real
             bar), and the project and step in progress. -->
        <div class="ua-overall" data-testid="update-all-overall">
          <ProgressLines
            line1={overall.line1}
            line2={overall.line2}
            done={overall.done}
            total={overall.total}
            startedAtMs={overall.startedAtMs}
            fallback={`Updating ${progressTotal} project${progressTotal === 1 ? '' : 's'}`}
          />
        </div>
        <p class="ua-hint">
          This may take several minutes. Each project runs in sequence; the list
          below fills in as each one completes.
        </p>
      </div>

      {#if progressRows.length > 0}
        <!-- Live per-project checklist (v0.2.73): fills in as `update_all_progress`
             events arrive so the modal no longer looks hung. -->
        <ul class="ua-rows ua-rows-live" aria-live="polite">
          {#each progressRows as p (p.project_id)}
            <li class="ua-row ua-row-{p.status}">
              <span
                class="ua-row-icon"
                class:ua-row-icon-spin={p.status === 'running'}
                aria-hidden="true">{progressIcon(p.status)}</span
              >
              <span class="ua-row-name">{p.project_name}</span>
              <span class="ua-row-status">
                {#if p.status === 'running'}
                  <!-- Live intra-project sub-detail (v0.2.89): show the KG-sync
                       / codegraph sub-label while it's in flight so a slow
                       project doesn't look frozen; fall back to the generic
                       "updating…" during quiet phases (never a stale count).
                       While the row's latest sub-event is the code graph's and
                       its build is in the activity registry, the row shows the
                       build's two lines (files n / N + the file being read). -->
                  {@const cg = p.subKind === 'code_graph' ? codeGraphJob(p.project_id) : undefined}
                  {#if cg}
                    <ProgressLines
                      line1={cg.line1}
                      line2={cg.line2}
                      done={cg.done}
                      total={cg.total}
                      startedAtMs={cg.started_at_ms}
                      fallback={p.sub ?? 'building code graph…'}
                      spinning={false}
                    />
                  {:else if p.sub}{p.sub}{:else}updating…{/if}
                {:else}{p.status}{/if}
              </span>
            </li>
          {/each}
        </ul>
      {/if}

      {#if backgroundLines.length > 0}
        <!-- Background-activity footer (v0.2.89 MAJOR-2): embeds/codegraph
             builds for ALREADY-FINISHED rows still stream sub-events (the
             backend spawns them fire-and-forget); the row rules drop those,
             so this footer is where they stay visible. -->
        <div class="ua-bg-activity" aria-live="polite">
          {#each backgroundLines as line, i (i)}
            <p class="ua-bg-line">background: {line}</p>
          {/each}
        </div>
      {/if}
    {/if}

    {#if phase === 'done'}
      {#if runError}
        <div class="ua-error">
          <strong>Update-all failed:</strong>
          <pre>{runError}</pre>
        </div>
      {:else if attachedNote}
        <p class="ua-summary" data-testid="update-all-attached-note">{attachedNote}</p>
        <p class="ua-hint">
          This dialog was reopened for a run it did not start, so it has no
          per-project report. Each project's result is in the tray's Activity
          panel (Recent) and on its own page.
        </p>
      {:else if report}
        <p class="ua-summary">
          <strong>{report.total_succeeded}</strong> updated,
          <strong>{report.total_failed}</strong> failed,
          <strong>{report.total_skipped}</strong> skipped.
        </p>
        <div class="ua-filters" role="group" aria-label="Show projects">
          {#each REPORT_FILTERS as f (f.id)}
            <button
              type="button"
              class="ua-chip ua-chip-{f.id}"
              class:ua-chip-on={activeFilter === f.id}
              aria-pressed={activeFilter === f.id}
              onclick={() => (reportFilter = f.id)}
            >
              {f.label}<span class="ua-chip-n">{counts[f.id]}</span>
            </button>
          {/each}
        </div>
        {#if shownRows.length === 0}
          <p class="ua-rows ua-rows-empty">No project in this filter.</p>
        {:else}
          <ul class="ua-rows">
            {#each shownRows as r (r.project_id)}
              {@const stale = staleFor(r.project_id)}
              {@const details = detailCount(r)}
              {@const isOpen = expandedRows.has(r.project_id)}
              <li
                class="ua-row ua-row-{r.status}"
                class:ua-row-warned={r.status === 'succeeded' && r.warnings.length > 0}
              >
                <span class="ua-row-icon">
                  {r.status === 'succeeded' && r.warnings.length > 0 ? '!' : statusIcon(r.status)}
                </span>
                {#if details > 0}
                  <button
                    type="button"
                    class="ua-row-toggle"
                    aria-expanded={isOpen}
                    onclick={() => toggleRow(r.project_id)}
                  >
                    <span class="ua-disclosure-caret" class:ua-caret-open={isOpen} aria-hidden="true">▸</span>
                    <span class="ua-row-name">{r.project_name}</span>
                  </button>
                {:else}
                  <span class="ua-row-name">{r.project_name}</span>
                {/if}
                <span class="ua-row-meta">
                  {#if r.warnings.length > 0}
                    <span class="ua-badge ua-badge-warn">
                      {r.warnings.length} warning{r.warnings.length === 1 ? '' : 's'}
                    </span>
                  {/if}
                  {#if (r.notices?.length ?? 0) > 0}
                    <span class="ua-badge ua-badge-note">
                      {r.notices?.length} note{r.notices?.length === 1 ? '' : 's'}
                    </span>
                  {/if}
                  <span class="ua-row-status">{statusLabel(r.status)}</span>
                </span>
                {#if isOpen}
                  <div class="ua-row-details">
                    {#if r.skip_reason}
                      <span class="ua-row-skip-reason">{r.skip_reason}</span>
                    {/if}
                    {#if r.error}
                      <pre class="ua-row-error-body">{r.error}</pre>
                    {/if}
                    {#if r.warnings.length > 0}
                      <ul class="ua-warnings-list">
                        {#each r.warnings as w, i (i)}
                          <li
                            class="ua-warning-item"
                            class:ua-warning-error={isErrorWarning(w)}
                            class:ua-warning-info={!isErrorWarning(w)}
                          >
                            {w}
                          </li>
                        {/each}
                      </ul>
                    {/if}
                    {#each r.notices ?? [] as n, i (i)}
                      <!-- v0.2.103 (plan item 17): informational notice, e.g. the
                           one-time "Created a local git repository (no remote, nothing committed)". -->
                      <div class="ua-row-notice">{n}</div>
                    {/each}
                  </div>
                {/if}
                {#if stale.length > 0}
                  <!-- Gap A: a derived collection is stale with no data-preserving
                       migration. Surface the REAL interactive resolve, not a toast.
                       Always visible: it is an action, not a detail. -->
                  <div class="ua-row-resync">
                    <span class="ua-resync-text">
                      ⚠ {stale.length} collection{stale.length === 1 ? '' : 's'}
                      need{stale.length === 1 ? 's' : ''} re-sync
                    </span>
                    <button
                      class="ua-resync-btn"
                      onclick={() => openResolve(r.project_id, r.project_name)}
                      title="Open the Regenerate / Keep-previous / Defer choice for this project"
                    >
                      Resolve
                    </button>
                  </div>
                {/if}
              </li>
            {/each}
          </ul>
        {/if}
        {#if probing}
          <p class="ua-hint ua-probing">Checking projects for collections that need re-syncing…</p>
        {/if}
      {/if}

      {#if backgroundLines.length > 0}
        <!-- MAJOR-2: KG re-embeds / codegraph builds continue in the
             background AFTER the run resolves (fire-and-forget backend
             spawns). The sub-event listeners stay alive in this phase, so
             these lines update live and each clears when its terminal
             sub-event arrives. Without this, "finished" while embeds still
             grind reads as frozen → user restarts → re-embed from scratch. -->
        <div class="ua-bg-activity" aria-live="polite">
          <p class="ua-bg-note">
            KG re-embedding / code-graph builds are still running in the
            background. Closing this dialog is safe, but keep the launcher
            running until they finish:
          </p>
          {#each backgroundLines as line, i (i)}
            <p class="ua-bg-line">background: {line}</p>
          {/each}
        </div>
      {/if}
    {/if}
  {/snippet}

  {#snippet footer()}
    {#if phase === 'confirm'}
      <button class="btn-ghost" onclick={close}>Cancel</button>
      <!-- This button calls `update_all_projects` (projects_v2.rs) — the
           manifest-driven bundle reconcile that runs for every REGISTERED
           project. It updates project BUNDLES (hooks/scripts/agents/skills),
           never an orchestrator install: the orchestrator is updated by the
           update badge / Preferences → Updates (`run_orchestrator_update`),
           and a second VCO install from its own launcher (v0.2.100, owner Q1
           retired the file-copy "orchestrator clone" update). "project
           bundle(s)" below says exactly that. -->
      <button class="btn-primary" onclick={runUpdateAll} disabled={projectCount === 0}>
        Update {projectCount} project bundle{projectCount === 1 ? '' : 's'}
      </button>
    {:else if phase === 'running'}
      <button class="btn-ghost" disabled>Updating…</button>
      <button
        class="btn-primary"
        onclick={minimize}
        data-testid="update-all-minimize"
        title="Hide this dialog. The update keeps running; it stays in the tray's Activity panel, and its chip in this window brings the dialog back."
      >
        Run in background
      </button>
    {:else}
      <button class="btn-primary" onclick={close}>Close</button>
    {/if}
  {/snippet}
</DialogRoot>

<!-- Gap A (v0.2.71): the per-project resolve modal, scoped to the project whose
     "Resolve" was clicked. Same modal + commands as the per-project SettingsTab
     flow — Regenerate now (drop+recreate+re-sync from disk) / Defer to Claude.
     Closing re-probes so a fully-Regenerated project drops its row. -->
{#if resolveTarget}
  <RegenerateOrDeferModal
    projectId={resolveTarget.id}
    artifacts={staleFor(resolveTarget.id)}
    onClose={closeResolve}
  />
{/if}

<style>
  .ua-title {
    margin: 0;
    font-size: 16px;
    font-weight: 600;
  }
  .ua-desc {
    font-size: 13px;
    color: var(--color-mid, #aaa);
    line-height: 1.5;
    margin: 0 0 12px;
  }
  .ua-count {
    margin: 0 0 16px;
    font-size: 13px;
  }
  .ua-count strong {
    color: rgb(0, 191, 166);
    font-size: 18px;
  }
  .ua-toggle {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-bottom: 8px;
    font-size: 13px;
    cursor: pointer;
  }
  .ua-toggle input {
    accent-color: rgb(0, 191, 166);
  }
  .ua-hint {
    margin: 0;
    font-size: 11px;
    color: var(--color-muted, #888);
    line-height: 1.5;
  }
  .ua-running {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 12px;
    padding: 24px 16px;
    text-align: center;
  }
  .ua-running p {
    margin: 0;
    font-size: 13px;
  }
  /* The overall two-line block spans the dialog, so its bar is readable. */
  .ua-overall {
    align-self: stretch;
    text-align: left;
  }
  @keyframes ua-spin {
    to { transform: rotate(360deg); }
  }
  .ua-error {
    background: rgba(255, 79, 160, 0.1);
    border: 1px solid rgba(255, 79, 160, 0.3);
    border-radius: 6px;
    padding: 12px;
    color: var(--color-pink, #f99);
    font-size: 12px;
  }
  .ua-error pre {
    margin: 6px 0 0;
    font-size: 11px;
    white-space: pre-wrap;
  }
  .ua-summary {
    margin: 0 0 12px;
    font-size: 13px;
  }
  .ua-summary strong {
    margin: 0 2px;
  }
  .ua-rows {
    list-style: none;
    padding: 0;
    margin: 0;
    max-height: 360px;
    overflow-y: auto;
    border: 1px solid rgba(255, 255, 255, 0.06);
    border-radius: 6px;
  }
  .ua-row {
    display: grid;
    grid-template-columns: 24px 1fr auto;
    gap: 8px;
    align-items: center;
    padding: 8px 12px;
    border-bottom: 1px solid rgba(255, 255, 255, 0.04);
    font-size: 12px;
  }
  .ua-row:last-child { border-bottom: none; }
  .ua-row-icon {
    width: 22px;
    height: 22px;
    border-radius: 50%;
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 12px;
    font-weight: 700;
  }
  .ua-row-succeeded .ua-row-icon {
    color: rgb(0, 191, 166);
    background: rgba(0, 191, 166, 0.15);
  }
  .ua-row-failed .ua-row-icon {
    color: var(--color-pink, #f99);
    background: rgba(255, 79, 160, 0.15);
  }
  .ua-row-skipped .ua-row-icon {
    color: var(--color-muted, #888);
    background: rgba(255, 255, 255, 0.06);
  }
  .ua-row-name {
    font-weight: 600;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .ua-row-status {
    font-size: 10px;
    text-transform: uppercase;
    letter-spacing: 0.4px;
    color: var(--color-mid, #aaa);
  }
  /* Done-phase filter chips (update-all-report-filter.ts). */
  .ua-filters {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin: 0 0 10px;
  }
  .ua-chip {
    border: 1px solid rgba(255, 255, 255, 0.08);
    background: rgba(255, 255, 255, 0.03);
    color: var(--color-mid, #aaa);
    border-radius: 999px;
    padding: 4px 11px;
    font-size: 12px;
    cursor: pointer;
  }
  .ua-chip:hover {
    color: var(--color-text, #e8ecf4);
  }
  .ua-chip:focus-visible,
  .ua-row-toggle:focus-visible {
    outline: 2px solid rgb(0, 191, 166);
    outline-offset: 2px;
  }
  .ua-chip-n {
    font-weight: 700;
    margin-left: 4px;
  }
  .ua-chip-on {
    border-color: rgb(0, 191, 166);
    color: rgb(0, 191, 166);
    background: rgba(0, 191, 166, 0.1);
  }
  .ua-chip-attention.ua-chip-on,
  .ua-chip-warnings.ua-chip-on {
    border-color: #ffc800;
    color: #ffc800;
    background: rgba(255, 200, 0, 0.08);
  }
  .ua-chip-failed.ua-chip-on {
    border-color: var(--color-pink, #f99);
    color: var(--color-pink, #f99);
    background: rgba(255, 79, 160, 0.08);
  }
  .ua-rows-empty {
    padding: 18px;
    text-align: center;
    color: var(--color-mid, #aaa);
    font-size: 12px;
  }
  .ua-row-warned .ua-row-icon {
    color: #ffc800;
    background: rgba(255, 200, 0, 0.13);
  }
  .ua-row-toggle {
    display: flex;
    align-items: center;
    gap: 6px;
    min-width: 0;
    padding: 0;
    border: 0;
    background: none;
    color: inherit;
    font: inherit;
    text-align: left;
    cursor: pointer;
  }
  .ua-row-meta {
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .ua-badge {
    font-size: 10px;
    font-weight: 700;
    padding: 1px 7px;
    border-radius: 999px;
    white-space: nowrap;
  }
  .ua-badge-warn {
    color: #ffc800;
    background: rgba(255, 200, 0, 0.12);
  }
  .ua-badge-note {
    color: var(--color-mid, #aaa);
    background: rgba(255, 255, 255, 0.06);
  }
  /* A project's lines, opened from its name: they span the name and status
     columns of the row grid, one under the other. */
  .ua-row-details {
    grid-column: 2 / -1;
    display: flex;
    flex-direction: column;
    gap: 4px;
    padding-bottom: 2px;
  }
  .ua-row-skip-reason {
    font-size: 11px;
    color: var(--color-mid, #aaa);
  }
  .ua-row-error-body {
    margin: 0;
    padding: 6px 8px;
    font-size: 11px;
    color: var(--color-pink, #f99);
    background: rgba(255, 79, 160, 0.06);
    border-radius: 3px;
    white-space: pre-wrap;
    word-break: break-word;
  }
  .ua-disclosure-caret {
    display: inline-block;
    transition: transform 0.15s ease;
    font-size: 9px;
    color: var(--color-mid, #aaa);
  }
  .ua-caret-open {
    transform: rotate(90deg);
  }
  /* Notices sit in `.ua-row-details`, which spans the name and status
     columns of the row grid. They used to be direct grid children with a
     `flex-basis` (no effect in a grid), so two notices landed side by side,
     the first squeezed into the 24px icon column. */
  .ua-row-notice {
    word-break: break-word;
    padding: 4px 6px;
    border-radius: 3px;
    font-size: 11px;
    color: var(--color-teal, #00bfa6);
    background: rgba(0, 191, 166, 0.06);
    border-left: 2px solid rgba(0, 191, 166, 0.4);
  }
  .ua-warnings-list {
    list-style: none;
    margin: 4px 0 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 3px;
  }
  .ua-warning-item {
    padding: 4px 6px;
    border-radius: 3px;
    font-size: 11px;
    white-space: pre-wrap;
    word-break: break-word;
  }
  .ua-warning-error {
    color: var(--color-pink, #f99);
    background: rgba(255, 79, 160, 0.08);
    border-left: 2px solid rgba(255, 79, 160, 0.5);
  }
  .ua-warning-info {
    color: #ffc800;
    background: rgba(255, 200, 0, 0.06);
    border-left: 2px solid rgba(255, 200, 0, 0.4);
  }

  /* Live per-project checklist during phase==='running' (v0.2.73). */
  .ua-rows-live {
    margin-top: 12px;
  }
  .ua-row-running .ua-row-icon {
    color: rgb(0, 191, 166);
    background: rgba(0, 191, 166, 0.12);
  }
  .ua-row-icon-spin {
    animation: ua-spin 1s linear infinite;
  }
  /* Gap A: per-project "needs re-sync → Resolve" row. */
  .ua-row-resync {
    grid-column: 1 / -1;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-top: 6px;
    padding: 6px 8px;
    background: rgba(123, 95, 255, 0.1);
    border: 1px solid rgba(123, 95, 255, 0.3);
    border-radius: 4px;
  }
  .ua-resync-text {
    font-size: 11px;
    color: #c4b3ff;
  }
  .ua-resync-btn {
    padding: 3px 12px;
    background: rgba(123, 95, 255, 0.2);
    border: 1px solid rgba(123, 95, 255, 0.5);
    color: #c4b3ff;
    border-radius: 4px;
    cursor: pointer;
    font-size: 11px;
    font-weight: 600;
    flex-shrink: 0;
  }
  .ua-resync-btn:hover {
    background: rgba(123, 95, 255, 0.35);
    border-color: #7b5fff;
  }
  .ua-probing {
    margin-top: 8px;
    font-style: italic;
  }
  .btn-primary {
    padding: 6px 14px;
    background: rgb(0, 191, 166);
    color: #000;
    border: none;
    border-radius: 4px;
    cursor: pointer;
    font-size: 12px;
    font-weight: 600;
  }
  .btn-primary:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }
  .btn-ghost {
    padding: 6px 14px;
    background: rgba(255, 255, 255, 0.06);
    color: inherit;
    border: 1px solid rgba(255, 255, 255, 0.12);
    border-radius: 4px;
    cursor: pointer;
    font-size: 12px;
    margin-right: 8px;
  }
  .btn-ghost:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }
</style>
