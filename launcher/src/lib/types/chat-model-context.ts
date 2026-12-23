// SPDX-License-Identifier: AGPL-3.0-or-later
//
// v0.2.92 WP-11 — wire types for the chat-model context table.
//
// Mirrors the serde shapes in
// `launcher/src-tauri/vct-launcher-core/src/db/chat_model_context.rs` and
// `launcher/src-tauri/src/commands/chat_model_context.rs`. Field names are
// snake_case because that is what serde emits; renaming them here would only
// move the impedance mismatch, not remove it.
//
// NOT the embedding-model token limits (`weaviate_mcp/chunking.py`
// `MODEL_TOKEN_LIMITS`): that table covers EMBEDDING models, sets the local
// model server's window for the chunker, and matches partially on purpose. This one
// covers CHAT models, is keyed by EXACT full model id, and only decides what
// the model gateway advertises to Claude Code.

/** One persisted row. */
export interface ChatModelContextRow {
  /** FULL vendor model id — never a family prefix. Primary key. */
  model_id: string;
  vendor: string;
  context_window: number;
  max_output: number;
  /** Advertise this id to Claude Code as `<id>[1m]`. */
  window_1m: boolean;
  /** The vendor states this model takes TEXT-ONLY input — it cannot see an
   *  image block; the gateway replaces image blocks with a text note. */
  text_only: boolean;
  /** The official page these numbers were read from. Never empty. */
  source: string;
  /** Optional caveat that travels with the citation. */
  source_note: string;
  /** A human edited this row; the next reseed will leave it alone. */
  user_edited: boolean;
  /** ISO-8601 UTC. */
  updated_at: string;
}

/** The caller-supplied half of a row (the store owns the other two fields). */
export interface ChatModelContextInput {
  model_id: string;
  vendor: string;
  context_window: number;
  max_output: number;
  window_1m: boolean;
  text_only: boolean;
  source: string;
  source_note: string;
}

/** What an export attempt did. `ok: false` means the table and the file the
 *  gateway reads have diverged — the pane says so rather than hiding it. */
export interface ExportReport {
  ok: boolean;
  path: string;
  path_overridden_by_env: boolean;
  models: number;
  generated_at: string | null;
  error: string | null;
}

/** What a reseed did. Five counters so the `user_edited` guard — and the
 *  retire of machine-seeded rows the converged seed no longer ships
 *  (v0.2.101, NB-02) — are visible. Field-for-field mirror of
 *  `db::chat_model_context::ReseedOutcome`, pinned by
 *  `chat-model-context.wiring.test.ts`. */
export interface ReseedOutcome {
  inserted: number;
  updated: number;
  unchanged: number;
  preserved_user_edits: number;
  /** Machine-seeded rows (`user_edited = 0`) the converged seed no longer
   *  ships, deleted by this very reseed — unnamed in the toast, their
   *  disappearance would be unexplained (review SF-1). */
  retired: number;
  /** Per-row record of every row the pass WROTE — `[model_id, action]`
   *  with action "inserted" / "updated" / "retired" (v0.2.101, Q6/G1: the
   *  model-picker provenance log; the backend logs one line per entry,
   *  the GUI does not render it). Empty on a steady-state converge. */
  written: [string, string][];
}

/** Every mutating command returns its own result AND the export outcome. */
export interface ChatModelContextMutation {
  row: ChatModelContextRow | null;
  deleted: boolean;
  reseed: ReseedOutcome | null;
  export: ExportReport;
}

/** Header status for the pane. */
export interface ChatModelContextStatus {
  rows: number;
  user_edited_rows: number;
  export_path: string;
  export_path_overridden_by_env: boolean;
  export_exists: boolean;
  /** `generated_at` read back OUT of the file — what the gateway sees now. */
  export_generated_at: string | null;
  export_models: number | null;
  /** Set when the file exists but the gateway will refuse it. */
  export_problem: string | null;
  seed_path: string | null;
  seed_available: boolean;
  seed_problem: string | null;
}

/** One field that differs between the stored row and the shipped seed row.
 *  Values ride at their native JSON type (number / boolean / string). */
export interface ChatModelContextFieldDiff {
  field: string;
  shipped: string | number | boolean;
  yours: string | number | boolean;
}

/** Per-row edited-vs-shipped verdict (v0.2.102, OD-3), computed in Rust
 *  from the embedded seed. `edited: false` means "matches the shipped row"
 *  (or no seed was readable — the status card names that case). A row the
 *  seed does not list is `edited: true` with the single whole-row entry
 *  `'(row not in shipped defaults)'`. */
export interface ChatModelContextEditedDiff {
  model_id: string;
  edited: boolean;
  diff: ChatModelContextFieldDiff[];
}
