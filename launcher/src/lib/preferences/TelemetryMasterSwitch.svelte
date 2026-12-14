<script lang="ts">
  // v0.2.111: the telemetry master switch beside the upload toggle (Preferences
  // → Privacy and → Local data collection). Nothing is uploaded unless this
  // switch AND the upload toggle are on. The switch is the VCT_TELEMETRY line
  // of the orchestrator's .env, changed through `telemetry_set_master` (its one
  // writer) — never by hand. `children` is the upload toggle row; while that
  // upload is on and the switch is off, a notice under it says nothing is
  // uploaded and offers the one click that turns the switch on. When the
  // switch is on but the user's shell turns telemetry off (`environmentOff`,
  // from the upload hook's status), a notice says so: an explicit off wins.
  import type { Snippet } from 'svelte';
  import { toast } from '$lib/stores/toast';
  import {
    masterChangedMessage,
    setTelemetryMaster,
    turnedOffByEnvironment,
    uploadBlockedByMaster,
  } from '$lib/telemetry-master';
  import type { TelemetryMaster } from '$lib/types/project-state';

  let {
    master = $bindable(null),
    masterError = null,
    environmentOff = null,
    uploadOn,
    children,
  }: {
    master?: TelemetryMaster | null;
    masterError?: string | null;
    environmentOff?: string | null;
    uploadOn: boolean;
    children?: Snippet;
  } = $props();

  const environmentNotice = $derived(turnedOffByEnvironment(master, environmentOff));

  let saving = $state(false);

  async function set(on: boolean) {
    saving = true;
    try {
      const next = await setTelemetryMaster(on);
      master = next;
      toast.success(masterChangedMessage(next));
    } catch (e) {
      toast.error(e);
    } finally {
      saving = false;
    }
  }

  async function onToggle(e: Event) {
    const box = e.currentTarget as HTMLInputElement;
    await set(box.checked);
    // A failed write leaves the switch as it was: show that, not the click.
    box.checked = master?.on ?? false;
  }
</script>

<div class="pr-rl-row">
  <label class="pr-rl-toggle"
         title="The master switch for telemetry on this computer: the VCT_TELEMETRY line of the orchestrator's .env, read after each Claude reply by the upload hook. OFF (default): nothing is uploaded, whatever is allowed below. ON: the data allowed below is uploaded — unless VCT_TELEMETRY (or VIBECODED_TELEMETRY) in your shell turns it off: an explicit off anywhere wins. Turning it OFF leaves events already queued on this computer, unsent.">
    <input type="checkbox" data-testid="telemetry-master" checked={master?.on ?? false}
      disabled={saving || master === null}
      onchange={onToggle} />
    <strong>Telemetry (master switch)</strong>
    <small>
      OFF (default): nothing leaves this computer. ON: the data allowed below is uploaded
      after each Claude reply. Saved as <code>VCT_TELEMETRY</code> in the orchestrator's
      <code>.env</code>.
    </small>
  </label>
  {#if master === null && masterError}
    <span class="pr-rl-hint" data-testid="telemetry-master-error">Telemetry state unknown: {masterError}</span>
  {/if}
</div>

{@render children?.()}

{#if environmentNotice}
  <div class="pr-emb-warn" role="status" data-testid="telemetry-environment-off">{environmentNotice}</div>
{/if}

{#if uploadBlockedByMaster(uploadOn, master)}
  <div class="pr-emb-warn" role="status" data-testid="telemetry-master-notice">
    Upload is allowed, but telemetry is off, so nothing is uploaded.
    <button class="pr-link-btn" data-testid="telemetry-master-turn-on" disabled={saving}
      onclick={() => void set(true)}>
      Turn telemetry on
    </button>
  </div>
{/if}
