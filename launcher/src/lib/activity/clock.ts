// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

// One shared "now" for every elapsed-time label on screen. The labels show
// whole minutes, so a tick every 15 s keeps them right without each
// `ProgressLines` running its own timer; the interval runs only while
// something is subscribed.

import { readable } from 'svelte/store';

export const CLOCK_TICK_MS = 15_000;

export const now = readable<number>(Date.now(), (set) => {
  set(Date.now());
  const timer = setInterval(() => set(Date.now()), CLOCK_TICK_MS);
  return () => clearInterval(timer);
});
