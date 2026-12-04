// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, it, expect } from 'vitest';
import { summarizeServiceHealth } from './service-health';
import type { ServiceRuntimeState, ServicesRuntimeSnapshot } from './api/service_endpoints';

function svc(name: string, running: boolean, extra: Partial<ServiceRuntimeState> = {}): ServiceRuntimeState {
  return {
    name,
    running,
    port: 1,
    url: 'http://127.0.0.1:1',
    externally_managed: false,
    mode: 'vco_managed' as ServiceRuntimeState['mode'],
    endpoint: null,
    container_name: null,
    ...extra,
  };
}

function snap(services: ServiceRuntimeState[], extra: Partial<ServicesRuntimeSnapshot> = {}): ServicesRuntimeSnapshot {
  return { services, runtime: 'docker', needs_podman_machine_start: false, endpoints_missing: false, ...extra };
}

describe('summarizeServiceHealth', () => {
  it('says nothing without a snapshot', () => {
    expect(summarizeServiceHealth(null)).toBeNull();
    expect(summarizeServiceHealth(undefined)).toBeNull();
  });

  it('says nothing when there is no core service row', () => {
    expect(summarizeServiceHealth(snap([svc('model_gateway', true, { mode: null })]))).toBeNull();
  });

  it('is All good only when every core service runs and nothing is missing', () => {
    const h = summarizeServiceHealth(snap([svc('weaviate', true), svc('ollama', true), svc('code_embed', true)]));
    expect(h).toEqual({ tone: 'ok', label: 'All good', detail: '3 services running' });
  });

  it('ignores the non-endpoint gateway row in the count', () => {
    const h = summarizeServiceHealth(snap([svc('weaviate', true), svc('model_gateway', false, { mode: null })]));
    expect(h?.tone).toBe('ok');
    expect(h?.detail).toBe('1 service running');
  });

  it('warns when a core service is down', () => {
    const h = summarizeServiceHealth(snap([svc('weaviate', true), svc('ollama', false)]));
    expect(h).toEqual({ tone: 'warn', label: 'Needs attention', detail: '1 of 2 services running' });
  });

  it('counts a zombie as not running', () => {
    expect(summarizeServiceHealth(snap([svc('weaviate', true, { zombie: true })]))?.tone).toBe('warn');
  });

  it('warns without a container engine, when setup is unfinished, or when degraded', () => {
    expect(summarizeServiceHealth(snap([svc('weaviate', true)], { runtime: null }))?.label).toBe('No container engine');
    expect(summarizeServiceHealth(snap([svc('weaviate', true)], { endpoints_missing: true }))?.label).toBe('Setup not finished');
    expect(summarizeServiceHealth(snap([svc('weaviate', true)], { degraded: true }))?.label).toBe('Needs attention');
  });
});
