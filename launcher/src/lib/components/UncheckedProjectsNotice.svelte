<script lang="ts">
  // SPDX-License-Identifier: AGPL-3.0-or-later
  //
  // Projects page call-out for projects whose bundle could not be checked
  // (or a bundle census that could not run). Plain words, one recommended
  // action ("Check again" re-runs the census), and a "Learn more" that says
  // what the check compares. All wording comes from `uncheckedNotice` in
  // `$lib/bundle-staleness`; this component only lays it out.

  import type { UncheckedNotice } from '$lib/bundle-staleness';

  interface Props {
    notice: UncheckedNotice;
    /** A census is running right now. */
    checking: boolean;
    onCheckAgain: () => void;
  }

  let { notice, checking, onCheckAgain }: Props = $props();
</script>

<div class="ucn" data-testid="bundle-unchecked-notice" role="status" aria-busy={checking}>
  <div class="ucn-text">
    <strong class="ucn-title">{notice.title}</strong>
    <p class="ucn-body">{notice.body}</p>
    <details class="ucn-more">
      <summary>Learn more</summary>
      <p>
        Each project holds a copy of the VCO files (its hooks, agents, skills
        and settings under <code>.claude/</code>). The launcher compares that
        copy with what the installed VCO would write there. When it can't
        read the copy, because the folder moved, VCO was never installed
        there or a file is missing, it says "Not checked yet" instead of
        guessing.
      </p>
      <p>
        Checking never changes anything. Updating a project rewrites only the
        VCO files of that project: your own code is never touched, and VCO
        files you edited are backed up first.
      </p>
      {#if notice.projects.length > 0}
        <ul class="ucn-list">
          {#each notice.projects as p (p.name)}
            <li><strong>{p.name}</strong>: {p.why}</li>
          {/each}
        </ul>
      {/if}
      {#if notice.technicalDetail}
        <p class="ucn-tech">Technical detail: <code>{notice.technicalDetail}</code></p>
      {/if}
    </details>
  </div>
  <button
    type="button"
    class="ucn-btn"
    onclick={onCheckAgain}
    disabled={checking}
    data-testid="bundle-check-again"
  >
    {checking ? 'Checking…' : 'Check again'}
  </button>
</div>

<style>
  .ucn {
    display: flex;
    gap: 16px;
    align-items: flex-start;
    justify-content: space-between;
    margin: 0 0 20px;
    padding: 18px 20px;
    border-radius: 14px;
    border: 1px solid rgba(255, 200, 87, 0.55);
    background: rgba(255, 200, 87, 0.07);
  }
  .ucn-text {
    min-width: 0;
  }
  .ucn-title {
    display: block;
    font-size: 14px;
    color: var(--color-text, #f1f5f9);
  }
  .ucn-body {
    margin: 4px 0 0;
    font-size: 12.5px;
    color: var(--color-mid, #94a3b8);
    line-height: 1.55;
  }
  .ucn-more {
    margin-top: 8px;
    font-size: 13px;
    color: var(--color-mid, #94a3b8);
  }
  .ucn-more summary {
    cursor: pointer;
    color: #8db4ff;
  }
  .ucn-more summary:focus-visible {
    outline: 2px solid rgba(141, 180, 255, 0.7);
    outline-offset: 2px;
    border-radius: 4px;
  }
  .ucn-more p {
    margin: 6px 0;
    line-height: 1.55;
  }
  .ucn-list {
    margin: 6px 0;
    padding-left: 18px;
  }
  .ucn-tech code,
  .ucn-more code {
    background: rgba(255, 255, 255, 0.06);
    padding: 1px 5px;
    border-radius: 4px;
    font-size: 12px;
    word-break: break-all;
  }
  .ucn-btn {
    flex: none;
    min-height: 40px;
    padding: 9px 16px;
    border: 0;
    border-radius: 9px;
    background: var(--color-teal, #00bfa6);
    color: #04201c;
    font: inherit;
    font-size: 12.5px;
    font-weight: 800;
    cursor: pointer;
  }
  .ucn-btn:hover:not(:disabled) {
    background: var(--color-teal-hover, #00d4b8);
  }
  .ucn-btn:focus-visible {
    outline: 2px solid rgba(0, 191, 166, 0.8);
    outline-offset: 2px;
  }
  .ucn-btn:disabled {
    opacity: 0.6;
    cursor: progress;
  }
  @media (max-width: 640px) {
    .ucn {
      flex-direction: column;
    }
  }
</style>
