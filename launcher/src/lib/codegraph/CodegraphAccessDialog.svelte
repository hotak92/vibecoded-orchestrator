<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // "Assign access...": which other projects may read one project's code
  // graph. It works for any project, not only the selected one: there is no
  // security boundary between projects on the same machine, and switching
  // project first to grant read access is friction without payoff (reported
  // 2026-04-28). The caller resolves the owner by id (`ownerOf`).
  //
  // Saving is possible only once the current grants were read: without them
  // every box would be empty and Save would revoke what is there. It cannot
  // be closed while saving, or a failure would have nowhere to be shown.
  import { onMount, untrack } from 'svelte';
  import DialogRoot from '$lib/components/DialogRoot.svelte';
  import { invoke } from '$lib/tauri';
  import { toast } from '$lib/stores/toast';
  import type { CodegraphAccessMatrix, ProjectRef } from '$lib/types/project-state';
  import { accessChanges } from './codegraph-scope';

  interface Props {
    owner: ProjectRef;
    projects: readonly ProjectRef[];
    onClose: () => void;
    /** Some grant was written. */
    onSaved: () => void;
  }

  let { owner, projects, onClose, onSaved }: Props = $props();

  const ownerId = untrack(() => owner.id);
  const others = $derived(projects.filter((p) => p.id !== ownerId));
  /** The grants as stored; null until they were read. */
  let granted = $state<ReadonlySet<string> | null>(null);
  let checked = $state<ReadonlySet<string>>(new Set());
  let saving = $state(false);
  let error = $state<string | null>(null);

  const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

  onMount(async () => {
    try {
      const matrix = await invoke<CodegraphAccessMatrix>('codegraph_list_access', { projectId: ownerId });
      granted = new Set(matrix.readable_by.map((p) => p.id));
      checked = granted;
    } catch (e) {
      error = `The current access could not be read, so it cannot be changed now: ${message(e)}`;
    }
  });

  function toggle(id: string) {
    const next = new Set(checked);
    if (!next.delete(id)) next.add(id);
    checked = next;
  }

  /** The browser closes a dialog on a second Escape even when told not to. */
  let dismissed = false;
  function close() {
    if (saving) dismissed = true;
    else onClose();
  }

  async function save() {
    if (!granted || saving) return;
    const changes = accessChanges(granted, checked);
    if (changes.length === 0) {
      onClose();
      return;
    }
    saving = true;
    error = null;
    const results = await Promise.allSettled(
      changes.map((c) =>
        invoke('codegraph_grant_access', {
          req: {
            grantor_project_id: ownerId,
            grantee_project_id: c.projectId,
            access_level: c.level,
          },
        }),
      ),
    );
    saving = false;
    const stored = new Set(granted);
    const failed: string[] = [];
    results.forEach((r, i) => {
      const { projectId, level } = changes[i];
      if (r.status === 'rejected') {
        const name = projects.find((p) => p.id === projectId)?.name ?? projectId;
        failed.push(`${name}: ${message(r.reason)}`);
      } else if (level === 'read') stored.add(projectId);
      else stored.delete(projectId);
    });
    // What was written stays written: Save again only retries the rest.
    granted = stored;
    if (failed.length !== changes.length) onSaved();
    if (failed.length !== 0) {
      error = `Not saved for ${failed.join('; ')}`;
      if (dismissed) {
        toast.error(error);
        onClose();
      }
      return;
    }
    toast.success(`Code graph access updated for ${owner.name}`);
    onClose();
  }
</script>

<DialogRoot
  open={true}
  width="480px"
  ariaLabel={`Code graph access: ${owner.name}`}
  closeOnEscape={!saving}
  closeOnBackdrop={!saving}
  onClose={close}
>
  {#snippet header()}
    <div class="head">
      <h3>Code graph access: {owner.name}</h3>
      <button type="button" class="x" onclick={close} disabled={saving} aria-label="Close">×</button>
    </div>
  {/snippet}
  {#snippet body()}
    <p class="help">
      Pick which other projects can read the code graph of {owner.name}. They can search in it, not
      change it.
    </p>
    {#if error}<p class="error" role="alert">{error}</p>{/if}
    {#if others.length === 0}
      <p class="help">No other projects to grant access to.</p>
    {:else if granted}
      <ul>
        {#each others as p (p.id)}
          <li>
            <label>
              <input
                type="checkbox"
                data-project={p.id}
                checked={checked.has(p.id)}
                disabled={saving}
                onchange={() => toggle(p.id)}
              />
              <span>{p.name}</span>
            </label>
          </li>
        {/each}
      </ul>
    {:else if !error}
      <p class="help" role="status">Loading…</p>
    {/if}
  {/snippet}
  {#snippet footer()}
    <div class="foot">
      <button type="button" class="btn" onclick={close} disabled={saving}>Cancel</button>
      <button
        type="button"
        class="btn go"
        data-testid="access-save"
        onclick={save}
        disabled={saving || !granted || others.length === 0}
      >{saving ? 'Saving…' : 'Save'}</button>
    </div>
  {/snippet}
</DialogRoot>

<style>
  .head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
  h3 { margin: 0; font-size: 15px; font-weight: 700; overflow-wrap: anywhere; }
  .x { padding: 0 6px; border: none; border-radius: 4px; background: none; color: var(--color-mid); font-size: 20px; line-height: 1; cursor: pointer; }
  .x:hover:not(:disabled) { color: var(--color-text); }
  .help { margin: 0 0 12px; font-size: 13px; line-height: 1.5; color: var(--color-mid); overflow-wrap: anywhere; }
  .error {
    margin: 0 0 12px; padding: 8px 10px; border-radius: 6px;
    border: 1px solid rgba(var(--color-pink-rgb), 0.3); background: rgba(var(--color-pink-rgb), 0.1);
    color: #ff9aa6; font-size: 12.5px; overflow-wrap: anywhere;
  }
  ul { list-style: none; margin: 0; padding: 0; border: 1px solid var(--color-border); border-radius: 8px; }
  li + li { border-top: 1px solid var(--color-border); }
  label { display: flex; align-items: center; gap: 10px; padding: 10px 12px; font-size: 13px; cursor: pointer; }
  label span { min-width: 0; overflow-wrap: anywhere; }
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
