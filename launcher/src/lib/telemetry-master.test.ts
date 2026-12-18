// SPDX-License-Identifier: AGPL-3.0-or-later
//
// v0.2.111: the telemetry master switch from the GUI. The helpers (command,
// copy, notice rule), their wiring into both pages, and the wire shape. The
// component itself is mounted in preferences/TelemetryMasterSwitch.test.ts;
// the pages are too large to mount here, so their wiring is checked on the
// real Svelte AST (svelte/compiler), as kg-primary-shared.test.ts does.

import { describe, it, expect, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parse } from 'svelte/compiler';
import { walk, isIdent, registeredCommands, rustStructFields, tsInterfaceFields } from './test-support/wiring-ast';
import { sourceFile } from './test-support/source-census';
import type { TelemetryMaster } from '$lib/types/project-state';

const { invoke } = vi.hoisted(() => ({ invoke: vi.fn() }));
vi.mock('$lib/tauri', () => ({ invoke }));

const { masterChangedMessage, RL_UPLOAD_CONTENTS, setTelemetryMaster, turnedOffByEnvironment, uploadBlockedByMaster } =
  await import('./telemetry-master');

const here = dirname(fileURLToPath(import.meta.url));
type Node = Record<string, unknown>;

const read = (rel: string) => readFileSync(resolve(here, rel), 'utf8');
const svelte = (rel: string) => parse(read(rel), { modern: true }) as unknown as Node;
const PREFS = svelte('../routes/preferences/+page.svelte');
const TELEMETRY = svelte('../routes/telemetry/+page.svelte');

const off: TelemetryMaster = { on: false, source: 'env_file', env_file: '/opt/vco/.env' };
const on: TelemetryMaster = { ...off, on: true };

function components(root: Node, name: string): Node[] {
  return [...walk(root.fragment)].filter((n) => n.type === 'Component' && n.name === name);
}
function attribute(component: Node, name: string): Node | undefined {
  return (component.attributes as Node[]).find((a) => a.name === name);
}
function mentions(node: unknown, ident: string): boolean {
  return [...walk(node)].some((n) => isIdent(n, ident));
}
function fn(root: Node, name: string): Node {
  const found = [...walk((root.instance as Node).content)].find(
    (n) => n.type === 'FunctionDeclaration' && isIdent(n.id, name),
  );
  expect(found, `function ${name}`).toBeTruthy();
  return found!;
}
function callsOf(node: unknown, callee: string): Node[] {
  return [...walk(node)].filter((n) => n.type === 'CallExpression' && isIdent(n.callee, callee));
}

describe('telemetry master helpers', () => {
  it('setTelemetryMaster calls the registered launcher command', async () => {
    invoke.mockResolvedValue(on);
    await expect(setTelemetryMaster(true)).resolves.toEqual(on);
    expect(invoke).toHaveBeenCalledWith('telemetry_set_master', { on: true });
    const lib = sourceFile('lib.rs', read('../../src-tauri/src/lib.rs'), 'rust');
    expect(registeredCommands(lib)).toContain('telemetry_set_master');
  });

  it('the notice shows exactly when an upload is allowed and the master is off', () => {
    expect(uploadBlockedByMaster(true, off)).toBe(true);
    expect(uploadBlockedByMaster(true, on)).toBe(false);
    expect(uploadBlockedByMaster(false, off)).toBe(false);
    expect(uploadBlockedByMaster(true, null)).toBe(false); // unknown: the error shows instead
  });

  it('the toast says what happens, including that queued events are not sent', () => {
    expect(masterChangedMessage(on)).toContain('uploaded after each Claude reply');
    expect(masterChangedMessage(off)).toContain('nothing is uploaded');
    expect(masterChangedMessage(off)).toContain('unsent');
  });

  it('an explicit off in the shell is named only while the .env turns telemetry on', () => {
    expect(turnedOffByEnvironment(on, 'VCT_TELEMETRY')).toContain('turned off by your shell environment (VCT_TELEMETRY)');
    expect(turnedOffByEnvironment(off, 'VCT_TELEMETRY')).toBeNull(); // the off banner says it already
    expect(turnedOffByEnvironment(on, null)).toBeNull();
    expect(turnedOffByEnvironment(null, 'VCT_TELEMETRY')).toBeNull();
  });

  it('the upload consent text names everything an upload carries', () => {
    for (const item of [
      'query embedding', 'titles, embeddings and scores', 'query length', 'project name',
      'session / task ids', 'cited titles', 'answer-chunk embeddings', 'unsalted hash of each answer chunk',
      'keyed hash of a hardware identifier', 'OS / Python / VCO versions',
      'Query and answer text are never uploaded', 'code searches are never uploaded',
    ]) {
      expect(RL_UPLOAD_CONTENTS).toContain(item);
    }
  });

  it('the TS wire shape mirrors the Rust structs', () => {
    const ts = sourceFile('project-state.ts', read('types/project-state.ts'), 'ts');
    const bridge = sourceFile('vco_lib_bridge.rs', read('../../src-tauri/src/services/vco_lib_bridge.rs'), 'rust');
    const cmd = sourceFile('telemetry_cmd.rs', read('../../src-tauri/src/commands/telemetry_cmd.rs'), 'rust');
    expect(tsInterfaceFields(ts.text, 'TelemetryMaster').sort()).toEqual(
      rustStructFields(bridge.text, 'TelemetryMaster').sort(),
    );
    expect(tsInterfaceFields(ts.text, 'TelemetryStatus').sort()).toEqual(
      rustStructFields(cmd.text, 'TelemetryStatus').sort(),
    );
  });
});

describe('Preferences wiring', () => {
  it('both upload toggles sit inside the master switch, bound to the one shared state', () => {
    const mounts = components(PREFS, 'TelemetryMasterSwitch');
    expect(mounts).toHaveLength(2); // Privacy + Local data collection
    for (const m of mounts) {
      const bind = attribute(m, 'master');
      expect(bind?.type).toBe('BindDirective');
      expect(isIdent(bind!.expression, 'telemetryMaster')).toBe(true);
      expect(mentions(attribute(m, 'uploadOn'), 'rlUploadConsent')).toBe(true);
      expect(mentions(attribute(m, 'masterError'), 'telemetryMasterError')).toBe(true);
      expect(mentions(attribute(m, 'environmentOff'), 'telemetryEnvironmentOff')).toBe(true);
      // The upload toggle itself is the switch's child (the notice renders under it).
      expect(callsOf(m.fragment, 'toggleRlUploadConsent')).toHaveLength(1);
    }
  });

  it('the state is loaded from telemetry_status', () => {
    const load = fn(PREFS, 'loadRlUploadConsent');
    const assigned = [...walk(load)]
      .filter((n) => n.type === 'AssignmentExpression')
      .map((n) => n.left as Node);
    expect(assigned.some((l) => isIdent(l, 'telemetryMaster'))).toBe(true);
    expect(assigned.some((l) => isIdent(l, 'telemetryMasterError'))).toBe(true);
    expect(assigned.some((l) => isIdent(l, 'telemetryEnvironmentOff'))).toBe(true);
  });
});

describe('Telemetry page wiring', () => {
  it('the off banner and the Consent switch both change the master through the one helper', () => {
    const setMaster = fn(TELEMETRY, 'setMaster');
    expect(callsOf(setMaster, 'setTelemetryMaster')).toHaveLength(1);
    // The banner's button turns it on; the Consent row's Switch sets either way.
    const banner = [...walk(TELEMETRY.fragment)].find(
      (n) => n.type === 'RegularElement' && n.name === 'div' &&
        (n.attributes as Node[]).some(
          (a) => a.name === 'data-testid' && [...walk(a.value)].some((t) => t.type === 'Text' && t.data === 'telemetry-off-banner'),
        ),
    );
    expect(banner, 'the off banner').toBeTruthy();
    const bannerCalls = callsOf(banner, 'setMaster');
    expect(bannerCalls).toHaveLength(1);
    expect((bannerCalls[0].arguments as Node[])[0]).toMatchObject({ type: 'Literal', value: true });
    const switches = components(TELEMETRY, 'Switch').filter((s) => callsOf(attribute(s, 'onChange'), 'setMaster').length === 1);
    expect(switches).toHaveLength(1);
  });

  it('the page names a shell environment that turns telemetry off', () => {
    const banner = [...walk(TELEMETRY.fragment)].find(
      (n) => n.type === 'RegularElement' && n.name === 'div' &&
        (n.attributes as Node[]).some(
          (a) => a.name === 'data-testid' &&
            [...walk(a.value)].some((t) => t.type === 'Text' && t.data === 'telemetry-environment-off-banner'),
        ),
    );
    expect(banner, 'the environment-off banner').toBeTruthy();
    expect(callsOf(banner, 'turnedOffByEnvironment')).toHaveLength(1);
  });

  it('the page reads the master from the status, never from an env flag', () => {
    expect([...walk(TELEMETRY.fragment)].some((n) => n.type === 'Identifier' && n.name === 'disabled_via_env')).toBe(false);
    expect([...walk(TELEMETRY.fragment)].some((n) => n.type === 'MemberExpression' && isIdent(n.property, 'master'))).toBe(true);
  });
});
