// SPDX-License-Identifier: AGPL-3.0-or-later
//
// v0.2.97 (service endpoints SSOT) — wiring pins for the Services page and
// the adoption dialog. `$lib/api/service_endpoints.test.ts` pins every
// decision against the pure functions; this file pins the half a pure test
// cannot see: that the markup RENDERS those functions' output (the mode
// badge, the service's actions, the dialog's verbs) — parsed with the Svelte
// compiler, so a name in a comment does not satisfy it (same technique as
// `lib/module-health.wiring.test.ts`). It does not prove a DOM paints them:
// `vitest.config.ts` has no component runner.
//
// GUI redesign 2026-12-04: the page became a left-menu layout and its parts
// moved into `$lib/services/` — one section per service (the former table
// row, `ServiceSection.svelte`), the Overview, and the two confirmation
// dialogs. The pins follow the markup to where it now lives.

import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parse } from 'svelte/compiler';
import { describe, expect, it } from 'vitest';
import { CORE_SERVICES } from '$lib/api/service_endpoints';
import { serviceFromSection, serviceNames, serviceSectionId } from '$lib/services/service-sections';

type Node = Record<string, unknown>;

const here = dirname(fileURLToPath(import.meta.url));
const load = (rel: string) =>
  parse(readFileSync(resolve(here, rel), 'utf8'), { modern: true }) as unknown as Node;
const PAGE = load('+page.svelte');
const SECTION = load('../../lib/services/ServiceSection.svelte');
const OVERVIEW = load('../../lib/services/ServicesOverview.svelte');
const HAND = load('../../lib/services/HandToVcoDialog.svelte');
const MOVE = load('../../lib/services/MoveServiceDialog.svelte');
const DETAILS = load('../../lib/services/GatewayDetailsSection.svelte');
const DIALOG = load('../../lib/components/ExternalServicesDialog.svelte');

function* walk(node: unknown): Generator<Node> {
  if (node === null || typeof node !== 'object') return;
  if (Array.isArray(node)) {
    for (const child of node) yield* walk(child);
    return;
  }
  const obj = node as Node;
  if (typeof obj.type === 'string') yield obj;
  for (const [k, v] of Object.entries(obj)) {
    if (k === 'parent' || k === 'loc') continue;
    yield* walk(v);
  }
}

const isIdent = (n: unknown, name: string) =>
  (n as Node | undefined)?.type === 'Identifier' && (n as Node).name === name;

function calls(root: unknown, name: string): Node[] {
  return [...walk(root)].filter((n) => n.type === 'CallExpression' && isIdent(n.callee, name));
}

/** Text the markup renders (Text nodes — comments are not Text). */
function renderedText(root: Node): string {
  return [...walk(root.fragment)]
    .filter((n) => n.type === 'Text')
    .map((n) => String(n.data))
    .join(' ');
}

/** The component element named `name` in a fragment. */
function component(root: unknown, name: string): Node | undefined {
  return [...walk(root)].find((n) => n.type === 'Component' && n.name === name);
}

describe('Services page wiring', () => {
  it('each service section is fed the snapshot row of the service its menu entry names', () => {
    const section = component(PAGE.fragment, 'ServiceSection');
    expect(section, '<ServiceSection> in the page').toBeDefined();
    const serviceAttr = (section!.attributes as Node[]).find((a) => a.name === 'service');
    const find = calls(serviceAttr, 'findService');
    expect(find.length).toBe(1);
    expect(isIdent((find[0].arguments as Node[])[0], 'snapshot')).toBe(true);
  });

  it('the section renders the badge from modeBadge(svc), the Overview one per snapshot service', () => {
    const badge = calls(SECTION.fragment, 'modeBadge');
    expect(badge.length).toBe(1);
    expect(isIdent((badge[0].arguments as Node[])[0], 'svc')).toBe(true);
    const each = [...walk(OVERVIEW.fragment)].find(
      (n) => n.type === 'EachBlock' && JSON.stringify(n.expression).includes('"services"'),
    );
    expect(each, 'an {#each snapshot.services as svc} in the Overview').toBeDefined();
    expect(calls(each, 'modeBadge').length).toBe(1);
  });

  it('renders the service’s buttons from serviceActions(svc) — the only source of service actions', () => {
    const acts = calls(SECTION.fragment, 'serviceActions');
    expect(acts.length).toBe(1);
    expect(isIdent((acts[0].arguments as Node[])[0], 'svc')).toBe(true);
    const inner = [...walk(SECTION.fragment)].find(
      (n) => n.type === 'EachBlock' && calls(n.expression, 'serviceActions').length === 1,
    );
    expect(inner, '{#each serviceActions(svc) as action}').toBeDefined();
    // The button dispatches through onRowAction(svc, action) — the page's
    // handler, passed down as the prop of that name.
    expect(calls(inner, 'onRowAction').length).toBe(1);
    const section = component(PAGE.fragment, 'ServiceSection')!;
    expect((section.attributes as Node[]).some((a) => a.name === 'onRowAction')).toBe(true);
  });

  it('never renders "Refuse" or "Reset adoption"', () => {
    for (const ast of [PAGE, SECTION, OVERVIEW, HAND]) {
      const text = renderedText(ast).toLowerCase();
      expect(text).not.toContain('refuse');
      expect(text).not.toContain('reset adoption');
    }
    expect(calls((PAGE.instance as Node).content, 'invoke').map((c) => (c.arguments as Node[])[0]?.value)).not.toContain(
      'services_reset_adoption',
    );
  });

  it('"Let VCO manage it" runs the hand_to_vco verb from the confirmation', () => {
    const verbs = calls((HAND.instance as Node).content, 'runEndpointAction');
    const hand = verbs.find((c) =>
      [...walk(c.arguments)].some((n) => n.type === 'Literal' && n.value === 'hand_to_vco'),
    );
    expect(hand, 'runEndpointAction({ action: "hand_to_vco", … })').toBeDefined();
    expect(component(PAGE.fragment, 'HandToVcoDialog'), 'the page mounts the confirmation').toBeDefined();
  });
});

describe('Move to another port wiring (R7b F22)', () => {
  it('the section renders moveOffer(svc), and the button only for kind "move"', () => {
    const offers = calls(SECTION.fragment, 'moveOffer');
    expect(offers.length).toBe(1);
    expect(isIdent((offers[0].arguments as Node[])[0], 'svc')).toBe(true);
    // The button that opens the dialog sits under an {#if move.kind === 'move'}.
    const guarded = [...walk(SECTION.fragment)].find(
      (n) =>
        n.type === 'IfBlock' &&
        [...walk(n.test)].some((t) => t.type === 'Literal' && t.value === 'move') &&
        calls((n as Node).consequent, 'openMove').length === 1,
    );
    expect(guarded, "{#if move.kind === 'move'} … openMove(…)").toBeDefined();
  });

  it('the dialog sends moveRequest(…) through moveService, then refreshes', () => {
    const script = (MOVE.instance as Node).content;
    const sends = calls(script, 'moveService');
    expect(sends.length).toBe(1);
    expect(calls(sends[0], 'moveRequest').length).toBe(1);
    const confirm = [...walk(script)].find(
      (n) => n.type === 'FunctionDeclaration' && isIdent(n.id, 'confirmMove'),
    );
    expect(confirm && calls(confirm, 'refresh').length).toBe(1);
    // …and `refresh` is the page's status re-read.
    const dialog = component(PAGE.fragment, 'MoveServiceDialog')!;
    expect(dialog, 'the page mounts the move dialog').toBeDefined();
    expect((dialog.attributes as Node[]).some((a) => a.type === 'Attribute' && a.name === 'refresh')).toBe(true);
  });
});

describe('Adoption dialog wiring', () => {
  it('"Use this one" sends adoptActionFor(service, c); "Run VCO’s own copy" sends vcoCopyAction', () => {
    const runs = calls(DIALOG.fragment, 'run');
    const argCallees = runs.map((r) => ((r.arguments as Node[])[1] as Node)?.callee as Node);
    expect(argCallees.some((c) => isIdent(c, 'adoptActionFor'))).toBe(true);
    expect(argCallees.some((c) => isIdent(c, 'vcoCopyAction'))).toBe(true);
    // The verb goes to the rows' one writer.
    expect(calls((DIALOG.instance as Node).content, 'runEndpointAction').length).toBe(1);
  });

  it('listens for the boot event and opens only for pending choices', () => {
    const listens = calls((DIALOG.instance as Node).content, 'listen').filter(
      (c) => ((c.arguments as Node[])[0] as Node)?.value === 'vct-external-services-detected',
    );
    expect(listens.length).toBe(1);
    expect(calls(listens[0], 'pendingServices').length).toBe(1);
  });

  it('offers no refuse/reset choice', () => {
    const text = renderedText(DIALOG).toLowerCase();
    expect(text).not.toContain('refuse');
    expect(text).not.toContain('reset');
  });
});

describe('Gateway upstream-wait wiring (v0.2.105)', () => {
  it('derives the line from describeUpstreamInFlight(gw) and renders its text + tone', () => {
    const script = (DETAILS.instance as Node).content;
    const derive = calls(script, 'describeUpstreamInFlight');
    expect(derive.length).toBe(1);
    expect(isIdent((derive[0].arguments as Node[])[0], 'gw')).toBe(true);
    // The markup renders gwUpstreamWait.text under an {#if gwUpstreamWait}.
    const guarded = [...walk(DETAILS.fragment)].find(
      (n) => n.type === 'IfBlock' && isIdent(n.test, 'gwUpstreamWait'),
    );
    expect(guarded, '{#if gwUpstreamWait}').toBeDefined();
    const members = [...walk((guarded as Node).consequent)].filter(
      (n) => n.type === 'MemberExpression' && isIdent(n.object, 'gwUpstreamWait'),
    );
    const props = members.map((m) => ((m.property as Node).name as string));
    expect(props).toContain('text');
    expect(props).toContain('tone');
  });
});

describe('Services page per-service extras (v0.2.111 M2)', () => {
  /** The literal `name === '<x>'` of the {#if} branch that renders `child`. */
  function branchServiceFor(child: string): unknown {
    const block = [...walk(PAGE.fragment)].find(
      (n) => n.type === 'IfBlock' && component(n.consequent, child) !== undefined
        && (n.test as Node | undefined)?.type === 'BinaryExpression'
        && isIdent((n.test as Node).left, 'name'),
    );
    expect(block, `an {#if name === …} branch rendering <${child}>`).toBeDefined();
    return ((block!.test as Node).right as Node).value;
  }

  it('renders the models card in a section the menu really has (a snapshot service name)', () => {
    const names = serviceNames(null);
    const svc = branchServiceFor('OllamaModelsCard');
    expect(names).toContain(svc);
    expect(svc).toBe(CORE_SERVICES[1]);
    expect(serviceFromSection(serviceSectionId(String(svc)))).toBe(svc);
  });
});

describe('Local models: backend and GPU verdict (v0.2.111 PN-6)', () => {
  const SECTION_SRC = readFileSync(resolve(here, '../../lib/services/ServiceSection.svelte'), 'utf8');

  it('the page reads the cached verdict through getLocalModelsGpuVerdict and hands it to the section', () => {
    const get = calls((PAGE.instance as Node).content, 'getLocalModelsGpuVerdict');
    expect(get.length).toBe(1);
    // Read once on mount — the verdict is a cached file, never polled or probed here.
    const refresh = (PAGE.instance as Node).content;
    expect(calls(refresh, 'getServicesStatus').length).toBeGreaterThan(0);
    const poller = [...walk(refresh)].filter(
      (n) => n.type === 'CallExpression' && isIdent(n.callee, 'pollWhileActive'),
    );
    expect(poller.length).toBe(1);
    expect(JSON.stringify(poller[0].arguments)).not.toContain('refreshGpuVerdict');
    const section = component(PAGE.fragment, 'ServiceSection')!;
    expect((section.attributes as Node[]).some((a) => a.name === 'gpuVerdict')).toBe(true);
  });

  it('the section renders backendLabel and gpuVerdictLine, for local models only', () => {
    expect(calls(SECTION.fragment, 'backendLabel').length).toBe(1);
    expect(calls(SECTION.fragment, 'gpuVerdictLine').length).toBe(1);
    expect(SECTION_SRC).toMatch(/name === 'local_models' \? backendLabel\(svc\.endpoint\)/);
    expect(SECTION_SRC).toMatch(/name === 'local_models' \? gpuVerdictLine\(gpuVerdict\)/);
    // The whole row is conditional: no backend and no verdict = no row.
    expect(renderedText(SECTION)).toContain('Backend and GPU');
    expect(SECTION_SRC).toMatch(/\{#if backend \|\| gpu\}/);
  });

  it('the verdict pill takes its tone from the line (ok / warn / neutral-as-down)', () => {
    expect(SECTION_SRC).toMatch(
      /class="status \{gpu\.tone === 'ok' \? 'up' : gpu\.tone === 'warn' \? 'warn' : 'down'\}"/,
    );
    expect(SECTION_SRC).toMatch(/data-testid="local-models-gpu-verdict-\{gpu\.tone\}"/);
  });
});

describe('Services page lifecycle (review M10)', () => {
  const src = readFileSync(resolve(here, '+page.svelte'), 'utf8');
  const mount = /onMount\(async \(\) => \{([\s\S]*?)\n {2}\}\);/.exec(src)?.[1] ?? '';
  it('starts the poller only if the page is still mounted after the slow awaits', () => {
    const guard = mount.indexOf('if (destroyed) return;');
    expect(guard).toBeGreaterThan(mount.indexOf('await gateway.refreshVSCodeTargets();'));
    expect(guard).toBeLessThan(mount.indexOf('pollWhileActive('));
  });
  it('drops a listener that resolved after the page was left', () => {
    expect(mount).toContain('if (destroyed) unlisten();');
    expect(src).toMatch(/onDestroy\(\(\) => \{\s*destroyed = true;/);
  });
});

describe('Services page: a running start shows the two-line progress display', () => {
  it('feeds ProgressLines the step, the live wrapper line and the start time of the folded stream', () => {
    const lines = component(PAGE.fragment, 'ProgressLines');
    expect(lines, '<ProgressLines> in the page').toBeDefined();
    const attr = (name: string) =>
      JSON.stringify((lines!.attributes as Node[]).find((a) => a.name === name) ?? null);
    expect(attr('line1')).toContain('"message"');
    expect(attr('line2')).toContain('"liveLine"');
    expect(attr('startedAtMs')).toContain('"startedAtMs"');
    // No bar: a start has no total, so none is passed.
    expect(attr('total')).toBe('null');
    expect(attr('done')).toBe('null');
  });

  it('folds every lifecycle event through foldLifecycle', () => {
    expect(calls(PAGE.instance, 'foldLifecycle').length).toBe(1);
  });
});
