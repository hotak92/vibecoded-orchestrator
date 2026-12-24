<script lang="ts">
  /**
   * RetrievalTuningPanel.svelte — the four KG score tiers of
   * knowledge/concepts/score-driven-retrieval-tiers.md, machine-global.
   *
   * v0.2.22 Item #13 (2026-05-20) introduced the panel; v0.2.114 wired it.
   * A save writes <vct_root_dir>/retrieval-tuning.toml through the Tauri
   * command `retrieval_tuning_set`, which then re-projects every registered
   * project's env (like the code-graph floors below): `KG_TIER_*` and
   * `KG_TIER_*_ARCTIC` land in each `.claude/settings.json` env and the
   * weaviate-kg MCP of every new Claude session reads them
   * (`weaviate_mcp/kg_query_core.py`).
   *
   * Two sets: the file holds one set of four tiers for the default
   * embedding family (qwen3, OpenAI) and one for the arctic model, whose
   * scores sit lower. Search uses the set of the ACTIVE embedding profile
   * (Preferences → Embedding profile), so this panel shows and edits that
   * set only, and says which one it is; "Reset" restores that set's
   * defaults. `retrieval_tuning_get` returns the profile with the values.
   *
   * The pre-v0.2.114 "Codegraph score floor" slider is gone: superseded by
   * the post-rerank floor of "Code graph search floors"
   * (CodeGraphFloors.svelte, right below this panel).
   *
   * Invariant, per set: min < single_chunk < three_chunks < full (strict),
   * every value in [0, 1]. Validation is client-side AND server-side; the
   * Rust command is the authoritative gate. We do NOT auto-clamp — when the
   * user drags a slider out of order we surface an inline error and refuse
   * the save.
   *
   * Every control has a mouseover tooltip (Dev Constraint per the
   * v0.2.22 plan: "all controls have mouseover tooltips").
   */
  import { onMount } from 'svelte';
  import { invoke } from '$lib/tauri';
  import { toast } from '$lib/stores/toast';

  /** Wire shape — matches the Rust `RetrievalTuning` struct exactly. */
  interface RetrievalTuning {
    kg_tier_min: number;
    kg_tier_single_chunk: number;
    kg_tier_three_chunks: number;
    kg_tier_full: number;
    kg_tier_min_arctic: number;
    kg_tier_single_chunk_arctic: number;
    kg_tier_three_chunks_arctic: number;
    kg_tier_full_arctic: number;
  }
  type TierProfile = 'default' | 'arctic';
  /** Wire shape of `retrieval_tuning_get` / `_reset` (`RetrievalTuningView`). */
  interface RetrievalTuningView {
    active_embedding: string;
    profile: TierProfile;
    tuning: RetrievalTuning;
  }
  type TuningKey = keyof RetrievalTuning;
  type BaseKey = 'kg_tier_min' | 'kg_tier_single_chunk' | 'kg_tier_three_chunks' | 'kg_tier_full';

  /**
   * Calibrated defaults (kg_query_core.py `_TIER_THRESHOLDS` /
   * `_ARCTIC_TIER_THRESHOLDS`). The Rust side is the authoritative source
   * (its unit tests pin them); we duplicate so the per-slider tooltip and
   * the ↺ buttons work before the first round-trip completes.
   */
  const DEFAULTS: RetrievalTuning = {
    kg_tier_min: 0.42,
    kg_tier_single_chunk: 0.55,
    kg_tier_three_chunks: 0.65,
    kg_tier_full: 0.75,
    kg_tier_min_arctic: 0.3,
    kg_tier_single_chunk_arctic: 0.45,
    kg_tier_three_chunks_arctic: 0.56,
    kg_tier_full_arctic: 0.68,
  };

  /** The four tiers in order; a set's field is the base key, `_arctic` added for arctic. */
  const BASE_KEYS: BaseKey[] = ['kg_tier_min', 'kg_tier_single_chunk', 'kg_tier_three_chunks', 'kg_tier_full'];

  function keyFor(base: BaseKey, profile: TierProfile): TuningKey {
    return (profile === 'arctic' ? `${base}_arctic` : base) as TuningKey;
  }

  /** The env var search reads for that field (`KG_TIER_MIN`, `KG_TIER_MIN_ARCTIC`, …). */
  function envFor(key: TuningKey): string {
    return key.toUpperCase();
  }

  interface KnobMeta {
    base: BaseKey;
    label: string;
    description: string;
    tooltip: string;
  }

  const KNOBS: KnobMeta[] = [
    {
      base: 'kg_tier_min',
      label: 'KG: discard floor',
      description: 'A knowledge-graph result scoring below this is dropped as noise.',
      tooltip:
        'Below this score → discard. Above → show the node summary. Must be lower than the single-chunk threshold.',
    },
    {
      base: 'kg_tier_single_chunk',
      label: 'KG: single-chunk threshold',
      description:
        'Above this score the matched passage (~2000 characters) is shown instead of just the summary.',
      tooltip:
        'Above this → show the matched passage only. Must sit between the discard floor and the three-chunks threshold.',
    },
    {
      base: 'kg_tier_three_chunks',
      label: 'KG: three-chunks threshold',
      description: 'Above this score the matched passage is shown with its two neighbours.',
      tooltip:
        'Above this → show 3 passages (the match and its 2 neighbours). Must sit between the single-chunk and full-node thresholds.',
    },
    {
      base: 'kg_tier_full',
      label: 'KG: full-node threshold',
      description: 'Above this score the whole node is shown (up to 7 passages).',
      tooltip:
        'Above this → show the whole node (capped at 7 passages). Must be higher than the three-chunks threshold.',
    },
  ];

  /** Current values (loaded from the backend on mount). */
  let values = $state<RetrievalTuning>({ ...DEFAULTS });
  /** Last successfully-saved snapshot — used to detect "dirty" state. */
  let pristine = $state<RetrievalTuning>({ ...DEFAULTS });
  /** Which set the active embedding profile uses (from the backend). */
  let profile = $state<TierProfile>('default');
  let activeEmbedding = $state('');
  let loading = $state(true);
  let saving = $state(false);

  const profileLabel = $derived(
    profile === 'arctic' ? 'the arctic model set' : 'the default set (qwen3 and OpenAI embeddings)',
  );

  /**
   * Validate against the range + per-set ordering invariant. Returns `null`
   * on success or the first violation (fail-fast), matching the Rust
   * validator: every field in range, then each set in order.
   */
  function validate(t: RetrievalTuning): string | null {
    for (const p of ['default', 'arctic'] as TierProfile[]) {
      for (const base of BASE_KEYS) {
        const name = keyFor(base, p);
        const val = t[name];
        if (!Number.isFinite(val)) return `${name} is not a finite number`;
        if (val < 0 || val > 1) return `${name} must be in [0, 1] (got ${val})`;
      }
    }
    for (const p of ['default', 'arctic'] as TierProfile[]) {
      for (let i = 0; i < BASE_KEYS.length - 1; i++) {
        const lo = keyFor(BASE_KEYS[i], p);
        const hi = keyFor(BASE_KEYS[i + 1], p);
        if (!(t[lo] < t[hi])) return `${lo} must be strictly less than ${hi}`;
      }
    }
    return null;
  }

  /** Live-derived validation error — drives the inline error banner. */
  const validationError = $derived(validate(values));

  /** Live-derived dirty flag — drives the Save button's disabled state. */
  const isDirty = $derived(
    (Object.keys(DEFAULTS) as TuningKey[]).some((k) => values[k] !== pristine[k]),
  );

  function applyView(view: RetrievalTuningView) {
    values = { ...view.tuning };
    pristine = { ...view.tuning };
    profile = view.profile;
    activeEmbedding = view.active_embedding;
  }

  async function load() {
    loading = true;
    try {
      applyView(await invoke<RetrievalTuningView>('retrieval_tuning_get'));
    } catch (e) {
      toast.error(`Failed to load retrieval tuning: ${e}`);
    } finally {
      loading = false;
    }
  }

  async function save() {
    const err = validate(values);
    if (err) {
      toast.error(`Cannot save: ${err}`);
      return;
    }
    saving = true;
    try {
      await invoke('retrieval_tuning_set', { tuning: values });
      pristine = { ...values };
      toast.success('Retrieval tuning saved for all projects');
    } catch (e) {
      // Backend rejection is authoritative — surface verbatim so the
      // user sees the same wording in toast + inline banner.
      toast.error(String(e));
    } finally {
      saving = false;
    }
  }

  async function resetAll() {
    if (!confirm(
      `Reset the four thresholds of ${profileLabel} to their calibrated defaults?\n\n` +
        'This is saved for all projects; new Claude sessions use the defaults. ' +
        'The other set is not changed.',
    )) {
      return;
    }
    saving = true;
    try {
      applyView(await invoke<RetrievalTuningView>('retrieval_tuning_reset'));
      toast.success('Reset to defaults');
    } catch (e) {
      toast.error(String(e));
    } finally {
      saving = false;
    }
  }

  /** Reset a single knob without round-tripping the backend. */
  function resetOne(key: TuningKey) {
    values = { ...values, [key]: DEFAULTS[key] };
  }

  function onSliderInput(key: TuningKey, raw: string) {
    const num = Number(raw);
    if (!Number.isFinite(num)) return;
    values = { ...values, [key]: num };
  }

  function onNumberInput(key: TuningKey, raw: string) {
    // Allow empty intermediate value while typing (don't clobber to 0)
    // — but on blur the browser's `number` input will commit a real
    // value. We only update state once parsing succeeds.
    const num = Number(raw);
    if (!Number.isFinite(num)) return;
    values = { ...values, [key]: num };
  }

  onMount(() => {
    void load();
  });
</script>

<section class="rt-panel" aria-labelledby="rt-title">
  <header class="rt-header">
    <h2 id="rt-title" class="rt-title">Retrieval tuning</h2>
    <p class="rt-hint">
      How much of each knowledge-graph result a search shows, by how well it
      matches. One setting for <strong>all projects</strong> on this computer:
      a save reaches every project, and new Claude sessions use it.
    </p>
    {#if !loading}
      <p class="rt-hint rt-profile" data-profile={profile}>
        Editing <strong>{profileLabel}</strong>, the one your embedding profile
        <code>{activeEmbedding}</code> uses. Each embedding model scores matches
        on its own scale, so each has its own set; change the profile in
        “Embedding profile (global)” to edit the other.
      </p>
    {/if}
    <p class="rt-hint">
      Reference:
      <code>knowledge/concepts/score-driven-retrieval-tiers.md</code>
      (calibrated 2026-04-10).
    </p>
  </header>

  {#if loading}
    <p class="rt-empty">Loading…</p>
  {:else}
    <ul class="rt-list">
      {#each KNOBS as knob}
        {@const key = keyFor(knob.base, profile)}
        {@const value = values[key]}
        {@const isDefault = value === DEFAULTS[key]}
        <li class="rt-row" title={knob.tooltip}>
          <div class="rt-row-label">
            <strong>{knob.label}</strong>
            <span class="rt-row-desc">{knob.description}</span>
            <span class="rt-row-env">
              env: <code>{envFor(key)}</code> · default
              <code>{DEFAULTS[key].toFixed(2)}</code>
            </span>
          </div>
          <div class="rt-row-controls">
            <input
              class="rt-slider"
              type="range"
              min="0"
              max="1"
              step="0.01"
              value={value}
              aria-label={knob.label}
              title={knob.tooltip}
              oninput={(e) =>
                onSliderInput(
                  key,
                  (e.target as HTMLInputElement).value,
                )}
            />
            <input
              class="rt-number"
              type="number"
              min="0"
              max="1"
              step="0.01"
              value={value}
              aria-label={`${knob.label} numeric value`}
              title={knob.tooltip}
              oninput={(e) =>
                onNumberInput(
                  key,
                  (e.target as HTMLInputElement).value,
                )}
            />
            <button
              class="rt-reset-one"
              type="button"
              title="Reset this threshold to its calibrated default"
              disabled={isDefault}
              onclick={() => resetOne(key)}
            >
              ↺
            </button>
          </div>
        </li>
      {/each}
    </ul>

    {#if validationError}
      <p class="rt-error" role="alert">
        <strong>Cannot save:</strong>
        {validationError}
      </p>
    {/if}

    <div class="rt-actions">
      <button
        class="rt-btn-secondary"
        type="button"
        title="Reset the four thresholds of this set to the calibrated defaults shipped with the orchestrator"
        disabled={saving || loading}
        onclick={() => void resetAll()}
      >
        Reset all to defaults
      </button>
      <button
        class="rt-btn-primary"
        type="button"
        title={validationError
          ? `Fix validation first: ${validationError}`
          : 'Save these values for all projects'}
        disabled={
          !isDirty || saving || loading || validationError !== null
        }
        onclick={() => void save()}
      >
        {saving ? 'Saving…' : 'Save'}
      </button>
    </div>
  {/if}
</section>

<style>
  .rt-panel {
    background: var(--surface-1, #1c1c1c);
    border: 1px solid var(--border-1, #2a2a2a);
    border-radius: 8px;
    padding: 1.25rem 1.5rem;
    margin: 1rem 0;
  }

  .rt-header {
    margin-bottom: 1rem;
  }

  .rt-title {
    margin: 0 0 0.5rem 0;
    font-size: 1.1rem;
    font-weight: 600;
  }

  .rt-hint {
    margin: 0.25rem 0;
    color: var(--text-2, #aaa);
    font-size: 0.85rem;
    line-height: 1.4;
  }

  .rt-hint code {
    background: var(--surface-2, #232323);
    padding: 0.05em 0.35em;
    border-radius: 3px;
    font-size: 0.9em;
  }

  .rt-list {
    list-style: none;
    margin: 0;
    padding: 0;
  }

  .rt-row {
    display: grid;
    grid-template-columns: 1fr auto;
    gap: 0.5rem 1rem;
    padding: 0.75rem 0;
    border-bottom: 1px solid var(--border-2, #232323);
  }

  .rt-row:last-child {
    border-bottom: none;
  }

  .rt-row-label {
    display: flex;
    flex-direction: column;
    gap: 0.15rem;
    min-width: 0;
  }

  .rt-row-label strong {
    font-size: 0.95rem;
  }

  .rt-row-desc {
    color: var(--text-2, #aaa);
    font-size: 0.82rem;
    line-height: 1.35;
  }

  .rt-row-env {
    color: var(--text-3, #888);
    font-size: 0.78rem;
  }

  .rt-row-env code {
    background: var(--surface-2, #232323);
    padding: 0 0.3em;
    border-radius: 3px;
  }

  .rt-row-controls {
    display: flex;
    align-items: center;
    gap: 0.5rem;
  }

  .rt-slider {
    width: 180px;
  }

  .rt-number {
    width: 5.5em;
    padding: 0.25rem 0.4rem;
    background: var(--surface-2, #232323);
    color: var(--text-1, #e0e0e0);
    border: 1px solid var(--border-1, #2a2a2a);
    border-radius: 4px;
    font-family: var(--font-mono, ui-monospace, monospace);
    font-size: 0.85rem;
  }

  .rt-reset-one {
    background: transparent;
    color: var(--text-2, #aaa);
    border: 1px solid var(--border-1, #2a2a2a);
    border-radius: 4px;
    padding: 0.2rem 0.45rem;
    font-size: 0.95rem;
    cursor: pointer;
    line-height: 1;
  }

  .rt-reset-one:hover:not(:disabled) {
    background: var(--surface-2, #232323);
  }

  .rt-reset-one:disabled {
    opacity: 0.35;
    cursor: default;
  }

  .rt-error {
    margin: 0.75rem 0 0 0;
    padding: 0.5rem 0.75rem;
    background: rgba(220, 80, 80, 0.12);
    border: 1px solid rgba(220, 80, 80, 0.45);
    border-radius: 4px;
    color: #f3a0a0;
    font-size: 0.85rem;
  }

  .rt-actions {
    display: flex;
    justify-content: flex-end;
    gap: 0.5rem;
    margin-top: 1rem;
  }

  .rt-btn-primary,
  .rt-btn-secondary {
    padding: 0.4rem 0.9rem;
    border-radius: 4px;
    font-size: 0.88rem;
    cursor: pointer;
    border: 1px solid var(--border-1, #2a2a2a);
  }

  .rt-btn-primary {
    background: var(--color-teal);
    color: #fff;
    border-color: var(--color-teal);
  }

  .rt-btn-primary:hover:not(:disabled) {
    filter: brightness(1.08);
  }

  .rt-btn-primary:disabled {
    background: var(--surface-2, #232323);
    color: var(--text-3, #666);
    border-color: var(--border-1, #2a2a2a);
    cursor: default;
  }

  .rt-btn-secondary {
    background: var(--surface-2, #232323);
    color: var(--text-1, #e0e0e0);
  }

  .rt-btn-secondary:hover:not(:disabled) {
    background: var(--surface-3, #2d2d2d);
  }

  .rt-btn-secondary:disabled {
    opacity: 0.5;
    cursor: default;
  }

  .rt-empty {
    color: var(--text-2, #aaa);
    font-style: italic;
    margin: 0.5rem 0;
  }
</style>
