<script lang="ts">
  import { onMount, onDestroy } from 'svelte';
  import { goto } from '$app/navigation';
  import { invoke, safeInvoke, listen as tauriListen } from '$lib/tauri';
  // v0.2.100 (WP-16): every READ this page makes goes through the ONE loader
  // registry; eager loaders run at mount (budgeted), the rest when their
  // section scrolls into view. See `$lib/preferences/README.md`.
  import {
    PREF_LOADERS,
    createPreferenceLoaders,
    lazySection,
    RL_LOCAL_OFF_KEY,
    APP_STATE_KEY_RL_LOCAL_LOGGING_DISABLED_GLOBAL,
    APP_STATE_KEY_RL_ONLINE_TRAINING_DISABLED_GLOBAL,
    APP_STATE_KEY_KG_SUMMARY_CONSENT,
    APP_STATE_KEY_KG_SUMMARY_MODEL,
    APP_STATE_KEY_KG_SUMMARY_OVERRIDE,
    APP_STATE_KEY_KG_SUMMARY_OLLAMA_MODEL,
    APP_STATE_KEY_CODE_EMBED_OVERRIDE,
    APP_STATE_KEY_CODE_EMBED_OPENAI_MODEL,
    APP_STATE_KEY_CODE_EMBED_OLLAMA_MODEL,
    APP_STATE_KEY_OPENAI_EMBEDDINGS_CONSENT,
    APP_STATE_KEY_ACTIVE_EMBEDDING,
    APP_STATE_KEY_GATEWAY_API_KEY_FALLBACK,
    OLLAMA_URL,
  } from '$lib/preferences/loaders';
  import { parseSummaryTiers, type SummaryTier } from '$lib/preferences/summary_tiers';
  import {
    kgReviewerModelHint,
    kgReviewerModelOptions,
    kgReviewerModelToastText,
    type KgReviewerModelInfo,
  } from '$lib/preferences/kg_reviewer_model';
  import { get } from 'svelte/store';
  import { projects, selectedProject } from '$lib/stores/projects';
  import { toast } from '$lib/stores/toast';
  import { ui } from '$lib/stores/ui';
  // Profile section relocated from the now-deleted user-icon Settings
  // popover. The `auth` store handles the Supabase profile write. (The
  // former localStorage-only Downloads prefs were removed — they had no
  // backend consumer; the Startup section below wires the one real knob,
  // hub boot autostart.)
  import { auth, currentUser } from '$lib/stores/auth';
  import Toast from '$lib/components/Toast.svelte';
  import Dropdown from '$lib/components/Dropdown.svelte';
  // v0.2.91 WP-L (decision #22): ONE component, two scopes. Mounted here
  // with scope="global" for the HOST-WIDE DEFAULTS, and on each project's
  // Settings tab with scope="project" for that project's own choices.
  import DualWriteFlagsPanel from '$lib/project-state/DualWriteFlagsPanel.svelte';
  import KgEmbedStatus from '$lib/preferences/KgEmbedStatus.svelte';
  import OllamaIdleUnload from '$lib/preferences/OllamaIdleUnload.svelte';
  import LocalSummaryModel from '$lib/preferences/LocalSummaryModel.svelte';
  import OwedWorkQueue from '$lib/preferences/OwedWorkQueue.svelte';
  // Machine-global Artifact-tool switch. Own component (this page is already
  // ~4k lines) and, unlike everything else here, it edits CLAUDE CODE's own
  // user-scope settings file rather than launcher.db — see
  // `$lib/artifact-tool` for the decision logic and
  // `commands/artifact_tool.rs` for the merge discipline that file demands.
  import ArtifactToolPanel from '$lib/components/ArtifactToolPanel.svelte';
  // Page layout (owner-approved mockup): plain groups for everyone, the
  // technical sections only with the top bar's "Advanced settings" switch.
  import { advancedMode } from '$lib/stores/advanced-mode';
  import PrefsGroup from '$lib/preferences/PrefsGroup.svelte';
  import PrefsHelp from '$lib/preferences/PrefsHelp.svelte';
  import PrefsUpdatesRow from '$lib/preferences/PrefsUpdatesRow.svelte';
  import ModelProvidersCard from '$lib/components/ModelProvidersCard.svelte';
  import SubscriptionUsageCard from '$lib/components/SubscriptionUsageCard.svelte';
  import { focusOnMount, focusTrap } from '$lib/actions/focusManagement';
  import {
    DEFAULT_SESSION_AUTOSTART,
    resolveSessionAutostart,
    sessionAutostartHint,
  } from '$lib/session-autostart';
  import {
    DEFAULT_ENGINE_AUTOSTART,
    resolveEngineAutostart,
    engineAutostartHint,
  } from '$lib/engine-autostart';
  import {
    DEFAULT_SERVICES_WATCHER,
    resolveServicesWatcher,
    servicesWatcherHint,
  } from '$lib/services-watcher';
  import {
    resolveModuleUpdateAutoCheck,
    moduleUpdateAutoCheckHint,
    DEFAULT_MODULE_UPDATE_AUTO_CHECK,
  } from '$lib/module-update-autocheck';
  import { setModuleUpdateAutoCheckEnabled } from '$lib/api/module_updates';
  import { refreshAllProjectsEnvAction } from '$lib/project-state/all-projects-env';
  import type {
    EmbeddingCatalog,
    ModelChoice,
    DefaultEmbeddingModels,
  } from '$lib/types/embedding-catalog';
  import type { TelemetryStatus, ConsentFlags } from '$lib/types/project-state';

  // ── Window behaviour (v0.2.91 WP-F2, user decisions #2 / #3) ────────
  //
  // These three toggles are LAUNCHER-GLOBAL: they describe what the X and
  // minimize buttons do, which has nothing to do with whichever project
  // happens to be selected. Until v0.2.91 they were persisted per selected
  // project (`set_setting_v2`, module `launcher`) and read by NOTHING — the
  // page promised "Close button minimizes to tray", defaulted ON, while the
  // window handler unconditionally showed the quit dialog. They now write to
  // launcher.db `app_state` through a dedicated command that also refreshes
  // the running window handler's cache, so a toggle takes effect immediately.
  //
  // `consumer` is not decoration: `tests/test_v0291_pref_keys_have_consumers.py`
  // asserts every key below is actually read by that Rust symbol. A toggle
  // that persists a value nobody reads is a shipped lie, and that invariant is
  // what stops the next one from being added.
  //
  // REMOVED in v0.2.91 (same wire-or-delete ruling, applied to the keys the
  // ruling did not enumerate — all three had zero consumers repo-wide):
  //   · `auto_update_enabled`  — the REAL, wired toggle lives one click away
  //     on Preferences → Updates (`get/set_auto_check_enabled`). This copy
  //     wrote an unread `module_settings` row and could visibly contradict it.
  //   · `logging_level`        — no logging subsystem has ever read it.
  //   · `default_embedding_mode` — superseded by the "Default embedding
  //     models" pickers further down this same page
  //     (`get/set_default_embedding_models`).
  const WINDOW_PREF_KEYS = [
    {
      key: 'tray_close_to_tray',
      label: 'Close button reduces to tray (doesn\'t exit)',
      hint: 'Default. The launcher keeps running so Weaviate, Ollama and the hub stay available to your other tools. Quit for real from the tray icon: right-click → Quit.',
      consumer: 'APP_STATE_CLOSE_TO_TRAY',
    },
    {
      key: 'tray_minimize_to_tray',
      label: 'Minimize button reduces to tray too',
      hint: 'Off by default — the minimize button goes to the taskbar like any other window.',
      consumer: 'APP_STATE_MINIMIZE_TO_TRAY',
    },
    {
      key: 'tray_start_minimized',
      label: 'Start launcher hidden in the tray',
      hint: 'The window is not shown at startup; left-click the tray icon to open it.',
      consumer: 'APP_STATE_START_MINIMIZED',
    },
  ];

  interface TrayWindowPrefs {
    close_to_tray: boolean;
    minimize_to_tray: boolean;
    start_minimized: boolean;
  }

  let windowPrefs = $state<Record<string, boolean>>({});
  let windowPrefsLoading = $state(true);

  // Onboarding re-trigger state
  let showOnboardingConfirm = $state(false);

  // ── GitHub access token (Manage Token UI, wired 2026-05-09) ───────
  // Reads via has_github_pat / get_github_pat_preview, writes via
  // register_github_pat (with EXISTS_DIFFERENT: replace-guard), clears
  // via clear_github_pat. Token is stored in the OS keychain — never
  // displayed in clear, never written to GUI-readable files.
  const PAT_REPLACE_GUARD = 'EXISTS_DIFFERENT:';
  let patPresent = $state(false);
  let patPreview = $state<string | null>(null);
  let patEditing = $state(false);
  let patNewValue = $state('');
  let patSaving = $state(false);
  let patError = $state<string | null>(null);
  let patClearing = $state(false);
  let showPatClearConfirm = $state(false);

  async function loadPat() {
    try {
      const r = await PREF_LOADERS.pat.load();
      patPresent = r.present;
      patPreview = r.preview;
    } catch (e) {
      patError = String(e);
    }
  }

  async function savePat() {
    patError = null;
    const token = patNewValue.trim();
    if (!token) {
      patError = 'Token is empty.';
      return;
    }
    patSaving = true;
    try {
      try {
        await invoke('register_github_pat', { token, force: false });
      } catch (e) {
        const msg = String(e);
        if (msg.startsWith(PAT_REPLACE_GUARD)) {
          const reason = msg.slice(PAT_REPLACE_GUARD.length).trim()
            || 'A different GitHub token is already saved.';
          if (!confirm(`${reason}\n\nReplace the existing token?`)) {
            patError = 'Token not saved (existing keychain entry kept).';
            return;
          }
          await invoke('register_github_pat', { token, force: true });
        } else {
          throw e;
        }
      }
      patNewValue = '';
      patEditing = false;
      await loadPat();
      toast.success('GitHub token saved');
    } catch (e) {
      patError = String(e);
    } finally {
      patSaving = false;
    }
  }

  async function clearPat() {
    showPatClearConfirm = false;
    patClearing = true;
    patError = null;
    try {
      await invoke('clear_github_pat');
      await loadPat();
      toast.success('GitHub token removed');
    } catch (e) {
      patError = String(e);
    } finally {
      patClearing = false;
    }
  }

  // ── Hardware re-detection (Bug B, v0.2.5) ──────────────────────────
  // Two-stage UX:
  //   1. "Re-detect hardware" → runs detect_system server-side, persists
  //      a fresh snapshot, returns a diff against the previous snapshot.
  //   2. If changed_fields is non-empty, surface "Apply reconfiguration"
  //      which spawns `install.py --update <flags>` from the known
  //      install path and streams progress events into a log panel.
  // Mirror of the Rust `HardwareSnapshot` (launcher/src-tauri/src/commands/
  // installer.rs). Extra fields beyond the original v0.2.8 shape are
  // optional in the TS interface because pre-v0.2.9 snapshots persisted
  // before these fields existed and serde defaults them on read.
  // - vram_gb / gpu_mode_decided: v0.2.9 (Bug K, VRAM threshold)
  // - has_amd_gpu:                v0.2.20 (AMD/ROCm support)
  // - gpus / chosen_gpu_name:     v0.2.68 (Defect Y, multi-GPU / iGPU-aware)
  interface GpuCandidate {
    vendor: string; // 'nvidia' | 'amd' | 'intel' | 'unknown'
    name: string;
    vram_gb: number;
    is_integrated: boolean;
  }
  interface HardwareSnapshot {
    has_nvidia_gpu: boolean;
    gpu_name: string;
    has_apple_silicon: boolean;
    ram_gb: number;
    use_gpu: boolean;
    low_resource: boolean;
    vram_gb?: number;
    has_amd_gpu?: boolean;
    gpu_mode_decided?: 'cuda' | 'rocm' | 'cpu' | 'metal';
    // v0.2.68: full GPU enumeration (before Intel/iGPU filtering) + the
    // chosen discrete card's name. Optional for backward-compat with
    // snapshots persisted before v0.2.68 (serde defaults them on read).
    gpus?: GpuCandidate[];
    chosen_gpu_name?: string;
  }
  interface HardwareDetectionDiff {
    before: HardwareSnapshot | null;
    after: HardwareSnapshot;
    changed_fields: string[];
  }
  interface ReconfigReport {
    success: boolean;
    exit_code: number;
    log_path: string;
  }

  let hwDiff = $state<HardwareDetectionDiff | null>(null);
  let hwDetecting = $state(false);
  let hwApplying = $state(false);
  let hwError = $state<string | null>(null);
  let hwLog = $state<string[]>([]);
  let hwLastReport = $state<ReconfigReport | null>(null);
  let unlistenHwProgress: (() => void) | null = null;

  async function loadInitialHardwareSnapshot() {
    // Render the persisted snapshot (seeded at first boot) so the user
    // sees the current hardware fingerprint even before clicking
    // Re-detect. Soft-fail: an empty / missing app_state row just leaves
    // the section in the "no snapshot yet" state.
    const raw = await PREF_LOADERS.hardwareSnapshot.load();
    if (raw && raw.is_set && raw.value) {
      try {
        const snap = JSON.parse(raw.value) as HardwareSnapshot;
        hwDiff = { before: null, after: snap, changed_fields: [] };
      } catch {
        // Corrupted row — ignore; the next Re-detect will overwrite it.
      }
    }
  }

  async function redetectHardware() {
    hwError = null;
    hwDetecting = true;
    try {
      const diff = await invoke<HardwareDetectionDiff>('redetect_hardware');
      hwDiff = diff;
      if (diff.changed_fields.length === 0) {
        toast.success('Hardware unchanged');
      } else {
        toast.success(`Hardware changed (${diff.changed_fields.length} field(s))`);
      }
    } catch (e) {
      hwError = String(e);
      toast.error(e);
    } finally {
      hwDetecting = false;
    }
  }

  async function applyHardwareReconfig() {
    hwError = null;
    hwLog = [];
    hwLastReport = null;
    hwApplying = true;
    try {
      // Subscribe to progress events for the duration of this run.
      unlistenHwProgress = await tauriListen<string>(
        'hardware_reconfig_progress',
        (event) => {
          hwLog = [...hwLog, event.payload];
        },
      );
      const report = await invoke<ReconfigReport>('apply_hardware_reconfig');
      hwLastReport = report;
      if (report.success) {
        toast.success('Hardware reconfiguration complete');
      } else {
        toast.error(`Reconfiguration failed (exit ${report.exit_code})`);
      }
    } catch (e) {
      hwError = String(e);
      toast.error(e);
    } finally {
      hwApplying = false;
      if (unlistenHwProgress) {
        unlistenHwProgress();
        unlistenHwProgress = null;
      }
    }
  }

  function formatHwField(name: string, snap: HardwareSnapshot | null): string {
    if (!snap) return '—';
    switch (name) {
      case 'has_nvidia_gpu': return snap.has_nvidia_gpu ? 'yes' : 'no';
      case 'has_amd_gpu': return snap.has_amd_gpu ? 'yes' : 'no';
      case 'gpu_name': return snap.gpu_name || '(none)';
      case 'chosen_gpu_name':
        // v0.2.68: the GPU actually selected (most-capable usable discrete
        // card, after dropping Intel + iGPUs). Falls back to the legacy
        // gpu_name for pre-v0.2.68 snapshots that lack the field.
        return snap.chosen_gpu_name || snap.gpu_name || '(none)';
      case 'gpus': {
        // v0.2.68: summarise the enumeration — "using X (16.0 GB); ignored
        // Intel UHD [integrated]". Empty for pre-v0.2.68 snapshots.
        const list = snap.gpus ?? [];
        if (list.length === 0) return '—';
        const chosenName = snap.chosen_gpu_name || snap.gpu_name;
        const usable = list.filter(g => g.vendor !== 'intel' && !g.is_integrated);
        const ignored = list.filter(g => g.vendor === 'intel' || g.is_integrated);
        const parts: string[] = [];
        if (list.length > 1) parts.push(`found ${list.length} GPUs`);
        if (chosenName) parts.push(`using ${chosenName}`);
        else if (usable.length === 0) parts.push('no usable discrete GPU (CPU)');
        if (ignored.length > 0) {
          const ign = ignored
            .map(g => `${g.name || g.vendor}${g.vendor === 'intel' ? ' [Intel, unsupported]' : ' [integrated]'}`)
            .join(', ');
          parts.push(`ignored: ${ign}`);
        }
        return parts.join('; ') || '—';
      }
      case 'has_apple_silicon': return snap.has_apple_silicon ? 'yes' : 'no';
      case 'ram_gb': return `${snap.ram_gb} GB`;
      case 'vram_gb':
        if (snap.vram_gb === undefined || snap.vram_gb === null) return '—';
        return snap.vram_gb > 0 ? `${snap.vram_gb.toFixed(1)} GB` : '(none)';
      case 'gpu_mode_decided':
        // 'cuda' / 'rocm' / 'cpu' / 'metal' — the wire string from the
        // Rust GpuMode enum (lowercase serde). v0.2.20 added rocm.
        switch (snap.gpu_mode_decided) {
          case 'cuda': return 'CUDA (NVIDIA)';
          case 'rocm': return 'ROCm (AMD)';
          case 'metal': return 'Metal (Apple Silicon)';
          case 'cpu': return 'CPU-only';
          default: return '—';
        }
      case 'use_gpu': return snap.use_gpu ? 'GPU' : 'CPU-only';
      case 'low_resource': return snap.low_resource ? 'low-resource mode' : 'standard';
      default: return '—';
    }
  }

  onDestroy(() => {
    if (unlistenHwProgress) {
      unlistenHwProgress();
      unlistenHwProgress = null;
    }
  });

  function confirmRerunOnboarding() {
    showOnboardingConfirm = false;
    ui.openOnboarding();
    goto('/');
  }

  // W3 / v0.2.16 (plan 0.9): manual re-arm of the legacy-collections
  // wizard. Resets the `legacy_codegraph_notice_dismissed` app_state
  // flag so the wizard re-detects on the next launcher start. The
  // companion auto-reset in `rebuild_code_graph` covers the
  // re-analyze pathway; this button is for users who want to force a
  // re-check WITHOUT triggering a fresh analyze.
  let legacyRechecking = $state(false);

  async function forceRecheckLegacy() {
    legacyRechecking = true;
    try {
      await invoke('force_recheck_legacy_codegraph');
      toast.success(
        'Wizard re-armed. Restart the launcher to re-detect legacy collections.',
      );
    } catch (e) {
      toast.error(e);
    } finally {
      legacyRechecking = false;
    }
  }

  // ── Default embedding models for new projects (v0.2.18 Commit 8) ──
  // Two dropdowns symmetric to install.py's preset-derived defaults.
  // Source of truth lives in `app_state.default_text_embedding` and
  // `default_code_embedding`. Values are model ids (e.g.
  // "qwen3-embedding:0.6b", "openai-text-embedding-3-small") — the
  // same strings consumed by `vco_lib.embedding_service` for slot
  // resolution. The dropdowns are populated from the live catalog
  // (`get_embedding_catalog`) so users can only pick what their
  // machine can actually serve.
  let embCatalog = $state<EmbeddingCatalog | null>(null);
  let embCatalogError = $state<string | null>(null);
  let defaultTextModel = $state<string>('');
  let defaultCodeModel = $state<string>('');
  // v0.2.102 W6-B (F4): the "Detected backend" readout in the Code Graph
  // Embeddings section renders THIS snapshot of the code row, captured at
  // load — never `defaultCodeModel`, which is the same row BUT also the
  // live value of the "Default code embedding" Dropdown above, so binding
  // the readout to it made the "install-time detected" line follow the
  // user's in-progress dropdown pick.
  let detectedCodeModel = $state<string>('');

  function buildEmbOptions(models: ModelChoice[]) {
    return models.map((m) => ({
      value: m.id,
      label: m.available_now ? m.label : `${m.label} (unavailable)`,
      disabled: !m.available_now,
    }));
  }

  async function loadEmbeddingCatalog() {
    embCatalogError = null;
    const r = await PREF_LOADERS.embeddingCatalog.load<EmbeddingCatalog, DefaultEmbeddingModels>();
    embCatalog = r.catalog;
    embCatalogError = r.catalogError;
    if (r.catalog?.errors && r.catalog.errors.length > 0) {
      embCatalogError = r.catalog.errors.join('; ');
    }
    // Soft: row absent (never set) is the common case on first boot —
    // leave fields empty so the dropdown shows the placeholder.
    if (r.defaults) {
      defaultTextModel = r.defaults.text_model ?? '';
      defaultCodeModel = r.defaults.code_model ?? '';
      detectedCodeModel = defaultCodeModel;
    }
  }

  /** Save the user's pick for the text-embedding default. Per the
   *  v0.2.18 locked rule, this is the EXPLICIT consent surface — no
   *  auto-switch fires elsewhere when an OpenAI key validates.
   *
   *  v0.2.102 W6-B (F3): the backend helper also stamps the CANONICAL
   *  `embedding.active_profile` (v0.2.68 Defect D) — the row the
   *  "Embedding profile (global)" select displays — so a successful save
   *  MUST re-read that select, or it keeps showing the stale profile
   *  while the row on disk changed. `refresh` re-runs the loader only if
   *  its section was already activated; if it wasn't, the section's own
   *  first activation reads the fresh row anyway.
   *  (F5): the text save fans into a machine-wide env re-projection (N
   *  serial subprocesses, on the blocking pool) — the busy state below
   *  keeps the Dropdown visibly disabled for the whole sweep. */
  async function saveDefaultTextEmbedding(value: string) {
    defaultTextSaving = true;
    try {
      await invoke('set_default_embedding_models', {
        textModel: value || null,
        codeModel: null,
      });
      defaultTextModel = value;
      loaders.refresh('activeEmbedding');
      toast.success('Default text embedding saved');
    } catch (e) {
      toast.error(e);
    } finally {
      defaultTextSaving = false;
    }
  }

  async function saveDefaultCodeEmbedding(value: string) {
    defaultCodeSaving = true;
    try {
      await invoke('set_default_embedding_models', {
        textModel: null,
        codeModel: value || null,
      });
      defaultCodeModel = value;
      toast.success('Default code embedding saved');
    } catch (e) {
      toast.error(e);
    } finally {
      defaultCodeSaving = false;
    }
  }

  // v0.2.102 W6-B (F5): busy states for the two default-embedding
  // Dropdowns. The TEXT path is a machine-wide sweep (every project's env
  // re-projected, N serial Python subprocesses) and can take a while on a
  // many-project machine; the CODE path is a single app_state write. Both
  // now disable their control + show a saving placeholder for the duration.
  let defaultTextSaving = $state(false);
  let defaultCodeSaving = $state(false);

  /**
   * v0.2.18 Commit 7 (2026-05-19): styled-modal confirmation for
   * "set OpenAI as default for new projects".
   *
   * Replaces the native `window.confirm()` originally staged by Commit 8
   * (AGENT-DROPDOWNS) at the wave-handoff seam. Commit 7 owns the OpenAI
   * Apply path now, so the consent surface is the same focus-trapped
   * Svelte modal pattern as `showOnboardingConfirm` / `showPatClearConfirm`.
   *
   * Contract:
   *   - Resolves `true`  iff the user clicked "Yes, set as default".
   *   - Resolves `false` on "No, keep current", ESC, or click-outside.
   *   - Caller is responsible for the actual `set_default_embedding_models`
   *     write (we just gather consent here).
   *
   * The global `window.__vct_confirm_set_openai_default` indirection
   * staged by Commit 8 is REMOVED — Commit 7 calls this function
   * directly from `applyOpenAiKey` below. The locked v0.2.18 rule
   * (no auto-switch) is still enforced because the function is the
   * only call site that calls `set_default_embedding_models` with
   * openai-* ids.
   */
  let openaiConfirm = $state<{
    open: boolean;
    textModelId: string;
    codeModelId: string;
    resolve: ((v: boolean) => void) | null;
  }>({ open: false, textModelId: '', codeModelId: '', resolve: null });

  function confirmSetOpenAiAsDefault(
    textModelId: string,
    codeModelId: string,
  ): Promise<boolean> {
    return new Promise<boolean>((resolve) => {
      openaiConfirm = {
        open: true,
        textModelId,
        codeModelId,
        resolve,
      };
    });
  }

  function closeOpenaiConfirm(decision: boolean) {
    const resolver = openaiConfirm.resolve;
    openaiConfirm = {
      open: false,
      textModelId: '',
      codeModelId: '',
      resolve: null,
    };
    if (resolver) resolver(decision);
  }

  function handleOpenaiConfirmKey(e: KeyboardEvent) {
    // ESC closes with `false` — matches click-outside semantics.
    if (e.key === 'Escape') {
      e.preventDefault();
      closeOpenaiConfirm(false);
    }
  }

  // Focus management for the "Set OpenAI as default?" confirm modal —
  // `focusOnMount` (primary-action autofocus) + `focusTrap` (Tab/Shift+Tab
  // cycling) are imported from `$lib/actions/focusManagement` so other
  // modals in the launcher can share the same a11y semantics. Lifted out
  // in v0.2.18 cleanup commit; original implementation landed inline
  // here with Commit 7.

  // ── OpenAI API key (v0.2.18 Commit 7) ──────────────────────────────────
  // Symmetric to the GitHub PAT section above. Key lives in the OS
  // keychain (set via `register_openai_api_key`), pre-fill is masked
  // (via `get_openai_api_key_preview`), Re-check uses keychain rather
  // than the input (via `recheck_openai_validity`), Clear removes both
  // keychain + `openai_was_valid` / `openai_fallback_pending` state
  // breadcrumbs (via `clear_openai_api_key`). The post-Apply consent
  // for "use as default for new projects" goes through the styled
  // modal above — no native confirm().
  type OpenaiStatus =
    | { kind: 'idle' }
    | { kind: 'unvalidated' }      // key present in keychain, not yet checked
    | { kind: 'valid'; model: string; rateLimited: boolean }
    | { kind: 'previously_valid_failing'; reason: string; httpStatus: number | null }
    | { kind: 'invalid'; reason: string; httpStatus: number | null }
    | { kind: 'error'; detail: string }
    | { kind: 'working' };

  let openaiPresent = $state(false);
  let openaiPreview = $state<string | null>(null);
  let openaiInput = $state('');
  let openaiShow = $state(false);       // toggle masked → text
  let openaiStatus = $state<OpenaiStatus>({ kind: 'idle' });
  let openaiBusy = $state(false);       // shared Apply / Re-check / Clear spinner gate

  /** Discriminated union mirroring `OpenAiValidationResult` in
   *  `commands::openai_cmd`. Status field is the tag. */
  type OpenAiValidationResult =
    | { status: 'valid'; model: string; rate_limited: boolean }
    | { status: 'invalid'; reason: string; http_status: number | null }
    | { status: 'error'; detail: string };

  /** Pre-fill the row when the section opens (registry key `openAi`). If a key is present in the keychain we
   *  show a masked placeholder (•••• prefix) so the user understands
   *  there's a key without exposing it; if absent we leave the input
   *  empty. Soft-fail: a keychain read error renders as "no key" plus
   *  an error status — same UX as Clear having just succeeded.
   *
   *  This also seeds `openaiStatus` to `unvalidated` so the user sees
   *  "Stored — click Re-check to verify" rather than the blank `idle`
   *  state when they reopen the page after registering a key in a
   *  prior session. */
  async function loadOpenAi() {
    openaiStatus = { kind: 'idle' };
    let r: { present: boolean; preview: string | null };
    try {
      r = await PREF_LOADERS.openAi.load();
    } catch (e) {
      openaiPresent = false;
      openaiStatus = { kind: 'error', detail: String(e) };
      return;
    }
    openaiPresent = r.present;
    if (openaiPresent) {
      openaiPreview = r.preview;
      // Show a masked placeholder so Apply / Re-check make sense to
      // the user without having to retype the key. The actual input
      // value stays empty — typing replaces; submitting empty uses the
      // stored key via Re-check.
      openaiStatus = { kind: 'unvalidated' };
    } else {
      openaiPreview = null;
    }
  }

  /** Apply button:
   *   1. If input is empty AND a key is stored → re-check the stored key.
   *   2. If input is empty AND no key stored → show inline error.
   *   3. Else: register the typed key with `set_as_default=false` (we
   *      ALWAYS prompt the user separately via the styled modal — per
   *      the v0.2.18 locked rule, no auto-switch).
   *
   *  On success of (3), if the validation said `valid` we open the
   *  consent modal and, if the user says Yes, flip the default-
   *  embedding rows to openai-* ids. The catalog dropdowns above are
   *  re-loaded so the new defaults render. */
  async function applyOpenAiKey() {
    if (openaiBusy) return;
    const typed = openaiInput.trim();

    // (1)+(2): input empty
    if (typed === '') {
      if (openaiPresent) {
        await recheckOpenAi();
      } else {
        openaiStatus = {
          kind: 'invalid',
          reason: 'Enter an API key to Apply, or click Add token to start.',
          httpStatus: null,
        };
      }
      return;
    }

    openaiBusy = true;
    openaiStatus = { kind: 'working' };
    try {
      // (3) Validate + persist. The Rust command runs validation FIRST
      // and refuses to write if invalid, so a successful return implies
      // the keychain now holds a working key.
      const resp = await invoke<{ masked_key: string; default_set: boolean }>(
        'register_openai_api_key',
        { value: typed, setAsDefault: false },
      );
      // Re-read presence + preview from the keychain (the rust code
      // returns masked_key but we keep one source of truth for the
      // preview format).
      openaiPresent = true;
      openaiPreview = resp.masked_key;
      openaiInput = '';            // clear the input — keychain is now authoritative
      openaiShow = false;
      openaiStatus = {
        kind: 'valid',
        model: 'text-embedding-3-small',
        rateLimited: false,
      };
      toast.success('OpenAI key saved');

      // Consent prompt for "set as default for new projects". Locked
      // rule: NEVER auto-flip; always ask. The modal's Yes button is
      // the only path that calls set_default_embedding_models with
      // openai-* ids from this surface.
      const yes = await confirmSetOpenAiAsDefault(
        'openai-text-embedding-3-small',
        'openai-text-embedding-3-small',
      );
      if (yes) {
        try {
          await invoke('set_default_embedding_models', {
            textModel: 'openai-text-embedding-3-small',
            codeModel: 'openai-text-embedding-3-small',
          });
          toast.success('OpenAI set as default for new projects');
          // Refresh the dropdowns above so the new defaults render.
          await loadEmbeddingCatalog();
        } catch (e) {
          toast.error(`Failed to set defaults: ${e}`);
        }
      }
    } catch (e) {
      // Error or Invalid both surface as Err(_) at the Tauri boundary
      // for `register_openai_api_key`. The error string starts with
      // either "openai key validation failed:" (Invalid) or "openai
      // key validation error:" (network/timeout). Parse for the user-
      // friendly status.
      const msg = String(e);
      if (msg.startsWith('openai key validation failed:')) {
        openaiStatus = {
          kind: 'invalid',
          reason: msg.replace('openai key validation failed:', '').trim() ||
            'unknown reason',
          httpStatus: null,
        };
      } else if (msg.startsWith('openai key validation error:')) {
        openaiStatus = {
          kind: 'error',
          detail: msg.replace('openai key validation error:', '').trim() ||
            'network error',
        };
      } else {
        openaiStatus = { kind: 'error', detail: msg };
      }
      toast.error(e);
    } finally {
      openaiBusy = false;
    }
  }

  /** Re-check button:
   *  Calls `recheck_openai_validity` which reads the stored keychain
   *  value, re-validates against OpenAI's free /v1/models/<model>
   *  probe, and runs the recovery state machine. The state machine
   *  emits `vct-openai-key-invalidated` / `vct-openai-key-restored`
   *  events on its own — our event listener (the eager `openAiKeyEvents`
   *  registry entry, subscribed at mount)
   *  shows the toasts for those.
   *
   *  We update the local `openaiStatus` indicator from the validation
   *  result itself so the row gives immediate feedback even before
   *  any Tauri event fires. */
  async function recheckOpenAi() {
    if (openaiBusy) return;
    openaiBusy = true;
    openaiStatus = { kind: 'working' };
    try {
      const v = await invoke<OpenAiValidationResult>('recheck_openai_validity');
      if (v.status === 'valid') {
        openaiStatus = {
          kind: 'valid',
          model: v.model,
          rateLimited: v.rate_limited,
        };
      } else if (v.status === 'invalid') {
        // Distinguish "previously valid, now failing" from "invalid".
        // The keychain still has the key (Re-check doesn't delete on
        // failure — per the locked rule the user may need to renew
        // their subscription), so we surface the kept-stored ⚠️
        // state if openai_was_valid was true. We use the typed bool
        // helper so the "true"/"1" parsing lives in one place
        // (Rust-side `app_state_get_bool`).
        const ever = await safeInvoke<boolean | null>(
          'app_state_get_bool',
          { key: 'openai_was_valid' },
        );
        if (ever === true) {
          openaiStatus = {
            kind: 'previously_valid_failing',
            reason: v.reason,
            httpStatus: v.http_status,
          };
        } else {
          openaiStatus = {
            kind: 'invalid',
            reason: v.reason,
            httpStatus: v.http_status,
          };
        }
      } else {
        openaiStatus = { kind: 'error', detail: v.detail };
      }
    } catch (e) {
      const msg = String(e);
      if (msg === 'no_key_set') {
        openaiStatus = {
          kind: 'invalid',
          reason: 'No key configured. Add one above first.',
          httpStatus: null,
        };
      } else {
        openaiStatus = { kind: 'error', detail: msg };
      }
    } finally {
      openaiBusy = false;
    }
  }

  /** Clear button:
   *  Removes the key from the keychain + clears the recovery state-
   *  machine breadcrumbs (`openai_was_valid`, `openai_fallback_pending`).
   *  Does NOT change `default_text_embedding` / `default_code_embedding`
   *  — flipping defaults is a separate user action per the locked
   *  no-auto-switch rule. */
  let openaiShowClearConfirm = $state(false);
  async function clearOpenAi() {
    openaiShowClearConfirm = false;
    if (openaiBusy) return;
    openaiBusy = true;
    try {
      await invoke('clear_openai_api_key');
      openaiPresent = false;
      openaiPreview = null;
      openaiInput = '';
      openaiShow = false;
      openaiStatus = { kind: 'idle' };
      toast.success('OpenAI key removed');
      // Refresh the catalog: with the key gone, OpenAI rows render as
      // unavailable (`available_now=false` + `reason_unavailable` set).
      await loadEmbeddingCatalog();
    } catch (e) {
      toast.error(e);
    } finally {
      openaiBusy = false;
    }
  }

  // ── Recovery-flow toasts (v0.2.18 Commit 7) ────────────────────────────
  // Listen for the two events emitted by the startup re-check task
  // (`commands::openai_cmd::run_openai_startup_recheck`) AND the on-demand
  // `recheck_openai_validity`. Both wire through the same recovery state
  // machine in `apply_recovery_transition`. Toast text mirrors the spec:
  //   - Invalidated: "⚠️ OpenAI key is failing validation. Falling back
  //                   to local models. Click Re-check or update your key."
  //   - Restored:    "✅ OpenAI key works again. Restored: ${slots}."
  let unlistenOpenAiInvalidated: (() => void) | null = null;
  let unlistenOpenAiRestored: (() => void) | null = null;

  interface InvalidatedPayload {
    reason: string;
    restored_defaults?: { text?: string | null; code?: string | null } | null;
    already_fallen_back?: boolean;
  }
  interface RestoredPayload {
    restored_slots?: { text?: string | null; code?: string | null };
  }

  async function subscribeOpenAiEvents() {
    const [invalidated, restored] = await PREF_LOADERS.openAiKeyEvents.load<InvalidatedPayload, RestoredPayload>({
      onInvalidated: (payload: InvalidatedPayload) => {
        // Suppress the toast on repeat launches that just confirm "still
        // broken" — the banner-style status indicator below already
        // surfaces this. The state machine emits with already_fallen_back=true
        // on every boot after the first invalidation to keep the GUI
        // banner sticky, but we only want a single toast per session.
        if (payload.already_fallen_back) return;
        toast.error(
          '⚠️ OpenAI key is failing validation. Falling back to local models. ' +
            'Click Re-check or update your key.',
        );
        // Pull fresh state so the indicator reflects "previously valid,
        // currently failing" instead of staying on whatever it was.
        void loadEmbeddingCatalog();
        void loadOpenAi();
      },
      onRestored: (payload: RestoredPayload) => {
        const slots = payload.restored_slots;
        const parts: string[] = [];
        if (slots?.text) parts.push(`text → ${slots.text}`);
        if (slots?.code) parts.push(`code → ${slots.code}`);
        const tail = parts.length > 0 ? parts.join(', ') : 'defaults';
        toast.success(`✅ OpenAI key works again. Restored: ${tail}.`);
        void loadEmbeddingCatalog();
        void loadOpenAi();
      },
    });
    unlistenOpenAiInvalidated = invalidated;
    unlistenOpenAiRestored = restored;
  }

  const project = $derived($selectedProject);

  // v0.2.91 WP-F2: launcher-global window prefs. No project needed — reading
  // and writing go through the dedicated command pair, which owns both the
  // `app_state` row AND the running window handler's cache (so the X button
  // changes meaning the moment the checkbox moves, no relaunch).
  async function loadWindowPrefs() {
    windowPrefsLoading = true;
    try {
      const p = await PREF_LOADERS.windowPrefs.load<TrayWindowPrefs>();
      windowPrefs = {
        tray_close_to_tray: p.close_to_tray,
        tray_minimize_to_tray: p.minimize_to_tray,
        tray_start_minimized: p.start_minimized,
      };
    } catch (e) {
      // Browser/dev mode or a DB hiccup: render the shipped defaults rather
      // than an empty list, and say nothing — this is not actionable.
      console.debug('loadWindowPrefs failed', e);
      windowPrefs = {
        tray_close_to_tray: true,
        tray_minimize_to_tray: false,
        tray_start_minimized: false,
      };
    } finally {
      windowPrefsLoading = false;
    }
  }

  async function saveWindowPref(key: string, value: boolean) {
    const previous = windowPrefs[key];
    windowPrefs = { ...windowPrefs, [key]: value };
    try {
      const p = await invoke<TrayWindowPrefs>('set_tray_window_pref', { key, value });
      windowPrefs = {
        tray_close_to_tray: p.close_to_tray,
        tray_minimize_to_tray: p.minimize_to_tray,
        tray_start_minimized: p.start_minimized,
      };
      toast.success('Saved');
    } catch (e) {
      windowPrefs = { ...windowPrefs, [key]: previous }; // revert on failure
      toast.error(e);
    }
  }

  // ── Local data collection (Stream 1, v0.2.20) ────────────────────
  // Three controls for the RL retrieval data pipeline:
  //   1. "Collect retrieval data locally" toggle → writes
  //      RL_LOCAL_LOGGING_DISABLED=true to <project>/.claude/env when
  //      OFF. Default ON (telemetry-on-by-default for free tier).
  //   2. "Upload anonymized data" toggle → telemetry_set_consent
  //      flips ConsentFlags.rl_data.
  //   3. "Clear local cache" button → telemetry_clear_rl_local_cache.
  // All three carry mouseover tooltips explaining the data flow.
  // (RL_LOCAL_OFF_KEY is imported from `$lib/preferences/loaders` — one home
  // for the key the loader reads and the toggle below writes.)
  // Per-project: whether the local logger is currently disabled by
  // the .claude/env override. Default = enabled.
  let rlLocalLoggingDisabled = $state(false);
  let rlLocalLoggingSaving = $state(false);

  // ── GLOBAL RL telemetry opt-outs (v0.2.73 Concern-A/C) ───────────
  // Two machine-GLOBAL master toggles stored in launcher.db app_state and
  // re-projected into every project's .claude/settings.json env
  // (RL_LOCAL_LOGGING_DISABLED_GLOBAL / RL_ONLINE_TRAINING_DISABLED_GLOBAL).
  // The RL resolver ORs the global env with the per-project flag, so a GLOBAL
  // disable overrides ALL projects while a global-enabled state still lets one
  // project opt out locally. Keys MUST match the Rust
  // (APP_STATE_KEY_RL_*_GLOBAL) + Python (config_projection) constants.
  // (APP_STATE_KEY_RL_*_GLOBAL: imported from `$lib/preferences/loaders`.)
  // UI holds the ENABLED sense (checked = enabled); the stored value is the
  // DISABLED flag, so the two are inverse. Default: both enabled.
  let rlLocalLoggingGlobalDisabled = $state(false);
  let rlLocalLoggingGlobalSaving = $state(false);
  let rlOnlineTrainingGlobalDisabled = $state(false);
  let rlOnlineTrainingGlobalSaving = $state(false);
  // Cross-project: upload consent (lives in ~/.vibecoded/config.json).
  let rlUploadConsent = $state(false);
  let rlUploadSaving = $state(false);
  let rlConsentFlags = $state<ConsentFlags | null>(null);
  // Clear-cache button state.
  let rlCacheClearing = $state(false);

  async function loadRlLocalState() {
    const projectId = $selectedProject?.id;
    if (!projectId) return;
    try {
      const v = await PREF_LOADERS.rlLocal.load({ projectId });
      // Truthy → disabled. Anything else → enabled (the default).
      rlLocalLoggingDisabled =
        v !== null && v !== undefined &&
        ['true', '1', 'yes', 'on'].includes((v || '').toLowerCase());
    } catch (e) {
      // Soft-fail: leave the toggle in its default rendered state.
      console.debug('loadRlLocalState failed', e);
    }
  }

  async function loadRlUploadConsent() {
    try {
      const status = await PREF_LOADERS.rlUploadConsent.load<TelemetryStatus>();
      if (status) {
        rlConsentFlags = status.consent;
        rlUploadConsent = !!status.consent.rl_data;
      }
    } catch (e) {
      console.debug('loadRlUploadConsent failed', e);
    }
  }

  async function toggleRlLocalLogging() {
    const projectId = $selectedProject?.id;
    if (!projectId) {
      toast.error('Pick a project first');
      return;
    }
    rlLocalLoggingSaving = true;
    const next = !rlLocalLoggingDisabled;
    try {
      // OFF in UI = disabled flag SET (write "true"); ON = remove the key.
      const value = next ? 'true' : null;
      await invoke('set_claude_env_value', {
        projectId,
        key: RL_LOCAL_OFF_KEY,
        value,
      });
      rlLocalLoggingDisabled = next;
      toast.success(
        next
          ? 'Local retrieval data collection paused for this project'
          : 'Local retrieval data collection enabled for this project',
      );
    } catch (e) {
      toast.error(e);
    } finally {
      rlLocalLoggingSaving = false;
    }
  }

  async function loadRlGlobalTelemetryState() {
    // Read both global master flags from app_state (bool). Absent → false
    // (not disabled = enabled). Soft-fail: leave defaults on any error.
    try {
      const [localG, onlineG] = await PREF_LOADERS.rlGlobalTelemetry.load();
      rlLocalLoggingGlobalDisabled = localG === true;
      rlOnlineTrainingGlobalDisabled = onlineG === true;
    } catch (e) {
      console.debug('loadRlGlobalTelemetryState failed', e);
    }
  }

  async function toggleRlLocalLoggingGlobal() {
    // Checkbox shows ENABLED; store the DISABLED flag (inverse). A GLOBAL
    // disable overrides every project's per-project setting.
    rlLocalLoggingGlobalSaving = true;
    const nextDisabled = !rlLocalLoggingGlobalDisabled;
    try {
      await invoke<void>('app_state_set_bool', {
        key: APP_STATE_KEY_RL_LOCAL_LOGGING_DISABLED_GLOBAL,
        value: nextDisabled,
      });
      rlLocalLoggingGlobalDisabled = nextDisabled;
      toast.success(
        nextDisabled
          ? 'Local retrieval data collection disabled GLOBALLY (all projects)'
          : 'Local retrieval data collection enabled globally (per-project settings apply)',
      );
    } catch (e) {
      toast.error(e);
    } finally {
      rlLocalLoggingGlobalSaving = false;
    }
  }

  async function toggleRlOnlineTrainingGlobal() {
    // Checkbox shows ENABLED (live per-answer RL training); store the DISABLED
    // flag (inverse). Global disable short-circuits the live /rl_update RPC.
    rlOnlineTrainingGlobalSaving = true;
    const nextDisabled = !rlOnlineTrainingGlobalDisabled;
    try {
      await invoke<void>('app_state_set_bool', {
        key: APP_STATE_KEY_RL_ONLINE_TRAINING_DISABLED_GLOBAL,
        value: nextDisabled,
      });
      rlOnlineTrainingGlobalDisabled = nextDisabled;
      toast.success(
        nextDisabled
          ? 'Online RL training disabled GLOBALLY — no live per-answer signal (rerank still works)'
          : 'Online RL training enabled globally (live per-answer signal on)',
      );
    } catch (e) {
      toast.error(e);
    } finally {
      rlOnlineTrainingGlobalSaving = false;
    }
  }

  // v0.2.104 API-1: VCO's background `claude -p` jobs retry once with the
  // Claude API key when the subscription is out. Absent row = OFF (the
  // default): it bills the Console organisation, so it is never on by
  // accident. Each job reads the row when it starts — no restart.
  let gatewayApiKeyFallback = $state(false);
  let gatewayApiKeyFallbackSaving = $state(false);

  async function loadGatewayApiKeyFallback() {
    try {
      gatewayApiKeyFallback = (await PREF_LOADERS.gatewayApiKeyFallback.load()) === true;
    } catch (e) {
      console.debug('loadGatewayApiKeyFallback failed', e);
    }
  }

  async function toggleGatewayApiKeyFallback() {
    gatewayApiKeyFallbackSaving = true;
    const next = !gatewayApiKeyFallback;
    try {
      await invoke<void>('app_state_set_bool', {
        key: APP_STATE_KEY_GATEWAY_API_KEY_FALLBACK,
        value: next,
      });
      gatewayApiKeyFallback = next;
      toast.success(
        next
          ? 'Claude API key for background jobs ON — a background job refused for subscription quota retries once with the API key (billed to your Console organisation)'
          : 'Claude API key for background jobs OFF',
      );
    } catch (e) {
      toast.error(e);
    } finally {
      gatewayApiKeyFallbackSaving = false;
    }
  }

  async function toggleRlUploadConsent() {
    if (!rlConsentFlags) {
      // Build a default; telemetry_set_consent fills missing fields.
      rlConsentFlags = {
        consent_version: '1.0',
        granted_at: null,
        always_on: true,
        rl_data: false,
        routing_data: false,
        instinct_data: false,
        hardware: false,
      };
    }
    rlUploadSaving = true;
    const next = !rlUploadConsent;
    const flags = { ...rlConsentFlags, rl_data: next } as ConsentFlags;
    try {
      const updated = await invoke<ConsentFlags>('telemetry_set_consent', { flags });
      rlConsentFlags = updated;
      rlUploadConsent = !!updated.rl_data;
      toast.success(
        next
          ? 'Upload consent granted — anonymized retrieval data will be uploaded'
          : 'Upload consent withdrawn — uploads stopped, local data unchanged',
      );
    } catch (e) {
      toast.error(e);
    } finally {
      rlUploadSaving = false;
    }
  }

  async function clearRlLocalCache() {
    if (!confirm(
      'Delete ALL local retrieval data logs in ~/.claude/retrieval_rl_data/?\n\n' +
      'This wipes the machine-wide training corpus (rl_events*.jsonl files).\n' +
      'The .v1.bak archives are preserved. This action cannot be undone.',
    )) {
      return;
    }
    rlCacheClearing = true;
    try {
      const res = await invoke<{ deleted_files: number; bytes_freed: number }>(
        'telemetry_clear_rl_local_cache',
      );
      const mb = (res.bytes_freed / 1024 / 1024).toFixed(1);
      toast.success(
        res.deleted_files === 0
          ? 'No local cache files to clear'
          : `Cleared ${res.deleted_files} file(s), freed ${mb} MB`,
      );
    } catch (e) {
      toast.error(e);
    } finally {
      rlCacheClearing = false;
    }
  }

  // ── KG Summaries (v0.2.23 F2, relocated from SettingsPanel) ──────────
  // Three app_state keys drive `templates/scripts/generate-kg-summary.py`:
  //   - `kg_summary_openai_consent` (bool) — gate for the OpenAI tier
  //   - `kg_summary_openai_model` (string) — which OpenAI model to use
  //   - `kg_summary_backend_override` (string, optional) — pin a tier
  //
  // v0.2.23 F3: also `kg_summary_ollama_model` (string) — when the
  // override is `ollama` (or auto-detect picks Ollama), this names the
  // local model. Populated from `http://localhost:11435/api/tags`.
  //
  // The OpenAI consent gate is shared with the F4 Code Graph Embeddings
  // section below — one consent decision unlocks both surfaces.
  // (APP_STATE_KEY_KG_SUMMARY_*: imported from `$lib/preferences/loaders`.)
  // Hardcoded allowlist of OpenAI chat models known to work as summary
  // backends. Ordered cheapest → most expensive so the default lands
  // first. Future work: fetch from /v1/models when the launcher has an
  // OpenAI client; for now this stays deterministic.
  const KG_SUMMARY_OPENAI_MODELS = [
    { id: 'gpt-4o-mini', label: 'gpt-4o-mini (cheapest, default)' },
    { id: 'gpt-4.1-mini', label: 'gpt-4.1-mini' },
    { id: 'gpt-4o', label: 'gpt-4o (more capable, higher cost)' },
  ];
  const KG_SUMMARY_DEFAULT_MODEL = 'gpt-4o-mini';

  // v0.2.103: 'zai' / 'qwen' — the cloud vendor tiers the summary ladder
  // tries between the CLI and local Ollama. Same names as the Python
  // VALID_BACKENDS (templates/scripts/summary_backends.py).
  type KgSummaryOverride = '' | 'cli' | 'zai' | 'qwen' | 'ollama' | 'openai' | 'skip';

  // Result of the `recheck_summary_backend` Tauri command. Count fields are
  // null when the CLI's summary line did not parse.
  //
  // MUST MATCH the `SummaryRecheckView` struct in
  // launcher/src-tauri/src/commands/kg_summary.rs. There is no Rust→TS
  // codegen here, so this is a hand mirror — locked by the cargo test
  // `the_recheck_dto_field_set_matches_its_typescript_mirror`, which reads
  // THIS block and diffs its field names against the serialised struct.
  // Edit one side only and that test reds (v0.2.96 D-6).
  type SummaryRecheckView = {
    project_root: string;
    exit_code: number;
    pending_before: number | null;
    pending_after: number | null;
    spawned: number | null;
    failures: number | null;
    code_leg_skipped: boolean;
    summary_line: string;
  };
  let kgSummaryConsent = $state(false);
  let kgSummaryModel = $state<string>(KG_SUMMARY_DEFAULT_MODEL);
  let kgSummaryOverride = $state<KgSummaryOverride>('');
  let kgSummaryOllamaModel = $state<string>('');
  // v0.2.102 W5-D: the local tier models (from the ONE tier table, via
  // `get_summary_model_info`) — named by the "No Ollama models" hint.
  let summaryTiers = $state<SummaryTier[]>([]);
  let kgSummaryLoading = $state(false);
  // v0.2.106: the Local summary model row mounts only once this lazy section
  // has loaded — its status probe (Ollama tags + a container inspect) must
  // not run at page mount.
  let kgSummaryLoadedOnce = $state(false);
  let kgSummarySaving = $state(false);
  let kgSummaryError = $state<string | null>(null);
  let kgSummarySaved = $state(false);

  // Locally-installed Ollama models, fetched once per page load from
  // http://localhost:11435/api/tags. Soft-fail: an empty list means
  // Ollama isn't running or has no models pulled; the dropdown then
  // shows a hint instead of options.
  let ollamaModels = $state<string[]>([]);
  let ollamaModelsLoading = $state(false);
  let ollamaModelsError = $state<string | null>(null);

  // The Ollama URL (11435, not 11434 — see CLAUDE.md "Default ports") and
  // the probe itself live in `PREF_LOADERS.ollamaModels` (lazy: slow when
  // Ollama is down).

  /**
   * Fetch the list of locally-installed Ollama models. Returns just
   * the model names (e.g. `["qwen3.5:9b", "gemma4:e4b", "qwen3-embedding:0.6b"]`).
   * Shared between F3 (KG Summaries) and F4 (Code Graph Embeddings): both
   * sections name the one registry key `ollamaModels`, which the registry
   * activates once, whichever section opens first.
   */
  async function fetchOllamaModels() {
    if (ollamaModelsLoading) return;
    ollamaModelsLoading = true;
    ollamaModelsError = null;
    try {
      ollamaModels = await PREF_LOADERS.ollamaModels.load();
    } catch (e) {
      // Soft-fail — Ollama not running or unreachable. The UI shows a
      // hint and the dropdowns become disabled.
      ollamaModelsError = String(e);
      ollamaModels = [];
    } finally {
      ollamaModelsLoading = false;
    }
  }

  async function loadKgSummarySettings() {
    kgSummaryLoading = true;
    kgSummaryError = null;
    try {
      const [consentRes, modelRes, overrideRes, ollamaRes, modelInfo] = await PREF_LOADERS.kgSummary.load();
      summaryTiers = parseSummaryTiers(modelInfo);
      kgSummaryConsent = consentRes === true;
      kgSummaryModel = (modelRes.is_set && modelRes.value)
        ? modelRes.value
        : KG_SUMMARY_DEFAULT_MODEL;
      const ov = (overrideRes.is_set ? (overrideRes.value ?? '') : '') as KgSummaryOverride;
      kgSummaryOverride = (['', 'cli', 'zai', 'qwen', 'ollama', 'openai', 'skip'].includes(ov) ? ov : '') as KgSummaryOverride;
      kgSummaryOllamaModel = (ollamaRes.is_set && ollamaRes.value) ? ollamaRes.value : '';
    } catch (e) {
      kgSummaryError = String(e);
    } finally {
      kgSummaryLoading = false;
      kgSummaryLoadedOnce = true;
    }
  }

  async function saveKgSummaryConsent(next: boolean) {
    kgSummarySaving = true;
    kgSummaryError = null;
    kgSummarySaved = false;
    try {
      await invoke<void>('app_state_set_bool', {
        key: APP_STATE_KEY_KG_SUMMARY_CONSENT,
        value: next,
      });
      kgSummaryConsent = next;
      kgSummarySaved = true;
      setTimeout(() => { kgSummarySaved = false; }, 2000);
    } catch (e) {
      kgSummaryError = String(e);
    } finally {
      kgSummarySaving = false;
    }
  }

  async function saveKgSummaryModel(next: string) {
    kgSummarySaving = true;
    kgSummaryError = null;
    kgSummarySaved = false;
    try {
      await invoke<void>('app_state_set', {
        key: APP_STATE_KEY_KG_SUMMARY_MODEL,
        value: next,
      });
      kgSummaryModel = next;
      kgSummarySaved = true;
      setTimeout(() => { kgSummarySaved = false; }, 2000);
    } catch (e) {
      kgSummaryError = String(e);
    } finally {
      kgSummarySaving = false;
    }
  }

  async function saveKgSummaryOverride(next: KgSummaryOverride) {
    kgSummarySaving = true;
    kgSummaryError = null;
    kgSummarySaved = false;
    try {
      // Empty string clears the override (script treats "" as "auto").
      await invoke<void>('app_state_set', {
        key: APP_STATE_KEY_KG_SUMMARY_OVERRIDE,
        value: next,
      });
      kgSummaryOverride = next;
      kgSummarySaved = true;
      setTimeout(() => { kgSummarySaved = false; }, 2000);
    } catch (e) {
      kgSummaryError = String(e);
    } finally {
      kgSummarySaving = false;
    }
  }

  async function saveKgSummaryOllamaModel(next: string) {
    kgSummarySaving = true;
    kgSummaryError = null;
    kgSummarySaved = false;
    try {
      await invoke<void>('app_state_set', {
        key: APP_STATE_KEY_KG_SUMMARY_OLLAMA_MODEL,
        value: next,
      });
      kgSummaryOllamaModel = next;
      kgSummarySaved = true;
      setTimeout(() => { kgSummarySaved = false; }, 2000);
    } catch (e) {
      kgSummaryError = String(e);
    } finally {
      kgSummarySaving = false;
    }
  }

  // ── KG commit reviewer model (v0.2.103, machine-wide) ────────────────
  let kgReviewerInfo = $state<KgReviewerModelInfo | null>(null);
  let kgReviewerSaving = $state(false);
  let kgReviewerError = $state<string | null>(null);

  async function loadKgReviewerModel() {
    kgReviewerError = null;
    try {
      kgReviewerInfo = await PREF_LOADERS.kgReviewerModel.load();
    } catch (e) {
      kgReviewerError = String(e);
    }
  }

  async function saveKgReviewerModel(next: string) {
    kgReviewerSaving = true;
    kgReviewerError = null;
    try {
      kgReviewerInfo = await invoke<KgReviewerModelInfo>('set_kg_reviewer_model', { model: next });
      toast.success(kgReviewerModelToastText(next));
    } catch (e) {
      kgReviewerError = String(e);
    } finally {
      kgReviewerSaving = false;
    }
  }

  // ── "Recheck summary backend now" (v0.2.96 WP-7b) ────────────────────
  // After a quota/trust breaker demotes summaries to a fallback tier, the
  // hash-frozen fallback rows regenerate ONLY via this action (new and
  // changed nodes resume on the preferred tier by themselves at the 5 h
  // cooldown). It clears the breaker latch and regenerates exactly the
  // pending set for the selected project — or the orchestrator root when
  // none is selected — then resolves the `kg_summaries_degraded`
  // deferral when nothing is left pending.
  let summaryRechecking = $state(false);

  async function recheckSummaryBackend() {
    if (summaryRechecking) return;
    summaryRechecking = true;
    try {
      const view = await invoke<SummaryRecheckView>(
        'recheck_summary_backend',
        { projectId: $selectedProject?.id ?? null },
      );
      const target = $selectedProject?.name ?? 'orchestrator root';
      if (view.pending_before !== null && view.pending_after !== null) {
        const regenerated = Math.max(
          view.pending_before - view.pending_after,
          0,
        );
        let msg = `Summary recheck (${target}): ${regenerated} regenerated, ` +
          `${view.pending_after} still pending`;
        if (view.failures) msg += `, ${view.failures} failure(s)`;
        if (view.code_leg_skipped) {
          msg += '; code leg skipped (unresolved project name)';
        }
        toast.success(`${msg}.`);
      } else {
        // Counts did not parse — surface the CLI's own line verbatim
        // rather than inventing numbers.
        toast.success(
          `Summary recheck (${target}): ${view.summary_line || 'done'}.`,
        );
      }
    } catch (e) {
      toast.error(e);
    } finally {
      summaryRechecking = false;
    }
  }

  // ── Code Graph Embeddings (v0.2.23 F4) ───────────────────────────────
  // Mirror of the KG Summaries pattern. Three new app_state keys:
  //   - `code_embed_backend_override` (string, optional) —
  //     "" | "auto" | "codesage" | "qwen3" | "jina" | "openai" | "ollama"
  //   - `code_embed_openai_model` (string) — OpenAI embedding model id
  //     when the override is `openai`. Defaults to text-embedding-3-small.
  //   - `code_embed_ollama_model` (string) — Ollama model name when the
  //     override is `ollama`. Default empty (no auto-pick — user picks
  //     from the dropdown).
  //
  // The "detected backend" is read-only and reflects the install-time
  // `default_code_embedding` row that `install.py` writes during
  // hardware selection. We pull it from the existing
  // `get_default_embedding_models` Tauri command (no new backend code).
  // (APP_STATE_KEY_CODE_EMBED_*: imported from `$lib/preferences/loaders`.)
  // OpenAI embedding models that have been validated against the
  // EmbeddingService (vco_lib/embedding_service.py). Same ordering
  // logic as the KG Summary list — cheapest first.
  const CODE_EMBED_OPENAI_MODELS = [
    { id: 'text-embedding-3-small', label: 'text-embedding-3-small (1536-dim, cheapest, default)' },
    { id: 'text-embedding-3-large', label: 'text-embedding-3-large (3072-dim, higher quality)' },
  ];
  const CODE_EMBED_OPENAI_DEFAULT_MODEL = 'text-embedding-3-small';

  type CodeEmbedOverride = '' | 'auto' | 'codesage' | 'qwen3' | 'jina' | 'openai' | 'ollama';
  let codeEmbedOverride = $state<CodeEmbedOverride>('');
  let codeEmbedOpenaiModel = $state<string>(CODE_EMBED_OPENAI_DEFAULT_MODEL);
  let codeEmbedOllamaModel = $state<string>('');
  let codeEmbedLoading = $state(false);
  let codeEmbedSaving = $state(false);
  let codeEmbedError = $state<string | null>(null);
  let codeEmbedSaved = $state(false);

  async function loadCodeEmbedSettings() {
    codeEmbedLoading = true;
    codeEmbedError = null;
    try {
      const [overrideRes, openaiModelRes, ollamaModelRes] = await PREF_LOADERS.codeEmbed.load();
      const ov = (overrideRes.is_set ? (overrideRes.value ?? '') : '') as CodeEmbedOverride;
      const allowed: CodeEmbedOverride[] = ['', 'auto', 'codesage', 'qwen3', 'jina', 'openai', 'ollama'];
      codeEmbedOverride = (allowed.includes(ov) ? ov : '') as CodeEmbedOverride;
      codeEmbedOpenaiModel = (openaiModelRes.is_set && openaiModelRes.value)
        ? openaiModelRes.value
        : CODE_EMBED_OPENAI_DEFAULT_MODEL;
      codeEmbedOllamaModel = (ollamaModelRes.is_set && ollamaModelRes.value) ? ollamaModelRes.value : '';
    } catch (e) {
      codeEmbedError = String(e);
    } finally {
      codeEmbedLoading = false;
    }
  }

  async function saveCodeEmbedOverride(next: CodeEmbedOverride) {
    codeEmbedSaving = true;
    codeEmbedError = null;
    codeEmbedSaved = false;
    try {
      await invoke<void>('app_state_set', {
        key: APP_STATE_KEY_CODE_EMBED_OVERRIDE,
        value: next,
      });
      codeEmbedOverride = next;
      codeEmbedSaved = true;
      loaders.refresh('codeEmbedStatus');
      setTimeout(() => { codeEmbedSaved = false; }, 2000);
    } catch (e) {
      codeEmbedError = String(e);
    } finally {
      codeEmbedSaving = false;
    }
  }

  async function saveCodeEmbedOpenaiModel(next: string) {
    codeEmbedSaving = true;
    codeEmbedError = null;
    codeEmbedSaved = false;
    try {
      await invoke<void>('app_state_set', {
        key: APP_STATE_KEY_CODE_EMBED_OPENAI_MODEL,
        value: next,
      });
      codeEmbedOpenaiModel = next;
      codeEmbedSaved = true;
      loaders.refresh('codeEmbedStatus');
      setTimeout(() => { codeEmbedSaved = false; }, 2000);
    } catch (e) {
      codeEmbedError = String(e);
    } finally {
      codeEmbedSaving = false;
    }
  }

  async function saveCodeEmbedOllamaModel(next: string) {
    codeEmbedSaving = true;
    codeEmbedError = null;
    codeEmbedSaved = false;
    try {
      await invoke<void>('app_state_set', {
        key: APP_STATE_KEY_CODE_EMBED_OLLAMA_MODEL,
        value: next,
      });
      codeEmbedOllamaModel = next;
      codeEmbedSaved = true;
      loaders.refresh('codeEmbedStatus');
      setTimeout(() => { codeEmbedSaved = false; }, 2000);
    } catch (e) {
      codeEmbedError = String(e);
    } finally {
      codeEmbedSaving = false;
    }
  }

  // v0.2.102 W6-B2: per-project truth for the section — the model each code
  // graph is RECORDED as indexed with (searches use it), the selected target
  // and its fill progress. Shape: `python -m vco_lib.code_embed_model status`.
  interface CodeEmbedProjectStatus {
    project_id: string | null;
    name: string | null;
    prefix: string;
    recorded_model: string | null;
    target_model: string;
    target_source: string;
    filling: boolean;
    filled: number | null;
    total: number | null;
    complete: boolean;
    cost_bearing: boolean;
    target_refused: boolean;
    record_refused: boolean;
  }
  interface CodeEmbedStatus {
    target: string;
    target_source: string;
    target_cost_bearing: boolean;
    openai_embeddings_consent: boolean;
    projects: CodeEmbedProjectStatus[];
  }
  let codeEmbedStatus = $state<CodeEmbedStatus | null>(null);
  let codeEmbedStatusLoading = $state(false);
  let codeEmbedStatusError = $state<string | null>(null);

  async function loadCodeEmbedStatus() {
    codeEmbedStatusLoading = true;
    codeEmbedStatusError = null;
    try {
      codeEmbedStatus = await PREF_LOADERS.codeEmbedStatus.load<CodeEmbedStatus>();
    } catch (e) {
      codeEmbedStatus = null;
      codeEmbedStatusError = String(e);
    } finally {
      codeEmbedStatusLoading = false;
    }
  }

  /** Fill progress, truthful: "n of N", "starts on the next code-graph run",
   *  or "complete". */
  function codeEmbedFillText(p: CodeEmbedProjectStatus): string {
    if (p.complete) return 'complete';
    if (p.target_refused) return 'not filled — OpenAI embeddings are not allowed';
    if (p.record_refused) return 'blocked — the indexed OpenAI vectors need "Allow OpenAI for embeddings"';
    if (!p.recorded_model) return 'not indexed yet — its first run embeds the target';
    if (p.filled !== null && p.total !== null) return `${p.filled} of ${p.total} filled`;
    const n = p.total === null ? '' : ` (${p.total} objects)`;
    return `fill starts on the next code-graph run${n}`;
  }

  // v0.2.102 W6-B2: the OpenAI EMBEDDINGS consent (KG text + code graph) —
  // separate from the summaries consent (owner ruling 2026-10-10). null =
  // never set: the reader then follows the active embedding profile
  // (vco_lib/openai_consent.py); nothing is written on the user's behalf.
  let openaiEmbeddingsConsent = $state<boolean | null>(null);
  // Re-review LOW-9: the EFFECTIVE consent — the row when set, else the
  // Python reader's answer (it follows the active profile), carried on the
  // status payload; never re-derived here (one reader, vco_lib/openai_consent.py).
  const openaiEmbeddingsEffective = $derived(
    openaiEmbeddingsConsent ?? codeEmbedStatus?.openai_embeddings_consent ?? false,
  );
  let openaiEmbeddingsSaving = $state(false);
  let openaiEmbeddingsError = $state<string | null>(null);

  async function loadOpenAiEmbeddingsConsent() {
    openaiEmbeddingsError = null;
    try {
      openaiEmbeddingsConsent = await PREF_LOADERS.openAiEmbeddingsConsent.load();
    } catch (e) {
      openaiEmbeddingsError = String(e);
    }
  }

  async function saveOpenAiEmbeddingsConsent(next: boolean) {
    openaiEmbeddingsSaving = true;
    openaiEmbeddingsError = null;
    try {
      await invoke<void>('app_state_set_bool', {
        key: APP_STATE_KEY_OPENAI_EMBEDDINGS_CONSENT,
        value: next,
      });
      openaiEmbeddingsConsent = next;
      loaders.refresh('codeEmbedStatus');
    } catch (e) {
      openaiEmbeddingsError = String(e);
    } finally {
      openaiEmbeddingsSaving = false;
    }
  }

  // ── Profile (v0.2.23 F2 wave 2b, relocated from SettingsPanel) ────────
  // Display name lives in Supabase `profiles.name`; email is read-only
  // here (Supabase requires its own confirmation flow to change). The
  // `auth.updateProfile()` action is the only mutation surface.
  let editName = $state($currentUser?.name ?? '');
  let profileSaved = $state(false);
  // Keep `editName` in sync if Supabase pushes a new profile name
  // (e.g. another session updated it). $effect auto-unsubscribes on
  // component destroy — replaces the popover-era .subscribe() pattern
  // which leaked one subscription per /preferences mount.
  $effect(() => {
    if ($currentUser) editName = $currentUser.name;
  });

  let profileError = $state<string | null>(null);
  let savingProfile = $state(false);

  async function saveProfile() {
    if (!editName.trim() || savingProfile) return;
    profileError = null;
    savingProfile = true;
    try {
      // updateProfile now awaits the Supabase write and throws on failure —
      // only show "Saved!" when the row actually changed.
      await auth.updateProfile(editName.trim());
      profileSaved = true;
      setTimeout(() => { profileSaved = false; }, 2000);
    } catch (e) {
      profileError = e instanceof Error ? e.message : String(e);
    } finally {
      savingProfile = false;
    }
  }

  // ── Startup (hub boot autostart) ──────────────────────────────────────
  // The single real knob here is boot autostart for the background hub
  // (vct-hub), which the resolver for hooks / MCPs / scripts talks to.
  // Backed by `vct-hub --{register,unregister,}-boot` through the
  // get/set_hub_boot_autostart Tauri commands. Tri-state so an
  // un-inspectable host init system renders as disabled-with-hint rather
  // than a lying "off".
  //
  // The former localStorage-only "Install location" / "Auto-update apps"
  // controls were removed: they persisted and read back but had no
  // backend consumer, so they never did anything.
  let bootAutostartState = $state<'enabled' | 'disabled' | 'unsupported' | 'loading'>('loading');
  let bootAutostartBusy = $state(false);
  let bootAutostartError = $state<string | null>(null);

  async function loadBootAutostart() {
    try {
      const state = await PREF_LOADERS.bootAutostart.load();
      bootAutostartState =
        state === 'enabled' || state === 'disabled' || state === 'unsupported'
          ? state
          : 'unsupported';
    } catch (e) {
      // Command unreachable (browser mode / partial install) → treat as
      // unsupported so the toggle disables itself rather than pretending.
      bootAutostartState = 'unsupported';
      console.warn('get_hub_boot_autostart failed', e);
    }
  }

  async function toggleBootAutostart(event: Event) {
    const target = event.currentTarget as HTMLInputElement;
    const enable = target.checked;
    bootAutostartBusy = true;
    bootAutostartError = null;
    try {
      await invoke('set_hub_boot_autostart', { enabled: enable });
      bootAutostartState = enable ? 'enabled' : 'disabled';
    } catch (e) {
      bootAutostartError = e instanceof Error ? e.message : String(e);
      // Revert the checkbox to the last-known state on failure.
      target.checked = bootAutostartState === 'enabled';
    } finally {
      bootAutostartBusy = false;
    }
  }

  // ── Startup (launcher tray-only start with a session) ─────────────────
  // v0.2.95, ruling R2. A DIFFERENT mechanism from the toggle above and
  // deliberately not merged with it: the hub toggle writes an OS boot
  // registration that fires at LOGIN, this one writes an `app_state` row
  // that the SessionStart hook reads when VS Code opens a folder or a
  // Claude Code session starts. Same section because the user's question
  // ("what starts by itself?") is one question; two switches because the
  // events, the stores and the failure modes are all different.
  //
  // Binary state, not tri-state: unlike boot registration there is no host
  // capability to inspect — every machine with a launcher can run this.
  let sessionAutostart = $state(DEFAULT_SESSION_AUTOSTART);
  let sessionAutostartBusy = $state(false);
  let sessionAutostartError = $state<string | null>(null);

  async function loadSessionAutostart() {
    try {
      sessionAutostart = resolveSessionAutostart(
        await PREF_LOADERS.sessionAutostart.load(),
      );
    } catch (e) {
      // Unreachable command (browser mode / partial install): show the
      // SHIPPED default, because that is what the hook will do.
      sessionAutostart = resolveSessionAutostart(null);
      console.warn('get_launcher_session_autostart failed', e);
    }
  }

  async function toggleSessionAutostart(event: Event) {
    const target = event.currentTarget as HTMLInputElement;
    const enable = target.checked;
    sessionAutostartBusy = true;
    sessionAutostartError = null;
    try {
      await invoke('set_launcher_session_autostart', { enabled: enable });
      sessionAutostart = enable;
    } catch (e) {
      sessionAutostartError = e instanceof Error ? e.message : String(e);
      target.checked = sessionAutostart;
    } finally {
      sessionAutostartBusy = false;
    }
  }

  // v0.2.103 (review R19 F4): "Start the container engine automatically".
  // The launcher.db switch for the engine auto-start whose one home is
  // `vco_lib/container_engine_start.py` — the readers are the session hooks,
  // the hub and this launcher's own setup, none of which see `.claude/env`,
  // so the env override alone was unreachable for them.
  let engineAutostart = $state(DEFAULT_ENGINE_AUTOSTART);
  let engineAutostartBusy = $state(false);
  let engineAutostartError = $state<string | null>(null);

  async function loadEngineAutostart() {
    try {
      engineAutostart = resolveEngineAutostart(
        await PREF_LOADERS.engineAutostart.load(),
      );
    } catch (e) {
      // Unreachable command (browser mode / partial install): show the
      // SHIPPED default, because that is what the starter will do.
      engineAutostart = resolveEngineAutostart(null);
      console.warn('get_container_engine_autostart failed', e);
    }
  }

  async function toggleEngineAutostart(event: Event) {
    const target = event.currentTarget as HTMLInputElement;
    const enable = target.checked;
    engineAutostartBusy = true;
    engineAutostartError = null;
    try {
      await invoke('set_container_engine_autostart', { enabled: enable });
      engineAutostart = enable;
    } catch (e) {
      engineAutostartError = e instanceof Error ? e.message : String(e);
      target.checked = engineAutostart;
    } finally {
      engineAutostartBusy = false;
    }
  }

  // v0.2.106: "Restart stopped services automatically" — the GUI switch
  // for `launcher.services_watcher_enabled`, the ONE row both automatic
  // restarters read (this launcher's services watcher and the hub's infra
  // watchdog). Turns the watcher module's long-standing doc promise into a
  // real control.
  let servicesWatcher = $state(DEFAULT_SERVICES_WATCHER);
  let servicesWatcherBusy = $state(false);
  let servicesWatcherError = $state<string | null>(null);

  async function loadServicesWatcher() {
    try {
      servicesWatcher = resolveServicesWatcher(
        await PREF_LOADERS.servicesWatcher.load(),
      );
    } catch (e) {
      // Unreachable command (browser mode / partial install): show the
      // SHIPPED default, because that is what the watcher will do.
      servicesWatcher = resolveServicesWatcher(null);
      console.warn('get_services_watcher_enabled failed', e);
    }
  }

  async function toggleServicesWatcher(event: Event) {
    const target = event.currentTarget as HTMLInputElement;
    const enable = target.checked;
    servicesWatcherBusy = true;
    servicesWatcherError = null;
    try {
      await invoke('set_services_watcher_enabled', { enabled: enable });
      servicesWatcher = enable;
    } catch (e) {
      servicesWatcherError = e instanceof Error ? e.message : String(e);
      target.checked = servicesWatcher;
    } finally {
      servicesWatcherBusy = false;
    }
  }

  // ── Module updates: the 24 h automatic check (v0.2.100) ───────────────
  // Opt-out for `spawn_module_update_check_loop`. The shipped default is ON;
  // the switch renders that default while the read is in flight or fails.
  let moduleUpdateAutoCheck = $state(DEFAULT_MODULE_UPDATE_AUTO_CHECK);
  let moduleUpdateAutoCheckBusy = $state(false);
  let moduleUpdateAutoCheckError = $state<string | null>(null);

  async function loadModuleUpdateAutoCheck() {
    try {
      moduleUpdateAutoCheck = resolveModuleUpdateAutoCheck(
        await PREF_LOADERS.moduleUpdateAutoCheck.load(),
      );
    } catch (e) {
      moduleUpdateAutoCheck = resolveModuleUpdateAutoCheck(null);
      console.warn('get_module_update_auto_check_enabled failed', e);
    }
  }

  async function toggleModuleUpdateAutoCheck(event: Event) {
    const target = event.currentTarget as HTMLInputElement;
    const enable = target.checked;
    moduleUpdateAutoCheckBusy = true;
    moduleUpdateAutoCheckError = null;
    try {
      await setModuleUpdateAutoCheckEnabled(enable);
      moduleUpdateAutoCheck = enable;
    } catch (e) {
      moduleUpdateAutoCheckError = e instanceof Error ? e.message : String(e);
      target.checked = moduleUpdateAutoCheck;
    } finally {
      moduleUpdateAutoCheckBusy = false;
    }
  }

  // ── Project environment (v0.2.101, owner ruling 2026-10-05 Q4) ────────
  // The all-projects env re-render, back as a confirm-gated Preferences
  // action (the v0.2.100 "no all-projects button" ruling was reversed).
  // Logic + copy live in `$lib/project-state/all-projects-env` so the
  // confirm-gating is unit-tested; this is markup + wiring only.
  let allProjectsEnvBusy = $state(false);

  async function reRenderAllProjectsEnv() {
    allProjectsEnvBusy = true;
    try {
      // Count at click time (review nit 6): the projects store does NOT
      // self-load and Preferences never triggers the Projects page's load,
      // so refresh it (one list invoke, ms-scale) — the dialog then names
      // "N project(s)" instead of the generic "every project" fallback.
      await projects.load();
      await refreshAllProjectsEnvAction(
        {
          confirm: (m: string) => confirm(m),
          invoke,
          toast,
        },
        get(projects).projects.length,
      );
    } finally {
      allProjectsEnvBusy = false;
    }
  }

  // ── Shared services live status (v0.2.23 F2 wave 2b, relocated) ───────
  // Read-only probe of the per-machine Weaviate / Ollama / code_embed
  // instances every orchestrator install reuses (per-install isolation
  // happens via KG_COLLECTION namespacing, not separate containers).
  interface ServicesStatus {
    weaviate_url: string | null;
    ollama_url: string | null;
    code_embed_url: string | null;
    all_detected: boolean;
    none_detected: boolean;
  }
  let services = $state<ServicesStatus | null>(null);
  let servicesLoading = $state(false);
  let servicesError = $state<string | null>(null);

  async function refreshServices() {
    servicesLoading = true;
    servicesError = null;
    try {
      services = await PREF_LOADERS.services.load<ServicesStatus>();
    } catch (e) {
      servicesError = String(e);
    } finally {
      servicesLoading = false;
    }
  }

  // ── Embedding profile / ACTIVE_EMBEDDING (v0.2.23 F2 wave 2b) ─────────
  // GLOBAL knob, distinct from the per-new-project `default_text_embedding`
  // / `default_code_embedding` rows ("Default embedding models", right after
  // it in the same Advanced group). Backed by
  // `app_state` key `embedding.active_profile`; flows into per-project
  // envs via `ProjectEnvSettings::populate` (see
  // commands/project_env_settings.rs).
  type EmbeddingProfile = 'qwen3' | 'arctic' | 'codesage' | 'openai';
  const EMBEDDING_DEFAULT: EmbeddingProfile = 'qwen3';
  let activeEmbedding = $state<EmbeddingProfile>(EMBEDDING_DEFAULT);
  let activeEmbeddingLoading = $state(false);
  let activeEmbeddingSaving = $state(false);
  let activeEmbeddingError = $state<string | null>(null);
  let activeEmbeddingSaved = $state(false);

  async function loadActiveEmbedding() {
    activeEmbeddingLoading = true;
    activeEmbeddingError = null;
    try {
      const res = await PREF_LOADERS.activeEmbedding.load();
      if (res.is_set && res.value) {
        const known: EmbeddingProfile[] = ['qwen3', 'arctic', 'codesage', 'openai'];
        if ((known as string[]).includes(res.value)) {
          activeEmbedding = res.value as EmbeddingProfile;
        } else {
          // Defensive: a future profile name the UI doesn't know about
          // falls back to default rather than rendering a broken
          // `<select>` value.
          console.warn('Unknown active_embedding value, falling back to default:', res.value);
          activeEmbedding = EMBEDDING_DEFAULT;
        }
      } else {
        activeEmbedding = EMBEDDING_DEFAULT;
      }
    } catch (e) {
      activeEmbeddingError = String(e);
    } finally {
      activeEmbeddingLoading = false;
    }
  }

  async function saveActiveEmbedding(value: EmbeddingProfile) {
    activeEmbeddingSaving = true;
    activeEmbeddingError = null;
    activeEmbeddingSaved = false;
    try {
      await invoke<void>('app_state_set', {
        key: APP_STATE_KEY_ACTIVE_EMBEDDING,
        value,
      });
      activeEmbedding = value;
      activeEmbeddingSaved = true;
      setTimeout(() => { activeEmbeddingSaved = false; }, 2000);
    } catch (e) {
      activeEmbeddingError = String(e);
    } finally {
      activeEmbeddingSaving = false;
    }
  }

  // ── Diagnostic log level (v0.2.91 WP-L, plan decision #21) ────────────
  //
  // GLOBAL knob backed by app_state `logging.level`. Read the header comment
  // above `WINDOW_PREF_KEYS` first: `logging_level` (underscore) was DELETED
  // from this page in v0.2.91 for having no consumer, and
  // `tests/test_v0291_pref_keys_have_consumers.py` exists to keep a
  // consumer-less pref from coming back. This is a DIFFERENT key with a real
  // consumer chain, and the test asserts every link of it:
  //
  //   consumer: `vct_launcher_core::logging::resolve_log_level`
  //     · written here through the dedicated `set_logging_level` command
  //       (NOT `set_module_setting` — a test pins that too, and not the generic
  //       `app_state_set` either, because the command also validates the
  //       value, applies it to the running process and re-projects env);
  //     · read at launcher startup (`crate::logging::init_early` →
  //       `apply_stored_level`) and by the hub at its own startup;
  //     · projected to each project's `.claude/env` as VCO_LOG_LEVEL by
  //       `vco_lib/config_projection.py`, in the DEFAULTED form so an
  //       operator's own export still wins.
  //
  // Deliberately NOT added to WINDOW_PREF_KEYS: that array is asserted to
  // contain exactly the three tray prefs, and this pref has its own command
  // pair and its own section.
  const LOG_LEVEL_CONSUMER = 'resolve_log_level';
  const LOG_LEVEL_OPTIONS = [
    { value: 'error', label: 'error — failures only' },
    { value: 'warn', label: 'warn — failures and warnings' },
    { value: 'info', label: 'info (default)' },
    { value: 'debug', label: 'debug — verbose, for troubleshooting' },
  ];
  const LOG_LEVEL_DEFAULT = 'info';

  interface LoggingLevelState {
    stored: string | null;
    effective: string;
    env_override: boolean;
    default_level: string;
  }

  let logLevel = $state<string>(LOG_LEVEL_DEFAULT);
  let logLevelEffective = $state<string>(LOG_LEVEL_DEFAULT);
  let logLevelEnvOverride = $state(false);
  let logLevelLoading = $state(false);
  let logLevelSaving = $state(false);
  let logLevelSaved = $state(false);
  let logLevelError = $state<string | null>(null);

  function applyLogLevelState(state: LoggingLevelState): void {
    logLevelEffective = state.effective;
    logLevelEnvOverride = state.env_override;
    const stored = state.stored;
    if (stored && LOG_LEVEL_OPTIONS.some((o) => o.value === stored)) {
      logLevel = stored;
    } else {
      if (stored) {
        // Defensive: a level the UI does not know about (hand-edited row, or
        // a future value) falls back to the default rather than rendering a
        // dropdown whose displayed value is not one of its options.
        console.warn('Unknown logging.level value, falling back:', stored);
      }
      logLevel = state.default_level || LOG_LEVEL_DEFAULT;
    }
  }

  async function loadLogLevel(): Promise<void> {
    logLevelLoading = true;
    logLevelError = null;
    try {
      applyLogLevelState(await PREF_LOADERS.logLevel.load<LoggingLevelState>());
    } catch (e) {
      logLevelError = String(e);
    } finally {
      logLevelLoading = false;
    }
  }

  async function saveLogLevel(value: string): Promise<void> {
    logLevelSaving = true;
    logLevelError = null;
    logLevelSaved = false;
    try {
      // The command returns the re-read state, so the row renders from what
      // is actually stored and in force — including whether an environment
      // override is currently beating the saved choice.
      applyLogLevelState(
        await invoke<LoggingLevelState>('set_logging_level', { level: value }),
      );
      logLevelSaved = true;
      setTimeout(() => {
        logLevelSaved = false;
      }, 2000);
    } catch (e) {
      logLevelError = String(e);
      // Re-read so the control snaps back to the stored value rather than
      // showing a pick the backend refused.
      await loadLogLevel();
    } finally {
      logLevelSaving = false;
    }
  }

  // ── Volume location (v0.2.23 F2 wave 2b, relocated) ───────────────────
  // Container data location for Weaviate / Ollama / code-embed. Migration
  // is a two-step flow: dry-run plan → user confirms → backend copies,
  // verifies health, removes legacy volumes. Phase progress streams via
  // `volumes://migrate-progress` events from the Rust side (see
  // commands/storage_ux.rs::MigratePhase).
  interface VolumeWithSize {
    name: string;
    mountpoint: string;
    size_bytes: number | null;
    size_human: string | null;
    role: string;
  }
  interface VolumesConfig {
    volumes_path: string;
    mode: string;
    legacy_mapping: { volume_name: string; mountpoint: string; role: string }[];
    total_size_human: string | null;
    volumes: VolumeWithSize[];
  }
  interface MigrationPlan {
    from_mode: string;
    to_path: string;
    volumes_to_copy: VolumeWithSize[];
    total_bytes: number;
    total_human: string;
    estimated_seconds: number;
    free_bytes_at_target: number | null;
    insufficient_free_space: boolean;
    warnings: string[];
  }
  interface MigratePhaseEvent {
    phase:
      | 'stopping_containers'
      | { copying_volume: { volume_role: string; index: number; total: number } }
      | 'writing_override'
      | 'starting_containers'
      | 'waiting_for_health'
      | 'removing_legacy_volumes'
      | 'done'
      | { rolling_back: { reason: string } };
    message: string;
  }
  let volumesConfig = $state<VolumesConfig | null>(null);
  let volumesLoading = $state(false);
  let volumesError = $state<string | null>(null);
  let migratingVolumes = $state(false);
  let migratePath = $state('');
  let migrationPlan = $state<MigrationPlan | null>(null);
  let migrationError = $state<string | null>(null);
  let migrationPhaseLabel = $state<string | null>(null);
  let migrationCopyProgress = $state<{ index: number; total: number } | null>(null);

  async function refreshVolumes() {
    volumesLoading = true;
    volumesError = null;
    try {
      volumesConfig = await PREF_LOADERS.volumes.load<VolumesConfig>();
    } catch (e) {
      volumesError = String(e);
    } finally {
      volumesLoading = false;
    }
  }

  async function startMigrationDryRun() {
    if (!migratePath.trim()) {
      migrationError = 'Pick a target path first.';
      return;
    }
    migrationError = null;
    try {
      migrationPlan = await invoke<MigrationPlan>('set_volumes_config_dry_run', {
        path: migratePath.trim(),
      });
    } catch (e) {
      migrationError = String(e);
    }
  }

  async function confirmMigration() {
    if (!migrationPlan) return;
    if (migrationPlan.insufficient_free_space) {
      migrationError = 'Insufficient free space at target — pick a larger volume.';
      return;
    }
    migratingVolumes = true;
    migrationError = null;
    migrationPhaseLabel = 'Starting…';
    migrationCopyProgress = null;

    // Subscribe to phase events for the duration of this call. listen()
    // is dynamically imported so the import doesn't pollute the top-
    // level namespace if Tauri's event API is unavailable in tests.
    const { listen } = await import('@tauri-apps/api/event');
    const unlisten = await listen<MigratePhaseEvent>(
      'volumes://migrate-progress',
      (ev) => {
        const { phase, message } = ev.payload;
        migrationPhaseLabel = message;
        if (typeof phase === 'object' && 'copying_volume' in phase) {
          migrationCopyProgress = {
            index: phase.copying_volume.index,
            total: phase.copying_volume.total,
          };
        } else {
          migrationCopyProgress = null;
        }
      }
    );

    try {
      await invoke('migrate_volumes', {
        path: migrationPlan.to_path,
        confirmed: true,
      });
      migrationPlan = null;
      migratePath = '';
      await refreshVolumes();
    } catch (e) {
      migrationError = String(e);
    } finally {
      unlisten();
      migratingVolumes = false;
      migrationPhaseLabel = null;
      migrationCopyProgress = null;
    }
  }

  function cancelMigration() {
    migrationPlan = null;
    migratePath = '';
    migrationError = null;
  }

  // ── About (v0.2.23 F2 wave 2b, relocated) ─────────────────────────────
  // Read-only application info. `getVersion()` returns the version baked
  // into Cargo.toml at build time. Soft-fail if Tauri's API is unavailable
  // (e.g. running the launcher in browser mode for dev).
  let appVersion = $state('');
  async function loadAppVersion() {
    try {
      appVersion = await PREF_LOADERS.appVersion.load();
    } catch {
      appVersion = '';
    }
  }

  // ── State directory (v0.2.34 Agent I) ────────────────────────────────
  // Read-only display of `vct_root_dir()` — the launcher's state-root
  // (launcher.db, hub.port, hub.db, modules/, projects.json, ...). The
  // resolver lives in `vct-launcher-core::paths::vct_root_dir()`, honours
  // the `VCT_STATE_DIR` env var, and falls back to `~/.vct/` (Linux/macOS)
  // or the directories-crate equivalent on Windows. Surfacing it in
  // Preferences gives users a way to discover where launcher state lives
  // without grepping the docs — and the tooltip documents the env-var
  // override so dev runs can be isolated from production state. The
  // companion Tauri command is `storage_ux::get_resolved_vct_root_dir`.
  // A "Move state directory" button is intentionally NOT added here —
  // that's deferred to v0.2.35 per the backlog (it would need a
  // structured migration pipeline + restart, not just a path resolver).
  let stateDir = $state<string>('');
  let stateDirError = $state<string | null>(null);
  let stateDirCopied = $state(false);

  async function loadStateDir() {
    stateDirError = null;
    try {
      stateDir = await PREF_LOADERS.stateDir.load();
    } catch (e) {
      stateDirError = String(e);
      stateDir = '';
    }
  }

  /**
   * Copy the resolved state directory path to the system clipboard. Same
   * defensive fallback pattern as `OrchestratorUpdateDivergenceModal`'s
   * `openClone()` — `navigator.clipboard.writeText` is gated behind a
   * presence check so the function doesn't throw in non-browser contexts
   * (no SSR here in Tauri, but the pattern is consistent across the
   * codebase). Shows a transient "Copied!" hint that clears after 2s.
   */
  async function copyStateDir() {
    if (!stateDir) return;
    try {
      if (typeof navigator !== 'undefined' && navigator.clipboard) {
        await navigator.clipboard.writeText(stateDir);
        stateDirCopied = true;
        setTimeout(() => { stateDirCopied = false; }, 2000);
      } else {
        toast.error('Clipboard API unavailable');
      }
    } catch (e) {
      toast.error(`Copy failed: ${e}`);
    }
  }

  // v0.2.100 (WP-16): ONE handler per registry entry — the `Record` type in
  // `PrefLoaderHandlers` makes a missing or misspelt key a type error. The
  // registry, not this page, decides which run at mount.
  let shownPanels = $state({ artifactTool: false, dualFlags: false });
  const loaders = createPreferenceLoaders({
    windowPrefs: loadWindowPrefs,
    embeddingCatalog: loadEmbeddingCatalog,
    openAiKeyEvents: subscribeOpenAiEvents,
    artifactTool: () => { shownPanels.artifactTool = true; },
    kgSummary: loadKgSummarySettings,
    kgReviewerModel: loadKgReviewerModel,
    codeEmbed: loadCodeEmbedSettings,
    codeEmbedStatus: loadCodeEmbedStatus,
    openAiEmbeddingsConsent: loadOpenAiEmbeddingsConsent,
    ollamaModels: fetchOllamaModels,
    stateDir: loadStateDir,
    pat: loadPat,
    openAi: loadOpenAi,
    rlLocal: loadRlLocalState,
    rlUploadConsent: loadRlUploadConsent,
    rlGlobalTelemetry: loadRlGlobalTelemetryState,
    gatewayApiKeyFallback: loadGatewayApiKeyFallback,
    dualFlags: () => { shownPanels.dualFlags = true; },
    logLevel: loadLogLevel,
    hardwareSnapshot: loadInitialHardwareSnapshot,
    bootAutostart: loadBootAutostart,
    sessionAutostart: loadSessionAutostart,
    engineAutostart: loadEngineAutostart,
    servicesWatcher: loadServicesWatcher,
    moduleUpdateAutoCheck: loadModuleUpdateAutoCheck,
    services: refreshServices,
    activeEmbedding: loadActiveEmbedding,
    volumes: refreshVolumes,
    appVersion: loadAppVersion,
  });

  onMount(() => {
    loaders.mountEager();
  });
  // Re-read the per-project RL flag when the selected project changes — but
  // only once its section has been opened (the registry owns first load).
  $effect(() => { if ($selectedProject) loaders.refresh('rlLocal'); });

  onDestroy(() => {
    // Existing hwprogress cleanup is in the earlier onDestroy; both
    // hooks are safe to register independently.
    if (unlistenOpenAiInvalidated) {
      unlistenOpenAiInvalidated();
      unlistenOpenAiInvalidated = null;
    }
    if (unlistenOpenAiRestored) {
      unlistenOpenAiRestored();
      unlistenOpenAiRestored = null;
    }
    // If the user navigates away with the confirm modal open, resolve
    // it as `false` so the Apply Promise doesn't dangle.
    if (openaiConfirm.resolve) {
      openaiConfirm.resolve(false);
    }
  });
</script>

<svelte:head>
  <title>Preferences — VCT Launcher</title>
</svelte:head>

<div class="pr-page">
  <header class="pr-header">
    <button class="pr-back" onclick={() => goto('/')}>← Back</button>
    <h1>Preferences</h1>
  </header>

  <main class="pr-main">
    <!-- Page layout (owner-approved mockup, 2026-12): what every user needs
         first, in three plain groups; every technical section appears below
         only with the top bar's "Advanced settings" switch on, under purple
         "Advanced · …" groups. Sections only MOVED here: each keeps its
         controls, loaders and behaviour. -->
    <PrefsGroup
      id="pr-g-general" title="General"
    >
      <!-- Updates: installed version, pending update and the same actions as
           the top-bar badge (PrefsUpdatesRow); "All update options" opens
           Preferences → Updates, the former content of this section. -->
      <section class="pr-section">
        <PrefsUpdatesRow />
      </section>

      <!-- Startup: two independent switches — the background hub's OS boot
           registration (login), and the launcher's own tray-only start with
           a Claude Code session / VS Code folder open (v0.2.95, R2). -->
      <section class="pr-section" use:lazySection={{ loaders, keys: ['bootAutostart', 'sessionAutostart', 'engineAutostart'] }} aria-labelledby="pr-startup-title">
        <h2 class="pr-section-title" id="pr-startup-title">Start with your computer</h2>
        <p class="pr-plain">Keeps memory and search ready when you open Claude Code.</p>
        <div class="pr-onboarding-row">
          <div class="pr-onboarding-text">
            <strong>Start background service on login</strong>
            <span class="pr-onboarding-hint">
              Register the vct-hub background service to launch when you log in,
              so Claude Code hooks, MCP servers, and scripts can reach it without
              opening the launcher first. Default off.
            </span>
            {#if bootAutostartState === 'unsupported'}
              <span class="pr-onboarding-hint pr-startup-unsupported">
                Boot autostart isn't available on this machine (the host init
                system can't be inspected). Use the launcher, or start the hub
                manually from a session.
              </span>
            {/if}
            {#if bootAutostartError}
              <span class="pr-onboarding-hint pr-startup-error">{bootAutostartError}</span>
            {/if}
          </div>
          <input
            type="checkbox"
            checked={bootAutostartState === 'enabled'}
            disabled={bootAutostartBusy || bootAutostartState === 'loading' || bootAutostartState === 'unsupported'}
            onchange={toggleBootAutostart}
          />
        </div>

        <div class="pr-onboarding-row">
          <div class="pr-onboarding-text">
            <strong>Start the launcher with a Claude Code session</strong>
            <span class="pr-onboarding-hint">
              {sessionAutostartHint(sessionAutostart)}
            </span>
            {#if sessionAutostartError}
              <span class="pr-onboarding-hint pr-startup-error">{sessionAutostartError}</span>
            {/if}
          </div>
          <input
            type="checkbox"
            checked={sessionAutostart}
            disabled={sessionAutostartBusy}
            onchange={toggleSessionAutostart}
          />
        </div>

        <div class="pr-onboarding-row">
          <div class="pr-onboarding-text">
            <strong>Start the container engine automatically</strong>
            <span class="pr-onboarding-hint">
              {engineAutostartHint(engineAutostart)}
            </span>
            {#if engineAutostartError}
              <span class="pr-onboarding-hint pr-startup-error">{engineAutostartError}</span>
            {/if}
          </div>
          <input
            type="checkbox"
            data-testid="container-engine-autostart"
            checked={engineAutostart}
            disabled={engineAutostartBusy}
            onchange={toggleEngineAutostart}
          />
        </div>
      </section>
      <!--
        Window behaviour (v0.2.91 WP-F2).

        Launcher-GLOBAL, so it sits outside the project guard: what the X and
        minimize buttons do cannot depend on which project is selected. Before
        v0.2.91 these lived inside the guard AND were stored per project, so
        they were invisible to anyone without a project selected — and did
        nothing at all when they were visible.
      -->
      <section class="pr-section">
        <h2 class="pr-section-title">Closing the window keeps VCO running</h2>
        <p class="pr-plain">It stays in the system tray, next to the clock.</p>
        <PrefsHelp topic="window" />
        <p class="pr-hint">
          Applies to the launcher window itself, on every project. Stored in
          <code>~/.vct/launcher.db</code>. Changes take effect immediately.
        </p>
        {#if windowPrefsLoading}
          <p class="pr-empty">Loading…</p>
        {:else}
          <ul class="pr-list">
            {#each WINDOW_PREF_KEYS as k}
              <li class="pr-row">
                <div class="pr-onboarding-text">
                  <strong>{k.label}</strong>
                  <span class="pr-onboarding-hint">{k.hint}</span>
                </div>
                <input
                  type="checkbox"
                  checked={windowPrefs[k.key] === true}
                  onchange={(e) =>
                    saveWindowPref(k.key, (e.target as HTMLInputElement).checked)}
                />
              </li>
            {/each}
          </ul>
          <p class="pr-hint">
            Looking for automatic update checks? They live in
            <button class="pr-link-btn" onclick={() => goto('/preferences/updates')}>
              Preferences → Updates
            </button>.
          </p>
        {/if}
      </section>

      <!-- v0.2.23 F2 wave 2b (2026-05-21): Profile. Relocated from the
           user-icon Settings popover. Display name lives in Supabase
           `profiles.name`; email is read-only here (Supabase requires its
           own confirmation flow to change). -->
      <section class="pr-section" aria-labelledby="pr-profile-title">
        <h2 class="pr-section-title" id="pr-profile-title">Your name</h2>
        <p class="pr-plain">Shown in the app.</p>
        <div class="pr-profile-block">
          <div class="pr-profile-field">
            <label class="pr-profile-label" for="pr-profile-name">Display name</label>
            <input
              id="pr-profile-name"
              class="pr-pat-input"
              type="text"
              bind:value={editName}
            />
          </div>
          <div class="pr-profile-field">
            <label class="pr-profile-label" for="pr-profile-email">Email</label>
            <input
              id="pr-profile-email"
              class="pr-pat-input"
              type="email"
              value={$currentUser?.email ?? ''}
              disabled
            />
            <p class="pr-pat-hint">Email cannot be changed here.</p>
          </div>
          <div class="pr-profile-actions">
            <button class="pr-btn-primary" onclick={saveProfile} disabled={savingProfile}>
              {savingProfile ? 'Saving…' : 'Save changes'}
            </button>
            {#if profileSaved}
              <span class="pr-profile-saved">Saved!</span>
            {/if}
            {#if profileError}
              <span class="pr-profile-error">{profileError}</span>
            {/if}
          </div>
        </div>
      </section>
    </PrefsGroup>
    <PrefsGroup
      id="pr-g-accounts" title="Accounts and keys (optional)"
    >

      <section class="pr-section" use:lazySection={{ loaders, keys: ['pat'] }}>
        <h2 class="pr-section-title">GitHub access token</h2>
        <p class="pr-plain">
          Optional. Used by the update check, and given to your projects as
          <code>GITHUB_TOKEN</code> so their tools can reach GitHub, for example to
          save your code online.
        </p>
        <PrefsHelp topic="github-token" />
        <div class="pr-pat-row">
          <div class="pr-onboarding-text">
            <strong>
              {patPresent ? 'Token saved' : 'No token saved'}
              {#if patPresent && patPreview}<span class="pr-pat-preview">{patPreview}</span>{/if}
            </strong>
            <span class="pr-onboarding-hint">
              Stored in your OS keychain. Used by the launcher's update flow and propagated to
              registered projects' env files (<code>GITHUB_TOKEN</code>) when active. Replacing
              the token rotates it everywhere; clearing it removes it from the keychain (your
              <code>~/.vct-secrets/shared/github_pat</code> file, if any, is left untouched).
            </span>
          </div>
          <div class="pr-pat-actions">
            {#if !patEditing}
              <button class="pr-btn" onclick={() => { patEditing = true; patError = null; }}>
                {patPresent ? 'Replace…' : 'Add token…'}
              </button>
              {#if patPresent}
                <button
                  class="pr-btn pr-btn-danger"
                  disabled={patClearing}
                  onclick={() => (showPatClearConfirm = true)}
                >
                  {patClearing ? 'Clearing…' : 'Clear'}
                </button>
              {/if}
            {/if}
          </div>
        </div>

        {#if patEditing}
          <div class="pr-pat-edit">
            <input
              class="pr-pat-input"
              type="password"
              placeholder="ghp_…"
              bind:value={patNewValue}
              disabled={patSaving}
            />
            <div class="pr-pat-edit-actions">
              <button
                class="pr-btn"
                onclick={() => { patEditing = false; patNewValue = ''; patError = null; }}
                disabled={patSaving}
              >
                Cancel
              </button>
              <button
                class="pr-btn-primary"
                onclick={savePat}
                disabled={patSaving || !patNewValue.trim()}
              >
                {patSaving ? 'Saving…' : 'Save'}
              </button>
            </div>
            <p class="pr-pat-hint">
              Generate at github.com → Settings → Developer settings → Personal access tokens.
              Scope <code>repo</code> is enough for read-only update checks; add <code>workflow</code>
              if you need to push commits that modify <code>.github/workflows/</code>.
            </p>
          </div>
        {/if}

        {#if patError}<p class="pr-error">{patError}</p>{/if}
      </section>

      <!-- OpenAI API key (v0.2.18 Commit 7).
           Symmetric to the GitHub PAT row above. Key is stored in the OS
           keychain via `register_openai_api_key`; presence + masked
           preview surface via `has_openai_api_key` / `get_openai_api_key_preview`.
           Apply validates + persists; Re-check re-validates the stored
           key without retyping; Clear removes keychain + recovery
           breadcrumbs. Per the v0.2.18 locked rule, post-Apply success
           shows a styled-modal consent prompt before flipping the new-
           project defaults to openai-*. -->
      <section class="pr-section" use:lazySection={{ loaders, keys: ['openAi', 'openAiEmbeddingsConsent', 'codeEmbedStatus'] }} aria-labelledby="pr-openai-title">
        <h2 class="pr-section-title" id="pr-openai-title">OpenAI API key (optional)</h2>
        <p class="pr-plain">
          Optional and paid: OpenAI charges for every use of this key. Only needed
          if you prefer OpenAI's online embeddings for memory and code search to the
          free ones that run on your computer.
        </p>
        <div class="pr-pat-row">
          <div class="pr-onboarding-text">
            <strong>
              {#if openaiPresent}
                Key saved
                {#if openaiPreview}<span class="pr-pat-preview">{openaiPreview}</span>{/if}
              {:else}
                No key saved
              {/if}
            </strong>
            <span class="pr-onboarding-hint">
              Use OpenAI for embeddings (KG + code graph) if you prefer cloud-quality
              vectors over local. Stored in your OS keychain — never written to plain
              files. Validation uses the free <code>GET /v1/models/text-embedding-3-small</code>
              probe (no tokens consumed). Leaving this blank keeps the launcher on
              local models (recommended for most users).
            </span>
            <!-- v0.2.102 W6-B2: the EMBEDDINGS consent (KG text + code graph). -->
            <label class="pr-kgsum-checkbox" data-testid="openai-embeddings-consent">
              <input
                type="checkbox"
                checked={openaiEmbeddingsEffective}
                onchange={(e) => {
                  const t = e.currentTarget as HTMLInputElement;
                  void saveOpenAiEmbeddingsConsent(t.checked);
                }}
                disabled={openaiEmbeddingsSaving}
              />
              <span>Allow OpenAI for embeddings (KG + code graph; incurs cost)</span>
            </label>
            {#if openaiEmbeddingsConsent === null}
              <span class="pr-onboarding-hint">
                Not set — following your embedding profile ({openaiEmbeddingsEffective
                  ? 'on: OpenAI is your active embedding profile' : 'off'}). Tick or untick to decide.
              </span>
            {/if}
            {#if openaiEmbeddingsError}
              <span class="pr-onboarding-hint pr-kgsum-warn">{openaiEmbeddingsError}</span>
            {/if}
          </div>
          <div class="pr-pat-actions">
            {#if openaiPresent}
              <button
                class="pr-btn"
                disabled={openaiBusy}
                onclick={() => void recheckOpenAi()}
                aria-label="Re-check stored OpenAI key validity"
              >
                {openaiBusy && openaiStatus.kind === 'working' ? 'Checking…' : 'Re-check'}
              </button>
              <button
                class="pr-btn pr-btn-danger"
                disabled={openaiBusy}
                onclick={() => (openaiShowClearConfirm = true)}
                aria-label="Remove OpenAI key from keychain"
              >
                Clear
              </button>
            {/if}
          </div>
        </div>

        <!-- Input row. Always rendered (unlike PAT's two-state collapse)
             because the Apply button doubles as a re-check trigger when
             the input is empty + a key is stored. -->
        <div class="pr-pat-edit">
          <label class="pr-openai-label" for="pr-openai-input">
            {openaiPresent ? 'Replace key (leave empty to re-check stored key)' : 'API key'}
          </label>
          <div class="pr-openai-input-row">
            <input
              id="pr-openai-input"
              class="pr-pat-input pr-openai-input"
              type={openaiShow ? 'text' : 'password'}
              placeholder={openaiPresent ? '••••••••' : 'sk-…'}
              bind:value={openaiInput}
              disabled={openaiBusy}
              autocomplete="off"
              spellcheck="false"
              aria-describedby="pr-openai-status"
            />
            <button
              class="pr-btn pr-openai-show-btn"
              type="button"
              onclick={() => (openaiShow = !openaiShow)}
              disabled={openaiBusy || openaiInput.length === 0}
              aria-label={openaiShow ? 'Hide API key' : 'Show API key'}
            >
              {openaiShow ? 'Hide' : 'Show'}
            </button>
            <button
              class="pr-btn-primary"
              onclick={() => void applyOpenAiKey()}
              disabled={openaiBusy}
            >
              {#if openaiBusy && openaiStatus.kind === 'working'}
                Working…
              {:else if openaiInput.trim() === '' && openaiPresent}
                Re-check existing key
              {:else}
                Apply
              {/if}
            </button>
          </div>

          <!-- Status indicator. One-line summary keyed by `openaiStatus.kind`.
               Colors mirror existing PR conventions: green = valid, red =
               invalid, yellow = previously-valid-failing (kept-stored case),
               grey = idle / unvalidated. -->
          <p
            id="pr-openai-status"
            class="pr-openai-status pr-openai-status-{openaiStatus.kind}"
            role="status"
            aria-live="polite"
          >
            {#if openaiStatus.kind === 'idle'}
              <span class="pr-openai-status-icon" aria-hidden="true">○</span>
              <span>Not yet validated.</span>
            {:else if openaiStatus.kind === 'unvalidated'}
              <span class="pr-openai-status-icon" aria-hidden="true">○</span>
              <span>Stored — click Re-check to verify validity.</span>
            {:else if openaiStatus.kind === 'working'}
              <span class="pr-openai-status-icon" aria-hidden="true">⟳</span>
              <span>Validating…</span>
            {:else if openaiStatus.kind === 'valid'}
              <span class="pr-openai-status-icon" aria-hidden="true">✓</span>
              <span>
                Valid — <code>{openaiStatus.model}</code> accessible{openaiStatus.rateLimited
                  ? ' (rate-limited at probe time, key itself is fine)'
                  : ''}.
              </span>
            {:else if openaiStatus.kind === 'previously_valid_failing'}
              <span class="pr-openai-status-icon" aria-hidden="true">⚠</span>
              <span>
                Previously valid, currently failing — key kept stored.
                Reason: {openaiStatus.reason}{openaiStatus.httpStatus !== null
                  ? ` (HTTP ${openaiStatus.httpStatus})`
                  : ''}.
              </span>
            {:else if openaiStatus.kind === 'invalid'}
              <span class="pr-openai-status-icon" aria-hidden="true">✕</span>
              <span>
                Invalid: {openaiStatus.reason}{openaiStatus.httpStatus !== null
                  ? ` (HTTP ${openaiStatus.httpStatus})`
                  : ''}.
              </span>
            {:else if openaiStatus.kind === 'error'}
              <span class="pr-openai-status-icon" aria-hidden="true">!</span>
              <span>Network error: {openaiStatus.detail}.</span>
            {/if}
          </p>
          <p class="pr-pat-hint">
            Generate at <code>platform.openai.com</code> → API keys → Create new
            secret key. Project-scoped keys must include
            <code>text-embedding-3-small</code> in their model allowlist.
          </p>
        </div>
      </section>

      <!-- Secrets (PR-4, v0.2.11). Cross-cutting OS-keychain manager;
           deep-linked from the sidebar too. The Open button takes the
           user to the dedicated route so the import sub-page stays one
           click away from the manager. -->
      <section class="pr-section">
        <h2 class="pr-section-title">Secrets</h2>
        <div class="pr-onboarding-row">
          <div class="pr-onboarding-text">
            <strong>Keychain manager</strong>
            <span class="pr-onboarding-hint">
              Per-project, shared, and global keychain entries used by orchestrator
              modules. Includes a bulk-import surface for migrating existing on-disk
              secrets (<code>~/.vct-secrets/</code> and project <code>.env</code> files)
              into the OS keychain.
            </span>
          </div>
          <button class="pr-btn" onclick={() => goto('/preferences/secrets')}>
            Open
          </button>
        </div>
      </section>
    </PrefsGroup>
    <PrefsGroup
      id="pr-g-providers" title="Other AI providers (optional)"
      intro="Use models from other companies inside Claude Code. Each one needs your own subscription and key; if you don't have one, leave it off." help="providers"
    >
      <!-- Machine-wide, so it lives here rather than on Home. -->
      <ModelProvidersCard />
    </PrefsGroup>

    {#if !$advancedMode}
      <p class="pr-hidden-hint" data-testid="prefs-advanced-hint">
        Technical settings are hidden. Turn on "Advanced settings" to see them.
      </p>
    {:else}
      <PrefsGroup
        id="pr-g-memory" title="Advanced · Memory and search" advanced help="memory"
      >

        <!-- v0.2.23 F2 wave 2b: Embedding profile (global). Relocated from
             the popover. GLOBAL ACTIVE_EMBEDDING knob, distinct from the
             per-new-project "Default embedding models" rows just below. Backed by app_state key `embedding.active_profile`; flows
             into per-project envs via ProjectEnvSettings::populate. -->
        <section class="pr-section" use:lazySection={{ loaders, keys: ['activeEmbedding'] }} aria-labelledby="pr-active-emb-title">
          <h2 class="pr-section-title" id="pr-active-emb-title">Embedding profile (global)</h2>
          <div class="pr-onboarding-row">
            <div class="pr-onboarding-text">
              <strong>Active profile</strong>
              <span class="pr-onboarding-hint">
                Which model the launcher uses for KG / Codegraph embeddings.
                Changing this affects every project created or refreshed from
                now on. Existing KG collections keep their stored embeddings and
                stay searchable with the model they are complete in; the new
                model's vectors are filled in alongside on the next whole-tree
                sync, and searches move to it once complete (status below).
                <br /><br />
                Note: this is distinct from the per-new-project
                <strong>Default embedding models</strong> section just below. That
                section controls the model that goes into a brand-new
                project's binding; this section controls the
                <code>ACTIVE_EMBEDDING</code> env var that propagates to
                every refreshed project's env.
              </span>
            </div>
            <select
              class="pr-kgsum-select pr-active-emb-select"
              value={activeEmbedding}
              onchange={(e) => {
                const target = e.currentTarget as HTMLSelectElement;
                void saveActiveEmbedding(target.value as EmbeddingProfile);
              }}
              disabled={activeEmbeddingLoading || activeEmbeddingSaving}
              aria-label="Active embedding profile"
            >
              <option value="qwen3">qwen3 (1024-dim, default)</option>
              <option value="arctic">arctic (1024-dim, legacy)</option>
              <option value="codesage">codesage (2048-dim, code-only)</option>
              <option value="openai">openai (3072-dim, paid)</option>
            </select>
          </div>
          {#if activeEmbeddingSaving}
            <p class="pr-hint">Saving…</p>
          {:else if activeEmbeddingSaved}
            <p class="pr-hint pr-kgsum-saved">Saved!</p>
          {/if}
          {#if activeEmbeddingError}
            <p class="pr-error">Couldn't save: {activeEmbeddingError}</p>
          {/if}
          <!-- v0.2.102 W6-I: per project, each KG collection's recorded (searched)
               model vs the selected one + fill progress, and the duplicate scan
               with its "objects missing the vector" list. -->
          <KgEmbedStatus />
        </section>

        <!--
          Default embedding models for new projects (v0.2.18 Commit 8).
          App-level. (v0.2.102 W6-J: the text default no longer seeds a
          per-binding KG model — that column is retired; the KG embeds with the
          global profile this save also stamps.) Populated from the live
          catalog so users can only pick what their machine can serve;
          unavailable models render greyed-out with a tooltip explaining
          why. Per the v0.2.18 locked rule (no-auto-switch), this is the
          EXPLICIT consent surface for any change to defaults.
        -->
        <section class="pr-section">
          <h2 class="pr-section-title">Default embedding models</h2>
          {#if embCatalogError}
            <p class="pr-emb-warn">
              Catalog warning: {embCatalogError}
              <button
                class="pr-link-btn"
                onclick={() => void loadEmbeddingCatalog()}
              >
                retry
              </button>
            </p>
          {/if}
          <div class="pr-onboarding-row">
            <div class="pr-onboarding-text">
              <strong>Text embedding (KG, every project)</strong>
              <span class="pr-onboarding-hint">
                The KG embedding model is one global setting for every project
                and the shared KG. Greyed-out options are unreachable from this
                machine.
                <!-- v0.2.102 W6-B (F3/F5): the save is NOT local — the backend
                     also stamps the global embedding profile and re-projects
                     every project's env (a machine-wide sweep that can take a
                     while). -->
                Saving also sets the global embedding profile (see "Embedding
                profile (global)" above) and refreshes every project's
                environment — this can take a while on machines with many
                projects.
              </span>
            </div>
            <div class="pr-dd">
              <Dropdown
                options={embCatalog ? buildEmbOptions(embCatalog.text_models) : []}
                value={defaultTextModel}
                placeholder={defaultTextSaving ? 'Saving…' : embCatalog ? 'Select model…' : 'Loading…'}
                ariaLabel="Default text embedding"
                disabled={defaultTextSaving}
                onChange={(v: string) => void saveDefaultTextEmbedding(v)}
              />
            </div>
          </div>
          <div class="pr-onboarding-row">
            <div class="pr-onboarding-text">
              <strong>Default code embedding for new projects</strong>
              <span class="pr-onboarding-hint">
                Applied to the codegraph binding when you create a new project.
                Existing projects are not affected.
              </span>
            </div>
            <div class="pr-dd">
              <Dropdown
                options={embCatalog ? buildEmbOptions(embCatalog.code_models) : []}
                value={defaultCodeModel}
                placeholder={defaultCodeSaving ? 'Saving…' : embCatalog ? 'Select model…' : 'Loading…'}
                ariaLabel="Default code embedding"
                disabled={defaultCodeSaving}
                onChange={(v: string) => void saveDefaultCodeEmbedding(v)}
              />
            </div>
          </div>
        </section>

        <!-- v0.2.22 Item #13 (2026-05-20): global retrieval tuning. Five
             env-tunable thresholds (codegraph injection floor + four KG
             tier cutoffs). Stored in <vct_root_dir>/retrieval-tuning.toml
             and read by the hub's /config resolver so headless consumers
             (hooks, MCPs, scripts) see the same values shown here. -->
        <section class="pr-section">
          <h2 class="pr-section-title">Retrieval tuning</h2>
          <div class="pr-onboarding-row">
            <div class="pr-onboarding-text">
              <strong>Codegraph + KG score thresholds</strong>
              <span class="pr-onboarding-hint">
                Tune the score-driven retrieval tiers used by the pre-edit
                context hook and the <code>hybrid_search</code> /
                <code>semantic_graph_search</code> MCPs. Five sliders:
                codegraph injection floor + four KG verbosity tier cutoffs.
                Defaults are calibrated — change only if you have evidence
                the floor is too tight or too loose for your corpus.
                <br /><br />
                Reference:
                <code>knowledge/concepts/score-driven-retrieval-tiers.md</code>.
              </span>
            </div>
            <button
              class="pr-btn"
              title="Open the score-threshold sliders for KG verbosity tiers and the codegraph injection floor"
              onclick={() => goto('/preferences/retrieval')}
            >
              Open
            </button>
          </div>
        </section>

        <!-- v0.2.23 F2 (2026-05-21): KG Summaries — relocated from the
             user-icon Settings popover. Controls the consent gate + model
             selection for `templates/scripts/generate-kg-summary.py`. The
             script reads these app_state keys directly via stdlib sqlite3
             so changes take effect on the next summary generation without
             restarting anything. F3 adds the local Ollama dropdown next
             to the existing OpenAI model picker. -->
        <section class="pr-section" use:lazySection={{ loaders, keys: ['kgSummary', 'ollamaModels'] }} aria-labelledby="pr-kgsum-title">
          <h2 class="pr-section-title" id="pr-kgsum-title">KG Summaries</h2>
          <p class="pr-hint" style="margin-bottom: 10px;">
            LLM-written descriptions and per-chunk summaries used by
            <code>hybrid_search</code>'s <code>detail="summary"</code> tier.
            Search still works without these — the raw KG content is always
            embedded — but summaries improve the score-driven retrieval
            tiers significantly.
          </p>

          <!-- v0.2.106 (owner ruling 2026-11-12): the opt-out for the local
               summary model download (vco_lib.local_summary_model). -->
          {#if kgSummaryLoadedOnce}
            <div class="pr-kgsum-block"><LocalSummaryModel /></div>
          {/if}

          {#if kgSummaryLoading}
            <p class="pr-hint">Loading…</p>
          {:else}
            <!-- Force-override radio. Lets the user pin a specific backend
                 when auto-detect picks the wrong one (e.g. prefer Ollama
                 even when the claude CLI is on PATH). -->
            <div class="pr-kgsum-block">
              <p class="pr-kgsum-block-label">Backend</p>
              <label class="pr-kgsum-radio">
                <input
                  type="radio"
                  name="kg-summary-override"
                  value=""
                  checked={kgSummaryOverride === ''}
                  onchange={() => void saveKgSummaryOverride('')}
                  disabled={kgSummarySaving}
                />
                <span>Auto (claude CLI &gt; cloud vendor &gt; local Ollama &gt; OpenAI w/ consent)</span>
              </label>
              <label class="pr-kgsum-radio">
                <input
                  type="radio"
                  name="kg-summary-override"
                  value="cli"
                  checked={kgSummaryOverride === 'cli'}
                  onchange={() => void saveKgSummaryOverride('cli')}
                  disabled={kgSummarySaving}
                />
                <span>Claude CLI (best quality; uses your subscription)</span>
              </label>
              <label class="pr-kgsum-radio">
                <input
                  type="radio"
                  name="kg-summary-override"
                  value="zai"
                  checked={kgSummaryOverride === 'zai'}
                  onchange={() => void saveKgSummaryOverride('zai')}
                  disabled={kgSummarySaving}
                />
                <span>Z.ai GLM (flash model; uses your subscription key)</span>
              </label>
              <label class="pr-kgsum-radio">
                <input
                  type="radio"
                  name="kg-summary-override"
                  value="qwen"
                  checked={kgSummaryOverride === 'qwen'}
                  onchange={() => void saveKgSummaryOverride('qwen')}
                  disabled={kgSummarySaving}
                />
                <span>QwenCloud (flash model; uses your subscription key)</span>
              </label>
              <label class="pr-kgsum-radio">
                <input
                  type="radio"
                  name="kg-summary-override"
                  value="ollama"
                  checked={kgSummaryOverride === 'ollama'}
                  onchange={() => void saveKgSummaryOverride('ollama')}
                  disabled={kgSummarySaving}
                />
                <span>Local Ollama (no cost)</span>
              </label>
              <label class="pr-kgsum-radio">
                <input
                  type="radio"
                  name="kg-summary-override"
                  value="openai"
                  checked={kgSummaryOverride === 'openai'}
                  onchange={() => void saveKgSummaryOverride('openai')}
                  disabled={kgSummarySaving || !kgSummaryConsent}
                />
                <span>OpenAI API (requires consent below; cost per summary)</span>
              </label>
              <label class="pr-kgsum-radio">
                <input
                  type="radio"
                  name="kg-summary-override"
                  value="skip"
                  checked={kgSummaryOverride === 'skip'}
                  onchange={() => void saveKgSummaryOverride('skip')}
                  disabled={kgSummarySaving}
                />
                <span>Skip (no summaries; saves cost / compute)</span>
              </label>
            </div>

            <!-- OpenAI consent gate. Shared with the F4 Code Graph
                 Embeddings section below — flipping this enables BOTH the
                 KG summary OpenAI radio AND the F4 OpenAI override. -->
            <div class="pr-kgsum-block">
              <label class="pr-kgsum-checkbox">
                <input
                  type="checkbox"
                  checked={kgSummaryConsent}
                  onchange={(e) => {
                    const t = e.currentTarget as HTMLInputElement;
                    void saveKgSummaryConsent(t.checked);
                  }}
                  disabled={kgSummarySaving || !openaiPresent}
                />
                <span>Allow OpenAI for KG summaries (incurs cost)</span>
              </label>
              {#if !openaiPresent}
                <p class="pr-hint pr-kgsum-warn">
                  No OpenAI API key configured — set one in the
                  <strong>OpenAI API key</strong> section under "Accounts and
                  keys" to enable this option.
                </p>
              {:else if kgSummaryConsent}
                <p class="pr-hint pr-kgsum-warn">
                  Heads-up: each summary or embedding triggers an API call
                  against the model picked below. Cost is small per call
                  (≈$0.0001 with gpt-4o-mini, ≈$0.005 with gpt-4o) but adds
                  up across a large KG. Switch to Claude CLI or Local Ollama any
                  time to stop the spend. OpenAI <em>embeddings</em> have their own
                  toggle under <strong>OpenAI API key</strong>.
                </p>
              {/if}
            </div>

            <!-- OpenAI model picker. Only meaningful when consent is
                 granted. -->
            {#if kgSummaryConsent}
              <div class="pr-kgsum-block">
                <label for="pr-kgsum-openai-model" class="pr-kgsum-label">
                  OpenAI model
                </label>
                <select
                  id="pr-kgsum-openai-model"
                  class="pr-kgsum-select"
                  value={kgSummaryModel}
                  onchange={(e) => {
                    const t = e.currentTarget as HTMLSelectElement;
                    void saveKgSummaryModel(t.value);
                  }}
                  disabled={kgSummarySaving}
                >
                  {#each KG_SUMMARY_OPENAI_MODELS as m}
                    <option value={m.id}>{m.label}</option>
                  {/each}
                </select>
              </div>
            {/if}

            <!-- F3: local Ollama model picker. Reads ollamaModels populated
                 by `fetchOllamaModels` when this section (or Code Graph
                 Embeddings) first scrolls into view (registry key
                 `ollamaModels`, lazy — the probe is slow when Ollama is down). Stays visible (even when
                 the override isn't "ollama") so the user can pre-select a
                 model before switching the override — same UX shape as the
                 OpenAI model picker. -->
            <div class="pr-kgsum-block">
              <label for="pr-kgsum-ollama-model" class="pr-kgsum-label">
                Local Ollama model
              </label>
              {#if ollamaModelsLoading}
                <p class="pr-hint">Probing Ollama at {OLLAMA_URL}…</p>
              {:else if ollamaModelsError}
                <p class="pr-hint pr-kgsum-warn">
                  Couldn't reach Ollama at <code>{OLLAMA_URL}</code> ({ollamaModelsError}).
                  Start the Ollama container from the Services page, then
                  <button class="pr-link-btn" onclick={() => void fetchOllamaModels()}>retry</button>.
                </p>
              {:else if ollamaModels.length === 0}
                <p class="pr-hint pr-kgsum-warn">
                  No Ollama models installed. Pull the model for this machine's tier{#if summaryTiers.length}:
                  {#each summaryTiers as tier, i}{i > 0 ? (i === summaryTiers.length - 1 ? ' or ' : ', ') : ' '}<code>ollama pull {tier.model}</code> ({tier.when}){/each}{/if}
                  (re-running the orchestrator update pulls it for you), then
                  <button class="pr-link-btn" onclick={() => void fetchOllamaModels()}>retry</button>.
                </p>
              {:else}
                <select
                  id="pr-kgsum-ollama-model"
                  class="pr-kgsum-select"
                  value={kgSummaryOllamaModel}
                  onchange={(e) => {
                    const t = e.currentTarget as HTMLSelectElement;
                    void saveKgSummaryOllamaModel(t.value);
                  }}
                  disabled={kgSummarySaving}
                >
                  <option value="">— Auto-select —</option>
                  {#each ollamaModels as name}
                    <option value={name}>{name}</option>
                  {/each}
                </select>
              {/if}
            </div>

            <!-- v0.2.96 WP-7b: manual recheck. Hash-frozen fallback rows (from a
                 quota/trust breaker demotion) regenerate only via this action;
                 new/changed nodes resume on the preferred tier at the 5 h
                 cooldown. Targets the selected project, or the orchestrator
                 root when none is selected. -->
            <div class="pr-kgsum-block">
              <p class="pr-kgsum-block-label">Diagnostics</p>
              <button
                class="pr-btn"
                onclick={() => void recheckSummaryBackend()}
                disabled={summaryRechecking}
              >
                {summaryRechecking ? 'Rechecking…' : 'Recheck summary backend now'}
              </button>
              <p class="pr-hint" style="margin-top: 6px;">
                Clears the summary-backend breaker and regenerates the
                hash-frozen fallback rows for
                {#if $selectedProject}
                  <code>{$selectedProject.name}</code>
                {:else}
                  the orchestrator root
                {/if}
                (new and changed nodes resume on the preferred tier by
                themselves at the 5&nbsp;h breaker cooldown). Runs in the
                background — this can take a while on large knowledge trees.
              </p>
            </div>

            {#if kgSummarySaving}
              <p class="pr-hint">Saving…</p>
            {:else if kgSummarySaved}
              <p class="pr-hint pr-kgsum-saved">Saved!</p>
            {/if}
            {#if kgSummaryError}
              <p class="pr-error">Couldn't save: {kgSummaryError}</p>
            {/if}
          {/if}
        </section>

        <!-- v0.2.103 (owner ruling 2026-10-15): the post-commit KG reviewer's
             model — ONE machine-wide setting. Choices + default come from the
             Rust command (the vco_lib/kg_reviewer_config.toml table). -->
        <section class="pr-section" use:lazySection={{ loaders, keys: ['kgReviewerModel'] }} aria-labelledby="pr-kgrev-title">
          <h2 class="pr-section-title" id="pr-kgrev-title">KG commit reviewer</h2>
          {#if kgReviewerError && !kgReviewerInfo}
            <p class="pr-error">Couldn't load: {kgReviewerError}</p>
          {:else if !kgReviewerInfo}
            <p class="pr-hint">Loading…</p>
          {:else}
            <p class="pr-hint" style="margin-bottom: 10px;">{kgReviewerModelHint(kgReviewerInfo)}</p>
            <div class="pr-kgsum-block">
              <label for="pr-kgrev-model" class="pr-kgsum-label">Reviewer model</label>
              <select
                id="pr-kgrev-model"
                class="pr-kgsum-select"
                value={kgReviewerInfo.model}
                onchange={(e) => {
                  const t = e.currentTarget as HTMLSelectElement;
                  void saveKgReviewerModel(t.value);
                }}
                disabled={kgReviewerSaving}
              >
                {#each kgReviewerModelOptions(kgReviewerInfo) as opt}
                  <option value={opt.value}>{opt.label}</option>
                {/each}
              </select>
            </div>
            {#if kgReviewerError}
              <p class="pr-error">Couldn't save: {kgReviewerError}</p>
            {/if}
          {/if}
        </section>

        <!-- v0.2.23 F4 (2026-05-21): Code Graph Embeddings. Mirrors the
             KG-Summaries pattern above — same radio + consent + Ollama
             dropdown layout, different app_state keys. Read-only "detected"
             row reflects `default_code_embedding` (set by install.py during
             hardware selection). -->
        <section class="pr-section" use:lazySection={{ loaders, keys: ['codeEmbed', 'codeEmbedStatus', 'openAiEmbeddingsConsent', 'ollamaModels'] }} aria-labelledby="pr-codeembed-title">
          <h2 class="pr-section-title" id="pr-codeembed-title">Code Graph Embeddings</h2>
          <p class="pr-hint" style="margin-bottom: 10px;">
            Choose the model code-entity embeddings (functions, classes,
            modules, APIs) should use. Defaults to the install-time detected
            backend; pin a specific one to evaluate alternatives or fall back
            from a paid model.
            <!-- v0.2.102 W6-B2 (owner ruling 2026-10-10): applied automatically
                 and additively by vco_lib/code_embed_model.py. -->
            A change is applied automatically: each project's next code-graph run
            adds the new model's vectors beside the existing ones (nothing is
            dropped) and embeds only what is missing; searches keep using the
            model a graph is indexed with until the new one is complete, then
            switch. Switching back to a model that is still complete is instant.
            A per-project choice on the project's Codegraph tab, or an explicit
            <code>CODE_EMBED_MODEL</code> environment variable, wins over this pick.
          </p>

          {#if codeEmbedLoading}
            <p class="pr-hint">Loading…</p>
          {:else}
            <!-- Read-only detected backend. v0.2.102 W6-B (F4): bound to
                 detectedCodeModel — the snapshot captured at load — never
                 defaultCodeModel, which is the live value of the mutable
                 "Default code embedding" Dropdown above. -->
            <div class="pr-kgsum-block">
              <p class="pr-kgsum-block-label">Detected backend</p>
              <p class="pr-hint">
                <code>{detectedCodeModel || '(unset — install hasn\'t run hardware selection)'}</code>
              </p>
            </div>

            <!-- v0.2.102 W6-B2: per project — the recorded (searched) model, the
                 target, its fill progress and whether it is OpenAI-billed. -->
            <div class="pr-kgsum-block" data-testid="code-embed-status">
              <p class="pr-kgsum-block-label">Per-project code graphs</p>
              {#if codeEmbedStatusLoading}
                <p class="pr-hint">Reading each project's code-graph model…</p>
              {:else if codeEmbedStatusError}
                <p class="pr-hint pr-kgsum-warn">Couldn't read the code-graph models: {codeEmbedStatusError}</p>
              {:else if codeEmbedStatus && codeEmbedStatus.projects.length > 0}
                {#each codeEmbedStatus.projects as p (p.prefix)}
                  <div class="pr-codeembed-project">
                    <p class="pr-hint">
                      <strong>{p.name ?? p.prefix}</strong> — searching
                      <code>{p.recorded_model ?? '—'}</code>; target
                      <code>{p.target_model}</code>: {codeEmbedFillText(p)}
                      · {p.cost_bearing ? 'OpenAI-billed' : 'no API cost'}
                    </p>
                    {#if p.record_refused}
                      <p class="pr-hint pr-kgsum-warn">
                        This graph is indexed with an OpenAI model and "Allow OpenAI for embeddings" is
                        off — its searches are refused and no switch starts (its vectors would be lost)
                        until the toggle is on.
                      </p>
                    {/if}
                    {#if p.target_refused}
                      <p class="pr-hint pr-kgsum-warn">
                        The target is an OpenAI model but "Allow OpenAI for embeddings" is off —
                        it is not filled and no API call is made.
                      </p>
                    {/if}
                  </div>
                {/each}
              {:else}
                <p class="pr-hint">No project has a code graph yet.</p>
              {/if}
            </div>

            <div class="pr-kgsum-block">
              <p class="pr-kgsum-block-label">Override</p>
              <label class="pr-kgsum-radio">
                <input
                  type="radio"
                  name="code-embed-override"
                  value=""
                  checked={codeEmbedOverride === '' || codeEmbedOverride === 'auto'}
                  onchange={() => void saveCodeEmbedOverride('')}
                  disabled={codeEmbedSaving}
                />
                <span>Auto (use the detected backend)</span>
              </label>
              <label class="pr-kgsum-radio">
                <input
                  type="radio"
                  name="code-embed-override"
                  value="codesage"
                  checked={codeEmbedOverride === 'codesage'}
                  onchange={() => void saveCodeEmbedOverride('codesage')}
                  disabled={codeEmbedSaving}
                />
                <span>CodeSage-Large-v2 (2048-dim, GPU)</span>
              </label>
              <label class="pr-kgsum-radio">
                <input
                  type="radio"
                  name="code-embed-override"
                  value="qwen3"
                  checked={codeEmbedOverride === 'qwen3'}
                  onchange={() => void saveCodeEmbedOverride('qwen3')}
                  disabled={codeEmbedSaving}
                />
                <span>qwen3-embedding (1024-dim, CPU-friendly fallback)</span>
              </label>
              <label class="pr-kgsum-radio">
                <input
                  type="radio"
                  name="code-embed-override"
                  value="jina"
                  checked={codeEmbedOverride === 'jina'}
                  onchange={() => void saveCodeEmbedOverride('jina')}
                  disabled={codeEmbedSaving}
                />
                <span>Jina code-embeddings (768-dim, lightweight)</span>
              </label>
              <label class="pr-kgsum-radio">
                <input
                  type="radio"
                  name="code-embed-override"
                  value="openai"
                  checked={codeEmbedOverride === 'openai'}
                  onchange={() => void saveCodeEmbedOverride('openai')}
                  disabled={codeEmbedSaving || !openaiEmbeddingsEffective}
                />
                <span>OpenAI embeddings (requires "Allow OpenAI for embeddings"; billed per call — the switch embeds the graph once)</span>
              </label>
              <label class="pr-kgsum-radio">
                <input
                  type="radio"
                  name="code-embed-override"
                  value="ollama"
                  checked={codeEmbedOverride === 'ollama'}
                  onchange={() => void saveCodeEmbedOverride('ollama')}
                  disabled={codeEmbedSaving}
                />
                <span>Other Ollama model (pick below)</span>
              </label>
            </div>

            {#if codeEmbedOverride === 'openai'}
              <div class="pr-kgsum-block">
                <label for="pr-codeembed-openai-model" class="pr-kgsum-label">
                  OpenAI embedding model
                </label>
                <select
                  id="pr-codeembed-openai-model"
                  class="pr-kgsum-select"
                  value={codeEmbedOpenaiModel}
                  onchange={(e) => {
                    const t = e.currentTarget as HTMLSelectElement;
                    void saveCodeEmbedOpenaiModel(t.value);
                  }}
                  disabled={codeEmbedSaving}
                >
                  {#each CODE_EMBED_OPENAI_MODELS as m}
                    <option value={m.id}>{m.label}</option>
                  {/each}
                </select>
              </div>
            {/if}

            {#if codeEmbedOverride === 'ollama'}
              <div class="pr-kgsum-block">
                <label for="pr-codeembed-ollama-model" class="pr-kgsum-label">
                  Ollama model
                </label>
                {#if ollamaModelsLoading}
                  <p class="pr-hint">Probing Ollama at {OLLAMA_URL}…</p>
                {:else if ollamaModelsError}
                  <p class="pr-hint pr-kgsum-warn">
                    Couldn't reach Ollama at <code>{OLLAMA_URL}</code> ({ollamaModelsError}).
                    <button class="pr-link-btn" onclick={() => void fetchOllamaModels()}>retry</button>.
                  </p>
                {:else if ollamaModels.length === 0}
                  <p class="pr-hint pr-kgsum-warn">
                    No Ollama models installed.
                    <button class="pr-link-btn" onclick={() => void fetchOllamaModels()}>retry</button>.
                  </p>
                {:else}
                  <select
                    id="pr-codeembed-ollama-model"
                    class="pr-kgsum-select"
                    value={codeEmbedOllamaModel}
                    onchange={(e) => {
                      const t = e.currentTarget as HTMLSelectElement;
                      void saveCodeEmbedOllamaModel(t.value);
                    }}
                    disabled={codeEmbedSaving}
                  >
                    <option value="">— Select model —</option>
                    {#each ollamaModels as name}
                      <option value={name}>{name}</option>
                    {/each}
                  </select>
                {/if}
              </div>
            {/if}

            {#if codeEmbedSaving}
              <p class="pr-hint">Saving…</p>
            {:else if codeEmbedSaved}
              <p class="pr-hint pr-kgsum-saved">Saved!</p>
            {/if}
            {#if codeEmbedError}
              <p class="pr-error">Couldn't save: {codeEmbedError}</p>
            {/if}
          {/if}
        </section>

        <!-- W3 / v0.2.16 (plan 0.9): re-check for legacy code-graph
             collections. The wizard's "Dismiss for now" button sets a
             persistent flag that suppresses re-detection on subsequent
             launcher boots — that flag auto-resets when the user
             re-analyzes a project, but if the user wants to force a
             re-check WITHOUT re-running an analyzer they can flip the
             flag back here. The wizard re-fires on the next launcher
             start. -->
        <section class="pr-section">
          <!-- v0.2.91 F-24: "Code Graph" is the canonical spelling
               (routes/codegraph/+page.svelte and the project docs both use it);
               this heading was the lone hyphenated outlier, 249 lines from
               "Code Graph Embeddings" under the same class and heading tier. -->
          <h2 class="pr-section-title">Code Graph collections</h2>
          <div class="pr-onboarding-row">
            <div class="pr-onboarding-text">
              <strong>Re-check for legacy collections</strong>
              <span class="pr-onboarding-hint">
                Resets the dismissed-wizard flag so the legacy-collections
                wizard re-fires on the next launcher start. Useful if you
                dismissed the wizard once and want to verify there are no
                new orphans from a subsequent project rename or analyzer
                re-run.
              </span>
            </div>
            <button class="pr-btn" disabled={legacyRechecking} onclick={() => void forceRecheckLegacy()}>
              {legacyRechecking ? 'Resetting…' : 'Re-check'}
            </button>
          </div>
        </section>

        <!-- Local data collection (Stream 1, v0.2.20).
             Three controls for the RL retrieval data pipeline:
               1. Toggle per-project local logging (default ON).
               2. Toggle upload consent (default OFF, opt-in).
               3. Clear local cache button (irreversible).
             All controls carry mouseover tooltips explaining the data flow. -->
        <section class="pr-section" use:lazySection={{ loaders, keys: ['rlLocal', 'rlUploadConsent', 'rlGlobalTelemetry'] }} aria-labelledby="pr-rl-data-title">
          <h2 class="pr-section-title" id="pr-rl-data-title">Local data collection</h2>
          <p class="pr-onboarding-hint">
            The orchestrator collects retrieval-time embedding data for the optional
            RL reranker (a paid module that learns to surface the nodes you actually
            cite). On the free tier this data is collected <strong>locally only</strong>,
            so if you later upgrade to Pro the model can be trained on your history.
            Nothing leaves your machine unless you also opt in to uploads (separate toggle).
          </p>
          <p class="pr-onboarding-hint">
            <strong>What is collected</strong>: KG search queries, the embeddings used
            to rank them, the per-node scores, and (after Claude responds) which titles
            appear in Claude's reply.
            <strong>What is NOT collected</strong>: the full text of Claude's answers,
            code snippets, file paths, or any token / secret values.
          </p>

          <div class="pr-rl-row">
            <label class="pr-rl-toggle"
                   title="When ON, the orchestrator appends every KG retrieval event to ~/.claude/retrieval_rl_data/rl_events.jsonl on this machine. Nothing is uploaded. When OFF, sets RL_LOCAL_LOGGING_DISABLED=true in this project's .claude/env and the writer becomes a no-op.">
              <input type="checkbox" checked={!rlLocalLoggingDisabled}
                disabled={rlLocalLoggingSaving || !$selectedProject}
                onchange={() => void toggleRlLocalLogging()} />
              <strong>Collect retrieval data locally</strong>
              <small>
                ON (default): events appended to <code>~/.claude/retrieval_rl_data/</code>.
                OFF: writes <code>RL_LOCAL_LOGGING_DISABLED=true</code> to
                <code>.claude/env</code> for this project.
              </small>
            </label>
          </div>

          <!-- v0.2.73 Concern-A/C: GLOBAL master toggles (all projects). Stored in
               launcher.db app_state, projected into every project's env. Global OFF
               overrides per-project; when Global ON, individual projects may still
               opt out above. -->
          <div class="pr-rl-row">
            <label class="pr-rl-toggle"
                   title="GLOBAL master switch (all projects). When ON (default), local retrieval-data collection is allowed and each project's own toggle above applies. When OFF, disables local collection for EVERY project regardless of the per-project setting — sets RL_LOCAL_LOGGING_DISABLED_GLOBAL=true in app_state, projected into every project's env.">
              <input type="checkbox" checked={!rlLocalLoggingGlobalDisabled}
                disabled={rlLocalLoggingGlobalSaving}
                onchange={() => void toggleRlLocalLoggingGlobal()} />
              <strong>Collect retrieval data locally — GLOBAL (all projects)</strong>
              <small>
                ON (default): allowed globally; per-project toggle above applies.
                OFF: disables local collection for ALL projects (hard override).
              </small>
            </label>
          </div>

          <div class="pr-rl-row">
            <label class="pr-rl-toggle"
                   title="GLOBAL performance switch (all projects). When ON (default), the paid RL reranker trains live on every answer — the monitor embeds Claude's answer and computes citations to feed the online /rl_update RPC. When OFF, disables that LIVE per-answer training globally; the rerank still works and no online citation/answer-embedding is computed. Sets RL_ONLINE_TRAINING_DISABLED_GLOBAL=true in app_state, projected into every project's env.">
              <input type="checkbox" checked={!rlOnlineTrainingGlobalDisabled}
                disabled={rlOnlineTrainingGlobalSaving}
                onchange={() => void toggleRlOnlineTrainingGlobal()} />
              <strong>Enable online RL training (live per-answer signal) — GLOBAL</strong>
              <small>
                ON (default): live per-answer RL training active (Pro tier).
                OFF: disables the live <code>/rl_update</code> answer-embedding +
                citation RPC globally; rerank still works.
              </small>
            </label>
          </div>

          <div class="pr-rl-row">
            <label class="pr-rl-toggle"
                   title="When ON, locally-collected events are also published (anonymized) to the central training queue and uploaded under the upload-consent telemetry flag (consent.rl_data). When OFF (default), nothing leaves your machine.">
              <input type="checkbox" checked={rlUploadConsent}
                disabled={rlUploadSaving}
                onchange={() => void toggleRlUploadConsent()} />
              <strong>Upload anonymized retrieval data to improve the global model</strong>
              <small>
                OFF (default): no upload. ON: events also publish to
                <code>~/.vibecoded/telemetry.db</code> and ship to the hub under
                <code>consent.rl_data</code>. Query text is omitted from the upload payload.
              </small>
            </label>
          </div>

          <div class="pr-rl-row">
            <button
              class="pr-btn pr-btn-danger"
              title="Deletes every rl_events*.jsonl file under ~/.claude/retrieval_rl_data/. The .v1.bak archives are preserved. This action cannot be undone."
              onclick={() => void clearRlLocalCache()}
              disabled={rlCacheClearing}
            >
              {rlCacheClearing ? 'Clearing…' : 'Clear local cache'}
            </button>
            <span class="pr-rl-hint">
              Wipes the machine-wide <code>rl_events*.jsonl</code> training corpus.
              Per-project <code>.claude/rl-data/</code> directories are untouched.
            </span>
          </div>
        </section>

        <!-- v0.2.91 WP-L (decision #22): host-wide defaults for the three dual
             embedding / RL-logging flags. Sibling of the app_state-backed RL
             globals above, so it lives here rather than on /preferences/modules
             (that page is a module-enablement CATALOG, a different concept).

             NOTE the precedence difference from the two "— GLOBAL (all
             projects)" toggles immediately above: those are HARD OVERRIDES that
             beat every per-project setting. These are DEFAULTS that any explicit
             per-project choice beats, in both directions. The panel's own copy
             says so in its own words — every scope-naming string in it derives
             from its `scope` prop, so the two mounts cannot describe each other.
             Vocabulary is kept apart deliberately: "host-wide default" here,
             "GLOBAL (all projects)" reserved for the overrides. -->
        <!-- No heading here on purpose: the panel renders its own, derived from
             its `scope` prop. A wrapper heading would be a second name for the
             same thing that this page — not the component — controls, which is
             exactly how two mounts start describing each other wrongly. -->
        <section class="pr-section" use:lazySection={{ loaders, keys: ['dualFlags'] }}>
          {#if shownPanels.dualFlags}<DualWriteFlagsPanel scope="global" />{/if}
        </section>
      </PrefsGroup>
      <PrefsGroup
        id="pr-g-ai" title="Advanced · AI usage" advanced help="ai"
      >

        <!-- v0.2.104 API-1: VCO's background `claude -p` jobs retry once with the
             Claude API key when the subscription is out. The key itself lives in
             Secrets (shared scope, name ANTHROPIC_API_KEY_GATEWAY); this switch
             only decides whether a subscription quota refusal may spend it. -->
        <section class="pr-section" use:lazySection={{ loaders, keys: ['gatewayApiKeyFallback'] }} aria-labelledby="pr-gateway-apikey-title">
          <h2 class="pr-section-title" id="pr-gateway-apikey-title">Claude API key for background jobs</h2>
          <div class="pr-rl-row">
            <label class="pr-rl-toggle"
                   title="When ON, a VCO background claude -p job (knowledge-graph and code summaries, the post-commit KG review) refused because the Claude subscription is out of usage retries once with the Claude API key saved in Secrets → Shared as ANTHROPIC_API_KEY_GATEWAY. Billed to the Console organisation that key belongs to.">
              <input type="checkbox" checked={gatewayApiKeyFallback}
                disabled={gatewayApiKeyFallbackSaving}
                onchange={() => void toggleGatewayApiKeyFallback()} />
              <strong>Retry background jobs with the Claude API key when the subscription is out</strong>
              <small>
                OFF (default). ON: when the subscription is out of usage, VCO's
                background <code>claude -p</code> jobs (knowledge-graph and code
                summaries, the post-commit KG review) each retry their failed call
                once with your Claude API key (Secrets → Shared,
                <code>ANTHROPIC_API_KEY_GATEWAY</code>), passed to the job's
                environment only; once the key serves, the rest of that run uses
                it directly, and a key Anthropic refuses is not tried again until
                the 5-hour quota cooldown has passed. Only the Shared slot answers
                for this name — a project's own secret of the same name is never
                used. The retry runs as a plain headless job, so Anthropic bills
                it to the key; chat sessions are not affected by this switch.
              </small>
            </label>
          </div>
        </section>

        <!-- v0.2.92 WP-11: the version-keyed CHAT-model context table. Editable
             here, exported to the file the model gateway reads. Distinct from the
             EMBEDDING-model token limits used by the chunker — different models,
             different consumer, and deliberately opposite lookup rules. -->
        <section class="pr-section">
          <h2 class="pr-section-title">Chat-model context windows</h2>
          <div class="pr-onboarding-row">
            <div class="pr-onboarding-text">
              <strong>Per-model context windows the gateway advertises</strong>
              <span class="pr-onboarding-hint">
                Claude Code assumes a conservative window for a model id it does not
                recognise, so a 1M-context model reads as far fuller than it is and
                <code>/compact</code> fires early. This table — keyed by full model
                id, because one minor version can have five times the window of the
                previous one — is what the model gateway uses to advertise the right
                size. Shipped with the official vendor figures and their citations;
                editable, and your edits survive a reseed.
              </span>
            </div>
            <button class="pr-btn" onclick={() => goto('/preferences/chat-model-context')}>
              Open
            </button>
          </div>
          <!-- v0.2.105: more than one of the user's Claude logins through the
               gateway; each project picks one (Project → Identity). -->
          <div class="pr-onboarding-row">
            <div class="pr-onboarding-text">
              <strong>Claude accounts</strong>
              <span class="pr-onboarding-hint">
                Let the model gateway serve more than one of your Claude logins — for example your
                personal plan and a seat on a second organisation account — and choose one per
                project. You sign in yourself; VCO keeps only each account's name and folder, and
                renews an added account's login before it expires.
              </span>
            </div>
            <button class="pr-btn" onclick={() => goto('/preferences/accounts')}>
              Open
            </button>
          </div>
        </section>

        <!-- v0.2.106 (owner ruling 2026-11-11): how long Ollama keeps a model
             loaded after VCO last used it. Machine-wide, app_state
             `ollama.idle_unload`, applied by the hub (it owns unloading); the
             component carries the field, its help text and the override note. -->
        <section class="pr-section" aria-labelledby="pr-ollama-idle-title">
          <h2 class="pr-section-title" id="pr-ollama-idle-title">Ollama model unloading</h2>
          <OllamaIdleUnload />
        </section>
        <!-- Machine-wide usage, so it lives here rather than on Home. -->
        <section class="pr-section">
          <SubscriptionUsageCard />
        </section>

        <!-- Artifact tool (machine-global).

             In "Advanced · AI usage": it is global in the strongest sense on
             this page — it edits Claude Code's OWN user-scope settings file
             (`~/.claude/settings.json`), so it reaches every project AND every
             Claude Code surface on this machine, launcher-managed or not. The
             panel says so itself rather than relying on this placement.

             No heading here on purpose — the component renders its own, next to
             the copy that explains which two keys it writes and why both. -->
        <section class="pr-section" use:lazySection={{ loaders, keys: ['artifactTool'] }}>
          {#if shownPanels.artifactTool}<ArtifactToolPanel />{/if}
        </section>
      </PrefsGroup>
      <PrefsGroup
        id="pr-g-computer" title="Advanced · This computer" advanced help="computer"
      >

        <!-- Hardware re-detection (Bug B, v0.2.5).
             Two-stage UX: Re-detect → optional Apply reconfig. The persisted
             snapshot is seeded at first launcher boot so the "currently
             detected" panel renders even before the user clicks Re-detect. -->
        <section class="pr-section" use:lazySection={{ loaders, keys: ['hardwareSnapshot'] }}>
          <h2 class="pr-section-title">Hardware</h2>
          <div class="pr-hw-card">
            <div class="pr-hw-header">
              <div class="pr-onboarding-text">
                <strong>Detected hardware</strong>
                <span class="pr-onboarding-hint">
                  Updated at install time and whenever you click Re-detect. If you upgrade
                  your GPU or RAM, re-detect so the orchestrator's containers and models can
                  be reconfigured to use the new resources.
                </span>
              </div>
              <button
                class="pr-btn"
                onclick={() => void redetectHardware()}
                disabled={hwDetecting || hwApplying}
              >
                {hwDetecting ? 'Detecting…' : 'Re-detect hardware'}
              </button>
            </div>

            {#if hwDiff}
              <div class="pr-hw-grid">
                <div class="pr-hw-row"><span class="pr-hw-label">GPU (NVIDIA)</span>
                  <span class="pr-hw-value">{formatHwField('has_nvidia_gpu', hwDiff.after)}</span></div>
                <!-- v0.2.34 (Agent B): surface AMD presence next to NVIDIA so
                     the snapshot summary covers all three vendors symmetrically. -->
                <div class="pr-hw-row"><span class="pr-hw-label">GPU (AMD)</span>
                  <span class="pr-hw-value">{formatHwField('has_amd_gpu', hwDiff.after)}</span></div>
                <div class="pr-hw-row"><span class="pr-hw-label">GPU name</span>
                  <span class="pr-hw-value">{formatHwField('gpu_name', hwDiff.after)}</span></div>
                <!-- v0.2.68 (Defect Y): the SELECTED discrete GPU (most-capable
                     usable card, after dropping Intel + iGPUs) + the full
                     enumeration so an iGPU+discrete user sees "found 2, using
                     the discrete one" rather than thinking detection is wrong. -->
                <div class="pr-hw-row"><span class="pr-hw-label">Selected GPU</span>
                  <span class="pr-hw-value">{formatHwField('chosen_gpu_name', hwDiff.after)}</span></div>
                {#if (hwDiff.after.gpus ?? []).length > 1 || (hwDiff.after.gpus ?? []).some(g => g.vendor === 'intel' || g.is_integrated)}
                  <div class="pr-hw-row"><span class="pr-hw-label">GPUs found</span>
                    <span class="pr-hw-value">{formatHwField('gpus', hwDiff.after)}</span></div>
                {/if}
                <div class="pr-hw-row"><span class="pr-hw-label">Apple Silicon</span>
                  <span class="pr-hw-value">{formatHwField('has_apple_silicon', hwDiff.after)}</span></div>
                <div class="pr-hw-row"><span class="pr-hw-label">RAM</span>
                  <span class="pr-hw-value">{formatHwField('ram_gb', hwDiff.after)}</span></div>
                <!-- v0.2.34 (Agent B): VRAM was already part of the persisted
                     snapshot since v0.2.9 (Bug K, threshold logic) but the UI
                     didn't surface it. Adding it next to the decided mode
                     makes the "why CUDA vs CPU" decision auditable from the
                     Preferences card — critical for diagnosing the
                     observed RTX 4080 SUPER bug class. -->
                <div class="pr-hw-row"><span class="pr-hw-label">VRAM</span>
                  <span class="pr-hw-value">{formatHwField('vram_gb', hwDiff.after)}</span></div>
                <!-- v0.2.34 (Agent B): the DECIDED GPU mode is the field that
                     drives container_pull's image-variant choice. Surfacing
                     it explicitly (vs just the derived `use_gpu` boolean
                     below) lets the user verify the install will pick the
                     right variant BEFORE clicking Install. The
                     observed 2026-05-25 bug had `has_nvidia_gpu:true` but
                     `gpu_mode_decided` defaulted to Cpu because of a
                     v0.2.20-era schema gap; this row would have made the
                     mismatch visible at a glance. -->
                <div class="pr-hw-row"><span class="pr-hw-label">Decided mode</span>
                  <span class="pr-hw-value">{formatHwField('gpu_mode_decided', hwDiff.after)}</span></div>
                <div class="pr-hw-row"><span class="pr-hw-label">Compute mode</span>
                  <span class="pr-hw-value">{formatHwField('use_gpu', hwDiff.after)}</span></div>
                <div class="pr-hw-row"><span class="pr-hw-label">Resource tier</span>
                  <span class="pr-hw-value">{formatHwField('low_resource', hwDiff.after)}</span></div>
              </div>
            {:else}
              <p class="pr-hw-empty">No hardware snapshot yet — click Re-detect.</p>
            {/if}

            {#if hwDiff && hwDiff.changed_fields.length > 0 && hwDiff.before}
              <div class="pr-hw-diff">
                <h3 class="pr-hw-diff-title">Changes since last detection</h3>
                <ul class="pr-hw-diff-list">
                  {#each hwDiff.changed_fields as field}
                    <li class="pr-hw-diff-row">
                      <span class="pr-hw-diff-field">{field}</span>
                      <span class="pr-hw-diff-before">{formatHwField(field, hwDiff.before)}</span>
                      <span class="pr-hw-diff-arrow">→</span>
                      <span class="pr-hw-diff-after">{formatHwField(field, hwDiff.after)}</span>
                    </li>
                  {/each}
                </ul>
                <button
                  class="pr-btn-primary"
                  onclick={() => void applyHardwareReconfig()}
                  disabled={hwApplying || hwDetecting}
                >
                  {hwApplying ? 'Applying…' : 'Apply reconfiguration'}
                </button>
                <p class="pr-onboarding-hint">
                  Runs <code>install.py --update</code> from the known install path with
                  flags derived from the detected hardware. Containers and models will be
                  reconfigured — services may restart briefly.
                </p>
              </div>
            {/if}

            {#if hwLog.length > 0}
              <div class="pr-hw-log">
                <div class="pr-hw-log-header">
                  <strong>Reconfiguration output</strong>
                  {#if hwLastReport}
                    <span class={hwLastReport.success ? 'pr-hw-log-ok' : 'pr-hw-log-fail'}>
                      exit {hwLastReport.exit_code} ({hwLastReport.success ? 'ok' : 'failed'})
                    </span>
                  {/if}
                </div>
                <pre class="pr-hw-log-body">{hwLog.join('\n')}</pre>
                {#if hwLastReport}
                  <p class="pr-onboarding-hint">Log: <code>{hwLastReport.log_path}</code></p>
                {/if}
              </div>
            {/if}

            {#if hwError}<p class="pr-error">{hwError}</p>{/if}
          </div>
        </section>

        <!-- PR-10A storage UX (v0.2.11): deep link to the per-service
             storage picker. Adjacent to Updates because both are about
             runtime infrastructure (container data location vs. orchestrator
             self-update). -->
        <section class="pr-section" use:lazySection={{ loaders, keys: ['stateDir'] }}>
          <h2 class="pr-section-title">Storage</h2>
          <!-- v0.2.34 (Agent I): state-directory discoverability.
               Read-only display of the launcher's resolved state-root
               (`vct_root_dir()`) with a copy-to-clipboard button and a
               tooltip documenting the `VCT_STATE_DIR` override. Surfaces
               where the launcher's database, hub state, installed modules,
               and per-project config live. A "Move state directory" button
               is intentionally NOT added here — that's deferred to v0.2.35
               (would need a migration pipeline + restart, not just a
               resolver). -->
          <div class="pr-onboarding-row">
            <div class="pr-onboarding-text">
              <strong>State directory</strong>
              <span class="pr-onboarding-hint">
                Where the launcher stores its database, hub state, installed
                modules, and per-project config. Hover the path for details
                on the <code>VCT_STATE_DIR</code> override.
              </span>
              {#if stateDirError}
                <span class="pr-state-dir-error" role="alert">
                  Failed to resolve state directory: {stateDirError}
                </span>
              {:else if stateDir}
                <code
                  class="pr-state-dir-value"
                  title={'Where the launcher stores its database, hub state, installed modules, and per-project config. Defaults to ~/.vct/ on Linux/macOS, %LOCALAPPDATA%\\.vct on Windows.\n\nOverride via the VCT_STATE_DIR environment variable — useful for:\n  1. Running a dev launcher against an in-development clone without contaminating production state\n  2. Keeping launcher state on a portable USB stick next to the binary\n  3. Isolating per-test-environment state on shared machines\n\nRestart the launcher after changing the env var.'}
                >{stateDir}</code>
              {:else}
                <span class="pr-onboarding-hint"><em>Resolving…</em></span>
              {/if}
            </div>
            <button
              class="pr-btn"
              type="button"
              onclick={() => void copyStateDir()}
              disabled={!stateDir}
              aria-label="Copy state directory path to clipboard"
            >
              {stateDirCopied ? 'Copied!' : 'Copy path'}
            </button>
          </div>
          <div class="pr-onboarding-row">
            <div class="pr-onboarding-text">
              <strong>Container data location</strong>
              <span class="pr-onboarding-hint">
                Choose named volumes (recommended) or a custom bind path for
                Weaviate, Ollama, and code-embed data. Pre-existing volumes
                from earlier installs can be reused in place.
              </span>
            </div>
            <button class="pr-btn" onclick={() => goto('/preferences/storage')}>
              Open
            </button>
          </div>
          <!-- v0.2.16 (W4 / 0.11): advanced view of Weaviate code-graph
               inventory, including prefixes whose project is no longer
               registered. GUI defaults hide these; surfaced here for
               clean-up + diagnostics. -->
          <div class="pr-onboarding-row">
            <div class="pr-onboarding-text">
              <strong>Show untracked Weaviate collections</strong>
              <span class="pr-onboarding-hint">
                Full inventory of code-graph data including dead-project
                leftovers (collections whose prefix no longer matches a
                registered project). Day-to-day surfaces hide these for
                clarity — open this view to clean them up or reference them
                before re-importing the project.
              </span>
            </div>
            <button class="pr-btn" onclick={() => goto('/preferences/weaviate-untracked')}>
              Open
            </button>
          </div>
        </section>

        <!-- v0.2.23 F2 wave 2b: Volume location. Relocated from the popover.
             Container data location for Weaviate / Ollama / code-embed.
             Migration is a two-step flow: dry-run plan → user confirms →
             backend copies, verifies new bind-mounts come up healthy, then
             removes the old volumes. On any failure the migration rolls back
             without touching your data. -->
        <section class="pr-section" use:lazySection={{ loaders, keys: ['volumes'] }} aria-labelledby="pr-volumes-title">
          <h2 class="pr-section-title" id="pr-volumes-title">Volume location</h2>
          <p class="pr-hint">
            Where Weaviate's vector index, Ollama's models, and the
            code-embed cache live. Changing this safely copies all data,
            verifies new bind-mounts come up healthy, then removes the old
            volumes. On any failure the migration rolls back without
            touching your data.
          </p>
          {#if volumesLoading}
            <p class="pr-hint">Probing…</p>
          {:else if volumesError}
            <p class="pr-error">Couldn't probe: {volumesError}</p>
          {:else if volumesConfig}
            <ul class="pr-volumes-list">
              {#each volumesConfig.volumes as v}
                <li>
                  <span class="pr-volumes-role">{v.role}</span>
                  <code class="pr-volumes-mount">{v.mountpoint}</code>
                  {#if v.size_human}
                    <span class="pr-volumes-size">{v.size_human}</span>
                  {/if}
                </li>
              {/each}
            </ul>
            <p class="pr-hint">
              Mode: <strong>{volumesConfig.mode}</strong>
              {#if volumesConfig.total_size_human}
                · {volumesConfig.total_size_human} total
              {/if}
            </p>

            {#if migrationPlan}
              <div class="pr-volumes-confirm">
                <p>
                  Move <strong>{migrationPlan.total_human}</strong>
                  from {migrationPlan.from_mode} to
                  <code>{migrationPlan.to_path}</code>
                  (~{Math.ceil(migrationPlan.estimated_seconds / 60)} min on local SSD)?
                </p>
                {#each migrationPlan.warnings as w}
                  <p class="pr-hint pr-kgsum-warn">{w}</p>
                {/each}
                <div class="pr-volumes-actions">
                  <button class="pr-btn" onclick={cancelMigration} disabled={migratingVolumes}>
                    Cancel
                  </button>
                  <button
                    class="pr-btn-primary"
                    onclick={() => void confirmMigration()}
                    disabled={migratingVolumes || migrationPlan.insufficient_free_space}
                  >
                    {migratingVolumes ? 'Migrating…' : 'Confirm migration'}
                  </button>
                </div>
                {#if migratingVolumes && migrationPhaseLabel}
                  <p class="pr-hint pr-volumes-phase">
                    {migrationPhaseLabel}{#if migrationCopyProgress} ({migrationCopyProgress.index}/{migrationCopyProgress.total}){/if}
                  </p>
                {/if}
                {#if migrationError}<p class="pr-error">{migrationError}</p>{/if}
              </div>
            {:else}
              <div class="pr-volumes-input-row">
                <input
                  type="text"
                  class="pr-pat-input pr-volumes-input"
                  bind:value={migratePath}
                  placeholder="/mnt/big-disk/vct-volumes"
                />
                <button class="pr-btn" onclick={() => void startMigrationDryRun()}>Change…</button>
                <button class="pr-btn" onclick={() => void refreshVolumes()}>Refresh</button>
              </div>
              {#if migrationError}<p class="pr-error">{migrationError}</p>{/if}
            {/if}
          {/if}
        </section>

        <!-- v0.2.23 F2 wave 2b: Shared services live status. Relocated from
             the popover. Read-only display of the per-machine Weaviate /
             Ollama / code-embed instances every orchestrator install reuses.
             Per-install isolation comes from KG_COLLECTION namespacing, not
             separate containers. -->
        <section class="pr-section" use:lazySection={{ loaders, keys: ['services'] }} aria-labelledby="pr-services-title">
          <h2 class="pr-section-title" id="pr-services-title">Shared services</h2>
          <div class="pr-onboarding-row pr-services-row">
            <div class="pr-onboarding-text">
              <strong>Live status</strong>
              <span class="pr-onboarding-hint">
                Used by every orchestrator install on this machine. Per-install
                isolation comes from separate Knowledge Graph collections
                inside the shared Weaviate, not from separate containers.
              </span>
            </div>
            <button class="pr-btn" onclick={() => void refreshServices()} disabled={servicesLoading}>
              {servicesLoading ? 'Probing…' : 'Refresh'}
            </button>
          </div>
          {#if servicesError}
            <p class="pr-error">Couldn't probe: {servicesError}</p>
          {:else if services}
            <ul class="pr-services-list">
              <li class:on={services.weaviate_url}>
                <span class="pr-services-dot"></span>
                <span class="pr-services-lbl">Weaviate</span>
                <code class="pr-services-url">
                  {services.weaviate_url ?? 'http://localhost:8081 (not running)'}
                </code>
              </li>
              <li class:on={services.ollama_url}>
                <span class="pr-services-dot"></span>
                <span class="pr-services-lbl">Ollama</span>
                <code class="pr-services-url">
                  {services.ollama_url ?? 'http://localhost:11435 (not running)'}
                </code>
              </li>
              <li class:on={services.code_embed_url}>
                <span class="pr-services-dot"></span>
                <span class="pr-services-lbl">code_embed</span>
                <code class="pr-services-url">
                  {services.code_embed_url ?? 'http://localhost:11440 (not running)'}
                </code>
              </li>
            </ul>
          {:else if servicesLoading}
            <p class="pr-hint">Probing…</p>
          {/if}
        </section>

        <!-- v0.2.106: Services — the shared auto-restart switch. ONE toggle for
             BOTH automatic restarters (the launcher's services watcher and the
             hub's infra watchdog); a Stop from the Services page pauses both
             until Start, independent of this switch. -->
        <section class="pr-section" use:lazySection={{ loaders, keys: ['servicesWatcher'] }} aria-labelledby="pr-services-watcher-title">
          <h2 class="pr-section-title" id="pr-services-watcher-title">Services</h2>
          <div class="pr-onboarding-row">
            <div class="pr-onboarding-text">
              <strong>Restart stopped services automatically</strong>
              <span class="pr-onboarding-hint">
                {servicesWatcherHint(servicesWatcher)}
              </span>
              {#if servicesWatcherError}
                <span class="pr-onboarding-hint pr-startup-error">{servicesWatcherError}</span>
              {/if}
            </div>
            <input
              type="checkbox"
              data-testid="services-watcher-enabled"
              checked={servicesWatcher}
              disabled={servicesWatcherBusy}
              onchange={toggleServicesWatcher}
            />
          </div>
          <!-- v0.2.107 (A-003): the machine's owed-work queue (read-only). -->
          <OwedWorkQueue />
        </section>

        <!-- v0.2.100: module-update automatic check (opt-out). -->
        <section class="pr-section" use:lazySection={{ loaders, keys: ['moduleUpdateAutoCheck'] }} aria-labelledby="pr-module-updates-title">
          <h2 class="pr-section-title" id="pr-module-updates-title">Module updates</h2>
          <div class="pr-onboarding-row">
            <div class="pr-onboarding-text">
              <strong>Check for module updates automatically</strong>
              <span class="pr-onboarding-hint">
                {moduleUpdateAutoCheckHint(moduleUpdateAutoCheck)}
              </span>
              {#if moduleUpdateAutoCheckError}
                <span class="pr-onboarding-hint pr-startup-error">{moduleUpdateAutoCheckError}</span>
              {/if}
            </div>
            <input
              type="checkbox"
              data-testid="module-update-auto-check"
              checked={moduleUpdateAutoCheck}
              disabled={moduleUpdateAutoCheckBusy}
              onchange={toggleModuleUpdateAutoCheck}
            />
          </div>
        </section>

        <!--
          v0.2.52 V52-AD — host-wide module defaults entry point.
          Sibling to the per-project Modules panel in each project's
          Settings tab. Affects every project without an explicit
          per-project override.
        -->
        <section class="pr-section">
          <h2 class="pr-section-title">Module defaults (host-wide)</h2>
          <div class="pr-onboarding-row">
            <div class="pr-onboarding-text">
              <strong>Toggle which modules are on by default, and edit module settings</strong>
              <span class="pr-onboarding-hint">
                Controls the host-wide default enable state for global-scope modules
                (e.g. RL Reranker). Per-project overrides — set from each project's
                Modules panel — always take precedence. New installs ship with the
                RL Reranker disabled until enough training data accumulates. The same
                page edits the settings that bundled and installed modules declare,
                both machine-wide ones such as the hub's port and per-project ones such
                as the CONTEXT_STATE.md size warning. It also shows the current value of
                settings that are edited somewhere else.
              </span>
            </div>
            <button class="pr-btn" onclick={() => goto('/preferences/modules')}>
              Open
            </button>
          </div>
        </section>

        <!-- v0.2.101 (owner ruling 2026-10-05, Q4): the all-projects env
             re-render, confirm-gated. The per-project repair stays on each
             project's Settings tab; this is the machine-wide backfill for
             "every project's .claude/env is stale" situations. -->
        <section class="pr-section" aria-labelledby="pr-allenv-title">
          <h2 class="pr-section-title" id="pr-allenv-title">Project environment</h2>
          <div class="pr-onboarding-row">
            <div class="pr-onboarding-text">
              <strong>Re-render env for all projects</strong>
              <span class="pr-onboarding-hint">
                Rewrites every project's .claude/env and the env block of
                .claude/settings.json from the launcher's current settings. Asks
                for confirmation first; can take a while (one subprocess per
                project).
              </span>
            </div>
            <button
              class="pr-btn"
              data-testid="re-render-all-projects-env"
              onclick={() => void reRenderAllProjectsEnv()}
              disabled={allProjectsEnvBusy}
            >
              {allProjectsEnvBusy ? 'Re-rendering…' : 'Re-render env for all projects'}
            </button>
          </div>
        </section>

        <!-- v0.2.91 WP-L (decision #21): machine-global diagnostic log level.
             `logging_level` was DELETED from this page earlier in v0.2.91 for
             having no consumer. This is not that key: it writes app_state
             `logging.level`, which `vct_launcher_core::logging::resolve_log_level`
             reads and `crate::logging::apply_stored_level` applies to the running
             launcher, and which projects to `.claude/env` as VCO_LOG_LEVEL.
             `tests/test_v0291_pref_keys_have_consumers.py` asserts that chain. -->
        <section class="pr-section" use:lazySection={{ loaders, keys: ['logLevel'] }} aria-labelledby="pr-loglevel-title">
          <h2 class="pr-section-title" id="pr-loglevel-title">Diagnostic log level</h2>
          <div class="pr-onboarding-row">
            <div class="pr-onboarding-text">
              <strong>Level</strong>
              <span class="pr-onboarding-hint">
                How much diagnostic output the launcher, the hub and the bundled
                hooks write. Telemetry and audit records are <strong>not</strong>
                affected — they are data, not diagnostics, and are never
                level-gated.
                <br /><br />
                Takes effect in this launcher immediately; the background hub
                picks it up the next time it starts. Projected to each project as
                <code>VCO_LOG_LEVEL</code> in <code>.claude/env</code>, where your
                own <code>VCO_LOG_LEVEL</code> export still wins. MCP servers are
                not covered — they follow your environment, or the default.
              </span>
            </div>
            <div class="pr-dd">
              <Dropdown
                options={LOG_LEVEL_OPTIONS}
                value={logLevel}
                disabled={logLevelLoading || logLevelSaving}
                ariaLabel="Diagnostic log level"
                onChange={(v: string) => void saveLogLevel(v)}
              />
            </div>
          </div>
          {#if logLevelEnvOverride}
            <p class="pr-hint">
              <code>VCO_LOG_LEVEL</code> is set in this launcher's environment, so
              it is running at <strong>{logLevelEffective}</strong> regardless of
              the choice above. The choice is still saved and applies once the
              variable is unset.
            </p>
          {/if}
          {#if logLevelSaving}
            <p class="pr-hint">Saving…</p>
          {:else if logLevelSaved}
            <p class="pr-hint pr-kgsum-saved">Saved!</p>
          {/if}
          {#if logLevelError}
            <p class="pr-error">Couldn't save: {logLevelError}</p>
          {/if}
        </section>

        <!-- Onboarding + Updates: app-level, available regardless of project state. -->
        <section class="pr-section">
          <h2 class="pr-section-title">Onboarding</h2>
          <div class="pr-onboarding-row">
            <div class="pr-onboarding-text">
              <strong>Re-run onboarding wizard</strong>
              <span class="pr-onboarding-hint">
                Walks through project setup, KG bindings, and module recommendations again.
                Existing projects and settings won't be affected.
              </span>
            </div>
            <button class="pr-btn" onclick={() => (showOnboardingConfirm = true)}>
              Re-run wizard
            </button>
          </div>
        </section>

        <!-- v0.2.23 F2 wave 2b: About. Bottom of page (universal pattern). -->
        <section class="pr-section" use:lazySection={{ loaders, keys: ['appVersion'] }} aria-labelledby="pr-about-title">
          <h2 class="pr-section-title" id="pr-about-title">About</h2>
          <div class="pr-about-card">
            <div class="pr-about-logo">
              <div class="pr-about-logo-icon"><span>V</span></div>
              <div>
                <p class="pr-about-name">VCT Launcher</p>
                <p class="pr-about-version">{appVersion ? `v${appVersion}` : ''}</p>
              </div>
            </div>
            <div class="pr-about-rows">
              <div class="pr-about-row">
                <span class="pr-about-label">Framework</span>
                <span class="pr-about-value">Tauri 2 + SvelteKit</span>
              </div>
              <div class="pr-about-row">
                <span class="pr-about-label">Website</span>
                <span class="pr-about-value pr-about-link">vibecodedtools.com</span>
              </div>
              <div class="pr-about-row">
                <span class="pr-about-label">License</span>
                <span class="pr-about-value">AGPL-3.0</span>
              </div>
            </div>
          </div>
        </section>
      </PrefsGroup>
    {/if}
  </main>
</div>

{#if showOnboardingConfirm}
  <!-- Confirmation modal rendered as a simple overlay so we avoid pulling in
       DialogRoot (which is a layout-level component). This keeps /preferences
       self-contained. -->
  <div class="pr-overlay" role="presentation" onclick={() => (showOnboardingConfirm = false)}>
    <div class="pr-modal" role="dialog" aria-modal="true" tabindex="-1" aria-labelledby="pr-modal-title"
         onclick={(e) => e.stopPropagation()} onkeydown={(e) => e.stopPropagation()}>
      <h3 id="pr-modal-title" class="pr-modal-title">Re-run onboarding wizard?</h3>
      <p class="pr-modal-body">
        This will show the setup wizard again from step 1.
        Your existing projects, secrets, and settings won't be changed.
      </p>
      <div class="pr-modal-actions">
        <button class="pr-btn" onclick={() => (showOnboardingConfirm = false)}>Cancel</button>
        <button class="pr-btn-primary" onclick={confirmRerunOnboarding}>Show wizard</button>
      </div>
    </div>
  </div>
{/if}

{#if showPatClearConfirm}
  <div class="pr-overlay" role="presentation" onclick={() => (showPatClearConfirm = false)}>
    <div class="pr-modal" role="dialog" aria-modal="true" tabindex="-1" aria-labelledby="pr-pat-clear-title"
         onclick={(e) => e.stopPropagation()} onkeydown={(e) => e.stopPropagation()}>
      <h3 id="pr-pat-clear-title" class="pr-modal-title">Clear GitHub token?</h3>
      <p class="pr-modal-body">
        Removes the token from your OS keychain and strips <code>GITHUB_TOKEN</code>
        from every registered project's env files on the next refresh. The
        <code>~/.vct-secrets/shared/github_pat</code> file (if any) is left untouched —
        delete it manually if you want it gone too.
      </p>
      <div class="pr-modal-actions">
        <button class="pr-btn" onclick={() => (showPatClearConfirm = false)}>Cancel</button>
        <button class="pr-btn-primary" onclick={clearPat}>Clear token</button>
      </div>
    </div>
  </div>
{/if}

<!-- v0.2.18 Commit 7: Clear-OpenAI-key confirmation modal. -->
{#if openaiShowClearConfirm}
  <div class="pr-overlay" role="presentation" onclick={() => (openaiShowClearConfirm = false)}>
    <div class="pr-modal" role="dialog" aria-modal="true" tabindex="-1"
         aria-labelledby="pr-openai-clear-title"
         onclick={(e) => e.stopPropagation()} onkeydown={(e) => e.stopPropagation()}>
      <h3 id="pr-openai-clear-title" class="pr-modal-title">Clear OpenAI key?</h3>
      <p class="pr-modal-body">
        Removes the API key from your OS keychain and clears the recovery
        state-machine breadcrumbs (<code>openai_was_valid</code>,
        <code>openai_fallback_pending</code>). Your default embedding
        preferences are left alone — change them in Advanced · Memory and
        search → Default embedding models if you want to revert to local
        models.
      </p>
      <div class="pr-modal-actions">
        <button class="pr-btn" onclick={() => (openaiShowClearConfirm = false)}>Cancel</button>
        <button class="pr-btn-primary" onclick={() => void clearOpenAi()}>Clear key</button>
      </div>
    </div>
  </div>
{/if}

<!--
  v0.2.18 Commit 7: styled "Set OpenAI as default?" confirmation modal.

  Replaces the native window.confirm() previously staged by Commit 8 at
  the wave-handoff seam. Opens after `applyOpenAiKey` gets a `valid`
  result; the modal's Yes button is the ONLY path that calls
  `set_default_embedding_models` with openai-* ids from this surface.

  ESC and click-outside both close with `false` (decline). Tab cycles
  between the two action buttons via the `focusTrap` action.
-->
{#if openaiConfirm.open}
  <div
    class="pr-overlay"
    role="presentation"
    onclick={() => closeOpenaiConfirm(false)}
    onkeydown={handleOpenaiConfirmKey}
  >
    <div
      class="pr-modal"
      role="dialog"
      aria-modal="true"
      tabindex="-1"
      aria-labelledby="pr-openai-confirm-title"
      aria-describedby="pr-openai-confirm-body"
      onclick={(e) => e.stopPropagation()}
      onkeydown={(e) => e.stopPropagation()}
      use:focusTrap
    >
      <h3 id="pr-openai-confirm-title" class="pr-modal-title">
        Set OpenAI as default?
      </h3>
      <p id="pr-openai-confirm-body" class="pr-modal-body">
        Key valid. Would you like to set OpenAI as default for new projects?<br /><br />
        This will set:<br />
        &nbsp;&nbsp;• Default text embedding → <code>{openaiConfirm.textModelId}</code><br />
        &nbsp;&nbsp;• Default code embedding → <code>{openaiConfirm.codeModelId}</code><br /><br />
        You can change these any time from this page.
      </p>
      <div class="pr-modal-actions">
        <button class="pr-btn" onclick={() => closeOpenaiConfirm(false)}>
          No, keep current
        </button>
        <button
          class="pr-btn-primary"
          onclick={() => closeOpenaiConfirm(true)}
          use:focusOnMount
        >
          Yes, set as default
        </button>
      </div>
    </div>
  </div>
{/if}

<Toast />

<style>
  .pr-page { min-height: 100vh; background: var(--color-bg, #0e0e16); color: var(--color-light, #e8e8ee); }
  .pr-header { display: flex; align-items: center; gap: 12px; padding: 10px 24px; border-bottom: 1px solid rgba(255,255,255,0.06); }
  .pr-header h1 { font-size: 16px; margin: 0; }
  .pr-back { background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.1); color: inherit; padding: 4px 10px; border-radius: 4px; cursor: pointer; font-size: 12px; }
  .pr-empty { padding: 40px; text-align: center; color: #888; }
  .pr-main { max-width: 720px; margin: 0 auto; padding: 16px; }
  .pr-hint { font-size: 11px; color: #888; margin: 0 0 14px; line-height: 1.5; }
  .pr-hint code { background: rgba(255,255,255,0.06); padding: 1px 4px; border-radius: 3px; }
  .pr-list { list-style: none; padding: 0; margin: 0; background: rgba(255,255,255,0.03); border-radius: 6px; }
  .pr-row {
    display: flex; align-items: center; justify-content: space-between;
    padding: 10px 14px; border-bottom: 1px solid rgba(255,255,255,0.04);
    font-size: 12px;
  }
  .pr-row:last-child { border-bottom: none; }
  .pr-row strong { color: #ccc; font-weight: 500; }
  /* Bug 12 systemic: native <select> replaced with <Dropdown>. */
  .pr-dd { width: 260px; }
  /* v0.2.18 Commit 8: default-embedding-models section. */
  .pr-emb-warn {
    margin: 0 0 10px; padding: 8px 12px;
    background: rgba(255,200,80,0.08); border: 1px solid rgba(255,200,80,0.2);
    border-radius: 4px; color: rgb(255,200,120); font-size: 11px;
  }
  .pr-link-btn {
    background: none; border: none; color: rgb(0,191,166); cursor: pointer;
    padding: 0; margin-left: 8px; text-decoration: underline; font-size: 11px;
  }

  /* v0.2.23 F2/F3/F4: KG Summaries + Code Graph Embeddings sections.
     Boxy block layout that mirrors the rest of the page (.pr-onboarding-row
     style: subtle border + tinted background) so the new sections don't
     feel like a foreign body. */
  .pr-codeembed-project {
    margin: 4px 0 8px;
  }
  .pr-codeembed-project code {
    word-break: break-all;
  }
  .pr-kgsum-block {
    padding: 10px 14px; background: rgba(255,255,255,0.03);
    border: 1px solid rgba(255,255,255,0.06); border-radius: 6px;
    margin-top: 8px;
  }
  .pr-kgsum-block-label {
    font-size: 11px; font-weight: 600; color: #aaa;
    margin: 0 0 6px;
  }
  .pr-kgsum-radio,
  .pr-kgsum-checkbox {
    display: flex; align-items: center; gap: 8px;
    padding: 3px 0; font-size: 12px; color: #ccc;
    cursor: pointer;
  }
  .pr-kgsum-radio input,
  .pr-kgsum-checkbox input {
    accent-color: rgb(0,191,166);
    cursor: pointer;
  }
  .pr-kgsum-radio input:disabled,
  .pr-kgsum-checkbox input:disabled { cursor: not-allowed; }
  .pr-kgsum-radio input:disabled + span,
  .pr-kgsum-checkbox input:disabled + span { opacity: 0.55; }
  .pr-kgsum-label {
    display: block; font-size: 11px; color: #aaa;
    margin-bottom: 6px;
  }
  .pr-kgsum-select {
    width: 100%; max-width: 360px;
    background: rgba(0,0,0,0.3); border: 1px solid rgba(255,255,255,0.1);
    color: #e8e8ee; padding: 5px 10px; border-radius: 4px; font-size: 12px;
  }
  .pr-kgsum-warn { color: rgb(255,184,74); margin-top: 4px; }
  .pr-kgsum-saved { color: rgb(0,191,166); font-weight: 500; }

  .pr-section { margin-top: 20px; }
  /* Plain one-line explanation under a basic section's heading. */
  .pr-plain { font-size: 12.5px; color: var(--color-mid, #94a3b8); margin: 0 0 8px; line-height: 1.5; }
  .pr-plain code { background: rgba(255,255,255,0.06); padding: 1px 4px; border-radius: 3px; }
  /* Shown instead of the Advanced groups while the switch is off. */
  .pr-hidden-hint { text-align: center; color: var(--color-mid, #94a3b8); font-size: 13px; margin: 24px 0 8px; }
  .pr-section-title { font-size: 11px; font-weight: 600; color: #888; text-transform: uppercase; letter-spacing: 0.07em; margin: 0 0 8px; }
  .pr-onboarding-row {
    display: flex; align-items: center; justify-content: space-between; gap: 16px;
    padding: 10px 14px; background: rgba(255,255,255,0.03); border-radius: 6px;
    border: 1px solid rgba(255,255,255,0.06);
  }
  .pr-onboarding-text { display: flex; flex-direction: column; gap: 3px; }
  .pr-onboarding-text strong { font-size: 12px; color: #ccc; font-weight: 500; }
  .pr-onboarding-hint { font-size: 11px; color: #888; max-width: 480px; line-height: 1.5; }
  .pr-btn {
    background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.1);
    color: inherit; padding: 5px 14px; border-radius: 4px; cursor: pointer;
    font-size: 12px; font-weight: 500; white-space: nowrap; flex-shrink: 0;
  }
  .pr-btn:hover { background: rgba(255,255,255,0.09); }
  .pr-btn-primary {
    background: rgb(0,191,166); border: 1px solid rgb(0,191,166);
    color: #000; padding: 5px 14px; border-radius: 4px; cursor: pointer;
    font-size: 12px; font-weight: 600; white-space: nowrap;
  }
  .pr-btn-primary:hover { background: rgb(0,210,183); }

  /* State directory (v0.2.34, Agent I) — monospace inline path display
     with a subtle background so it visually anchors as a code value
     even when wrapped. The cursor:help hint reminds users that the
     `title` tooltip carries the VCT_STATE_DIR override docs. */
  .pr-state-dir-value {
    margin-top: 4px;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 11px;
    color: #cfcfcf;
    background: rgba(255,255,255,0.06);
    padding: 3px 8px;
    border-radius: 3px;
    word-break: break-all;
    max-width: 480px;
    cursor: help;
  }
  .pr-state-dir-error {
    margin-top: 4px;
    font-size: 11px;
    color: rgb(255,140,140);
    max-width: 480px;
    line-height: 1.5;
  }

  /* GitHub PAT section */
  .pr-pat-row {
    display: flex; align-items: center; justify-content: space-between; gap: 16px;
    padding: 10px 14px; background: rgba(255,255,255,0.03); border-radius: 6px;
    border: 1px solid rgba(255,255,255,0.06);
  }
  .pr-pat-preview {
    margin-left: 8px; font-family: ui-monospace, monospace; font-size: 11px;
    color: #888; background: rgba(255,255,255,0.06); padding: 1px 6px; border-radius: 3px;
  }
  .pr-pat-actions { display: flex; gap: 6px; flex-shrink: 0; }
  .pr-btn-danger {
    background: rgba(229,77,77,0.12);
    border: 1px solid rgba(229,77,77,0.3);
    color: rgb(255,140,140);
  }
  .pr-btn-danger:hover { background: rgba(229,77,77,0.2); }
  /* Local data collection (Stream 1, v0.2.20) */
  .pr-rl-row {
    display: flex; flex-direction: column; gap: 4px;
    padding: 8px 0; border-bottom: 1px solid rgba(255,255,255,0.04);
  }
  .pr-rl-row:last-child { border-bottom: none; flex-direction: row; align-items: center; gap: 12px; }
  .pr-rl-toggle {
    display: grid; grid-template-columns: 20px max-content 1fr;
    gap: 6px 10px; align-items: baseline; cursor: pointer;
  }
  .pr-rl-toggle input { grid-row: 1; }
  .pr-rl-toggle strong { grid-row: 1; color: #ddd; font-size: 12px; }
  .pr-rl-toggle small {
    grid-column: 2 / 4; grid-row: 2;
    font-size: 11px; color: #888; line-height: 1.4;
  }
  .pr-rl-toggle code {
    background: rgba(255,255,255,0.06); padding: 1px 4px; border-radius: 3px;
    font-size: 10.5px;
  }
  .pr-rl-hint {
    font-size: 11px; color: #888; line-height: 1.4;
  }
  .pr-rl-hint code {
    background: rgba(255,255,255,0.06); padding: 1px 4px; border-radius: 3px;
    font-size: 10.5px;
  }
  .pr-pat-edit {
    margin-top: 8px; padding: 12px 14px; background: rgba(255,255,255,0.03);
    border: 1px solid rgba(255,255,255,0.06); border-radius: 6px;
    display: flex; flex-direction: column; gap: 8px;
  }
  .pr-pat-input {
    background: rgba(0,0,0,0.3); border: 1px solid rgba(255,255,255,0.1);
    color: #e8e8ee; padding: 6px 10px; border-radius: 4px; font-size: 12px;
    font-family: ui-monospace, monospace;
  }
  .pr-pat-edit-actions { display: flex; gap: 6px; justify-content: flex-end; }
  .pr-pat-hint { font-size: 11px; color: #888; line-height: 1.5; margin: 0; }
  .pr-pat-hint code {
    background: rgba(255,255,255,0.06); padding: 1px 4px; border-radius: 3px;
    font-size: 10.5px;
  }
  .pr-error {
    margin-top: 8px; padding: 8px 12px;
    background: rgba(229,77,77,0.1); border: 1px solid rgba(229,77,77,0.25);
    border-radius: 4px; color: rgb(255,140,140); font-size: 11px;
  }

  /* Confirmation modal */
  .pr-overlay {
    position: fixed; inset: 0; background: rgba(0,0,0,0.55);
    display: flex; align-items: center; justify-content: center; z-index: 9000;
  }
  .pr-modal {
    background: #1a1a26; border: 1px solid rgba(255,255,255,0.1); border-radius: 8px;
    padding: 20px 24px; max-width: 400px; width: 100%;
  }
  .pr-modal-title { font-size: 14px; font-weight: 600; color: #e8e8ee; margin: 0 0 10px; }
  .pr-modal-body { font-size: 12px; color: #888; line-height: 1.6; margin: 0 0 16px; }
  .pr-modal-body code {
    background: rgba(255,255,255,0.06); padding: 1px 5px; border-radius: 3px;
    font-size: 11px; color: #ccc;
  }
  .pr-modal-actions { display: flex; gap: 8px; justify-content: flex-end; }

  /* OpenAI API key section (v0.2.18 Commit 7) */
  .pr-openai-label {
    display: block; font-size: 11px; color: #888; margin-bottom: 4px;
  }
  .pr-openai-input-row {
    display: flex; gap: 6px; align-items: center;
  }
  .pr-openai-input { flex: 1; min-width: 0; }
  .pr-openai-show-btn { flex-shrink: 0; }
  .pr-openai-status {
    display: flex; align-items: flex-start; gap: 8px;
    margin: 8px 0 0; padding: 6px 10px; border-radius: 4px;
    font-size: 11.5px; line-height: 1.5;
  }
  .pr-openai-status code {
    background: rgba(255,255,255,0.06); padding: 1px 4px; border-radius: 3px;
    font-size: 11px; color: #ccc;
  }
  .pr-openai-status-icon {
    font-family: ui-monospace, monospace; font-weight: 700;
    flex-shrink: 0; min-width: 14px; text-align: center;
  }
  /* tier: grey = idle / unvalidated / working */
  .pr-openai-status-idle,
  .pr-openai-status-unvalidated {
    background: rgba(255,255,255,0.04);
    border: 1px solid rgba(255,255,255,0.06);
    color: #888;
  }
  .pr-openai-status-working {
    background: rgba(120,180,255,0.08);
    border: 1px solid rgba(120,180,255,0.2);
    color: rgb(160,200,255);
  }
  /* tier: green = valid */
  .pr-openai-status-valid {
    background: rgba(0,191,166,0.1);
    border: 1px solid rgba(0,191,166,0.3);
    color: rgb(120,220,180);
  }
  /* tier: yellow = previously valid, currently failing */
  .pr-openai-status-previously_valid_failing {
    background: rgba(255,200,80,0.1);
    border: 1px solid rgba(255,200,80,0.3);
    color: rgb(255,210,140);
  }
  /* tier: red = invalid / error */
  .pr-openai-status-invalid,
  .pr-openai-status-error {
    background: rgba(229,77,77,0.1);
    border: 1px solid rgba(229,77,77,0.25);
    color: rgb(255,140,140);
  }

  /* Hardware re-detection (Bug B, v0.2.5) */
  .pr-hw-card {
    padding: 12px 14px; background: rgba(255,255,255,0.03);
    border: 1px solid rgba(255,255,255,0.06); border-radius: 6px;
    display: flex; flex-direction: column; gap: 12px;
  }
  .pr-hw-header { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; }
  .pr-hw-empty { font-size: 11px; color: #888; margin: 0; }
  .pr-hw-grid {
    display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 6px 16px; font-size: 11.5px;
  }
  .pr-hw-row { display: flex; justify-content: space-between; padding: 4px 0; border-bottom: 1px solid rgba(255,255,255,0.04); }
  .pr-hw-label { color: #888; }
  .pr-hw-value { color: #ccc; font-family: ui-monospace, monospace; }
  .pr-hw-diff {
    padding: 10px 12px; background: rgba(255,200,80,0.06);
    border: 1px solid rgba(255,200,80,0.2); border-radius: 6px;
    display: flex; flex-direction: column; gap: 8px;
  }
  .pr-hw-diff-title { font-size: 12px; font-weight: 600; color: rgb(255,200,120); margin: 0; }
  .pr-hw-diff-list { list-style: none; padding: 0; margin: 0; font-size: 11.5px; }
  .pr-hw-diff-row {
    display: grid; grid-template-columns: 1fr auto auto auto;
    gap: 8px; align-items: center; padding: 3px 0;
  }
  .pr-hw-diff-field { color: #ccc; font-family: ui-monospace, monospace; }
  .pr-hw-diff-before { color: #888; font-family: ui-monospace, monospace; text-decoration: line-through; }
  .pr-hw-diff-arrow { color: #666; }
  .pr-hw-diff-after { color: rgb(0,191,166); font-family: ui-monospace, monospace; font-weight: 500; }
  .pr-hw-log {
    padding: 10px 12px; background: rgba(0,0,0,0.4);
    border: 1px solid rgba(255,255,255,0.06); border-radius: 6px;
    display: flex; flex-direction: column; gap: 6px;
  }
  .pr-hw-log-header { display: flex; align-items: center; justify-content: space-between; }
  .pr-hw-log-header strong { font-size: 11.5px; color: #ccc; font-weight: 500; }
  .pr-hw-log-ok { font-size: 11px; color: rgb(120,220,180); }
  .pr-hw-log-fail { font-size: 11px; color: rgb(255,140,140); }
  .pr-hw-log-body {
    margin: 0; padding: 8px 10px; background: rgba(0,0,0,0.4);
    border-radius: 4px; font-family: ui-monospace, monospace; font-size: 10.5px;
    color: #ccc; max-height: 240px; overflow: auto; white-space: pre-wrap; word-break: break-word;
  }

  /* v0.2.23 F2 wave 2b: Profile / Downloads / Shared services / Embedding
     profile / Volume location / About — sections relocated from the now-
     deleted user-icon Settings popover. Styling mirrors the rest of the
     page (subtle border + tinted background) so the new sections sit
     naturally next to the existing ones. */
  .pr-profile-block {
    padding: 12px 14px; background: rgba(255,255,255,0.03);
    border: 1px solid rgba(255,255,255,0.06); border-radius: 6px;
    display: flex; flex-direction: column; gap: 12px;
  }
  .pr-profile-field { display: flex; flex-direction: column; gap: 4px; }
  .pr-profile-label { font-size: 11px; color: #888; }
  .pr-profile-actions { display: flex; align-items: center; gap: 12px; margin-top: 4px; }
  .pr-profile-saved { font-size: 11.5px; color: rgb(0,191,166); font-weight: 500; }
  .pr-profile-error { font-size: 11.5px; color: var(--color-pink); font-weight: 500; }
  .pr-startup-unsupported { color: var(--color-muted); font-style: italic; }
  .pr-startup-error { color: var(--color-pink); }

  /* Shared services list — port of .services-list from SettingsPanel. */
  .pr-services-row { align-items: flex-start; }
  .pr-services-list {
    list-style: none; padding: 10px 14px; margin: 8px 0 0;
    background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.06);
    border-radius: 6px; font-size: 12px;
  }
  .pr-services-list li {
    display: flex; gap: 8px; align-items: center;
    padding: 4px 0; color: #888;
  }
  .pr-services-list li.on { color: #ccc; }
  .pr-services-dot {
    width: 8px; height: 8px; border-radius: 50%;
    background: #555; display: inline-block; flex-shrink: 0;
  }
  .pr-services-list li.on .pr-services-dot { background: rgb(0,191,166); }
  .pr-services-lbl { min-width: 80px; font-size: 11.5px; }
  .pr-services-url {
    font-family: ui-monospace, monospace; font-size: 11px;
    color: #c4b3ff; background: rgba(255,255,255,0.04);
    padding: 1px 6px; border-radius: 3px; word-break: break-all;
  }

  /* Embedding profile select — sized to fit the row's right column. */
  .pr-active-emb-select { max-width: 320px; }

  /* Volume location — port of .volumes-list / .migrate-* from SettingsPanel. */
  .pr-volumes-list {
    list-style: none; padding: 10px 14px; margin: 8px 0;
    background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.06);
    border-radius: 6px;
  }
  .pr-volumes-list li {
    padding: 3px 0; color: #ccc; display: flex; gap: 8px;
    align-items: baseline; flex-wrap: wrap; font-size: 12px;
  }
  .pr-volumes-role {
    display: inline-block; min-width: 80px; color: #c4b3ff;
    font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em;
  }
  .pr-volumes-mount {
    font-family: ui-monospace, monospace; font-size: 11px;
    background: rgba(255,255,255,0.04); padding: 1px 6px; border-radius: 3px;
  }
  .pr-volumes-size { color: #888; font-size: 11px; }
  .pr-volumes-input-row {
    display: flex; gap: 6px; align-items: center; margin-top: 6px;
  }
  .pr-volumes-input { flex: 1; min-width: 0; }
  .pr-volumes-confirm {
    margin-top: 8px; padding: 10px 12px;
    border: 1px solid rgba(255,184,74,0.3); border-radius: 6px;
    background: rgba(255,184,74,0.04);
  }
  .pr-volumes-confirm p { margin: 4px 0; font-size: 12px; color: #ddd; }
  .pr-volumes-confirm code {
    font-family: ui-monospace, monospace; background: rgba(255,255,255,0.06);
    padding: 1px 5px; border-radius: 3px; font-size: 11px;
  }
  .pr-volumes-actions { display: flex; gap: 8px; margin-top: 8px; }
  .pr-volumes-phase { color: rgb(160,200,255); }

  /* About — port of .about-* from SettingsPanel. */
  .pr-about-card {
    padding: 14px 16px; background: rgba(255,255,255,0.03);
    border: 1px solid rgba(255,255,255,0.06); border-radius: 6px;
    display: flex; flex-direction: column; gap: 16px;
  }
  .pr-about-logo { display: flex; align-items: center; gap: 12px; }
  .pr-about-logo-icon {
    width: 40px; height: 40px; border-radius: 12px;
    display: flex; align-items: center; justify-content: center;
    background: linear-gradient(135deg, rgb(0,191,166), rgb(123,95,255));
    box-shadow: 0 3px 12px rgba(0,191,166,0.2);
  }
  .pr-about-logo-icon span { color: #0e0e16; font-weight: 900; font-size: 18px; }
  .pr-about-name { font-size: 14px; font-weight: 700; color: #e8e8ee; margin: 0; }
  .pr-about-version {
    font-size: 11px; color: #888; margin: 0;
    font-family: ui-monospace, monospace;
  }
  .pr-about-rows { display: flex; flex-direction: column; gap: 6px; }
  .pr-about-row {
    display: flex; justify-content: space-between;
    padding: 6px 0; border-bottom: 1px solid rgba(255,255,255,0.04);
    font-size: 12px;
  }
  .pr-about-label { color: #888; }
  .pr-about-value { color: #ccc; font-weight: 500; }
  .pr-about-link { color: rgb(0,191,166); }
</style>
