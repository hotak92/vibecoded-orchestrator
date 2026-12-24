<script lang="ts">
  // The "Safe add" checkbox (v0.2.63), shared by "+ Add Project"
  // (ProjectSelector) and "Add several projects" (BulkImportProjectsModal).
  // Default OFF. Protects a possibly-committed project-root .env and keeps
  // VCO files out of the repo's commits.
  let {
    checked = $bindable(false),
    disabled = false,
    id = 'safe-add-hint',
  }: { checked?: boolean; disabled?: boolean; id?: string } = $props();
</script>

<div class="safe-add">
  <label class="safe-add-row">
    <input type="checkbox" bind:checked {disabled} aria-describedby={id} />
    <span class="safe-add-label">Safe add</span>
  </label>
  <p
    class="safe-add-hint"
    {id}
    title="Don't merge VCO config into this project's existing .env — write a reference + a deferral for the project's agent to resolve, and keep VCO files out of your commits via .git/info/exclude (not .gitignore)."
  >
    Don't merge VCO config into this project's existing
    <code>.env</code> — write a <code>.env.vco.reference</code> + a
    deferral for the project's agent to resolve, and keep VCO files out
    of your commits.
  </p>
</div>

<style>
  .safe-add {
    margin-bottom: 14px;
  }
  .safe-add-row {
    display: flex;
    align-items: center;
    gap: 8px;
    cursor: pointer;
  }
  .safe-add-row input[type='checkbox'] {
    width: 15px;
    height: 15px;
    accent-color: var(--color-teal, #00bfa6);
    cursor: pointer;
  }
  .safe-add-label {
    font-size: 12px;
    font-weight: 600;
    color: var(--color-text);
  }
  .safe-add-hint {
    font-size: 11px;
    color: var(--color-mid);
    margin: 4px 0 0;
  }
  .safe-add-hint code {
    font-family: 'JetBrains Mono', 'Fira Code', monospace;
    font-size: 10px;
  }
</style>
