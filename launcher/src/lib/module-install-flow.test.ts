// SPDX-License-Identifier: AGPL-3.0-or-later
// Decisions of the shared module install flow (Modules tile + Home card/drawer).
import { describe, expect, it, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import {
  installToastKey,
  isMissingSecretError,
  startModuleInstall,
  type InstallFlowDeps,
  type InstallableModule,
  type RuntimeAvailability,
} from './module-install-flow';

const FREE: InstallableModule = { id: 'vct-rl-reranker', name: 'RL Reranker', license_required: false, is_licensed: true };
const PAID_UNLICENSED: InstallableModule = { id: 'vct-paid', name: 'Paid', license_required: true, is_licensed: false };
const PAID_LICENSED: InstallableModule = { ...PAID_UNLICENSED, is_licensed: true };

const OK_RUNTIME: RuntimeAvailability = { available: true, detected: 'docker', platform: 'windows', install_url: null };
const NO_RUNTIME: RuntimeAvailability = { available: false, detected: null, platform: 'windows', install_url: 'https://example.invalid' };

function deps(over: Partial<InstallFlowDeps> = {}) {
  const d = {
    checkRuntime: vi.fn(async () => OK_RUNTIME),
    install: vi.fn(async () => ({})),
    reload: vi.fn(async () => {}),
    detectError: vi.fn(() => null as string | null),
    toastError: vi.fn(),
    toastSuccess: vi.fn(),
    onNeedsProject: vi.fn(),
    onNeedsActivation: vi.fn(),
    onRuntimeMissing: vi.fn(),
    onNeedsSecret: vi.fn(),
    ...over,
  };
  return d;
}

describe('startModuleInstall', () => {
  it('no project: asks for one, no preflight, no install', async () => {
    const d = deps();
    expect(await startModuleInstall(FREE, null, d)).toBe('no-project');
    expect(d.onNeedsProject).toHaveBeenCalledOnce();
    expect(d.checkRuntime).not.toHaveBeenCalled();
    expect(d.install).not.toHaveBeenCalled();
  });

  it('paid and unlicensed: opens activation, no install', async () => {
    const d = deps();
    expect(await startModuleInstall(PAID_UNLICENSED, 'p1', d)).toBe('needs-activation');
    expect(d.onNeedsActivation).toHaveBeenCalledOnce();
    expect(d.checkRuntime).not.toHaveBeenCalled();
    expect(d.install).not.toHaveBeenCalled();
  });

  it('paid and licensed: passes the licence gate', async () => {
    const d = deps();
    expect(await startModuleInstall(PAID_LICENSED, 'p1', d)).toBe('installed');
    expect(d.onNeedsActivation).not.toHaveBeenCalled();
  });

  it('runtime unavailable: shows the modal and does NOT install; resume installs', async () => {
    const onRuntimeMissing = vi.fn();
    const d = deps({ checkRuntime: vi.fn(async () => NO_RUNTIME), onRuntimeMissing });
    expect(await startModuleInstall(FREE, 'p1', d)).toBe('runtime-missing');
    expect(d.install).not.toHaveBeenCalled();
    expect(onRuntimeMissing).toHaveBeenCalledOnce();
    const [availability, resume, module] = onRuntimeMissing.mock.calls[0] as unknown as [
      RuntimeAvailability,
      () => Promise<string>,
      InstallableModule,
    ];
    expect(availability).toBe(NO_RUNTIME);
    expect(module).toBe(FREE);
    expect(await resume()).toBe('installed');
    expect(d.checkRuntime).toHaveBeenCalledOnce(); // resume skips the preflight
    expect(d.install).toHaveBeenCalledWith('p1', FREE.id);
  });

  it('preflight error (broken install): error toast and NO install', async () => {
    const d = deps({ checkRuntime: vi.fn(async () => { throw new Error('python missing'); }) });
    expect(await startModuleInstall(FREE, 'p1', d)).toBe('preflight-failed');
    expect(d.install).not.toHaveBeenCalled();
    expect(d.toastError).toHaveBeenCalledWith(
      expect.stringContaining('runtime preflight failed: Error: python missing'),
      installToastKey(FREE.id),
    );
  });

  it('success: installs, reloads, success toast with the shared key', async () => {
    const d = deps();
    expect(await startModuleInstall(FREE, 'p1', d)).toBe('installed');
    expect(d.install).toHaveBeenCalledWith('p1', FREE.id);
    expect(d.reload).toHaveBeenCalledWith('p1');
    expect(d.toastSuccess).toHaveBeenCalledWith('RL Reranker installed', 'module:vct-rl-reranker:install');
    expect(d.toastError).not.toHaveBeenCalled();
  });

  it('install resolved but the module ended up broken: error toast, not success', async () => {
    const d = deps({ detectError: vi.fn(() => 'container exited 125') });
    expect(await startModuleInstall(FREE, 'p1', d)).toBe('installed-with-error');
    expect(d.toastError).toHaveBeenCalledWith('RL Reranker: container exited 125', installToastKey(FREE.id));
    expect(d.toastSuccess).not.toHaveBeenCalled();
  });

  it('install error about a secret: opens the secrets prompt, no toast', async () => {
    const d = deps({ install: vi.fn(async () => { throw new Error('missing Secret FOO in keychain'); }) });
    expect(await startModuleInstall(FREE, 'p1', d)).toBe('needs-secret');
    expect(d.onNeedsSecret).toHaveBeenCalledWith(FREE);
    expect(d.toastError).not.toHaveBeenCalled();
  });

  it('any other install error: "Install failed" toast', async () => {
    const d = deps({ install: vi.fn(async () => { throw 'disk full'; }) });
    expect(await startModuleInstall(FREE, 'p1', d)).toBe('install-failed');
    expect(d.onNeedsSecret).not.toHaveBeenCalled();
    expect(d.toastError).toHaveBeenCalledWith('Install failed: disk full', installToastKey(FREE.id));
  });
});

describe('isMissingSecretError', () => {
  it('matches secret / keychain, case-insensitive, and nothing else', () => {
    expect(isMissingSecretError('Secret not set')).toBe(true);
    expect(isMissingSecretError('KEYCHAIN locked')).toBe(true);
    expect(isMissingSecretError('network unreachable')).toBe(false);
  });
});

describe('both install surfaces use the shared flow', () => {
  const read = (p: string) => readFileSync(fileURLToPath(new URL(p, import.meta.url)), 'utf8');
  it('ModuleCatalog and the Home page call startModuleInstall and mount the same prompts', () => {
    for (const src of [read('./components/ModuleCatalog.svelte'), read('../routes/+page.svelte')]) {
      expect(src).toContain('startModuleInstall(');
      expect(src).toContain('<InstallPreflightRuntimeModal');
      expect(src).toContain('<ModuleSecretsPrompt');
      expect(src).not.toContain("'check_container_runtime_available'");
    }
  });
});
