# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.91 WP-B — the deferral-registry COMPLETENESS gate.

Three hard invariants, all source-scanned so they hold for code nobody
remembered to think about:

1. **Every emitted condition_id is registered.** A cid shipping without a
   declared class/owner/clear mechanism is exactly how the ledger silted up:
   nothing could enumerate the conditions, so nothing could notice a new one
   arriving with no lifecycle. This is a HARD failure — no warn-only grace
   period (zero-deferral rule).

2. **No raw `DeferralReport.read/add_entry/write` triplet outside the emitter
   home.** v0.2.83 WP-B1 routed every writer through the locked emitter; ONE
   shipped writer (`sync_knowledge_graph.py`) still bypassed it until v0.2.91,
   and it was the worst possible one — a subprocess writing while install.py's
   own finalize was live. This scan is what stops it coming back.

3. **Every declared `probe:py:<name>` resolves to a real callable.** A registered
   cid whose documented clear protocol does not exist is the
   "documented-protocol-never-implemented" failure class (v0.2.54 Track D found
   two; v0.2.90 still shipped two more). Here it is a test failure.

Plus a MIGRATION PIN: the registry-derived install-ownership set must be a
strict superset of the hand-written v0.2.90 one, with only the deliberate
v0.2.91 additions. That is what proves the constants moved without losing an
id — the failure mode that would silently disable self-clearing for whatever
got dropped.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

from tests.common.rust_source import cfg_test_line_numbers

REPO_ROOT = Path(__file__).resolve().parents[1]

# Directories the scan never walks: tests (fixtures deliberately use fake cids),
# build output, vendored deps.
_SKIP_DIR_PARTS = {
    ".git", ".venv", "venv", "node_modules", "target", "__pycache__",
    "tests", "dist", "build", ".mypy_cache", ".ruff_cache", ".claude",
}

# The emitter home modules. Their docstrings carry worked EXAMPLES using real
# cids, and (for deferral_report) the triplet is the implementation itself.
_EMITTER_HOME_FILES = {
    Path("vco_lib/deferral_report.py"),
    Path("vco_lib/deferral_emit.py"),
}

# Python emit shapes.
_PY_LITERAL = re.compile(
    r"""condition_id\s*=\s*(?P<f>f?)(?P<q>['"])(?P<val>[^'"]*)(?P=q)"""
)
_PY_NAME = re.compile(
    r"""condition_id\s*=\s*(?P<name>[A-Za-z_][A-Za-z0-9_.]*)\s*[,)]"""
)
_PY_CONST = re.compile(
    r"""^\s*(?P<name>[A-Z_][A-Z0-9_]*)\s*(?::\s*[^=\n]+)?=\s*(?P<q>['"])(?P<val>[^'"]*)(?P=q)""",
    re.M,
)

# Rust emit shapes.
_RS_LITERAL = re.compile(r"""condition_id\s*:\s*"(?P<val>[^"]*)"\s*,""")
_RS_NAME = re.compile(r"""condition_id\s*:\s*(?P<name>[A-Z_][A-Z0-9_]*)\s*,""")
_RS_CONST = re.compile(
    r"""const\s+(?P<name>[A-Z_][A-Z0-9_]*)\s*:\s*&(?:'static\s+)?str\s*=\s*"(?P<val>[^"]*)"\s*;"""
)
# `storage_ux::emit_deferral` takes the cid as its first positional argument.
_RS_EMIT_DEFERRAL = re.compile(r"""emit_deferral\(\s*\n?\s*"(?P<val>[^"]*)"\s*,""")
# `git_user_editable_merge` renders one deferral's Markdown by hand.
_RS_MD_SECTION = re.compile(
    r"""##\s+(?P<val>[a-z0-9_]+)\s+\((?:critical|warning|info)\)"""
)

# The v0.2.90 hand-written ownership set, verbatim from `install.py` at
# f97659a4. The migration must not lose any of these.
_V0290_OWNED_IDS = frozenset({
    "autostash_pop_conflict", "boot_service_path_repaired",
    "claude_settings_unparseable", "claude_settings_user_modified_preserved",
    "compose_overlay_ambiguous", "deprecated_mcp_removal_declined",
    "deprecated_mcp_removal_lock_failed", "deprecated_mcp_removal_quiet_skipped",
    "deprecated_mcp_removal_summary", "deprecated_mcp_removal_write_failed",
    "dual_ollama_detected", "env_secrets_hub_migration_failed",
    "env_secrets_hub_migration_partial", "env_secrets_retained_in_plaintext",
    "global_lean_ctx_hooks_detected", "kg_binding_self_heal_db_error",
    "kg_binding_self_healed", "launcher_binary_swap_failed_locked",
    "launcher_install_path_seed_unavailable", "launcher_restart_required",
    "legacy_shared_kg_class_present", "links_to_property_schema_drift",
    "mcp_registration_failed", "mcp_registration_no_venv",
    "mcp_registration_python_fallback", "multi_candidate_prefix_adopt",
    "ollama_mcp_deprecated", "orchestrator_root_kg_collection_locked",
    "orchestrator_self_user_modified_preserved",
    "orphan_orchestrator_development_collection", "podman_daemon_start_failed",
    "rebuild_pending_seed", "schema_drift_rebuild_required",
    "search_mcp_simplified", "searxng_removed_from_default_install",
    "stale_mcp_entry", "stale_mcp_json_restore_detected",
    "stale_mcp_json_shadow_quarantined", "stale_mcp_rewrite_declined",
    "stale_mcp_rewrite_quiet_skipped", "stale_mcp_rewrite_summary",
    "untracked_collision_divergent", "update_resume_required",
    "vct_hub_binary_unavailable", "weaviate_unreachable_at_update",
})

# Files that STILL carry the raw `DeferralReport.read/add_entry/write` triplet.
#
# EMPTY as of v0.2.91 wave-2 — every shipped writer now routes through
# `vco_lib.deferral_emit`.
#
# History (why the set exists rather than a flat "no offenders" assertion):
# the v0.2.83 census claimed exactly one bypass survived; the v0.2.91 scan
# found THREE — which is the point of having a scan instead of a census.
# WP-B closed `templates/scripts/sync_knowledge_graph.py` (the dangerous one:
# it writes as a subprocess while install.py's own finalize is live), and the
# wave-2 completion pass closed the last two:
#
#   * templates/scripts/analyze_code_graph.py
#     (`code_graph_no_embedding_backend` / `code_graph_code_backend_unreachable`)
#   * claude_mcp_servers/weaviate_mcp/server.py
#     (`gate_skipped_no_project_id`)
#
# The set may only SHRINK — see the test for the ratchet's two directions.
# With it empty, ANY file carrying the triplet is now a hard failure.
_KNOWN_UNLOCKED_WRITERS: frozenset = frozenset()


def _holds_shared_deferral_lock(text: str) -> bool:
    """True when this source PROVABLY takes the shared deferral file lock.

    Both signals are required and both are structural (an import plus a real
    call), so a passing mention in a comment or a docstring cannot buy an
    exemption. The lock path constant comes from the emitter home, which is
    what makes it the SAME lock ``deferral_emit.locked_report`` holds.
    """
    code = "\n".join(
        ln for ln in text.splitlines() if not ln.lstrip().startswith("#")
    )
    imports_lock_rel = re.search(
        r"from\s+vco_lib\.deferral_emit\s+import\s+[^\n]*\bLOCK_REL\b", code
    ) or re.search(r"\bdeferral_emit\.LOCK_REL\b", code)
    takes_lock = re.search(r"\bexclusive_file_lock\s*\(", code)
    return bool(imports_lock_rel and takes_lock)

_V0290_OWNED_PREFIXES = (
    "bundle_pin_drift_", "deprecated_mcp_", "kg_named_vector_slot_error_",
    "lowercase_codegraph_residual_",
    # v0.2.100 (WP-12): emitted since HIGH-1, registered now.
    "migrate_collections_partial_failure_", "schema_migration_failed_",
    "schema_migration_required_", "stale_unit_retired_",
)

# The record-class cids v0.2.91 DELIBERATELY promoted to install ownership so
# their one-shot records auto-expire on the next update instead of requiring a
# manual dismissal. Any OTHER addition must be justified in the same commit.
_V0291_OWNED_ADDITIONS = frozenset({
    "codegraph_binding_repaired",
    "hard_cut_performed",
    "kg_access_phantom_repaired",
    "launcher_binary_clobber_averted",
    # WP-D: the doctor phase runs at the END of every install/update run, so
    # its cid is re-detected exactly like any other install.py-emitted
    # condition — installing Node makes the entry disappear on the next run
    # with no dismissal. That is family A by construction, not a record-class
    # exception: the emitter runs INSIDE the install.py run whose finalize
    # rebuilds the ledger, and it emits into that run's own report (sink=),
    # never behind finalize's back.
    "npx_missing_mcp_unspawnable",
})

# v0.2.92 W12 addition, same justification as the three `*_repaired` records
# above: `shared_kg_binding_repaired` is emitted by the launcher's BOOT sweep
# (`binding_reconcile` -> `shared_kg_binding::repair_shared_kg_bindings`),
# never from inside an install.py run, so install ownership is the one-shot
# auto-expiry the `stale_unit_retired_` precedent established — not a
# same-run-drop hazard. Its body says "No action needed"; requiring a manual
# dismissal to clear it is exactly the silting the class exists to prevent.
#
# `vco_lib_shadowed_by_venv_copy` is the OTHER v0.2.92 addition, and it is
# family A on the `npx_missing_mcp_unspawnable` precedent directly above: the
# doctor phase emits it from INSIDE the install.py run, into that run's own
# report (sink=), never behind finalize's back — so install ownership means
# "re-detected every run", which is exactly what is wanted. install step 4
# repairs the repairable shapes BEFORE the doctor phase re-probes, so the entry
# is dropped by the same run that fixes it; it survives only for the arm VCO
# must not touch (an editable install owned by a different checkout).
_V0292_OWNED_ADDITIONS = frozenset({
    "shared_kg_binding_repaired",
    "vco_lib_shadowed_by_venv_copy",
    # D18 heal: emitted from `kg_binding_heal` INSIDE the install.py run
    # whose finalize rebuilds the ledger — the same family (and the same
    # justification) as `kg_binding_self_healed` beside it. Re-detected
    # every run: once the binding is re-pointed the heal cannot fire again,
    # so the record correctly disappears on the next update.
    "kg_binding_evidence_repointed",
    # D18 heal, the ASK half — same emitter, same family, and the ownership
    # is what makes its clear routes REAL rather than documented: it is
    # re-raised by every install run that still refuses, so the run after the
    # user settles the split (merge, re-sync, or a `manual_override` sentinel
    # on the row) simply does not re-detect it and finalize drops it. An
    # `action_required` id owned this way is not the "record-class" exception
    # its neighbours are — it is family A proper: the emitter runs INSIDE the
    # install.py run and emits into that run's own report, never behind
    # finalize's back, so drop-when-absent means "stopped being true".
    "kg_binding_ambiguous_evidence",
})

# v0.2.93: step-5 guard rows. Both are emitted INSIDE an install.py run
# (`_start_services`) and re-detected on every run, so owned-drop-when-absent
# is the right clear probe: the moment the recreate goes through (or the
# compose failure stops recurring) the row disappears on the next update.
_V0293_OWNED_ADDITIONS = frozenset({
    "services_foreign_compose_identity",
    "services_compose_up_failed",
    # Emitted by the launcher (installer.rs) after a launcher-driven
    # `install.py --update` exits non-zero; owned by install.py so the next
    # SUCCESSFUL run drops it — that is the lifecycle, not a hazard.
    "update_install_phase_failed",
})

# v0.2.95 (R1): the rendered-file reconcile record. The EMITTER is install.py's
# own renderer step, adding the row to THIS run's report, so owned-drop-when-
# absent is family A proper (nothing is written behind finalize's back). Its
# re-detection input is the launcher's hand-off state file, which the emit
# CONSUMES — so the next --update genuinely does not re-detect it and finalize
# drops it. That one-shot expiry is the whole lifecycle: the row records a
# completed action (tracked blob advanced to upstream, local rendered copy kept,
# AUTO block re-rendered) and must not need a human to disappear.
#
# WP-2's detector is the other v0.2.95 addition, and it is family A on the
# `vco_lib_shadowed_by_venv_copy` / `npx_missing_mcp_unspawnable` precedents
# directly: the doctor phase emits it from INSIDE the install.py run, into that
# run's own report (sink=), never behind finalize's back. Ownership is what
# makes its clear route REAL rather than documented — the state it reports is
# "install-manifest.json attests a source this install's `.claude/` bundle
# manifest does not corroborate", and an `install.py --update` rewrites BOTH
# records from the one tree (bundle at step 5b, manifest at the end) BEFORE the
# doctor phase re-probes. So the run that fixes it is the run that drops it,
# with no dismissal. `action_required` rather than record-class: something is
# genuinely owed until that run happens.
_V0295_OWNED_ADDITIONS = frozenset({
    "rendered_file_upstream_changed",
    "install_manifest_attests_uninstalled_source",
})


# v0.2.97: the schema-migration runner's tagged-error ids, declared for the
# first time. The runner re-evaluates every artifact on every pass and its
# report lands in install.py's run report IN the same run (so the finalize
# keeps a re-detected id and drops one that is over) — the same lifecycle the
# `schema_migration_failed_*` family already had. Per-project ledgers get the
# paired clear in `project_init._clear_runner_conditions_not_reemitted`.
_V0297_OWNED_ADDITIONS = frozenset({
    "schema_migration_script_missing",
    "schema_migration_probe_unreachable",
    "schema_migration_classification",
    "schema_version_unrecorded",
    # v0.2.97 SE-2 (service endpoints). All four are emitted by
    # `vco_lib.service_reconcile.reconcile`, which install.py step [5b] calls
    # INSIDE its run and whose entries it adds to THAT run's report — family A
    # proper, never behind finalize's back. `service_registry_unavailable` and
    # `legacy_service_statement_unimported` are re-detected on every run (the
    # hub binary is re-tried; the settings that stay in place are re-checked
    # against the row), so the run that settles them drops them. The two
    # records (`service_adopted_without_prompt`, `service_endpoints_migrated`)
    # describe a completed one-time action: the next run has rows, does not
    # re-detect them, and the one-shot expiry is the whole lifecycle.
    "service_registry_unavailable",
    "legacy_service_statement_unimported",
    "service_adopted_without_prompt",
    "service_endpoints_migrated",
    # v0.2.97 R8 G1: `vco_lib.runtime_reconcile.apply_at_install` runs from
    # install.py's `_detect_system` INSIDE the run and adds the record to THAT
    # run's report — family A proper. It records a completed one-time action
    # (runtime.txt re-recorded); the next run finds the record matching the
    # machine, does not re-detect it, and the one-shot expiry is the lifecycle.
    "container_runtime_record_reconciled",
})


# v0.2.98: `openai_key_env_var_no_longer_read`. Emitted by install.py's own
# step 8 (AFTER the .env writers, so a --openai-key from the same run is
# already in the slot) and added to THAT run's report — family A proper,
# re-detected on every run and dropped by the same run that finds the slot
# populated or the variable unset. It is an action_required entry, not a
# record: the pre-v0.2.98 cohort owes the user a visible remedy.
_V0298_OWNED_ADDITIONS = frozenset({
    "openai_key_env_var_no_longer_read",
})


# v0.2.101 (plan items 1+5): the post-start GPU check's row. Emitted INSIDE
# the install.py run (install step 5, `vco_lib.gpu_verify` via
# `vco_lib.install_services_up`) and re-detected on every run that composes
# with the GPU overlay; the wrappers' success path re-emits it between
# installs (python -m vco_lib.gpu_verify), so install ownership is the
# right lifecycle: a run that verifies the GPU present simply drops it.
_V02101_OWNED_ADDITIONS = frozenset({
    "compose_gpu_device_missing",
    # v0.2.101 NB-15: the distinct unknown-project network-refusal id. Emitted
    # by compose_recovery.heal_deferral_entry INSIDE the install.py run that
    # rebuilds the ledger (family A proper), so owned-drop-when-absent is the
    # right clear probe: the run that no longer refuses drops the row.
    "compose_network_unknown_project_refused",
})


# v0.2.103: the collections/seed step's two non-connection arms
# (vco_lib.install_weaviate.collections_and_seed). Both are emitted INSIDE the
# install.py run into that run's report (family A proper), so the run whose
# seed no longer fails that way drops the row.
_V02103_OWNED_ADDITIONS = frozenset({
    "install_python_env_broken",
    "kg_seed_failed",
    # vco_lib.root_kg_identity's blocked decision, emitted by step 7c into
    # the run report (install._root_kg_blocked_entry).
    "root_kg_blocked_by_case_sibling",
    # ... and its Identity-tab pick refused by the profile rule (L-1).
    "root_kg_pick_wrong_embedding",
})

# v0.2.105: install step 7e (vco_lib.weaviate_vector_index.run_update_step)
# adds this row to the install run's REPORT (family A proper, like
# kg_seed_failed), so the run whose step succeeds simply does not re-emit it.
_V02105_OWNED_ADDITIONS = frozenset({
    "weaviate_vector_index_update_failed",
    # step 5's image pre-pull (vco_lib.compose_image_prepull), same shape.
    "service_image_pull_failed",
})

# v0.2.106: install step 5's recreate guard (vco_lib.data_identity →
# vco_lib.weaviate_raft_guard) adds this row to the install run's REPORT
# whenever it refuses a Weaviate move it cannot snapshot first, so a run that
# no longer refuses simply does not re-emit it (family A, like the two above).
# `hand-to-vco` emits the same row outside a run; the next update re-decides
# it — that refusal is a one-shot record of a move that did not happen.
_V02106_OWNED_ADDITIONS = frozenset({
    "weaviate_upgrade_snapshot_refused",
})

# v0.2.107 (lane CONTAINERS): the protected move of VCO's own Weaviate to the
# pinned image runs INSIDE install.py's step [5b] (service_reconcile.reconcile
# -> vco_lib.container_upgrade) and its three rows go into that run's report:
# family A proper. `_refused` is re-detected by every update that still cannot
# move the container; `_rolled_back` and `_backup_kept` are one-shot records
# of what the run that emitted them did.
_V02107_OWNED_ADDITIONS = frozenset({
    "container_upgrade_refused",
    "container_upgrade_rolled_back",
    "container_upgrade_backup_kept",
    # A-021: step 5's disk-space check before an image pull
    # (vco_lib.compose_image_prepull), same shape as service_image_pull_failed.
    "service_image_no_disk_space",
})

# v0.2.111 (P7 lane C): the switch of an Ollama-era install runs INSIDE
# install.py (step [5d], vco_lib.local_models_switch) and its rows go into that
# run's report: family A proper. `_migration_incomplete` is re-detected by every
# update while the switch has not completed (vco_ollama exists again → the step
# repeats). `_switch_owed` is also emitted by the session hooks' compose guard,
# but every update re-detects it too: step 5's guard_compose_set refuses with it
# while an alias holds the data, and step [5d] with it for a foreign vco_ollama.
_V02111_OWNED_ADDITIONS = frozenset({
    "local_models_migration_incomplete",
    "local_models_switch_owed",
    # PN-3: the native runtime step [2c] (vco_lib.local_model_server.native)
    # runs inside install.py and re-detects it on every update.
    "local_models_runtime_missing",
    # local_models_gpu_unavailable is NOT here (Kimi review 2026-12-16 #7):
    # the session-start check (vco_lib.gpu_verify --session) emits it too, on
    # every OS, while step [2c] is a no-op on Linux — install ownership would
    # drop a session-emitted L1 row without re-running L1. It is a
    # paired-resolution row, pinned in _V02111_PAIRED below.
})

# v0.2.111 PN-3 + PN-4: rows with an emitter OUTSIDE an install.py run (the
# session-start GPU check, the doctor, the hub's native supervisor) are
# cleared only by positive evidence at a named site — pinned the other way
# round so a later edit cannot hand them to install.py ownership.
_V02111_PAIRED = frozenset({
    "local_models_gpu_unavailable",
    "local_models_gpu_not_offloading",
    "local_models_native_unsupervised",
})


# v0.2.100 (PLAN-V0300-FIX AD-3 / AD-12, WP-04): fifteen ids registered in
# wave 1 AHEAD of most of their emitters, every one `owned-drop-when-absent`
# by the plan's ruling (state-keyed re-probe, R26). Two shapes:
#   * install-run emitters (compose recovery / step 5-7 / bundle engine /
#     gated delivery): family A proper — emitted INSIDE the install.py run
#     into that run's report, so the run that no longer detects the state
#     drops the row;
#   * (the launcher / hub emitters `watchdog_foreign_container`,
#     `services_stop_incomplete`, `module_container_unlabelled` LEFT this set
#     in WP-06 — wave-1 review W1R-15: install ownership expired a row whose
#     class says it persists while true. They are paired-resolution rows kept
#     true by their emitters: infra_watchdog::record_foreign,
#     lifecycle::record_stop_outcome, container_runtime::record_unlabelled_modules.)
_V02100_OWNED_ADDITIONS = frozenset({
    "compose_socket_heal_failed",
    "compose_provider_mismatch",
    "compose_network_label_mismatch_attached",
    "container_storage_leftover_unsafe",
    "service_recreate_refused_data_unknown",
    "ollama_not_ready_at_update",
    "ollama_model_pull_failed",
    "code_embed_backend_unavailable",
    # W4R-06: the adopted/foreign half of the same outage (action_required).
    "code_embed_adopted_backend_unavailable",
    # gated_delivery_skipped / gated_delivery_unknown left this set in WP-10
    # (F-W1-12): their emitter runs INSIDE an install.py run (the root bundle),
    # so install ownership would drop the row in that run's own finalize; they
    # are paired-resolution rows owned by vco_lib.module_gated_delivery.
    # bundle_leftover_removed / bundle_compose_copies_removed left in WP-15 for
    # the same reason — see _V02100_BUNDLE_RECONCILED below.
})


# v0.2.100 WP-15 (F-W1-12): the bundle engine's leftover records are cleared
# by the bundle reconcile, never by install.py ownership — pinned the other way
# round so a later edit cannot hand them back (the root bundle runs inside an
# install.py run whose finalize would drop them).
_V02100_BUNDLE_RECONCILED = frozenset({
    "bundle_leftover_removed",
    "bundle_compose_copies_removed",
})


# v0.2.100 WP-06 (W1R-15): the launcher / hub rows are NOT install-owned —
# pinned the other way round so a later edit cannot quietly hand them back.
_V02100_EMITTER_KEPT = frozenset({
    "watchdog_foreign_container",
    "services_stop_incomplete",
    "module_container_unlabelled",
    # W4R-07: kept true by modules::record_invalid_installed_manifests.
    "module_manifest_invalid",
})


def _iter_source_files(suffixes):
    for path in REPO_ROOT.rglob("*"):
        if not path.is_file() or path.suffix not in suffixes:
            continue
        rel = path.relative_to(REPO_ROOT)
        if any(part in _SKIP_DIR_PARTS for part in rel.parts[:-1]):
            continue
        yield rel, path


def scan_emitted_condition_ids() -> dict:
    """Map every emitted condition id (or glob family) → ``["file:line", …]``.

    f-string / const interpolations collapse to a ``*`` wildcard so a
    dynamically-suffixed family matches its registry glob row.
    """
    found: dict = {}

    def add(cid: str, where: str) -> None:
        found.setdefault(cid, []).append(where)

    for rel, path in _iter_source_files({".py"}):
        if rel in _EMITTER_HOME_FILES:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        consts = {m.group("name"): m.group("val") for m in _PY_CONST.finditer(text)}
        for m in _PY_LITERAL.finditer(text):
            line = text[: m.start()].count("\n") + 1
            val = m.group("val")
            if m.group("f"):
                def _sub(mm, _consts=consts):
                    inner = mm.group(1).split("(")[0].split(".")[0].strip()
                    return _consts.get(inner, "*")
                val = re.sub(r"\{([^}]*)\}", _sub, val)
            add(val, f"{rel}:{line}")
        for m in _PY_NAME.finditer(text):
            base = m.group("name").split(".")[-1]
            if base in consts:
                line = text[: m.start()].count("\n") + 1
                add(consts[base], f"{rel}:{line}")

    for rel, path in _iter_source_files({".rs"}):
        text = path.read_text(encoding="utf-8", errors="replace")
        # `#[cfg(test)]` items are scaffolding whose fixture cids are
        # intentionally fake, so their lines are excluded.
        #
        # PER-ITEM, not tail-of-file. This used to do
        # `text = text[: text.find("#[cfg(test)]")]`, which assumed every test
        # item sits at the END of its file and blinded the scanner to every
        # production emitter after the FIRST one. v0.2.95 turned that
        # assumption into a false red: a `#[cfg(test)]` helper was added near
        # the top of `git_user_editable_merge.rs` (line ~1054) and the
        # `launcher_update_diverged` emitter at ~4115 — untouched, still very
        # much production — vanished from the scan.
        #
        # `cfg_test_line_numbers` is the ONE span algorithm for this question
        # (`tests/common/rust_source.py`), already used by
        # `test_deferral_command_argparse_sweep._scan_lines`, whose own comment
        # records this same bug class as the v0.2.90 lesson. Reused rather than
        # reimplemented — a second answer to "where does the test code stop" is
        # how the two got to disagree in the first place.
        skip_lines = cfg_test_line_numbers(text)

        def _emit(val: str, start: int, _rel=rel, _text=text, _skip=skip_lines) -> None:
            line = _text[:start].count("\n") + 1
            if line in _skip:
                return
            add(val, f"{_rel}:{line}")

        consts = {m.group("name"): m.group("val") for m in _RS_CONST.finditer(text)}
        for pattern in (_RS_LITERAL, _RS_EMIT_DEFERRAL, _RS_MD_SECTION):
            for m in pattern.finditer(text):
                _emit(m.group("val"), m.start())
        for m in _RS_NAME.finditer(text):
            name = m.group("name")
            if name in consts:
                _emit(consts[name], m.start())

    # The tagged-error protocol (v0.2.97): a schema-migration error detail
    # ends in ``[<id>]`` and ``build_deferral_entries`` files it under that id.
    # No ``condition_id=`` ever names these, which is how
    # ``schema_migration_script_missing`` / ``_probe_unreachable`` shipped
    # undeclared. The decoder only accepts DECLARED ids, so the emittable set
    # is imported, not guessed; ``test_every_runner_error_tag_is_declared``
    # pins the declaration against the tags actually written.
    from vco_lib import schema_migration_runner as smr  # noqa: PLC0415

    where = "vco_lib/schema_migration_runner.py (tagged errors)"
    for cid in smr.ERROR_CONDITION_IDS | {smr.UNTAGGED_CONDITION_ID}:
        add(cid, where)
    for prefix in smr.ERROR_CONDITION_PREFIXES:
        add(prefix + "*", where)

    return found


#: A trailing ``[id]`` inside a string literal (optionally an f-string field),
#: preceded by a quote or whitespace — the runner's tag grammar in source.
_RUNNER_TAG = re.compile(
    r"""(?:["']|\s)\[(?P<val>[a-z][a-z0-9_]*(?:\{[^}]*\}[a-z0-9_]*)*)\]["']"""
)


def scan_runner_error_tags() -> dict:
    """Every ``[id]`` tag written in a file that produces tagged errors — any
    shipped module that appends to a ``MigrationRunReport``'s ``errors``
    (identified structurally: it defines or constructs ``MigrationRunReport``
    AND appends to ``.errors``)."""
    found: dict = {}
    for rel, path in _iter_source_files({".py"}):
        text = path.read_text(encoding="utf-8", errors="replace")
        if "MigrationRunReport" not in text or "errors.append(" not in text:
            continue
        if "class MigrationRunReport" not in text and "MigrationRunReport(" not in text:
            continue
        for m in _RUNNER_TAG.finditer(text):
            val = re.sub(r"\{[^}]*\}", "*", m.group("val"))
            line = text[: m.start()].count("\n") + 1
            found.setdefault(val, []).append(f"{rel}:{line}")
    return found


class TestRegistryCompleteness(unittest.TestCase):
    def setUp(self):
        from vco_lib import deferral_registry as dr  # noqa: PLC0415

        self.dr = dr

    def test_every_emitted_condition_id_is_registered(self):
        """The gate. A new emit site lands with its registry row or CI is red."""
        emitted = scan_emitted_condition_ids()
        self.assertGreater(
            len(emitted), 80,
            "the scanner found suspiciously few emit sites — a regex probably "
            "stopped matching; fix the scan before trusting a green run",
        )
        missing = {
            cid: sites for cid, sites in sorted(emitted.items())
            if not self.dr.matches_registered_pattern(cid)
        }
        self.assertFalse(
            missing,
            "condition_id(s) emitted but absent from "
            "vco_lib/deferral_conditions.toml:\n"
            + "\n".join(
                f"  {cid}  ({', '.join(sorted(set(sites)))})"
                for cid, sites in missing.items()
            )
            + "\n\nAdd a [conditions.<id>] row declaring class / owner / "
              "clear_probe / emit_surfaces in the SAME commit as the emit site.",
        )

    def test_scanner_finds_the_known_emit_sites(self):
        """Self-check on the SCANNER — a silently-broken regex would make the
        gate above pass vacuously. Pin a sample covering every shape it must
        recognise: a plain Python literal, a Python module constant, an
        f-string family, a Rust literal, a Rust const, and the Rust
        hand-rendered Markdown writer."""
        emitted = scan_emitted_condition_ids()
        for cid in (
            "dual_ollama_detected",             # py literal (install.py)
            "kg_summary_no_backend",            # py module constant
            "stale_unit_retired_*",             # py f-string family
            "kg_access_phantom_repaired",       # rust literal
            "launcher_binary_stale",            # rust const
            "launcher_update_diverged",         # rust hand-rendered markdown
            "kg_sync_no_embedding_backend",     # the template script
            "schema_migration_script_missing",  # runner tagged error (v0.2.97)
            "schema_migration_probe_unreachable",
        ):
            self.assertIn(
                cid, emitted,
                f"scanner missed {cid!r} — the completeness gate is only as "
                f"good as this scan",
            )

    def test_every_runner_error_tag_is_declared(self):
        """v0.2.97: every ``[id]`` tag the runner WRITES is in its declared
        emittable set (or a declared non-emitted tag). A tag missing from the
        declaration would be filed under the untagged fallback at runtime —
        wrong condition, wrong remedy — and would dodge the gate above."""
        from vco_lib import schema_migration_runner as smr  # noqa: PLC0415

        tags = scan_runner_error_tags()
        self.assertIn("schema_migration_script_missing", tags,
                      "the tag scan matched nothing — fix it before trusting it")
        undeclared = {
            tag: sites for tag, sites in tags.items()
            if tag not in smr.ERROR_CONDITION_IDS
            and tag not in smr.NOT_EMITTED_TAGS
            and not any(tag.startswith(p) for p in smr.ERROR_CONDITION_PREFIXES)
        }
        self.assertFalse(undeclared, f"undeclared runner error tags: {undeclared}")

    def test_lock_exemption_needs_both_structural_signals(self):
        """Self-check for the exemption the scan above grants.

        The gate is only as good as the thing that can bypass it: a file must
        IMPORT the shared lock path from the emitter home AND actually call
        ``exclusive_file_lock``. A comment, a docstring, or half the pair buys
        nothing — otherwise the exemption becomes the fail-toward-green hole
        the source-text-gate lesson warns about.
        """
        real = "from vco_lib.deferral_emit import LOCK_REL\nexclusive_file_lock(p)\n"
        self.assertTrue(_holds_shared_deferral_lock(real))
        self.assertFalse(_holds_shared_deferral_lock(
            "# from vco_lib.deferral_emit import LOCK_REL\n"
            "# exclusive_file_lock(p)\n"
        ))
        self.assertFalse(_holds_shared_deferral_lock(
            "from vco_lib.deferral_emit import LOCK_REL\n"  # imports, never takes
        ))
        self.assertFalse(_holds_shared_deferral_lock(
            "exclusive_file_lock(some_other_path)\n"  # takes SOME lock, not this one
        ))

    def test_no_raw_deferral_triplet_outside_the_emitter_home(self):
        """`DeferralReport.read → add_entry → write` may only live in the
        emitter home. Anywhere else it is an UNLOCKED read-modify-write that
        can interleave with a concurrent writer and drop entries.

        RATCHET, not an allowlist: :data:`_KNOWN_UNLOCKED_WRITERS` names the
        files that still carry the triplet at the moment this scan was written.
        The set may only ever SHRINK — a new offender fails, and closing a
        known one without updating the set also fails (so the ratchet cannot
        silently rot into permission). The v0.2.91 WP-B pass closed
        `templates/scripts/sync_knowledge_graph.py`, which was the dangerous
        one: it runs as a subprocess DURING an install run, so its unlocked
        write could interleave with `InstallDeferralFlow.finalize()`'s.

        v0.2.91 dogfood fix — the gate now recognises the property it is
        actually protecting: a file that PROVABLY holds the shared deferral
        lock (`exclusive_file_lock(... LOCK_REL)`, the same lock
        `deferral_emit.locked_report` takes) is serialised by construction and
        is not an offender. `InstallDeferralFlow.finalize` is exactly that — it
        already wrapped its write in that lock, and the vanished-entry
        reconcile added in this fix needed to READ the ledger from inside the
        same lock to make its decision. Allowlisting the file by NAME would
        have been the fail-toward-green move; keying on the lock keeps a
        genuinely unlocked writer failing.
        """
        offenders = []
        for rel, path in _iter_source_files({".py"}):
            if rel in _EMITTER_HOME_FILES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if _holds_shared_deferral_lock(text):
                continue
            # Only count real code: `.write(` on a report object combined with
            # a DeferralReport.read in the same file.
            if "DeferralReport.read(" not in text:
                continue
            code = "\n".join(
                ln for ln in text.splitlines()
                if not ln.lstrip().startswith("#")
            )
            if "DeferralReport.read(" not in code:
                continue
            if re.search(r"\breport\.write\(", code) or re.search(
                r"\breport\.add_entry\(", code
            ):
                offenders.append(str(rel))
        new_offenders = sorted(set(offenders) - _KNOWN_UNLOCKED_WRITERS)
        self.assertFalse(
            new_offenders,
            "NEW raw DeferralReport read/add_entry/write triplet outside "
            "vco_lib/deferral_report.py + vco_lib/deferral_emit.py: "
            f"{new_offenders}. Route the write through vco_lib.deferral_emit "
            "(emit / emit_entries / resolve_conditions / locked_report) so it "
            "serializes on the shared file lock — see "
            "templates/scripts/sync_knowledge_graph.py for the migration shape.",
        )
        closed = sorted(_KNOWN_UNLOCKED_WRITERS - set(offenders))
        self.assertFalse(
            closed,
            f"{closed} no longer carries the raw triplet — remove it from "
            "_KNOWN_UNLOCKED_WRITERS so the ratchet keeps tightening.",
        )

    def test_every_declared_python_probe_exists(self):
        """A registered `probe:py:<name>` must resolve to a real callable."""
        from vco_lib.deferral_probes import PROBES  # noqa: PLC0415

        missing = []
        for spec in self.dr.all_specs():
            name = spec.probe_name
            if name is None:
                continue
            if name not in PROBES or not callable(PROBES[name]):
                missing.append(f"{spec.pattern} → probe:py:{name}")
        self.assertFalse(
            missing,
            "registry declares Python probes that do not exist in "
            f"vco_lib.deferral_probes.PROBES: {missing}",
        )

    def test_every_registered_probe_is_actually_dispatched(self):
        """install.py's re-probe pass must route registry probes, and the
        bundle-update reconcile must too. Without both call sites a declared
        probe is a docstring lie again."""
        install_src = (REPO_ROOT / "install.py").read_text(encoding="utf-8")
        # The generic head of install.py's loop is now the shared
        # `apply_probe_verdict` (extracted to keep the monolith under its
        # ratchet); it is the only thing that turns a registry verdict into an
        # action on that leg, so pinning it pins the routing.
        self.assertIn("_deferral_probes.apply_probe_verdict(", install_src)
        # v0.2.91 dogfood fix: both legs now call the SAME whole-report
        # dispatcher (`probe_report`) — it returns the tri-state verdicts AND
        # stamps each entry's `probe_status`, so the two surfaces cannot
        # disagree about a verdict OR about what the ledger says a given
        # entry's lifecycle is.
        self.assertIn("_deferral_probes.probe_report(", install_src)
        project_init_src = (
            REPO_ROOT / "vco_lib" / "project_init.py"
        ).read_text(encoding="utf-8")
        self.assertIn("_probe_deferrals(folder, report)", project_init_src)
        # Both surfaces route through the SAME dispatcher in vco_lib, so a
        # verdict can never mean different things on the two update paths.
        self.assertIn("_dp.probe_report(", project_init_src)

    def test_registry_schema_is_valid_and_non_trivial(self):
        specs = self.dr.all_specs()
        self.assertGreater(len(specs), 90, "the registry lost rows")
        for spec in specs:
            self.assertIn(spec.condition_class, self.dr.CLASSES)
            self.assertTrue(spec.owner)
            self.assertTrue(spec.emit_surfaces)
            self.assertIn(spec.status, self.dr.STATUSES)
            if spec.dismiss_key:
                self.assertTrue(all(spec.dismiss_key))

    def test_dismiss_keys_are_declared_only_where_supported(self):
        """Every declared dismiss_key must be resolvable to field VALUES —
        either the emitter attaches them or a fallback provider computes them.
        A key nobody can populate would hash to a constant and make one
        dismissal suppress the condition forever."""
        from vco_lib.deferral_dismissal import _FALLBACK_PROVIDERS  # noqa: PLC0415

        # `dual_ollama_detected`: install.py's emitter attaches the (alt,
        # canon) port pair itself. `kg_binding_evidence_mismatch`
        # (v0.2.92 D18 re-closure): the doctor's entry builder attaches the
        # affected projects + evidence classes from the finding's structured
        # detail (doctor._kg_binding_dismiss_fields).
        # `kg_unclaimed_populated_classes` (v0.2.92 item 3): same shape —
        # the doctor's entry builder attaches the unclaimed class set
        # (doctor._kg_unclaimed_entry's dismiss_fields).
        # `settings_write_refused_*` (v0.2.97): `settings_refusal.record`
        # attaches path / kind / sha256 of the refused file on every emit
        # (pinned by tests/test_v0297_settings_write_refusal.py).
        emitter_supplied = {
            "dual_ollama_detected", "kg_binding_evidence_mismatch",
            "kg_unclaimed_populated_classes", "settings_write_refused_*",
            # v0.2.97: user_owned_secrets.emit_deferral attaches the `file:KEY` set.
            "user_owned_secret_value_in_tree",
            # v0.2.97 SE-2: vco_lib.service_reconcile's entry builders attach
            # these on every emit (pinned by tests/test_v0297_service_reconcile.py).
            "service_endpoint_unreachable", "service_endpoint_ambiguous",
            "legacy_service_statement_unimported", "adopted_service_config_drift",
            "service_adoption_confirmation_required",
            # v0.2.97 R8 G1/G6: vco_lib.runtime_reconcile's entry builders attach
            # runtime / via / root (and recorded / root) on every emit, the boot
            # wrapper's record-boot-refusal included (pinned by
            # tests/test_v0297_runtime_reconcile.py).
            "container_runtime_unusable", "container_runtime_data_under_both",
            # v0.2.100 WP-18: vco_lib.materialize's entry builders attach file +
            # placeholders / paths on every emit (pinned by
            # tests/test_template_materialization_complete.py).
            "template_placeholder_unrendered_*", "template_path_missing_*",
            # v0.2.100 review R18-01: vco_lib.project_templates._review_entry
            # attaches template_sha256 + reason on every emit (pinned by
            # tests/test_v02100_claude_md_user_section.py).
            "claude_md_user_section_review",
            # v0.2.104 R18 LOW-3: settings_local_env._emit_unknown_entry
            # attaches git's error line on every emit (pinned by
            # tests/test_v02104_l5_fix_round_r14b.py).
            "settings_local_layer_unknown",
            # v0.2.113: vco_lib.update_autostash._entry attaches the stash
            # commits on every emit (tests/test_v02113_update_autostash.py).
            "update_local_changes_in_stash",
            # v0.2.105: vco_lib.kg_primary_shared.doctor_entry attaches the
            # affected project set (pinned by tests/test_v02105_kg_primary_shared.py).
            "kg_primary_bound_to_shared",
            # v0.2.106: vco_lib.weaviate_raft_guard's entry builders attach
            # service / container, classes, pairs and container on every
            # emit (pinned by tests/test_v02106_weaviate_raft_guard.py).
            "weaviate_upgrade_snapshot_refused", "weaviate_collection_index_missing",
            "weaviate_raft_replay_exposed", "weaviate_container_uncapped",
            # v0.2.107: vco_lib.container_upgrade's entry builders attach
            # service + container on every emit (pinned by
            # tests/test_v02107_container_upgrade.py).
            "container_upgrade_refused", "container_upgrade_rolled_back",
            # v0.2.111: vco_lib.rl_legacy.doctor_entry attaches the stale pin
            # set (pinned by tests/test_v02111_rl_legacy_doctor.py).
            "rl_server_env_pin_stale",
            # v0.2.113: vco_lib.codegraph_left_out attaches the graph and the
            # folders (the probe reads them: tests/test_v02113_codegraph_left_out.py).
            "codegraph_folders_left_out_by_default",
        }
        for spec in self.dr.all_specs():
            if not spec.dismiss_key:
                continue
            self.assertTrue(
                spec.pattern in _FALLBACK_PROVIDERS
                or spec.pattern in emitter_supplied,
                f"{spec.pattern} declares dismiss_key {spec.dismiss_key} but "
                f"nothing can produce its values",
            )


class TestOwnershipMigrationPin(unittest.TestCase):
    """The registry-derived ownership sets vs the v0.2.90 hand-written ones."""

    def setUp(self):
        from vco_lib import deferral_registry as dr  # noqa: PLC0415

        self.owned = set(dr.install_owned_ids())
        self.prefixes = tuple(dr.install_owned_prefixes())

    def test_no_v0290_owned_id_was_lost(self):
        lost = _V0290_OWNED_IDS - self.owned
        self.assertFalse(
            lost,
            "moving the ownership set into the registry DROPPED ids "
            f"{sorted(lost)} — those conditions would stop self-clearing",
        )

    def test_additions_are_exactly_the_deliberate_ones(self):
        added = self.owned - _V0290_OWNED_IDS
        self.assertEqual(
            added,
            _V0291_OWNED_ADDITIONS
            | _V0292_OWNED_ADDITIONS
            | _V0293_OWNED_ADDITIONS
            | _V0295_OWNED_ADDITIONS
            | _V0297_OWNED_ADDITIONS
            | _V0298_OWNED_ADDITIONS
            | _V02100_OWNED_ADDITIONS
            | _V02101_OWNED_ADDITIONS
            | _V02103_OWNED_ADDITIONS
            | _V02105_OWNED_ADDITIONS
            | _V02106_OWNED_ADDITIONS
            | _V02107_OWNED_ADDITIONS
            | _V02111_OWNED_ADDITIONS,
            "ownership grants changed. Ownership of a FOREIGN cid means it is "
            "dropped whenever install.py does not re-detect it — intended for "
            "one-shot records, catastrophic for anything whose emitter runs "
            "INSIDE an install.py run. Justify the change and update this pin.",
        )

    def test_v02111_gpu_rows_are_paired_resolution(self):
        from vco_lib import deferral_registry as dr

        for cid in sorted(_V02111_PAIRED):
            self.assertEqual(dr.clear_probe_for(cid), "paired-resolution", cid)

    def test_launcher_and_hub_rows_are_kept_true_by_their_emitters(self):
        from vco_lib import deferral_registry as dr  # noqa: PLC0415

        leaked = _V02100_EMITTER_KEPT & self.owned
        self.assertFalse(leaked, f"install.py would expire these on the next update: {sorted(leaked)}")
        for cid in _V02100_EMITTER_KEPT:
            self.assertEqual(dr.clear_probe_for(cid), "paired-resolution", cid)

    def test_bundle_leftover_rows_are_reconciled_by_the_bundle(self):
        from vco_lib import deferral_registry as dr  # noqa: PLC0415

        self.assertFalse(_V02100_BUNDLE_RECONCILED & self.owned)
        for cid in _V02100_BUNDLE_RECONCILED:
            self.assertEqual(dr.clear_probe_for(cid), "bundle-reconciled", cid)

    def test_prefix_families_unchanged(self):
        self.assertEqual(self.prefixes, _V0290_OWNED_PREFIXES)


if __name__ == "__main__":
    unittest.main()
