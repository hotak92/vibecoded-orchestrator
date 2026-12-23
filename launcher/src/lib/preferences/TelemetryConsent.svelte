<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // The two telemetry switches together: the master switch
  // (`TelemetryMasterSwitch`, VCT_TELEMETRY in the orchestrator's .env) and the
  // upload consent (`consent.rl_data`). One home for Preferences → Privacy,
  // → Local data collection and the dashboard's Privacy tab: all three show
  // the same `telemetry_status` and write through the same two commands.
  // `status` is null until it is read: both switches are then disabled, so an
  // unread consent can never be overwritten with a guess.
  import './prefs.css';
  import { invoke } from '$lib/tauri';
  import { toast } from '$lib/stores/toast';
  import { RL_UPLOAD_CONTENTS } from '$lib/telemetry-master';
  import type { ConsentFlags, TelemetryStatus } from '$lib/types/project-state';
  import TelemetryMasterSwitch from './TelemetryMasterSwitch.svelte';

  let {
    status = $bindable(null),
    loadError = null,
  }: {
    status?: TelemetryStatus | null;
    /** Why `status` could not be read, when it could not. */
    loadError?: string | null;
  } = $props();

  let saving = $state(false);
  const uploadOn = $derived(status?.consent.rl_data ?? false);

  async function onUploadToggle(e: Event) {
    const box = e.currentTarget as HTMLInputElement;
    if (!status) return;
    const next = box.checked;
    saving = true;
    try {
      const flags: ConsentFlags = { ...status.consent, rl_data: next };
      const written = await invoke<ConsentFlags>('telemetry_set_consent', { flags });
      status = { ...status, consent: written };
      toast.success(
        !next
          ? 'Upload consent withdrawn — uploads stopped, queued uploads discarded, local data unchanged'
          : status.master?.on
            ? 'Upload consent granted — retrieval data is uploaded after each Claude reply'
            : 'Upload consent granted — nothing is uploaded until Telemetry (the master switch) is on',
      );
    } catch (err) {
      toast.error(err);
    } finally {
      saving = false;
      // A failed write leaves the switch as it was: show that, not the click.
      box.checked = uploadOn;
    }
  }
</script>

<TelemetryMasterSwitch
  bind:master={
    () => status?.master ?? null,
    (master) => {
      if (status) status = { ...status, master, master_error: null };
    }
  }
  masterError={status?.master_error ?? loadError}
  environmentOff={status?.environment_off ?? null}
  {uploadOn}
>
  <div class="pr-rl-row">
    <label class="pr-rl-toggle"
           title="When ON (consent.rl_data), each knowledge-graph search's retrieval event and each answer's citation event are queued in ~/.vibecoded/telemetry.db and uploaded to VCO's telemetry server after each Claude reply — only while the Telemetry master switch above is also on. Code searches are never queued. When OFF (default), nothing is queued and everything still queued is discarded at once, not sent; turning it ON again never sends events queued before.">
      <input type="checkbox" data-testid="telemetry-upload-consent" checked={uploadOn}
        disabled={saving || status === null}
        onchange={onUploadToggle} />
      <strong>Upload retrieval data to improve the global model</strong>
      <small>
        OFF (default): no upload. ON, while Telemetry (above) is also on:
        {RL_UPLOAD_CONTENTS}
      </small>
    </label>
  </div>
</TelemetryMasterSwitch>
