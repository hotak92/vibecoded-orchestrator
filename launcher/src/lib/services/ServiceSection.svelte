<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // One service of the Services page (Weaviate, local models, Code embedding, or
  // anything else the snapshot lists): its status, where it runs, port,
  // container and data, and its actions. This is the former table row,
  // re-housed as a section of the left-menu layout (GUI redesign
  // 2026-12-04); every decision still comes from `$lib/api/service_endpoints`
  // and `$lib/api/service-endpoint-move` (vitest-pinned).
  import type { Snippet } from 'svelte';
  import {
    ACTION_LABELS,
    containerOf,
    describeDataMount,
    modeBadge,
    ownershipLine,
    parseDataMount,
    serviceActions,
    serviceLabel,
    type DetectionReport,
    type ServiceActionId,
    type ServiceRuntimeState,
  } from '$lib/api/service_endpoints';
  import { moveOffer, type MovableService } from '$lib/api/service-endpoint-move';
  import { serviceBlurb, serviceStatusWord } from './service-sections';

  interface Props {
    /** The service name the menu entry names (shown while `svc` is null). */
    name: string;
    /** The snapshot row, or null before the first status read. */
    service: ServiceRuntimeState | null;
    containerFacts: DetectionReport | null;
    /** An action is running somewhere on the page. */
    loading: boolean;
    onRowAction: (svc: ServiceRuntimeState, action: ServiceActionId) => void;
    openMove: (svc: ServiceRuntimeState, service: MovableService) => void;
    /** Extra content for this service (Weaviate's schema, the local models' loaded-model card). */
    children?: Snippet;
  }

  let { name, service, containerFacts, loading, onRowAction, openMove, children }: Props = $props();
</script>

<section data-testid="service-section-{name}">
  <h2 class="sec-title">
    {serviceLabel(name)}
    {#if service}
      <span class="status {service.running ? 'up' : 'down'}">{service.running ? 'running' : 'stopped'}</span>
      {#if service.zombie}
        <span
          class="tag-zombie"
          title="The container exists but its main process is dead (state-DB desync). Use Recover."
        >{serviceStatusWord(service)}</span>
      {/if}
    {/if}
  </h2>
  {#if serviceBlurb(name)}
    <p class="sec-sub">{serviceBlurb(name)}</p>
  {/if}

  {#if !service}
    <p class="muted">Status not loaded yet.</p>
  {:else}
    {@const svc = service}
    {@const badge = modeBadge(svc)}
    {@const mount = parseDataMount(svc.endpoint?.data_mount_json)}
    {@const move = moveOffer(svc)}
    {@const owner = ownershipLine(svc, containerOf(containerFacts, svc))}
    {#if svc.zombie}
      <div class="banner warn">The container exists but its main process is dead. Use Recover.</div>
    {/if}
    <div class="kv">
      <div class="kv-label">Where it runs<small>Who starts, stops and updates this service</small></div>
      <div class="kv-value">
        <span class="mode-badge {badge.tone}" title={badge.title}>{badge.label}</span>
        {#if owner}
          <span class="ownership {owner.tone}" title={owner.title} data-testid="ownership-{svc.name}">{owner.text}</span>
        {/if}
      </div>
    </div>
    <div class="kv">
      <div class="kv-label">Port</div>
      <div class="kv-value mono">
        {svc.port}{#if svc.endpoint?.grpc_port}&nbsp;· gRPC {svc.endpoint.grpc_port}{/if}
      </div>
    </div>
    <div class="kv">
      <div class="kv-label">Container and data<small>Where this service keeps its data</small></div>
      <div class="kv-value mono">
        {#if svc.container_name}{svc.container_name}{:else}no container{/if}
        {#if svc.endpoint}
          <span class="ownership" title="Where this service keeps its data">{describeDataMount(mount)}</span>
        {/if}
      </div>
    </div>

    <div class="bulk-actions">
      {#each serviceActions(svc) as action (action)}
        <button
          onclick={() => onRowAction(svc, action)}
          disabled={loading}
          class={action === 'recover' ? 'recover' : action === 'start' ? 'primary' : ''}
        >
          {action === 'change' && svc.pending_choice ? 'Choose…' : ACTION_LABELS[action]}
        </button>
      {/each}
      {#if move.kind === 'move'}
        <button onclick={() => openMove(svc, move.service)} disabled={loading}>
          Move to another port…
        </button>
      {:else if move.kind === 'follows_owner'}
        <span class="muted small follows-owner">{move.note}</span>
      {/if}
    </div>
  {/if}

  {#if children}{@render children()}{/if}
</section>
