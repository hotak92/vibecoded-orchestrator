<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // Services page — the shared containers (Weaviate, local models, code
  // embedding) and the model gateway. Pattern A of the approved GUI mockup
  // (2026-12-04, view "Services: menu a sinistra"): a left menu with an
  // Overview, one entry per service with a status dot, and the gateway's
  // four sections; ONE section on the right, `?section=<id>` in the URL.
  // The sections are components under `$lib/services/`; the menu and its
  // status dots come from `$lib/services/service-sections` (unit-tested).
  //
  // Polls `services_status` on a 5 s timer to keep state fresh (matches the
  // tray pill's cadence). v0.2.97 (service endpoints SSOT): each service
  // shows WHERE it runs — its launcher.db `service_endpoints` row — with its
  // port, container and data mount. "Change…" re-detects candidates and
  // opens the adoption dialog; "Let VCO manage it" is the opt-in ownership
  // transfer of an adopted Weaviate/Ollama container. There is no "Reset
  // adoption" and no "refuse": a service always has an endpoint. Every
  // decision lives in `$lib/api/service_endpoints` (vitest-pinned).

  import { onMount, onDestroy } from 'svelte';
  import { invoke, listen } from '$lib/tauri';
  import LoadError from '$lib/components/LoadError.svelte';
  import { pollWhileActive } from '$lib/window-activity';
  import SectionLayout from '$lib/layout/SectionLayout.svelte';
  import { mirrorSectionInUrl } from '$lib/layout/section-url';
  // PR-37 (v0.2.12): schema-health card for the Weaviate schema migrations.
  // Soft-fails to a "Weaviate not reachable" hint. Shown in the Weaviate
  // section.
  import ServicesSchemaSection from '$lib/components/ServicesSchemaSection.svelte';
  // v0.2.22 Item #12: first-class banner when neither Podman nor Docker is
  // detected. Renders nothing when at least one runtime is present.
  import RuntimeMissingBanner from '$lib/components/RuntimeMissingBanner.svelte';
  import { orchestrator } from '$lib/stores/orchestrator';
  import ExternalServicesDialog from '$lib/components/ExternalServicesDialog.svelte';
  // v0.2.106 (owner ruling 2026-11-11): which models the local model server has
  // loaded, their RAM / VRAM, when the hub unloads them, and "Unload now" —
  // through the hub. Shown in the local models section, whether or not the
  // container table has loaded: it reads the hub, not the snapshot.
  import OllamaModelsCard from '$lib/components/OllamaModelsCard.svelte';
  // v0.2.111 (PN-6): the last "GPU used" verdict of the local model server,
  // cached by the session-start check and read once here (no probe, no poll).
  import { getLocalModelsGpuVerdict, type LocalModelsGpuVerdict } from '$lib/api/local_models_gpu';
  import { projects } from '$lib/stores/projects';
  import { describeStatus } from '$lib/api/model_gateway';
  import {
    buildCandidateReport,
    getEndpointCandidates,
    getServicesStatus,
    isCoreService,
    pendingFromSnapshot,
    rowsFromSnapshot,
    serviceLabel,
    uncappedBanner,
    type CandidateReport,
    type CoreServiceName,
    type DetectionReport,
    type ServiceActionId,
    type ServiceRuntimeState,
    type ServicesRuntimeSnapshot,
  } from '$lib/api/service_endpoints';
  import type { MovableService } from '$lib/api/service-endpoint-move';
  import {
    GATEWAY_SECTIONS,
    OVERVIEW_SECTION,
    buildServiceGroups,
    findService,
    serviceFromSection,
  } from '$lib/services/service-sections';
  import { GatewayController } from '$lib/services/gateway-controller.svelte';
  import ServicesOverview from '$lib/services/ServicesOverview.svelte';
  import ServiceSection from '$lib/services/ServiceSection.svelte';
  import GatewayStatusSection from '$lib/services/GatewayStatusSection.svelte';
  import GatewayDetailsSection from '$lib/services/GatewayDetailsSection.svelte';
  import GatewayVSCodeSection from '$lib/services/GatewayVSCodeSection.svelte';
  import GatewayAgentsSection from '$lib/services/GatewayAgentsSection.svelte';
  import HandToVcoDialog from '$lib/services/HandToVcoDialog.svelte';
  import MoveServiceDialog, { type MoveTarget } from '$lib/services/MoveServiceDialog.svelte';
  import '$lib/services/services.css';

  import ProgressLines from '$lib/components/ProgressLines.svelte';
  import {
    EMPTY_LIFECYCLE_VIEW,
    TERMINAL_PHASES,
    foldLifecycle,
    isStarting,
    type LifecycleProgress,
    type LifecycleView,
  } from '$lib/services/lifecycle-progress';

  let snapshot = $state<ServicesRuntimeSnapshot | null>(null);
  let loading = $state(false);
  let error = $state<string | null>(null);
  // The `vct-services-lifecycle` stream, folded: the banner's event and,
  // while a start runs, its live output line and start time.
  let lifecycle = $state<LifecycleView>(EMPTY_LIFECYCLE_VIEW);
  let progress = $derived(lifecycle.progress);
  // v0.2.107: what the detector inspected (each container's memory limit).
  // Read once when the page opens and after a start/stop/restart — NOT on the
  // 5 s poll: the detector lists and inspects containers. A failed read shows
  // nothing rather than "no limit".
  let containerFacts = $state<DetectionReport | null>(null);
  let weaviateUncapped = $derived(uncappedBanner(snapshot, containerFacts));
  let pollerHandle: (() => void) | null = null;
  let unlistenProgress: (() => void) | null = null;
  // v0.2.111 (PN-6): null = no verdict yet (or unreadable) — nothing is shown.
  let gpuVerdict = $state<LocalModelsGpuVerdict | null>(null);

  // ─── Model gateway (v0.2.92 WP-12) ────────────────────────────────────
  // Shared by its four sections; see `$lib/services/gateway-controller`.
  const gateway = new GatewayController();
  const gwLine = $derived(describeStatus(gateway.gw));

  // ─── Left menu ─────────────────────────────────────────────────────────
  const groups = $derived(buildServiceGroups(snapshot, gwLine.tone, gateway.gw));
  let selected = $state<string | null>(null);

  /** Open a section from inside the page (the Overview rows), keeping the
   *  URL in step the way a menu click does. */
  function openSection(id: string) {
    selected = id;
    mirrorSectionInUrl(id);
  }

  // ─── Where a service runs (v0.2.97) ──────────────────────────────────
  let endpointDialogOpen = $state(false);
  let endpointReport = $state<CandidateReport | null>(null);
  let endpointOnly = $state<CoreServiceName | null>(null);
  // "Let VCO manage it" confirmation: the service it is about, or null.
  let handTarget = $state<ServiceRuntimeState | null>(null);
  let handOpen = $state(false);

  /** Re-detect and open the dialog — for one service ("Change…") or all. */
  async function openEndpointDialog(service: CoreServiceName | null) {
    endpointOnly = service;
    endpointReport = null;
    endpointDialogOpen = true;
    error = null;
    try {
      const detection = await getEndpointCandidates(service ?? undefined);
      endpointReport = buildCandidateReport(detection, rowsFromSnapshot(snapshot), pendingFromSnapshot(snapshot));
    } catch (e) {
      endpointDialogOpen = false;
      error = `Detecting services failed: ${String(e)}`;
    }
  }

  function askHandToVco(svc: ServiceRuntimeState) {
    handTarget = svc;
    handOpen = true;
  }

  // ─── Move to another port (v0.2.97, R7b F22) ─────────────────────────
  let moveOpen = $state(false);
  let moveTarget = $state<MoveTarget | null>(null);

  function openMove(svc: ServiceRuntimeState, service: MovableService) {
    moveTarget = { service, label: serviceLabel(svc.name), port: svc.port };
    moveOpen = true;
  }

  async function onRowAction(svc: ServiceRuntimeState, action: ServiceActionId) {
    switch (action) {
      case 'start':
        return runServiceAction(svc.name, 'service_start');
      case 'stop':
        return runServiceAction(svc.name, 'service_stop');
      case 'restart':
        return runServiceAction(svc.name, 'service_restart');
      case 'recover':
        return recoverZombie(svc.name);
      case 'change':
        return isCoreService(svc.name) ? openEndpointDialog(svc.name) : undefined;
      case 'hand_to_vco':
        return askHandToVco(svc);
    }
  }

  async function refresh() {
    try {
      snapshot = await getServicesStatus();
      error = null;
    } catch (e) {
      error = String(e);
    }
  }

  /** The cached GPU verdict; a failed read shows nothing. */
  async function refreshGpuVerdict() {
    try {
      gpuVerdict = await getLocalModelsGpuVerdict();
    } catch {
      gpuVerdict = null;
    }
  }

  async function refreshContainerFacts() {
    try {
      const report = await getEndpointCandidates();
      containerFacts = report.error ? null : report;
    } catch {
      containerFacts = null;
    }
  }

  async function startAll() {
    loading = true;
    error = null;
    try {
      await invoke('services_start_all');
      await refresh();
    } catch (e) {
      error = String(e);
      // The command also reported its failure on the lifecycle event; the
      // error banner says it, so the event's copy is not shown beside it.
      if (lifecycle.progress?.phase === 'start_failed') lifecycle = EMPTY_LIFECYCLE_VIEW;
    } finally {
      loading = false;
    }
  }

  async function stopAll() {
    loading = true;
    error = null;
    try {
      await invoke('services_stop_all');
      await refresh();
    } catch (e) {
      error = String(e);
    } finally {
      loading = false;
    }
  }

  async function restartAll() {
    loading = true;
    error = null;
    try {
      await invoke('services_restart_all');
      await refresh();
    } catch (e) {
      error = String(e);
    } finally {
      loading = false;
    }
  }

  // Per-service action wrapper. A `container_missing: …` error (the row's
  // container is gone) opens the adoption dialog for that service; a
  // `no_lifecycle: …` error (an external endpoint) is shown as it is. The
  // prefixes are the ERR_KIND_* constants in
  // launcher/src-tauri/src/commands/lifecycle.rs.
  async function runServiceAction(
    name: string,
    cmd: 'service_start' | 'service_stop' | 'service_restart',
  ) {
    loading = true;
    error = null;
    try {
      await invoke(cmd, { name });
      await refresh();
      void refreshContainerFacts();
    } catch (e) {
      const msg = String(e);
      error = msg;
      if (msg.startsWith('container_missing:') && isCoreService(name)) {
        await openEndpointDialog(name);
      }
    } finally {
      loading = false;
    }
  }

  // Recover a stuck (zombie) service — podman state-DB desync: `podman ps`
  // says "Up" but the main PID is dead. `recover_zombie` is row-gated: VCO's
  // own container is removed and brought back up; an adopted container is
  // only restarted by name, never removed.
  async function recoverZombie(name: string) {
    loading = true;
    error = null;
    try {
      await invoke('recover_zombie', { name });
      await refresh();
    } catch (e) {
      error = String(e);
    } finally {
      loading = false;
    }
  }

  onMount(async () => {
    // v0.2.22 Item #12: kick a system detect so RuntimeMissingBanner has
    // fresh has_podman / has_docker data. Fire-and-forget.
    void orchestrator.detectSystem();
    await refresh();
    void refreshContainerFacts();
    void refreshGpuVerdict();
    // Model gateway: its own probes, on the same 5 s cadence as the table.
    await gateway.refreshGateway();
    await gateway.refreshAgentsGate();
    await gateway.refreshVSCodeTargets();
    // The awaits above take seconds (one spawns Python): a page left in the
    // meantime must not start a poller or listener nobody stops (review M10).
    if (destroyed) return;
    void projects.load();
    // v0.2.106: no polling while the window is minimised or hidden.
    pollerHandle = pollWhileActive(() => {
      refresh();
      gateway.refreshGateway();
    }, 5000);
    const unlisten = await listen<LifecycleProgress>('vct-services-lifecycle', (e) => {
      lifecycle = foldLifecycle(lifecycle, e.payload, Date.now());
      // Refresh status on terminal phases so the UI reflects the post-action
      // state without waiting for the next poll tick.
      if (TERMINAL_PHASES.includes(e.payload.phase)) {
        refresh();
      }
    });
    if (destroyed) unlisten();
    else unlistenProgress = unlisten;
  });

  let destroyed = false;
  onDestroy(() => {
    destroyed = true;
    if (pollerHandle) pollerHandle();
    if (unlistenProgress) unlistenProgress();
  });
</script>

<svelte:head>
  <title>Services — VCT Launcher</title>
</svelte:head>

<section class="services-page">
  <!-- v0.2.22 Item #12: self-mounts only when neither Podman nor Docker is
       found; the `!snapshot.runtime` banner below covers the complementary
       case. -->
  <RuntimeMissingBanner />
  <header class="svc-head">
    <h1>Services</h1>
    <p class="muted">Manage the shared Weaviate / local models / code_embed containers used by every project.</p>
  </header>

  <!-- Page-wide alerts stay above the menu, so they are seen from any section. -->
  {#if snapshot && !snapshot.runtime}
    <div class="banner warn">
      <strong>No container runtime found.</strong>
      Install <a href="https://podman.io">Podman</a> or <a href="https://docker.com">Docker</a> to run VCT services.
    </div>
  {/if}
  {#if snapshot?.needs_podman_machine_start}
    <div class="banner warn">
      Podman is installed but no machine is running. Run <code>podman machine start</code> and click
      Detect services.
    </div>
  {/if}
  {#if snapshot?.endpoints_missing}
    <div class="banner warn" data-testid="endpoints-missing">
      <strong>Where some services run is not recorded yet.</strong>
      A finished install or update records it. You can choose now:
      <button class="linklike" onclick={() => openEndpointDialog(null)} disabled={loading}>Detect services</button>
    </div>
  {/if}
  {#if weaviateUncapped}
    <div class="banner warn" data-testid="weaviate-uncapped">{weaviateUncapped}</div>
  {/if}
  {#if error && !snapshot}
    <!-- Nothing was ever read: say why, not only "checking". -->
    <LoadError what="the services" message={error} onRetry={() => void refresh()} />
  {:else if error}
    <div class="banner error">{error}</div>
  {/if}
  {#if progress && isStarting(lifecycle)}
    <!-- A start that pulls images takes minutes: the step, then the line the
         start wrapper printed last. No bar: a start has no total. -->
    <div class="banner info" data-testid="services-starting">
      <ProgressLines
        line1={progress.message}
        line2={lifecycle.liveLine}
        startedAtMs={lifecycle.startedAtMs}
        fallback="Starting VCT services"
      />
    </div>
  {:else if progress}
    <div class="banner info"><strong>{progress.phase}</strong>: {progress.message}</div>
  {/if}

  <SectionLayout {groups} label="Services sections" searchPlaceholder="Search services" bind:selected>
    {#snippet section(id)}
      {#if id === OVERVIEW_SECTION}
        <ServicesOverview
          {snapshot}
          gatewayLine={gwLine}
          {loading}
          {startAll}
          {stopAll}
          {restartAll}
          detect={() => openEndpointDialog(null)}
          open={openSection}
        />
      {:else if serviceFromSection(id)}
        {@const name = serviceFromSection(id) ?? ''}
        <ServiceSection
          {name}
          service={findService(snapshot, name)}
          {containerFacts}
          {loading}
          {onRowAction}
          {openMove}
          {gpuVerdict}
        >
          {#if name === 'weaviate' && snapshot}
            <ServicesSchemaSection />
          {:else if name === 'local_models'}
            <OllamaModelsCard />
          {/if}
        </ServiceSection>
      {:else if id === GATEWAY_SECTIONS.status}
        <GatewayStatusSection ctl={gateway} />
      {:else if id === GATEWAY_SECTIONS.details}
        <GatewayDetailsSection gw={gateway.gw} />
      {:else if id === GATEWAY_SECTIONS.vscode}
        <GatewayVSCodeSection ctl={gateway} />
      {:else if id === GATEWAY_SECTIONS.agents}
        <GatewayAgentsSection ctl={gateway} />
      {/if}
    {/snippet}
  </SectionLayout>

  <ExternalServicesDialog
    bind:open={endpointDialogOpen}
    bind:report={endpointReport}
    only={endpointOnly}
    listenForBoot={false}
    onchanged={refresh}
  />
  <HandToVcoDialog bind:open={handOpen} target={handTarget} ondone={refresh} onerror={(m) => (error = m)} />
  <MoveServiceDialog bind:open={moveOpen} target={moveTarget} {refresh} />
</section>
