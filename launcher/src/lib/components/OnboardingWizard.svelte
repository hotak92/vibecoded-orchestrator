<script lang="ts">
  import { onMount } from 'svelte';
  import { invoke } from '$lib/tauri';
  import { toast } from '$lib/stores/toast';
  import { parseTaggedErrorPayload } from '$lib/tauri-error-payload';
  import { projects } from '$lib/stores/projects';
  import { DEFAULT_UNREGISTER_OPTIONS } from '$lib/unregister-escape';
  import { pickDirectory, suggestProjectFolder } from '$lib/dialog';
  import { isTauriRuntime } from '$lib/tauri';
  import { isOnboardingComplete, markOnboardingComplete } from '$lib/onboarding';
  import DialogRoot from '$lib/components/DialogRoot.svelte';
  import ProgressLines from '$lib/components/ProgressLines.svelte';
  import { orchestrator } from '$lib/stores/orchestrator';
  import { installBar } from '$lib/install-progress-lines';
  import { getEndpointCandidates, type DetectionReport } from '$lib/api/service_endpoints';
  import {
    wizardServiceChoiceValues,
    wizardServiceQuestions,
    type WeaviateChoice,
  } from '$lib/components/onboarding-service-choice';
  import { runtimeOwnerRefusal } from '$lib/components/onboarding-runtime-refusal';
  // v0.2.102 (W5-B C7): the install-confirm modal's safety panel, fed by
  // `preflight_install_safety_check`. The pure derivations (refusal
  // detection, warning lines) live in the module so vitest can pin them.
  import {
    safetyRefusal,
    safetyWarnings,
    createsCollections,
    type SafetyReport,
  } from '$lib/components/install-safety-panel';
  import type {
    OpenAiValidationResult,
    RegisterOpenAiResponse,
  } from '$lib/types/openai-validation';

  let {
    force = false,
    onClose,
    onComplete,
  }: {
    // The wizard does not take a bindable `open` prop. The parent
    // gates it with `{#if uiState.showOnboarding}` and listens for
    // `onClose` to flip its store; if we're mounted at all, we're
    // meant to be visible. A two-effect bridge (mirror store→local +
    // back-sync local→store) would race on Svelte 5's effect-ordering
    // and could reopen the wizard one tick after Skip closed it.
    // Single source of truth (the ui store) eliminates the race. See
    // +layout.svelte for the consumer side.
    //
    // `force` is set true when the user explicitly invoked
    // Settings → Preferences → "Re-run onboarding wizard". The
    // preflight then skips the already-have-projects auto-close
    // branch (which would otherwise hide the wizard immediately on a
    // machine that already has projects registered). The
    // install-root path-defaulting branch still runs so step 3 /
    // step 4 see correct defaults.
    force?: boolean;
    onClose?: () => void;
    onComplete?: () => void;
  } = $props();

  // Internal: drives the outer <DialogRoot bind:open>. Initialises
  // true because the parent only mounts us when the wizard should be
  // visible (gated by `{#if $ui.showOnboarding}`). Internal exit
  // paths set this to false, but they ALSO call onClose() so the
  // parent unmounts us — at which point DialogRoot.onDestroy
  // releases the native top-layer slot regardless.
  let open = $state(true);

  const inTauri = isTauriRuntime();

  // Bug 14 fix (2026-05-05): the `onboarding_complete` flag now lives in
  // launcher.db (via $lib/onboarding helpers). The previous localStorage
  // key `vct.onboarding_complete` is migrated on first DB read; see
  // $lib/onboarding for the upgrade logic.

  // v0.2.18 (Commit 6): step 5 added for optional OpenAI API key. Step
  // 4 stays the project-create + GitHub PAT step; the new step is the
  // wizard's final action — clicking Continue at step 5 also fires
  // finish() (project creation + close), keeping the existing
  // "Finish creates the project" contract.
  let step = $state<1 | 2 | 3 | 4 | 5>(1);

  // Step 2: detection
  let detection = $state<any>(null);
  let detectError = $state<string | null>(null);

  // Step 3: install
  // 2026-04-29 fix (wizard install-path lockdown):
  // The install path is NOT user-configurable. vco installs in-place
  // alongside the source repo it's launched from — letting the user
  // pick an arbitrary folder produced "orphan" installs (orchestrator
  // files copied into an empty folder, but no launcher / no
  // first-install.sh / no scripts) that the end user couldn't run.
  // `installPath` is now derived from the launcher's local repo
  // source (`get_local_repo_source`) at step 3 entry and the field
  // is rendered read-only. The `installPath` $state is retained so
  // downstream code paths (buildInstallConfig, conflict modal,
  // already-installed display, finish()) keep working unchanged.
  let installPath = $state('');
  let installing = $state(false);
  // The running install as the backend reports it (`install_progress`
  // events, folded by the orchestrator store): the step, what is happening
  // inside it, and the install's own percentage as the bar.
  const installLines = $derived($orchestrator.progressLines);
  const installPct = $derived(installBar($orchestrator.progress));
  let installed = $state(false);
  let installError = $state<string | null>(null);
  // Bug 17: install is now a local file copy from the launcher's
  // bundled repo source. We display the source path so the user
  // can confirm what's being copied. Loaded once on step 3 entry.
  let sourcePath = $state<string | null>(null);
  let sourceError = $state<string | null>(null);
  // 2026-04-29 fix: confirmation modal before the install runs. The
  // wizard previously kicked off install_orchestrator on the very
  // first click of the Install button — fine when the user typed the
  // path themselves, but with the path now locked to the source repo
  // we want one explicit confirmation step so the user understands
  // what's about to happen.
  let showInstallConfirm = $state(false);

  // v0.2.102 (W5-B C7): the safety panel inside that confirmation modal.
  // `requestInstall()` opens the modal AND asks the backend what the
  // install is about to touch (read-only check — it never mutates
  // anything). A REFUSAL in the report (today: the volumes step's
  // runtime-ownership refusal) disables the modal's Install button and is
  // rendered as a blocking panel, so the user learns it BEFORE the install
  // starts and dies mid-flight. Soft-fail: a check that cannot run leaves
  // the modal usable (the install itself re-runs every check authoritatively).
  let safetyReport = $state<SafetyReport | null>(null);
  let safetyLoading = $state(false);
  let safetyError = $state<string | null>(null);
  const safetyBlock = $derived(safetyRefusal(safetyReport));

  async function loadSafetyReport() {
    safetyReport = null;
    safetyError = null;
    if (!installPath) return;
    safetyLoading = true;
    try {
      safetyReport = await invoke<SafetyReport>('preflight_install_safety_check', {
        installPath,
      });
    } catch (e) {
      // Not a gate: the install's own steps remain the authority. The
      // panel simply shows the probe failed.
      safetyError = e instanceof Error ? e.message : String(e);
    } finally {
      safetyLoading = false;
    }
  }

  // Bug 29: shared-container detection. On step 3 entry we probe the three
  // default ports and tell the user whether their install will REUSE existing
  // services or START fresh ones. Advanced users can opt into per-install
  // separate containers via the checkbox (sets VCT_FORCE_SEPARATE_CONTAINERS=1
  // in install.py via the env block — currently a future enhancement; for now
  // the checkbox is a UI hint that maps to skip_containers behavior).
  interface ServicesStatus {
    weaviate_url: string | null;
    ollama_url: string | null;
    code_embed_url: string | null;
    all_detected: boolean;
    none_detected: boolean;
  }
  let services = $state<ServicesStatus | null>(null);
  let servicesError = $state<string | null>(null);
  let useSeparateContainers = $state(false);

  // v0.2.97 (lane Y): third-party service adoption (ruling Q1).
  // `detect_existing_services` above only probes default ports; the
  // endpoint detector classifies OWNERSHIP, so it is the one that can say
  // "someone else's Weaviate with no VCO data" (ask) and "a third-party
  // model server" (never adopted since v0.2.111; adopted unattended before). Soft-fail: without a reply no
  // question is shown and install.py runs its own detection flow.
  let endpointDetection = $state<DetectionReport | null>(null);
  let endpointDetectionError = $state<string | null>(null);
  let weaviateChoice = $state<WeaviateChoice | null>(null);
  const serviceQuestions = $derived(wizardServiceQuestions(endpointDetection));

  // Bug 31: volume location picker state. Loaded once on step 3 entry.
  // - When existing volumes are detected, the picker is REPLACED by a
  //   read-only info panel and the user can NOT pick a custom path
  //   (Bug 32 contract: no override generated when volumes already exist).
  // - When no volumes exist, the user picks default vs custom.
  interface VolumeWithSize {
    name: string;
    mountpoint: string;
    size_bytes: number | null;
    size_human: string | null;
    role: string;
  }
  interface VolumesConfig {
    volumes_path: string;
    mode: string; // "default" | "detected" | "custom"
    legacy_mapping: { volume_name: string; mountpoint: string; role: string }[];
    total_size_human: string | null;
    volumes: VolumeWithSize[];
  }
  let volumesConfig = $state<VolumesConfig | null>(null);
  let volumesError = $state<string | null>(null);
  // R7b F8: the storage commands' refusal to act on volumes that exist only
  // under the other container runtime. Shown as a blocking panel with its
  // remedy (quit, set the variable where the launcher starts, relaunch) —
  // it used to fall into the generic error line and the wizard just stopped.
  let runtimeRefusal = $state<string | null>(null);
  let volumeChoice = $state<'default' | 'custom'>('default');
  let customVolumesPath = $state('');
  let volumesPickError = $state<string | null>(null);

  // Bug 22: optional GitHub PAT for future auto-update flow.
  let githubPat = $state('');
  let githubPatVisible = $state(false);
  let savingPat = $state(false);
  let patError = $state<string | null>(null);
  let patSaved = $state(false);

  // v0.2.18 (Commit 6): optional OpenAI API key step (step 5).
  //
  // Validation lifecycle:
  //   - `openaiKey` is what the user typed.
  //   - `openaiValidation` holds the last `validate_openai_api_key`
  //     result. null = "not yet validated this value". The current
  //     key field value is compared via `openaiValidatedFor` so that
  //     editing the input field after a Valid result clears the
  //     validated state (re-typing must re-validate).
  //   - `openaiValidating` gates the Validate / Continue buttons during
  //     an in-flight probe.
  //   - `useOpenAiAsDefault` is the checkbox state; gated behind a
  //     successful validation per locked design rule (no-auto-switch
  //     outside this explicit opt-in).
  //
  // Reveal-eye pattern mirrors common password-input UX: a small toggle
  // button flips `<input type>` between "password" (masked default) and
  // "text" (visible) so the user can paste-and-verify without leaving
  // the field. Mask-by-default keeps shoulder-surfers and screen-share
  // demos safe.
  let openaiKey = $state('');
  let openaiKeyVisible = $state(false);
  let useOpenAiAsDefault = $state(false);
  let openaiValidating = $state(false);
  let openaiValidation = $state<OpenAiValidationResult | null>(null);
  // The key value `openaiValidation` was produced for. When the user
  // edits the field after a Valid result, this no longer matches
  // `openaiKey.trim()` and we treat the validation as stale — the
  // "use as default" checkbox locks again, and Continue re-runs
  // validation before saving.
  let openaiValidatedFor = $state<string>('');
  let openaiRegistering = $state(false);
  // Generic error string for the register path (keychain failure,
  // validation propagation error). Inline-rendered above the action
  // row; separate from `openaiValidation` which carries the *probe*
  // outcome.
  let openaiRegisterError = $state<string | null>(null);

  // Bug 28: step 3 → step 4 advance confirmation when install hasn't run.
  // Shows {install_now | skip | cancel} so the user makes an explicit
  // choice instead of silently advancing.
  let showSkipInstallConfirm = $state(false);

  // Bug 28: step 4 project create state (Name + Path).
  let projectName = $state('');
  let projectPath = $state('');
  let projectPathTouched = $state(false);
  let creatingProject = $state(false);
  let projectError = $state<string | null>(null);

  // 2026-04-28 fix: do NOT auto-fill projectPath with a templated value.
  // Earlier code wrote `${suggestedRoot}/${slug}` into the field as a real
  // value, which (a) looked like a concrete location the user had to delete
  // before typing their own (`~/dev/myproject`), and (b) implied
  // the orchestrator expected projects under `~/code/` even when the user
  // had no such directory. Now: leave the field blank, show only a generic
  // `path/to/project` placeholder, and let the user type or click Browse.
  function slugify(s: string): string {
    return s
      .trim()
      .toLowerCase()
      .replace(/[^a-z0-9._-]+/g, '-')
      .replace(/^-+|-+$/g, '')
      .slice(0, 64);
  }

  async function loadStep4() {
    // No-op for step 4 right now; kept for the lifecycle hook contract.
    // Previously resolved a default project-root via suggestProjectFolder,
    // but per the no-templated-default decision above we don't pre-fill
    // anything — the user picks via Browse or types an absolute path.
  }

  async function browseProjectFolder() {
    const picked = await pickDirectory({
      defaultPath: projectPath || undefined,
      title: 'Select project folder',
    });
    if (picked) {
      projectPath = picked;
      projectPathTouched = true;
    }
  }

  // 2026-04-29 fix (wizard install-path lockdown): browseInstallFolder()
  // was removed — the install path is no longer user-pickable. See the
  // `installPath` $state declaration above for rationale.

  // Sentinel prefix returned by `register_github_pat` when the
  // keychain already holds a different token. We catch it, prompt the
  // user, and re-invoke with `force: true` only on explicit consent.
  const PAT_REPLACE_GUARD = 'EXISTS_DIFFERENT:';

  async function savePat() {
    patError = null;
    if (!githubPat.trim()) {
      patError = 'Token is empty.';
      return;
    }
    savingPat = true;
    const token = githubPat.trim();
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
      patSaved = true;
      githubPat = '';
      toast.success('GitHub token saved');
    } catch (e) {
      patError = String(e);
    } finally {
      savingPat = false;
    }
  }

  // v0.2.18 (Commit 6): OpenAI key step helpers.
  //
  // ─── Derived state ─────────────────────────────────────────────────
  //
  // The current input value (post-trim) — recomputed on every keystroke
  // via Svelte 5's `$derived`. Drives:
  //   - `openaiValidationStale` (was the last probe for THIS value?)
  //   - `openaiCheckboxEnabled` (only after a Valid probe for THIS value)
  //   - the Validate / Continue button `disabled` states (empty key
  //     deactivates both)
  const openaiKeyTrimmed = $derived(openaiKey.trim());
  // Validation is "fresh" only if the last probe ran for the current
  // (trimmed) key value AND returned `valid`. Editing the field after
  // a valid result clears the freshness — the checkbox de-activates
  // and Continue will re-run validation before saving.
  const openaiValidationFresh = $derived(
    openaiValidation?.status === 'valid' &&
      openaiValidatedFor === openaiKeyTrimmed &&
      openaiKeyTrimmed !== '',
  );
  const openaiCheckboxEnabled = $derived(openaiValidationFresh);
  // Reset the checkbox when validation becomes stale (e.g. user edits
  // the field after validating). Belt-and-braces — the disabled
  // attribute already blocks UI interaction, but if the user previously
  // checked the box and then changes the key, we don't want a stale
  // `true` to leak into the register call.
  $effect(() => {
    if (!openaiCheckboxEnabled && useOpenAiAsDefault) {
      useOpenAiAsDefault = false;
    }
  });

  async function validateOpenAiKey(): Promise<OpenAiValidationResult | null> {
    if (!openaiKeyTrimmed) {
      // Defensive — Validate button is disabled in this state, but if
      // a programmatic caller (Continue path) reaches here with an
      // empty value we surface "no probe attempted" rather than
      // recording a misleading Invalid.
      openaiValidation = null;
      openaiValidatedFor = '';
      return null;
    }
    openaiValidating = true;
    openaiRegisterError = null;
    try {
      // The Rust command returns `Result<OpenAiValidationResult, String>`.
      // String Err is reserved for unrecoverable Rust-side bugs; the
      // probe's outcomes (auth failures, model not accessible, network
      // errors) all flow into `OpenAiValidationResult::{Invalid, Error}`.
      // We forward `Err` into the inline `error` state so users get a
      // single feedback surface regardless of the failure mode.
      const result = await invoke<OpenAiValidationResult>('validate_openai_api_key', {
        value: openaiKeyTrimmed,
        model: null,
      });
      openaiValidation = result;
      openaiValidatedFor = openaiKeyTrimmed;
      return result;
    } catch (e) {
      // Unrecoverable Rust-side error (e.g. tauri-side serde failure).
      // Surface as `error` for the feedback element rather than a
      // separate exception path the user has to interpret.
      const detail = e instanceof Error ? e.message : String(e);
      openaiValidation = { status: 'error', detail };
      openaiValidatedFor = openaiKeyTrimmed;
      return openaiValidation;
    } finally {
      openaiValidating = false;
    }
  }

  /**
   * Triggered by the in-step "Validate" button. Calls the Tauri probe
   * and updates inline state; no side effects beyond `openaiValidation`
   * + `openaiValidatedFor`.
   */
  async function onValidateOpenAi() {
    await validateOpenAiKey();
  }

  /**
   * Pressing Enter inside the API-key input runs Validate (same
   * affordance as web forms with implicit submit). Skipped when the
   * field is empty or a probe is already in flight.
   */
  function onOpenAiKeyKeydown(e: KeyboardEvent) {
    if (e.key === 'Enter' && openaiKeyTrimmed && !openaiValidating) {
      e.preventDefault();
      void onValidateOpenAi();
    }
  }

  /**
   * "Skip" — abandon any typed value, advance to wizard close (which
   * also runs project creation via `finish()`). We explicitly clear
   * the input so a paranoid screen-recording demo doesn't leak the
   * typed-but-discarded key after the wizard hands off control.
   */
  async function skipOpenAiStep() {
    openaiKey = '';
    openaiValidation = null;
    openaiValidatedFor = '';
    useOpenAiAsDefault = false;
    openaiRegisterError = null;
    await finish();
  }

  /**
   * "Continue" — save the key (if validated + non-empty) and advance.
   *
   * Decision tree:
   *   - Empty key → behaves like Skip (advance, nothing saved).
   *   - Non-empty but unvalidated → run Validate first; abort on
   *     non-Valid result so the user sees the inline error.
   *   - Valid + checkbox unchecked → `register_openai_api_key(value, false)`.
   *   - Valid + checkbox checked   → `register_openai_api_key(value, true)`.
   *
   * After a successful register the wizard advances via `finish()`,
   * which is the same exit point Skip uses (project creation +
   * onboarding-complete flag + onClose/onComplete callbacks).
   */
  async function continueOpenAiStep() {
    openaiRegisterError = null;

    // Empty key → equivalent to Skip. The user implicitly opted out of
    // OpenAI without engaging with the form. The locked design rule
    // ("no auto-switch outside the checkbox") means we don't write any
    // defaults — `app_state` stays at whatever install.py wrote.
    if (!openaiKeyTrimmed) {
      await finish();
      return;
    }

    // Non-empty but stale validation → run Validate first. We can't
    // trust an old `valid` result for a different value; the user may
    // have pasted a new key over the old one.
    if (!openaiValidationFresh) {
      const result = await validateOpenAiKey();
      if (!result || result.status !== 'valid') {
        // Validation failed — the inline feedback already explains
        // why. Stay on this step so the user can fix the key.
        return;
      }
    }

    // At this point `openaiValidation` is `valid` for `openaiKeyTrimmed`.
    // Register + (optionally) apply defaults, then advance.
    openaiRegistering = true;
    try {
      // The Rust register command re-validates internally for defense
      // in depth, but we already paid for that round-trip above — the
      // duplicate hit is negligible (a free /v1/models GET) and keeps
      // the contract simple. If the second validation fails (network
      // hiccup between our two calls) the Err is surfaced inline below.
      await invoke<RegisterOpenAiResponse>('register_openai_api_key', {
        value: openaiKeyTrimmed,
        setAsDefault: useOpenAiAsDefault,
      });
      toast.success(
        useOpenAiAsDefault
          ? 'OpenAI key saved and set as default'
          : 'OpenAI key saved',
      );
    } catch (e) {
      // register_openai_api_key Err means either:
      //   - Keychain write failed (rare; keychain locked / permission)
      //   - Internal re-validation now returns Invalid/Error
      // Either way the keychain stays untouched (Rust register path
      // validates BEFORE writing). Surface the message and let the
      // user fix the key or retry.
      openaiRegisterError = e instanceof Error ? e.message : String(e);
      openaiRegistering = false;
      return;
    } finally {
      openaiRegistering = false;
    }

    await finish();
  }

  // Bug 8: adopt-confirm modal. Populated by `previewInstall` before
  // any actual write happens. If `mode === 'adopt'` we show the diff and
  // require explicit confirmation; otherwise we proceed straight to
  // install.
  type InstallMode = 'fresh' | 'fresh_into_existing' | 'adopt';
  interface InstallDiff {
    mode: InstallMode;
    will_overwrite: string[];
    will_add: string[];
    user_paths_preserved: boolean;
  }
  let pendingDiff = $state<InstallDiff | null>(null);

  // Re-install conflict resolution (4-option modal). When the install
  // target already contains orchestrator files and the wizard hasn't
  // picked a strategy yet, the Rust install_orchestrator command returns
  // a JSON-encoded `InstallConflictError` in its Err variant. We parse
  // it here, render the 4 options, then re-invoke install_orchestrator
  // with the chosen `conflict: { strategy, preserve_paths }`.
  type ConflictStrategy =
    | 'delete_claude_and_reinstall'
    | 'overwrite_all'
    | 'overwrite_preserve'
    | 'adopt_as_is';
  interface InstallConflictError {
    kind: 'install_conflict';
    message: string;
    install_path: string;
    source_path: string;
    mode: InstallMode;
    will_overwrite: string[];
    will_add: string[];
    preserve_candidates: string[];
  }
  // Default preserve list — keep in sync with DEFAULT_PRESERVE_LIST in
  // launcher/src-tauri/src/commands/installer.rs and install.py.
  const DEFAULT_PRESERVE_LIST: string[] = [
    'CLAUDE.md',
    '.claude/CONTEXT_STATE.md',
    '.claude/PROJECT_REGISTRY.md',
    '.env',
  ];
  let pendingConflict = $state<InstallConflictError | null>(null);
  let conflictStrategy = $state<ConflictStrategy>('overwrite_preserve');
  // Editable preserve list (one path per line). Initialised from the
  // default list when the modal opens; the user can override.
  let conflictPreserveText = $state<string>(DEFAULT_PRESERVE_LIST.join('\n'));
  let conflictShowPreserveEditor = $state(false);

  // KNOWN_ISSUES.md (v0.2.x) — lightweight reinstall path. When the
  // user picks "Adopt as-is" (or simply wants a fast refresh of state
  // files without re-pulling models / re-seeding the KG), enabling this
  // checkbox forwards `--lightweight` to `install.py`. Optional
  // `lightweightOldPath` rewrites absolute paths in `.env` /
  // `.claude/settings.json` / `.vscode/settings.json` for users who
  // moved the orchestrator clone to a new location.
  let lightweightChecked = $state(false);
  let lightweightOldPath = $state('');

  /**
   * Try to parse a Tauri Err string as an InstallConflictError. Tauri
   * surfaces our JSON-encoded error wrapped as a plain string, so we
   * detect the leading `{"kind":"install_conflict"...}` shape.
   */
  function tryParseConflictError(s: string): InstallConflictError | null {
    // v0.2.93: the ONE tolerant parser (leading whitespace / `Error:` label
    // / Error instance), shared with the orchestrator-update modals and the
    // updater store. This function's own strip-and-retry was its seed.
    return parseTaggedErrorPayload<InstallConflictError>(s, 'kind', 'install_conflict');
  }

  async function loadStep2() {
    try {
      detection = await invoke<any>('detect_system');
      // 2026-04-29 fix (wizard install-path lockdown): the install path
      // is the launcher's bundled repo source — there is no separate
      // "where do you want vco installed" choice anymore. We resolve
      // that path here so step 3's read-only display has it ready, and
      // call check_install_status against it so the "already installed"
      // branch keeps working unchanged.
      try {
        installPath = await invoke<string>('get_local_repo_source');
      } catch (e) {
        // Fall back to the legacy default — keeps the wizard usable on
        // the rare host where find_local_repo_root fails (e.g. running
        // the launcher binary from a path with no parent vco repo).
        installPath = await invoke<string>('get_default_install_path');
        sourceError = String(e);
      }
      installed = await invoke<boolean>('check_install_status', { path: installPath });
    } catch (e) {
      detectError = String(e);
    }
  }

  async function loadStep3() {
    if (sourcePath === null && sourceError === null) {
      try {
        sourcePath = await invoke<string>('get_local_repo_source');
      } catch (e) {
        sourceError = String(e);
      }
    }
    // Bug 29: probe shared services every time we land on step 3 — this is
    // cheap (capped at 2s wall time) and the user might have started or
    // stopped containers between the previous step and now.
    try {
      services = await invoke<ServicesStatus>('detect_existing_services');
    } catch (e) {
      servicesError = String(e);
    }
    // v0.2.97 (lane Y): ownership-aware endpoint detection for the ruling-Q1
    // question. Soft-fail on error — the install is not blocked, it simply
    // proceeds without wizard-side adoption flags.
    try {
      endpointDetection = await getEndpointCandidates();
    } catch (e) {
      endpointDetectionError = String(e);
    }
    // Bug 31: probe existing volumes so the picker can render either the
    // chooser (no volumes) or the read-only info panel (volumes exist).
    try {
      volumesConfig = await invoke<VolumesConfig>('get_volumes_config');
      runtimeRefusal = null;
    } catch (e) {
      runtimeRefusal = runtimeOwnerRefusal(e);
      volumesError = runtimeRefusal ? null : String(e);
    }
  }

  // Bug 31: ask the user to pick a folder for custom volumes.
  async function pickCustomVolumesFolder() {
    volumesPickError = null;
    const picked = await pickDirectory({
      title: 'Pick a folder for container volumes',
    });
    if (picked) {
      customVolumesPath = picked;
    }
  }

  function buildInstallConfig() {
    // v0.2.97 (lane Y): the ruling-Q1 `--service` choices. The Install
    // button is disabled while the Weaviate question is unanswered, so the
    // `?? 'vco_copy'` leg only fires when there is no question at all.
    const serviceChoices = wizardServiceChoiceValues(serviceQuestions, weaviateChoice ?? 'vco_copy');
    return {
      install_path: installPath,
      use_gpu: false,
      cpu_only: false,
      openai_key: null,
      container_runtime: null,
      skip_containers: false,
      service_choices: serviceChoices.length > 0 ? serviceChoices : null,
    };
  }

  async function runInstall(
    confirmOverwrite = false,
    conflict: { strategy: ConflictStrategy; preserve_paths?: string[] } | null = null,
    // KNOWN_ISSUES.md (v0.2.x) — lightweight reinstall opt-in, forwarded
    // straight to install.py via the `lightweight` / `lightweight_old_path`
    // fields on InstallConfig. When undefined the full install path runs
    // unchanged.
    lightweight: { lightweight?: boolean; lightweight_old_path?: string } | undefined = undefined,
  ) {
    installing = true;
    installError = null;
    // A previous attempt's last report must not show under this one.
    orchestrator.resetProgress();
    try {
      // Bug 31: persist the volume location BEFORE install_orchestrator
      // touches anything. The backend ignores the path argument when
      // existing volumes are detected (Bug 32 contract — no override
      // generated) and falls back to the "detected" branch.
      // Treat picker errors as install errors so the user sees them.
      try {
        const chosenPath =
          volumesConfig?.mode === 'detected' || volumeChoice === 'default'
            ? 'default'
            : customVolumesPath.trim();
        if (volumeChoice === 'custom' && !customVolumesPath.trim()) {
          throw new Error('Pick a custom volumes folder or switch back to Default.');
        }
        volumesConfig = await invoke<VolumesConfig>('set_volumes_config_for_install', {
          path: chosenPath,
        });
      } catch (e) {
        installing = false;
        runtimeRefusal = runtimeOwnerRefusal(e);
        if (runtimeRefusal) {
          // Not a picker error: the panel above the Install button says what
          // happened and how to clear it.
          return;
        }
        volumesPickError = String(e);
        installError = String(e);
        return;
      }

      // Tauri serializes the command arg name (`config`) as the JSON key,
      // so the payload must wrap install_path inside `config`. Earlier
      // versions sent `{ path, config: {} }` which Tauri rejected as
      // "missing field 'install_path'".
      //
      // Conflict resolution: if `conflict` is null AND the target is an
      // Adopt-target, the Rust side returns InstallConflictError which we
      // catch below to render the 4-option modal.
      const config = {
        ...buildInstallConfig(),
        lightweight: lightweight?.lightweight ?? false,
        lightweight_old_path: lightweight?.lightweight_old_path,
      };
      await invoke('install_orchestrator', {
        config,
        confirmOverwrite,
        conflict,
      });
      installed = true;
      pendingDiff = null;
      pendingConflict = null;
      toast.success(
        lightweight?.lightweight
          ? 'Lightweight reinstall complete'
          : 'Orchestrator installed',
      );
    } catch (e) {
      const raw = String(e);
      const conflictErr = tryParseConflictError(raw);
      if (conflictErr) {
        // Hand off to the conflict modal. installing = false so the
        // Install button is re-enabled if the user cancels.
        pendingConflict = conflictErr;
        conflictStrategy = 'overwrite_preserve';
        conflictPreserveText = DEFAULT_PRESERVE_LIST.join('\n');
        conflictShowPreserveEditor = false;
      } else {
        installError = raw;
      }
    } finally {
      installing = false;
    }
  }

  async function confirmAdopt() {
    pendingDiff = null;
    await runInstall(true);
  }
  function cancelAdopt() {
    pendingDiff = null;
    installing = false;
  }

  /**
   * Apply the chosen conflict strategy. Re-invokes runInstall with an
   * explicit `conflict` object — that bypasses the conflict-detect path
   * in install_orchestrator and runs the strategy directly.
   */
  // Set when applyConflictResolution should also run projects.create()
  // afterwards (= conflict fired from step 4 / finish(), not step 3).
  let conflictResumeStep4 = $state(false);

  // Step-4 sub-state: the user picked a folder_path that's already
  // registered as a project in the DB. We show three choices:
  // open the existing project, recreate (delete + add fresh), or
  // cancel. Prevents the wizard from dead-ending on a raw SQLite
  // error. Reported 2026-04-28.
  let duplicateProjectPrompt = $state<{ name: string; path: string } | null>(null);
  let recreatingProject = $state(false);

  async function openExistingProject() {
    if (!duplicateProjectPrompt) return;
    const { path } = duplicateProjectPrompt;
    duplicateProjectPrompt = null;
    try {
      // Switch the launcher to the existing project by folder_path.
      // The list_projects_v2 result has slug; find by folder_path
      // and dispatch a navigation event the parent listens for.
      const all = await invoke<Array<{ id: string; folder_path: string; slug: string }>>('list_projects_v2');
      const match = all.find((p) => p.folder_path === path);
      if (match) {
        toast.success(`Opened existing project at ${path}`);
      }
    } catch {
      // Non-fatal — at worst the project is still listed; user can pick it.
    }
    try { void markOnboardingComplete(); } catch {}
    onClose?.();
    onComplete?.();
  }

  async function recreateProject() {
    if (!duplicateProjectPrompt) return;
    const { name, path } = duplicateProjectPrompt;
    recreatingProject = true;
    try {
      // Find the existing project_id, delete it, then create fresh.
      // 2026-05-06: delete_project_v2 now takes `{ id, options }` — the
      // default unregister, sent explicitly (review R6 F46; the same
      // options as the settings page's untouched checkboxes). Pre-fix this call passed `projectId`
      // (wrong key, silently ignored) which left the previous DB row
      // orphaned. Routing via the projects store keeps the tauri shape
      // consistent with the rest of the codebase.
      const all = await invoke<Array<{ id: string; folder_path: string }>>('list_projects_v2');
      const existing = all.find((p) => p.folder_path === path);
      if (existing) {
        await projects.delete(existing.id, { ...DEFAULT_UNREGISTER_OPTIONS });
      }
      await projects.create(name, path, 'base');
      toast.success(`Project "${name}" recreated`);
      duplicateProjectPrompt = null;
      try { void markOnboardingComplete(); } catch {}
      onClose?.();
      onComplete?.();
    } catch (e) {
      projectError = e instanceof Error ? e.message : String(e);
    } finally {
      recreatingProject = false;
    }
  }

  function cancelDuplicatePrompt() {
    duplicateProjectPrompt = null;
  }

  async function applyConflictResolution() {
    if (!pendingConflict) return;
    const conflict = pendingConflict;
    const preserve_paths =
      conflictStrategy === 'overwrite_preserve'
        ? conflictPreserveText
            .split('\n')
            .map((s) => s.trim())
            .filter(Boolean)
        : undefined;
    // Lightweight reinstall opts out of the file-copy stage entirely
    // and goes straight to install.py --lightweight. The conflict
    // strategy is irrelevant on that path (no copy = no conflict to
    // resolve) so we ignore the radio selection. Empty old-path string
    // is normalised to undefined so the Rust side's serde-default
    // catches it.
    const lightweight = lightweightChecked;
    const lightweight_old_path = lightweightChecked
      ? (lightweightOldPath.trim() || undefined)
      : undefined;
    pendingConflict = null;
    if (conflictResumeStep4) {
      // Came from step 4 — call install_orchestrator directly with the
      // strategy, then resume the project-creation we were halfway
      // through. runInstall(false, ...) is the step-3 helper and would
      // also try to advance the wizard, which we don't want here.
      conflictResumeStep4 = false;
      creatingProject = true;
      try {
        await invoke('install_orchestrator', {
          config: {
            install_path: conflict.install_path,
            use_gpu: false,
            cpu_only: false,
            openai_key: null,
            container_runtime: null,
            skip_containers: true,
            lightweight,
            lightweight_old_path,
          },
          confirmOverwrite: false,
          conflict: { strategy: conflictStrategy, preserve_paths },
        });
        await projects.create(projectName.trim(), conflict.install_path, 'base');
        toast.success(`Project "${projectName.trim()}" created`);
        // Trigger the same close-on-success flow as the regular finish.
        try { void markOnboardingComplete(); } catch {}
        onClose?.();
        onComplete?.();
      } catch (e) {
        projectError = e instanceof Error ? e.message : String(e);
      } finally {
        creatingProject = false;
      }
      return;
    }
    await runInstall(false, {
      strategy: conflictStrategy,
      preserve_paths,
    }, { lightweight, lightweight_old_path });
  }

  function cancelConflictResolution() {
    pendingConflict = null;
    conflictResumeStep4 = false;
    installing = false;
    creatingProject = false;
  }

  /**
   * Bug 28: finish must leave the user with at least one project record.
   * Step 4 collects name + path; if name+path are filled we create the
   * project here. If the orchestrator wasn't installed in step 3 (user
   * skipped or it failed), install it inline at the project's path
   * before creating the record. This is the safety net that prevents
   * the empty-projects state the user hit.
   */
  async function finish() {
    projectError = null;
    const name = projectName.trim();
    const path = expandTilde(projectPath.trim());
    if (name && path) {
      creatingProject = true;
      try {
        // 2026-04-29 fix (wizard install-path lockdown): the inline
        // install kicked off here previously targeted the project's
        // own folder (`install_path: path`), which produced an orphan
        // install at every project location. With the lockdown the
        // orchestrator install lives in-place at the source repo
        // only, so we check / install at `installPath` (the source
        // repo path, resolved on step 2 entry). The project path is
        // only used for projects.create() below.
        const orchestratorPath = installPath;
        if (orchestratorPath) {
          const alreadyInstalled = await invoke<boolean>('check_install_status', { path: orchestratorPath });
          if (!alreadyInstalled) {
            await invoke('install_orchestrator', {
              config: {
                install_path: orchestratorPath,
                use_gpu: false,
                cpu_only: false,
                openai_key: null,
                container_runtime: null,
                skip_containers: true,
              },
              confirmOverwrite: false,
              conflict: null,
            });
          }
        }
        try {
          await projects.create(name, path, 'base');
          toast.success(`Project "${name}" created`);
        } catch (createErr) {
          // The folder_path is already registered (UNIQUE constraint
          // on projects.folder_path). Surface a clear inline choice
          // instead of a raw error: Open existing / Re-create
          // (delete + add) / Cancel. Reported 2026-04-28: re-running
          // the wizard against an existing-folder project used to dead-end with a raw
          // SQLite error and no way to dismiss.
          const cmsg = createErr instanceof Error ? createErr.message : String(createErr);
          if (/UNIQUE constraint failed.*projects\.folder_path/i.test(cmsg)) {
            duplicateProjectPrompt = { name, path };
            creatingProject = false;
            return;
          }
          throw createErr;
        }
      } catch (e) {
        // The inline install we kicked off above can return an
        // InstallConflictError when the project path already has
        // orchestrator files (e.g. user picked an existing dir). The
        // step-3 install handler (line ~329) renders the modal in that
        // case; the step-4 path needs the same treatment, otherwise the
        // user sees a raw JSON blob in the project-error string.
        // Reported 2026-04-28 from real wizard test on existing-folder project.
        const raw = e instanceof Error ? e.message : String(e);
        const conflictErr = tryParseConflictError(raw);
        if (conflictErr) {
          // Pre-fill the modal state and flag conflictResumeStep4 so
          // applyConflictResolution() resumes the project-creation
          // we were halfway through (instead of the step-3 install
          // pipeline, which is the default code path).
          pendingConflict = conflictErr;
          conflictStrategy = 'overwrite_preserve';
          conflictPreserveText = (conflictErr.preserve_candidates && conflictErr.preserve_candidates.length > 0
            ? conflictErr.preserve_candidates
            : DEFAULT_PRESERVE_LIST).join('\n');
          conflictShowPreserveEditor = false;
          conflictResumeStep4 = true;
          creatingProject = false;
          return;
        }
        projectError = raw;
        creatingProject = false;
        return;
      } finally {
        creatingProject = false;
      }
    }
    try { void markOnboardingComplete(); } catch {}
    onClose?.();
    onComplete?.();
  }

  function expandTilde(p: string): string {
    if (!p.startsWith('~')) return p;
    // Tilde expansion at the JS layer is best-effort — the user may have
    // typed `~/something` manually. The Rust side handles real path
    // resolution canonically, but we'd rather not pass `~/...` raw.
    // We don't have the home dir cached anymore (suggestedRoot was
    // removed when auto-fill went away). Pass through unchanged and let
    // the backend resolve, OR (future) call homeDirectory() from
    // dialog.ts before submission. For v1 the typed path is most often
    // an absolute /home/... or /Users/... path anyway.
    return p;
  }

  /**
   * Bug 28: when leaving step 3 without having installed, intercept
   * with an explicit confirmation dialog. The user picks: install now
   * (run install + advance), skip (advance without install), or cancel
   * (stay on step 3). No more silent skips.
   */
  function next() {
    // 2026-04-28 fix (Bug 4): refuse to advance while any secondary
    // modal is up. With the WebKitGTK top-layer leak now fixed at
    // DialogRoot level (onDestroy + bind:open), this is belt-and-
    // suspenders against re-entrant Next clicks (double-click during
    // animation, keyboard repeat, etc.) — a stuck modal must NOT be
    // bypassable by hitting Next a second time.
    if (showSkipInstallConfirm || showInstallConfirm || pendingConflict || duplicateProjectPrompt) return;
    if (step === 3 && !installed) {
      showSkipInstallConfirm = true;
      return;
    }
    advance();
  }

  function advance() {
    // v0.2.18 (Commit 6): step bound bumped to 5 for the new OpenAI
    // step. Step 4's load-hook still fires when we land on it
    // (project-create state); step 5 has no preload work — its only
    // I/O is the user-driven validate / register path.
    if (step < 5) step = (step + 1) as any;
    if (step === 2 && !detection) void loadStep2();
    if (step === 4) void loadStep4();
  }

  async function skipInstallAndAdvance() {
    showSkipInstallConfirm = false;
    advance();
  }

  async function installNowAndAdvance() {
    showSkipInstallConfirm = false;
    await runInstall(false);
    if (installed) advance();
  }

  function cancelSkipInstall() {
    showSkipInstallConfirm = false;
  }

  // 2026-04-29 fix (wizard install-path lockdown): Install button now
  // opens a confirmation modal first instead of kicking install
  // straight off. requestInstall() pops the modal; confirmInstall()
  // dispatches the real runInstall() and closes the modal;
  // cancelInstallConfirm() just closes it.
  function requestInstall() {
    if (installing || sourceError) return;
    showInstallConfirm = true;
    // W5-B C7: the check runs when the confirm modal opens, so the user
    // reads the findings before the Install button means anything.
    void loadSafetyReport();
  }
  async function confirmInstall() {
    showInstallConfirm = false;
    await runInstall(false);
  }
  function cancelInstallConfirm() {
    showInstallConfirm = false;
  }

  function prev() { if (step > 1) step = (step - 1) as any; }
  // Skip = user wants to dismiss the wizard entirely. Don't go through
  // finish() — that runs install + project-create which can hit a
  // conflict modal and trap the user. Skip just sets the
  // onboarding-complete flag and closes. The project list will be empty
  // until the user creates one from the main UI; that's fine — better
  // than a wizard that won't go away. Reported 2026-04-28.
  function skip() {
    try { void markOnboardingComplete(); } catch {}
    pendingConflict = null;
    conflictResumeStep4 = false;
    creatingProject = false;
    onClose?.();
    onComplete?.();
  }

  $effect(() => {
    if (step === 2 && !detection) void loadStep2();
    if (step === 3) void loadStep3();
    if (step === 4) void loadStep4();
  });

  // Skip the install steps when the launcher is running from inside an
  // already-installed orchestrator. The user just ran `bash first-install.sh`;
  // they don't want a "Welcome → System → Containers → Install at /home/.../
  // vibecoded-orchestrator" flow. They want to register their first project.
  // Reported 2026-04-27 from real install testing — the default-path field
  // was being concatenated with user-typed absolute paths and producing
  // garbage like /home/.../vibecoded-orch/home/.../some-project/Code.
  let alreadyInstalledRoot = $state<string | null>(null);
  let preflightChecked = $state(false);
  async function preflightSkipIfAlreadyInstalled() {
    if (!inTauri) {
      preflightChecked = true;
      return;
    }
    try {
      // First: if the launcher already has projects registered, the user
      // is fully set up. Don't show the wizard at all — the
      // onboarding-complete localStorage flag may have been wiped by a
      // browser-cache reset (reported 2026-04-28 after webkit storage
      // wipe during connection-refused debugging). Treat "≥1 project
      // in the DB" as proof of completion and close immediately.
      //
      // Exception: when `force=true` (user explicitly clicked
      // "Re-run onboarding wizard" in Settings → Preferences), skip
      // this auto-close — the user wants to see the wizard even if
      // projects are already registered. The install-root probe
      // below still runs so path defaults are correct on a machine
      // that already has an install.
      try {
        const projects = await invoke<unknown[]>('list_projects_v2');
        if (!force && Array.isArray(projects) && projects.length > 0) {
          try { void markOnboardingComplete(); } catch {}
          onClose?.();
          preflightChecked = true;
          onComplete?.();
          return;
        }
      } catch {
        // list_projects_v2 not available or DB unhappy — fall through
        // to the install-root probe rather than block the wizard.
      }

      const root = await invoke<string | null>('detect_existing_install_root');
      if (root) {
        alreadyInstalledRoot = root;
        installPath = root;
        installed = true;
        // Jump straight to step 4 — first project. The user is past
        // installing the orchestrator; they need to register a project.
        step = 4;
      }
    } catch {
      // Non-fatal — fall through to the normal wizard flow.
    } finally {
      preflightChecked = true;
    }
  }

  onMount(() => {
    // Caller decides whether to open; we only check the flag if asked.
    void preflightSkipIfAlreadyInstalled();
  });

  // Async sibling of the now-removed sync `shouldShow` export. The
  // launcher.db check is async, so external callers MUST await this.
  // Currently no Svelte caller imports this export directly — the gate
  // lives in routes/+layout.svelte via `isOnboardingComplete()` from
  // `$lib/onboarding`. Kept as a thin re-export so external consumers
  // (CLI, embedded preview tools) still have a stable surface.
  export async function shouldShow(): Promise<boolean> {
    return !(await isOnboardingComplete());
  }
</script>

<!-- Bug 26: native <dialog> top-layer rendering via DialogRoot. -->
<DialogRoot bind:open width="600px" closeOnEscape={false} closeOnBackdrop={false}>
  {#snippet header()}
      <header class="ow-header">
        <h2>Welcome to VibeCoded Tools</h2>
        <ol class="ow-steps">
          <li class:active={step >= 1} class:current={step === 1}>1. Welcome</li>
          <li class:active={step >= 2} class:current={step === 2}>2. System</li>
          <li class:active={step >= 3} class:current={step === 3}>3. Containers</li>
          <li class:active={step >= 4} class:current={step === 4}>4. First project</li>
          <li class:active={step >= 5} class:current={step === 5}>5. OpenAI</li>
        </ol>
      </header>
  {/snippet}
  {#snippet body()}
        {#if step === 1}
          <p>This launcher manages projects, modules, and infrastructure for VibeCoded Tools.</p>
          <p class="ow-secondary">
            We'll detect your system, install the local orchestrator (Weaviate + local models containers), and create your
            first project.
          </p>
          <p class="ow-secondary">
            You can skip any step. Default settings are sensible for most setups.
          </p>
        {:else if step === 2}
          {#if detectError}
            <p class="ow-error">{detectError}</p>
          {:else if !detection}
            <p class="ow-secondary">Detecting…</p>
          {:else}
            <table class="ow-table">
              <tbody>
                <tr><th>OS</th><td>{detection.os ?? '—'} {detection.arch ?? ''}</td></tr>
                <tr>
                  <th>Python</th>
                  <td>{detection.has_python ? `Python ${detection.python_version}` : 'not found'}</td>
                </tr>
                <tr>
                  <th>Container runtime</th>
                  <td>{detection.container_runtime ?? 'not found (install podman or docker)'}</td>
                </tr>
                <tr>
                  <th>RAM</th>
                  <td>{detection.ram_gb ? `${detection.ram_gb} GB` : '—'}</td>
                </tr>
                <tr>
                  <th>GPU</th>
                  <td>
                    <!-- v0.2.68 (Defect Y): show the SELECTED discrete GPU
                         (gpu_vendor / vram_gb describe the chosen card —
                         most-capable usable discrete, after dropping Intel
                         + iGPUs). On an iGPU+discrete or multi-GPU host the
                         old "GPU detected: <name>" copy was misleading. -->
                    {#if detection.gpu_vendor === 'NVIDIA'}
                      {detection.chosen_gpu_name || detection.gpu_name} — {detection.vram_gb ? `${detection.vram_gb} GB VRAM (NVIDIA)` : 'NVIDIA'}
                    {:else if detection.gpu_vendor === 'AMD'}
                      {detection.chosen_gpu_name ? `${detection.chosen_gpu_name} — ` : ''}{detection.vram_gb ? `${detection.vram_gb} GB VRAM (AMD)` : 'AMD'}
                    {:else if detection.gpu_vendor}
                      {detection.chosen_gpu_name || detection.gpu_vendor} — {detection.vram_gb ? `${detection.vram_gb} GB VRAM` : detection.gpu_vendor}
                    {:else if detection.has_apple_silicon}
                      Apple Silicon (unified memory)
                    {:else}
                      none detected (CPU only)
                    {/if}
                    {#if (detection.gpus ?? []).some((g: { vendor: string; is_integrated: boolean }) => g.vendor === 'intel' || g.is_integrated)}
                      <div class="ow-secondary" style="margin-top:0.25rem;">
                        Ignored (not a usable accelerator):
                        {(detection.gpus ?? [])
                          .filter((g: { vendor: string; is_integrated: boolean }) => g.vendor === 'intel' || g.is_integrated)
                          .map((g: { vendor: string; name: string; is_integrated: boolean }) => `${g.name || g.vendor}${g.vendor === 'intel' ? ' (Intel, unsupported)' : ' (integrated)'}`)
                          .join(', ')}
                      </div>
                    {/if}
                  </td>
                </tr>
              </tbody>
            </table>
            <p class="ow-secondary">If something is missing, install it before continuing.</p>
          {/if}
        {:else if step === 3}
          {#if alreadyInstalledRoot}
            <!-- 2026-04-28: when the user navigated Back to step 3 from
                 the auto-skipped step 4, the install path field default
                 (~/vibecoded-orchestrator) is misleading — vco is
                 already installed at $alreadyInstalledRoot. Show the
                 path read-only and don't expose a re-install workflow.
                 Re-running install at a different path here would
                 either create a SECOND install or break the existing
                 git checkout. Proper relocate is a copy + venv-rebuild +
                 path-rewrite — out of scope for v1. -->
            <p class="ow-secondary">
              <strong>Already installed at</strong>
              <code class="ow-mono">{alreadyInstalledRoot}</code>.
            </p>
          {:else}
            <!-- 2026-04-29 fix (wizard install-path lockdown): the
                 install path is no longer user-pickable. vco installs
                 in-place alongside the source repo. The previous
                 free-text input + Browse button let users target an
                 empty folder, which produced an "orphan" install
                 (orchestrator side files copied, but no launcher / no
                 first-install.sh / no scripts) that the end user
                 couldn't actually run. We now show the resolved
                 source-repo path read-only and the install button
                 always targets that path. -->
            <p class="ow-secondary">
              Installing into <code class="ow-mono">{installPath || '…'}</code>
              (your source repo).
            </p>
          {/if}
          <!-- Bug 27: removed the "Copying from <repo path>" line — that
               leaked an internal implementation detail (the bundled repo
               source path) the user doesn't need. We still keep the
               sourceError surfaced so install failures get explained. -->
          {#if sourceError}
            <p class="ow-error">Source not found: {sourceError}</p>
          {/if}

          <!-- Bug 29: shared-container detection. We probed the three
               default service endpoints (Weaviate / local_models / code_embed) on
               step entry — show the user what was found so they understand
               the install will reuse them, not start duplicates that would
               port-conflict. -->
          {#if services}
            <div class="ow-services" class:ok={services.all_detected}>
              <h3>Shared services {services.all_detected ? '(detected)' : ''}</h3>
              <ul class="ow-services-list">
                <li>
                  {services.weaviate_url ? '✓' : '·'} Weaviate
                  <code class="ow-mono">
                    {services.weaviate_url ?? 'http://localhost:8081 (not running)'}
                  </code>
                </li>
                <li>
                  {services.ollama_url ? '✓' : '·'} Local models
                  <code class="ow-mono">
                    {services.ollama_url ?? 'http://localhost:11435 (not running)'}
                  </code>
                </li>
                <li>
                  {services.code_embed_url ? '✓' : '·'} code_embed
                  <code class="ow-mono">
                    {services.code_embed_url ?? 'http://localhost:11440 (not running)'}
                  </code>
                </li>
              </ul>
              {#if services.all_detected}
                <p class="ow-secondary">
                  Your install will <strong>reuse these running services</strong>.
                  Project-level isolation comes from per-project Knowledge Graph
                  and Code Graph collections inside the shared Weaviate — your
                  data won't mix with other projects', and each project sees
                  only what it has access to.
                </p>
                <p class="ow-secondary">
                  This is the recommended setup. Memory/CPU footprint stays
                  flat as you add projects (one Weaviate, one local model server, one
                  embedding service for everything).
                </p>
              {:else if services.none_detected}
                <p class="ow-secondary">
                  No services detected — the install will start fresh ones via
                  your container runtime. Future projects on this machine will
                  reuse the same instances unless you opt into the advanced
                  separate-containers mode below.
                </p>
              {:else}
                <p class="ow-secondary">
                  Some services detected — the install will reuse those and
                  start any that are missing.
                </p>
              {/if}
              <label class="ow-checkbox" title="Most users should leave this off — see the warning text when checked.">
                <input type="checkbox" bind:checked={useSeparateContainers} />
                <span>Use separate containers for this install (advanced)</span>
              </label>
              {#if useSeparateContainers}
                <p class="ow-secondary ow-warn">
                  <strong>What this does:</strong> spawns a <em>new</em>
                  Weaviate, local models and code-embed instance dedicated to this
                  install, instead of adopting the running ones. Set
                  <code class="ow-mono">VCT_FORCE_SEPARATE_CONTAINERS=1</code> in your
                  environment before clicking Install — the ports come from
                  VCO's service-endpoint records, not environment variables
                  (v0.2.97).
                </p>
                <p class="ow-secondary ow-warn">
                  <strong>When to use it:</strong> air-gapped per-project
                  installs (different KG schema, different model versions,
                  different storage class). Cost: 2-4 GB extra RAM per
                  install, fully duplicated model files on disk.
                </p>
                <p class="ow-secondary ow-warn">
                  Project-level isolation does NOT need this — that's already
                  handled by per-project KG collections in the shared
                  Weaviate.
                </p>
              {/if}
            </div>
          {:else if servicesError}
            <p class="ow-secondary">Couldn't probe services ({servicesError}).</p>
          {/if}

          <!-- v0.2.97 (lane Y), owner ruling Q1: a third-party Weaviate with
               no VCO data is NEVER adopted silently — ask; a third-party
               model server is never adopted (v0.2.111; its flag is
               `local_models=vco`). The answer
               reaches install.py as `--service` flags via
               InstallConfig.service_choices. -->
          {#if serviceQuestions.weaviate}
            <div class="ow-services">
              <h3>Weaviate found on this machine</h3>
              <p class="ow-secondary">
                VCO found a Weaviate it did not start at
                <code class="ow-mono">{serviceQuestions.weaviate.url}</code>
                {#if serviceQuestions.weaviate.containerName}
                  (container <code class="ow-mono">{serviceQuestions.weaviate.containerName}</code>)
                {/if}
                — with no VCO data in it. Should this install use it?
              </p>
              <label class="ow-radio">
                <input type="radio" name="weaviate-choice" value="use_this" bind:group={weaviateChoice} />
                <span>
                  Use this instance — VCO connects to it and starts/stops it by
                  name; it never removes or recreates it.
                </span>
              </label>
              <label class="ow-radio">
                <input type="radio" name="weaviate-choice" value="vco_copy" bind:group={weaviateChoice} />
                <span>Run VCO's own copy (recommended when in doubt).</span>
              </label>
              {#if weaviateChoice === null}
                <p class="ow-secondary">Pick one to enable Install.</p>
              {/if}
            </div>
          {/if}
          {#if serviceQuestions.local_models}
            <p class="ow-secondary">
              Another local model server found at <code class="ow-mono">{serviceQuestions.local_models.url}</code>.
              VCO leaves it alone and runs its own on a free port.
            </p>
          {/if}
          {#if endpointDetectionError}
            <p class="ow-secondary">
              Service detection unavailable ({endpointDetectionError}) — the
              install will decide on its own.
            </p>
          {/if}

          <!-- Bug 31: container volumes location. Two render paths:
                  - existing volumes detected: read-only info panel,
                    no picker. Migration is via Settings → Preferences.
                  - no volumes: pick default vs custom. -->
          {#if volumesConfig}
            <div class="ow-volumes">
              <h3>Container volumes location</h3>
              {#if volumesConfig.mode === 'detected' && volumesConfig.volumes.length > 0}
                <p class="ow-secondary">
                  Existing volumes detected — keeping them in place. To move
                  them later, use Preferences → This computer → Volume location
                  (turn on "Advanced settings" in the top bar to see it).
                </p>
                <ul class="ow-volumes-list">
                  {#each volumesConfig.volumes as v}
                    <li>
                      <span class="ow-vol-role">{v.role}</span>
                      <code class="ow-mono">{v.mountpoint}</code>
                      {#if v.size_human}
                        <span class="ow-vol-size">{v.size_human}</span>
                      {/if}
                    </li>
                  {/each}
                </ul>
              {:else}
                <p class="ow-secondary">
                  Where Weaviate's vector index, local model files, and the
                  code-embed cache live. Defaults to your container engine's
                  standard location. Move it if you have limited disk on
                  <code class="ow-mono">$HOME</code>.
                </p>
                <p class="ow-secondary">
                  <strong>Note:</strong> this only matters when this install
                  spawns its own containers. If shared services were detected
                  above and you're reusing them, this setting is ignored —
                  the existing volumes the running services already use stay
                  in place.
                </p>
                <label class="ow-radio">
                  <input
                    type="radio"
                    name="volumes-choice"
                    value="default"
                    bind:group={volumeChoice}
                  />
                  <span>
                    Default (managed by your container engine):
                    <code class="ow-mono">~/.local/share/containers/storage/volumes/</code>
                  </span>
                </label>
                <label class="ow-radio">
                  <input
                    type="radio"
                    name="volumes-choice"
                    value="custom"
                    bind:group={volumeChoice}
                  />
                  <span>Custom path:</span>
                </label>
                {#if volumeChoice === 'custom'}
                  <div class="ow-volumes-custom">
                    <input
                      type="text"
                      bind:value={customVolumesPath}
                      placeholder="/mnt/big-disk/vct-volumes"
                    />
                    <button class="ow-btn" onclick={pickCustomVolumesFolder} type="button">
                      Browse…
                    </button>
                  </div>
                  {#if volumesPickError}
                    <p class="ow-error">{volumesPickError}</p>
                  {/if}
                {/if}
              {/if}
            </div>
          {:else if volumesError}
            <p class="ow-secondary">Couldn't probe volumes ({volumesError}).</p>
          {/if}
          {#if runtimeRefusal}
            <div class="ow-runtime-refusal" role="alert">
              <p>
                <strong>Your container data is under the other container runtime.</strong>
                The install is paused here: continuing would set VCO up against a copy
                of the volumes that does not hold your data.
              </p>
              <p class="ow-error">{runtimeRefusal}</p>
            </div>
          {/if}

          {#if installed}
            <p class="ow-ok">Orchestrator already installed at this path.</p>
          {:else}
            <button
              class="ow-btn-primary"
              onclick={requestInstall}
              disabled={installing || !!sourceError || !!runtimeRefusal || !installPath || (serviceQuestions.weaviate !== null && weaviateChoice === null)}
            >
              {installing ? 'Installing…' : 'Install'}
            </button>
            {#if installing}
              <!-- The first install is the longest wait in the launcher:
                   the step of the install, what it is doing now (a pip
                   line, a download's bytes), and the install's percentage. -->
              <div class="ow-install-progress" data-testid="onboarding-install-progress">
                <ProgressLines
                  line1={installLines.line1}
                  line2={installLines.line2}
                  done={installPct?.done}
                  total={installPct?.total}
                  startedAtMs={installLines.stepStartedAtMs}
                  fallback="Installing"
                />
              </div>
            {/if}
          {/if}
          {#if installError}<p class="ow-error">{installError}</p>{/if}
          <!-- Legacy pendingDiff inline modal removed: conflict resolution
               now uses the dedicated 4-option modal rendered below the
               wizard via DialogRoot (see `pendingConflict`). The script
               still exposes `pendingDiff` / `confirmAdopt` / `cancelAdopt`
               so unrelated callers keep compiling, but nothing sets
               `pendingDiff` anymore — `runInstall` skips the (retired) preview_install
               entirely and lets the Rust install_orchestrator surface a
               structured `InstallConflictError` instead. -->
        {:else if step === 4}
          <!-- Bug 28: collect name + path here so the user actually
               ends up with a project record after Finish. Previously
               step 4 was a "go do it yourself" prompt and a user who
               clicked Finish without manually creating a project ended
               up with an empty Projects list. -->
          <p>Create your first project.</p>
          <p class="ow-secondary">
            We'll register it in the launcher and (if needed) install the
            orchestrator at this folder so the project is ready to use.
          </p>

          <label class="ow-label">
            <span>Project name</span>
            <input
              type="text"
              bind:value={projectName}
              placeholder="my-project"
            />
          </label>
          <label class="ow-label">
            <span>Project folder</span>
            <div class="ow-path-row">
              <input
                type="text"
                class="ow-path-input"
                bind:value={projectPath}
                oninput={() => (projectPathTouched = true)}
                placeholder="/path/to/your/project"
              />
              <button
                type="button"
                class="ow-btn"
                onclick={browseProjectFolder}
                disabled={!inTauri}
                title={inTauri ? 'Browse for folder' : 'Browse requires the desktop app'}
              >
                Browse…
              </button>
            </div>
          </label>
          <p class="ow-secondary">
            Absolute path. Folder will be created if it doesn't exist.
            {#if !inTauri}(Browse requires the desktop app — type the path manually here.){/if}
          </p>
          {#if projectError}<p class="ow-error">{projectError}</p>{/if}

          <!-- Bug 22: optional GitHub access for future auto-update flow. -->
          <div class="ow-pat">
            <h3>Updates (optional)</h3>
            <p class="ow-secondary">
              Local install + per-project updates work without a GitHub
              token. Adding a read-only token now will let the launcher
              fetch newer orchestrator versions from upstream once
              auto-update lands. No token = 60 GitHub API requests per
              hour (anonymous). With token = 5000/hour.
            </p>
            {#if patSaved}
              <p class="ow-ok">Token saved to your OS keychain.</p>
            {:else}
              <label class="ow-label" for="ow-github-pat-input">
                <span>GitHub token (optional)</span>
                <!-- v0.2.101: reveal toggle mirrors the OpenAI-key field's
                     mask-by-default pattern (the same password-input UX, one
                     row over) — the token the user is pasting must be
                     checkable before Save. Local state only: nothing is read
                     back from the keychain here. -->
                <div class="ow-openai-key-row">
                  <input
                    id="ow-github-pat-input"
                    type={githubPatVisible ? 'text' : 'password'}
                    bind:value={githubPat}
                    placeholder="ghp_…"
                    autocomplete="off"
                    spellcheck="false"
                    class="ow-openai-key-input"
                    aria-label="GitHub token"
                    disabled={savingPat}
                  />
                  <button
                    type="button"
                    class="ow-btn ow-openai-eye"
                    onclick={() => (githubPatVisible = !githubPatVisible)}
                    aria-label={githubPatVisible ? 'Hide GitHub token' : 'Show GitHub token'}
                    title={githubPatVisible ? 'Hide' : 'Show'}
                    disabled={savingPat}
                  >
                    {githubPatVisible ? 'Hide' : 'Show'}
                  </button>
                </div>
              </label>
              <p class="ow-secondary">
                How to get one: github.com → Settings → Developer settings →
                Personal access tokens → Generate new (classic). Scope
                <code class="ow-mono">public_repo</code> is enough.
              </p>
              <div class="ow-pat-actions">
                <button class="ow-btn-primary" onclick={savePat} disabled={savingPat || !githubPat.trim()}>
                  {savingPat ? 'Saving…' : 'Save token'}
                </button>
              </div>
              {#if patError}<p class="ow-error">{patError}</p>{/if}
            {/if}
          </div>
        {:else if step === 5}
          <!-- v0.2.18 (Commit 6): OpenAI API key step. Optional —
               local embedding models are the recommended default and
               work out of the box. Locked design rule: this checkbox
               is the ONLY surface that auto-sets `default_text_embedding` /
               `default_code_embedding` to `openai-*` at wizard time.
               If unchecked, the key is saved but the new-projects
               defaults stay at whatever install.py wrote. Mirrors the
               Preferences page's no-auto-switch contract. -->
          <h3 class="ow-step-title">OpenAI API key (optional)</h3>
          <p class="ow-secondary">
            Use OpenAI for embeddings (KG + code graph) if you prefer
            cloud-quality vectors over local. Keys are stored in your OS
            keychain — never written to plain files. Skip to use local
            models (recommended unless you have specific needs).
          </p>

          <label class="ow-label" for="openai-key-input">
            <span>OpenAI API key</span>
            <div class="ow-openai-key-row">
              <!-- Mask-by-default; reveal toggle below mirrors the
                   common password-input pattern. `aria-describedby`
                   ties the input to the feedback element so screen
                   readers announce status changes. -->
              <input
                id="openai-key-input"
                type={openaiKeyVisible ? 'text' : 'password'}
                bind:value={openaiKey}
                onkeydown={onOpenAiKeyKeydown}
                placeholder="sk-…"
                autocomplete="off"
                spellcheck="false"
                class="ow-openai-key-input"
                aria-label="OpenAI API key"
                aria-describedby="openai-key-feedback"
                disabled={openaiValidating || openaiRegistering}
              />
              <button
                type="button"
                class="ow-btn ow-openai-eye"
                onclick={() => (openaiKeyVisible = !openaiKeyVisible)}
                aria-label={openaiKeyVisible ? 'Hide API key' : 'Show API key'}
                title={openaiKeyVisible ? 'Hide' : 'Show'}
                disabled={openaiValidating || openaiRegistering}
              >
                {openaiKeyVisible ? 'Hide' : 'Show'}
              </button>
            </div>
          </label>

          <!-- Inline validation feedback. `aria-live="polite"` so screen
               readers announce status updates without interrupting; the
               id matches the input's `aria-describedby`. We render the
               element unconditionally (with an empty body when there's
               nothing to say) so the live-region wiring is stable
               across state transitions — toggling the element in and
               out of the DOM would break some AT implementations. -->
          <p
            id="openai-key-feedback"
            class="ow-openai-feedback"
            class:ow-openai-feedback-valid={openaiValidationFresh && openaiValidation?.status === 'valid' && !openaiValidation.rate_limited}
            class:ow-openai-feedback-rate-limited={openaiValidationFresh && openaiValidation?.status === 'valid' && openaiValidation.rate_limited}
            class:ow-openai-feedback-invalid={openaiValidation?.status === 'invalid' && openaiValidatedFor === openaiKeyTrimmed}
            class:ow-openai-feedback-error={openaiValidation?.status === 'error' && openaiValidatedFor === openaiKeyTrimmed}
            class:ow-openai-feedback-validating={openaiValidating}
            aria-live="polite"
          >
            {#if openaiValidating}
              <span class="ow-openai-spinner" aria-hidden="true">⏳</span>
              Validating…
            {:else if openaiValidation && openaiValidatedFor === openaiKeyTrimmed && openaiKeyTrimmed !== ''}
              {#if openaiValidation.status === 'valid' && !openaiValidation.rate_limited}
                <span aria-hidden="true">✓</span>
                Valid — {openaiValidation.model} accessible
              {:else if openaiValidation.status === 'valid' && openaiValidation.rate_limited}
                <span aria-hidden="true">⚠</span>
                Rate-limited; treat as valid
              {:else if openaiValidation.status === 'invalid'}
                <span aria-hidden="true">✗</span>
                Invalid: {openaiValidation.reason}
              {:else if openaiValidation.status === 'error'}
                <span aria-hidden="true">⚠</span>
                Couldn't reach OpenAI: {openaiValidation.detail}
              {/if}
            {:else}
              <!-- Empty placeholder — keeps the element in the DOM so
                   aria-live wiring stays stable. The zero-width space
                   guards against some browser/AT quirks that suppress
                   announcements of fully-empty live regions. -->
              <span aria-hidden="true">&#8203;</span>
            {/if}
          </p>

          <!-- "Use as default" gates behind a successful validation:
               we don't want users committing to a default for new
               projects with an untested key. `aria-disabled` mirrors
               the `disabled` attribute for AT users — some screen
               readers handle the two attributes asymmetrically. -->
          <label
            class="ow-checkbox ow-openai-default-checkbox"
            class:ow-openai-default-disabled={!openaiCheckboxEnabled}
            title={openaiCheckboxEnabled
              ? 'Sets the new-projects default to OpenAI text-embedding-3-small'
              : 'Validate the API key first to enable this option'}
          >
            <input
              type="checkbox"
              bind:checked={useOpenAiAsDefault}
              disabled={!openaiCheckboxEnabled}
              aria-disabled={!openaiCheckboxEnabled}
            />
            <span>Use OpenAI as the default embedding provider for new projects</span>
          </label>

          {#if openaiRegisterError}
            <p class="ow-error">{openaiRegisterError}</p>
          {/if}

          <!-- Action row: Validate / Skip / Continue. Tab order is
               natural-document-order (input → eye toggle → Validate →
               checkbox → Skip → Continue) which matches the wizard
               header → footer reading order screen readers follow. -->
          <div class="ow-openai-actions">
            <button
              type="button"
              class="ow-btn"
              onclick={onValidateOpenAi}
              disabled={!openaiKeyTrimmed || openaiValidating || openaiRegistering}
              aria-label="Validate OpenAI API key"
            >
              {openaiValidating ? 'Validating…' : 'Validate'}
            </button>
            <div class="ow-openai-actions-right">
              <button
                type="button"
                class="ow-btn"
                onclick={skipOpenAiStep}
                disabled={openaiValidating || openaiRegistering || creatingProject}
                aria-label="Skip OpenAI key step"
              >
                Skip
              </button>
              <button
                type="button"
                class="ow-btn-primary"
                onclick={continueOpenAiStep}
                disabled={openaiValidating || openaiRegistering || creatingProject}
                aria-label="Continue with the wizard"
              >
                {#if openaiRegistering}
                  Saving…
                {:else if creatingProject}
                  Creating…
                {:else}
                  Continue
                {/if}
              </button>
            </div>
          </div>

          {#if projectError}
            <!-- Project-creation can surface its error here when the
                 user clicks Continue or Skip and `finish()` fires; we
                 don't want to bury it in step 4's branch since step 5
                 is where the click happened. -->
            <p class="ow-error">{projectError}</p>
          {/if}
        {/if}
  {/snippet}
  {#snippet footer()}
      <div class="ow-footer">
        <button class="ow-btn-link" onclick={skip}>Skip onboarding</button>
        <div class="ow-nav">
          {#if step > 1}<button class="ow-btn" onclick={prev}>Back</button>{/if}
          {#if step < 4}
            <button
              class="ow-btn-primary"
              onclick={next}
              disabled={!!showSkipInstallConfirm || !!showInstallConfirm || !!pendingConflict || !!duplicateProjectPrompt}
            >Next →</button>
          {:else if step === 4}
            <!-- v0.2.18 (Commit 6): step 4 used to be the last step
                 (rendered "Finish"). With step 5 (OpenAI) inserted
                 after it, step 4 now advances to step 5; the project
                 is created via `finish()` when the user exits step 5
                 (Skip or Continue), keeping the existing
                 "Finish creates the project" contract intact. -->
            <button
              class="ow-btn-primary"
              onclick={next}
              disabled={!!showSkipInstallConfirm || !!showInstallConfirm || !!pendingConflict || !!duplicateProjectPrompt || creatingProject}
            >Next →</button>
          {/if}
          <!-- Step 5: no footer primary button — the body owns its
               Skip / Continue affordances so Validate fits naturally
               beside them. The footer keeps Back + the global
               "Skip onboarding" link only. -->
        </div>
      </div>
  {/snippet}
</DialogRoot>

<!-- Bug 28: explicit skip-install confirmation. Triggered when the user
     hits Next on step 3 without having installed the orchestrator. We
     refuse to silently advance — the user picks Install, Skip, or
     Cancel.

     2026-04-28 fix (Bugs 1/3/4/5): use bind:open so DialogRoot's $effect
     drives showModal()/close() lifecycle. The previous `open={true}`
     literal + outer `{#if}` pattern leaked the native top-layer slot
     when WebKitGTK detached the <dialog> while it was still in the
     top layer. DialogRoot now also has an onDestroy cleanup as
     defense-in-depth. -->
{#if showSkipInstallConfirm}
<DialogRoot
  bind:open={showSkipInstallConfirm}
  width="460px"
  onClose={cancelSkipInstall}
>
  {#snippet header()}
    <div class="ow-modal-header-row">
      <h2 style="margin:0;font-size:15px;">Install the orchestrator?</h2>
      <button
        type="button"
        class="ow-modal-close"
        onclick={cancelSkipInstall}
        disabled={installing}
        aria-label="Close"
        title="Close"
      >×</button>
    </div>
  {/snippet}
  {#snippet body()}
    <p style="margin:0 0 10px;color:#ccc;">
      You haven't installed the orchestrator at
      <code class="ow-mono">{installPath}</code> yet.
    </p>
    <p style="margin:0 0 10px;color:#888;font-size:12px;">
      Without it, the project you create on the next step will be a bare
      folder — Knowledge Graph, Code Graph, and hooks will not work
      until you install later from the dashboard.
    </p>
  {/snippet}
  {#snippet footer()}
    <div class="ow-confirm-actions">
      <button class="ow-btn" onclick={cancelSkipInstall} disabled={installing}>
        Cancel
      </button>
      <button class="ow-btn" onclick={skipInstallAndAdvance} disabled={installing}>
        Skip and install later
      </button>
      <button class="ow-btn-primary" onclick={installNowAndAdvance} disabled={installing || !!sourceError}>
        {installing ? 'Installing…' : 'Install now'}
      </button>
    </div>
  {/snippet}
</DialogRoot>
{/if}

<!-- 2026-04-29 fix (wizard install-path lockdown): Install confirmation
     modal. Triggered by step 3's Install button (was: kicked
     install_orchestrator off directly). One explicit confirmation step
     so the user understands what's about to happen — relevant now that
     the install path is locked to the source repo and not chosen
     interactively. Same DialogRoot lifecycle as the skip-install and
     conflict modals (bind:open, X close button, Cancel + primary
     action). -->
{#if showInstallConfirm}
<DialogRoot
  bind:open={showInstallConfirm}
  width="500px"
  onClose={cancelInstallConfirm}
>
  {#snippet header()}
    <div class="ow-modal-header-row">
      <h2 style="margin:0;font-size:15px;">Install the orchestrator?</h2>
      <button
        type="button"
        class="ow-modal-close"
        onclick={cancelInstallConfirm}
        disabled={installing}
        aria-label="Close"
        title="Close"
      >×</button>
    </div>
  {/snippet}
  {#snippet body()}
    <p style="margin:0 0 10px;color:#ccc;">
      Install vco's Python venv + container services into
      <code class="ow-mono">{installPath}</code>. This will set up the
      orchestrator alongside your existing source files. Continue?
    </p>

    <!-- v0.2.102 (W5-B C7): the pre-flight safety panel. Read-only findings
         from `preflight_install_safety_check`: what is preserved, what is
         reused, and the risk lines. A REFUSAL blocks Install (see the
         footer's disabled state) — everything else is information. -->
    <div class="ow-safety">
      <h3>Pre-flight check</h3>
      {#if safetyLoading}
        <p class="ow-secondary">Checking what the install will touch…</p>
      {:else if safetyError}
        <p class="ow-secondary">
          The safety check could not run ({safetyError}) — the install's own
          steps remain the authority.
        </p>
      {:else if safetyReport}
        {#if safetyBlock}
          <div class="ow-runtime-refusal" role="alert" style="margin:8px 0;">
            <p><strong>Continue is blocked:</strong> the install will refuse on this condition.</p>
            <p class="ow-error">{safetyBlock}</p>
          </div>
        {/if}
        {#if safetyReport.will_preserve_user_code.length > 0}
          <p class="ow-secondary">
            Your code in {safetyReport.will_preserve_user_code.length} path(s)
            under the install target is preserved — for example
            <code class="ow-mono">{safetyReport.will_preserve_user_code[0]}</code>.
          </p>
        {/if}
        {#if safetyReport.existing_volumes.length > 0}
          <p class="ow-secondary">
            {safetyReport.existing_volumes.length} existing container volume(s)
            detected — they are reused as-is, never removed or rebound.
          </p>
        {/if}
        {#if createsCollections(safetyReport)}
          <p class="ow-secondary">
            New Weaviate collections will be created:
            {#each safetyReport.new_collections_to_add as c}<code class="ow-mono">{c}</code> {/each}.
            Existing collections are preserved.
          </p>
        {/if}
        {#if safetyReport.services_to_start.length > 0}
          <p class="ow-secondary">
            Services the install will start:
            {#each safetyReport.services_to_start as s}<code class="ow-mono">{s}</code> {/each}.
          </p>
        {/if}
        {#each safetyWarnings(safetyReport) as risk}
          <p class="ow-secondary ow-warn">⚠ {risk}</p>
        {/each}
      {:else}
        <p class="ow-secondary">All clear.</p>
      {/if}
    </div>
  {/snippet}
  {#snippet footer()}
    <div class="ow-confirm-actions">
      <button class="ow-btn" onclick={cancelInstallConfirm} disabled={installing}>
        Cancel
      </button>
      <button
        class="ow-btn-primary"
        onclick={confirmInstall}
        disabled={installing || !!sourceError || !!safetyBlock}
        title={safetyBlock ? 'The pre-flight check found a condition the install will refuse on. Clear it first.' : 'Run the install'}
      >
        {installing ? 'Installing…' : 'Install'}
      </button>
    </div>
  {/snippet}
</DialogRoot>
{/if}

<!-- Duplicate-project prompt. Step 4's projects.create() can fail with
     UNIQUE constraint failed: projects.folder_path when the user enters
     a path already registered as a project. Three options:
       - Open existing  : keep what's in the DB, close the wizard.
       - Re-create      : delete the existing row + create fresh (does
                          NOT touch filesystem).
       - Cancel         : back to step 4 with current input intact.
     Reported 2026-04-28. -->
<!-- 2026-04-28 fix (Bugs 1/3/4/5): duplicate-project state is an object
     (not a plain bool) so we keep `open={true}` here. DialogRoot's new
     onDestroy hook calls dialog.close() before WebKit detaches the
     element, releasing the top-layer slot — which was the actual leak
     causing viewport-wide click capture on subsequent screens. -->
{#if duplicateProjectPrompt}
<DialogRoot
  open={true}
  width="500px"
  onClose={cancelDuplicatePrompt}
>
  {#snippet header()}
    <div class="ow-modal-header-row">
      <h2 style="margin:0;font-size:15px;">Project already registered</h2>
      <button
        type="button"
        class="ow-modal-close"
        onclick={cancelDuplicatePrompt}
        disabled={recreatingProject}
        aria-label="Close"
        title="Close"
      >×</button>
    </div>
  {/snippet}
  {#snippet body()}
    <p style="margin:0 0 10px;color:#ccc;">
      A project at
      <code class="ow-mono">{duplicateProjectPrompt?.path ?? ''}</code>
      is already in the launcher's database.
    </p>
    <p style="margin:0 0 10px;color:#888;font-size:12px;">
      Opening the existing record keeps its agents, skills, hooks, and
      KG/codegraph bindings intact. Re-creating deletes the DB record
      and starts fresh — no filesystem changes are made either way.
    </p>
  {/snippet}
  {#snippet footer()}
    <div class="ow-confirm-actions">
      <button class="ow-btn" onclick={cancelDuplicatePrompt} disabled={recreatingProject}>
        Cancel
      </button>
      <button class="ow-btn" onclick={recreateProject} disabled={recreatingProject}>
        {recreatingProject ? 'Recreating…' : 'Re-create'}
      </button>
      <button class="ow-btn-primary" onclick={openExistingProject} disabled={recreatingProject}>
        Open existing
      </button>
    </div>
  {/snippet}
</DialogRoot>
{/if}

<!-- Re-install conflict resolution modal. Triggered when the user
     clicks Install on a path that already contains orchestrator files.
     The Rust install_orchestrator command returns an InstallConflictError
     in that case; we parse it out of the Err string in `runInstall` and
     populate `pendingConflict` to show this dialog. -->
<!-- 2026-04-28 fix (Bugs 1/3/4/5): pendingConflict is an object (not a
     bool); keep open={true}. DialogRoot's onDestroy releases the top
     layer when WebKit detaches the node. -->
{#if pendingConflict}
<DialogRoot
  open={true}
  width="540px"
  onClose={cancelConflictResolution}
>
  {#snippet header()}
    <div class="ow-modal-header-row">
      <h2 style="margin:0;font-size:15px;">
        Existing install detected at
        <code class="ow-mono" style="font-size:11px;">{pendingConflict!.install_path}</code>
      </h2>
      <button
        type="button"
        class="ow-modal-close"
        onclick={cancelConflictResolution}
        disabled={installing}
        aria-label="Close"
        title="Close"
      >×</button>
    </div>
  {/snippet}
  {#snippet body()}
    <p style="margin:0 0 12px;color:#ccc;font-size:13px;">
      The install path contains orchestrator files (<code>.claude/</code>,
      <code>knowledge/</code>, etc.). Choose how to handle the conflict:
    </p>

    {#if pendingConflict!.preserve_candidates.length > 0}
      <p class="ow-secondary" style="margin:0 0 10px;">
        Preserve-list files at the target ({pendingConflict!.preserve_candidates.length}):
        {#each pendingConflict!.preserve_candidates as p, i}
          <code class="ow-mono" style="margin-left:4px;">{p}</code>{i < pendingConflict!.preserve_candidates.length - 1 ? ',' : ''}
        {/each}
      </p>
    {/if}

    <div class="ow-conflict-options">
      <label class="ow-conflict-option">
        <input type="radio" bind:group={conflictStrategy} value="overwrite_preserve" />
        <div class="ow-conflict-text">
          <span class="ow-conflict-title">
            Overwrite, preserving project-specific files
            <span class="ow-conflict-recommend">Recommended</span>
          </span>
          <span class="ow-conflict-desc">
            Copy new files but leave the preserve list alone. The upstream
            versions are written next to them as <code>&lt;file&gt;.new.&lt;ext&gt;</code>;
            a notification block is appended to <code>.claude/CONTEXT_STATE.md</code>
            so Claude can merge them on your next session.
          </span>
        </div>
      </label>

      <label class="ow-conflict-option">
        <input type="radio" bind:group={conflictStrategy} value="overwrite_all" />
        <div class="ow-conflict-text">
          <span class="ow-conflict-title">Overwrite all</span>
          <span class="ow-conflict-desc">
            Copy every tracked install file on top — no preservation.
            Loses your edits to <code>CLAUDE.md</code>, <code>CONTEXT_STATE.md</code>,
            <code>PROJECT_REGISTRY.md</code>, <code>.env</code>, etc.
          </span>
        </div>
      </label>

      <label class="ow-conflict-option">
        <input type="radio" bind:group={conflictStrategy} value="delete_claude_and_reinstall" />
        <div class="ow-conflict-text">
          <span class="ow-conflict-title">Delete and replace <code>.claude/</code></span>
          <span class="ow-conflict-desc">
            Wipes ONLY the destination's <code>.claude/</code> directory
            (the rest of the install path is left alone), then performs a
            fresh install. Use this when <code>.claude/</code> is corrupt
            and you want a clean slate.
          </span>
        </div>
      </label>

      <label class="ow-conflict-option">
        <input type="radio" bind:group={conflictStrategy} value="adopt_as_is" />
        <div class="ow-conflict-text">
          <span class="ow-conflict-title">Adopt as-is</span>
          <span class="ow-conflict-desc">
            Keep the existing files exactly as they are; just register the
            project in the launcher. Use this when the install at this
            path is already current.
          </span>
        </div>
      </label>
    </div>

    {#if conflictStrategy === 'overwrite_preserve'}
      <div class="ow-conflict-preserve">
        <button
          type="button"
          class="ow-btn-link"
          style="padding:0;font-size:11px;color:#0fc;"
          onclick={() => (conflictShowPreserveEditor = !conflictShowPreserveEditor)}
        >
          {conflictShowPreserveEditor ? '▾' : '▸'} Files that will be preserved
          ({conflictPreserveText.split('\n').filter((s) => s.trim()).length})
        </button>
        {#if conflictShowPreserveEditor}
          <p class="ow-secondary" style="margin:6px 0 4px;font-size:11px;">
            One install-relative path per line. Defaults below — edit only if
            you know what you're doing.
          </p>
          <textarea
            class="ow-conflict-preserve-input"
            bind:value={conflictPreserveText}
            rows="5"
          ></textarea>
        {/if}
      </div>
    {/if}

    <!--
      KNOWN_ISSUES.md (v0.2.x) — lightweight reinstall opt-in.

      When checked, the launcher passes `--lightweight` to install.py.
      The lightweight path skips model pulls, Weaviate seeding, agent /
      skill copy, and full GPU detection — finishing in seconds rather
      than minutes. Useful when the existing install is healthy and the
      user just wants to refresh path-rewrites or env files.

      The optional "previous path" input maps to `--lightweight-old-path`,
      which install.py uses to rewrite absolute occurrences of the prior
      install root in `.env` / `.claude/settings.json` /
      `.vscode/settings.json` to the current location. Leave blank when
      no path-rewrite is needed.

      Bypasses the conflict-strategy radio above: with lightweight
      enabled, no file copy happens, so the strategy is irrelevant.
    -->
    <div class="ow-lightweight">
      <label class="ow-checkbox" style="margin-top:14px;">
        <input type="checkbox" bind:checked={lightweightChecked} />
        <span>
          <strong>Fast reinstall (skip model pulls + KG seeding)</strong>
        </span>
      </label>
      <p class="ow-secondary" style="margin:4px 0 0 22px;font-size:11px;">
        Forwards <code>--lightweight</code> to <code>install.py</code>. Reuses
        the existing <code>.venv</code> when healthy and skips the slow
        steps. The strategy radio above is ignored when this is on.
      </p>
      {#if lightweightChecked}
        <div style="margin:8px 0 0 22px;">
          <label class="ow-label" style="margin:0;">
            <span>Previous install path (optional)</span>
            <input
              type="text"
              bind:value={lightweightOldPath}
              placeholder="/old/path/to/vibecoded-orchestrator"
            />
          </label>
          <p class="ow-secondary" style="margin:4px 0 0;font-size:11px;">
            If set, <code>install.py</code> rewrites absolute occurrences
            of this path in <code>.env</code> /
            <code>.claude/settings.json</code> /
            <code>.vscode/settings.json</code> to the current install
            location. Leave blank if you didn't move the install.
          </p>
        </div>
      {/if}
    </div>
  {/snippet}
  {#snippet footer()}
    <div class="ow-confirm-actions">
      <button class="ow-btn" onclick={cancelConflictResolution} disabled={installing}>
        Cancel
      </button>
      <button class="ow-btn-primary" onclick={applyConflictResolution} disabled={installing}>
        {installing ? 'Applying…' : 'Apply'}
      </button>
    </div>
  {/snippet}
</DialogRoot>
{/if}

<style>
  /* Bug 26: backdrop / centering / max-height now handled by DialogRoot.
     This block only owns the wizard-specific header / body / footer
     layout (step indicator, button rows). */
  .ow-header h2 { margin: 0 0 12px; font-size: 16px; }
  .ow-steps { list-style: none; padding: 0; margin: 0; display: flex; gap: 8px; font-size: 11px; color: #666; }
  .ow-steps li.active { color: #c4b3ff; }
  .ow-steps li.current { color: #0fc; font-weight: 600; }
  .ow-secondary { color: #888; font-size: 12px; }
  .ow-mono { font-family: ui-monospace, monospace; font-size: 11px; color: #c4b3ff; background: rgba(255,255,255,0.04); padding: 1px 5px; border-radius: 3px; word-break: break-all; }
  .ow-error { color: #f99; font-size: 12px; }
  .ow-runtime-refusal {
    margin: 10px 0;
    padding: 10px 12px;
    border: 1px solid #ff4fa0;
    border-radius: 8px;
    background: rgba(255, 79, 160, 0.08);
  }
  .ow-ok { color: #0fc; font-size: 12px; }
  .ow-table { font-size: 12px; border-collapse: collapse; }
  .ow-table th { text-align: left; color: #888; font-weight: 500; padding: 4px 12px 4px 0; }
  .ow-table td { padding: 4px 0; color: #ccc; }
  .ow-label { display: flex; flex-direction: column; gap: 4px; font-size: 11px; color: #888; margin-bottom: 8px; }
  .ow-label input {
    background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.12); color: inherit;
    padding: 5px 10px; border-radius: 4px; font-size: 13px; font-family: ui-monospace, monospace;
  }
  .ow-install-progress { margin-top: 10px; }
  .ow-footer { display: flex; justify-content: space-between; align-items: center; }
  .ow-path-row { display: flex; gap: 6px; align-items: stretch; }
  .ow-path-input { flex: 1; }
  .ow-confirm-actions { display: flex; gap: 6px; justify-content: flex-end; }
  /* 2026-04-28: secondary modals get an explicit X close button so the
     user always has an unambiguous dismiss path even if buttons in the
     footer are momentarily disabled (Bugs 1/3/4/5 follow-up). */
  .ow-modal-header-row { display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; }
  .ow-modal-close {
    flex-shrink: 0; width: 24px; height: 24px; padding: 0; line-height: 1;
    font-size: 16px; border-radius: 4px; cursor: pointer;
    background: transparent; border: 1px solid transparent; color: #888;
  }
  .ow-modal-close:hover:not(:disabled) { color: #eee; border-color: rgba(255,255,255,0.15); background: rgba(255,255,255,0.04); }
  .ow-modal-close:disabled { opacity: 0.4; cursor: not-allowed; }
  .ow-nav { display: flex; gap: 6px; }
  .ow-btn, .ow-btn-primary, .ow-btn-link {
    padding: 5px 14px; border-radius: 4px; cursor: pointer; font-size: 12px; font-weight: 500;
    border: 1px solid rgba(255,255,255,0.1); background: rgba(255,255,255,0.05); color: inherit;
  }
  .ow-btn-primary { background: rgb(0,191,166); border-color: rgb(0,191,166); color: #000; font-weight: 600; }
  .ow-btn-primary:disabled { opacity: 0.5; cursor: not-allowed; }
  .ow-btn-link { background: none; border: none; color: #888; }
  .ow-btn-link:hover { color: #ccc; }

  /* Legacy `.ow-diff*` selectors removed alongside the inline pendingDiff
     modal — see the comment above `pendingConflict` in the markup. */

  /* Bug 22: optional GitHub PAT section */
  .ow-pat { margin-top: 14px; padding: 10px 12px; border: 1px solid rgba(255,255,255,0.08); border-radius: 6px; background: rgba(255,255,255,0.02); }
  .ow-pat h3 { font-size: 13px; margin: 0 0 6px; color: #ccc; }
  .ow-pat input { width: 100%; }
  .ow-pat-actions { display: flex; justify-content: flex-end; margin-top: 8px; }

  /* Bug 29: shared-container detection panel on step 3. */
  .ow-services { margin-top: 12px; padding: 10px 12px; border: 1px solid rgba(255,255,255,0.08); border-radius: 6px; background: rgba(255,255,255,0.02); }
  .ow-services.ok { border-color: rgba(0,191,166,0.25); background: rgba(0,191,166,0.05); }
  .ow-services h3 { font-size: 13px; margin: 0 0 6px; color: #ccc; }
  .ow-services-list { list-style: none; padding: 0; margin: 0 0 6px; font-size: 12px; }
  .ow-services-list li { padding: 2px 0; color: #ccc; display: flex; gap: 8px; align-items: baseline; }
  .ow-checkbox { display: flex; gap: 6px; align-items: center; margin-top: 8px; font-size: 12px; color: #ccc; cursor: pointer; }
  .ow-checkbox input { margin: 0; }
  .ow-warn { color: #ffb84a; }
  /* v0.2.102 (W5-B C7): the install-confirm modal's pre-flight panel —
     same card chrome as .ow-services (the canonical recipe). */
  .ow-safety { margin-top: 8px; padding: 10px 12px; border: 1px solid rgba(255,255,255,0.08); border-radius: 6px; background: rgba(255,255,255,0.02); }
  .ow-safety h3 { font-size: 13px; margin: 0 0 6px; color: #ccc; }

  /* Bug 31: container volumes location picker. */
  .ow-volumes { margin-top: 12px; padding: 10px 12px; border: 1px solid rgba(255,255,255,0.08); border-radius: 6px; background: rgba(255,255,255,0.02); }
  .ow-volumes h3 { font-size: 13px; margin: 0 0 6px; color: #ccc; }
  .ow-volumes-list { list-style: none; padding: 0; margin: 0 0 6px; font-size: 12px; }
  .ow-volumes-list li { padding: 2px 0; color: #ccc; display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; }
  .ow-vol-role { display: inline-block; min-width: 80px; color: #c4b3ff; font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; }
  .ow-vol-size { color: #888; font-size: 11px; }
  .ow-radio { display: flex; gap: 8px; align-items: flex-start; margin-top: 6px; font-size: 12px; color: #ccc; cursor: pointer; }
  .ow-radio input { margin: 3px 0 0; flex-shrink: 0; }
  .ow-volumes-custom { display: flex; gap: 6px; margin: 6px 0 0 22px; }
  .ow-volumes-custom input[type="text"] { flex: 1; padding: 4px 8px; font-family: ui-monospace, monospace; font-size: 12px; background: rgba(0,0,0,0.3); color: #eee; border: 1px solid rgba(255,255,255,0.08); border-radius: 4px; }

  /* Re-install conflict resolution modal — 4-option radio list. */
  .ow-conflict-options { display: flex; flex-direction: column; gap: 8px; margin: 8px 0 12px; }
  .ow-conflict-option {
    display: flex; gap: 10px; align-items: flex-start;
    padding: 10px 12px; border: 1px solid rgba(255,255,255,0.08); border-radius: 6px;
    background: rgba(255,255,255,0.02); cursor: pointer;
  }
  .ow-conflict-option:hover { border-color: rgba(0,191,166,0.3); background: rgba(0,191,166,0.04); }
  .ow-conflict-option input[type="radio"] { margin: 3px 0 0; flex-shrink: 0; accent-color: rgb(0,191,166); }
  .ow-conflict-text { display: flex; flex-direction: column; gap: 4px; flex: 1; }
  .ow-conflict-title { font-size: 13px; color: #eee; font-weight: 500; display: flex; gap: 8px; align-items: baseline; }
  .ow-conflict-recommend {
    font-size: 10px; font-weight: 600; padding: 1px 6px; border-radius: 8px;
    background: rgba(0,191,166,0.18); color: #0fc; text-transform: uppercase; letter-spacing: 0.04em;
  }
  .ow-conflict-desc { font-size: 11px; color: #aaa; line-height: 1.4; }
  .ow-conflict-desc code {
    background: rgba(255,255,255,0.06); padding: 0 4px; border-radius: 3px;
    font-family: ui-monospace, monospace; font-size: 10.5px; color: #c4b3ff;
  }
  .ow-conflict-preserve { margin-top: 4px; padding: 8px 10px; border: 1px dashed rgba(255,255,255,0.1); border-radius: 5px; }
  .ow-conflict-preserve-input {
    width: 100%; padding: 6px 8px; font-family: ui-monospace, monospace; font-size: 11px;
    background: rgba(0,0,0,0.3); color: #eee; border: 1px solid rgba(255,255,255,0.08);
    border-radius: 4px; resize: vertical; box-sizing: border-box;
  }

  /* v0.2.18 (Commit 6): OpenAI API key step (step 5).
     Styling intentionally mirrors the GitHub PAT subsection (.ow-pat)
     and the broader wizard palette — no new design tokens. */
  .ow-step-title { font-size: 14px; margin: 0 0 8px; color: #eee; font-weight: 600; }
  .ow-openai-key-row { display: flex; gap: 6px; align-items: stretch; }
  .ow-openai-key-input {
    flex: 1;
    background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.12); color: inherit;
    padding: 5px 10px; border-radius: 4px; font-size: 13px;
    font-family: ui-monospace, monospace;
  }
  .ow-openai-key-input:disabled { opacity: 0.55; cursor: not-allowed; }
  .ow-openai-eye { flex-shrink: 0; min-width: 56px; }
  .ow-openai-feedback {
    font-size: 12px; min-height: 18px; margin: 6px 0 4px; color: #888;
    display: flex; align-items: center; gap: 6px;
  }
  .ow-openai-feedback-validating { color: #ccc; }
  .ow-openai-feedback-valid { color: #0fc; }
  .ow-openai-feedback-rate-limited { color: #ffb84a; }
  .ow-openai-feedback-invalid { color: #f99; }
  .ow-openai-feedback-error { color: #ffb84a; }
  .ow-openai-spinner {
    display: inline-block;
    animation: ow-spin 1.2s linear infinite;
  }
  @keyframes ow-spin {
    from { transform: rotate(0deg); }
    to   { transform: rotate(360deg); }
  }
  .ow-openai-default-checkbox { margin-top: 10px; }
  .ow-openai-default-disabled { opacity: 0.5; cursor: not-allowed; }
  .ow-openai-default-disabled input { cursor: not-allowed; }
  .ow-openai-actions {
    display: flex; justify-content: space-between; gap: 8px;
    align-items: center; margin-top: 14px;
  }
  .ow-openai-actions-right { display: flex; gap: 6px; }
</style>
