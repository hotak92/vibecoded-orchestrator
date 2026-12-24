<script lang="ts">
  // The project's "Knowledge and code graph" section. Every user sees the
  // memory status and its two actions (`ProjectMemoryStatus.svelte`); the
  // rest - bindings, embedding model, duplicate scan, re-analysis, retrieval
  // floors, snapshot counts - is technical and shown with Advanced settings
  // on. Nothing is removed by the switch: it only hides controls.
  import { onMount } from 'svelte';
  import { invoke } from '$lib/tauri';
  import { toast } from '$lib/stores/toast';
  import { advancedMode } from '$lib/stores/advanced-mode';
  import ProjectMemoryStatus from './ProjectMemoryStatus.svelte';
  import type {
    ProjectStateSnapshot,
    ProjectKgBinding,
    ProjectCodegraphBinding,
  } from '$lib/types/project-state';
  import type {
    EmbeddingCatalog,
    ModelChoice,
  } from '$lib/types/embedding-catalog';
  import Dropdown from '$lib/components/Dropdown.svelte';
  import {
    canRemoveKgBinding,
    codegraphBindingSaveReq,
    codegraphSelectedModel,
    removeKgBinding,
  } from './kg-bindings';
  // v0.2.102 W6-J: the duplicate scan lives on this tab (moved from
  // Preferences → Embedding profile; owner 2026-10-11).
  import {
    hasSlotsText,
    duplicateScanActivityId,
    missingVectorExplanation,
    runDuplicateScan,
    type DuplicateScanResult,
  } from './kg-duplicates';
  import {
    ignoreFileText,
    loadIgnoreFileStatus,
    type IgnoreFileStatus,
  } from './codegraph-ignore-file';
  // v0.2.18 (Plan C): Re-analyze code-graph modal. Forks the enrichment
  // modal's streaming pattern against analyze_code_graph.py --json-progress.
  // Always passes --prune-stale (authoritative refresh); --language is
  // optional and scopes the re-walk to one language at a time.
  import CodeGraphReanalysisModal from '$lib/components/CodeGraphReanalysisModal.svelte';
  import { reanalyzeActivityId, restoreMounted } from '$lib/activity/minimized-runs';
  import ProgressLines from '$lib/components/ProgressLines.svelte';
  import { activity } from '$lib/stores/activity';

  const ROLE_OPTIONS = [
    { value: 'primary', label: 'primary' },
    { value: 'shared', label: 'shared' },
    { value: 'archive', label: 'archive' },
  ];

  interface Props {
    projectId: string;
    /** The project page's own "Re-sync KG" / "Re-build code graph" actions
     *  and their in-flight flags, passed through to the status block. */
    onResyncKg?: () => void | Promise<void>;
    onRebuildCodeGraph?: () => void | Promise<void>;
    resyncingKg?: boolean;
    rebuildingCodeGraph?: boolean;
  }

  let {
    projectId,
    onResyncKg,
    onRebuildCodeGraph,
    resyncingKg = false,
    rebuildingCodeGraph = false,
  }: Props = $props();

  let snapshot = $state<ProjectStateSnapshot | null>(null);
  let loading = $state(true);

  // KG form
  let kgRole = $state<'primary' | 'shared' | 'archive'>('primary');
  let kgCollection = $state('');
  let kgWeaviateUrl = $state('');

  // v0.2.102 W6-J: the KG duplicate scan (moved from Preferences → Embedding
  // profile). One scan per project, driven by the shipped scanner through
  // the `kg_check_duplicates` command.
  let dupScan = $state<DuplicateScanResult | null>(null);
  let dupScanning = $state(false);
  let dupScanError = $state('');
  // The scan's two lines come from the activity registry (the backend
  // reports it there); the button keeps its own state.
  const dupScanJob = $derived(
    $activity.running.find((a) => a.id === duplicateScanActivityId(projectId)),
  );

  async function scanKgDuplicates() {
    dupScanning = true;
    dupScanError = '';
    try {
      dupScan = await runDuplicateScan(projectId, { invoke });
    } catch (e) {
      dupScan = null;
      dupScanError = String(e);
    } finally {
      dupScanning = false;
    }
  }

  // Codegraph form
  let cgPrefix = $state('');
  let cgEmbedding = $state<string>('');
  let cgEnabled = $state(true);

  // v0.2.72 P5 — per-project ".claude/"-index toggle. Default is host-based
  // (orchestrator-root → ON, other projects → OFF); resolved server-side and
  // returned as a plain bool. Stored in module_settings, projected to env,
  // consumed by the analyzer's scope logic (T-SCOPE).
  let cgIndexDotClaude = $state(false);
  let savingIndexDotClaude = $state(false);

  // What the project's `.vcoignore` leaves out of the code graph.
  let cgIgnoreFile = $state<IgnoreFileStatus | null>(null);
  let cgIgnoreFileError = $state('');

  // v0.2.72 P1 — MACHINE-GLOBAL retrieval floors. These are NOT per-project:
  // they gate code-graph retrieval across every project on this install.
  // Surfaced here (the codegraph tab) for discoverability, with an explicit
  // "applies to all projects" note. Stored in app_state, projected to env,
  // consumed by the analyzer + MCP (T-FLOOR owns the projection).
  let floorRetrieval = $state(0.16);
  let floorPostRerank = $state(0.22);
  let savingFloors = $state(false);

  // v0.2.18 (Commit 8): the embedding catalog populates the codegraph
  // dropdown. (The KG side no longer picks a model — v0.2.102 W6-J retired
  // the per-project KG model pick; one global embedding setting serves every
  // project and the shared KG.) Loaded once on mount; refreshed on retry.
  // Errors fall back to empty lists — the Dropdown component handles that
  // gracefully by showing the placeholder.
  let catalog = $state<EmbeddingCatalog | null>(null);
  let catalogError = $state<string | null>(null);

  // Track the previously-saved binding model so the change-detected
  // event only fires on actual changes (not on the initial population).
  let cgEmbeddingInitial = '';

  // v0.2.102 W6-B2: the codegraph Save path no longer enriches — the next
  // code-graph run fills the selected model's slot with the analyzer's own
  // embed text (the enrichment filled it from a raw property, with whatever
  // model the env resolved). The KG side's enrichment trigger left with the
  // per-project KG model picker (W6-J).

  // v0.2.18 (Plan C): Re-analyze code-graph modal driver state. Populated
  // when the user clicks "Re-analyze code graph"; the modal mounts on
  // `reanalysisTarget` population, invokes `reanalyze_code_graph`, streams
  // progress, and closes itself when the user clicks Close in the
  // done-state. The button passes `language: null` for a full
  // multi-language re-walk (Plan C: this prunes globally, the safe
  // primitive for explicit "authoritative refresh" clicks).
  type ReanalysisTarget = { projectName: string; language: string | null };
  let reanalysisTarget = $state<ReanalysisTarget | null>(null);

  function openReanalysisModal() {
    // A re-analysis dialog of this project that was put away ("Run in
    // background") comes back instead of a second one being opened.
    if (restoreMounted(reanalyzeActivityId(projectId))) return;
    // ProjectStateSnapshot doesn't carry the project's display name; the
    // codegraph_binding's collection_prefix is the closest proxy (used for
    // the modal title only — the Tauri command resolves the canonical
    // project name itself via the DB lookup from projectId).
    const displayName =
      snapshot?.codegraph_binding?.collection_prefix ?? projectId;
    // Full multi-language re-walk by default. Per-language scoping is
    // exposed via the hook path (every file save passes --language for
    // the language-scoped prune); the button is the explicit-refresh
    // path that benefits most from a global walk + global prune.
    reanalysisTarget = { projectName: displayName, language: null };
  }

  function buildOptions(models: ModelChoice[]) {
    // Each option carries its label + an optional disabled flag mapped
    // from `available_now`. Tooltip text on the trigger comes from the
    // reason_unavailable field via the option's title attribute.
    return models.map((m) => ({
      value: m.id,
      label: m.available_now ? m.label : `${m.label} (unavailable)`,
      disabled: !m.available_now,
      title: m.reason_unavailable ?? undefined,
    }));
  }

  async function loadCatalog() {
    catalogError = null;
    try {
      catalog = await invoke<EmbeddingCatalog>('get_embedding_catalog', {
        projectId,
      });
      // Surface non-fatal errors (e.g. one provider failed but others
      // worked) inline so the user knows what's missing.
      if (catalog.errors && catalog.errors.length > 0) {
        catalogError = catalog.errors.join('; ');
      }
    } catch (e) {
      catalog = null;
      catalogError = String(e);
    }
  }

  async function load() {
    loading = true;
    try {
      snapshot = await invoke<ProjectStateSnapshot>('get_project_state_snapshot', { projectId });
      const primary = snapshot.kg_bindings.find((b) => b.role === kgRole) ?? snapshot.kg_bindings[0];
      if (primary) {
        kgRole = (primary.role as any) ?? 'primary';
        kgCollection = primary.collection_name;
        kgWeaviateUrl = primary.weaviate_url ?? '';
      }
      if (snapshot.codegraph_binding) {
        cgPrefix = snapshot.codegraph_binding.collection_prefix;
        cgEmbedding = codegraphSelectedModel(snapshot.codegraph_binding);
        cgEmbeddingInitial = cgEmbedding;
        cgEnabled = snapshot.codegraph_binding.enabled;
      }
    } catch (e) {
      toast.error(e);
    } finally {
      loading = false;
    }
    // Catalog load is independent — don't let a snapshot failure block
    // it, and vice versa.
    await loadCatalog();
    // v0.2.72: per-project .claude-index flag + machine-global floors load
    // independently too — a failure here shouldn't blank the whole tab.
    await loadCodegraphSettings();
    // Counting files in a large project takes a while; nothing waits for it.
    void loadIgnoreFile();
  }

  async function loadIgnoreFile() {
    cgIgnoreFileError = '';
    try {
      cgIgnoreFile = await loadIgnoreFileStatus(projectId, { invoke });
    } catch (e) {
      cgIgnoreFile = null;
      cgIgnoreFileError = String(e);
    }
  }

  /** v0.2.72 P1 + P5: load the per-project .claude-index toggle (host-based
   *  default resolved server-side) and the machine-global retrieval floors.
   *  Best-effort: errors surface as a toast but leave the rest of the tab
   *  usable. */
  async function loadCodegraphSettings() {
    try {
      cgIndexDotClaude = await invoke<boolean>(
        'get_project_codegraph_index_dot_claude',
        { projectId },
      );
    } catch (e) {
      toast.error(e);
    }
    try {
      const floors = await invoke<{ retrieval: number; post_rerank: number }>(
        'get_codegraph_floors',
      );
      floorRetrieval = floors.retrieval;
      floorPostRerank = floors.post_rerank;
    } catch (e) {
      toast.error(e);
    }
  }

  /** Persist the per-project ".claude/"-index toggle, then reload to reflect
   *  the stored value (the backend re-projects env as a side effect). */
  async function toggleIndexDotClaude(next: boolean) {
    savingIndexDotClaude = true;
    try {
      await invoke('set_project_codegraph_index_dot_claude', {
        projectId,
        enabled: next,
      });
      cgIndexDotClaude = next;
    } catch (e) {
      toast.error(e);
      await loadCodegraphSettings();
    } finally {
      savingIndexDotClaude = false;
    }
  }

  /** Persist both machine-global retrieval floors. Client-side range guard
   *  mirrors the backend's 0.0..=1.0 validation so the user gets an inline
   *  message before the round-trip. */
  async function saveFloors() {
    const inRange = (v: number) => Number.isFinite(v) && v >= 0 && v <= 1;
    if (!inRange(floorRetrieval) || !inRange(floorPostRerank)) {
      toast.error('Floors must be between 0.0 and 1.0');
      return;
    }
    savingFloors = true;
    try {
      await invoke('set_codegraph_floors', {
        retrieval: floorRetrieval,
        postRerank: floorPostRerank,
      });
      toast.success('Codegraph floors saved (applies to all projects)');
    } catch (e) {
      toast.error(e);
      await loadCodegraphSettings();
    } finally {
      savingFloors = false;
    }
  }

  /** Detect whether the user changed the codegraph model and warn about the
   *  fill. Returns true if the user confirms (or no change was detected).
   *  (The KG arm left with the per-project KG model picker, W6-J.) */
  function confirmModelChange(
    fromModel: string,
    toModel: string,
  ): boolean {
    if (fromModel === toModel) return true;
    // Empty → set: no migration needed (fresh binding).
    if (!fromModel) return true;
    const msg = `Changing the code graph embedding model from
"${fromModel}" to "${toModel}" will re-embed all existing nodes into the
new vector slot on the next code-graph run. The previous
slot's vectors will be preserved (you can revert without data loss).

Continue?`;
    return confirm(msg);
  }

  // v0.2.100: remove a shared/archive binding (confirm first; primary is not
  // removable here). The collection itself is untouched. Reload the snapshot
  // so the list and the form reflect the new state.
  async function removeBinding(b: ProjectKgBinding) {
    try {
      const outcome = await removeKgBinding(projectId, b, {
        confirm: (m) => confirm(m),
        remove: (pid, role) => invoke('delete_project_kg_binding', { projectId: pid, role }),
      });
      if (outcome === 'removed') {
        toast.success(`${b.role} binding removed`);
        if (kgRole === b.role) kgRole = 'primary';
        await load();
      }
    } catch (e) {
      toast.error(e);
    }
  }

  async function saveKg() {
    if (!kgCollection.trim()) {
      toast.error('Collection name required');
      return;
    }
    try {
      await invoke<ProjectKgBinding>('set_project_kg_binding', {
        projectId,
        req: {
          role: kgRole,
          collection_name: kgCollection.trim(),
          weaviate_url: kgWeaviateUrl.trim() || null,
          config: {},
        },
      });
      toast.success('KG binding saved');
      await load();
    } catch (e) {
      toast.error(e);
    }
  }

  async function saveCg() {
    if (!cgPrefix.trim()) {
      toast.error('Collection prefix required');
      return;
    }
    if (!confirmModelChange(cgEmbeddingInitial, cgEmbedding)) {
      return;
    }
    try {
      // v0.2.102 W6-B2: keep the record + build provenance + config; the
      // selection goes to config.code_model_target (see kg-bindings.ts).
      await invoke<ProjectCodegraphBinding>('set_project_codegraph_binding', {
        projectId,
        req: codegraphBindingSaveReq(snapshot?.codegraph_binding, {
          collection_prefix: cgPrefix.trim(),
          target_model: cgEmbedding.trim() || null,
          enabled: cgEnabled,
        }),
      });
      toast.success('Codegraph binding saved');
      if (cgEmbedding && cgEmbeddingInitial && cgEmbedding !== cgEmbeddingInitial) {
        toast.success(
          `The next code-graph run adds ${cgEmbedding}'s vectors beside the existing ones `
          + 'and switches searches to it once complete (Preferences → Code Graph Embeddings shows progress).',
        );
      }
      await load();
    } catch (e) {
      toast.error(e);
    }
  }

  const codeOptions = $derived(
    catalog ? buildOptions(catalog.code_models) : [],
  );

  onMount(load);
  $effect(() => {
    if (projectId) void load();
  });
</script>

<section class="ps-tab">
  {#if loading}
    <p class="ps-loading">Loading…</p>
  {:else}
    <header class="ps-tab-header">
      <h3>Knowledge and code graph</h3>
    </header>

    <ProjectMemoryStatus
      {projectId}
      kgBindings={snapshot?.kg_bindings ?? []}
      codegraphBinding={snapshot?.codegraph_binding ?? null}
      {onResyncKg}
      {onRebuildCodeGraph}
      {resyncingKg}
      {rebuildingCodeGraph}
    />

    {#if $advancedMode}
    <!-- Technical controls: Advanced settings only. -->
    {#if catalogError}
      <p class="ps-catalog-warn">
        Embedding catalog warning: {catalogError}
        <button class="ps-link-btn" onclick={() => void loadCatalog()}>retry</button>
      </p>
    {/if}

    <div class="ps-section">
      <h4>Knowledge graph bindings</h4>
      <div class="ps-form-grid">
        <label>
          <span>Role</span>
          <Dropdown options={ROLE_OPTIONS} bind:value={kgRole} />
        </label>
        <label>
          <span>Collection</span>
          <input bind:value={kgCollection} placeholder="ClaudeKnowledgeGraph" />
        </label>
        <label>
          <span>Weaviate URL</span>
          <input bind:value={kgWeaviateUrl} placeholder="http://127.0.0.1:8081" />
        </label>
      </div>
      <p class="ps-hint">
        The KG's embedding model is one global setting (Preferences → Embedding profile) for every
        project and the shared KG. A newly selected model's vectors are filled in alongside the
        existing ones automatically.
      </p>
      <button class="ps-btn-primary" onclick={saveKg}>Save KG binding</button>

      {#if snapshot && snapshot.kg_bindings.length > 0}
        <h5 class="ps-bindings-title">Current bindings</h5>
        <ul class="ps-bindings" aria-label="Current KG bindings">
          {#each snapshot.kg_bindings as b (b.role)}
            <li>
              <span class="ps-tag">{b.role}</span>
              <code>{b.collection_name}</code>
              {#if canRemoveKgBinding(b.role)}
                <button
                  class="ps-link-btn"
                  data-testid="kg-binding-remove"
                  onclick={() => removeBinding(b)}
                  aria-label="Remove the {b.role} KG binding to {b.collection_name}"
                >Remove</button>
              {:else}
                <span class="ps-hint">primary cannot be removed here</span>
              {/if}
            </li>
          {/each}
        </ul>
      {/if}

      <!-- v0.2.102 W6-J: the KG duplicate scan lives on the project's KG tab
           (owner 2026-10-11; moved from Preferences → Embedding profile). -->
      <div class="ps-dupscan">
        <button
          type="button"
          class="ps-btn-secondary"
          data-testid="kg-check-duplicates"
          disabled={dupScanning}
          onclick={() => void scanKgDuplicates()}
        >{dupScanning ? 'Scanning…' : 'Check for duplicates'}</button>
        {#if dupScanning}
          <div class="ps-dupscan-progress" data-testid="kg-duplicates-progress">
            <ProgressLines
              line1={dupScanJob?.line1}
              line2={dupScanJob?.line2}
              startedAtMs={dupScanJob?.started_at_ms}
              fallback="Scanning for duplicate knowledge nodes"
            />
          </div>
        {/if}
        {#if dupScanError}
          <p class="ps-hint ps-scan-warn">Duplicate scan failed: {dupScanError}</p>
        {/if}
        {#if dupScan}
          <p class="ps-hint">
            {dupScan.pairs.length} likely duplicate pair(s) at threshold {dupScan.threshold}{#if dupScan.nodes_skipped > 0}
              · {dupScan.nodes_skipped} node(s) re-synced during the scan were not compared{/if}
          </p>
          {#if dupScan.objects_missing_vector.length > 0}
            <p class="ps-hint ps-scan-warn" data-testid="kg-missing-vector-why">
              {missingVectorExplanation(dupScan.objects_missing_vector)}
            </p>
            <ul class="ps-hint" data-testid="kg-missing-vector-list">
              {#each dupScan.objects_missing_vector as o (o.uuid)}
                <li><strong>{o.title}</strong> <code>{o.path}</code> ({hasSlotsText(o)})</li>
              {/each}
            </ul>
          {/if}
        {/if}
      </div>
    </div>

    <div class="ps-section">
      <h4>Code graph settings</h4>
      <div class="ps-form-grid">
        <label>
          <span>Collection prefix</span>
          <input bind:value={cgPrefix} placeholder="MyProject_" />
        </label>
        <label>
          <span>Embedding model</span>
          <Dropdown
            options={codeOptions}
            bind:value={cgEmbedding}
            placeholder={catalog ? 'Select model…' : 'Loading…'}
            ariaLabel="Codegraph embedding model"
          />
        </label>
        <label class="ps-checkbox">
          <input type="checkbox" bind:checked={cgEnabled} />
          <span>Enabled</span>
        </label>
        <!-- v0.2.72 P5: per-project ".claude/"-index toggle. Writes
             immediately (no Save button) + re-projects env, mirroring the
             DualWriteFlagsPanel interaction model. Default is host-based:
             the orchestrator clone indexes its own tooling; other projects
             exclude it as generated noise. -->
        <label class="ps-checkbox ps-index-claude" title="When ON, the code
          graph analyzer walks this project's .claude/ tooling tree (agents,
          skills, hooks, scripts). Default: ON for the orchestrator clone
          itself, OFF for other projects (their .claude/ is generated
          tooling, not product source).">
          <input
            type="checkbox"
            checked={cgIndexDotClaude}
            disabled={savingIndexDotClaude}
            onchange={(e) =>
              toggleIndexDotClaude((e.target as HTMLInputElement).checked)}
          />
          <span>Index <code>.claude/</code> tooling into the code graph</span>
        </label>
        {#if snapshot?.codegraph_binding?.last_analyzed_commit}
          <div class="ps-meta">
            Last analyzed:
            <code>{snapshot.codegraph_binding.last_analyzed_commit.slice(0, 8)}</code>
          </div>
        {/if}
        <!-- v0.2.107 (CG-3): the code graph follows commits of the main
             checkout; the text says so, because hook lookups show the
             committed version of code edited minutes ago. -->
        <div class="ps-meta">
          The code graph follows the main checkout's current branch: it is
          updated when HEAD moves (a commit, merge or pull). Uncommitted edits
          and edits in git worktrees are not indexed until they are committed
          or merged there. A folder that is not a git repository is updated
          by Re-analyze only.
        </div>
        {#if cgIgnoreFile}
          <div class="ps-meta" title={cgIgnoreFile.path}>{ignoreFileText(cgIgnoreFile)}</div>
        {:else if cgIgnoreFileError}
          <div class="ps-meta">Could not read .vcoignore: {cgIgnoreFileError}</div>
        {/if}
      </div>
      <div class="ps-btn-row">
        <button class="ps-btn-primary" onclick={saveCg}>Save codegraph binding</button>
        <!-- v0.2.18 (Plan C): Re-analyze button. Forces a full multi-
             language re-walk + global prune via analyze_code_graph.py.
             The Stop/SessionStart catch-up indexes each HEAD move; this
             button is the explicit "authoritative refresh" path (and the
             only one for a folder that is not a git repository). -->
        <button
          class="ps-btn-secondary"
          onclick={openReanalysisModal}
          disabled={!cgEnabled}
          title={cgEnabled
            ? 'Force a full re-analysis: walks every supported language and prunes orphan rows.'
            : 'Enable the code graph above before re-analyzing.'}
        >
          Re-analyze code graph
        </button>
      </div>
    </div>

    <!-- v0.2.72 P1: MACHINE-GLOBAL retrieval floors. Not per-project — the
         values here gate code-graph retrieval across every project on this
         install. Surfaced in the codegraph tab for discoverability with an
         explicit scope note so the user isn't surprised a change here affects
         their other projects. -->
    <div class="ps-section">
      <h4>Retrieval floors (machine-global)</h4>
      <p class="ps-global-note">
        These two score floors apply to <strong>every project on this
        install</strong>, not just this one. They gate code-graph retrieval:
        the retrieval floor is the pre-rerank seed cutoff, the post-rerank
        floor the final cutoff after reranking. Raising them returns fewer,
        higher-confidence matches; lowering them returns more, noisier ones.
      </p>
      <div class="ps-form-grid">
        <label>
          <span>Retrieval floor (0.0–1.0)</span>
          <input
            type="number"
            min="0"
            max="1"
            step="0.01"
            bind:value={floorRetrieval}
          />
        </label>
        <label>
          <span>Post-rerank floor (0.0–1.0)</span>
          <input
            type="number"
            min="0"
            max="1"
            step="0.01"
            bind:value={floorPostRerank}
          />
        </label>
      </div>
      <button
        class="ps-btn-primary"
        onclick={saveFloors}
        disabled={savingFloors}
      >
        {savingFloors ? 'Saving…' : 'Save floors'}
      </button>
    </div>

    <div class="ps-section">
      <h4>Snapshot summary</h4>
      <div class="ps-snapshot">
        <div><strong>Agents:</strong> {snapshot?.agents.length ?? 0}</div>
        <div><strong>Skills:</strong> {snapshot?.skills.length ?? 0}</div>
        <div><strong>Hooks:</strong> {snapshot?.hooks.length ?? 0}</div>
        <div><strong>Permissions:</strong> {snapshot?.permissions.length ?? 0}</div>
        <div><strong>Secret refs:</strong> {snapshot?.secret_refs.length ?? 0}</div>
      </div>
    </div>
    {:else}
      <p class="ps-hint" data-testid="kg-advanced-hint">
        Collection bindings, the code graph's embedding model, the duplicate scan and a full re-analysis
        are shown when "Advanced settings" is on.
      </p>
    {/if}
  {/if}
</section>

<!-- v0.2.18 (Plan C): Re-analyze modal mount. Same lifecycle pattern as
     the old enrichment modal — mounts when reanalysisTarget is non-null,
     unmounts on close. -->
{#if reanalysisTarget}
  <CodeGraphReanalysisModal
    projectId={projectId}
    projectName={reanalysisTarget.projectName}
    language={reanalysisTarget.language}
    onClose={() => (reanalysisTarget = null)}
  />
{/if}

<style>
  .ps-tab { padding: 16px; }
  .ps-tab-header { margin-bottom: 12px; }
  .ps-tab-header h3 { font-size: 16px; margin: 0; }
  .ps-loading { color: #888; padding: 24px; text-align: center; }
  .ps-section { margin-bottom: 20px; padding: 12px; background: rgba(255,255,255,0.03); border-radius: 6px; }
  .ps-section h4 { font-size: 13px; margin: 0 0 12px; color: #c4b3ff; }
  .ps-form-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 12px; }
  .ps-form-grid label { display: flex; flex-direction: column; gap: 4px; font-size: 11px; color: #888; }
  .ps-form-grid input {
    background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.12); color: inherit;
    padding: 6px 10px; border-radius: 4px; font-size: 13px;
  }
  .ps-form-grid .ps-checkbox { flex-direction: row; align-items: center; gap: 8px; }
  .ps-form-grid .ps-checkbox input { width: auto; }
  .ps-meta { font-size: 11px; color: #888; align-self: end; }
  .ps-meta code { background: rgba(255,255,255,0.05); padding: 1px 5px; border-radius: 3px; font-family: ui-monospace, monospace; }
  .ps-snapshot { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 8px; font-size: 13px; }
  .ps-snapshot div { padding: 8px 12px; background: rgba(255,255,255,0.04); border-radius: 4px; }
  .ps-btn-primary { background: rgb(0,191,166); border: none; color: #000; padding: 6px 14px; border-radius: 4px; cursor: pointer; font-size: 13px; font-weight: 600; }
  /* v0.2.18 (Plan C): row container for the codegraph save + re-analyze
     buttons so they sit on one line with a small gap. */
  .ps-btn-row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .ps-btn-secondary {
    background: rgba(255,255,255,0.06);
    border: 1px solid rgba(255,255,255,0.14);
    color: inherit;
    padding: 6px 14px;
    border-radius: 4px;
    cursor: pointer;
    font-size: 13px;
  }
  .ps-btn-secondary:hover:not(:disabled) { background: rgba(255,255,255,0.10); }
  .ps-btn-secondary:disabled { opacity: 0.5; cursor: not-allowed; }
  .ps-catalog-warn {
    margin: 0 0 12px; padding: 8px 12px;
    background: rgba(255,200,80,0.08); border: 1px solid rgba(255,200,80,0.2);
    border-radius: 4px; color: rgb(255,200,120); font-size: 11px;
  }
  .ps-tag { font-size: 10px; padding: 1px 6px; border-radius: 8px; background: rgba(255,255,255,0.08); color: #ccc; }
  .ps-hint { font-size: 11px; color: #888; }
  /* v0.2.102 W6-J: the duplicate scan block under the KG bindings list. */
  .ps-dupscan { margin-top: 14px; }
  .ps-dupscan-progress { margin-top: 8px; }
  .ps-dupscan .ps-hint { margin: 8px 0 0; line-height: 1.5; }
  .ps-dupscan ul { list-style: none; padding: 0; display: flex; flex-direction: column; gap: 4px; }
  .ps-dupscan code { background: rgba(255,255,255,0.05); padding: 1px 5px; border-radius: 3px; font-family: ui-monospace, monospace; }
  .ps-scan-warn { color: rgb(255,184,74); }
  .ps-bindings-title { font-size: 12px; margin: 14px 0 6px; color: #aaa; font-weight: 600; }
  .ps-bindings { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 6px; }
  .ps-bindings li { display: flex; align-items: center; gap: 8px; font-size: 12px; }
  .ps-link-btn {
    background: none; border: none; color: rgb(0,191,166); cursor: pointer;
    padding: 0; margin-left: 8px; text-decoration: underline; font-size: 11px;
  }
  /* v0.2.72 P1: scope note for the machine-global floors section — a subtle
     amber tint distinguishes "affects all projects" from the per-project
     controls above it. */
  .ps-global-note {
    margin: 0 0 12px; padding: 8px 12px;
    background: rgba(255,200,80,0.06); border: 1px solid rgba(255,200,80,0.16);
    border-radius: 4px; color: #d8c9a0; font-size: 11px; line-height: 1.5;
  }
  .ps-global-note strong { color: #f0e2b8; }
  /* v0.2.72 P5: the .claude-index checkbox spans both grid columns so its
     longer label wraps cleanly rather than colliding with a sibling cell. */
  .ps-index-claude { grid-column: 1 / -1; }
  .ps-index-claude code {
    background: rgba(255,255,255,0.05); padding: 1px 5px; border-radius: 3px;
    font-family: ui-monospace, monospace; font-size: 11px;
  }
</style>
