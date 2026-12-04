// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// The ONE install flow for a module that is not installed yet (catalog kind
// `available`), used by the Modules page tile (ModuleCatalog.svelte) and the
// Home card + details drawer. Extracted from ModuleCatalog's
// `handleInstall` / `runInstall` with its behaviour unchanged:
//
//   1. No project selected          → `onNeedsProject`, nothing installed.
//   2. Paid and not licensed        → `onNeedsActivation` (best-effort UI
//                                     gate; the Rust install also enforces).
//   3. Container-runtime preflight (`check_container_runtime_available`) on
//      EVERY click:
//        - `available: false`       → `onRuntimeMissing(availability, resume)`;
//                                     the install starts only when the
//                                     preflight modal calls `resume`.
//        - the command errs         → broken install (missing/broken Python,
//                                     v0.2.97 R12): error toast, and STOP —
//                                     never fall through to the install.
//   4. `install_module_for_project`, then reload catalog + installed rows and
//      inspect them together: the resolved row can look clean even when the
//      container START failed (see `detectModuleErrorAfterAction`).
//   5. An install error mentioning a secret / the keychain → `onNeedsSecret`;
//      any other error → "Install failed: …" toast.
//
// Pure: every store, toast and Tauri call is injected, so each decision is
// unit-tested (module-install-flow.test.ts). The store wiring both callers
// share lives in `module-install-deps.ts`.

export interface RuntimeAvailability {
  available: boolean;
  detected: string | null;
  platform: string;
  install_url: string | null;
  [extra: string]: unknown;
}

/** The catalog fields the flow reads. */
export interface InstallableModule {
  id: string;
  name: string;
  license_required: boolean;
  is_licensed: boolean;
}

export type InstallOutcome =
  | 'no-project'
  | 'needs-activation'
  | 'runtime-missing'
  | 'preflight-failed'
  | 'installed'
  | 'installed-with-error'
  | 'needs-secret'
  | 'install-failed';

export interface InstallFlowDeps<M extends InstallableModule = InstallableModule> {
  /** `check_container_runtime_available`; rejects only for a broken install. */
  checkRuntime: () => Promise<RuntimeAvailability>;
  /** `install_module_for_project`. */
  install: (projectId: string, moduleId: string) => Promise<unknown>;
  /** Reload the catalog and this project's install rows. */
  reload: (projectId: string) => Promise<void>;
  /** After `reload`: an error message when the module ended up broken, else null. */
  detectError: (moduleId: string) => string | null;
  toastError: (message: string, key: string) => void;
  toastSuccess: (message: string, key: string) => void;
  onNeedsProject: () => void;
  onNeedsActivation: () => void;
  /** Show the preflight modal; call `resume` once the runtime is available. */
  onRuntimeMissing: (
    availability: RuntimeAvailability,
    resume: () => Promise<InstallOutcome>,
    module: M,
  ) => void;
  onNeedsSecret: (module: M) => void;
}

/** Bell-inbox key shared by the error and the later success of one install. */
export function installToastKey(moduleId: string): string {
  return `module:${moduleId}:install`;
}

/** True when an install error is a missing secret the user can set. */
export function isMissingSecretError(message: string): boolean {
  const m = message.toLowerCase();
  return m.includes('secret') || m.includes('keychain');
}

/** Click on Install: project + licence gates, runtime preflight, then install. */
export async function startModuleInstall<M extends InstallableModule>(
  module: M,
  projectId: string | null | undefined,
  deps: InstallFlowDeps<M>,
): Promise<InstallOutcome> {
  if (!projectId) {
    deps.onNeedsProject();
    return 'no-project';
  }
  if (module.license_required && !module.is_licensed) {
    deps.onNeedsActivation();
    return 'needs-activation';
  }
  let availability: RuntimeAvailability;
  try {
    availability = await deps.checkRuntime();
  } catch (e) {
    deps.toastError(`Install blocked — runtime preflight failed: ${e}`, installToastKey(module.id));
    return 'preflight-failed';
  }
  if (!availability.available) {
    deps.onRuntimeMissing(availability, () => runModuleInstall(module, projectId, deps), module);
    return 'runtime-missing';
  }
  return runModuleInstall(module, projectId, deps);
}

/** The install itself, without the preflight (the modal's resume path calls
 *  this directly: it has just confirmed the runtime). */
export async function runModuleInstall<M extends InstallableModule>(
  module: M,
  projectId: string,
  deps: InstallFlowDeps<M>,
): Promise<InstallOutcome> {
  const key = installToastKey(module.id);
  try {
    await deps.install(projectId, module.id);
    await deps.reload(projectId);
    const errMsg = deps.detectError(module.id);
    if (errMsg) {
      deps.toastError(`${module.name}: ${errMsg}`, key);
      return 'installed-with-error';
    }
    deps.toastSuccess(`${module.name} installed`, key);
    return 'installed';
  } catch (e) {
    const msg = e instanceof Error ? e.message : String(e);
    if (isMissingSecretError(msg)) {
      deps.onNeedsSecret(module);
      return 'needs-secret';
    }
    deps.toastError(`Install failed: ${msg}`, key);
    return 'install-failed';
  }
}
