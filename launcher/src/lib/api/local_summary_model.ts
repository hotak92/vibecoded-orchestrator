// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

// v0.2.106 (owner ruling 2026-11-12) — Preferences → KG Summaries → "Local
// summary model": the opt-out for VCO's one local text-generation model.
//
// Every decision the panel makes lives here (vitest-pinned, injected
// `invoke`); `LocalSummaryModel.svelte` is markup over it. The setting is an
// `app_state` bool written through the generic `app_state_set_bool`; the
// READ side (env override → this key → ON), the presence/size probe and the
// guarded removal are one Python home, `vco_lib.local_summary_model`, reached
// through `get_local_summary_model_status` / `remove_local_summary_model`.

/** MUST MATCH vco_lib/local_summary_model.py APP_STATE_KEY. */
export const APP_STATE_KEY_LOCAL_SUMMARY_MODEL = 'kg_summary_local_model_enabled';
/** MUST MATCH vco_lib/local_summary_model.py ENV_SWITCH. */
export const LOCAL_SUMMARY_ENV = 'VCT_LOCAL_SUMMARY_MODEL';

export interface InvokeDeps {
  invoke: <T>(cmd: string, args?: Record<string, unknown>) => Promise<T>;
}

/** Where the listed model actually lives. */
export type LocalSummaryStore = 'file' | 'ollama' | 'foreign';

/** Mirror of `vco_lib.local_summary_model.status` JSON. */
export interface LocalSummaryStatus {
  ok: boolean;
  enabled: boolean;
  /** `env` | `preferences` | `default` */
  source: string;
  invalid_env: string | null;
  env_var: string;
  model: string;
  model_source: string;
  /** "VCO can use it" — for the `file` store read from the model file on
   *  disk. `null` = the local model server did not answer (unknown is not
   *  "absent"). */
  present: boolean | null;
  /** The store named by `store` holds the model: the same as `present` for
   *  `file`; for an old (`ollama`) or `foreign` store, that server lists the
   *  model's tag (VCO cannot use it there, the user may want it deleted). */
  in_store: boolean | null;
  /** Why VCO cannot remove a `file`-store model from this host — `/models`
   *  is a container volume, not a host directory — else `null`. */
  store_unreachable: string | null;
  size_bytes: number | null;
  approx_size_bytes: number | null;
  ollama_url: string;
  store: LocalSummaryStore;
  /** `null` = not checked. */
  vco_owns_ollama: boolean | null;
  owner_detail: string;
}

export function loadLocalSummaryStatus(deps: InvokeDeps): Promise<LocalSummaryStatus> {
  return deps.invoke<LocalSummaryStatus>('get_local_summary_model_status');
}

/** Persist the toggle. The env override (if any) still wins — the panel
 *  says so via `envOverrideNote`. */
export function saveLocalSummaryEnabled(deps: InvokeDeps, enabled: boolean): Promise<void> {
  return deps.invoke<void>('app_state_set_bool', {
    key: APP_STATE_KEY_LOCAL_SUMMARY_MODEL,
    value: enabled,
  });
}

/** "Download now": `true` when the background ensure started. */
export function downloadLocalSummaryModel(deps: InvokeDeps): Promise<boolean> {
  return deps.invoke<boolean>('download_local_summary_model');
}

/** The backend's truthful removal verdict. */
export interface LocalSummaryRemoveResult {
  ok: boolean;
  model?: string;
  removed: boolean;
  store?: LocalSummaryStore | null;
  freed_bytes?: number | null;
  reason?: string | null;
  code?: string;
  error: string | null;
  /** The unlink succeeded but the owned-server reload did not. */
  warning?: string | null;
}

/** What the component renders for a backend result. Only `ok: true`
 *  results reach here: the vco_lib seam turns a refusal into an error. */
export function presentRemovalResult(
  res: Pick<LocalSummaryRemoveResult, 'removed' | 'warning'>,
  model: string,
): { note: string | null; error: string | null } {
  return {
    note: res.removed
      ? `${model} removed from VCO's /models model folder.`
      : `${model} is not downloaded — nothing to remove.`,
    error: res.warning ?? null,
  };
}

/** The whole Remove click: ask, remove, then re-read the status after ANY
 *  outcome — a refusal or a launcher-side error included, since the removal
 *  may still have finished. `null` = nothing was asked of the backend
 *  (not allowed, or the user declined). Never throws. */
export async function removeAndRefresh(
  deps: InvokeDeps & { confirm: (message: string) => boolean; refresh: () => Promise<void> },
  st: LocalSummaryStatus,
): Promise<{ note: string | null; error: string | null } | null> {
  let outcome: { note: string | null; error: string | null };
  try {
    const res = await removeLocalSummaryModel(deps, st);
    if (res === null) return null;
    outcome = presentRemovalResult(res, st.model);
  } catch (e) {
    outcome = { note: null, error: String(e) };
  }
  try {
    await deps.refresh();
  } catch (e) {
    outcome = { ...outcome, error: outcome.error ?? String(e) };
  }
  return outcome;
}

/** Ask, then remove. Returns `null` when the user declined (nothing was
 *  invoked), else the backend's result. */
export async function removeLocalSummaryModel(
  deps: InvokeDeps & { confirm: (message: string) => boolean },
  st: LocalSummaryStatus,
): Promise<LocalSummaryRemoveResult | null> {
  if (!canRemove(st)) return null;
  if (!deps.confirm(removeConfirmText(st))) return null;
  return deps.invoke<LocalSummaryRemoveResult>('remove_local_summary_model');
}

export function formatGb(n: number | null | undefined): string {
  if (!n || n <= 0) return 'size unknown';
  return `${(n / 1024 ** 3).toFixed(1)} GB`;
}

/** The size to show: what the local model server reports for the copy it
 *  holds, else the tier table's nominal size. */
export function sizeLabel(st: LocalSummaryStatus): string {
  const n = st.size_bytes ?? st.approx_size_bytes;
  return n ? `~${formatGb(n)}` : 'size unknown';
}

/** The toggle's help line (owner's wording). */
export function toggleDescription(st: LocalSummaryStatus): string {
  return (
    `Downloads ${st.model} (${sizeLabel(st)}) as a fallback when Claude can't summarise. ` +
    `Turn off to save disk; summaries then use Claude/cloud only.`
  );
}

/** The env override beats the toggle: say so instead of a toggle that lies. */
export function envOverrideNote(st: LocalSummaryStatus): string | null {
  if (st.invalid_env) {
    return `${st.env_var}=${st.invalid_env} is not on/off and is ignored.`;
  }
  if (st.source !== 'env') return null;
  return (
    `${st.env_var}=${st.enabled ? 'on' : 'off'} is set in the environment and wins over ` +
    `this toggle.`
  );
}

/** The one-line state under the toggle. */
export function presenceLine(st: LocalSummaryStatus): string {
  if (st.present === null) return `The local model server did not answer — cannot tell whether ${st.model} is downloaded.`;
  if (st.present) return `${st.model} is downloaded (${sizeLabel(st)}).`;
  return st.enabled
    ? `${st.model} is not downloaded yet — the next install/update downloads it.`
    : `${st.model} is not downloaded.`;
}

/** Removal is offered only for a downloaded file in VCO's /models folder
 *  while the switch is OFF, only when VCO runs the local model server that
 *  reads it, and only when that folder is a host directory VCO can reach
 *  (`store_unreachable` is `null`; the backend refuses the other case too). Servers VCO does not run, and old Ollama stores, remain the
 *  user's to manage with their own tools. */
export function canRemove(st: LocalSummaryStatus): boolean {
  return (
    !st.enabled &&
    st.present === true &&
    st.store === 'file' &&
    st.vco_owns_ollama === true &&
    !st.store_unreachable
  );
}

/** Why removal is not offered while the store still holds the model and the
 *  switch is off — so the user is never left guessing. */
export function removeUnavailableNote(st: LocalSummaryStatus): string | null {
  if (st.enabled || st.in_store !== true) return null;
  if (st.store === 'file') {
    if (st.vco_owns_ollama === false) {
      return (
        `This local model server is not run by VCO (${st.owner_detail}), so VCO does not delete ` +
        `the model files it reads — remove ${st.model} with the tools of whoever runs it.`
      );
    }
    if (st.store_unreachable) {
      return `VCO cannot remove ${st.model} from here: ${st.store_unreachable}.`;
    }
    return null;
  }
  if (st.store === 'ollama') {
    return (
      `${st.model} is in VCO's old Ollama store. This build removes only files from VCO's /models ` +
      `model folder; use \`ollama rm ${st.model}\` for the old store if you want the space back.`
    );
  }
  return (
    `This Ollama is not run by VCO (${st.owner_detail}), so VCO does not delete models from it — ` +
    `use \`ollama rm ${st.model}\` there if you want the space back.`
  );
}

export function removeLabel(st: LocalSummaryStatus): string {
  return `Remove the model file from VCO's /models folder (frees ${sizeLabel(st)})`;
}

export function removeConfirmText(st: LocalSummaryStatus): string {
  return (
    `Delete the /models file for ${st.model} (${sizeLabel(st)}) from VCO's model folder?\n\n` +
    `Only that provisioned model file is unlinked. The local model server then restarts to ` +
    `re-read its folder, so local searches are unavailable for a moment and every loaded model ` +
    `reloads: the embedding models on their next use, your Keep-loaded models right away. ` +
    `KG summaries will use Claude/cloud only. ` +
    `Turning the local summary model back on downloads it again.`
  );
}

/** "Download now" is offered when the switch is ON and the local model
 *  server answered without holding the model. */
export function canDownload(st: LocalSummaryStatus): boolean {
  return st.enabled && st.present === false;
}

/** v0.2.111: one line for a model the ensure provisioned, from its
 *  `provisioned` entry (`<status>: <detail>`, `vco_lib.local_models_ops.
 *  provisioned_summary`; status values are `provision.OUTCOMES`). */
export function provisionedText(model: string, how: string | undefined): string {
  const status = (how ?? '').split(':', 1)[0].trim();
  if (status === 'downloaded') return `${model} downloaded and checked against its pinned sha256.`;
  if (status === 'reused_ollama_blob' || status === 'copied_ollama_blob') {
    return `${model} taken from the Ollama store (the same file, nothing downloaded).`;
  }
  if (status === 'already_present') return `${model} was already on disk; the local model server now reads it.`;
  return `${model} downloaded.`;
}

/** The finished "Download now" run (`dual_flags::MODEL_ENSURE_EVENT`,
 *  host-wide scope), as one line naming THIS model. */
export function downloadOutcomeText(
  outcome: {
    ok: boolean;
    pulled: string[];
    present: string[];
    failed: Record<string, string>;
    provisioned?: Record<string, string>;
    error: string | null;
  },
  model: string,
): { ok: boolean; text: string } {
  const why = outcome.failed?.[model];
  if (why) return { ok: false, text: `Could not download ${model}: ${why}.` };
  if (!outcome.ok) return { ok: false, text: `The model download failed: ${outcome.error ?? 'unknown error'}.` };
  if (outcome.pulled.includes(model)) return { ok: true, text: provisionedText(model, outcome.provisioned?.[model]) };
  if (outcome.present.includes(model)) return { ok: true, text: `${model} is already downloaded.` };
  return { ok: false, text: `${model} was not downloaded — the local summary model may be turned off.` };
}
