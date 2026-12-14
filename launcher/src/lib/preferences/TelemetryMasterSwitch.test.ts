// SPDX-License-Identifier: AGPL-3.0-or-later
//
// v0.2.111: the telemetry master switch beside the upload toggle (Preferences
// → Privacy / Local data collection), mounted for real; only the Tauri bridge
// and the toast store are faked. Every click must reach the launcher command
// `telemetry_set_master` (whose Rust/Python halves are pinned by
// `services::vco_lib_bridge::telemetry_master_tests` and
// tests/test_v0111_telemetry_master_switch.py), and the notice must say the
// truth: upload allowed + master off = nothing is uploaded.

// @vitest-environment jsdom

import { describe, it, expect, vi, afterEach } from 'vitest';
import { mount, unmount, tick } from 'svelte';
import type { TelemetryMaster } from '$lib/types/project-state';

const { invoke, toast } = vi.hoisted(() => ({
  invoke: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn() },
}));
vi.mock('$lib/tauri', () => ({ invoke }));
vi.mock('$lib/stores/toast', () => ({ toast }));

const { default: TelemetryMasterSwitch } = await import('./TelemetryMasterSwitch.svelte');

const master = (on: boolean, action: TelemetryMaster['action'] = undefined): TelemetryMaster => ({
  on,
  source: 'env_file',
  env_file: '/opt/vco/.env',
  ...(action ? { action } : {}),
});

let app: ReturnType<typeof mount> | null = null;

async function render(props: {
  master: TelemetryMaster | null;
  uploadOn: boolean;
  masterError?: string | null;
  environmentOff?: string | null;
}) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  app = mount(TelemetryMasterSwitch, { target, props });
  await tick();
}

const box = () => document.querySelector<HTMLInputElement>('[data-testid="telemetry-master"]')!;
const notice = () => document.querySelector('[data-testid="telemetry-master-notice"]');

afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
  invoke.mockReset();
  toast.success.mockReset();
  toast.error.mockReset();
});

describe('TelemetryMasterSwitch', () => {
  it('upload on + master off: the notice says nothing is uploaded, and its one click turns the master on', async () => {
    invoke.mockResolvedValue(master(true, 'set'));
    await render({ master: master(false), uploadOn: true });
    expect(box().checked).toBe(false);
    expect(notice()?.textContent).toContain('nothing is uploaded');

    document.querySelector<HTMLButtonElement>('[data-testid="telemetry-master-turn-on"]')!.click();
    await vi.waitFor(() => expect(notice()).toBeNull());
    expect(invoke).toHaveBeenCalledExactlyOnceWith('telemetry_set_master', { on: true });
    expect(box().checked).toBe(true);
    expect(toast.success.mock.calls[0][0]).toContain('Telemetry on');
  });

  it('upload off or master on: no notice', async () => {
    await render({ master: master(false), uploadOn: false });
    expect(notice()).toBeNull();
    unmount(app!);
    document.body.innerHTML = '';
    await render({ master: master(true), uploadOn: true });
    expect(notice()).toBeNull();
    expect(invoke).not.toHaveBeenCalled();
  });

  it('turning the master off goes through the command and says queued events stay unsent', async () => {
    invoke.mockResolvedValue(master(false, 'set'));
    await render({ master: master(true), uploadOn: true });
    box().click();
    await vi.waitFor(() => expect(toast.success).toHaveBeenCalled());
    expect(invoke).toHaveBeenCalledExactlyOnceWith('telemetry_set_master', { on: false });
    expect(toast.success.mock.calls[0][0]).toMatch(/nothing is uploaded.*queued stay on this computer, unsent/);
    await tick();
    expect(box().checked).toBe(false);
    expect(notice()).not.toBeNull();
  });

  it('a refused write leaves the switch showing its real state', async () => {
    invoke.mockRejectedValue('cannot replace /opt/vco/.env');
    await render({ master: master(false), uploadOn: false });
    box().click();
    await vi.waitFor(() => expect(toast.error).toHaveBeenCalledWith('cannot replace /opt/vco/.env'));
    await tick();
    expect(box().checked).toBe(false);
  });

  it('a shell that turns telemetry off is named while the switch reads on', async () => {
    const envNotice = () => document.querySelector('[data-testid="telemetry-environment-off"]');
    await render({ master: master(true), uploadOn: true, environmentOff: 'VCT_TELEMETRY' });
    expect(envNotice()?.textContent).toContain('turned off by your shell environment (VCT_TELEMETRY)');
    unmount(app!);
    document.body.innerHTML = '';
    await render({ master: master(true), uploadOn: true, environmentOff: null });
    expect(envNotice()).toBeNull();
  });

  it('an unreadable switch is disabled and says why', async () => {
    await render({ master: null, masterError: 'no python', uploadOn: true });
    expect(box().disabled).toBe(true);
    expect(document.querySelector('[data-testid="telemetry-master-error"]')?.textContent).toContain('no python');
    expect(notice()).toBeNull();
  });
});
