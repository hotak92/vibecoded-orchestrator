// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// Store / Tauri / toast wiring of the shared module install flow
// (`module-install-flow.ts`), so the Modules page tile and the Home page
// build the SAME dependencies and only pass their own UI reactions.

import { get } from 'svelte/store';
import { invoke } from '$lib/tauri';
import { modules } from '$lib/stores/modules';
import { toast } from '$lib/stores/toast';
import { detectModuleErrorAfterAction } from '$lib/module-status-display';
import type { InstallFlowDeps, InstallableModule } from '$lib/module-install-flow';

export type InstallUiReactions<M extends InstallableModule> = Pick<
  InstallFlowDeps<M>,
  'onNeedsProject' | 'onNeedsActivation' | 'onRuntimeMissing' | 'onNeedsSecret'
>;

export function storeInstallDeps<M extends InstallableModule>(
  ui: InstallUiReactions<M>,
): InstallFlowDeps<M> {
  return {
    checkRuntime: () => invoke('check_container_runtime_available'),
    install: (projectId, moduleId) => modules.install(projectId, moduleId),
    reload: async (projectId) => {
      await modules.loadCatalog();
      await modules.loadInstalled(projectId);
    },
    detectError: (moduleId) => {
      const s = get(modules);
      return detectModuleErrorAfterAction(moduleId, s.catalog, s.installed);
    },
    toastError: (message, key) => toast.error(message, { key }),
    toastSuccess: (message, key) => toast.success(message, { key }),
    ...ui,
  };
}
