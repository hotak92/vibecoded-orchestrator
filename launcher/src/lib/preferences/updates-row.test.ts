// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import { updatesRowView, type UpdatesRowInput } from './updates-row';

const base: UpdatesRowInput = {
  installedVersion: '0.2.109',
  slot: 'check',
  hasAction: false,
  pendingTitle: 'Up to date',
  remoteCheckFailed: false,
};

describe('updatesRowView', () => {
  it('offers the update when one is pending, with the badge title', () => {
    expect(updatesRowView({ ...base, slot: 'badge', hasAction: true, pendingTitle: 'Update available' })).toEqual({
      status: 'Installed v0.2.109 · Update available',
      action: 'update',
    });
  });

  it('a postponed update can still be applied from here', () => {
    expect(updatesRowView({ ...base, slot: 'postponed', hasAction: true, pendingTitle: 'Update available' }).action).toBe(
      'update',
    );
  });

  it('says up to date only for the up_to_date slot', () => {
    expect(updatesRowView({ ...base, slot: 'up_to_date' })).toEqual({
      status: 'Installed v0.2.109 · up to date',
      action: 'check',
    });
    expect(updatesRowView(base).status).toBe('Installed v0.2.109 · not checked yet');
  });

  it('a failed check is never "up to date"', () => {
    const v = updatesRowView({ ...base, slot: 'badge', remoteCheckFailed: true });
    expect(v.status).toContain("couldn't check");
    expect(v.status).not.toContain('up to date');
    expect(v.action).toBe('check');
  });

  it('offers nothing when the orchestrator is not installed', () => {
    expect(updatesRowView({ ...base, slot: 'none', installedVersion: null })).toEqual({
      status: 'Installed version not known yet',
      action: null,
    });
  });
});
