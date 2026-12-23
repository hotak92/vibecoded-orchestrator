<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<!--
  v0.2.111 — Preferences → Other AI providers: "Keys per provider".

  Per provider with more than one key: the keys by NAME, a radio "Use" for
  the one the gateway sends, a checkbox "Fallback" per other key, and the
  provider switch "Use other keys as fallback" (off = the chosen key only).
  A provider with one key shows just that key. "Add another key" opens the
  Secrets panel's add form pre-filled with the next free name.

  Every decision lives in `$lib/api/gateway_vendor_keys.ts` (vitest-covered);
  every control writes through a Rust command → `python -m
  vco_lib.gateway_vendor_keys` (rule A), and the card re-reads the state
  after it. Names only — the payload has no field that could hold a key.
  `load` / `save` / `clear` are injectable so the component test drives the
  real component. Brand: glass card, teal switch and radio accents, muted
  secondary text (`.claude/references/VCO_BRAND_REFERENCE.md`); the toggle
  styles mirror `ModelProvidersCard.svelte`.
-->
<script lang="ts">
  import { onMount } from 'svelte';
  import { goto } from '$app/navigation';
  import {
    addKeyHref,
    clearVendorKeys,
    keyBadge,
    planAfter,
    providerModel,
    providerStatus,
    saveNote,
    setVendorKeys,
    showVendorKeys,
    type KeysAction,
    type ProviderKeysModel,
    type VendorKeysAnswer,
    type VendorKeysListing,
  } from '$lib/api/gateway_vendor_keys';

  let {
    load = showVendorKeys,
    save = setVendorKeys,
    clear = clearVendorKeys,
    navigate = (href: string) => goto(href),
  }: {
    load?: (discover: boolean) => Promise<VendorKeysListing>;
    save?: (vendor: string, keys: string[], fallback: boolean) => Promise<VendorKeysAnswer>;
    clear?: (vendor: string) => Promise<VendorKeysAnswer>;
    navigate?: (href: string) => unknown;
  } = $props();

  let listing = $state<VendorKeysListing | null>(null);
  let problem = $state<string | null>(null);
  let looking = $state(false);
  let busy = $state<string | null>(null);
  let note = $state<{ vendor: string; text: string; tone: string } | null>(null);
  // Re-create the controls on every read: a radio or checkbox the USER
  // changed holds its new DOM state, and after a refused save it must show
  // the stored state again.
  let renderKey = $state(0);

  const models = $derived<ProviderKeysModel[]>(
    (listing?.vendors ?? []).map((row) => providerModel(row, listing?.gateway?.vendors?.[row.vendor])),
  );

  async function refresh(discover: boolean) {
    try {
      const next = await load(discover);
      if (!next.ok) {
        problem = next.error ?? 'The key choice could not be read.';
      } else {
        listing = next;
        problem = null;
      }
    } catch (err) {
      problem = err instanceof Error ? err.message : String(err);
    }
    renderKey += 1;
  }

  onMount(() => {
    // Fast read first (the choice + the gateway's view), then the
    // name-level discovery, which asks the secret stores about each name.
    void (async () => {
      await refresh(false);
      if (problem) return;
      looking = true;
      await refresh(true);
      looking = false;
    })();
  });

  async function change(model: ProviderKeysModel, action: KeysAction) {
    busy = model.vendor;
    note = null;
    const plan = planAfter(model, action);
    let answer: VendorKeysAnswer | null = null;
    try {
      answer = await save(model.vendor, plan.keys, plan.fallback);
    } catch {
      answer = null;
    }
    await refresh(true);
    note = { vendor: model.vendor, ...saveNote(model.display, answer) };
    busy = null;
  }

  async function reset(model: ProviderKeysModel) {
    busy = model.vendor;
    note = null;
    let answer: VendorKeysAnswer | null = null;
    try {
      answer = await clear(model.vendor);
    } catch {
      answer = null;
    }
    await refresh(true);
    note = { vendor: model.vendor, ...saveNote(model.display, answer) };
    busy = null;
  }
</script>

<section class="keys-card glass-card" aria-label="Keys per provider">
  <div class="keys-head">
    <h3 class="keys-title">Keys per provider</h3>
    {#if looking}<span class="keys-looking" data-testid="keys-looking">looking for keys…</span>{/if}
  </div>
  <p class="keys-intro">
    With a second subscription of a provider, store its key under another name and choose here
    which one the gateway uses. The others can stand in when the chosen key is out of quota or
    refused. A change applies to the next request — no restart.
  </p>

  {#if problem}
    <p class="keys-problem" role="alert">{problem}</p>
  {/if}

  {#key renderKey}
    <ul class="keys-list">
      {#each models as model (model.vendor)}
        {@const status = providerStatus(
          model,
          listing?.gateway?.vendors?.[model.vendor],
          !!listing?.gateway?.ok,
        )}
        <li class="keys-provider" data-keys-provider={model.vendor}>
          <div class="keys-provider-head">
            <span class="keys-provider-name">{model.display}</span>
            <span class="keys-status keys-tone-{status.tone}" data-testid="keys-status-{model.vendor}"
              >{status.text}</span
            >
          </div>

          {#if model.multi}
            <ul class="keys-names" role="radiogroup" aria-label="Key {model.display} uses">
              {#each model.lines as line (line.name)}
                {@const badge = keyBadge(line)}
                <li class="keys-name-row">
                  <label class="keys-use">
                    <input
                      type="radio"
                      name="keys-use-{model.vendor}"
                      value={line.name}
                      checked={line.name === model.primary}
                      disabled={busy === model.vendor}
                      data-testid="keys-use-{model.vendor}-{line.name}"
                      onchange={() => change(model, { kind: 'primary', name: line.name })}
                    />
                    <span class="keys-name">{line.name}</span>
                  </label>
                  {#if line.name !== model.primary}
                    <label class="keys-fallback" class:keys-dim={!model.fallbackOn}>
                      <input
                        type="checkbox"
                        checked={model.fallbacks.includes(line.name)}
                        disabled={busy === model.vendor}
                        data-testid="keys-fallback-{model.vendor}-{line.name}"
                        onchange={(e) =>
                          change(model, {
                            kind: 'fallbackKey',
                            name: line.name,
                            on: (e.target as HTMLInputElement).checked,
                          })}
                      />
                      Fallback
                    </label>
                  {:else}
                    <span class="keys-role">used</span>
                  {/if}
                  {#if badge.text}<span class="keys-badge keys-tone-{badge.tone}">{badge.text}</span>{/if}
                </li>
              {/each}
            </ul>
            <div class="keys-switch-row">
              <span class="keys-switch-label">Use other keys as fallback</span>
              <label class="toggle-switch">
                <input
                  type="checkbox"
                  checked={model.fallbackOn}
                  disabled={busy === model.vendor}
                  aria-label="Use other {model.display} keys as fallback"
                  data-testid="keys-fallback-switch-{model.vendor}"
                  onchange={(e) =>
                    change(model, { kind: 'fallback', on: (e.target as HTMLInputElement).checked })}
                />
                <span class="toggle-slider"></span>
              </label>
            </div>
          {:else if model.lines.length}
            {@const badge = keyBadge(model.lines[0])}
            <p class="keys-single" data-testid="keys-single-{model.vendor}">
              Key: <span class="keys-name">{model.lines[0].name}</span>
              {#if badge.text}<span class="keys-badge keys-tone-{badge.tone}">{badge.text}</span>{/if}
            </p>
          {/if}

          <div class="keys-actions">
            {#if addKeyHref(model)}
              <button
                type="button"
                class="keys-link"
                data-testid="keys-add-{model.vendor}"
                onclick={() => navigate(addKeyHref(model) as string)}
              >Add another key ({model.nextFreeName})</button>
            {/if}
            {#if model.hasEntry}
              <button
                type="button"
                class="keys-link"
                disabled={busy === model.vendor}
                data-testid="keys-reset-{model.vendor}"
                onclick={() => reset(model)}
              >Back to the default key</button>
            {/if}
          </div>
          {#if note && note.vendor === model.vendor}
            <p class="keys-note keys-tone-{note.tone}" data-testid="keys-note-{model.vendor}">{note.text}</p>
          {/if}
        </li>
      {/each}
    </ul>
  {/key}
</section>

<style>
  .keys-card {
    margin-top: 18px;
    padding: 18px 22px;
    border: 1px solid rgba(255, 255, 255, 0.06);
  }

  .keys-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 6px;
  }

  .keys-title {
    font-size: 14px;
    font-weight: 800;
    color: var(--color-text);
  }

  .keys-looking {
    font-size: 11px;
    color: var(--color-muted);
  }

  .keys-intro {
    font-size: 12px;
    color: var(--color-mid);
    line-height: 1.5;
    margin-bottom: 12px;
  }

  .keys-list,
  .keys-names {
    list-style: none;
    margin: 0;
    padding: 0;
  }

  .keys-provider {
    padding: 10px 0;
    border-top: 1px solid rgba(255, 255, 255, 0.04);
  }

  .keys-provider-head {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 10px;
    margin-bottom: 6px;
  }

  .keys-provider-name {
    font-size: 13px;
    font-weight: 700;
    color: var(--color-text);
  }

  .keys-status,
  .keys-badge,
  .keys-role,
  .keys-note {
    font-size: 11px;
  }

  .keys-name-row {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto auto;
    align-items: center;
    gap: 12px;
    padding: 3px 0;
  }

  .keys-use,
  .keys-fallback {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    font-size: 12px;
    color: var(--color-mid);
    cursor: pointer;
  }

  .keys-use input,
  .keys-fallback input {
    accent-color: var(--color-teal);
  }

  .keys-dim {
    opacity: 0.55;
  }

  .keys-name {
    font-family: var(--font-mono, monospace);
    font-size: 12px;
    color: var(--color-text);
  }

  .keys-role {
    color: var(--color-muted);
  }

  .keys-single {
    font-size: 12px;
    color: var(--color-mid);
    display: flex;
    gap: 8px;
    align-items: baseline;
  }

  .keys-switch-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-top: 8px;
  }

  .keys-switch-label {
    font-size: 12px;
    color: var(--color-mid);
  }

  .keys-actions {
    display: flex;
    gap: 16px;
    margin-top: 6px;
  }

  .keys-link {
    background: none;
    border: none;
    padding: 0;
    font-size: 11px;
    color: var(--color-teal);
    cursor: pointer;
  }

  .keys-link:disabled {
    opacity: 0.4;
    cursor: not-allowed;
  }

  .keys-note {
    margin-top: 6px;
    line-height: 1.5;
  }

  .keys-problem {
    font-size: 12px;
    color: var(--color-pink);
  }

  .keys-tone-ok {
    color: var(--color-teal);
  }

  .keys-tone-warn {
    color: var(--color-pink);
  }

  .keys-tone-bad {
    color: var(--color-pink);
  }

  .keys-tone-muted {
    color: var(--color-muted);
  }

  /* Toggle styles mirror ModelProvidersCard.svelte (Svelte scopes CSS per
     component, so the vocabulary is repeated rather than shared). */
  .toggle-switch {
    position: relative;
    display: inline-block;
    width: 44px;
    height: 24px;
    flex-shrink: 0;
  }

  .toggle-switch input {
    opacity: 0;
    width: 0;
    height: 0;
  }

  .toggle-slider {
    position: absolute;
    inset: 0;
    background: var(--color-muted);
    border-radius: 24px;
    cursor: pointer;
    transition: background 0.3s;
  }

  .toggle-slider::before {
    content: '';
    position: absolute;
    height: 18px;
    width: 18px;
    left: 3px;
    bottom: 3px;
    background: white;
    border-radius: 50%;
    transition: transform 0.3s;
  }

  .toggle-switch input:checked + .toggle-slider {
    background: var(--color-teal);
  }

  .toggle-switch input:checked + .toggle-slider::before {
    transform: translateX(20px);
  }

  .toggle-switch input:disabled + .toggle-slider {
    opacity: 0.4;
    cursor: not-allowed;
  }
</style>
