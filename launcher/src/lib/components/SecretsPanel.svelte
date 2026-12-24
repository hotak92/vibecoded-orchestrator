<script lang="ts">
  // Secrets manager.
  //
  // ─── "This project | All projects" (approved GUI mockup, 2026-12-23) ─
  //  The page follows the top bar's project (rule in `$lib/scope`).
  //  - This project: the per-project keys of the selected project, plus one
  //    line saying how many keys saved for all projects it also uses.
  //  - All projects: the keys saved for every project, in two groups. The
  //    add form asks which of the two, with one sentence each
  //    (`ALL_PROJECTS_SCOPES`):
  //      Shared (this user)     read by every project, unless the project
  //                             has shared secrets turned off.
  //      Global (this machine)  not touched by that toggle; read after
  //                             Shared. Like every scope it lives in the
  //                             current user's OS keychain.
  //  Where a value goes is decided by `formSaveTarget` / `entryInView`
  //  (`$lib/secrets-view`) at the moment of saving, and moving to other
  //  keys drops a half-typed value: it never reaches another project.
  //
  // ─── Read-time resolution order (modules) ────────────────────────
  //  A module running in project P resolves `getSecret(K)` by checking
  //    1. Per-project bag for P
  //    2. Shared (this user)
  //    3. Global (this machine)
  //  First hit wins. A module in project P never sees project Q's
  //  per-project bag — backend enforces this via
  //  `enforce_scope_invariants` rejecting unregistered project_ids.
  //
  // ─── Per-secret lifecycle ────────────────────────────────────────
  //  - Set / Update: write a value to keychain.
  //  - Unset: clear the value from keychain BUT keep the entry in the
  //    UI registry. Useful for token rotation.
  //  - Remove: drop the entry from the registry entirely.
  //
  // ─── Module identity (legacy) ────────────────────────────────────
  //  The keychain key shape includes a module_id segment for backward
  //  compat with pre-existing entries (e.g. the seeded
  //  `licensing/license_key____orchestrator__` global entry, canonical
  //  per L1.M v0.2.40; was `licensing/VIBECODED_LICENSE_KEY` pre-L1.M).
  //  New entries added through this panel default to module_id="user".
  //  The UI does NOT surface module_id to the user — it is an
  //  implementation detail for v0.1.x. Listing entries flattens the
  //  visual grouping and keys solely by KEY name.

  import { onMount, tick, untrack } from 'svelte';
  import { chooseScope, resolveScope, scopeSubject, type Scope, type ScopeChoice } from '$lib/scope';
  import ScopeSwitch from '$lib/layout/ScopeSwitch.svelte';
  import ScopeTitle from '$lib/layout/ScopeTitle.svelte';
  import {
    secrets,
    lifecycleOf,
    badgeOf,
    isForked,
    listSlotExclusiveSecretNames,
    type SecretEntry,
    type SecretScope,
  } from '$lib/stores/secrets';
  import { selectedProject, projects } from '$lib/stores/projects';
  import {
    listGrantsForProject,
    grantSecret,
    revokeSecretGrant,
    pauseSecretForProject,
    resumeSecretForProject,
    isSecretPausedForRequester,
    type ProjectGrants,
    type SecretGrant,
  } from '$lib/stores/secret-grants';
  import DetailsDrawer from './DetailsDrawer.svelte';
  import SecretsImportPanel from './SecretsImportPanel.svelte';
  import ModelGuidanceStatus from './ModelGuidanceStatus.svelte';
  import SectionLayout from '$lib/layout/SectionLayout.svelte';
  import {
    ALL_PROJECTS_SCOPES,
    countKeysFromAll,
    entryInView,
    filterSecretsByKey,
    formSaveTarget,
    isSecretStep,
    isWideSecretsLayout,
    keysFromAllLine,
    saveTarget,
    secretSectionGroups,
    secretsEscapeTarget,
    secretsViewKey,
    type AllProjectsScope,
    type SecretStep,
    type SecretsView,
  } from '$lib/secrets-view';

  // ─── Layout (approved GUI mockup, 2026-12-04, owner feedback same day) ─
  //  Three steps as a left menu (shared SectionLayout, pattern A; the
  //  selection is mirrored in `?section=`): 1 Keys (one compact row per
  //  key with its status badge), 2 Cross-project access (per-project
  //  grants), 3 Import existing (SecretsImportPanel).
  //  Wide windows (>= SECRETS_WIDE_MIN_PX): the panel widens past the
  //  page's narrow column and add/edit is a column BESIDE the key list, so
  //  it never covers the rows' buttons. Narrow windows: the panel stays in
  //  the column and add/edit opens in the side drawer.
  // v0.2.111: "Add another key" (Preferences → Keys per provider) opens this
  // panel with the add form pre-filled: `?add=<name>` on the secrets route.
  // A NAME only — the value is typed here, by the user, as always.
  let { prefillKey = '' }: { prefillKey?: string } = $props();

  let sectionSel = $state<string | null>(null);
  const step = $derived<SecretStep>(isSecretStep(sectionSel) ? sectionSel : 'keys');
  let viewportWidth = $state(typeof window !== 'undefined' ? window.innerWidth : 0);
  const wide = $derived(isWideSecretsLayout(viewportWidth));
  let keyFilter = $state('');
  let adding = $state(false);

  const project = $derived($selectedProject);
  const projectId = $derived(project?.id ?? null);
  const projectName = $derived(project?.name ?? '');
  let scopeChoice = $state<ScopeChoice | null>(null);
  // Dropped when the top bar changes: coming back to a project starts on it.
  $effect.pre(() => {
    if (scopeChoice && scopeChoice.projectId !== projectId) scopeChoice = null;
  });
  const pageScope = $derived<Scope>(resolveScope(scopeChoice, projectId));
  const view = $derived<SecretsView>({ scope: pageScope, projectId });
  // Which of the two places a key for all projects goes to.
  let allScope = $state<AllProjectsScope>('shared');
  // The scope the add form writes to.
  const scope = $derived<SecretScope>(saveTarget(view, allScope)?.scope ?? 'per_project');

  // Add-form state. module_id is no longer a UI field — entries created
  // through this panel use a fixed "user" module bucket (see header
  // comment). `formView` is what was on screen when the form opened: it is
  // compared with what is on screen when it is submitted.
  let formView = $state.raw<SecretsView | null>(null);
  // Said when moving to other keys dropped something half typed.
  let formDropped = $state<string | null>(null);
  let newKey = $state('');
  let newValue = $state('');
  let newSensitive = $state(true);
  let newError = $state<string | null>(null);
  let busy = $state(false);

  // v0.2.104 (R22 NIT-C): names the hub serves from the Shared slot ONLY
  // (`slot_exclusive` in vct-module.json). Typed into a project's (or the
  // global) add form, such a row would be skipped by the hub without a
  // word — the hint below says so before the user saves it.
  let slotExclusiveNames = $state<string[]>([]);
  const sharedOnlyName = $derived(
    scope !== 'shared' && slotExclusiveNames.includes(newKey.trim()) ? newKey.trim() : null,
  );

  // The module bucket new UI-created entries land in. Pre-existing
  // entries keep their original module_id (e.g. "licensing"). This
  // sentinel is purely an implementation detail; the user does not
  // see it.
  const UI_MODULE_BUCKET = 'user';

  // Edit-row state — keyed by the entry's hash
  let editingKey = $state<string | null>(null);
  let editValue = $state('');
  let editShowValue = $state(false);
  // A failed Save, shown inside the edit form where the user is looking
  // (review M2: it only reached the console and a message below the page).
  let editError = $state<string | null>(null);

  // Confirm-modal state for Remove (destructive)
  let removeConfirm = $state<SecretEntry | null>(null);

  const sState = $derived($secrets);
  // Whether the saved keys were read for the project on screen (`readKeys`).
  let loadState = $state<'loading' | 'loaded' | 'failed'>('loading');
  const allProjects = $derived($projects.projects);

  // The keys on screen, by KEY name. We no longer group by module_id.
  function listForView(s: typeof sState, v: SecretsView): SecretEntry[] {
    return [...s.entries.values()]
      .filter((e) => entryInView(e, v))
      .sort((a, b) => a.key.localeCompare(b.key));
  }

  const visibleEntries = $derived(listForView(sState, view));
  const shownEntries = $derived(filterSecretsByKey(visibleEntries, keyFilter));

  // "my-shop also uses 3 keys saved for all projects."
  const fromAllLine = $derived(
    keysFromAllLine(
      projectName,
      loadState === 'loaded'
        ? countKeysFromAll([...sState.entries.values()].map((e) => ({ ...e, badge: badgeOf(e) })))
        : null,
    ),
  );

  // The row being edited in the drawer (null when none, or when a scope /
  // project switch took it off screen).
  const editingEntry = $derived(
    editingKey ? (visibleEntries.find((e) => entryDomKey(e) === editingKey) ?? null) : null,
  );
  $effect(() => {
    if (editingKey && !editingEntry) {
      editingKey = null;
      editValue = '';
      editShowValue = false;
    }
  });
  const drawerOpen = $derived(adding || editingEntry !== null);
  // Saving over a key that already resolves from a file writes a SECOND
  // copy in the keychain (same warning as the row's Set/Update tooltip).
  const editForksFileCopy = $derived(
    editingEntry ? ['file-store', 'shared-file-store'].includes(badgeOf(editingEntry)) : false,
  );

  /** `vco_lib.gateway_vendor_keys.NAME_PATTERN`: anything else in `?add=`
   *  is ignored rather than typed into the form. */
  const PREFILL_NAME_RE = /^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$/;

  function openAdd() {
    editingKey = null;
    newError = null;
    formDropped = null;
    // A copy: `handleAdd` tells two openings on the same keys apart by it.
    formView = { ...view };
    adding = true;
  }

  // Closing forgets what was typed: a hidden value must not wait in the form.
  function closeDrawer() {
    adding = false;
    newKey = '';
    newValue = '';
    newSensitive = true;
    newError = null;
    editingKey = null;
    editValue = '';
    editShowValue = false;
    editError = null;
  }

  function showScope(next: Scope) {
    scopeChoice = chooseScope(next, projectId);
  }

  // Other keys on screen (another project, or the switch): close every form
  // and forget what was typed in it, so it cannot be saved over there.
  function dropForms() {
    const typed = newKey !== '' || newValue !== '' || editValue !== '';
    closeDrawer();
    formView = null;
    removeConfirm = null;
    grantKey = '';
    grantGranteeId = null;
    grantNote = '';
    formDropped = typed
      ? 'The form was closed because the page now shows other keys. What you had typed was not saved.'
      : null;
  }

  const viewKey = $derived(secretsViewKey(view));
  let shownViewKey: string | null = null;
  $effect(() => {
    const key = viewKey;
    if (shownViewKey !== null && shownViewKey !== key) untrack(dropForms);
    shownViewKey = key;
  });

  // Runs the side effects of a step change (menu click, or a link /
  // reload carrying ?section=). Not called for the step already shown.
  function goStep(s: SecretStep) {
    if (s !== 'keys') closeDrawer();
  }

  let lastStep: SecretStep = 'keys';
  $effect(() => {
    const s = step;
    if (s === lastStep) return;
    lastStep = s;
    untrack(() => goStep(s));
  });

  // Wide layout: the form column has no X button that grabs focus like the
  // drawer does, so move focus to the form's first field when it opens or
  // switches to another key.
  $effect(() => {
    const key = adding ? '__add__' : editingKey;
    if (!wide || !drawerOpen || key === null) return;
    void tick().then(() => {
      const el = document.querySelector<HTMLInputElement>(
        adding ? '.sp-form-col input[type="text"]' : '#secret-edit-value',
      );
      el?.focus({ preventScroll: true });
    });
  });

  // Escape closes the top layer only: the Remove confirmation first (on
  // every width; review M3: on narrow windows the drawer closed under it),
  // then the form column on wide windows (the drawer handles its own Escape
  // on narrow ones, and is told not to while the confirmation is open).
  function onFormColumnKeydown(e: KeyboardEvent) {
    if (e.defaultPrevented || e.key !== 'Escape') return;
    const target = secretsEscapeTarget(removeConfirm !== null, wide, drawerOpen);
    if (target === null) return;
    e.preventDefault();
    if (target === 'remove') {
      if (!busy) removeConfirm = null;
    } else {
      closeDrawer();
    }
  }

  // Seed the store with the orchestrator-tier license key so users
  // always see "is the orchestrator license keychain entry set?". Other
  // module-specific keys come from manifests / "Add secret" form.
  //
  // L1.M (v0.2.40): the canonical per-module username is
  // `license_key____orchestrator__` (was `VIBECODED_LICENSE_KEY`
  // pre-L1.M). The Rust-side migration helper
  // `ensure_legacy_orchestrator_row_migrated` rewrites any existing
  // keychain entry on first launcher boot. The seeded registry entry
  // here must use the canonical key so the GUI reflects the post-
  // migration state.
  function seedKnownKeys() {
    secrets.register({
      project_id: '_global_',
      module_id: 'licensing',
      scope: 'global',
      key: 'license_key____orchestrator__',
      sensitive: true,
    });
  }

  onMount(async () => {
    // Pull the registered-projects list: the top bar's project and the grant
    // targets come from it (load() is idempotent).
    const loadingProjects = projects.load();
    const pre = prefillKey.trim();
    if (pre && PREFILL_NAME_RE.test(pre)) {
      // On a page reload the selected project is known only now; opening the
      // form before would have it closed again as "another project".
      if (allProjects.length === 0) await loadingProjects;
      // The gateway reads provider keys from the SHARED scope.
      showScope('all');
      allScope = 'shared';
      shownViewKey = viewKey;
      newKey = pre;
      openAdd();
    }
  });

  onMount(() => {
    seedKnownKeys();
    void listSlotExclusiveSecretNames().then((names) => {
      slotExclusiveNames = names;
    });
  });

  // Reading the saved keys. The backend answers from ONE project's point of
  // view (`list_user_secret_keys_v2` takes a registered project id). With no
  // project selected the first one is used only to list the names saved for
  // all projects; each is then asked about again for every reader.
  const readerId = $derived(projectId ?? allProjects[0]?.id ?? null);
  let loadSeq = 0;
  let loadQueue: Promise<void> = Promise.resolve();

  function loadKeys() {
    const seq = ++loadSeq;
    loadState = 'loading';
    // One at a time: the answer for the project just left must not land on
    // top of the one for the project on screen.
    loadQueue = loadQueue.then(() => readKeys(seq));
  }

  async function readKeys(seq: number) {
    if (seq !== loadSeq) return;
    secrets.clearError();
    const own = projectId;
    const reader = readerId;
    if (reader) {
      // `loadFromBackend` reports a failure in the store, not by throwing;
      // it declares the reader only when it got an answer.
      secrets.setRequesterProject(null);
      await secrets.loadFromBackend(reader);
      if (seq !== loadSeq) return;
      if (sState.requesterProjectId !== reader) {
        loadState = 'failed';
        // Still render this project's own point of view on the known rows.
        secrets.setRequesterProject(own);
        void secrets.refreshAll();
        return;
      }
    }
    if (own) {
      loadState = 'loaded';
      void secrets.refreshAll();
      return;
    }
    secrets.setRequesterProject(null);
    await secrets.refreshAll();
    if (seq === loadSeq) loadState = 'loaded';
  }

  $effect(() => {
    void projectId;
    void readerId;
    untrack(loadKeys);
  });

  function entryDomKey(e: SecretEntry): string {
    // The project is part of it: two projects can hold a key of the same
    // name, and an edit must not move from one to the other.
    return `${e.scope}::${e.project_id}::${e.module_id}::${e.key}`;
  }

  // 0.2.x backlog #3: human-readable scope name for tooltips and
  // collision badges. Mirrors the Shared / Global names of the "All
  // projects" view so the badge text stays consistent with the UI.
  function formatScope(s: SecretScope): string {
    if (s === 'per_project') return 'per-project';
    if (s === 'shared') return 'shared';
    return 'global';
  }

  // 0.2.x backlog #3: enumerate every OTHER scope that has a row for
  // the same KEY name as `e`. Used by the winner-side badge tooltip
  // ("shadows shared, global"). Reads the in-memory store; bounded to
  // at most 2 entries (the other 2 scopes when this row is one of 3).
  function shadowOtherScopes(e: SecretEntry): string[] {
    const out: string[] = [];
    for (const other of sState.entries.values()) {
      if (other.key !== e.key) continue;
      if (other.module_id !== e.module_id) continue;
      if (other.scope === e.scope) continue;
      // Filter to entries that are part of THIS project's view: the
      // entry must be either shared/global (visible to all) or the
      // per-project entry for the project we're currently looking at.
      if (other.scope === 'per_project' && other.project_id !== projectId) continue;
      out.push(formatScope(other.scope));
    }
    return out;
  }

  // The collision badge compares with the selected project's own keys; with
  // none selected only Shared against Global means anything.
  function showsShadow(e: SecretEntry): boolean {
    if (!e.is_shadowed) return false;
    return projectId !== null || (e.winning_scope !== 'per_project' && shadowOtherScopes(e).length > 0);
  }

  // 0.2.x backlog #3: re-fetch the shadow / winning_scope status from
  // the current project's POV after a mutation. The badge needs to
  // update on EVERY affected row when a collision changes — adding a
  // per-project value flips an existing shared row from un-shadowed to
  // shadowed (and vice versa). Skipped when no project is selected: the
  // badge is then not relative to any project. In the same queue as
  // `readKeys`, and skipped once another project is on screen.
  function refreshShadowState(): Promise<void> {
    const reader = projectId;
    loadQueue = loadQueue.then(async () => {
      if (reader && reader === projectId) await secrets.loadFromBackend(reader);
    });
    return loadQueue;
  }

  async function handleAdd() {
    newError = null;
    if (!newKey.trim() || !newValue) {
      newError = 'KEY and value are required';
      return;
    }
    const openedOn = formView;
    const target = formSaveTarget(openedOn, view, allScope);
    if (!target) {
      newError = 'Not saved: the page now shows other keys. Close the form and open it again here.';
      return;
    }
    busy = true;
    try {
      const entry = {
        ...target,
        module_id: UI_MODULE_BUCKET,
        key: newKey.trim(),
        sensitive: newSensitive,
      };
      secrets.register(entry);
      await secrets.setValue(entry, newValue);
      await refreshShadowState();
      // The page may have moved on meanwhile: leave a newer form alone.
      if (formView === openedOn) {
        newKey = '';
        newValue = '';
        adding = false;
      }
    } catch (e) {
      if (formView === openedOn) newError = e instanceof Error ? e.message : String(e);
    } finally {
      busy = false;
    }
  }

  async function handleSave(e: SecretEntry | null) {
    // Only a key on screen, and only the row this form was opened for.
    if (!e || !editValue || !entryInView(e, view) || editingKey !== entryDomKey(e)) return;
    const row = editingKey;
    busy = true;
    editError = null;
    try {
      await secrets.setValue(e, editValue);
      await refreshShadowState();
      if (editingKey === row) {
        editingKey = null;
        editValue = '';
        editShowValue = false;
      }
    } catch (err) {
      console.error('save secret failed', err);
      if (editingKey === row) editError = err instanceof Error ? err.message : String(err);
    } finally {
      busy = false;
    }
  }

  async function handleUnset(e: SecretEntry) {
    busy = true;
    try {
      await secrets.unsetValue(e);
      await refreshShadowState();
    } catch (err) {
      console.error('unset secret failed', err);
    } finally {
      busy = false;
    }
  }

  async function handleReactivate(e: SecretEntry) {
    busy = true;
    try {
      await secrets.reactivateValue(e);
      await refreshShadowState();
    } catch (err) {
      console.error('reactivate secret failed', err);
    } finally {
      busy = false;
    }
  }

  async function handleRemoveConfirmed() {
    if (!removeConfirm) return;
    busy = true;
    try {
      await secrets.removeEntry(removeConfirm);
      await refreshShadowState();
      removeConfirm = null;
    } catch (err) {
      console.error('remove secret failed', err);
    } finally {
      busy = false;
    }
  }

  function startEdit(e: SecretEntry) {
    adding = false;
    formDropped = null;
    editingKey = entryDomKey(e);
    editError = null;
    editValue = '';
    editShowValue = false;
  }

  // ─── Cross-project grants (per-project scope only) ───────────────────
  // A per-project secret is normally visible only to the owning project.
  // A grant lets a chosen OTHER project (the grantee) read a specific KEY.
  // Backed by the shared secret-grants client (one home for the invoke
  // shapes). Only meaningful for one project ("This project").
  let grants = $state<ProjectGrants>({ issued: [], received: [] });
  // The project `grants` belongs to, and whether they were read.
  let grantsProjectId: string | null = null;
  let grantsLoaded = $state(false);
  let grantsLoading = $state(false);
  let grantsError = $state<string | null>(null);
  // Grant form state.
  let grantKey = $state('');
  let grantGranteeId = $state<string | null>(null);
  let grantNote = $state('');
  let grantBusy = $state(false);

  // Paused state per issued grant, keyed by `${key}::${granteeId}`. The
  // owner can pause a granted secret for one grantee without revoking.
  let grantPaused = $state<Record<string, boolean>>({});

  // R2-16: monotonic generation token guarding against a stale-response race on
  // fast project switches. Each loadGrants() bumps it; a call that finishes
  // AFTER a newer call started must NOT clobber the newer results. (Mutations
  // already use row-scoped ids so no wrong-project ACTION was ever possible —
  // this is purely a render-correctness guard.)
  let grantsLoadSeq = 0;

  function grantPauseKey(key: string, granteeId: string): string {
    return `${key}::${granteeId}`;
  }

  function clearGrants() {
    grants = { issued: [], received: [] };
    grantPaused = {};
    grantsLoaded = false;
  }

  async function loadGrants() {
    // Rows of the project just left must not wait here, with their buttons.
    if (grantsProjectId !== projectId) clearGrants();
    grantsProjectId = projectId;
    if (!projectId) return;
    const mySeq = ++grantsLoadSeq;
    grantsLoading = true;
    grantsError = null;
    try {
      const loaded = await listGrantsForProject(projectId);
      // Stale-response guard: a newer loadGrants started while we awaited →
      // discard our results so we don't overwrite the newer project's grants.
      if (mySeq !== grantsLoadSeq) return;
      grants = loaded;
      grantsLoaded = true;
      // Fetch the paused state for each issued AND received grant so
      // Pause/Resume (issued side) and the paused badge (received side,
      // P2-M3) both render correctly on load. The pause row is keyed by
      // (owner, key, requester) regardless of which side of the grant is
      // asking, so the same probe call works for both directions — only
      // `projectId` (owner) vs `requesterProjectId` (grantee) needs to be
      // read from the right field, which is already `owner_project_id` /
      // `grantee_project_id` on every SecretGrant row. R2-16: run the N
      // probes in PARALLEL (Promise.all) instead of an await-in-loop — N
      // sequential round-trips added avoidable latency on projects with
      // many grants.
      const pausedPairs = await Promise.all(
        [...loaded.issued, ...loaded.received].map(async (g) => {
          try {
            const p = await isSecretPausedForRequester({
              projectId: g.owner_project_id,
              key: g.key,
              requesterProjectId: g.grantee_project_id,
              moduleId: g.module_id,
            });
            return [grantPauseKey(g.key, g.grantee_project_id), p] as const;
          } catch {
            // Soft-fail per grant: default not-paused (honest degrade — the
            // backend now propagates DB errors, R2-12).
            return [grantPauseKey(g.key, g.grantee_project_id), false] as const;
          }
        }),
      );
      // Second stale-response check after the parallel fan-out resolved.
      if (mySeq !== grantsLoadSeq) return;
      const paused: Record<string, boolean> = {};
      for (const [k, v] of pausedPairs) paused[k] = v;
      grantPaused = paused;
    } catch (e) {
      if (mySeq !== grantsLoadSeq) return;
      clearGrants();
      grantsError = e instanceof Error ? e.message : String(e);
    } finally {
      // Only the newest in-flight load owns the loading flag.
      if (mySeq === grantsLoadSeq) grantsLoading = false;
    }
  }

  async function handleTogglePause(g: SecretGrant) {
    const shownFor = projectId;
    grantsError = null;
    grantBusy = true;
    const k = grantPauseKey(g.key, g.grantee_project_id);
    const currentlyPaused = grantPaused[k] === true;
    try {
      if (currentlyPaused) {
        await resumeSecretForProject({
          projectId: g.owner_project_id,
          key: g.key,
          requesterProjectId: g.grantee_project_id,
          moduleId: g.module_id,
        });
      } else {
        await pauseSecretForProject({
          projectId: g.owner_project_id,
          key: g.key,
          requesterProjectId: g.grantee_project_id,
          moduleId: g.module_id,
        });
      }
      if (projectId === shownFor) grantPaused = { ...grantPaused, [k]: !currentlyPaused };
    } catch (e) {
      if (projectId === shownFor) grantsError = e instanceof Error ? e.message : String(e);
    } finally {
      grantBusy = false;
    }
  }

  // Reload grants whenever the project on screen changes (grants belong to
  // one project, so "All projects" has none to load).
  $effect(() => {
    if (pageScope === 'project' && projectId) {
      void loadGrants();
    }
  });

  async function handleGrant() {
    grantsError = null;
    if (!projectId) {
      grantsError = 'Select the owning project in the top bar first';
      return;
    }
    if (!grantKey.trim()) {
      grantsError = 'KEY is required';
      return;
    }
    if (!grantGranteeId) {
      grantsError = 'Pick a project to grant access to';
      return;
    }
    if (grantGranteeId === projectId) {
      grantsError = 'Owner and grantee must differ';
      return;
    }
    grantBusy = true;
    try {
      await grantSecret({
        ownerProjectId: projectId,
        key: grantKey.trim(),
        granteeProjectId: grantGranteeId,
        note: grantNote.trim() || null,
      });
      grantKey = '';
      grantGranteeId = null;
      grantNote = '';
      await loadGrants();
    } catch (e) {
      grantsError = e instanceof Error ? e.message : String(e);
    } finally {
      grantBusy = false;
    }
  }

  async function handleRevokeGrant(g: SecretGrant) {
    grantsError = null;
    grantBusy = true;
    try {
      await revokeSecretGrant({
        ownerProjectId: g.owner_project_id,
        key: g.key,
        granteeProjectId: g.grantee_project_id,
        moduleId: g.module_id,
      });
      await loadGrants();
    } catch (e) {
      grantsError = e instanceof Error ? e.message : String(e);
    } finally {
      grantBusy = false;
    }
  }

  // Left-menu entries with the counts the panel already holds: keys listed
  // for the scope on screen, and the project's grants once loaded.
  const sectionGroups = $derived(
    secretSectionGroups({
      keys: loadState === 'loaded' ? visibleEntries.length : null,
      grants:
        projectId && pageScope === 'project' && !grantsLoading && grantsLoaded
          ? grants.issued.length + grants.received.length
          : null,
      keysAttention: visibleEntries.some(
        (e) => badgeOf(e) === 'unknown' || e.values_diverge === true,
      ),
    }),
  );

  // Human-friendly project label for a grant row's project id.
  function projectLabel(id: string): string {
    const p = allProjects.find((x) => x.id === id);
    return p ? p.name : id;
  }
</script>

<svelte:window bind:innerWidth={viewportWidth} onkeydown={onFormColumnKeydown} />

<div class="secrets-panel" class:wide>
  <header class="sp-head">
    {#if step === 'import'}
      <!-- Importing always saves as Shared, whichever project is selected. -->
      <ScopeTitle page="Secrets" />
    {:else}
      <ScopeTitle page="Secrets" subject={scopeSubject(pageScope, projectName)} />
      <ScopeSwitch
        project={project ? { id: project.id, name: project.name } : null}
        value={pageScope}
        onchange={showScope}
      />
    {/if}
  </header>
  {#if formDropped}
    <p class="msg msg-warning sp-dropped" role="status" data-testid="secret-form-dropped">{formDropped}</p>
  {/if}

  <!-- The add / edit form. ONE copy of the markup: on wide windows it is
       rendered as a column beside the key list (it never covers the rows),
       on narrow windows inside the DetailsDrawer as before. -->
  {#snippet editorForm()}
    {#if adding}
    <div class="add-form drawer-form">
      <h4 class="drawer-title">Add secret for {scopeSubject(pageScope, projectName)}</h4>
      {#if pageScope === 'project'}
        <p class="drawer-sub">Only {projectName} will be able to use it.</p>
      {:else}
        <fieldset class="save-in">
          <legend class="drawer-label">Save it as</legend>
          {#each ALL_PROJECTS_SCOPES as s (s.id)}
            <label class="save-in-opt">
              <input type="radio" name="secret-save-in" value={s.id} bind:group={allScope} disabled={busy} />
              <span><strong>{s.label}</strong> <span class="save-in-text">{s.sentence}</span></span>
            </label>
          {/each}
        </fieldset>
      {/if}
      <div class="add-row">
        <input
          type="text"
          class="form-input form-input-sm mono"
          placeholder="KEY (e.g. OPENAI_API_KEY)"
          bind:value={newKey}
          autocomplete="off"
        />
      </div>
      {#if sharedOnlyName}
        <!-- R22 NIT-C: a Shared-only (slot_exclusive) name typed for another
             scope. Pinned by SecretsPanel.wiring.test.ts. -->
        <div class="msg msg-warning shared-only-hint" role="note">
          <code>{sharedOnlyName}</code> is served from Shared only — VCO reads
          it from Secrets → Shared, so a copy saved here is never used. Save it
          under All projects as Shared instead.
        </div>
      {/if}
      {#if scope === 'per_project'}
        <!-- v0.2.102 (OD-4 refinement, owner 2026-10-09): the ONE dedicated
             name a project gives VCO its own OpenAI key under. A per-project
             `openai_api_key` (the slot's own name) is never read for VCO, so
             the sanctioned per-project name needs to be spelled FOR the user,
             not discovered by them. The hint copy is pinned by
             tests/test_v02102_per_project_openai_key.py (PANEL_HINT) and
             SecretsPanel.wiring.test.ts — change all three together. -->
        <div class="add-row key-suggest">
          <button
            type="button"
            class="chip"
            onclick={() => {
              newKey = 'vco_openai_api_key';
            }}
            disabled={busy}
            title="Fill the KEY field with the dedicated per-project name VCO reads"
          >VCO OpenAI key</button>
          <span class="key-suggest-hint">
            <code>vco_openai_api_key</code> — used by VCO's OpenAI embedding
            slot for this project; falls back to the shared VCO key
          </span>
        </div>
      {/if}
      {#if scope === 'shared'}
        <!-- v0.2.104: the Claude API key VCO's background `claude -p` jobs
             retry with when the subscription is out (vco_lib/claude_cli_api_key.py
             SECRET_KEY_NAME). Shared scope, exact name `ANTHROPIC_API_KEY_GATEWAY`
             (historical name; the model gateway does not read it). Pinned by
             SecretsPanel.wiring.test.ts. -->
        <div class="add-row key-suggest">
          <button
            type="button"
            class="chip"
            onclick={() => {
              newKey = 'ANTHROPIC_API_KEY_GATEWAY';
            }}
            disabled={busy}
            title="Fill the KEY field with the name VCO's background jobs read for the Claude API key"
          >Claude API key</button>
          <span class="key-suggest-hint">
            <code>ANTHROPIC_API_KEY_GATEWAY</code> — your Claude Console API key;
            if enabled in Preferences, VCO's background <code>claude -p</code>
            jobs (knowledge-graph and code summaries, the post-commit KG
            review) retry with it when the subscription is out
          </span>
        </div>
      {/if}
      <div class="add-row">
        <input
          type="password"
          class="form-input form-input-sm"
          placeholder="value"
          bind:value={newValue}
          autocomplete="off"
        />
        <!-- Sensitive checkbox + tooltip (Bug 2 follow-up to PR #60).
             Default is true — most secrets ARE sensitive. The (?) icon
             carries the explanation as a native tooltip; same wording as
             the inline help below for screen-readers / pointer hover. -->
        <label class="sensitive-toggle">
          <input type="checkbox" bind:checked={newSensitive} />
          <span>Sensitive</span>
          <span
            class="help-icon"
            title="Tokens, API keys, passwords. When checked, the launcher refuses to display the value anywhere — even masked. Uncheck only for non-secret config strings (e.g. URLs, usernames) you want to verify in audit logs."
            aria-label="Help: what does Sensitive do?"
            role="img"
          >?</span>
        </label>
        <button
          class="btn-3d btn-3d-primary btn-3d-sm"
          onclick={handleAdd}
          disabled={busy}
        >
          Add
        </button>
      </div>
      {#if newError}
        <div class="msg msg-error">{newError}</div>
      {/if}
      <p class="drawer-note">The value goes to the OS keychain. Nothing is written to the project folder.</p>
    </div>
    {:else if editingEntry}
      <div class="drawer-form">
        <h4 class="drawer-title">
          {lifecycleOf(editingEntry) === 'active' ? 'Update' : 'Set'} <span class="mono">{editingEntry.key}</span>
        </h4>
        <p class="drawer-sub">
          {formatScope(editingEntry.scope)}{editingEntry.scope === 'per_project' ? ` · ${projectLabel(editingEntry.project_id)}` : ''}
        </p>
        {#if editForksFileCopy}
          <div class="msg msg-warning" role="note">
            This key already resolves from a file-store copy
            {#if editingEntry.file_store_path ?? editingEntry.shared_file_store_path}(<code>{editingEntry.file_store_path ?? editingEntry.shared_file_store_path}</code>){/if}.
            Saving writes a keychain entry that wins here; the file is not replaced
            and the two can drift. To change the value in place, use <code>vct set</code>.
          </div>
        {/if}
        <label class="drawer-label" for="secret-edit-value">New value</label>
        <div class="add-row">
          <input
            id="secret-edit-value"
            type={editShowValue ? 'text' : 'password'}
            class="form-input form-input-sm"
            bind:value={editValue}
            placeholder="Enter value"
            autocomplete="off"
          />
          <button
            class="row-action"
            title={editShowValue ? 'Hide' : 'Show'}
            aria-label={editShowValue ? 'Hide the value you typed' : 'Show the value you typed'}
            onclick={() => (editShowValue = !editShowValue)}
            type="button"
          >
            {editShowValue ? '🙈' : '👁'}
          </button>
        </div>
        {#if editError}
          <div class="msg msg-error" role="alert" data-testid="secret-edit-error">Could not save: {editError}</div>
        {/if}
        <div class="drawer-actions">
          <button
            class="btn-3d btn-3d-primary btn-3d-sm"
            onclick={() => handleSave(editingEntry)}
            disabled={busy || !editValue}
          >
            Save
          </button>
          <button class="btn-3d btn-3d-ghost btn-3d-sm" onclick={closeDrawer} disabled={busy}>
            Cancel
          </button>
        </div>
        <p class="drawer-note">The value goes to the OS keychain. Nothing is written to the project folder.</p>
      </div>
    {/if}
  {/snippet}

  <!-- Page mascot (approved GUI mockup): the secrets illustration in a
       circle with the secrets accent (#E8B923), above the section menu. -->
  {#snippet menuTop()}
    <div class="sp-top">
      <div class="sp-mascot" aria-hidden="true">
        <img src="/mascot/secrets.webp" alt="" width="88" height="88" />
      </div>
      <h3 class="section-title">Secrets</h3>
      <p class="section-desc">
        Keys and tokens used by orchestrator modules. Values are stored in the OS
        keychain — never in plain files.
      </p>
    </div>
  {/snippet}

  <!-- One group of keys: one row per KEY, no module-id grouping. `total` is
       the group before the filter; `none` is said when it has no key. -->
  {#snippet keyList(rows: SecretEntry[], total: number, none: string)}
    {#if total === 0}
      {#if loadState !== 'failed'}
      <div class="empty">
        <p class="empty-text">{loadState === 'loading' ? 'Loading keys…' : none}</p>
      </div>
      {/if}
    {:else if rows.length === 0}
      <div class="empty">
        <p class="empty-text">No key matches “{keyFilter}”.</p>
      </div>
    {:else}
      <div class="entries-list">
        {#each rows as entry (entryDomKey(entry))}
          {@const lifecycle = lifecycleOf(entry)}
          {@const badge = badgeOf(entry)}
          <div class="entry-row" class:row-inactive={lifecycle === 'inactive'} class:row-editing={editingKey === entryDomKey(entry)}>
            <div class="entry-info">
              <span class="entry-key mono" title={entry.key}>{entry.key}</span>
              <span class="entry-meta">
                <!-- Presence badge (v0.3.0). Derived from BOTH sanctioned
                     stores, not from the keychain alone:
                       set        → keychain has it and readers are ungated
                       unset      → keychain has it, paused (value preserved)
                       file store → no keychain entry, but this row's own
                                    $VCT_SECRETS_DIR namespace holds it —
                                    so `vct`, `agent_secrets.get` and
                                    `vct_secrets_resolve.sh` all resolve it
                       shared file→ neither the keychain nor
                                    projects/<NAME>/ has it, but shared/
                                    does, which is where the resolvers look
                                    NEXT — so it still resolves, from a copy
                                    other projects share
                       unknown    → a store could not be read (locked
                                    keychain / unreadable directory)
                       not set    → no sanctioned store serves it
                     Pre-v0.3.0 the badge read only the keychain, so the
                     "file store" case printed "not set" for keys that
                     worked — and users re-typed them here, forking the
                     value across two stores exactly as CLAUDE.md warns. -->
                {#if badge === 'set'}
                  <span class="badge badge-set">set</span>
                {:else if badge === 'unset'}
                  <!-- Only reachable once BOTH tier-2 legs are known ABSENT.
                       The resolvers fall through to the file store on
                       `key_not_active` (and, since v0.2.101, on the
                       distinct `key_paused`), so a paused key with a file
                       copy still resolves and badges as the store that
                       serves it — this branch is the case where nothing
                       does. -->
                  <span class="badge badge-inactive" title="Value preserved in the keychain, and readers are gated until you Reactivate. No file-store copy serves this key either, so every consumer currently sees it as unset.">unset</span>
                {:else if badge === 'shared-opted-out'}
                  <!-- The value is there; this project has opted out of the
                       shared tier, so it does not reach here. Neither "set"
                       (no consumer in this project gets it) nor "not set"
                       (it exists, and one checkbox brings it back), and the
                       remedy is neither Reactivate nor re-entering it. -->
                  <span
                    class="badge badge-shared-opted-out"
                    title={`"Disable shared secrets for this project" is on for the project this view is showing${projectName ? ` (${projectName})` : ''}, so it does not read the shared tier at all — whatever the shared keychain bucket and ~/.vct-secrets/shared/ hold does not reach it. Nothing is paused and nothing needs re-entering: clear that checkbox in the project's Secret references tab and the key resolves again. Other projects are unaffected, and per-project and global secrets are untouched by the toggle.`}
                  >
                    not read here
                  </span>
                {:else if badge === 'file-store'}
                  <span
                    class="badge badge-file-store"
                    title={`No keychain entry, but this key RESOLVES from the file store${entry.file_store_path ? ` at ${entry.file_store_path}` : ''}. vct, agent_secrets.get and vct_secrets_resolve.sh all read it. Saving here would create a SECOND copy in the keychain, which takes precedence and can then drift from the file — edit the file with 'vct set' instead unless you mean to migrate it.`}
                  >
                    set — file store
                  </span>
                {:else if badge === 'shared-file-store'}
                  <!-- The tier-2 fall-through. A DISTINCT badge from
                       "file store" on purpose: the copy is not this
                       project's own, so deleting it hits every project
                       that leans on it, and the per-project
                       "Disable shared secrets" toggle takes it away. -->
                  <span
                    class="badge badge-shared-file-store"
                    title={`No keychain entry and nothing in this project's own file-store namespace, but this key RESOLVES from the SHARED file store${entry.shared_file_store_path ? ` at ${entry.shared_file_store_path}` : ''} — the next place vct, agent_secrets.get and vct_secrets_resolve.sh look. That copy is shared with every other project on this machine: deleting it breaks them too, and turning on "Disable shared secrets" for this project stops it reaching this one.`}
                  >
                    set — shared file store
                  </span>
                {:else if badge === 'unknown'}
                  <span
                    class="badge badge-unknown"
                    title="Could not read one of the stores (a locked OS keychain, or an unreadable ~/.vct-secrets). This is NOT the same as 'not set' — on Linux, click Unlock keychain in the launcher banner or use your desktop's Passwords app; on macOS, unlock it in Keychain Access; then refresh before assuming the key is missing."
                  >
                    unknown
                  </span>
                {:else}
                  <span class="badge badge-unset">not set</span>
                {/if}
                {#if isForked(entry)}
                  <span
                    class="badge"
                    class:badge-shadow-loser={entry.values_diverge === true}
                    class:badge-shadow-winner={entry.values_diverge !== true}
                    title={entry.values_diverge === true
                      ? `The keychain copy and the file-store copy${entry.file_store_path ? ` (${entry.file_store_path})` : ''} hold DIFFERENT values. The keychain wins at runtime (tier 1); the file copy is dead weight that will confuse the next reader. Reconcile them, or delete the one you do not want.`
                      : `This key exists in BOTH the keychain and the file store${entry.file_store_path ? ` (${entry.file_store_path})` : ''}. They agree right now. Updating here changes only the keychain copy, so they will drift the moment you edit either one.`}
                  >
                    {entry.values_diverge === true ? '⚠ copies differ' : '⚠ also in file store'}
                  </span>
                {/if}
                {#if badge === 'set' && entry.preview}
                  <span class="entry-preview mono">{entry.preview}</span>
                {:else if badge === 'set' && entry.sensitive}
                  <span class="entry-preview mono">••••••••</span>
                {/if}
                {#if entry.sensitive}
                  <span class="badge-hint">sensitive</span>
                {/if}
                <!-- 0.2.x backlog #3: shared-tab key-collision badge.
                     Renders on EVERY row of a collision'd KEY, both the
                     winner and the shadowed losers. Tooltip explains the
                     resolver's `per_project > shared > global` precedence
                     so the user sees which value is in effect at runtime. -->
                {#if showsShadow(entry)}
                  <!-- v0.3.0: the precedence sentence names the winning
                       STORE too. Tier 1 (keychain) is exhausted across all
                       three scopes before tier 2 (the file store) is
                       consulted at all, so "the shared value wins" means
                       something different depending on which store holds
                       it — and the scope name alone could not say which. -->
                  {#if entry.scope === entry.winning_scope}
                    <span
                      class="badge badge-shadow-winner"
                      title={`This entry's value wins${entry.winning_store === 'file_store' ? ', from the file store' : ''}. The same KEY also exists at: ${shadowOtherScopes(entry).join(', ')}. Resolver precedence: keychain (per_project > shared > global), then the file store (projects/<NAME> > shared).`}
                    >
                      ⚠ shadows {shadowOtherScopes(entry).join(' + ')}
                    </span>
                  {:else}
                    <span
                      class="badge badge-shadow-loser"
                      title={`Shadowed by the ${formatScope(entry.winning_scope)} value${entry.winning_store === 'file_store' ? ' in the file store' : ' in the keychain'} for this project. Resolver precedence: keychain (per_project > shared > global), then the file store (projects/<NAME> > shared).`}
                    >
                      ⚠ shadowed by {formatScope(entry.winning_scope)}
                    </span>
                  {/if}
                {/if}
              </span>
              <span class="entry-scope">{formatScope(entry.scope)}</span>
            </div>
            <div class="entry-actions">
              {#if lifecycle === 'inactive'}
                <!-- Inactive: one-click Reactivate (no value-input row).
                     The value is still in the keychain from before Unset
                     so we just flip the active flag. "Set as new value"
                     is the escape hatch when the user wants to replace
                     the saved value while currently paused. -->
                <button
                  class="btn-3d btn-3d-primary btn-3d-sm"
                  onclick={() => handleReactivate(entry)}
                  title="Re-activate using the saved value. No re-entry required."
                  disabled={busy}
                >
                  Reactivate
                </button>
                <button
                  class="btn-3d btn-3d-ghost btn-3d-sm"
                  onclick={() => startEdit(entry)}
                  title="Replace the saved value with a new one (keeps the entry; sets active)."
                  disabled={busy}
                >
                  Set as new value
                </button>
                <!-- v0.3.0: Remove deletes the KEYCHAIN entry and the
                     launcher's row. It cannot delete a file in
                     $VCT_SECRETS_DIR — that file is the user's, written by
                     `vct set`. So a row that exists ONLY because of such a
                     file gets no Remove button: offering one would claim a
                     removal that never happens, and the key would keep
                     resolving afterwards. -->
                {#if entry.has_launcher_row}
                  <button
                    class="btn-3d btn-3d-ghost btn-3d-sm danger"
                    onclick={() => (removeConfirm = entry)}
                    title="Drop this entry from the registry entirely (forgets the entry exists, deletes from keychain)."
                    disabled={busy}
                  >
                    Remove
                  </button>
                {:else}
                  <span
                    class="badge-hint"
                    title={`This entry exists only as a file${entry.file_store_path ? ` at ${entry.file_store_path}` : ''}, which the launcher does not own and will not delete. Remove it with 'vct revoke' if you want it gone.`}
                  >
                    file-store only
                  </span>
                {/if}
              {:else}
                <!-- Active or Empty: classic flow. The button label
                     swaps between Update and Set based on whether the
                     keychain has a value. Unset only appears when there
                     is something to pause. -->
                <!-- v0.3.0: on a row that already RESOLVES from a file,
                     this button is the exact click that creates the
                     divergent copy CLAUDE.md warns about — it writes the
                     KEYCHAIN, leaving the file untouched and outranked.
                     Say so in the tooltip rather than letting the user
                     discover it later. Both file-backed badges qualify:
                     the shared one even more so, since the copy the
                     keychain entry starts shadowing is one other projects
                     also read. -->
                <button
                  class="btn-3d btn-3d-primary btn-3d-sm"
                  onclick={() => startEdit(entry)}
                  title={badge === 'file-store' || badge === 'shared-file-store'
                    ? `Writes a keychain entry for ${entry.key}. The ${badge === 'shared-file-store' ? 'SHARED ' : ''}file-store copy${(entry.file_store_path ?? entry.shared_file_store_path) ? ` at ${entry.file_store_path ?? entry.shared_file_store_path}` : ''} is NOT replaced or removed — you will have two copies, the keychain one will win here, and they can drift.${badge === 'shared-file-store' ? ' Every other project keeps reading the shared file, so the two will diverge silently.' : ''} To change the value in place, edit the file with 'vct set' instead.`
                    : lifecycle === 'active'
                      ? 'Update the stored value'
                      : 'Set a value'}
                >
                  {lifecycle === 'active' ? 'Update' : 'Set'}
                </button>
                {#if lifecycle === 'active'}
                  <button
                    class="btn-3d btn-3d-ghost btn-3d-sm"
                    onclick={() => handleUnset(entry)}
                    title="Mark inactive. The value stays securely in your OS keychain but readers won't see it. Use to rotate tokens — pause an old one while validating a new one."
                    disabled={busy}
                  >
                    Unset
                  </button>
                {/if}
                <!-- v0.3.0: Remove deletes the KEYCHAIN entry and the
                     launcher's row. It cannot delete a file in
                     $VCT_SECRETS_DIR — that file is the user's, written by
                     `vct set`. So a row that exists ONLY because of such a
                     file gets no Remove button: offering one would claim a
                     removal that never happens, and the key would keep
                     resolving afterwards. -->
                {#if entry.has_launcher_row}
                  <button
                    class="btn-3d btn-3d-ghost btn-3d-sm danger"
                    onclick={() => (removeConfirm = entry)}
                    title="Drop this entry from the registry entirely (forgets the entry exists, deletes from keychain)."
                    disabled={busy}
                  >
                    Remove
                  </button>
                {:else}
                  <span
                    class="badge-hint"
                    title={`This entry exists only as a file${entry.file_store_path ? ` at ${entry.file_store_path}` : ''}, which the launcher does not own and will not delete. Remove it with 'vct revoke' if you want it gone.`}
                  >
                    file-store only
                  </span>
                {/if}
              {/if}
            </div>
          </div>
        {/each}
      </div>
    {/if}
  {/snippet}

  <!-- Three steps as a left menu (approved GUI mockup, pattern A, shared
       SectionLayout; the selection lives in ?section=). -->
  {#snippet section(id: string)}
  {#if id === 'keys'}
    <!-- Host of the add/edit drawer on narrow windows (DetailsDrawer is
         absolutely placed). -->
    <div class="sp-body" class:sp-body-wide={wide}>
    <div class="keys-toolbar">
      <span class="keys-intro">
        {pageScope === 'project' ? `Keys that only ${projectName} can use.` : 'Keys that every project can use.'}
      </span>
      <span class="sp-spacer"></span>
      <input
        type="search"
        class="form-input form-input-sm keys-filter"
        placeholder="Filter keys"
        aria-label="Filter keys by name"
        bind:value={keyFilter}
        autocomplete="off"
      />
      <button
        type="button"
        class="btn-3d btn-3d-primary btn-3d-sm"
        onclick={openAdd}
      >
        + Add secret for {scopeSubject(pageScope, projectName)}
      </button>
    </div>

    {#if pageScope === 'project'}
    <!-- Collapsed so the key list starts right under the toolbar. VCO writes
         no value into the project (v0.2.73): a key is read when needed. -->
    <details class="sp-why">
      <summary>How are they used?</summary>
    <p class="scope-desc">
        Read by modules and scripts working in {projectName} at the moment they need the key,
        through the launcher's background service or <code>vct_secrets_resolve</code>.
        No other project sees it unless you allow it under Cross-project access.
    </p>
    </details>
    {/if}

    <div class="keys-cols" class:keys-cols-wide={wide && drawerOpen}>
    <div class="keys-list-col">
    {#if loadState === 'failed'}
      <div class="empty" role="alert">
        <p class="empty-text">The saved keys could not be read, so this list may be incomplete.</p>
        <button type="button" class="btn-3d btn-3d-ghost btn-3d-sm" onclick={loadKeys}>Try again</button>
      </div>
    {/if}
    {#if pageScope === 'project'}
      {@render keyList(shownEntries, visibleEntries.length, `No keys only for ${projectName} yet.`)}
      <p class="from-all" data-testid="keys-from-all">
        <span>{fromAllLine}</span>
        <button type="button" class="btn-3d btn-3d-ghost btn-3d-sm" onclick={() => showScope('all')}>See them</button>
      </p>
    {:else}
      {#each ALL_PROJECTS_SCOPES as s (s.id)}
        <section class="all-group" aria-labelledby={`secrets-${s.id}-title`}>
          <h4 class="all-group-title" id={`secrets-${s.id}-title`}>{s.label}</h4>
          <p class="all-group-text">{s.sentence}</p>
          {@render keyList(
            shownEntries.filter((e) => e.scope === s.id),
            visibleEntries.filter((e) => e.scope === s.id).length,
            s.id === 'shared' ? 'No shared keys yet.' : 'No global keys yet.',
          )}
        </section>
      {/each}
      {#if !readerId && !$projects.loading}
        <p class="all-group-text">Keys saved earlier are listed here once a project is registered.</p>
      {/if}
    {/if}
    </div>
    {#if wide && drawerOpen}
      <!-- Only while adding / editing: the list keeps the full width the
           rest of the time. -->
      <aside class="sp-form-col" aria-label={adding ? 'Add secret' : `Edit secret ${editingEntry?.key ?? ''}`}>
        <button
          type="button"
          class="row-action sp-form-close"
          aria-label="Close the form"
          title="Close (Esc)"
          onclick={closeDrawer}
        >✕</button>
        {@render editorForm()}
      </aside>
    {/if}
    </div>

    {#if !wide}
      <DetailsDrawer
        open={drawerOpen}
        label={adding ? 'Add secret' : `Edit secret ${editingEntry?.key ?? ''}`}
        contentKey={adding ? '__add__' : editingKey}
        closeOnEscape={!removeConfirm}
        onClose={closeDrawer}
      >
        {@render editorForm()}
      </DetailsDrawer>
    {/if}
    </div>
  {:else if id === 'cross'}
    <!-- Cross-project grants: per-project secrets are private to the
         owning project unless explicitly granted to another project. -->
    {#if pageScope === 'all'}
      <div class="empty">
        <p class="empty-text">
          Every project can already use the keys saved for all projects. This access is about the keys of one project.
          {#if !project}Select a project in the top bar to see its own.{/if}
        </p>
        {#if project}
          <button type="button" class="btn-3d btn-3d-ghost btn-3d-sm" onclick={() => showScope('project')}>
            Show {projectName}
          </button>
        {/if}
      </div>
    {:else}
      <div class="grants-section">
        <h4 class="add-title">Cross-project access</h4>
        <details class="sp-why">
          <summary>Why?</summary>
          <p class="grants-desc">
            A per-project secret is visible only to the owning project. Grant a
            specific KEY to another project so a module running there can read it.
          </p>
        </details>

        {#if grantsError}
          <div class="msg msg-error">{grantsError}</div>
        {/if}

        <!-- Grants this project issued (as owner). -->
        {#if grantsLoading}
          <p class="grants-hint">Loading grants…</p>
        {:else if !grantsLoaded}
          <!-- The error above says it; "none granted" would be a guess. -->
        {:else if grants.issued.length === 0}
          <p class="grants-hint">No secrets granted to other projects yet.</p>
        {:else}
          <div class="grants-list">
            {#each grants.issued as g (`${g.key}::${g.grantee_project_id}`)}
              {@const paused = grantPaused[grantPauseKey(g.key, g.grantee_project_id)] === true}
              <div class="grant-row" class:grant-row-paused={paused}>
                <div class="grant-info">
                  <span class="grant-key mono">{g.key}</span>
                  <span class="grant-arrow">→</span>
                  <span class="grant-grantee">{projectLabel(g.grantee_project_id)}</span>
                  {#if paused}
                    <span class="grant-paused-badge">paused</span>
                  {/if}
                  {#if g.note}
                    <span class="grant-note">{g.note}</span>
                  {/if}
                </div>
                <div class="grant-actions">
                  <button
                    class="btn-3d btn-3d-ghost btn-3d-sm"
                    onclick={() => handleTogglePause(g)}
                    disabled={grantBusy}
                    title={paused
                      ? 'Resume: let the grantee read this secret again'
                      : 'Pause: block the grantee from reading this secret without revoking the grant'}
                  >
                    {paused ? 'Resume' : 'Pause'}
                  </button>
                  <button
                    class="btn-3d btn-3d-ghost btn-3d-sm"
                    onclick={() => handleRevokeGrant(g)}
                    disabled={grantBusy}
                    title="Revoke this grant"
                  >
                    Revoke
                  </button>
                </div>
              </div>
            {/each}
          </div>
        {/if}

        <!-- Grants this project received (as grantee) — read-only; revoke
             is the owner's action, done from the owner's tab. -->
        {#if grants.received.length > 0}
          <p class="grants-hint grants-received-hint">Granted to this project:</p>
          <div class="grants-list">
            {#each grants.received as g (`${g.key}::${g.owner_project_id}`)}
              {@const paused = grantPaused[grantPauseKey(g.key, g.grantee_project_id)] === true}
              <div class="grant-row grant-row-received" class:grant-row-paused={paused}>
                <div class="grant-info">
                  <span class="grant-grantee">{projectLabel(g.owner_project_id)}</span>
                  <span class="grant-arrow">→</span>
                  <span class="grant-key mono">{g.key}</span>
                  {#if paused}
                    <span class="grant-paused-badge" title="The owner paused this grant — reads will fail with key_not_active until they resume it">paused</span>
                  {/if}
                  {#if g.note}
                    <span class="grant-note">{g.note}</span>
                  {/if}
                </div>
              </div>
            {/each}
          </div>
        {/if}

        <!-- Grant form. -->
        <div class="grant-form">
          <input
            type="text"
            class="form-input form-input-sm mono"
            placeholder="KEY to grant"
            bind:value={grantKey}
            autocomplete="off"
          />
          <select
            class="form-input form-input-sm"
            bind:value={grantGranteeId}
          >
            <option value={null}>— grant to project —</option>
            {#each allProjects.filter((p) => p.id !== projectId) as p (p.id)}
              <option value={p.id}>{p.name}</option>
            {/each}
          </select>
          <input
            type="text"
            class="form-input form-input-sm"
            placeholder="note (optional)"
            bind:value={grantNote}
            autocomplete="off"
          />
          <button
            class="btn-3d btn-3d-primary btn-3d-sm"
            onclick={handleGrant}
            disabled={grantBusy || !projectId}
          >
            Grant
          </button>
        </div>
      </div>
    {/if}
  {:else if id === 'about'}
    <!-- Formerly the intro box above the panel on the Secrets page. -->
    <h3 class="section-title">How secrets are stored</h3>
    <p class="section-desc">
      Keychain entries used across your projects. Values live in the OS keychain
      (macOS Keychain Access, Windows Credential Manager, libsecret on Linux), never
      in plain files. A key belongs to one project, or to all of them.
    </p>
    <ul class="section-desc about-scopes">
      <li><strong>This project</strong>: only the project selected in the top bar can use it.</li>
      {#each ALL_PROJECTS_SCOPES as s (s.id)}
        <li><strong>{s.label}</strong>: {s.sentence}</li>
      {/each}
    </ul>
    <button type="button" class="sp-link" onclick={() => (sectionSel = 'import')}>
      Import existing secrets from <code>~/.vct-secrets/</code> →
    </button>
  {:else if id === 'providers'}
    <!-- v0.2.103 (plan item 12): which model providers the keys reach and
         when the per-project model guidance last followed them; formerly a
         box above the panel on the Secrets page. -->
    <ModelGuidanceStatus />
  {:else}
    <!-- One-shot import; also where /preferences/secrets/import lands. -->
    <details class="why sp-import-why">
      <summary>What does importing do?</summary>
      <p class="section-desc">
        One-shot migration from the on-disk <code>~/.vct-secrets/shared/</code> store
        and project <code>.env</code> files into the launcher's OS keychain. After
        import the original files are left untouched: delete them yourself once you
        have checked the keychain entries work.
      </p>
      <p class="section-desc">
        Privacy note: the launcher never reads secret values into the UI; only keys
        and source paths are shown. Imports happen entirely in the backend.
      </p>
    </details>
    <p class="section-desc">
      <strong>Imported keys are saved as Shared: every project can use them.</strong>
      To keep a key for one project only, add it by hand under Keys.
    </p>
    <SecretsImportPanel />
  {/if}
  {/snippet}

  <SectionLayout
    groups={sectionGroups}
    label="Secrets sections"
    bind:selected={sectionSel}
    {menuTop}
    {section}
  />

  {#if sState.error}
    <div class="msg msg-error">{sState.error}</div>
  {/if}

  <!-- Confirm modal: Remove is destructive (drops the registry entry,
       requires re-add). Unset is the non-destructive alternative when
       the user just wants to clear the current value. -->
  {#if removeConfirm}
    <div
      class="confirm-overlay"
      role="button"
      tabindex="-1"
      onclick={() => (removeConfirm = null)}
      onkeydown={(e) => { if (e.key === 'Escape') { e.preventDefault(); removeConfirm = null; } }}
    >
      <div
        class="confirm-card"
        role="dialog"
        aria-modal="true"
        aria-labelledby="remove-title"
        tabindex="-1"
        onclick={(e) => e.stopPropagation()}
        onkeydown={(e) => e.stopPropagation()}
      >
        <h4 id="remove-title" class="confirm-title">Remove secret entry?</h4>
        <p class="confirm-body">
          Remove the entry for <code>{removeConfirm.key}</code>? This forgets the
          entry exists; you'll need to re-add it.
        </p>
        <p class="confirm-hint">
          Use <strong>Unset</strong> instead if you just want to clear the current value
          (the entry stays visible so you can re-set it).
        </p>
        <!-- v0.3.0: never let Remove imply more than it does. It deletes
             the keychain entry + the launcher row; the tier-2 file is the
             user's and is left alone, so the key KEEPS RESOLVING for vct /
             agent_secrets.get / vct_secrets_resolve.sh afterwards. Saying
             so here is the difference between an informed choice and a
             surprise. -->
        {#if removeConfirm.file_store === 'present'}
          <p class="confirm-hint">
            <strong>A file-store copy will survive this.</strong>
            <code>{removeConfirm.file_store_path ?? removeConfirm.key}</code>
            is not touched by Remove, so <code>{removeConfirm.key}</code> will
            still resolve for <code>vct</code>, <code>agent_secrets.get</code> and
            <code>vct_secrets_resolve.sh</code>. Delete it yourself if you want the
            key fully gone.
          </p>
        {:else if removeConfirm.shared_file_store === 'present'}
          <!-- The SECOND survivor. Remove leaves `shared/<key>` in place
               too, and for a per-project row that file is exactly what
               keeps answering afterwards. Saying only "the keychain entry
               is gone" would let the user believe the key stopped
               resolving. -->
          <p class="confirm-hint">
            <strong>A shared file-store copy will keep resolving.</strong>
            <code>{removeConfirm.shared_file_store_path ?? removeConfirm.key}</code>
            is the next place <code>vct</code>, <code>agent_secrets.get</code> and
            <code>vct_secrets_resolve.sh</code> look, so <code>{removeConfirm.key}</code>
            still resolves for this project after Remove. It is shared with every
            other project — delete it only if you mean to break them too.
          </p>
        {:else if removeConfirm.file_store === 'unknown' || removeConfirm.shared_file_store === 'unknown'}
          <p class="confirm-hint">
            The file store could not be read, so it is not known whether a
            copy of <code>{removeConfirm.key}</code> survives there. Remove
            only affects the OS keychain and the launcher's own record.
          </p>
        {/if}
        {#if sState.error}
          <!-- P2-M4: a failed Remove used to only reach the panel-level
               .msg-error banner, which renders BEHIND this overlay
               (z-index: 1000) — the user saw nothing happen and had to
               Cancel to discover why. Render it inside the card instead
               so it's visible while the modal stays open for a retry. -->
          <p class="confirm-error">{sState.error}</p>
        {/if}
        <div class="confirm-actions">
          <button
            class="btn-3d btn-3d-ghost btn-3d-sm"
            onclick={() => (removeConfirm = null)}
            disabled={busy}
          >
            Cancel
          </button>
          <button
            class="btn-3d btn-3d-primary btn-3d-sm danger"
            onclick={handleRemoveConfirmed}
            disabled={busy}
          >
            Remove
          </button>
        </div>
      </div>
    </div>
  {/if}
</div>

<style>
  .sp-link {
    padding: 0;
    border: none;
    background: none;
    color: var(--color-teal);
    font: inherit;
    font-size: 12.5px;
    cursor: pointer;
  }
  .sp-link:hover { text-decoration: underline; }
  .sp-link code {
    background: rgba(255, 255, 255, 0.06);
    padding: 1px 4px;
    border-radius: 3px;
    font-size: 11px;
  }
  .sp-import-why { margin-bottom: 10px; }
  .sp-top {
    text-align: center;
    padding: 4px 4px 2px;
  }
  .sp-mascot {
    width: 88px;
    height: 88px;
    margin: 0 auto 8px;
    border-radius: 50%;
    overflow: hidden;
    border: 3px solid #e8b923;
    box-shadow: 0 0 18px rgba(232, 185, 35, 0.3);
  }
  .sp-mascot img {
    width: 100%;
    height: 100%;
    object-fit: cover;
    display: block;
  }
  .secrets-panel {
    display: flex;
    flex-direction: column;
    gap: 4px;
  }

  /* Wide windows: break out of the page's narrow column (~830 px) to
   * min(1400px, viewport - 64px), centred. The parent column is centred
   * on the page, so a negative margin of half the difference centres the
   * panel on the viewport. Margin-based on purpose: a `transform` would
   * make this element the containing block of the position:fixed Remove
   * confirmation overlay below. `.main-content` is overflow-x: hidden, and
   * the width leaves 32 px a side, so the window never scrolls sideways. */
  .secrets-panel.wide {
    --sp-w: min(1400px, calc(100vw - 64px));
    width: var(--sp-w);
    max-width: none;
    margin-left: calc((100% - var(--sp-w)) / 2);
    box-sizing: border-box;
    /* Opaque, so the narrow parent card's side borders do not show
       through where the panel overhangs it. */
    background: var(--color-bg);
    border-radius: 12px;
  }

  .section-title {
    font-size: 15px;
    font-weight: 700;
    color: var(--color-text);
    margin-bottom: 4px;
  }

  .section-desc {
    font-size: 11.5px;
    color: var(--color-mid);
    margin-bottom: 6px;
  }

  .scope-desc {
    font-size: 11px;
    color: var(--color-muted);
    margin: 4px 0 0;
    font-style: italic;
  }

  /* Subagent G (2026-05-08): inline `<code>` for the env-var hint in
   * the per-project scope description. Mono so it's visually distinct
   * from prose, matches the entry-key + entry-preview mono treatment
   * elsewhere in this panel. */
  .scope-desc code {
    font-family: 'JetBrains Mono', 'Fira Code', monospace;
    font-size: 10px;
    background: rgba(255, 255, 255, 0.06);
    padding: 1px 5px;
    border-radius: 3px;
    color: var(--color-text);
    font-style: normal;
  }

  .empty {
    padding: 18px;
    background: rgba(255, 255, 255, 0.02);
    border: 1px dashed rgba(255, 255, 255, 0.06);
    border-radius: 10px;
    text-align: center;
    margin-bottom: 16px;
  }

  .empty-text {
    font-size: 12px;
    color: var(--color-mid);
  }

  .entries-list {
    display: flex;
    flex-direction: column;
    background: rgba(255, 255, 255, 0.02);
    border: 1px solid rgba(255, 255, 255, 0.06);
    border-radius: 10px;
    margin-bottom: 18px;
    overflow: hidden;
  }

  /* One line per key: name, badges, scope, actions. */
  .entry-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 5px 10px;
    min-height: 38px;
    border-bottom: 1px solid rgba(255, 255, 255, 0.04);
  }
  .entry-row:last-child {
    border-bottom: none;
  }

  .entry-info {
    display: grid;
    grid-template-columns: minmax(110px, 200px) minmax(0, 1fr) auto;
    align-items: center;
    gap: 10px;
    flex: 1;
    min-width: 0;
  }

  .entry-key {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-size: 12px;
    font-weight: 600;
    color: var(--color-text);
  }

  .entry-meta {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
    flex: 1 1 auto;
    min-width: 0;
  }

  .entry-scope {
    flex: none;
    font-size: 10.5px;
    color: var(--color-muted);
    white-space: nowrap;
  }

  .entry-preview {
    font-size: 11px;
    color: var(--color-muted);
  }

  .badge {
    font-size: 10px;
    font-weight: 700;
    padding: 1px 8px;
    border-radius: 999px;
    text-transform: uppercase;
    letter-spacing: 0.5px;
  }

  .badge-set {
    color: var(--color-teal);
    background: rgba(0, 191, 166, 0.12);
  }

  /* Inactive (Lifecycle B): value is paused in keychain. Amber so it's
   * visually distinct from "set" (teal) and "not set" (grey) — readers
   * are gated, but the saved value still exists. */
  .badge-inactive {
    color: #ffc800;
    background: rgba(255, 200, 0, 0.12);
  }

  .badge-unset {
    color: var(--color-muted);
    background: rgba(255, 255, 255, 0.04);
  }

  /* v0.3.0: the value RESOLVES, but from the tier-2 file store rather
   * than the OS keychain. Purple (the brand's secondary accent) so it
   * reads as "live, but not from here" — clearly distinct from the teal
   * "set" (keychain, launcher-managed) without borrowing the amber the
   * panel already uses for "needs attention". */
  .badge-file-store {
    color: var(--color-purple, #7b5fff);
    background: rgba(123, 95, 255, 0.14);
    border: 1px solid rgba(123, 95, 255, 0.32);
    text-transform: none;
    letter-spacing: 0.2px;
    cursor: help;
  }

  /* v0.3.0: a store could not be read. Deliberately NOT styled like
   * "not set" — the whole point of the state is that we do not know. */
  /* The shared fall-through leg — same teal family as .badge-file-store
     (both mean "this resolves"), one step dimmer so the two never read as
     the same fact. */
  .badge-shared-file-store {
    background: rgba(0, 191, 166, 0.10);
    color: #6fd3c6;
    border: 1px solid rgba(0, 191, 166, 0.22);
  }

  .badge-unknown {
    color: #ffb300;
    background: rgba(255, 179, 0, 0.1);
    border: 1px dashed rgba(255, 179, 0, 0.45);
    cursor: help;
  }

  /* v0.3.0: the shared tier is switched off for the project being viewed.
   * Muted like "not set" — because nothing resolves here — but outlined,
   * because unlike "not set" the value exists and one checkbox restores
   * it. It must not borrow the teal of the states that mean "this
   * resolves", nor the amber of "needs attention": nothing is wrong. */
  .badge-shared-opted-out {
    color: var(--color-muted);
    background: rgba(255, 255, 255, 0.04);
    border: 1px solid rgba(255, 255, 255, 0.18);
    text-transform: none;
    letter-spacing: 0.2px;
    cursor: help;
  }

  /* 0.2.x backlog #3: shared-tab key-collision badges.
   * Two visual variants depending on whether the row's value wins or is
   * shadowed at runtime. Both share the warning-amber palette so the
   * collision reads at a glance, but the winner gets a slightly stronger
   * border to communicate "this one is live" vs. the loser's "this one
   * is being overridden". The amber matches the existing inactive-state
   * badge so the user already associates it with "needs attention". */
  .badge-shadow-winner {
    color: #ffc800;
    background: rgba(255, 200, 0, 0.16);
    border: 1px solid rgba(255, 200, 0, 0.4);
    cursor: help;
  }

  .badge-shadow-loser {
    color: #ffb300;
    background: rgba(255, 200, 0, 0.08);
    border: 1px solid rgba(255, 200, 0, 0.2);
    text-transform: none;
    letter-spacing: 0.2px;
    cursor: help;
    /* De-emphasise relative to the winner — the user can still see the
     * row but the visual weight tells them "not the live value". */
    opacity: 0.95;
  }

  /* Subtle de-emphasis on inactive rows so the lifecycle state reads at
   * a glance. Buttons themselves stay full-opacity — the action is
   * still available, the row is just paused. */
  .row-inactive .entry-key {
    color: var(--color-mid);
  }

  .badge-hint {
    font-size: 10px;
    color: var(--color-pink);
    text-transform: uppercase;
    letter-spacing: 0.5px;
  }

  .entry-actions {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-shrink: 0;
  }
  /* Compact row buttons, so a typical list fits without scrolling. */
  .entry-actions .btn-3d-sm {
    padding: 4px 11px;
    font-size: 11.5px;
    border-radius: 8px;
  }

  .row-action {
    width: 28px;
    height: 28px;
    display: flex;
    align-items: center;
    justify-content: center;
    background: none;
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 8px;
    cursor: pointer;
    font-size: 12px;
  }

  .add-form {
    margin-top: 8px;
    padding: 14px;
    background: rgba(255, 255, 255, 0.02);
    border: 1px solid rgba(255, 255, 255, 0.06);
    border-radius: 10px;
  }

  .add-title {
    font-size: 12px;
    font-weight: 700;
    color: var(--color-mid);
    text-transform: uppercase;
    letter-spacing: 0.5px;
    margin-bottom: 10px;
  }

  /* Cross-project grants subsection. */
  .grants-section {
    margin-top: 12px;
    padding: 14px;
    background: rgba(123, 95, 255, 0.04);
    border: 1px solid rgba(123, 95, 255, 0.12);
    border-radius: 10px;
  }

  .grants-desc {
    font-size: 11px;
    color: var(--color-muted);
    margin-bottom: 10px;
  }

  .grants-hint {
    font-size: 11px;
    color: var(--color-muted);
    font-style: italic;
    margin: 6px 0;
  }

  .grants-received-hint {
    margin-top: 12px;
    font-style: normal;
    font-weight: 600;
    color: var(--color-mid);
  }

  .grants-list {
    display: flex;
    flex-direction: column;
    gap: 4px;
  }

  .grant-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 6px 8px;
    background: rgba(255, 255, 255, 0.03);
    border-radius: 6px;
  }

  .grant-row-received {
    background: rgba(255, 255, 255, 0.015);
  }

  .grant-info {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
    min-width: 0;
  }

  .grant-key {
    color: var(--color-text);
    font-size: 11px;
  }

  .grant-arrow {
    color: var(--color-muted);
  }

  .grant-grantee {
    color: var(--color-purple);
    font-size: 11px;
    font-weight: 600;
  }

  .grant-note {
    color: var(--color-muted);
    font-size: 10px;
    font-style: italic;
  }

  .grant-actions {
    display: flex;
    gap: 4px;
    flex-shrink: 0;
  }

  .grant-paused-badge {
    font-size: 9px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.5px;
    color: #fbbf24;
    background: rgba(245, 158, 11, 0.16);
    padding: 1px 5px;
    border-radius: 3px;
  }

  .grant-row-paused .grant-key,
  .grant-row-paused .grant-grantee {
    opacity: 0.55;
  }

  .grant-form {
    display: flex;
    gap: 6px;
    margin-top: 12px;
    align-items: center;
    flex-wrap: wrap;
  }

  .grant-form .form-input {
    width: auto;
    flex: 1 1 120px;
  }

  .add-row {
    display: flex;
    gap: 6px;
    margin-bottom: 6px;
    align-items: center;
  }

  /* v0.2.102 (OD-4 refinement): the "VCO OpenAI key" suggested-key row in
     the per-project add form. A chip-shaped button + one hint line. */
  .key-suggest {
    flex-wrap: wrap;
  }
  .chip {
    padding: 3px 10px;
    border-radius: 999px;
    border: 1px solid rgba(0, 191, 166, 0.4);
    background: rgba(0, 191, 166, 0.12);
    color: var(--color-teal, #00bfa6);
    font-size: 11px;
    font-weight: 600;
    cursor: pointer;
  }
  .chip:hover:not(:disabled) {
    background: rgba(0, 191, 166, 0.22);
  }
  .chip:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }
  .key-suggest-hint {
    font-size: 11px;
    color: #94a3b8;
    line-height: 1.5;
  }
  .key-suggest-hint code {
    font-family: 'JetBrains Mono', 'Fira Code', monospace;
    background: rgba(255, 255, 255, 0.06);
    padding: 1px 4px;
    border-radius: 3px;
  }

  .form-input {
    width: 100%;
    padding: 8px 10px;
    background: rgba(255, 255, 255, 0.06);
    border: 1px solid rgba(255, 255, 255, 0.1);
    border-radius: 8px;
    color: var(--color-text);
    font-size: 12px;
    font-family: inherit;
    outline: none;
  }

  .form-input.mono {
    font-family: 'JetBrains Mono', 'Fira Code', monospace;
    font-size: 11px;
  }

  .form-input.form-input-sm {
    font-size: 11px;
  }

  .form-input:focus {
    border-color: rgba(0, 191, 166, 0.5);
  }

  /* Project-picker dropdown: the global app.css rule sets `color-scheme:
   * dark` on :root so WebKitGTK paints the popup in dark mode (Bug 1).
   * We layer explicit colors here as defence in depth — any browser /
   * webview that ignores `color-scheme` for whatever reason still gets
   * a legible control. The `option` rule is critical on Chromium /
   * WebView2 where the popup honors per-option styling.
   * MDN: https://developer.mozilla.org/en-US/docs/Web/HTML/Element/select#styling_with_css */
  select.form-input {
    cursor: pointer;
    background: rgba(255, 255, 255, 0.06);
    color: var(--color-text);
    /* color-scheme on the element itself reinforces the :root rule for
     * environments where the user-agent only consults the nearest
     * ancestor (rare, but cheap insurance). */
    color-scheme: dark;
  }

  select.form-input option {
    background: var(--color-bg2);
    color: var(--color-text);
  }

  .sensitive-toggle {
    display: flex;
    align-items: center;
    gap: 6px;
    font-size: 11px;
    color: var(--color-mid);
    white-space: nowrap;
  }

  .sensitive-toggle input {
    accent-color: var(--color-teal);
  }

  /* Tooltip-bearing question mark next to the Sensitive label. We use a
   * native `title` attribute (rendered as the OS tooltip by every
   * webview) rather than a custom popover — keeps the bundle small and
   * matches the rest of the panel's tooltip pattern. */
  .help-icon {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 14px;
    height: 14px;
    border-radius: 50%;
    background: rgba(255, 255, 255, 0.08);
    color: var(--color-mid);
    font-size: 9px;
    font-weight: 700;
    cursor: help;
    user-select: none;
  }
  .help-icon:hover {
    background: rgba(0, 191, 166, 0.2);
    color: var(--color-teal);
  }

  .msg {
    margin-top: 10px;
    padding: 8px 12px;
    border-radius: 8px;
    font-size: 12px;
  }

  .msg-error {
    background: rgba(255, 79, 160, 0.1);
    border: 1px solid rgba(255, 79, 160, 0.25);
    color: var(--color-pink);
  }

  .msg-warning {
    background: rgba(255, 200, 0, 0.08);
    border: 1px solid rgba(255, 200, 0, 0.2);
    color: #ffc800;
    margin-bottom: 12px;
  }

  .danger {
    color: var(--color-pink);
  }
  .danger:hover {
    border-color: var(--color-pink) !important;
  }

  .mono {
    font-family: 'JetBrains Mono', 'Fira Code', monospace;
  }

  /* Confirm modal for destructive Remove */
  .confirm-overlay {
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.55);
    display: flex;
    align-items: center;
    justify-content: center;
    z-index: 1000;
    padding: 16px;
    border: none;
  }

  .confirm-card {
    max-width: 420px;
    width: 100%;
    padding: 18px;
    background: rgba(20, 22, 28, 0.98);
    border: 1px solid rgba(255, 255, 255, 0.1);
    border-radius: 12px;
    box-shadow: 0 8px 32px rgba(0, 0, 0, 0.4);
  }

  .confirm-title {
    font-size: 14px;
    font-weight: 700;
    color: var(--color-text);
    margin-bottom: 8px;
  }

  .confirm-body {
    font-size: 12px;
    color: var(--color-mid);
    margin-bottom: 8px;
  }

  .confirm-body code {
    background: rgba(255, 255, 255, 0.06);
    padding: 1px 4px;
    border-radius: 3px;
    font-family: 'JetBrains Mono', 'Fira Code', monospace;
    font-size: 11px;
  }

  .confirm-hint {
    font-size: 11px;
    color: var(--color-muted);
    margin-bottom: 14px;
  }

  .confirm-hint strong {
    color: var(--color-teal);
  }

  .confirm-error {
    font-size: 12px;
    color: var(--color-pink);
    background: rgba(255, 79, 160, 0.1);
    border: 1px solid rgba(255, 79, 160, 0.25);
    border-radius: 8px;
    padding: 8px 12px;
    margin-bottom: 14px;
  }

  .confirm-actions {
    display: flex;
    justify-content: flex-end;
    gap: 8px;
  }

  /* ── Keys toolbar, list | form columns, drawer (approved GUI mockup,
   *    2026-12-04) ── */
  .sp-body {
    position: relative;
    min-height: 460px;
  }
  /* Wide: the form is a column, no absolutely placed drawer to host. */
  .sp-body.sp-body-wide {
    min-height: 0;
  }
  .keys-cols-wide {
    display: grid;
    grid-template-columns: minmax(0, 1fr) 320px;
    gap: 14px;
    align-items: start;
  }
  .keys-list-col {
    min-width: 0;
    container-type: inline-size;
  }
  /* A narrow list (the form column open on a ~1280 px window, or the
   * narrow layout): name above the badges, and the scope label dropped
   * (every row on screen is the same scope as the toggle above). */
  @container (max-width: 780px) {
    .entry-info {
      grid-template-columns: minmax(0, 1fr);
      gap: 2px;
    }
    .entry-scope {
      display: none;
    }
  }
  .keys-list-col .entries-list,
  .keys-list-col .empty {
    margin-bottom: 0;
  }
  .sp-form-col {
    position: sticky;
    top: 12px;
    padding: 16px;
    border: 1px solid var(--color-border);
    border-radius: 10px;
    background: var(--color-bg3);
  }
  .sp-form-close {
    position: absolute;
    top: 10px;
    right: 10px;
    color: var(--color-text);
  }
  .sp-why {
    margin: 0 0 8px;
  }
  .sp-why summary {
    width: fit-content;
    cursor: pointer;
    font-size: 11.5px;
    color: var(--color-teal);
  }
  .sp-why summary:focus-visible {
    outline: 2px solid var(--color-teal);
    outline-offset: 2px;
  }
  .keys-toolbar {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 10px;
    margin-bottom: 8px;
  }
  .keys-intro {
    min-width: 0;
    font-size: 12.5px;
    color: var(--color-mid);
    overflow-wrap: anywhere;
  }
  .sp-head {
    display: flex;
    flex-direction: column;
    gap: 10px;
    padding: 4px 4px 12px;
  }
  .sp-dropped {
    margin-top: 0;
  }
  .from-all {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 10px;
    margin: 12px 0 0;
    font-size: 12.5px;
    color: var(--color-mid);
    overflow-wrap: anywhere;
  }
  .all-group + .all-group {
    margin-top: 18px;
  }
  .all-group-title {
    margin: 0 0 2px;
    font-size: 13px;
    font-weight: 700;
    color: var(--color-text);
  }
  .all-group-text {
    margin: 0 0 8px;
    font-size: 12px;
    color: var(--color-mid);
  }
  .about-scopes {
    padding-left: 18px;
  }
  .save-in {
    display: flex;
    flex-direction: column;
    gap: 6px;
    margin: 0;
    padding: 0;
    border: none;
    min-width: 0;
  }
  .save-in-opt {
    display: flex;
    align-items: flex-start;
    gap: 8px;
    font-size: 12px;
    color: var(--color-text);
    cursor: pointer;
  }
  .save-in-opt input {
    margin-top: 2px;
    accent-color: var(--color-teal);
  }
  .save-in-text {
    color: var(--color-mid);
  }
  .sp-spacer {
    flex: 1;
  }
  .keys-filter {
    width: 180px;
  }
  .row-editing {
    background: rgba(0, 191, 166, 0.06);
    box-shadow: inset 3px 0 0 var(--color-teal);
  }
  .drawer-form {
    margin-top: 0;
    padding: 0;
    background: none;
    border: none;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .drawer-title {
    margin: 2px 44px 0 0;
    font-size: 17px;
    font-weight: 700;
    color: var(--color-text);
  }
  .drawer-sub {
    margin: 0 0 6px;
    font-size: 12px;
    color: var(--color-mid);
  }
  .drawer-label {
    font-size: 11.5px;
    color: var(--color-mid);
    margin-top: 4px;
  }
  .drawer-form .add-row {
    flex-wrap: wrap;
  }
  /* Field and its small companion (eye toggle) share a line. */
  .drawer-form .add-row .form-input {
    flex: 1 1 160px;
    width: auto;
    min-width: 0;
  }
  .drawer-actions {
    display: flex;
    gap: 8px;
    margin-top: 6px;
  }
  .drawer-note {
    margin: 8px 0 0;
    padding: 8px 10px;
    font-size: 11.5px;
    color: #cfe3ff;
    background: rgba(79, 168, 255, 0.08);
    border: 1px solid rgba(79, 168, 255, 0.3);
    border-radius: 8px;
  }
</style>
