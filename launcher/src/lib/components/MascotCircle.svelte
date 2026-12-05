<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // A mascot picture in a circle with a ring and a soft glow in its accent
  // colour (Home and Store cards, the details drawer, page headers). Which
  // picture and colour belong to which tool is decided in `$lib/mascots`.
  // With no picture, a neutral circle with the name's initial is drawn
  // instead: no invented art.
  //
  // Decorative: the picture repeats the name written next to it, so it has
  // an empty alt and the fallback letter is hidden from screen readers.

  interface Props {
    image: string | null;
    /** Ring / glow colour (hex); null = neutral. */
    accent: string | null;
    /** Diameter in px. */
    size?: number;
    /** Name the fallback initial is taken from. */
    name?: string;
  }

  let { image, accent, size = 132, name = '' }: Props = $props();

  const ring = $derived(Math.max(2, Math.round(size / 48)));
  const initial = $derived((name.trim().charAt(0) || '?').toUpperCase());
</script>

<div
  class="mascot"
  class:mascot-neutral={!accent}
  style:--mascot-size="{size}px"
  style:--mascot-ring="{ring}px"
  style:--mascot-accent={accent ?? 'rgba(255, 255, 255, 0.14)'}
  aria-hidden="true"
>
  {#if image}
    <img src={image} alt="" draggable="false" loading="lazy" decoding="async" />
  {:else}
    <span class="mascot-initial">{initial}</span>
  {/if}
</div>

<style>
  .mascot {
    width: var(--mascot-size);
    height: var(--mascot-size);
    flex: none;
    border-radius: 50%;
    display: grid;
    place-items: center;
    overflow: hidden;
    border: var(--mascot-ring) solid var(--mascot-accent);
    background: radial-gradient(
      circle,
      color-mix(in srgb, var(--mascot-accent) 22%, transparent),
      rgba(255, 255, 255, 0.02) 72%
    );
    box-shadow:
      0 0 22px color-mix(in srgb, var(--mascot-accent) 38%, transparent),
      inset 0 0 18px color-mix(in srgb, var(--mascot-accent) 16%, transparent);
  }

  .mascot-neutral {
    background: rgba(255, 255, 255, 0.04);
    box-shadow: none;
  }

  img {
    width: 100%;
    height: 100%;
    object-fit: cover;
    user-select: none;
    -webkit-user-drag: none;
    pointer-events: none;
  }

  .mascot-initial {
    font-size: calc(var(--mascot-size) * 0.36);
    font-weight: 800;
    color: var(--color-mid);
  }
</style>
