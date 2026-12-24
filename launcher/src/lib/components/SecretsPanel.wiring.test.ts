// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Wiring guard for the SecretsPanel's presence badge and its Remove
// confirmation.
//
// WHY IT IS NEEDED AT ALL: `badgeOf` gained a `'shared-file-store'` state
// for a key that resolves only from `~/.vct-secrets/shared/`. The panel
// renders the badge with an if/else-if chain whose FINAL `{:else}` prints
// "not set". So a new state the derivation can return, without a matching
// branch here, falls through to that `{:else}` and prints exactly the lie
// the state was added to remove — a mechanism credited and never firing
// (`knowledge/concepts/credited-mechanisms-that-never-fire-2026-09-04.md`).
// The correct derivation would have been fully unit-tested the whole time.
//
// WHY THE AST AND NOT A TEXT SEARCH: grepping the source for
// "shared-file-store" is satisfied by the explanatory COMMENT sitting two
// lines above the branch — and Svelte carries markup comments through into
// the compiled JS, so even a compiled-output substring check is
// comment-satisfiable. Only a syntax node can distinguish a branch from
// prose about a branch.
//
// WHAT IT STILL DOES NOT PROVE: that the rendered span reaches the user's
// eye. That needs a component runner, which `vitest.config.ts` does not
// stand up. If one is ever added, replace this file with a render
// assertion rather than adding to it.

import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { parse } from 'svelte/compiler';

const here = dirname(fileURLToPath(import.meta.url));
const SOURCE = readFileSync(resolve(here, 'SecretsPanel.svelte'), 'utf8');
const AST = parse(SOURCE, { modern: true }) as unknown as Record<string, unknown>;

/** Every node in the AST, depth-first. */
function* walk(node: unknown): Generator<Record<string, unknown>> {
  if (node === null || typeof node !== 'object') return;
  if (Array.isArray(node)) {
    for (const child of node) yield* walk(child);
    return;
  }
  const obj = node as Record<string, unknown>;
  if (typeof obj.type === 'string') yield obj;
  for (const [k, v] of Object.entries(obj)) {
    if (k === 'parent' || k === 'loc') continue;
    yield* walk(v);
  }
}

const NODES = [...walk(AST)];

/** String literals appearing as real syntax (never inside a comment). */
function stringLiterals(value: string): Record<string, unknown>[] {
  return NODES.filter((n) => n.type === 'Literal' && n.value === value);
}

/** `x.<prop>` member reads. */
function memberReadsOf(prop: string): Record<string, unknown>[] {
  return NODES.filter((n) => {
    if (n.type !== 'MemberExpression') return false;
    const p = n.property as Record<string, unknown> | undefined;
    return p?.type === 'Identifier' && p.name === prop;
  });
}

/** Every `{#if}` / `{:else if}` block node. */
function ifBlocks(): Record<string, unknown>[] {
  return NODES.filter((n) => n.type === 'IfBlock');
}

function subtreeHasLiteral(node: unknown, value: string): boolean {
  return [...walk(node)].some((n) => n.type === 'Literal' && n.value === value);
}

function subtreeHasMemberRead(node: unknown, prop: string): boolean {
  return [...walk(node)].some((n) => {
    if (n.type !== 'MemberExpression') return false;
    const p = n.property as Record<string, unknown> | undefined;
    return p?.type === 'Identifier' && p.name === prop;
  });
}

/** Rendered TEXT inside a subtree, lowercased and whitespace-collapsed.
 *
 * `Text` nodes are markup, not comments: Svelte parses `<!-- … -->` into
 * `Comment` nodes, which never appear here. So a prose mention of a state
 * cannot satisfy an assertion about what the branch DISPLAYS. */
function renderedText(node: unknown): string {
  return [...walk(node)]
    .filter((n) => n.type === 'Text' && typeof n.data === 'string')
    .map((n) => n.data as string)
    .join(' ')
    .replace(/\s+/g, ' ')
    .toLowerCase();
}

function testSubtreeContainsLiteral(value: string): boolean {
  return ifBlocks().some((n) => n.test && subtreeHasLiteral(n.test, value));
}

describe('SecretsPanel renders the states its derivation can produce', () => {
  it('parses (guards against every assertion below matching vacuously)', () => {
    expect(NODES.length).toBeGreaterThan(500);
    // Sanity that literal extraction works at all on this file: the
    // pre-existing badge states must be findable the same way.
    expect(stringLiterals('file-store').length).toBeGreaterThan(0);
  });

  it('BRANCHES on the shared-file-store badge AND shows it — the else-arm says "not set"', () => {
    // Two claims, because only pinning the first is the one-level-up blind
    // spot: a branch that exists but renders a hardcoded "not set" is
    // indistinguishable from no branch at all. So find the branch by its
    // TEST, then assert on what its CONSEQUENT displays.
    const arm = ifBlocks().find(
      (n) => n.test && subtreeHasLiteral(n.test, 'shared-file-store'),
    );
    expect(
      arm,
      "no {#if}/{:else if} tests for 'shared-file-store'; a key that resolves " +
        'only from ~/.vct-secrets/shared/ would fall through to the final ' +
        '{:else} and render "not set"',
    ).toBeTruthy();
    const shown = renderedText(arm!.consequent);
    expect(shown, `the branch renders: ${shown}`).toContain('shared file store');
    expect(shown).not.toContain('not set');
    // The tooltip must name the actual file, or the user cannot act on the
    // badge — and that path is the only thing distinguishing this state
    // from the project's own copy.
    expect(subtreeHasMemberRead(arm!.consequent, 'shared_file_store_path')).toBe(true);
  });

  it('branches on every OTHER badge state too, so the else-arm stays "nowhere"', () => {
    // The final {:else} is the 'not-set' arm. Every state that is NOT
    // 'not-set' therefore needs a branch of its own; a missing one is a
    // silent downgrade to the lie.
    for (const badge of [
      'set',
      'unset',
      'file-store',
      'shared-file-store',
      'shared-opted-out',
      'unknown',
    ]) {
      expect(testSubtreeContainsLiteral(badge), `no branch for badge '${badge}'`).toBe(
        true,
      );
    }
  });

  it('the branch list above is EXHAUSTIVE over what badgeOf can return', () => {
    // The loop is a hand-written list, so it can go stale the moment a
    // seventh state is added — and a state absent from BOTH the loop and
    // the component falls through to {:else} and prints "not set" with
    // nothing turning red. Derive the truth from the derivation's own
    // source instead: every member of the `SecretBadge` union must have a
    // branch here, except 'not-set', which IS the else-arm.
    const unionSrc = readFileSync(
      resolve(here, '../stores/secrets.ts'),
      'utf8',
    );
    const decl = unionSrc.slice(
      unionSrc.indexOf('export type SecretBadge'),
      unionSrc.indexOf(';', unionSrc.indexOf('export type SecretBadge')),
    );
    const members = [...decl.matchAll(/'([a-z-]+)'/g)].map((m) => m[1]);
    expect(members.length).toBeGreaterThan(5);
    expect(members).toContain('not-set');
    for (const badge of members) {
      if (badge === 'not-set') continue;
      expect(
        testSubtreeContainsLiteral(badge),
        `badgeOf can return '${badge}' and this component has no branch for ` +
          'it, so it renders the final {:else} — "not set"',
      ).toBe(true);
    }
  });

  it('the shared-opt-out branch SHOWS its own state, and names the toggle', () => {
    // Same two claims as the shared-file-store arm: locate by TEST, then
    // assert on the CONSEQUENT. A branch that exists but prints "not set"
    // is indistinguishable from no branch.
    const arm = ifBlocks().find(
      (n) => n.test && subtreeHasLiteral(n.test, 'shared-opted-out'),
    );
    expect(arm).toBeTruthy();
    const shown = renderedText(arm!.consequent);
    expect(shown, `the branch renders: ${shown}`).toMatch(/not read here/);
    expect(shown).not.toContain('not set');
    // The remedy is a checkbox, not re-entering the value — the tooltip
    // has to say which, or the badge is unactionable.
    // The tooltip is a template literal, so its prose lives in
    // `TemplateElement` nodes, not `Literal` ones. Both are syntax; a
    // `Comment` is neither, so this stays comment-proof.
    const tip = [...walk(arm!.consequent)]
      .map((n) => {
        if (n.type === 'Literal' && typeof n.value === 'string') return n.value;
        if (n.type === 'TemplateElement') {
          const v = n.value as Record<string, unknown> | undefined;
          return typeof v?.cooked === 'string' ? v.cooked : '';
        }
        return '';
      })
      .join(' ')
      .toLowerCase();
    expect(tip).toContain('disable shared secrets');
  });

  it('the Remove confirmation WARNS about a surviving shared copy', () => {
    // Remove deletes a keychain entry and a launcher row. It cannot delete
    // either tier-2 file, so a per-project key satisfied by `shared/<key>`
    // keeps resolving afterwards — a dialog that mentions only
    // `file_store` lets the user believe the key is gone.
    //
    // FIRST VERSION OF THIS TEST WAS WEAK, and the mutation that proved it
    // is worth naming: replacing the survivor branch's test with `{:else if
    // false}` left it GREEN, because a LATER branch (`… === 'unknown'`)
    // still read `shared_file_store` somewhere in the file. "The property
    // is mentioned" and "a branch fires on it" are different claims. So
    // locate the arm by test AND consequent, exactly as above.
    const arm = ifBlocks().find(
      (n) =>
        n.test &&
        subtreeHasMemberRead(n.test, 'shared_file_store') &&
        subtreeHasLiteral(n.test, 'present'),
    );
    expect(
      arm,
      'no branch tests `removeConfirm.shared_file_store === "present"`; the ' +
        'Remove dialog would stay silent about the copy that keeps resolving',
    ).toBeTruthy();
    const shown = renderedText(arm!.consequent);
    expect(shown).toContain('shared');
    expect(shown).toMatch(/resolv|surviv/);
    expect(subtreeHasMemberRead(arm!.consequent, 'shared_file_store_path')).toBe(true);

    // The pre-existing own-namespace warning must not have been dropped
    // while adding the new one.
    const own = ifBlocks().find(
      (n) =>
        n.test &&
        subtreeHasMemberRead(n.test, 'file_store') &&
        !subtreeHasMemberRead(n.test, 'shared_file_store') &&
        subtreeHasLiteral(n.test, 'present'),
    );
    expect(own, 'the own-namespace survivor warning is gone').toBeTruthy();
    expect(subtreeHasMemberRead(own!.consequent, 'file_store_path')).toBe(true);
  });

  it('warns on Set that a SHARED file copy is about to be shadowed', () => {
    // Saving here writes the keychain and leaves the file alone, so the
    // click forks the value — and when the file is the SHARED one, every
    // other project keeps reading the copy this project just stopped
    // using. The pre-existing warning covered only `file-store`; a
    // `shared-file-store` row would have got the bland "Set a value".
    //
    // The title is a ternary, not an {#if}, so look for a
    // ConditionalExpression whose TEST names the badge and whose
    // consequent reads the shared path.
    const arm = NODES.find((n) => {
      if (n.type !== 'ConditionalExpression') return false;
      return (
        subtreeHasLiteral(n.test, 'shared-file-store') &&
        subtreeHasMemberRead(n.consequent, 'shared_file_store_path')
      );
    });
    expect(
      arm,
      'the Set button does not special-case a shared-file-store row; the ' +
        'user gets no warning that saving forks a value other projects read',
    ).toBeTruthy();
  });

  it('derives the badge through badgeOf rather than re-deriving presence', () => {
    // A second derivation here would drift off the invariants badgeOf
    // encodes (unreadable ≠ absent; a readable copy outranks an unreadable
    // store) — the whole reason the two surfaces share one model.
    const calls = NODES.filter((n) => {
      if (n.type !== 'CallExpression') return false;
      const callee = n.callee as Record<string, unknown> | undefined;
      return callee?.type === 'Identifier' && callee.name === 'badgeOf';
    });
    expect(calls.length).toBeGreaterThan(0);
  });
});

// ─── v0.2.102 (OD-4 refinement): the VCO OpenAI key suggestion ────────────
// THE CONTRACT IT PINS: a project gives VCO its own OpenAI key through the
// DEDICATED per-project secret `vco_openai_api_key` — a name the user must
// not have to discover (a per-project `openai_api_key`, the slot's own
// name, is never read for VCO). The per-project add form therefore carries
// a suggested-key chip that fills the KEY field, plus the one-line hint.
// The hint copy is pinned a second time by the Python suite
// (`tests/test_v02102_per_project_openai_key.py::PANEL_HINT`), so the panel
// and the resolver's docs cannot drift apart.

describe('SecretsPanel suggests the dedicated VCO OpenAI key (OD-4)', () => {
  it('a per-project branch renders the suggestion WITH the hint copy', () => {
    // Locate by TEST (`scope === 'per_project'`), assert on the CONSEQUENT:
    // the branch names the dedicated key and shows the hint line.
    const arm = ifBlocks().find(
      (n) => n.test && subtreeHasLiteral(n.test, 'per_project') && subtreeHasLiteral(n.consequent, 'vco_openai_api_key'),
    );
    expect(
      arm,
      'no {#if scope === \'per_project\'} branch renders the vco_openai_api_key ' +
        'suggestion — the dedicated name would be undiscoverable',
    ).toBeTruthy();
    const shown = renderedText(arm!.consequent);
    expect(shown, `the suggestion renders: ${shown}`).toContain('vco openai key');
    expect(shown).toContain("used by vco's openai embedding slot for this project");
    expect(shown).toContain('falls back to the shared vco key');
  });

  it('clicking the suggestion FILLS the KEY field with the dedicated name', () => {
    // An assignment `newKey = 'vco_openai_api_key'` as real syntax — a
    // chip that renders the name but writes anything else (or nothing)
    // would pass the branch test above and still be broken.
    const assignments = NODES.filter(
      (n) =>
        n.type === 'AssignmentExpression' &&
        (n.left as Record<string, unknown> | undefined)?.type === 'Identifier' &&
        (n.left as Record<string, unknown>).name === 'newKey',
    );
    expect(
      assignments.some((n) => subtreeHasLiteral(n.right, 'vco_openai_api_key')),
      'no handler assigns the literal vco_openai_api_key to newKey — the ' +
        'chip does not fill the KEY field',
    ).toBe(true);
  });
});

// ─── v0.2.104: the background jobs' Claude API key slot ───────────────────
// VCO's background `claude -p` jobs resolve exactly `ANTHROPIC_API_KEY_GATEWAY`
// in the SHARED scope (vco_lib/claude_cli_api_key.py SECRET_KEY_NAME); the
// shared add form spells that name for the user.
describe('SecretsPanel suggests the Claude API key slot (v0.2.104)', () => {
  it('a shared-scope branch renders the ANTHROPIC_API_KEY_GATEWAY suggestion', () => {
    const arm = ifBlocks().find(
      (n) => n.test && subtreeHasLiteral(n.test, 'shared') && subtreeHasLiteral(n.consequent, 'ANTHROPIC_API_KEY_GATEWAY'),
    );
    expect(arm, "no {#if scope === 'shared'} branch suggests ANTHROPIC_API_KEY_GATEWAY").toBeTruthy();
    const shown = renderedText(arm!.consequent);
    expect(shown).toContain('claude api key');
    expect(shown).toContain('background');
    // The model gateway's API-key route is gone (owner 2026-10-20).
    expect(shown).not.toContain('model gateway');
    expect(shown).not.toContain('claude-gw/api');
  });

  it('clicking it fills the KEY field with the exact name', () => {
    const assignments = NODES.filter(
      (n) =>
        n.type === 'AssignmentExpression' &&
        (n.left as Record<string, unknown> | undefined)?.type === 'Identifier' &&
        (n.left as Record<string, unknown>).name === 'newKey',
    );
    expect(assignments.some((n) => subtreeHasLiteral(n.right, 'ANTHROPIC_API_KEY_GATEWAY'))).toBe(true);
  });
});

// ─── R22 NIT-C: a Shared-only name typed for another scope ────────────
// The hub serves `slot_exclusive` names (vct-module.json) from VCO's Shared
// slot only, so a project/global row under such a name is skipped silently.
// The panel must say "served from Shared only" while such a name is typed.
describe('SecretsPanel hints that slot-exclusive names are served from Shared only', () => {
  function identifierUses(name: string): Record<string, unknown>[] {
    return NODES.filter((n) => n.type === 'Identifier' && n.name === name);
  }

  it('loads the names from the launcher (list_slot_exclusive_secret_names)', () => {
    const calls = NODES.filter(
      (n) =>
        n.type === 'CallExpression' &&
        (n.callee as Record<string, unknown> | undefined)?.type === 'Identifier' &&
        (n.callee as Record<string, unknown>).name === 'listSlotExclusiveSecretNames',
    );
    expect(calls.length).toBeGreaterThan(0);
  });

  it('derives the hint from the names, the typed key and a non-Shared scope', () => {
    const decl = NODES.find(
      (n) =>
        n.type === 'VariableDeclarator' &&
        (n.id as Record<string, unknown> | undefined)?.name === 'sharedOnlyName',
    );
    expect(decl, 'no sharedOnlyName derivation').toBeTruthy();
    const init = [...walk(decl!.init)];
    expect(init.some((n) => n.type === 'Identifier' && n.name === 'slotExclusiveNames')).toBe(true);
    expect(init.some((n) => n.type === 'Identifier' && n.name === 'newKey')).toBe(true);
    expect(init.some((n) => n.type === 'Identifier' && n.name === 'scope')).toBe(true);
    expect(subtreeHasLiteral(decl!.init, 'shared')).toBe(true);
    expect(identifierUses('slotExclusiveNames').length).toBeGreaterThan(1);
  });

  it('renders "served from Shared only" in the branch that tests the derivation', () => {
    const arm = ifBlocks().find(
      (n) =>
        n.test &&
        [...walk(n.test)].some((m) => m.type === 'Identifier' && m.name === 'sharedOnlyName'),
    );
    expect(arm, 'no {#if sharedOnlyName} branch').toBeTruthy();
    expect(renderedText(arm!.consequent)).toContain('served from shared only');
  });
});

// ─── v0.2.111: "Add another key" opens the add form pre-filled ─────────────
// Preferences → Keys per provider navigates to `/preferences/secrets?add=<name>`;
// the route hands the NAME to the panel as `prefillKey`. On mount the panel
// must put it in the KEY field, switch to All projects → Shared (the gateway
// reads the shared scope) and open the form — and only for a NAME-shaped value.
describe('SecretsPanel opens the add form pre-filled from prefillKey', () => {
  const isIdent = (n: unknown, name: string) =>
    (n as Record<string, unknown> | undefined)?.type === 'Identifier' &&
    (n as Record<string, unknown>).name === name;

  it('declares the prefillKey prop', () => {
    const decl = NODES.find(
      (n) =>
        n.type === 'VariableDeclarator' &&
        [...walk(n.id)].some((m) => isIdent(m, 'prefillKey')) &&
        [...walk(n.init)].some((m) => isIdent(m, '$props')),
    );
    expect(decl, 'prefillKey is not read from $props()').toBeTruthy();
  });

  it('on mount: KEY field, All projects as Shared, form open — behind the name check', () => {
    const mountCall = NODES.find((n) => n.type === 'CallExpression' && isIdent(n.callee, 'onMount'));
    expect(mountCall, 'no onMount call').toBeTruthy();
    const guard = [...walk(mountCall)].find(
      (n) => n.type === 'IfStatement' && [...walk(n.test)].some((m) => isIdent(m, 'PREFILL_NAME_RE')),
    );
    expect(guard, 'the prefill is not guarded by PREFILL_NAME_RE').toBeTruthy();
    const inside = [...walk(guard!.consequent)];
    const assigns = (name: string) =>
      inside.filter((n) => n.type === 'AssignmentExpression' && isIdent(n.left, name));
    expect(assigns('newKey').length).toBe(1);
    expect(assigns('allScope').some((n) => subtreeHasLiteral(n.right, 'shared'))).toBe(true);
    expect(
      inside.some((n) => n.type === 'CallExpression' && isIdent(n.callee, 'showScope') && subtreeHasLiteral(n, 'all')),
    ).toBe(true);
    expect(inside.some((n) => n.type === 'CallExpression' && isIdent(n.callee, 'openAdd'))).toBe(true);
  });
});
