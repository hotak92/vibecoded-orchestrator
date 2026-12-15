// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import type { ServiceRuntimeState, ServicesRuntimeSnapshot } from '$lib/api/service_endpoints';
import {
  buildServiceGroups,
  gatewayDetailsDot,
  gatewayDetailWarnings,
  findService,
  gatewayDot,
  overviewSummary,
  serviceBlurb,
  serviceDot,
  serviceFromSection,
  serviceNames,
  serviceSectionId,
  serviceStatusWord,
} from './service-sections';

function svc(name: string, over: Partial<ServiceRuntimeState> = {}): ServiceRuntimeState {
  return {
    name,
    running: true,
    port: 1,
    url: 'http://localhost:1',
    externally_managed: false,
    mode: 'vco_managed',
    endpoint: null,
    container_name: `vct-${name}`,
    ...over,
  } as ServiceRuntimeState;
}

function snap(services: ServiceRuntimeState[]): ServicesRuntimeSnapshot {
  return { services, runtime: 'podman', needs_podman_machine_start: false, endpoints_missing: false };
}

describe('serviceDot', () => {
  it('running -> ok, stopped -> error', () => {
    expect(serviceDot(svc('weaviate'))).toBe('ok');
    expect(serviceDot(svc('weaviate', { running: false }))).toBe('error');
  });
  it('a stuck container or a pending choice -> warn, even when the probe says down', () => {
    expect(serviceDot(svc('local_models', { running: false, zombie: true }))).toBe('warn');
    expect(serviceDot(svc('local_models', { running: true, pending_choice: true }))).toBe('warn');
  });
  it('no state -> no dot (never a guessed colour)', () => {
    expect(serviceDot(null)).toBeNull();
    expect(serviceDot(undefined)).toBeNull();
  });
});

describe('serviceStatusWord', () => {
  it('names the state', () => {
    expect(serviceStatusWord(svc('a'))).toBe('running');
    expect(serviceStatusWord(svc('a', { running: false }))).toBe('stopped');
    expect(serviceStatusWord(svc('a', { running: false, zombie: true }))).toBe('stuck');
    expect(serviceStatusWord(null)).toBe('unknown');
  });
});

describe('gatewayDot', () => {
  it('maps the four tones; a stopped gateway is grey, not red; unknown shows nothing', () => {
    expect(gatewayDot('up')).toBe('ok');
    expect(gatewayDot('warn')).toBe('warn');
    expect(gatewayDot('down')).toBe('off');
    expect(gatewayDot('unknown')).toBeNull();
  });
});

describe('section ids', () => {
  it('round-trips a service name', () => {
    expect(serviceFromSection(serviceSectionId('code_embed'))).toBe('code_embed');
    expect(serviceFromSection('overview')).toBeNull();
    expect(serviceFromSection(null)).toBeNull();
  });
});

describe('serviceNames / findService', () => {
  it('lists the three core services before the snapshot arrives', () => {
    expect(serviceNames(null)).toEqual(['weaviate', 'local_models', 'code_embed']);
  });
  it('appends anything else the snapshot lists, without duplicates', () => {
    expect(serviceNames(snap([svc('local_models'), svc('extra')]))).toEqual(['weaviate', 'local_models', 'code_embed', 'extra']);
  });
  it('finds a service by name', () => {
    const s = snap([svc('local_models', { port: 11435 })]);
    expect(findService(s, 'local_models')?.port).toBe(11435);
    expect(findService(s, 'weaviate')).toBeNull();
    expect(findService(null, 'weaviate')).toBeNull();
  });
});

describe('buildServiceGroups', () => {
  it('has Overview, one entry per service with its dot, and the four gateway sections', () => {
    const groups = buildServiceGroups(
      snap([svc('weaviate'), svc('local_models', { running: false }), svc('code_embed', { zombie: true, running: false })]),
      'down',
    );
    expect(groups.map((g) => g.label)).toEqual(['Services', 'Containers', 'Model gateway']);
    expect(groups[0].items.map((i) => i.id)).toEqual(['overview']);
    expect(groups[1].items.map((i) => [i.id, i.label, i.dot])).toEqual([
      ['svc-weaviate', 'Weaviate', 'ok'],
      ['svc-local_models', 'Local models', 'error'],
      ['svc-code_embed', 'Code embedding', 'warn'],
    ]);
    expect(groups[2].items.map((i) => i.id)).toEqual([
      'gateway',
      'gateway-details',
      'gateway-vscode',
      'gateway-agents',
    ]);
    expect(groups[2].items[0].dot).toBe('off');
  });
  it('services without state carry no dot', () => {
    const groups = buildServiceGroups(null, 'unknown');
    expect(groups[1].items.every((i) => i.dot === null)).toBe(true);
    expect(groups[2].items[0].dot).toBeNull();
  });
});

describe('overviewSummary', () => {
  it('counts services, running and needing attention', () => {
    expect(overviewSummary(snap([svc('a'), svc('b'), svc('c', { zombie: true, running: false })]))).toBe(
      '3 services, 2 running, 1 needs attention',
    );
    expect(overviewSummary(snap([svc('a')]))).toBe('1 service, 1 running');
    expect(overviewSummary(snap([svc('a', { running: false }), svc('b', { running: false })]))).toBe(
      '2 services, 0 running, 2 need attention',
    );
  });
  it('says when nothing is loaded', () => {
    expect(overviewSummary(null)).toBe('Status not loaded yet.');
  });
});

describe('serviceBlurb', () => {
  it('describes the core services and stays empty for an unknown one', () => {
    expect(serviceBlurb('weaviate')).toMatch(/Vector database/);
    expect(serviceBlurb('code_embed')).toMatch(/source code/);
    expect(serviceBlurb('something_else')).toBe('');
  });
});

describe('gateway Details warnings (M1)', () => {
  const health = {
    ok: true,
    service: 'vct-model-gateway',
    version: '0.2.92',
    port: 11436,
    host: '127.0.0.1',
    catalog_source: { claude: 'live' },
    context_table_source: 'export',
    context_table_path: null,
    oauth_present: true,
    oauth_state: 'present',
    oauth_expires_in_s: null,
    vendors: [],
    vendor_keys_cached: [],
    token_file_permissions: 'owner_only',
  };
  const gw = (h: Partial<typeof health> | null) =>
    ({ health: h === null ? null : { ...health, ...h } }) as unknown as Parameters<typeof gatewayDetailsDot>[0];
  it('no dot when nothing is wrong or the gateway is not answering', () => {
    expect(gatewayDetailsDot(gw({}))).toBeNull();
    expect(gatewayDetailsDot(gw(null))).toBeNull();
    expect(gatewayDetailsDot(null)).toBeNull();
  });
  it('warn dot for each of the three warnings', () => {
    expect(gatewayDetailsDot(gw({ catalog_source: { claude: 'static' } }))).toBe('warn');
    expect(gatewayDetailsDot(gw({ oauth_state: 'expired' }))).toBe('warn');
    expect(gatewayDetailsDot(gw({ token_file_permissions: 'broader' }))).toBe('warn');
    expect(gatewayDetailWarnings(gw({ token_file_permissions: 'broader' }))).toEqual({
      catalogStatic: false,
      loginMissing: false,
      tokenNotOwnerOnly: true,
    });
  });
  it('the menu carries the dot on the Details entry', () => {
    const groups = buildServiceGroups(null, 'up', gw({ oauth_state: 'absent' }));
    expect(groups[2].items.find((i) => i.id === 'gateway-details')?.dot).toBe('warn');
  });
});
