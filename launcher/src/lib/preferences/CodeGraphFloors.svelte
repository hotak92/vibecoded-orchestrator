<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // Preferences → Retrieval tuning: the two floors of code-graph SEARCH
  // (`VCO_CODE_GRAPH_RETRIEVAL_FLOOR` / `VCO_CODE_GRAPH_POST_RERANK_FLOOR`,
  // read by `weaviate_mcp/code_ranking.py`). One value for every project;
  // they used to sit in the project page's "Knowledge and code graph" tab.
  //
  // NOT the "Codegraph score floor" of `RetrievalTuningPanel` above it: that
  // is `code_graph_score_floor` in retrieval-tuning.toml, written for the
  // code added before an edit. The hook that cut by that score was replaced
  // by exact callers (v0.2.101), so nothing reads it today; the text below
  // says so. Change the text when a reader exists again.
  import { onMount } from 'svelte';
  import { invoke } from '$lib/tauri';
  import { toast } from '$lib/stores/toast';
  import { floorsProblem, type CodeGraphFloors } from './code-graph-floors';

  // Null until read: saving values that were never read would overwrite the
  // stored ones with this page's guesses.
  let floors = $state<{ retrieval: number | null; post_rerank: number | null } | null>(null);
  let loadError = $state<string | null>(null);
  let saving = $state(false);
  const problem = $derived(floors ? floorsProblem(floors) : null);

  async function load() {
    loadError = null;
    try {
      floors = await invoke<CodeGraphFloors>('get_codegraph_floors');
    } catch (e) {
      floors = null;
      loadError = e instanceof Error ? e.message : String(e);
    }
  }

  async function save() {
    if (!floors || problem) return;
    saving = true;
    try {
      await invoke('set_codegraph_floors', { retrieval: floors.retrieval, postRerank: floors.post_rerank });
      toast.success('Code graph search floors saved for all projects');
    } catch (e) {
      toast.error(e);
      await load();
    } finally {
      saving = false;
    }
  }

  onMount(load);
</script>

<section class="cgf" aria-labelledby="cgf-title">
  <h2 id="cgf-title">Code graph search floors</h2>
  <p class="hint">
    How good a match must be for a code search to return it, in <strong>all projects</strong> on this computer.
    Higher values return fewer, safer matches.
  </p>
  {#if loadError}
    <p class="problem" role="alert">Could not read the floors: {loadError}</p>
    <button type="button" class="pr-btn" onclick={load}>Try again</button>
  {:else if !floors}
    <p class="hint">Loading…</p>
  {:else}
    <div class="fields">
      <label for="cgf-retrieval">
        <strong>Retrieval floor</strong>
        <span id="cgf-retrieval-help">First cut: matches scoring below it are dropped before they are ranked again.</span>
      </label>
      <input
        id="cgf-retrieval" type="number" min="0" max="1" step="0.01" bind:value={floors.retrieval}
        aria-describedby="cgf-retrieval-help"
      />
      <label for="cgf-post">
        <strong>Post-rerank floor</strong>
        <span id="cgf-post-help">Final cut: matches still below it after ranking are not returned.</span>
      </label>
      <input
        id="cgf-post" type="number" min="0" max="1" step="0.01" bind:value={floors.post_rerank}
        aria-describedby="cgf-post-help"
      />
    </div>
    {#if problem}<p class="problem" role="alert">{problem}</p>{/if}
    <button type="button" class="pr-btn" onclick={save} disabled={saving || problem !== null}>
      {saving ? 'Saving…' : 'Save floors'}
    </button>
  {/if}
  <p class="hint">
    The “Codegraph score floor” in the list above is a different number: it was the cut for code added
    automatically before an edit, which no longer uses a score, so changing it has no effect today.
  </p>
</section>

<style>
  .cgf {
    margin: 1rem 0;
    padding: 1.25rem 1.5rem;
    background: var(--surface-1, #1c1c1c);
    border: 1px solid var(--border-1, #2a2a2a);
    border-radius: 8px;
  }
  h2 {
    margin: 0 0 0.5rem;
    font-size: 1.1rem;
    font-weight: 600;
  }
  .hint {
    margin: 0.5rem 0;
    color: var(--text-2, #aaa);
    font-size: 0.85rem;
    line-height: 1.45;
  }
  .fields {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: center;
    gap: 0.75rem 1rem;
    margin: 0.75rem 0;
  }
  label {
    display: flex;
    flex-direction: column;
    gap: 0.15rem;
    font-size: 0.95rem;
  }
  label span {
    color: var(--text-2, #aaa);
    font-size: 0.82rem;
    line-height: 1.35;
  }
  input {
    width: 5.5em;
    padding: 0.35rem 0.4rem;
    background: var(--surface-2, #232323);
    color: var(--text-1, #e0e0e0);
    border: 1px solid var(--border-1, #2a2a2a);
    border-radius: 4px;
    font-size: 0.85rem;
  }
  input:focus-visible {
    outline: 2px solid var(--color-teal);
    outline-offset: 1px;
  }
  .problem {
    margin: 0.5rem 0;
    color: var(--color-pink);
    font-size: 0.85rem;
  }
</style>
