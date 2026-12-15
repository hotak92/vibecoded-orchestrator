// SPDX-License-Identifier: AGPL-3.0-or-later
//
// v0.2.106 (owner ruling 2026-11-11) — "the hub manages unloading": the GUI
// half of how long the local model server keeps a model loaded. v0.2.111
// (llama.cpp; owner 2026-12-11: "it is the keep-alive") adds the Keep loaded
// list and the "Never" idle time.
//
//   * Preferences → Local model unloading: the ONE machine-wide idle time
//     (`get_ollama_idle_unload` / `set_ollama_idle_unload`, stored in
//     launcher.db `app_state[local_models.idle_unload]`, read by the hub on every
//     check), and Keep loaded — the models the hub never unloads for being
//     idle and loads once the server is up (`get_local_models_keep_loaded` /
//     `set_local_models_keep_loaded`, `app_state[local_models.keep_loaded]`,
//     VCO model ids). Validation lives in Rust
//     (`vct_launcher_core::services::local_models_lifetime` and
//     `…::local_models_keep_loaded`, the parser and the table the hub
//     resolves with) — this module only offers presets and shows the
//     backend's answer.
//   * Services → Local models: the hub's list of loaded models and its
//     "Unload now" route (`ollama_models_status` / `ollama_unload_model`).
//
// Every decision the two components make is here, so vitest can drive it
// with an injected `invoke`.

export interface InvokeDeps {
  invoke: <T>(cmd: string, args?: Record<string, unknown>) => Promise<T>;
}

/** The stored idle time that means the hub never unloads a model for being idle. */
export const NEVER_PRESET = 'never';

/** Mirrors `commands::local_models_lifetime_prefs::OllamaIdleState`. */
export interface OllamaIdleState {
  stored: string | null;
  /** The idle time the hub uses; `'never'` = it unloads nothing for being idle. */
  effective: string;
  /** `null` when `effective` is `'never'`. */
  effective_secs: number | null;
  stored_invalid: boolean;
  default_idle: string;
  max_idle: string;
}

/** One row of VCO's model table. Mirrors
 *  `vct_launcher_core::services::local_models_keep_loaded::RegistryModel`. */
export interface LocalModelRow {
  /** VCO's model id — what the Keep loaded list stores. */
  id: string;
  /** The name the local model server lists and loads the model under. */
  served_as: string;
  role: string;
  /** False on a model the llama.cpp build VCO runs cannot load. */
  loads_on_pinned_build: boolean;
  size_bytes: number;
}

/** Mirrors `commands::local_models_lifetime_prefs::KeepLoadedState`. */
export interface KeepLoadedState {
  /** The models on the list, as VCO names them, sorted. */
  models: string[];
  /** Every model VCO's local model server serves — the options. */
  registry: LocalModelRow[];
  /** Stored ids the model table does not list: the hub ignores them. */
  unknown: string[];
  stored_invalid: boolean;
}

export interface IdlePreset {
  value: string;
  label: string;
}

/** The value the Dropdown uses for "type your own duration". */
export const CUSTOM_PRESET = 'custom';

/** The choices the Preferences field offers. Values are what the backend
 *  stores (it normalises, so `presetFor` compares against these). `30m` is
 *  the longest duration the hub accepts; `never` is the idle time that
 *  unloads nothing. */
export const IDLE_PRESETS: IdlePreset[] = [
  { value: '0', label: 'Unload as soon as idle — slow: reloads on almost every lookup (~2 s each)' },
  { value: '2m', label: '2 minutes' },
  { value: '5m', label: '5 minutes' },
  { value: '10m', label: '10 minutes (default)' },
  { value: '30m', label: '30 minutes (longest duration)' },
  { value: NEVER_PRESET, label: 'Never — models stay loaded until you unload them' },
  { value: CUSTOM_PRESET, label: 'Other duration…' },
];

export function loadOllamaIdle(deps: InvokeDeps): Promise<OllamaIdleState> {
  return deps.invoke<OllamaIdleState>('get_ollama_idle_unload');
}

/** Store `value` (a preset value or a typed duration). `null` or an empty
 *  string restores the default. Rejects with the backend's reason when the
 *  value is not an idle time the hub accepts. */
export function saveOllamaIdle(deps: InvokeDeps, value: string | null): Promise<OllamaIdleState> {
  const trimmed = value?.trim() ?? '';
  return deps.invoke<OllamaIdleState>('set_ollama_idle_unload', {
    value: trimmed === '' ? null : trimmed,
  });
}

/** Which preset the dropdown shows for a state: the stored value's preset,
 *  `custom` for any other stored value, the default's preset when unset. */
export function presetFor(state: OllamaIdleState): string {
  const current = state.stored === null || state.stored_invalid ? state.default_idle : state.effective;
  return IDLE_PRESETS.some((p) => p.value === current && p.value !== CUSTOM_PRESET)
    ? current
    : CUSTOM_PRESET;
}

/** A duration as people say it: "0" → "as soon as idle", "1m30s" → "1 min 30 s". */
export function humanDuration(d: string): string {
  if (d === '0') return 'as soon as idle';
  const parts: string[] = [];
  for (const m of d.matchAll(/(\d+)([hms])/g)) {
    const unit = m[2] === 'h' ? 'h' : m[2] === 'm' ? 'min' : 's';
    parts.push(`${m[1]} ${unit}`);
  }
  return parts.length ? parts.join(' ') : d;
}

/** The sentence under the field: what is in force and why. */
export function idleSummary(state: OllamaIdleState): string {
  const inForce =
    state.effective === NEVER_PRESET
      ? 'The hub never unloads a model for being idle: each stays loaded until you unload it (Services → Local models) or the server restarts.'
      : state.effective === '0'
        ? 'The hub unloads a model as soon as no VCO request is using it.'
        : `The hub unloads a model after ${humanDuration(state.effective)} without a VCO request.`;
  const origin =
    state.stored === null
      ? ' (default)'
      : state.stored_invalid
        ? ` The stored value "${state.stored}" is not an idle time the hub accepts, so the default applies.`
        : '';
  return inForce + origin;
}

// ── Preferences → Keep loaded ──────────────────────────────────────────

export function loadKeepLoaded(deps: InvokeDeps): Promise<KeepLoadedState> {
  return deps.invoke<KeepLoadedState>('get_local_models_keep_loaded');
}

/** Store `models` (VCO model ids). An empty list keeps nothing loaded for
 *  good. Rejects with the backend's reason for an id it cannot honour. */
export function saveKeepLoaded(deps: InvokeDeps, models: string[]): Promise<KeepLoadedState> {
  return deps.invoke<KeepLoadedState>('set_local_models_keep_loaded', { models });
}

/** The list after ticking `id`: added when it is absent, removed when it is present. */
export function toggleKeepLoaded(state: Pick<KeepLoadedState, 'models'>, id: string): string[] {
  return state.models.includes(id) ? state.models.filter((m) => m !== id) : [...state.models, id];
}

/** The label of one option of the Keep loaded control. */
export function keepOptionLabel(row: LocalModelRow): string {
  const role = row.role === 'embed' ? 'embedding model' : row.role === 'chat' ? 'summary model' : row.role;
  const size = row.size_bytes > 0 ? ` · ${(row.size_bytes / 1024 ** 3).toFixed(1)} GB` : '';
  const blocked = row.loads_on_pinned_build ? '' : ' — the llama.cpp build VCO runs cannot load it';
  return `${row.id} · ${role}${size}${blocked}`;
}

/** The sentence under the Keep loaded control. */
export function keepLoadedSummary(state: KeepLoadedState): string {
  let line =
    state.models.length === 0
      ? 'No model is kept loaded for good: every model unloads when it has been idle for the time above.'
      : `Kept loaded until you unload them: ${state.models.join(', ')}.`;
  if (state.stored_invalid) {
    line += ' The stored list could not be read, so no model is kept loaded.';
  }
  if (state.unknown.length > 0) {
    line += ` Not offered by VCO any more and ignored: ${state.unknown.join(', ')}.`;
  }
  return line;
}

// ── Services → Local models ─────────────────────────────────────────────

export type Holder = 'hub' | 'busy' | 'keep_loaded';

/** Mirrors `vct_hub::local_models_lifetime::ModelView`. Since v0.2.111 the hub
 *  reads llama.cpp's server: it reports a model's `status`, not its memory,
 *  and no request carries its own keep-alive any more. */
export interface OllamaModelView {
  name: string;
  status: string;
  holder: Holder;
  last_use: string | null;
  unload_at: string | null;
  unload_requested: boolean;
}

export interface OllamaUnloadEvent {
  model: string;
  at: string | null;
  reason: 'idle' | 'manual' | string;
  ok: boolean;
  error: string | null;
}

/** A model on the Keep loaded list the server could not load. Mirrors
 *  `vct_hub::local_models_lifetime::LoadEvent`. */
export interface KeepLoadFailure {
  model: string;
  at: string | null;
  error: string;
}

/** Mirrors `vct_hub::local_models_lifetime::ModelsStatus`. */
export interface OllamaModelsStatus {
  reachable: boolean;
  error: string | null;
  /** `null` = never. */
  idle_secs: number | null;
  idle: string;
  idle_stored_invalid: boolean;
  /** The Keep loaded list, as the local model server names its models. */
  keep_loaded: string[];
  poll_secs: number;
  models: OllamaModelView[];
  recent_unloads: OllamaUnloadEvent[];
  /** Newest first. */
  recent_load_failures: KeepLoadFailure[];
}

export function loadOllamaModels(deps: InvokeDeps): Promise<OllamaModelsStatus> {
  return deps.invoke<OllamaModelsStatus>('ollama_models_status');
}

export function unloadOllamaModel(deps: InvokeDeps, model: string): Promise<unknown> {
  return deps.invoke('ollama_unload_model', { model });
}

/** The model's state as llama.cpp's server reports it (it reports no
 *  per-model memory size). */
export function memoryLine(m: OllamaModelView): string {
  return m.status === 'loading' ? 'Loading (size not reported)' : 'Loaded (size not reported)';
}

function clock(iso: string | null, now: Date): string {
  if (!iso) return '—';
  const t = new Date(iso);
  if (Number.isNaN(t.getTime())) return iso;
  const mins = Math.round((t.getTime() - now.getTime()) / 60000);
  const hhmm = t.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  if (mins <= 0) return `${hhmm} (due now)`;
  return `${hhmm} (in ${mins} min)`;
}

/** What the card says about when a model goes, and who decides. */
export function holderLine(m: OllamaModelView, now: Date = new Date()): string {
  if (m.holder === 'busy') return 'In use — a request is running; the hub will not unload it now.';
  if (m.holder === 'keep_loaded') {
    return 'Kept loaded — it is on the Preferences → Keep loaded list; the hub does not unload it for being idle.';
  }
  if (m.unload_requested) return 'Unloading…';
  return `The hub unloads it at ${clock(m.unload_at, now)} unless a VCO request uses it first.`;
}

/** The Keep loaded models that are not in memory right now: the server
 *  could not load them, or made room for another model (the server itself
 *  unloads its least recently used model when a new one needs the slot). */
export function notResidentKept(status: Pick<OllamaModelsStatus, 'keep_loaded' | 'models'>): string[] {
  const resident = new Set(status.models.map((m) => m.name));
  return status.keep_loaded.filter((name) => !resident.has(name));
}

/** What the card says when the hub's list cannot be read. The hub is the
 *  only one that unloads models for being idle (the server's own timer is
 *  off), so a hub that is not answering means nothing is unloaded — said
 *  where the user looks for unloading, not only in the docs (review round 3,
 *  B1-L2). A hub that answered with an error (`hub returned <status>`, the
 *  launcher's `hub_get`) is running and still unloads: only the list failed. */
export function hubDownLine(error: string): string {
  if (error.startsWith('hub returned')) {
    return `The hub answered with an error, so the list is unavailable: ${error}`;
  }
  return (
    'Idle unloading is paused: the background hub is not answering, and while it is down no model ' +
    'is unloaded for being idle (the server keeps every model it loads). It comes back with the next ' +
    `Claude Code session or prompt, or when the launcher starts it. (${error})`
  );
}
