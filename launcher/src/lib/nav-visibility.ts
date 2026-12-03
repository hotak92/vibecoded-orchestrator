// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Which navigation entries a user sees, given the "Advanced settings" switch.
//
// Pure helper (no Svelte, no Tauri) so the rule is unit-tested on its own and
// the nav tabs (`NavTabs.svelte`) only bind it to the store. An entry is BASIC unless it carries
// `advanced: true`; a basic user never has to know the technical pages exist
// (Knowledge Graph, Code Graph, Hub, Services, MCP, audit ...). The pages stay
// reachable by URL and from the places that link to them — this only decides
// what the top navigation lists.

export interface AdvancedFlagged {
  /** True when only users who switched on "Advanced settings" should see it. */
  advanced?: boolean;
}

export interface NavGroupLike<TItem extends AdvancedFlagged> {
  label: string;
  items: TItem[];
}

/** Keeps the basic entries (all of them when `showAdvanced`), and drops any
 *  group left with no entry so the nav never renders an empty group. */
export function filterNavGroups<TItem extends AdvancedFlagged, TGroup extends NavGroupLike<TItem>>(
  groups: TGroup[],
  showAdvanced: boolean,
): TGroup[] {
  if (showAdvanced) return groups;
  return groups
    .map((group) => ({ ...group, items: group.items.filter((item) => item.advanced !== true) }))
    .filter((group) => group.items.length > 0);
}

/** The tab bar's two rows: the everyday pages, always on the first one, and the
 *  technical ones grouped on a second row of their own. Order is preserved and
 *  empty groups are dropped. Apply after `filterNavGroups`, so with Advanced
 *  settings off the second row is simply empty. */
export function splitNavRows<TGroup extends NavGroupLike<AdvancedFlagged>>(
  groups: TGroup[],
): { basic: TGroup['items'][number][]; advanced: TGroup[] } {
  const basic: TGroup['items'][number][] = groups.flatMap((group) =>
    group.items.filter((item) => item.advanced !== true),
  );
  const advanced = groups
    .map((group) => ({ ...group, items: group.items.filter((item) => item.advanced === true) }))
    .filter((group) => group.items.length > 0);
  return { basic, advanced };
}
