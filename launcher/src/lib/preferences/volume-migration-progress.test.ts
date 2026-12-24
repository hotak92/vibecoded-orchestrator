// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';
import {
  foldMigration,
  stepKeyOf,
  type MigratePhaseEvent,
} from './volume-migration-progress';

const copy = (index: number, bytes?: [number, number]): MigratePhaseEvent => ({
  phase: {
    copying_volume: {
      volume_role: 'weaviate',
      index,
      total: 3,
      ...(bytes ? { bytes_done: bytes[0], bytes_total: bytes[1] } : {}),
    },
  },
  message: `Copying weaviate (${index}/3)`,
  detail: 'Writing to /mnt/big/weaviate',
});

describe('foldMigration', () => {
  it('a phase without bytes shows the step and no bar', () => {
    const view = foldMigration(null, { phase: 'stopping_containers', message: 'Stopping containers' }, 1000);
    expect(view).toEqual({
      line1: 'Stopping containers',
      line2: null,
      done: null,
      total: null,
      startedAtMs: 1000,
      stepKey: 'stopping_containers',
    });
  });

  it('a copy with a measured source draws a bar from the real bytes', () => {
    const view = foldMigration(null, copy(1, [8_000, 20_000]), 1000);
    expect(view).toMatchObject({
      line1: 'Copying weaviate (1/3)',
      line2: 'Writing to /mnt/big/weaviate',
      done: 8_000,
      total: 20_000,
    });
  });

  it('a copy whose source could not be measured draws no bar', () => {
    expect(foldMigration(null, copy(1), 1000)).toMatchObject({ done: null, total: null });
    expect(foldMigration(null, copy(1, [5, 0]), 1000)).toMatchObject({ done: null, total: null });
  });

  it('never shows more than the total (the destination can measure larger than the source)', () => {
    expect(foldMigration(null, copy(1, [25_000, 20_000]), 1000)).toMatchObject({
      done: 20_000,
      total: 20_000,
    });
  });

  it('progress inside one volume keeps its clock; the next volume restarts it', () => {
    let view = foldMigration(null, copy(1, [0, 20_000]), 1000);
    view = foldMigration(view, copy(1, [9_000, 20_000]), 3000);
    expect(view.startedAtMs).toBe(1000);
    view = foldMigration(view, copy(2, [0, 5_000]), 9000);
    expect(view.startedAtMs).toBe(9000);
    view = foldMigration(view, { phase: 'writing_override', message: 'Writing compose override' }, 12_000);
    expect(view).toMatchObject({ startedAtMs: 12_000, done: null, total: null, line2: null });
  });

  it('stepKeyOf names every phase shape', () => {
    expect(stepKeyOf('done')).toBe('done');
    expect(stepKeyOf({ copying_volume: { volume_role: 'x', index: 2, total: 3 } })).toBe('copy:2');
    expect(stepKeyOf({ rolling_back: { reason: 'cp failed' } })).toBe('rolling_back');
  });
});

describe('wiring', () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const page = readFileSync(resolve(here, '../../routes/preferences/+page.svelte'), 'utf-8');
  const rust = readFileSync(
    resolve(here, '../../../src-tauri/src/commands/storage_ux.rs'),
    'utf-8',
  );

  it('the page folds each migrate-progress event and renders the fold with ProgressLines', () => {
    expect(page).toContain('migrationView = foldMigration(migrationView, ev.payload, Date.now())');
    expect(page).toMatch(
      /<ProgressLines\s+line1=\{migrationView\.line1\}\s+line2=\{migrationView\.line2\}\s+done=\{migrationView\.done\}\s+total=\{migrationView\.total\}\s+startedAtMs=\{migrationView\.startedAtMs\}/,
    );
  });

  it('the Rust event carries the fields the fold reads, under the names it reads', () => {
    for (const field of ['bytes_done: Option<u64>', 'bytes_total: Option<u64>', 'pub detail: Option<String>']) {
      expect(rust).toContain(field);
    }
    expect(rust).toContain('const MIGRATE_EVENT: &str = "volumes://migrate-progress";');
    expect(page).toContain("'volumes://migrate-progress'");
  });
});
