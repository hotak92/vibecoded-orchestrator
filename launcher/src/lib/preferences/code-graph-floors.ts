// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The two machine-wide floors of code-graph search (Preferences → Retrieval
// tuning). Same limits as the backend's `set_codegraph_floors`.

/** Wire shape of `get_codegraph_floors`. */
export interface CodeGraphFloors {
  retrieval: number;
  post_rerank: number;
}

/** What is wrong with the typed values, or null when they can be saved. An
 *  emptied number field arrives as null. */
export function floorsProblem(floors: { retrieval: number | null; post_rerank: number | null }): string | null {
  const ok = (v: number | null) => typeof v === 'number' && Number.isFinite(v) && v >= 0 && v <= 1;
  return ok(floors.retrieval) && ok(floors.post_rerank) ? null : 'Both floors must be numbers between 0 and 1.';
}
