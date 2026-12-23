<script lang="ts">
  /**
   * Preferences → Volume location: the list of the local services' data
   * (what a move would copy) plus, display only, the local model files —
   * the host folder the local model server reads `/models` from (or the
   * stand-in volume while that really is the mount). The backend
   * (`storage_ux::get_volumes_config`) resolves where they are; no action is
   * offered for them here or anywhere else.
   */
  import { volumeRowLabel, type VolumeWithSize } from '$lib/volume-roles';

  interface Props {
    volumes: VolumeWithSize[];
    /** Why the local model files could not be located (`null`: located). */
    localModelsError?: string | null;
  }

  let { volumes, localModelsError = null }: Props = $props();
</script>

<ul class="pr-volumes-list">
  {#each volumes as v}
    <li data-testid="volume-row">
      <span class="pr-volumes-role">{volumeRowLabel(v.role)}</span>
      <code class="pr-volumes-mount">{v.mountpoint}</code>
      {#if v.size_human}
        <span class="pr-volumes-size">{v.size_human}</span>
      {/if}
      {#if v.display_only}
        <span class="pr-volumes-size" data-testid="volume-display-only">(display only — not movable)</span>
      {/if}
    </li>
  {/each}
</ul>
{#if localModelsError}
  <p class="pr-error" data-testid="local-models-error">
    Couldn't locate the local model files: {localModelsError}
  </p>
{/if}
