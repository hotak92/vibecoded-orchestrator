<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts" module>
  /** Every in-app "Learn more" text the Preferences page shows. */
  export type PrefsHelpTopic = 'window' | 'github-token' | 'providers' | 'memory' | 'ai' | 'computer';
</script>

<script lang="ts">
  // The Preferences page's "Learn more" explanations, in one place so the
  // 4,900-line page only says WHERE one goes. Website guides do not exist
  // yet, so each explanation is written here, in plain words, from what the
  // code behind that setting does. Never link to a page that does not exist.

  import LearnMore from '$lib/components/LearnMore.svelte';

  let { topic }: { topic: PrefsHelpTopic } = $props();
</script>

{#if topic === 'window'}
  <LearnMore>
    <p>
      With the first switch on, the window's close button hides the launcher
      instead of quitting it. VCO keeps running in the tray, so the local
      database, the local AI models and the background service stay available
      to Claude Code and your other tools. To quit for real, right-click the
      tray icon and choose Quit.
    </p>
  </LearnMore>
{:else if topic === 'github-token'}
  <LearnMore label="How to get a token">
    <p>
      On github.com open Settings → Developer settings → Personal access tokens
      and create a token, then press "Add token…" here and paste it. The
      <code>repo</code> scope is enough for update checks; add
      <code>workflow</code> only if you push changes to
      <code>.github/workflows/</code>. The token is kept in your system
      keychain, never in a plain file.
    </p>
  </LearnMore>
{:else if topic === 'providers'}
  <LearnMore>
    <p>
      Claude Code can use models from other providers through VCO's model
      gateway. The list appears only when the gateway is set up on this
      computer. Switching a provider off is remembered and applies at once: VCO
      parks that provider's agents in every project (nothing is deleted), hides
      its model rows, and the gateway stops serving its models. Keys are added
      in Secrets.
    </p>
  </LearnMore>
{:else if topic === 'memory'}
  <LearnMore>
    <p>
      Memory (the knowledge graph) and code search turn your notes and code
      into embeddings: lists of numbers that let VCO find related things by
      meaning. These settings choose the model that makes them (embedding
      profile, default models for new projects, code graph embeddings), how
      sure search must be before it shows something to Claude (retrieval
      tuning), what writes the short summaries of notes and code (KG
      summaries) and the review after each commit (KG commit reviewer).
    </p>
    <p>
      Local data collection decides what search data is recorded on this
      computer for the optional smarter-search module; nothing leaves the
      computer unless you also allow uploads.
    </p>
  </LearnMore>
{:else if topic === 'ai'}
  <LearnMore>
    <p>
      How VCO uses AI models on your behalf: whether its background jobs may
      retry with a paid Claude API key when your subscription runs out (off by
      default), how large each chat model's context window is so Claude Code
      does not compact too early, which Claude accounts the gateway serves, how
      long the local Ollama models stay loaded after use, your subscription
      usage, and the artifact tool setting that Claude Code reads on this
      computer.
    </p>
  </LearnMore>
{:else if topic === 'computer'}
  <LearnMore>
    <p>
      Settings for this machine rather than for one project: the hardware VCO
      detected, where it keeps its data and its database volumes, the shared
      services (Weaviate, Ollama, code embeddings) and whether they restart by
      themselves, module updates and defaults, rewriting every project's
      environment file, how much the launcher writes to its log, the
      onboarding wizard and the version you are running.
    </p>
  </LearnMore>
{/if}
