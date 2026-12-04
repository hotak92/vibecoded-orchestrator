<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // Glossary as a small wiki (approved GUI mockup, 2026-12-04), pattern A:
  // the shared SectionLayout gives the left menu (categories + search, the
  // A-Z index above it) and shows ONE term's article on the right, with
  // the term in `?section=`. Data and grouping rules: `$lib/glossary`.
  import { page } from '$app/state';
  import { replaceState } from '$app/navigation';
  import SectionLayout from '$lib/layout/SectionLayout.svelte';
  import { urlWithSection, type SectionGroup } from '$lib/layout/section-nav';
  import {
    allEntries,
    categoryOf,
    getEntry,
    groupGlossary,
    lettersInUse,
    relatedEntries,
  } from '$lib/glossary';

  const entries = allEntries();
  const used = lettersInUse(entries);
  const LETTERS = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'.split('');

  let letter = $state<string | null>(null);
  let selected = $state<string | null>(null);

  const groups = $derived<SectionGroup[]>(
    groupGlossary(entries, letter).map((g) => ({
      label: g.category,
      items: g.entries.map((e) => ({ id: e.key, label: e.label, keywords: [e.short, e.body ?? ''] })),
    })),
  );

  function open(key: string) {
    letter = null;
    selected = key;
    try {
      replaceState(urlWithSection(page.url, key), page.state);
    } catch {
      // Router not ready: the in-memory selection still works.
    }
    document.querySelector('.sl-detail')?.scrollIntoView({ block: 'start', behavior: 'smooth' });
  }

  function pickLetter(l: string) {
    letter = letter === l ? null : l;
  }

  function jump(id: string) {
    document.getElementById(id)?.scrollIntoView({ block: 'start', behavior: 'smooth' });
  }

  function tocFor(key: string): { id: string; label: string }[] {
    const e = getEntry(key);
    if (!e) return [];
    const t = [
      { id: 'g-what', label: 'What it is' },
      { id: 'g-rel', label: 'Related terms' },
      { id: 'g-used', label: 'Used in' },
    ];
    if (e.learnMore) t.push({ id: 'g-more', label: 'Learn more' });
    return t;
  }
</script>

<svelte:head>
  <title>Glossary — VCT Launcher</title>
</svelte:head>

<div class="page">
  <header class="page-header">
    <h1>Glossary</h1>
    <p class="lede">Plain-English explanations of every term you'll meet in the launcher.</p>
  </header>

  <SectionLayout {groups} label="Glossary terms" searchPlaceholder="Search the glossary" bind:selected>
    {#snippet menuTop()}
      <div class="az" role="group" aria-label="Filter by first letter">
        {#each LETTERS as l (l)}
          <button
            type="button"
            class="az-l"
            class:on={letter === l}
            disabled={!used.has(l)}
            aria-pressed={letter === l}
            onclick={() => pickLetter(l)}
          >{l}</button>
        {/each}
      </div>
      {#if letter}
        <p class="az-note">Terms starting with {letter} · <button class="linkbtn" onclick={() => (letter = null)}>show all</button></p>
      {/if}
    {/snippet}

    {#snippet section(key)}
      {@const e = getEntry(key)}
      {#if e}
        <div class="wiki">
          <article class="art" aria-labelledby="g-title">
            <nav class="crumbs" aria-label="Breadcrumb">
              <button class="linkbtn" onclick={() => (letter = null)}>Glossary</button>
              <span aria-hidden="true">›</span>
              <span>{categoryOf(e)}</span>
              <span aria-hidden="true">›</span>
              <span aria-current="page">{e.label}</span>
            </nav>
            <h2 id="g-title">{e.label}</h2>
            <div class="defbox"><b>In one line</b>{e.short}</div>

            <h3 id="g-what">What it is</h3>
            {#if e.body}
              <p>{e.body}</p>
            {:else}
              <p class="muted">To be expanded. For now, the one-line definition above is all the glossary says about this term.</p>
            {/if}

            <h3 id="g-rel">Related terms</h3>
            {#if relatedEntries(e).length > 0}
              <div class="chips">
                {#each relatedEntries(e) as r (r.key)}
                  <button class="chip" onclick={() => open(r.key)}>{r.label}</button>
                {/each}
              </div>
            {:else}
              <p class="muted">None yet.</p>
            {/if}

            <h3 id="g-used">Used in</h3>
            {#if (e.usedIn ?? []).length > 0}
              <div class="chips">
                {#each e.usedIn ?? [] as u (u.href)}
                  <a class="chip" href={u.href}>↗ {u.label}</a>
                {/each}
              </div>
            {:else}
              <p class="muted">Not linked to a page yet.</p>
            {/if}

            {#if e.learnMore}
              <h3 id="g-more">Learn more</h3>
              <p>
                <a class="ext" href={e.learnMore.href} target="_blank" rel="noopener noreferrer">{e.learnMore.label} ↗</a>
              </p>
            {/if}
          </article>
          <aside class="toc" aria-label="On this page">
            <b>On this page</b>
            {#each tocFor(key) as t (t.id)}
              <button class="toc-l" onclick={() => jump(t.id)}>{t.label}</button>
            {/each}
          </aside>
        </div>
      {/if}
    {/snippet}
  </SectionLayout>
</div>

<style>
  .page {
    padding: 28px 32px 60px;
    max-width: 1500px;
    margin: 0 auto;
  }
  .page-header { margin-bottom: 20px; }
  h1 {
    font-size: 24px;
    font-weight: 800;
    color: var(--color-text);
    letter-spacing: -0.5px;
    margin-bottom: 6px;
  }
  .lede { font-size: 13px; color: var(--color-mid); }

  .az { display: flex; flex-wrap: wrap; gap: 2px; margin: 2px 2px 8px; }
  .az-l {
    width: 20px;
    padding: 2px 0;
    border: none;
    border-radius: 4px;
    background: none;
    color: var(--color-text);
    font: inherit;
    font-size: 11px;
    cursor: pointer;
  }
  .az-l:hover:not(:disabled) { background: rgba(255, 255, 255, 0.08); }
  .az-l:disabled { color: #56618a; cursor: default; }
  .az-l.on { background: var(--color-purple, #7b5fff); color: #fff; }
  .az-note { margin: 0 6px 6px; font-size: 11.5px; color: var(--color-mid); }

  .linkbtn { background: none; border: none; padding: 0; color: var(--color-teal); font: inherit; cursor: pointer; }
  .wiki { display: grid; grid-template-columns: minmax(0, 1fr) 200px; gap: 24px; align-items: start; }
  .crumbs { display: flex; gap: 6px; flex-wrap: wrap; font-size: 12px; color: var(--color-mid); margin-bottom: 10px; }
  .art h2 { font-size: 24px; margin: 0; color: var(--color-text); }
  .art h3 { font-size: 15px; margin: 22px 0 8px; color: var(--color-text); scroll-margin-top: 80px; }
  .art p { font-size: 13.5px; line-height: 1.65; color: #d3daf0; margin: 0; }
  .art p.muted, .muted { color: var(--color-mid); }
  .defbox {
    border: 1px solid rgba(0, 191, 166, 0.4);
    background: rgba(0, 191, 166, 0.07);
    border-radius: 10px;
    padding: 12px 14px;
    margin: 12px 0 6px;
    font-size: 14px;
    line-height: 1.5;
    color: var(--color-text);
  }
  .defbox b {
    display: block;
    font-size: 11px;
    letter-spacing: 0.1em;
    text-transform: uppercase;
    color: var(--color-teal);
    margin-bottom: 4px;
  }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; }
  .chip {
    display: inline-block;
    padding: 5px 11px;
    border-radius: 999px;
    border: 1px solid var(--color-border);
    background: rgba(255, 255, 255, 0.04);
    color: var(--color-text);
    font: inherit;
    font-size: 12.5px;
    text-decoration: none;
    cursor: pointer;
  }
  .chip:hover { border-color: var(--color-teal); color: var(--color-teal); }
  .ext { color: var(--color-teal); text-decoration: none; }
  .ext:hover { text-decoration: underline; }
  .toc {
    position: sticky;
    top: 12px;
    padding: 14px;
    border: 1px solid var(--color-border);
    border-radius: 12px;
    background: rgba(255, 255, 255, 0.03);
    display: flex;
    flex-direction: column;
    font-size: 12.5px;
  }
  .toc b {
    font-size: 10.5px;
    letter-spacing: 0.12em;
    text-transform: uppercase;
    color: #c9bcff;
    margin-bottom: 8px;
  }
  .toc-l {
    background: none;
    border: none;
    border-left: 2px solid var(--color-border);
    padding: 4px 0 4px 10px;
    color: var(--color-mid);
    font: inherit;
    text-align: left;
    cursor: pointer;
  }
  .toc-l:hover { color: var(--color-text); border-color: var(--color-teal); }
  @media (max-width: 1250px) {
    .wiki { grid-template-columns: minmax(0, 1fr); }
    .toc { display: none; }
  }
</style>
