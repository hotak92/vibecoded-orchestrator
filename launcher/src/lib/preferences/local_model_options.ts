// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

// v0.2.111: the Preferences local-model pickers (KG Summaries, Code Graph
// Embeddings) list what the local model server serves, under the names IT
// uses (`qwen3.5-9b`), while app_state holds VCO's model ids (`qwen3.5:9b` —
// `kg_summary_local_model`, `code_embed_local_model`; the Python readers map
// an id to the served name through the same table). Both sides meet through
// VCO's model table (`vco_lib/local_model_server/model_registry.toml`, served
// to the page by `get_local_models_keep_loaded` as `registry`): an option's
// VALUE is the id, so an existing choice shows as selected and a new one is
// saved the way the readers expect.

import type { LocalModelRow } from '$lib/api/local_models_lifetime';

/** The two columns of a model-table row the mapping needs. */
export type ModelNameRow = Pick<LocalModelRow, 'id' | 'served_as'>;

/** One `<option>` of a local-model picker. */
export interface LocalModelOption {
  /** What is saved: VCO's model id, or the server's name when the table does not know it. */
  value: string;
  label: string;
}

/** VCO's id for `name` — a served name, or already an id; `name` itself when
 *  the table names neither (a model VCO does not ship). */
export function modelIdFor(name: string, registry: readonly ModelNameRow[]): string {
  const row = registry.find((r) => r.served_as === name) ?? registry.find((r) => r.id === name);
  return row ? row.id : name;
}

/** The picker's options for the server's listing `served`, valued by VCO id,
 *  sorted by label, one per model. A non-empty `chosen` (the stored value)
 *  is always an option — named as not on the server when the listing lacks
 *  it — so the select shows the user's existing choice instead of falling
 *  back to the first entry. */
export function localModelOptions(
  served: readonly string[],
  registry: readonly ModelNameRow[],
  chosen = '',
): LocalModelOption[] {
  const byValue = new Map<string, LocalModelOption>();
  for (const name of served) {
    const id = modelIdFor(name, registry);
    if (!byValue.has(id)) byValue.set(id, { value: id, label: id });
  }
  const options = [...byValue.values()].sort((a, b) => a.label.localeCompare(b.label));
  const want = chosen ? modelIdFor(chosen, registry) : '';
  if (want && !byValue.has(want)) {
    options.push({ value: want, label: `${want} (not on the local model server)` });
  }
  return options;
}

/** The select's value for the stored `chosen`: VCO's id (a value stored
 *  under the server's name before this mapping still selects its option). */
export function selectedModelValue(chosen: string, registry: readonly ModelNameRow[]): string {
  return chosen ? modelIdFor(chosen, registry) : '';
}
