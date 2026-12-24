// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The Orchestrator Dashboard, mounted for real (only the Tauri bridge, the
// toasts and navigation are faked). Its switches must be the real ones:
//   * Privacy tab: `telemetry_status` / `telemetry_set_master` /
//     `telemetry_set_consent`, the same as Preferences → Privacy. The old
//     switches wrote two fields nothing read.
//   * Features tab: the automatic update check of Preferences → Updates. The
//     old "Auto-update" switch did nothing and was locked behind a tier.
// And a failed first load says why and can be retried.

// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';

const { invoke, toast, goto } = vi.hoisted(() => ({
  invoke: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() },
  goto: vi.fn(),
}));
vi.mock('$lib/tauri', () => ({ invoke, isTauriRuntime: () => true, tauriAvailable: () => true }));
vi.mock('$lib/stores/toast', () => ({ toast }));
vi.mock('$app/navigation', () => ({ goto }));

const { default: McpDashboard } = await import('./McpDashboard.svelte');

const CONFIG = { install_path: '/opt/vco', rl_retrieval_enabled: false, mcp_servers: [] };
const consent = (rl: boolean) => ({
  consent_version: '1.0', granted_at: null, always_on: true,
  rl_data: rl, routing_data: true, instinct_data: false, hardware: false,
});
const status = (on: boolean, rl: boolean) => ({
  consent: consent(rl), queue_size: 0, last_upload_at: null, last_upload_error: null,
  master: { on, source: 'env_file', env_file: '/opt/vco/.env' }, master_error: null, environment_off: null,
});

let replies: Record<string, unknown>;
let app: ReturnType<typeof mount> | null = null;
const onClose = vi.fn();

async function open() {
  const target = document.createElement('div');
  document.body.appendChild(target);
  app = mount(McpDashboard, { target, props: { onClose } });
  await tick();
}
const button = (text: string) =>
  [...document.querySelectorAll<HTMLButtonElement>('button')].find((b) => b.textContent?.trim() === text);
const box = (id: string) => document.querySelector<HTMLInputElement>(`[data-testid="${id}"]`);
const written = () => invoke.mock.calls.filter(([cmd]) => /set|update|toggle/.test(cmd));

async function openTab(name: string) {
  await vi.waitFor(() => expect(document.querySelector('.dashboard-body-inner')).not.toBeNull());
  button(name)!.click();
  await tick();
}

beforeEach(() => {
  // jsdom has no <dialog> top layer.
  HTMLDialogElement.prototype.showModal ??= function (this: HTMLDialogElement) { this.open = true; };
  HTMLDialogElement.prototype.close ??= function (this: HTMLDialogElement) { this.open = false; };
  replies = {
    get_orchestrator_config: CONFIG,
    get_auto_check_enabled: true,
    rl_scoring_lock: null,
    rl_scoring_default: null,
    telemetry_status: status(true, false),
  };
  invoke.mockImplementation(async (cmd: string) => {
    if (!(cmd in replies)) throw new Error(`unexpected command ${cmd}`);
    const r = replies[cmd];
    if (r instanceof Error) throw r;
    return r;
  });
});
afterEach(() => {
  if (app) unmount(app);
  app = null;
  document.body.innerHTML = '';
  vi.clearAllMocks();
});

describe('Privacy tab: the real telemetry switches', () => {
  it('shows the real state and writes through the real commands', async () => {
    await open();
    await openTab('Privacy');
    await vi.waitFor(() => expect(box('telemetry-master')).not.toBeNull());
    expect(box('telemetry-master')!.checked).toBe(true);
    expect(box('telemetry-upload-consent')!.checked).toBe(false);
    expect(written()).toEqual([]); // showing it changes nothing

    replies.telemetry_set_consent = consent(true);
    box('telemetry-upload-consent')!.click();
    await vi.waitFor(() => expect(toast.success).toHaveBeenCalled());
    // The other categories are sent back exactly as read.
    expect(invoke).toHaveBeenCalledWith('telemetry_set_consent', { flags: consent(true) });

    replies.telemetry_set_master = { on: false, source: 'env_file', env_file: '/opt/vco/.env' };
    box('telemetry-master')!.click();
    await vi.waitFor(() => expect(box('telemetry-master')!.checked).toBe(false));
    expect(invoke).toHaveBeenCalledWith('telemetry_set_master', { on: false });
    expect(invoke.mock.calls.some(([c]) => c === 'update_orchestrator_setting')).toBe(false);
  });

  it('a refused consent write leaves the switch as it was', async () => {
    await open();
    await openTab('Privacy');
    await vi.waitFor(() => expect(box('telemetry-upload-consent')).not.toBeNull());
    replies.telemetry_set_consent = new Error('no python');
    box('telemetry-upload-consent')!.click();
    await vi.waitFor(() => expect(toast.error).toHaveBeenCalled());
    await tick();
    expect(box('telemetry-upload-consent')!.checked).toBe(false);
  });

  it('an unreadable state shows the error and Retry, no switch', async () => {
    replies.telemetry_status = new Error('hub is down');
    await open();
    await openTab('Privacy');
    await vi.waitFor(() => expect(document.body.textContent).toContain('hub is down'));
    expect(box('telemetry-master')).toBeNull();
    replies.telemetry_status = status(false, false);
    button('Retry')!.click();
    await vi.waitFor(() => expect(box('telemetry-master')).not.toBeNull());
  });

  it('links to Preferences → Privacy', async () => {
    await open();
    await openTab('Privacy');
    button('Preferences → Privacy')!.click();
    expect(onClose).toHaveBeenCalled();
    expect(goto).toHaveBeenCalledWith('/preferences?section=privacy');
  });
});

describe('Features tab: the real automatic update check', () => {
  it('reads and writes the preference both checks honour, for everybody', async () => {
    replies.set_auto_check_enabled = null;
    await open();
    await openTab('Features');
    const sw = box('auto-check-switch')!;
    expect(sw.checked).toBe(true);
    expect(sw.disabled).toBe(false);
    sw.click();
    await vi.waitFor(() =>
      expect(invoke).toHaveBeenCalledWith('set_auto_check_enabled', { enabled: false }),
    );
    await vi.waitFor(() => expect(sw.disabled).toBe(false));
    expect(sw.checked).toBe(false);
    expect(document.body.textContent).not.toMatch(/\bPro\b/);
  });

  it('a failed write shows the stored value again; an unread one is disabled', async () => {
    replies.set_auto_check_enabled = new Error('disk full');
    await open();
    await openTab('Features');
    box('auto-check-switch')!.click();
    await vi.waitFor(() => expect(toast.error).toHaveBeenCalled());
    await tick();
    expect(box('auto-check-switch')!.checked).toBe(true);

    unmount(app!);
    document.body.innerHTML = '';
    replies.get_auto_check_enabled = new Error('unreadable');
    await open();
    await openTab('Features');
    expect(box('auto-check-switch')!.disabled).toBe(true);
  });
});

describe('a failed first load', () => {
  it('shows the error with Retry instead of an empty dialog', async () => {
    replies.get_orchestrator_config = new Error('database is locked');
    await open();
    await vi.waitFor(() => expect(document.body.textContent).toContain('database is locked'));
    replies.get_orchestrator_config = CONFIG;
    button('Retry')!.click();
    await vi.waitFor(() => expect(document.querySelector('.dashboard-body-inner')).not.toBeNull());
    expect(document.body.textContent).not.toContain('database is locked');
  });
});
