<script lang="ts">
  // The Store: the announced products (MAO in development, Transcrypt and
  // Coordination coming soon), plus any paid module the L0 catalog lists
  // later. The list is decided in `$lib/store-catalog`, pictures and colours
  // in `$lib/mascots`; every card is the shared `HomeToolCard`. Free and
  // bundled modules (the RL reranker included) are managed from the Modules
  // page, not sold here.
  //
  // No details drawer: an announced product has nothing to act on (its one
  // button is disabled) and a paid catalog module's one button opens the
  // Modules page, where install and licensing live.
  import { onMount } from 'svelte';
  import { goto } from '$app/navigation';
  import HomeToolCard from '$lib/components/HomeToolCard.svelte';
  import MascotCircle from '$lib/components/MascotCircle.svelte';
  import { modules } from '$lib/stores/modules';
  import { storeCardView, storeEntries } from '$lib/store-catalog';
  import { DEFAULT_ACCENT, inkOn, mascotFor } from '$lib/mascots';

  onMount(() => {
    // The catalog-fetch machinery stays: a paid module published to L0
    // renders here without a launcher change.
    modules.loadCatalog();
  });

  const cards = $derived(
    storeEntries($modules.catalog).map((entry) => {
      const mascot = mascotFor(entry.id);
      return {
        entry,
        mascot,
        ink: inkOn(mascot?.accent ?? DEFAULT_ACCENT),
        view: storeCardView(entry),
      };
    }),
  );

  const storeMascot = mascotFor('store');

  function openInModules() {
    void goto('/modules');
  }
</script>

<svelte:head>
  <title>Store — VCT Launcher</title>
</svelte:head>

<div class="page">
  <div class="main-inner">
    <header class="store-head">
      <MascotCircle image={storeMascot?.image ?? null} accent={storeMascot?.accent ?? null} name="Store" size={132} />
      <h1 class="visually-hidden">Store</h1>
    </header>

    <div class="cards">
      {#each cards as c (c.entry.id)}
        <HomeToolCard
          name={c.entry.name}
          image={c.mascot?.image ?? null}
          accent={c.mascot?.accent ?? null}
          ink={c.ink}
          summary={c.entry.desc}
          description={c.entry.desc}
          statusLabel={c.entry.statusLabel}
          statusTone={c.view.statusTone}
          primary={c.view.primary}
          openLabel={c.view.openLabel}
          onPrimary={openInModules}
        />
      {/each}
    </div>
  </div>
</div>

<style>
  .page {
    height: 100%;
    overflow-y: auto;
    overflow-x: hidden;
  }
  .main-inner {
    padding: 26px 28px;
  }
  .store-head {
    display: flex;
    justify-content: center;
    margin-bottom: 22px;
  }
  .cards {
    display: flex;
    flex-wrap: wrap;
    justify-content: center;
    gap: 18px;
    max-width: 1100px;
    margin: 0 auto;
  }
  .visually-hidden {
    position: absolute;
    width: 1px;
    height: 1px;
    padding: 0;
    margin: -1px;
    overflow: hidden;
    clip: rect(0, 0, 0, 0);
    white-space: nowrap;
    border: 0;
  }
</style>
