// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

// Routes that render WITHOUT the app shell (menu bar, tabs, status bar,
// global modals) and without its startup work (auth redirect, onboarding,
// status polling): they are shown in their own small window, not in the
// main one. Today that is the tray's activity panel.
//
// The root layout asks `isBareRoute` before it mounts or starts anything.

export const BARE_ROUTES: readonly string[] = ['/activity'];

export function isBareRoute(pathname: string | null | undefined): boolean {
  if (!pathname) return false;
  const path = pathname.length > 1 ? pathname.replace(/\/+$/, '') : pathname;
  return BARE_ROUTES.some((route) => path === route || path.startsWith(`${route}/`));
}
