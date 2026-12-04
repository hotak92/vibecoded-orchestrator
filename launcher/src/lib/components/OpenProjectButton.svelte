<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // "Open project ↗": opens a project in the editor (VS Code if installed,
  // else the terminal CLI) through the `launch_project_in_editor` command.
  // The ONE implementation of that button: the details drawer mounts it, and
  // it is styled to sit attached to the top bar's project selector.
  //
  // The rules (no project → disabled; one → open it; several → a picker
  // preselected with the selected project) live in `$lib/open-project`.
  //
  // variant 'attached' — 40 px teal block with square left corners, meant to
  //                      be placed right after the project selector.
  // variant 'block'    — full-width button (details drawer).

  import { projects, selectedProject } from '$lib/stores/projects';
  import { invoke } from '$lib/tauri';
  import { toast } from '$lib/stores/toast';
  import Dropdown from '$lib/components/Dropdown.svelte';
  import {
    launchLabel,
    launchTitle,
    planLaunch,
    readLastLaunched,
    rememberLastLaunched,
    type LaunchState,
  } from '$lib/open-project';

  interface Props {
    variant?: 'attached' | 'block';
  }

  let { variant = 'attached' }: Props = $props();

  let launchState = $state<LaunchState>('idle');
  let showPicker = $state(false);
  let pickerValue = $state<string>('');

  const projectList = $derived($projects.projects);
  const hasProjects = $derived(projectList.length > 0);

  function storage(): Storage | null {
    try {
      return typeof localStorage === 'undefined' ? null : localStorage;
    } catch {
      return null;
    }
  }

  // `surface` drives the backend dispatch: 'auto' picks VS Code if
  // available, falling back to the CLI.
  async function doLaunch(projectId: string, surface: 'auto' | 'vscode' | 'cli' = 'auto') {
    if (launchState === 'starting') return; // debounce
    const proj = projectList.find((p) => p.id === projectId);
    if (!proj) {
      toast.error('Project not found');
      return;
    }
    launchState = 'starting';
    try {
      await invoke<void>('launch_project_in_editor', { projectId, surface });
      rememberLastLaunched(storage(), projectId);
      launchState = 'running';
      toast.success(`Opened ${proj.name}`);
    } catch (e) {
      launchState = 'error';
      toast.error(e);
    }
  }

  function onLaunchClick() {
    const plan = planLaunch(projectList, $selectedProject?.id, readLastLaunched(storage()));
    if (plan.kind === 'none') return; // the button is disabled, but be defensive
    if (plan.kind === 'direct') {
      void doLaunch(plan.projectId);
      return;
    }
    pickerValue = plan.defaultId;
    showPicker = true;
  }

  function onPickerChange(v: string) {
    pickerValue = v;
    showPicker = false;
    if (v) void doLaunch(v);
  }
</script>

<div class="open-project open-project-{variant}">
  <button
    type="button"
    class="open-btn"
    onclick={onLaunchClick}
    disabled={!hasProjects || launchState === 'starting'}
    title={launchTitle(hasProjects)}
  >
    {launchLabel(launchState)}
    <span aria-hidden="true">↗</span>
  </button>
  {#if showPicker && projectList.length > 1}
    <div class="launch-picker">
      <Dropdown
        options={projectList.map((p) => ({ value: p.id, label: p.name }))}
        value={pickerValue}
        onChange={onPickerChange}
        placeholder="Pick a project to open…"
        ariaLabel="Project to open"
      />
    </div>
  {/if}
</div>

<style>
  .open-project {
    position: relative;
  }

  .open-btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    border: 0;
    background: var(--color-teal);
    color: #03211d;
    font-family: inherit;
    font-weight: 800;
    font-size: 12.5px;
    cursor: pointer;
    white-space: nowrap;
    transition: background 0.15s ease;
  }

  .open-btn:hover:not(:disabled) {
    background: var(--color-teal-hover);
  }

  .open-btn:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }

  .open-btn:focus-visible {
    outline: 2px solid var(--color-text);
    outline-offset: 2px;
  }

  /* Attached to the project selector: 40 px tall, square left side with the
     selector's teal divider, rounded right side. */
  .open-project-attached .open-btn {
    height: 40px;
    padding: 0 16px;
    border-left: 1px solid rgba(var(--color-teal-rgb), 0.45);
    border-radius: 0 11px 11px 0;
  }

  .open-project-attached .launch-picker {
    position: absolute;
    top: calc(100% + 6px);
    right: 0;
    min-width: 240px;
    z-index: 30;
  }

  .open-project-block .open-btn {
    width: 100%;
    min-height: 40px;
    padding: 10px 14px;
    border-radius: 9px;
  }

  .open-project-block .launch-picker {
    margin-top: 6px;
  }
</style>
