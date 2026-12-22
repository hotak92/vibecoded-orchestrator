// The licence badge re-reads the cached tier when the launcher's start-up
// validation finishes (a backfilled key used to stay "free" until the user
// pressed Re-validate).

import { get } from 'svelte/store';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const handlers = vi.hoisted(() => new Map<string, () => void>());
const invoke = vi.hoisted(() => vi.fn());

vi.mock('@tauri-apps/api/event', () => ({
  listen: (event: string, cb: () => void) => {
    handlers.set(event, cb);
    return Promise.resolve(() => handlers.delete(event));
  },
}));
vi.mock('$lib/tauri', () => ({ invoke, tauriAvailable: () => true }));

import { license, LICENSE_VALIDATED_EVENT } from './license';

describe('license store', () => {
  beforeEach(() => invoke.mockReset());

  it('reloads the tier after the start-up validation', async () => {
    let tier = 'free';
    invoke.mockImplementation((cmd: string) =>
      Promise.resolve(cmd === 'license_get_tier' ? { orchestrator_tier: tier } : []),
    );
    await license.load();
    expect(get(license).cache?.orchestrator_tier).toBe('free');

    tier = 'admin';
    handlers.get(LICENSE_VALIDATED_EVENT)!();
    await vi.waitFor(() => expect(get(license).cache?.orchestrator_tier).toBe('admin'));
  });
});
