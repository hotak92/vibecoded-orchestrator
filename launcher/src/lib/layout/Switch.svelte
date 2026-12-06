<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<script lang="ts">
  // On/off switch for the Hub-style advanced pages (Telemetry consent,
  // Feature flags). A native checkbox with role="switch", so keyboard
  // (Space) and screen readers work with no extra script.
  interface Props {
    checked: boolean;
    disabled?: boolean;
    /** Accessible name when there is no visible <label> around it. */
    label?: string;
    /** May return a promise (a save); the switch shows `checked` again once
     *  it settles, so a refused save does not leave it looking changed. */
    onChange?: (checked: boolean) => void | Promise<unknown>;
  }
  let { checked, disabled = false, label, onChange }: Props = $props();

  // The parent owns the state: when the change was not applied (the save
  // failed and `checked` did not move), the native input is put back to
  // `checked` (review M4: it kept the toggled look while the backend
  // refused the change).
  async function onInputChange(e: Event) {
    const input = e.target as HTMLInputElement;
    try {
      await onChange?.(input.checked);
    } catch {
      // The parent reports its own errors; the switch only re-syncs.
    }
    input.checked = checked;
  }
</script>

<span class="sw">
  <input
    type="checkbox"
    role="switch"
    {checked}
    {disabled}
    aria-label={label}
    aria-checked={checked}
    onchange={onInputChange}
  />
  <span class="track" aria-hidden="true"></span>
</span>

<style>
  .sw {
    position: relative;
    display: inline-block;
    width: 38px;
    height: 22px;
    flex-shrink: 0;
  }
  input {
    position: absolute;
    inset: 0;
    margin: 0;
    opacity: 0;
    cursor: pointer;
    z-index: 1;
  }
  input:disabled { cursor: not-allowed; }
  .track {
    position: absolute;
    inset: 0;
    border-radius: 999px;
    background: rgba(255, 255, 255, 0.12);
    border: 1px solid var(--color-border);
    transition: background 0.15s ease;
  }
  .track::after {
    content: '';
    position: absolute;
    top: 2px;
    left: 2px;
    width: 16px;
    height: 16px;
    border-radius: 50%;
    background: #fff;
    transition: transform 0.15s ease;
  }
  input:checked + .track { background: var(--color-teal); border-color: var(--color-teal); }
  input:checked + .track::after { transform: translateX(16px); }
  input:disabled + .track { opacity: 0.55; }
  input:focus-visible + .track { outline: 2px solid rgba(141, 180, 255, 0.8); outline-offset: 2px; }
</style>
