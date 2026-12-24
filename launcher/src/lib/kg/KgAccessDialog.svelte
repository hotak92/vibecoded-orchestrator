<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // "Access…" on the Knowledge Graph page: who can read a collection, one
  // note, or many notes. The rules are in `kg-access.ts`; the page writes.
  //
  // Saving is possible only once the stored access was read: shown wrong, it
  // would be saved wrong. It cannot be closed while saving, or a failure
  // would have nowhere to be shown.
  import { onMount, untrack } from 'svelte';
  import DialogRoot from '$lib/components/DialogRoot.svelte';
  import { invoke } from '$lib/tauri';
  import { toast } from '$lib/stores/toast';
  import type { KgNodeFull, ProjectRef } from '$lib/types/project-state';
  import {
    collectionChanges,
    noteRule,
    pickedRule,
    readersOf,
    sameRule,
    type KgAccessChange,
    type KgAccessTarget,
    type KgStoredAccess,
    type NoteMode,
    type NoteRule,
  } from './kg-access';

  interface Props {
    target: KgAccessTarget;
    /** The project whose permission reads the note. */
    actingId: string;
    projects: readonly ProjectRef[];
    notice?: string | null;
    /** Writes the change; rejects with the reason when it could not. */
    onSave: (change: KgAccessChange) => Promise<void>;
    onClose: () => void;
  }

  let { target: targetProp, actingId, projects, notice = null, onSave, onClose }: Props = $props();
  // The dialog is about what it was opened on, whatever the page does next.
  const target = untrack(() => targetProp);
  const acting = untrack(() => actingId);

  let ready = $state(false);
  let saving = $state(false);
  let error = $state<string | null>(null);

  // A collection
  let ownerId = $state<string | null>(null);
  let readers = $state<ReadonlySet<string>>(new Set());
  // One note
  let stored = $state<NoteRule | null>(null);
  // The answer
  let mode = $state<NoteMode | null>(null);
  let picked = $state<ReadonlySet<string>>(new Set());

  const nameOf = (id: string) => projects.find((p) => p.id === id)?.name ?? id;
  const gone = $derived([...picked].filter((id) => !projects.some((p) => p.id === id)).length);
  /** The project the collection belongs to keeps its access. */
  const keeps = (id: string) => id === ownerId && readers.has(id);
  const complete = $derived(target.kind === 'collection' || pickedRule(mode, picked) !== null);

  const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

  async function readStored(): Promise<void> {
    if (target.kind === 'collection') {
      // No project: every count comes from the cache, nothing is loaded.
      const cols = await invoke<KgStoredAccess[]>('kg_list_collections', { projectId: null });
      const found = cols.find((c) => c.name === target.collection);
      if (!found) throw new Error(`${target.collection} is no longer in the database`);
      ownerId = found.owner_project_id;
      readers = readersOf(found.grants);
    } else if (target.kind === 'node') {
      const note = await invoke<KgNodeFull>('kg_get_node', {
        projectId: acting,
        collection: target.collection,
        nodeId: target.nodeId,
      });
      stored = noteRule(note.cross_project_access);
    }
  }

  onMount(async () => {
    try {
      await readStored();
      if (target.kind === 'collection') picked = readers;
      else if (stored) {
        mode = stored.mode;
        picked = new Set(stored.project_ids);
      }
      ready = true;
    } catch (e) {
      error = `The current access could not be read, so it cannot be changed now: ${message(e)}`;
    }
  });

  function toggle(id: string) {
    const next = new Set(picked);
    if (!next.delete(id)) next.add(id);
    picked = next;
  }

  /** What Save writes; null = nothing was changed. */
  function change(): KgAccessChange | null {
    if (target.kind === 'collection') {
      const changes = collectionChanges(readers, picked, ownerId);
      return changes.length === 0 ? null : { changes };
    }
    const rule = pickedRule(mode, picked);
    return target.kind === 'node' && sameRule(stored, rule) ? null : rule;
  }

  /** The browser closes a dialog on a second Escape even when told not to. */
  let dismissed = false;
  function close() {
    if (saving) dismissed = true;
    else onClose();
  }

  async function save() {
    if (!ready || !complete || saving) return;
    const wanted = change();
    if (!wanted) {
      onClose();
      return;
    }
    saving = true;
    error = null;
    try {
      await onSave(wanted);
      toast.success('Access updated');
      onClose();
    } catch (e) {
      error = `Not saved: ${message(e)}`;
      if (dismissed) {
        toast.error(error);
        onClose();
        return;
      }
      // Part of it may be written: the next Save compares with what is
      // stored now.
      try {
        await readStored();
      } catch {
        ready = false;
        error = `${error}. The access stored now could not be read: close this window and open it again.`;
      }
    } finally {
      saving = false;
    }
  }

  const OPTIONS: { mode: NoteMode; title: string; text: string }[] = [
    { mode: 'shared', title: 'All projects', text: 'Every project that can read the collection.' },
    { mode: 'projects', title: 'Specific projects', text: 'Only the projects you tick.' },
    { mode: 'private', title: 'Only the project it belongs to', text: 'No other project can read it.' },
  ];
</script>

{#snippet projectList()}
  <ul>
    {#each projects as p (p.id)}
      <li>
        <label>
          <input
            type="checkbox"
            data-project={p.id}
            checked={picked.has(p.id)}
            disabled={saving || (target.kind === 'collection' && keeps(p.id))}
            onchange={() => toggle(p.id)}
          />
          <span>{p.name}</span>
          {#if p.id === ownerId}<small>owner</small>{/if}
        </label>
      </li>
    {:else}
      <li class="help">No projects yet.</li>
    {/each}
  </ul>
{/snippet}

<DialogRoot
  open={true}
  width="480px"
  ariaLabel={`Access: ${target.label}`}
  closeOnEscape={!saving}
  closeOnBackdrop={!saving}
  onClose={close}
>
  {#snippet header()}
    <div class="head">
      <div>
        <h3>Who can read this</h3>
        <p class="target">{target.label}</p>
      </div>
      <button type="button" class="x" onclick={close} disabled={saving} aria-label="Close">×</button>
    </div>
  {/snippet}
  {#snippet body()}
    {#if notice}<p class="notice" role="note">{notice}</p>{/if}
    {#if error}<p class="error" role="alert">{error}</p>{/if}
    {#if !ready}
      {#if !error}<p class="help" role="status">Loading…</p>{/if}
    {:else if target.kind === 'collection'}
      <p class="help">
        {ownerId
          ? `It belongs to ${nameOf(ownerId)}. Tick the other projects that can read it.`
          : 'It belongs to no project. Tick the projects that can read it.'}
        Only what you change is saved.
      </p>
      <div class="quick">
        <button
          type="button"
          class="btn"
          disabled={saving}
          onclick={() => (picked = new Set([...picked, ...projects.map((p) => p.id)]))}
        >Tick all</button>
        <button
          type="button"
          class="btn"
          disabled={saving}
          onclick={() => (picked = new Set([...picked].filter(keeps)))}
        >Untick all</button>
      </div>
      {@render projectList()}
    {:else}
      {#if target.kind === 'node-bulk'}
        <p class="help">Your choice replaces the access of all {target.nodeIds.length} notes.</p>
      {:else if !stored}
        <p class="help">
          This note has no rule of its own: every project that can read its collection can read it.
        </p>
      {/if}
      <fieldset disabled={saving}>
        <legend>Who can read {target.kind === 'node' ? 'this note' : 'these notes'}</legend>
        {#each OPTIONS as o (o.mode)}
          <label class="opt" class:active={mode === o.mode}>
            <input type="radio" name="kg-access" value={o.mode} bind:group={mode} />
            <span><strong>{o.title}</strong><small>{o.text}</small></span>
          </label>
        {/each}
      </fieldset>
      {#if mode === 'projects'}
        {@render projectList()}
        {#if gone !== 0}
          <p class="help">Also {gone} project{gone === 1 ? '' : 's'} no longer in the launcher.</p>
        {/if}
        {#if !complete}<p class="help">Tick at least one project.</p>{/if}
      {/if}
    {/if}
  {/snippet}
  {#snippet footer()}
    <div class="foot">
      <button type="button" class="btn" onclick={close} disabled={saving}>Cancel</button>
      <button
        type="button"
        class="btn go"
        data-testid="kg-access-save"
        onclick={save}
        disabled={saving || !ready || !complete}
      >{saving ? 'Saving…' : 'Save'}</button>
    </div>
  {/snippet}
</DialogRoot>

<style>
  .head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
  .head > div { min-width: 0; }
  h3 { margin: 0; font-size: 15px; font-weight: 700; }
  .target { margin: 4px 0 0; font-size: 12px; color: var(--color-mid); overflow-wrap: anywhere; }
  .x { padding: 0 6px; border: none; border-radius: 4px; background: none; color: var(--color-mid); font-size: 20px; line-height: 1; cursor: pointer; }
  .x:hover:not(:disabled) { color: var(--color-text); }
  .help { margin: 0 0 12px; font-size: 13px; line-height: 1.5; color: var(--color-mid); overflow-wrap: anywhere; }
  ul + .help { margin: 10px 0 0; }
  li.help { margin: 0; padding: 10px 12px; }
  .notice { margin: 0 0 12px; padding: 8px 10px; border-radius: 6px; font-size: 12px; background: rgba(255, 170, 136, 0.12); color: #fa8; }
  .error {
    margin: 0 0 12px; padding: 8px 10px; border-radius: 6px;
    border: 1px solid rgba(var(--color-pink-rgb), 0.3); background: rgba(var(--color-pink-rgb), 0.1);
    color: #ff9aa6; font-size: 12.5px; overflow-wrap: anywhere;
  }
  .quick { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; }
  .quick .btn { padding: 4px 10px; font-size: 12px; }
  fieldset { display: flex; flex-direction: column; gap: 8px; min-width: 0; margin: 0 0 12px; padding: 0; border: 0; }
  legend { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
  ul { list-style: none; margin: 0; padding: 0; max-height: 40vh; overflow-y: auto; border: 1px solid var(--color-border); border-radius: 8px; }
  li + li { border-top: 1px solid var(--color-border); }
  label { display: flex; align-items: center; gap: 10px; padding: 10px 12px; font-size: 13px; cursor: pointer; }
  label span { min-width: 0; overflow-wrap: anywhere; }
  .opt { align-items: flex-start; border: 1px solid var(--color-border); border-radius: 8px; }
  .opt.active { border-color: var(--color-teal); }
  small { font-size: 12px; color: var(--color-mid); }
  .opt small { display: block; margin-top: 2px; }
  input { flex-shrink: 0; accent-color: var(--color-teal); }
  .foot { display: flex; justify-content: flex-end; gap: 8px; }
  .btn {
    padding: 7px 16px; border-radius: 8px; border: 1px solid rgba(255, 255, 255, 0.16);
    background: rgba(255, 255, 255, 0.06); color: inherit; font: inherit; font-size: 13px; cursor: pointer;
  }
  .btn:hover:not(:disabled) { background: rgba(255, 255, 255, 0.12); }
  .btn.go { background: var(--color-teal); border-color: var(--color-teal); color: #001a17; font-weight: 600; }
  .btn.go:hover:not(:disabled) { background: var(--color-teal-hover); }
  .btn:disabled, .x:disabled { opacity: 0.5; cursor: not-allowed; }
  .btn:focus-visible, .x:focus-visible, input:focus-visible { outline: 2px solid var(--color-teal); outline-offset: 2px; }
</style>
