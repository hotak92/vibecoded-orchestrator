// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Which sidebar entries a user sees, given the "Advanced settings" switch.
//
// Pure helper (no Svelte, no Tauri) so the rule is unit-tested on its own and
// the Sidebar only binds it to the store. An entry is BASIC unless it carries
// `advanced: true`; a basic user never has to know the technical pages exist
// (Knowledge Graph, Code Graph, Hub, Services, MCP, audit ...). The pages stay
// reachable by URL and from the places that link to them — this only decides
// what the left navigation lists.

export interface AdvancedFlagged {
  /** True when only users who switched on "Advanced settings" should see it. */
  advanced?: boolean;
}

export interface NavGroupLike<TItem extends AdvancedFlagged> {
  label: string;
  items: TItem[];
}

/** Keeps the basic entries (all of them when `showAdvanced`), and drops any
 *  group left with no entry so the sidebar never renders an empty heading. */
export function filterNavGroups<TItem extends AdvancedFlagged, TGroup extends NavGroupLike<TItem>>(
  groups: TGroup[],
  showAdvanced: boolean,
): TGroup[] {
  if (showAdvanced) return groups;
  return groups
    .map((group) => ({ ...group, items: group.items.filter((item) => item.advanced !== true) }))
    .filter((group) => group.items.length > 0);
}
