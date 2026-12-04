// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The one home for "a section was chosen on the page, mirror it in the URL"
// (SectionLayout's menu, the Services Overview rows, the glossary). It is a
// real navigation (`goto` with replaceState: no history entry, no scroll, the
// focus kept) so the router's `page.url` always names the section on screen;
// the rules are in `section-nav.ts` (`sectionNavTarget`, `shouldResetScroll`).

import { goto } from '$app/navigation';
import { page } from '$app/state';
import { SECTION_SWITCH_STATE_KEY, sectionNavTarget } from './section-nav';

export function mirrorSectionInUrl(id: string): void {
  let target: string | null;
  try {
    target = sectionNavTarget(page.url, id);
  } catch {
    return; // no router yet: the in-memory selection still works
  }
  if (target === null) return;
  goto(target, {
    replaceState: true,
    noScroll: true,
    keepFocus: true,
    state: { ...page.state, [SECTION_SWITCH_STATE_KEY]: true },
  }).catch(() => {
    // Before the router is ready goto rejects; the in-memory selection
    // still works, only the URL is not updated.
  });
}
