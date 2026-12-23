<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // Model gateway — the VS Code panel. The Claude Code extension reads VS
  // Code's own settings.json for routing, not .claude/settings.json; these
  // controls write exactly two keys there. State and actions are the shared
  // GatewayController's (the status section reads the same busy flag).
  import { describeWriteResult, gatewayPanelReady, pointPanelWarnings } from '$lib/api/model_gateway';
  import type { GatewayController } from './gateway-controller.svelte';

  let { ctl }: { ctl: GatewayController } = $props();

  const gwWarnings = $derived(pointPanelWarnings(ctl.vsInspection));
  const gwConfigured = $derived(gatewayPanelReady(ctl.gw));
</script>

<section data-testid="gateway-vscode">
  <h2 class="sec-title">VS Code panel</h2>
  <p class="sec-sub">
    The Claude Code extension does not read <code>.claude/settings.json</code> for routing — it
    reads VS Code's own global <code>settings.json</code>. These buttons write exactly two keys
    there (<code>claudeCode.environmentVariables</code> and
    <code>claudeCode.disableLoginPrompt</code>), back the file up first, and restrict it to your
    account afterwards. <strong>VS Code must be fully quit and reopened</strong> for a change to
    take effect.
  </p>

  {#if ctl.gwError}
    <div class="banner error">{ctl.gwError}</div>
  {/if}

  {#if ctl.vsTargets.length === 0}
    <p class="muted">
      No VS Code-family <code>settings.json</code> found for this user account. VCO only offers
      files that already exist — it will not create a configuration for an editor you do not
      have. Set <code>VCT_VSCODE_SETTINGS_FILES</code> to point at a portable or custom-profile
      install.
    </p>
  {:else}
    <label class="gw-field">
      Settings file
      <select bind:value={ctl.vsSelected} onchange={() => ctl.refreshInspection()} disabled={ctl.gwBusy}>
        {#each ctl.vsTargets as t}
          <option value={t.path}>{t.display_name} — {t.path}</option>
        {/each}
      </select>
    </label>

    {#if ctl.vsInspection}
      {@const ins = ctl.vsInspection}
      <p class="gw-detail">
        {#if ins.points_at_vco_gateway}
          Pointed at this gateway ({ins.base_url}){#if ins.model}, default model
            <code>{ins.model}</code>{/if}.
        {:else if ins.base_url}
          Pointed at <code>{ins.base_url}</code>, which is not a gateway on this machine.
          Uninstalling VCO will leave it alone; "Reset to stock Claude Code" below still clears it,
          because that is you asking.
        {:else if ins.parseable === false}
          Cannot be edited automatically (see the warning below).
        {:else}
          Stock Claude Code — no routing keys set.
        {/if}
      </p>
    {/if}

    {#each gwWarnings as w}
      <div class="banner warn">{w}</div>
    {/each}

    <div class="gw-options">
      <label class="gw-toggle">
        <input type="checkbox" bind:checked={ctl.setDefaultModel} disabled={ctl.gwBusy} />
        Also set the picker's Default entry
      </label>
      {#if ctl.setDefaultModel}
        <input
          class="gw-model"
          class:invalid={!!ctl.modelError}
          type="text"
          bind:value={ctl.modelChoice}
          disabled={ctl.gwBusy}
          aria-label="Default model id"
          aria-invalid={!!ctl.modelError}
          aria-describedby={ctl.modelError ? 'gw-model-error' : undefined}
        />
        {#if ctl.modelError}
          <span class="gw-model-error" id="gw-model-error" role="alert">{ctl.modelError}</span>
        {/if}
      {/if}
      {#if ctl.vsInspection && ctl.vsInspection.slot_overrides.length > 0}
        <label class="gw-toggle">
          <input type="checkbox" bind:checked={ctl.removeSlots} disabled={ctl.gwBusy} />
          Also remove the tier/subagent overrides already in this file
        </label>
      {/if}
    </div>
    <p class="muted small">
      Leaving the Default entry unset keeps whatever you already chose. The Default must be a
      Claude id: it is what a RESTARTED panel falls back to, so a vendor model there answers
      sessions you believe are on Claude — pick vendor models in the /model picker, which is what
      the gateway's catalogue is for. VCO never sets the Opus / Sonnet / Haiku / Fable tier slots
      or the subagent slot either: the name you pick in the picker has to be the model that
      answers. That is safe here precisely because this gateway forwards real Claude ids to
      Anthropic — pointed straight at a third-party endpoint instead, those same names come back
      answered by the vendor's own small model with HTTP 200 and no error
      (<a href="https://docs.z.ai/scenario-example/develop-tools/claude" target="_blank" rel="noreferrer"
        >documented vendor behaviour</a
      >).
    </p>

    <div class="bulk-actions">
      <button
        class="primary"
        onclick={() => ctl.doPointPanel()}
        disabled={ctl.gwBusy || !ctl.vsSelected || !gwConfigured || !!ctl.modelError}
        title={gwConfigured
          ? 'Write the routing keys into this settings file'
          : 'Start the gateway once first — it creates the host token this action writes.'}
      >
        Point panel at gateway
      </button>
      <button onclick={() => ctl.doResetNative()} disabled={ctl.gwBusy || !ctl.vsSelected}>
        Reset to stock Claude Code
      </button>
    </div>

    {#if ctl.vsResult}
      {@const res = ctl.vsResult}
      <div class="banner {res.ok ? 'info' : 'error'}">
        {describeWriteResult(res)}
        {#if res.backup_path}
          <br /><span class="muted">Backup: <code>{res.backup_path}</code></span>
        {/if}
        {#if res.paste_block}
          <p class="muted small">
            VCO did not touch the file. Paste these keys into it by hand (the token value is in the
            gateway's token file — VCO does not print credentials):
          </p>
          <pre class="gw-check">{res.paste_block}</pre>
        {/if}
      </div>
    {/if}
  {/if}
</section>
