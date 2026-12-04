<script lang="ts">
  // Admin feature flags (approved mockup 2026-12-04): one card per flag
  // with a plain description, scope, switch and status pill. There is still
  // no backend behind these flags: the switches show the current state
  // (every flag is on for the admin tier, which is the only tier that can
  // open this route) and stay disabled until the backend exists. The tier
  // gate in the admin layout enforces access; this page just renders.
  import Switch from '$lib/layout/Switch.svelte';

  interface Flag {
    name: string;
    description: string;
    scope: string;
    state: string;
    accent: string;
  }

  const FLAGS: Flag[] = [
    {
      name: 'Pre-release modules in catalog',
      description: 'Shows modules that are not released yet in the Store catalog, so they can be tested before users see them.',
      scope: 'admin tier unlocks all',
      state: 'Visible',
      accent: '#FFC857',
    },
    {
      name: 'Dev console in MCP dashboard',
      description: 'Adds a console to the Custom MCP servers page to send raw requests to a server and read its replies.',
      scope: 'admin tier',
      state: 'Visible',
      accent: 'var(--color-teal)',
    },
    {
      name: 'License issuance test routes',
      description: 'Test routes that issue licenses, to try activation flows without a real purchase. Never for end users.',
      scope: 'admin tier',
      state: 'Visible',
      accent: '#FF5D73',
    },
  ];
</script>

<div class="page">
  <div class="hero">
    <div class="mascot" aria-hidden="true">
      <img src="/mascot/launcher.webp" alt="" width="112" height="112" />
    </div>
    <h1>Feature flags</h1>
    <p class="sub">Admin-only toggles for pre-release modules and dev affordances.</p>
  </div>

  <div class="banner" role="note">
    Backend implementation pending: the switches show the current state and cannot be changed yet.
  </div>

  <div class="flags">
    {#each FLAGS as f (f.name)}
      <article class="flag" style:--accent={f.accent}>
        <h2>
          <span>{f.name}</span>
          <Switch checked={true} disabled label={`${f.name} (cannot be changed yet)`} />
        </h2>
        <p>{f.description}</p>
        <div class="ft">
          <span class="pill scope">Scope: {f.scope}</span>
          <span class="pill ok">{f.state}</span>
          <span class="pill">Backend pending</span>
        </div>
      </article>
    {/each}
  </div>
</div>

<style>
  .page { padding: 24px 28px 60px; max-width: 1300px; margin: 0 auto; }
  .hero { text-align: center; margin-bottom: 18px; }
  /* Page mascot: the launcher illustration in a 132 px circle, like the
     Projects page and the Home tool cards. */
  .mascot {
    width: 132px;
    height: 132px;
    margin: 0 auto 14px;
    border-radius: 50%;
    display: grid;
    place-items: center;
    background: radial-gradient(circle, rgba(123, 95, 255, 0.28), rgba(123, 95, 255, 0.08) 70%, transparent);
    box-shadow: 0 0 36px rgba(123, 95, 255, 0.35);
  }
  .mascot img { width: 112px; height: 112px; object-fit: contain; }
  h1 { margin: 0 0 6px; font-size: 22px; font-weight: 800; }
  .sub { margin: 0; color: var(--color-mid); font-size: 13px; }
  .banner {
    max-width: 900px;
    margin: 0 auto 18px;
    padding: 10px 14px;
    border-radius: 10px;
    background: rgba(255, 200, 87, 0.08);
    border: 1px solid rgba(255, 200, 87, 0.3);
    color: #ffc857;
    font-size: 12.5px;
    text-align: center;
  }
  .flags {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
    gap: 14px;
  }
  .flag {
    display: flex;
    flex-direction: column;
    gap: 10px;
    padding: 16px;
    border: 1px solid var(--color-border);
    border-top: 3px solid var(--accent);
    border-radius: 12px;
    background: rgba(255, 255, 255, 0.03);
  }
  .flag h2 {
    margin: 0;
    font-size: 15px;
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
  }
  .flag p { margin: 0; color: var(--color-mid); font-size: 13px; line-height: 1.5; }
  .ft { display: flex; gap: 6px; flex-wrap: wrap; margin-top: auto; }
  .pill {
    font-size: 11px;
    padding: 2px 8px;
    border-radius: 999px;
    border: 1px solid var(--color-border);
    color: var(--color-mid);
  }
  .pill.scope { color: #c9bcff; border-color: rgba(123, 95, 255, 0.45); }
  .pill.ok { color: var(--color-teal); border-color: rgba(0, 191, 166, 0.4); }
</style>
