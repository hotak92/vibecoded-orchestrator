<script lang="ts">
  // Admin feature flags (owner decision 2026-12-06).
  //
  // This page used to render three placeholder flags as always-on, disabled
  // switches, none of which had a backend. Showing users a toggle ON for a
  // feature that does not exist is a promise the code cannot keep, so the
  // placeholders are gone and the route renders an honest empty state. The
  // route stays reachable (it is a real admin surface awaiting its backend)
  // but is no longer linked from the nav.
</script>

<div class="page">
  <div class="hero">
    <div class="mascot" aria-hidden="true">
      <img src="/mascot/launcher.webp" alt="" width="112" height="112" />
    </div>
    <h1>Feature flags</h1>
    <p class="sub">Admin-only toggles for pre-release modules and dev affordances.</p>
  </div>

  <div class="empty" role="status" data-testid="feature-flags-empty">
    <h2>No feature flags available</h2>
    <p>When VCO ships a flag with a working backend, it will appear here.</p>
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
  .empty {
    max-width: 560px;
    margin: 0 auto;
    padding: 22px 20px;
    text-align: center;
    border: 1px solid var(--color-border);
    border-radius: 12px;
    background: rgba(255, 255, 255, 0.03);
  }
  .empty h2 { margin: 0 0 6px; font-size: 15px; font-weight: 700; }
  .empty p { margin: 0; color: var(--color-mid); font-size: 13px; line-height: 1.5; }
</style>
