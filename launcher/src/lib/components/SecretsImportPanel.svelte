<!--
  Bug H (v0.2.8 / Phase 5 of 2026-05-13 secrets migration plan):
  one-shot import surface for migrating on-disk secret stores into the
  launcher keychain.

  Value-handling rule (INVIOLABLE): this component only ever holds the
  KEY and the SOURCE descriptor — never the raw value. The backend
  reads the value from disk itself when `registerSecretFromSource` is
  called.

  Placement: step 3 ("Import existing") of SecretsPanel (approved GUI
  mockup, 2026-12-04). One row per key found on disk, with its source and
  an "already imported" badge.

  Usage example:
    <script>
      import SecretsImportPanel from '$lib/components/SecretsImportPanel.svelte';
    </script>
    <SecretsImportPanel />
-->
<script lang="ts">
  import { onMount } from 'svelte';
  import {
    listImportableSecretKeys,
    registerSecretFromSource,
    type ImportableSecretKey
  } from '$lib/stores/secrets';
  import { duplicateSelectedKeys, shortSourcePath, sourceLabel } from '$lib/secrets-import-view';

  let rows: ImportableSecretKey[] = [];
  let selected = new Set<string>(); // keyed by `${source}::${key}`
  let loading = false;
  let importing = false;
  let error: string | null = null;
  let results: Array<{ key: string; ok: boolean; msg?: string }> = [];

  function rowId(r: ImportableSecretKey): string {
    return `${r.source}::${r.key}`;
  }

  async function refresh(): Promise<void> {
    loading = true;
    error = null;
    try {
      rows = await listImportableSecretKeys();
    } catch (e) {
      error = String(e);
    } finally {
      loading = false;
    }
  }

  function toggle(r: ImportableSecretKey): void {
    const id = rowId(r);
    if (selected.has(id)) {
      selected.delete(id);
    } else {
      selected.add(id);
    }
    // Trigger reactivity.
    selected = new Set(selected);
  }

  // Two ticked rows with one key would land in the one Shared slot, the
  // last one's value winning: named, and Import waits for one per key.
  $: duplicateKeys = duplicateSelectedKeys(rows, selected, rowId);

  async function importSelected(): Promise<void> {
    if (duplicateKeys.length > 0) return;
    importing = true;
    results = [];
    for (const r of rows) {
      if (!selected.has(rowId(r))) continue;
      try {
        await registerSecretFromSource(r.key, r.source);
        results = [...results, { key: r.key, ok: true }];
      } catch (e) {
        results = [...results, { key: r.key, ok: false, msg: String(e) }];
      }
    }
    importing = false;
    // Re-enumerate so the "already_in_keychain" badges refresh.
    await refresh();
    selected = new Set();
  }

  onMount(refresh);
</script>

<section class="secrets-import">
  <header>
    <div>
      <h3>Import existing secrets</h3>
      <details class="why">
        <summary>Learn more</summary>
        <p class="sub">
          Keys found on disk in the canonical places. Importing reads the value
          from disk and stores it in the OS keychain; the launcher never shows it.
        </p>
      </details>
    </div>
    <button class="btn" on:click={refresh} disabled={loading}>Refresh</button>
  </header>

  {#if error}
    <p class="error">Could not enumerate sources: {error}</p>
  {/if}

  {#if loading}
    <p class="sub">Scanning canonical sources&hellip;</p>
  {:else if rows.length === 0}
    <p class="sub">No importable secrets found on disk.</p>
  {:else}
    <ul class="rows">
      {#each rows as r (rowId(r))}
        {@const src = sourceLabel(r.source)}
        <li class:done={r.already_in_keychain}>
          <label>
            <input
              type="checkbox"
              checked={selected.has(rowId(r))}
              disabled={r.already_in_keychain || importing}
              on:change={() => toggle(r)}
            />
            <span class="key">{r.key}</span>
            <span class="source" title={src.path || r.source}
              >{src.kind}{#if src.path}<span class="path"> · {shortSourcePath(src.path)}</span>{/if}</span
            >
            {#if r.already_in_keychain}
              <span class="badge">already imported</span>
            {/if}
          </label>
        </li>
      {/each}
    </ul>

    {#if duplicateKeys.length > 0}
      <p class="warn" role="alert" data-testid="secrets-import-duplicate">
        {duplicateKeys.join(', ')}
        {duplicateKeys.length === 1 ? 'is' : 'are'} ticked in more than one file. Every import goes to the
        same Shared secret, so only one value can be kept: tick one file per key.
      </p>
    {/if}
    <div class="actions">
      <button
        class="btn primary"
        on:click={importSelected}
        disabled={importing || selected.size === 0 || duplicateKeys.length > 0}
      >
        {importing ? 'Importing…' : `Import selected (${selected.size})`}
      </button>
    </div>
  {/if}

  {#if results.length > 0}
    <h4>Import results</h4>
    <ul class="results">
      {#each results as r}
        <li class:ok={r.ok} class:err={!r.ok}>
          {r.key}: {r.ok ? 'imported' : r.msg ?? 'failed'}
        </li>
      {/each}
    </ul>
  {/if}
</section>

<style>
  .secrets-import { display: flex; flex-direction: column; gap: 0.75rem; }
  header { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; }
  h3 { margin: 0 0 4px; font-size: 15px; color: var(--color-text); }
  h4 { margin: 6px 0 0; font-size: 13px; color: var(--color-text); }
  .sub { margin: 0; font-size: 12px; color: var(--color-mid); }
  .why summary { cursor: pointer; font-size: 11.5px; color: var(--color-teal); width: fit-content; }
  .why .sub { margin-top: 4px; }
  .rows { list-style: none; padding: 0; margin: 0; display: flex; flex-direction: column; gap: 4px; }
  .rows li {
    padding: 6px 12px;
    border: 1px solid var(--color-border);
    border-radius: 10px;
    background: rgba(255, 255, 255, 0.03);
  }
  .rows li.done { opacity: 0.6; }
  .rows label { display: grid; grid-template-columns: 22px minmax(0, 1fr) auto auto; gap: 12px; align-items: center; cursor: pointer; }
  .key { font-weight: 600; font-family: ui-monospace, monospace; font-size: 12.5px; color: var(--color-text); overflow: hidden; text-overflow: ellipsis; }
  /* `--muted` and `--accent-soft` are defined nowhere either: the badge
     painted #eef behind the page's near-white text. */
  .source { color: var(--color-mid); font-size: 11px; padding: 2px 8px; border-radius: 8px; background: rgba(255, 255, 255, 0.06); white-space: nowrap; }
  .source .path { font-family: ui-monospace, monospace; }
  .warn { margin: 0; font-size: 12px; color: #ffc846; padding: 8px 12px; border: 1px solid rgba(255, 200, 70, 0.35); border-radius: 10px; background: rgba(255, 200, 70, 0.07); }
  .badge { background: rgba(var(--color-purple-rgb), 0.18); padding: 0.1rem 0.5rem; border-radius: 8px; font-size: 11px; white-space: nowrap; }
  .actions { display: flex; gap: 8px; }
  .btn {
    padding: 6px 12px; border-radius: 8px; cursor: pointer; font: inherit; font-size: 12px;
    border: 1px solid rgba(255, 255, 255, 0.12); background: rgba(255, 255, 255, 0.05); color: var(--color-text);
  }
  .btn:disabled { opacity: 0.5; cursor: default; }
  .btn.primary { background: var(--color-teal); border-color: var(--color-teal); color: #001a17; font-weight: 700; }
  /* v0.2.91 F-15: `--danger` and `--success` are defined NOWHERE in
     app.css, so these always painted their inline fallbacks — #c00 dark red
     and #060 dark green, hues that appear in no other surface of a
     navy/teal/purple/pink product. Repointed at the real tokens
     (launcher/src/app.css `@theme`). */
  .error { color: var(--color-pink); }
  .results { margin: 0; padding-left: 18px; font-size: 12.5px; }
  .results li.ok { color: var(--color-teal); }
  .results li.err { color: var(--color-pink); }
</style>
