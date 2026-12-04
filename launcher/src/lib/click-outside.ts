// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The one rule every top-bar popover uses to close on a click elsewhere
// (project selector, notifications bell, update badge, deferral badge, user
// menu): the click is "outside" when the popover's wrapper is not on the
// event's composed path.
//
// The path is captured at dispatch time, so a click on something that a
// render swaps out before the window listener runs (ProjectSelector's rename
// pencil, BUG-5 / wave-2 review F6) still counts as inside, while a genuine
// outside click whose target detaches for unrelated reasons still closes.

export function isOutsideClick(e: Pick<Event, 'composedPath'>, wrapper: Element | null | undefined): boolean {
  if (!wrapper) return false;
  return !e.composedPath().includes(wrapper);
}
