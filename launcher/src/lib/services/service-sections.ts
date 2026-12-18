// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The Services page's left menu (approved GUI mockup 2026-12-04, view
// "Services: menu a sinistra", pattern A): Overview, one entry per service
// with a status dot, and the model gateway's four sections. Pure, so the
// status -> dot mapping and the menu shape are unit-tested
// (`service-sections.test.ts`); the page only renders what this returns.

import type { SectionDot, SectionGroup } from '$lib/layout/section-nav';
import {
  CORE_SERVICES,
  serviceLabel,
  type ServiceRuntimeState,
  type ServicesRuntimeSnapshot,
} from '$lib/api/service_endpoints';
import type { ModelGatewayStatus } from '$lib/types/model-gateway';

/** Tone of the gateway status line (`describeStatus(gw).tone`). */
export type GatewayTone = 'up' | 'warn' | 'down' | 'unknown';

export const OVERVIEW_SECTION = 'overview';
export const GATEWAY_SECTIONS = {
  status: 'gateway',
  details: 'gateway-details',
  vscode: 'gateway-vscode',
  agents: 'gateway-agents',
} as const;

/** Menu id of a service entry (`svc-weaviate`, `svc-code_embed`). */
export function serviceSectionId(name: string): string {
  return `svc-${name}`;
}

/** The service a section id names, or null for a non-service section. */
export function serviceFromSection(id: string | null | undefined): string | null {
  return id && id.startsWith('svc-') ? id.slice(4) : null;
}

/**
 * The dot for one service, from the probe the snapshot carries:
 * running -> ok; a stuck container (zombie) or a service waiting for the
 * user's choice of where it runs -> warn; not answering -> error. `null`
 * when there is no state to judge (snapshot not loaded / service absent).
 */
export function serviceDot(svc: ServiceRuntimeState | null | undefined): SectionDot {
  if (!svc) return null;
  if (svc.zombie) return 'warn';
  if (svc.pending_choice) return 'warn';
  return svc.running ? 'ok' : 'error';
}

/** Short status word shown beside the service (pill text). */
export function serviceStatusWord(svc: ServiceRuntimeState | null | undefined): string {
  if (!svc) return 'unknown';
  if (svc.zombie) return 'stuck';
  if (svc.running) return 'running';
  return 'stopped';
}

/**
 * The gateway's dot from its status tone. A gateway that is not running is
 * grey (`off`), not red: it is an optional component, and stopping it is a
 * choice. `unknown` (not loaded, or the probe could not tell) shows no dot
 * rather than a guess.
 */
export function gatewayDot(tone: GatewayTone): SectionDot {
  switch (tone) {
    case 'up':
      return 'ok';
    case 'warn':
      return 'warn';
    case 'down':
      return 'off';
    default:
      return null;
  }
}

/**
 * Service names in menu order: the three core services always (so the
 * local_models entry, which also hosts the loaded-models card that reads the hub,
 * stays reachable before the snapshot arrives), then anything else the
 * snapshot lists.
 */
export function serviceNames(snapshot: ServicesRuntimeSnapshot | null): string[] {
  const names: string[] = [...CORE_SERVICES];
  for (const s of snapshot?.services ?? []) {
    if (!names.includes(s.name)) names.push(s.name);
  }
  return names;
}

export function findService(
  snapshot: ServicesRuntimeSnapshot | null,
  name: string,
): ServiceRuntimeState | null {
  return snapshot?.services.find((s) => s.name === name) ?? null;
}

const SERVICE_BLURBS: Record<string, string> = {
  weaviate: 'Vector database for the Knowledge Graph, the code graph and project docs.',
  local_models: 'Runs the local models for embeddings and KG summaries.',
  code_embed: 'Turns source code into vectors for the code graph.',
};

/** One plain sentence on what the service is for (empty for an unknown one). */
export function serviceBlurb(name: string): string {
  return SERVICE_BLURBS[name] ?? '';
}

const SERVICE_KEYWORDS: Record<string, string[]> = {
  weaviate: ['vector', 'database', 'schema', 'grpc', 'port', 'container'],
  local_models: ['models', 'embeddings', 'unload', 'memory', 'vram', 'container'],
  code_embed: ['code', 'embedding', 'codesage', 'container'],
};

export function buildServiceGroups(
  snapshot: ServicesRuntimeSnapshot | null,
  gatewayTone: GatewayTone,
  gateway: ModelGatewayStatus | null = null,
): SectionGroup[] {
  return [
    {
      label: 'Services',
      items: [
        {
          id: OVERVIEW_SECTION,
          label: 'Overview',
          keywords: ['start all', 'stop all', 'restart all', 'detect', 'runtime', 'podman', 'docker'],
        },
      ],
    },
    {
      label: 'Containers',
      items: serviceNames(snapshot).map((name) => ({
        id: serviceSectionId(name),
        label: serviceLabel(name),
        keywords: SERVICE_KEYWORDS[name] ?? ['container'],
        dot: serviceDot(findService(snapshot, name)),
      })),
    },
    {
      label: 'Model gateway',
      items: [
        {
          id: GATEWAY_SECTIONS.status,
          label: 'Status and controls',
          keywords: ['gateway', 'start', 'stop', 'diagnose', 'login', 'restart'],
          dot: gatewayDot(gatewayTone),
        },
        {
          id: GATEWAY_SECTIONS.details,
          label: 'Details',
          keywords: ['gateway', 'port', 'catalog', 'accounts', 'token', 'usage'],
          dot: gatewayDetailsDot(gateway),
        },
        {
          id: GATEWAY_SECTIONS.vscode,
          label: 'VS Code panel',
          keywords: ['gateway', 'vscode', 'settings.json', 'default model'],
        },
        {
          id: GATEWAY_SECTIONS.agents,
          label: 'Agents and routing guidance',
          keywords: ['gateway', 'agents', 'claude.md', 'routing', 'vendors'],
        },
      ],
    },
  ];
}

/** The three warnings the gateway's Details section shows (they were on
 *  the always-visible gateway card before the menu layout). One rule for
 *  the section's lines and for the menu dot. */
export interface GatewayDetailWarnings {
  /** A model family is served from the shipped fallback list. */
  catalogStatic: boolean;
  /** The Claude login is not `present`. */
  loginMissing: boolean;
  /** The token file is not `owner_only`. */
  tokenNotOwnerOnly: boolean;
}

export function gatewayDetailWarnings(gw: ModelGatewayStatus | null | undefined): GatewayDetailWarnings {
  const h = gw?.health;
  if (!h) return { catalogStatic: false, loginMissing: false, tokenNotOwnerOnly: false };
  return {
    catalogStatic: Object.values(h.catalog_source ?? {}).includes('static'),
    loginMissing: h.oauth_state !== 'present',
    tokenNotOwnerOnly: h.token_file_permissions !== 'owner_only',
  };
}

/** The Details entry's dot: `warn` while any of its warnings holds, so they
 *  are not one click away with nothing pointing at them (review M1). */
export function gatewayDetailsDot(gw: ModelGatewayStatus | null | undefined): SectionDot {
  const w = gatewayDetailWarnings(gw);
  return w.catalogStatic || w.loginMissing || w.tokenNotOwnerOnly ? 'warn' : null;
}

/** "3 services, 2 running, 1 needs attention" for the Overview header. */
export function overviewSummary(snapshot: ServicesRuntimeSnapshot | null): string {
  if (!snapshot) return 'Status not loaded yet.';
  const total = snapshot.services.length;
  const running = snapshot.services.filter((s) => s.running && !s.zombie).length;
  const attention = snapshot.services.filter((s) => serviceDot(s) !== 'ok').length;
  const parts = [`${total} service${total === 1 ? '' : 's'}`, `${running} running`];
  if (attention > 0) parts.push(`${attention} need${attention === 1 ? 's' : ''} attention`);
  return parts.join(', ');
}
