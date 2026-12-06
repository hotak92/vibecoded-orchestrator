// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from 'vitest';
import {
  amberBadgeVisible,
  installedVersionLabel,
  updateBadgeVisible,
  updateControlState,
  type UpdateControlInput,
} from './update-control';

const base: UpdateControlInput = {
  installed: true,
  hasStatus: true,
  remoteCheck: 'ok',
  lastCheckFailed: false,
  available: false,
  dismissed: false,
  kind: null,
  remoteCheckFailed: false,
};

describe('updateControlState', () => {
  it('is up to date only when the last check positively said so', () => {
    expect(updateControlState(base)).toBe('up_to_date');
  });

  it('nothing to update without an installed orchestrator', () => {
    expect(updateControlState({ ...base, installed: false })).toBe('none');
    expect(updateControlState({ ...base, installed: false, available: true, kind: 'remote_ahead' })).toBe('none');
  });

  it('hands the slot to the badge for a pending update', () => {
    expect(updateControlState({ ...base, available: true, kind: 'remote_ahead' })).toBe('badge');
  });

  it('hands the slot to the badge for the amber couldn\'t-check state', () => {
    expect(
      updateControlState({ ...base, remoteCheck: 'unknown', lastCheckFailed: true, remoteCheckFailed: true }),
    ).toBe('badge');
  });

  it('a dismissed update is "postponed", never "up to date"', () => {
    expect(updateControlState({ ...base, available: true, dismissed: true, kind: 'remote_ahead' })).toBe('postponed');
  });

  it('offers a check when nothing is known yet', () => {
    expect(updateControlState({ ...base, hasStatus: false, remoteCheck: null, lastCheckFailed: null })).toBe('check');
  });

  it('a non-git install (no remote to check) is not "up to date"', () => {
    expect(updateControlState({ ...base, remoteCheck: 'not_applicable' })).toBe('check');
  });

  it('a failed check without the amber flag still is not "up to date"', () => {
    expect(updateControlState({ ...base, remoteCheck: 'unknown', lastCheckFailed: true })).toBe('check');
    expect(updateControlState({ ...base, lastCheckFailed: null })).toBe('check');
  });
});

describe('badge predicates (shared with UpdateBadge.svelte)', () => {
  it('update badge: available, not dismissed, with a kind', () => {
    expect(updateBadgeVisible({ ...base, available: true, kind: 'install_stale' })).toBe(true);
    expect(updateBadgeVisible({ ...base, available: true, kind: 'install_stale', dismissed: true })).toBe(false);
    expect(updateBadgeVisible({ ...base, available: true, kind: null })).toBe(false);
  });
  it('amber never paints over a real kind', () => {
    expect(amberBadgeVisible({ ...base, remoteCheckFailed: true })).toBe(true);
    expect(amberBadgeVisible({ ...base, remoteCheckFailed: true, kind: 'remote_ahead' })).toBe(false);
  });
});

describe('installedVersionLabel', () => {
  it('shows the manifest version, without a leading v', () => {
    expect(installedVersionLabel(true, '0.2.109')).toBe('0.2.109');
    expect(installedVersionLabel(true, 'v0.2.109')).toBe('0.2.109');
    expect(installedVersionLabel(true, ' 0.2.109\n')).toBe('0.2.109');
  });
  it('shows nothing rather than a guess', () => {
    expect(installedVersionLabel(true, '')).toBeNull();
    expect(installedVersionLabel(true, null)).toBeNull();
    expect(installedVersionLabel(true, undefined)).toBeNull();
    expect(installedVersionLabel(false, '0.2.109')).toBeNull();
  });
  it('keeps a non-numeric value intact', () => {
    expect(installedVersionLabel(true, 'very-new')).toBe('very-new');
  });
});
