<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // v0.2.106 (owner ruling 2026-11-11) — Preferences → Local model
  // unloading. ONE machine-wide idle time (or Never); the hub reads it and
  // unloads the model. v0.2.111 (owner 2026-12-11: "it is the keep-alive"):
  // Keep loaded — the models the hub never unloads for being idle and loads
  // once the server is up. Every decision lives in
  // `$lib/api/local_models_lifetime` (vitest-pinned); validation is the Rust parser
  // and model table the hub resolves with.
  import { onMount } from 'svelte';
  import { invoke } from '$lib/tauri';
  import Dropdown from '$lib/components/Dropdown.svelte';
  import {
    CUSTOM_PRESET,
    IDLE_PRESETS,
    idleSummary,
    keepLoadedSummary,
    keepOptionLabel,
    loadKeepLoaded,
    loadOllamaIdle,
    presetFor,
    saveKeepLoaded,
    saveOllamaIdle,
    toggleKeepLoaded,
    type KeepLoadedState,
    type OllamaIdleState,
  } from '$lib/api/local_models_lifetime';

  let idle = $state<OllamaIdleState | null>(null);
  let keep = $state<KeepLoadedState | null>(null);
  let preset = $state<string>('10m');
  let custom = $state('');
  let loading = $state(true);
  let saving = $state(false);
  let saved = $state(false);
  let error = $state<string | null>(null);

  function apply(next: OllamaIdleState) {
    idle = next;
    preset = presetFor(next);
    custom = preset === CUSTOM_PRESET ? (next.stored ?? '') : '';
  }

  async function save(value: string | null) {
    saving = true;
    saved = false;
    error = null;
    try {
      apply(await saveOllamaIdle({ invoke }, value));
      saved = true;
    } catch (e) {
      error = String(e);
    } finally {
      saving = false;
    }
  }

  function onPreset(v: string) {
    preset = v;
    if (v !== CUSTOM_PRESET) void save(v);
  }

  // Keep loaded: ticking a model adds it to the list or removes it, and the
  // backend stores the whole list (it refuses a model it cannot honour).
  async function tick(id: string) {
    if (!keep) return;
    saving = true;
    saved = false;
    error = null;
    try {
      keep = await saveKeepLoaded({ invoke }, toggleKeepLoaded(keep, id));
      saved = true;
    } catch (e) {
      error = String(e);
    } finally {
      saving = false;
    }
  }

  onMount(async () => {
    try {
      apply(await loadOllamaIdle({ invoke }));
      keep = await loadKeepLoaded({ invoke });
    } catch (e) {
      error = String(e);
    } finally {
      loading = false;
    }
  });
</script>

<div data-testid="ollama-idle-unload">
  <div class="oiu-row">
    <div class="oiu-text">
      <strong>Unload an idle model after</strong>
      <span class="oiu-hint">
        How long the local model server keeps an embedding or summary model in memory after the
        last VCO request that used it. Shorter frees RAM / VRAM sooner (a model can take 1–3 GB);
        the next lookup then waits about 2 seconds while the model loads again. While you work, the
        knowledge-graph lookups made on every tool call keep using the model, so it stays loaded
        unless the gap between them is longer than this.
        <br /><br />
        The background hub applies it to every project: it checks the loaded models every few
        seconds and picks up a change on its next check, with nothing to restart. The server's own
        idle timer is off, so this setting is what happens — Never included. While the hub is not
        running, nothing is unloaded. To keep a model loaded for good, tick it in
        <strong>Keep loaded</strong> below: the hub never unloads a ticked model for being idle.
      </span>
    </div>
    <div class="oiu-dd">
      <Dropdown
        options={IDLE_PRESETS}
        value={preset}
        disabled={loading || saving}
        ariaLabel="Unload an idle local model after"
        onChange={(v: string) => onPreset(v)}
      />
    </div>
  </div>
  {#if keep}
    <div class="oiu-row oiu-keep" data-testid="local-models-keep-loaded">
      <div class="oiu-text">
        <strong>Keep loaded</strong>
        <span class="oiu-hint">
          Models the hub never unloads for being idle, whatever the idle time above says. It also asks
          the server to load each one when the server starts, so it is in memory before the first
          request needs it. Each one holds its RAM / VRAM the whole time. One limit: the server itself
          drops its least recently used model when a new one needs the room, and a ticked model can be
          the one dropped — it then loads again on its next request.
        </span>
      </div>
      <div class="oiu-checks">
        {#each keep.registry as m (m.id)}
          <label class="oiu-check">
            <input
              type="checkbox"
              checked={keep.models.includes(m.id)}
              disabled={saving || !m.loads_on_pinned_build}
              onchange={() => void tick(m.id)}
            />
            <span>{keepOptionLabel(m)}</span>
          </label>
        {/each}
      </div>
    </div>
    <p class="oiu-hint oiu-summary">{keepLoadedSummary(keep)}</p>
  {/if}
  {#if preset === CUSTOM_PRESET}
    <div class="oiu-custom">
      <input
        type="text"
        class="oiu-input"
        placeholder="e.g. 15m, 90s, 1m30s"
        aria-label="Idle time before unloading"
        bind:value={custom}
        disabled={saving}
        onkeydown={(e) => {
          if (e.key === 'Enter') void save(custom);
        }}
      />
      <button class="oiu-btn" disabled={saving || custom.trim() === ''} onclick={() => void save(custom)}>
        Save
      </button>
      <span class="oiu-hint">Whole hours, minutes or seconds, up to {idle?.max_idle ?? '30m'}.</span>
    </div>
  {/if}
  {#if idle}
    <p class="oiu-hint oiu-summary">
      {idleSummary(idle)}
      {#if idle.stored !== null}
        <button class="oiu-link" disabled={saving} onclick={() => void save(null)}>Use the default</button>
      {/if}
    </p>
  {/if}
  {#if saving}
    <p class="oiu-hint">Saving…</p>
  {:else if saved}
    <p class="oiu-hint oiu-saved">Saved!</p>
  {/if}
  {#if error}
    <p class="oiu-error">Couldn't save: {error}</p>
  {/if}
</div>

<style>
  /* The Preferences page's row tokens (its styles are page-scoped, so this
     component carries the few it uses — same as KgEmbedStatus). */
  .oiu-row {
    display: flex; align-items: center; justify-content: space-between; gap: 16px;
    padding: 10px 14px; background: rgba(255,255,255,0.03); border-radius: 6px;
    border: 1px solid rgba(255,255,255,0.06);
  }
  .oiu-text { display: flex; flex-direction: column; gap: 3px; }
  .oiu-text strong { font-size: 12px; color: #ccc; font-weight: 500; }
  .oiu-hint { font-size: 11px; color: #888; max-width: 480px; line-height: 1.5; }
  .oiu-dd { width: 260px; }
  .oiu-keep { align-items: flex-start; }
  .oiu-checks { display: flex; flex-direction: column; gap: 4px; width: 340px; max-height: 150px; overflow-y: auto; }
  .oiu-check { display: flex; align-items: center; gap: 8px; font-size: 11px; color: #bbb; cursor: pointer; }
  .oiu-check input { flex: none; }
  .oiu-custom { display: flex; align-items: center; gap: 8px; margin-top: 8px; }
  .oiu-input {
    background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.1);
    color: inherit; padding: 5px 8px; border-radius: 4px; font-size: 12px; width: 140px;
  }
  .oiu-btn {
    background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.1);
    color: inherit; padding: 5px 14px; border-radius: 4px; cursor: pointer;
    font-size: 12px; font-weight: 500;
  }
  .oiu-btn:hover { background: rgba(255,255,255,0.09); }
  .oiu-summary { margin: 8px 0 0; max-width: none; }
  .oiu-link {
    background: none; border: none; color: rgb(0,191,166); cursor: pointer;
    font-size: 11px; padding: 0 0 0 6px; text-decoration: underline;
  }
  .oiu-saved { color: rgb(0,191,166); font-weight: 500; }
  .oiu-error {
    margin-top: 8px; padding: 8px 12px;
    background: rgba(229,77,77,0.1); border: 1px solid rgba(229,77,77,0.25);
    border-radius: 4px; color: rgb(255,140,140); font-size: 11px;
  }
</style>
