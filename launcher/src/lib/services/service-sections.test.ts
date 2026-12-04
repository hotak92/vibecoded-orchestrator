// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import type { ServiceRuntimeState, ServicesRuntimeSnapshot } from '$lib/api/service_endpoints';
import {
  buildServiceGroups,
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
    expect(serviceDot(svc('ollama', { running: false, zombie: true }))).toBe('warn');
    expect(serviceDot(svc('ollama', { running: true, pending_choice: true }))).toBe('warn');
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
    expect(serviceNames(null)).toEqual(['weaviate', 'ollama', 'code_embed']);
  });
  it('appends anything else the snapshot lists, without duplicates', () => {
    expect(serviceNames(snap([svc('ollama'), svc('extra')]))).toEqual(['weaviate', 'ollama', 'code_embed', 'extra']);
  });
  it('finds a service by name', () => {
    const s = snap([svc('ollama', { port: 11435 })]);
    expect(findService(s, 'ollama')?.port).toBe(11435);
    expect(findService(s, 'weaviate')).toBeNull();
    expect(findService(null, 'weaviate')).toBeNull();
  });
});

describe('buildServiceGroups', () => {
  it('has Overview, one entry per service with its dot, and the four gateway sections', () => {
    const groups = buildServiceGroups(
      snap([svc('weaviate'), svc('ollama', { running: false }), svc('code_embed', { zombie: true, running: false })]),
      'down',
    );
    expect(groups.map((g) => g.label)).toEqual(['Services', 'Containers', 'Model gateway']);
    expect(groups[0].items.map((i) => i.id)).toEqual(['overview']);
    expect(groups[1].items.map((i) => [i.id, i.label, i.dot])).toEqual([
      ['svc-weaviate', 'Weaviate', 'ok'],
      ['svc-ollama', 'Ollama', 'error'],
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
