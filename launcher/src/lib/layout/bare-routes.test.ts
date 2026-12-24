// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { isBareRoute } from './bare-routes';

describe('isBareRoute', () => {
  it('is true for the activity panel route', () => {
    expect(isBareRoute('/activity')).toBe(true);
    expect(isBareRoute('/activity/')).toBe(true);
    expect(isBareRoute('/activity/anything')).toBe(true);
  });

  it('is false for every page of the main window', () => {
    for (const path of ['/', '/modules', '/preferences', '/auth', '/activityx', '/p/activity']) {
      expect(isBareRoute(path), path).toBe(false);
    }
    expect(isBareRoute('')).toBe(false);
    expect(isBareRoute(null)).toBe(false);
    expect(isBareRoute(undefined)).toBe(false);
  });
});

// The launcher's vitest run does not render the root layout, so its use of
// `isBareRoute` is pinned on the source: the shell's startup work and the
// auth redirect must both be skipped for a bare route.
describe('root layout', () => {
  const here = fileURLToPath(new URL('.', import.meta.url));
  const layout = readFileSync(`${here}/../../routes/+layout.svelte`, 'utf-8');

  it('renders a bare route without the shell', () => {
    expect(layout).toContain('{#if bare}');
    expect(layout.indexOf('{#if bare}')).toBeLessThan(layout.indexOf('<div class="app-shell">'));
  });

  it('skips the auth redirect and the startup work for a bare route', () => {
    expect(layout).toMatch(/\$effect\(\(\) => \{\s*if \(bare\) return;[^}]*\$authLoading/);
    const mount = layout.slice(layout.indexOf('onMount(() => {'));
    const bareExit = mount.indexOf('if (bare) {');
    expect(bareExit).toBeGreaterThan(-1);
    // Nothing of the shell starts before the bare exit.
    expect(bareExit).toBeLessThan(mount.indexOf('startStatusPolling()'));
    expect(mount.slice(bareExit, bareExit + 80)).toMatch(/hideSplash\(\);\s*return;/);
  });
});
