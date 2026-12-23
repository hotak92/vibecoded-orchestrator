// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { parse } from 'svelte/compiler';
import {
  RL_OPT_IN_EXPLAINER,
  RL_RERANKER_MODULE_ID,
  rlAutoEnableToast,
  rlDefaultLine,
  rlOptInExplainer,
  rlScoringSwitchView,
} from './rl-scoring-default';
import { renderSvelte } from './test-support/svelte-ssr';

// The shipped lock lives in ONE place: vco_lib/rl_scoring_lock.toml. The GUI
// never holds a copy; this test reads the same file to build realistic input.
const LOCK_TOML = readFileSync(
  fileURLToPath(new URL('../../../vco_lib/rl_scoring_lock.toml', import.meta.url)),
  'utf8',
);
const SHIPPED_REASON = /^reason\s*=\s*"([^"]+)"/m.exec(LOCK_TOML)![1];

describe('RL-Scored Retrieval switch view (W5R-02: render the truth)', () => {
  it('the shipped table is unlocked, opt-in (owner 2026-11-12); the old reason is kept', () => {
    expect(/^locked\s*=\s*false\s*$/m.test(LOCK_TOML)).toBe(true);
    expect(LOCK_TOML).toMatch(/2026-11-12/);
    expect(SHIPPED_REASON).toMatch(/until the model is trained/);
  });

  it('the opt-in explainer says what turning it on does (RL module only)', () => {
    expect(rlOptInExplainer(RL_RERANKER_MODULE_ID)).toBe(RL_OPT_IN_EXPLAINER);
    expect(rlOptInExplainer('vct-coordination')).toBeNull();
    expect(RL_OPT_IN_EXPLAINER).toMatch(/Off by default/);
    expect(RL_OPT_IN_EXPLAINER).toMatch(/this project's own citations/);
    expect(RL_OPT_IN_EXPLAINER).toMatch(/beats plain search on its own check/);
    expect(RL_OPT_IN_EXPLAINER).toMatch(/turn it off any time/);
    expect(rlAutoEnableToast(512, 500)).toMatch(/512\/500 .*off until you turn it on for a project/);
  });

  it('locked: never checked, even with a stored host-wide ON', () => {
    const v = rlScoringSwitchView(true, SHIPPED_REASON);
    expect(v.checked).toBe(false);
    expect(v.disabled).toBe(true);
    expect(v.notice).toBe(SHIPPED_REASON);
    expect(v.storedNote).toMatch(/Stored host-wide default: On.*applies once/);
  });

  it('locked with no stored ON: no stored note', () => {
    expect(rlScoringSwitchView(null, SHIPPED_REASON).storedNote).toBeNull();
    expect(rlScoringSwitchView(false, SHIPPED_REASON).storedNote).toBeNull();
  });

  it('lock not loaded (undefined): disabled and unchecked, never a guess', () => {
    expect(rlScoringSwitchView(true, undefined)).toEqual({
      checked: false,
      disabled: true,
      notice: null,
      storedNote: null,
    });
  });

  it('unlocked: the stored row alone decides — no licence input (v0.2.106)', () => {
    expect(rlScoringSwitchView(true, null)).toEqual({
      checked: true,
      disabled: false,
      notice: null,
      storedNote: null,
    });
    expect(rlScoringSwitchView(null, null).checked).toBe(false);
    // Red before v0.2.106: an unlicensed install rendered the switch disabled.
    expect(rlScoringSwitchView(false, null).disabled).toBe(false);
    expect(rlScoringSwitchView.length).toBe(2);
  });
});

const SWITCH = fileURLToPath(new URL('./components/RlScoringSwitch.svelte', import.meta.url));

describe('RlScoringSwitch renders the view as DOM state (W5R-09)', () => {
  it('locked + stored ON: the input is disabled and NOT checked', async () => {
    const html = await renderSvelte(SWITCH, {
      view: rlScoringSwitchView(true, SHIPPED_REASON),
      onToggle: () => {},
    });
    const input = /<input[^>]*data-testid="rl-scoring-switch"[^>]*>/.exec(html)![0];
    expect(input).toMatch(/\sdisabled(=""|\s|\/|>)/);
    expect(input).not.toMatch(/\schecked/);
  });

  it('unlocked + stored ON: checked and enabled (the render is not constant)', async () => {
    const html = await renderSvelte(SWITCH, {
      view: rlScoringSwitchView(true, null),
      onToggle: () => {},
    });
    const input = /<input[^>]*data-testid="rl-scoring-switch"[^>]*>/.exec(html)![0];
    expect(input).toMatch(/\schecked/);
    expect(input).not.toMatch(/\sdisabled/);
  });
});

describe('McpDashboard mounts the switch with the lock-aware view', () => {
  const src = readFileSync(
    fileURLToPath(new URL('./components/McpDashboard.svelte', import.meta.url)),
    'utf8',
  );
  const ast = parse(src, { modern: true });

  function findComponent(node: unknown, name: string): Record<string, unknown> | null {
    if (!node || typeof node !== 'object') return null;
    const n = node as Record<string, unknown>;
    if (n.type === 'Component' && n.name === name) return n;
    for (const v of Object.values(n)) {
      const hit = Array.isArray(v)
        ? v.map((x) => findComponent(x, name)).find(Boolean) ?? null
        : findComponent(v, name);
      if (hit) return hit;
    }
    return null;
  }

  it('<RlScoringSwitch view={rlSwitch}> and rlSwitch is derived with the served lock', () => {
    const comp = findComponent(ast.fragment, 'RlScoringSwitch');
    expect(comp).not.toBeNull();
    const attrs = (comp!.attributes as Array<Record<string, unknown>>).map((a) => [
      a.name,
      src.slice((a.value as { start: number }).start, (a.value as { end: number }).end),
    ]);
    expect(attrs).toContainEqual(['view', '{rlSwitch}']);
    expect(src).toMatch(
      /rlScoringSwitchView\(config\.rl_retrieval_enabled,\s*rlLock\)/,
    );
    expect(src).toMatch(/invoke<string \| null>\('rl_scoring_lock'\)/);
    // v0.2.106: no tier flag gates the RL switch any more.
    expect(src).not.toMatch(/has_rl_retrieval/);
  });
});

describe('RL scoring default text (v0.2.106, owner 2026-11-12)', () => {
  it('says Off with no trained model bundled for the profile, On when one is', () => {
    expect(rlDefaultLine({ profile: 'qwen3', bundled_model: false, default_on: false })).toBe(
      'Off — no trained model bundled yet for qwen3.',
    );
    expect(rlDefaultLine({ profile: 'arctic', bundled_model: true, default_on: true })).toBe(
      'On — trained model bundled for arctic.',
    );
  });

  it('an unconfirmed or unloaded answer reads as off', () => {
    expect(
      rlDefaultLine({ profile: 'qwen3', bundled_model: false, default_on: false, error: 'boom' }),
    ).toMatch(/^Off — no trained model could be confirmed for qwen3/);
    expect(rlDefaultLine(null)).toMatch(/^Off/);
    expect(rlDefaultLine(undefined)).toMatch(/^Off/);
  });

  it('the explainer states the bundled-weights default and that the user choice wins', () => {
    expect(RL_OPT_IN_EXPLAINER).toMatch(/until a trained model is bundled/);
    expect(RL_OPT_IN_EXPLAINER).toMatch(/your own choice always wins/);
  });
});

describe('the "turn RL scoring on?" offer (behaviour: rl-auto-enable.test.ts)', () => {
  it('is asked by the mounted shell, never pushed as an event that can race it', () => {
    const layout = readFileSync(
      fileURLToPath(new URL('../routes/+layout.svelte', import.meta.url)),
      'utf8',
    );
    expect(layout).toMatch(/scheduleStartupCheck\(\(\) =>\s*offerRlAutoEnable\(/);
    expect(layout).not.toContain('vct-rl-auto-enable-available');
  });
});
