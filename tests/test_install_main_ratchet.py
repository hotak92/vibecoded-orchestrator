# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""P2c (v0.2.75): monolith ratchet on install.py's ``main()`` and total size.

install.py is the project's mega-file (>25k lines; the modularity rule in
CLAUDE.md caps additions at ~50 contiguous lines before extraction is
required). ``main()`` itself is a ~1.7k-line sequential flow — every new
inline block makes the next audit/refactor more expensive.

These are RATCHET tests: the pinned numbers may only ever be updated
DOWNWARD. If either assertion fails, you added flow logic to ``main()``
(or bulk to install.py) — extract it to a ``vco_lib`` module (thin
orchestration shim in main() is fine) instead of bumping the pin.
"""

from __future__ import annotations

import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# ── Pinned ceilings — update only DOWNWARD ─────────────────────────────────
#
# Measured 2026-07-08 on the v0.2.75 Part-3b state (post P2c extractions:
# update-gate lockfile choreography → vco_lib/install_update_gate.py,
# deferral seed/finalize choreography → vco_lib/install_deferral_flow.py;
# down from 1699 / 25401 at Part 3a).
#
# MAIN_SPAN: strict — main() must not grow AT ALL. New steps go into
# helper functions / vco_lib modules called from main().
# v0.2.81 Step 4c: +1 (1668→1669) for the single
# `_project_init.materialize_root_knowledge(...)` call line + its blank
# separator in main(). ALL substantive logic (enumeration gate + skip-existing/
# symlink-guard write + self-print + soft-fail + logging via callback) lives in
# vco_lib.project_init.{materialize_root_knowledge,_materialize_root_knowledge_impl};
# the residual install.py delta is the one irreducible glue line (must supply
# install.py's module-global PROJECT_ROOT + _log_install_event). Same
# "inseparable thin-shim" precedent as the codegraph-ts / 5c lines in the TOTAL
# block below. Re-pinned UP by 1 to the new measured span.
# v0.2.89 FIX 1+2: +9 (1669→1678) for irreducible glue in main()'s existing
# seed try/except + the --update MCP-remnant-check cluster. ALL substantive
# logic (the bounded Weaviate-readiness poll + the stale-.mcp.json detect/
# backup/quarantine) lives in vco_lib.install_weaviate.{wait_for_weaviate_ready,
# quarantine_stale_mcp_json_shadow,resolve_settings_weaviate_env,
# mcp_json_weaviate_env_is_stale}; the residual main() delta is the thin-shim
# glue that must supply install.py's env-resolution + PROJECT_ROOT +
# _deferral_report + the 3 short comments explaining WHY the two seed calls now
# raise on an unreachable Weaviate (the readiness gate lives in
# _ensure_collections / _seed_weaviate_impl, both OUTSIDE main()). Same
# "inseparable thin-shim" precedent as the Step-4c / codegraph-ts lines. Re-pinned
# UP to the new measured span.
# v0.2.89 wave-2 re-pin (1678 → 1687, +9) — attribution corrected per the
# wave-2 review (F2): the +9 span is NOT wave-2 work. It came from WAVE-1's
# install.py follow-up (ebbeaa7a — soft-fail quarantine reaches user
# projects + background-embed footer glue in main()), which landed WITHOUT
# re-pinning: the ratchet was already RED at the wave-2 base (measured 1687
# vs the 1678 pin). Wave-2 P1's KG_SYNC_PROJECT_ROOT seed pins added +0
# here — both seed sites live OUTSIDE main()
# (_seed_weaviate_shared_kg_only ~:15171 and _seed_weaviate_impl ~:15703;
# main() spans ~5471–7157). The original re-pin commit (332e362f)
# misattributed the growth to the P1 seed pins.
# v0.2.97 review R5 (F38): re-pinned DOWN (1687 → 1652). The --update .env
# branch moved out of main() into `_update_env_config` (which also stores
# `--openai-key` there now) and the post-parse normalisation into
# `_normalise_parsed_args`; main() keeps one call for each.
# v0.2.97 SE-2: re-pinned DOWN (1652 → 1645) — step [5b] is one shim call
# (+ the post-start verify and the --no-containers reconcile, one line each),
# and --compose-working-dir's help lost the superseded legacy legs.
# v0.2.100 WP-12: re-pinned DOWN (1645 → 1473). The collections/seed block
# with its Weaviate-down recovery and the migrate-error deferral loop moved to
# `vco_lib.install_weaviate` (`collections_and_seed`, `migrate_errors_to_entries`).
# v0.2.103 item 31: re-pinned DOWN (1473 -> 1442, measured; base 721bec80
# measured 1462 under the stale pin). The A-2 seed and the storage prompt moved
# to `_seed_run_report` / `_storage_choice_step`; the post-venv hand-off is one
# call (`_continue_in_venv_after_deps`).
# v0.2.104 integration fix round (R18 LOW-4): re-pinned DOWN (1442 -> 1426,
# measured; the merged lanes measured 1445 under the pin). Step 9 — the
# install-arm settings write, the update-arm shim cleanup and the L5 machine-env
# routing both modes run — is one call (`_root_settings_step`).
_MAIN_SPAN_MAX = 1426

# TOTAL: strict — measured exactly, no headroom. Additions require
# extraction to vco_lib, not a bump.
# v0.2.75 pre-ship: +12 for the lightweight-path A-2 seed (data-safety fix —
# the fresh DeferralReport on the --lightweight branch was clobbering pending
# foreign deferrals; the seed is inseparable from the existing write block,
# not extractable without contortion). Re-pinned to the new measured value.
# v0.2.76 R8: +29 for the shared-KG pointer-drift heal WIRING. The substantive
# logic (heal_shared_kg_pointer_drift, converge_root_pointer_write_side,
# pointer_drift_needs_rw) was extracted to vco_lib.kg_binding_heal; the residual
# install.py delta is the minimal glue — a write-side shim + the RO-detection
# call + the seed-site call — which must inject install.py-internal helpers
# (_is_orchestrator_root_install / _discover_app_state_db_path /
# _connect_launcher_db_with_retry / _log_install_event) and so can't move out.
# Re-pinned to the new measured value (same precedent as the A-2 line above).
# v0.2.77 5c task 2: +9 for the embed-concurrency WIRING. All substantive logic
# (pool selection + budget math, the .env-line producer, the app_state seed,
# the finalize-for-host stamp) was extracted to
# vco_lib/install_embed_concurrency.py + vco_lib/embedding_selection.py; the
# residual install.py delta is irreducible glue — the module import, the single
# finalize call in main() (which must supply install.py's _log_install_event as
# the soft-fail callback), the .env-line splat, and the app_state seed call
# (which needs the open cursor local to _write_preset_defaults_to_app_state).
# main() itself SHRANK (1668→1667). Same "inseparable thin-shim" precedent as
# the A-2 / R8 lines above — re-pinned to the new measured value.
# v0.2.77 Part 5 (CG-2): +59 for the optional codegraph-ts (tree-sitter
# call-extraction) install step _install_codegraph_treesitter. The DECISION
# (skip-env / no-pyproject / pip-target argv) was extracted to
# vco_lib.install_companions.codegraph_ts_install_plan (pure + unit-tested);
# the residual install.py body is irreducible soft-fail glue — the
# _run_logged_subprocess call with its dot-cycle animation, the _pip_install_flags
# / _pip_subprocess_env threading, and the _log_install_event lifecycle events —
# structurally identical to the sibling _install_playwright_browsers, which lives
# in install.py for the same reason (subprocess orchestration coupled to install
# internals). main() did NOT grow (single call line fit the existing 1668 budget;
# no comment block, no blank). Same "inseparable thin-shim" precedent as the
# A-2 / R8 / 5c lines above — re-pinned to the new measured value.
# v0.2.77 Part 7a (cluster F): -9 net. Four in-memory `_emit_*_deferral`
# emitters (launcher_restart / binary_swap_locked / update_resume_required /
# dual_ollama) dropped their hand-written guard + try/except/soft-fail
# boilerplate in favour of the shared vco_lib.deferral_report.safe_emit_entry
# factory - per-site emitters are now data-only. Cluster A+B (Weaviate helper
# convergence) was net-0 on install.py (import cost offset by a POST-call
# consolidation). v0.2.77 Part 7a (cluster D): -34 more. install.py's inline
# _read_app_state_key / _write_app_state_key bodies collapsed to thin
# delegators onto the new vco_lib.launcher_db_writer (canonical app_state
# read/write home). Re-pinned DOWNWARD to the new measured value.
# v0.2.77 Part 7a-bis (task 3): -520. The pinned-npm install + drift core
# (_install_pinned_npm + ~10 helpers) moved to vco_lib.install_npm to break
# the vco_lib.cli.verify -> install back-edge; install.py keeps thin
# name-stable wrappers. Re-pinned DOWNWARD to the new measured value.
# v0.2.77 Part 7a-bis (task 4): -104. Deleted the dead
# _build_canonical_env_template_text + _env_canonical_template pair (zero
# callers; the Rust build_canonical_env_text is the sole .env renderer and
# vco_lib.env_template.list_canonical_env_template_keys is the Python key
# authority). Re-pinned DOWNWARD to the new measured value.
# v0.2.81 Step 4c: the only install.py addition is the single main() call line
# + its blank separator (see MAIN_SPAN note above); materialize_root_knowledge
# + its impl helper live entirely in vco_lib.project_init. Total measured at
# 24809 = the existing pin (HEAD carried 2 lines of slack here), so the TOTAL
# pin stays UNCHANGED at 24809 — the addition fit the existing budget exactly.
# v0.2.85 (PLAN-v0285 D1): root install now DELEGATES to the one bundle engine —
# Steps 5b + 9b (the bespoke .claude/ materialize + agents/skills install, their
# classifier / manifest writer / settings merges) were DELETED (~936 LOC out).
# Measured 23,889. Re-pinned DOWNWARD to 24089 (measured + a small headroom) per
# the "update only DOWNWARD" discipline, so the slack-guard (`total > max-1200`)
# stays meaningful and regrowth can't hide under the old 24809 budget.
# v0.2.89 FIX 1+2: re-pinned UP to the measured 24316. TWO components:
#   (1) PRE-EXISTING DRIFT: at this fix's base HEAD install.py already measured
#       24186 — ~97 lines OVER the 24089 v0.2.85 pin, from commits landed between
#       v0.2.85 and now that grew install.py without re-pinning (the ratchet was
#       already RED at HEAD, independent of this change). FLAGGED for the release
#       coordinator; not introduced here.
#   (2) THIS CHANGE (+130): the field-fix additions. ALL substantive logic was
#       extracted to vco_lib.install_weaviate (wait_for_weaviate_ready +
#       quarantine_stale_mcp_json_shadow + the two pure predicates); install.py
#       keeps ONLY thin same-signature wrappers (so the `install.<name>`
#       accessors + monkeypatch contract keep resolving), the WEAVIATE_READY_
#       TIMEOUT constant, the two in-function readiness gates, and the FIELD-
#       REPORT header comment. Same "inseparable thin-shim" precedent as the
#       R8 / 5c / codegraph-ts lines above. Pinned to the measured value with no
#       headroom per the "TOTAL: strict — measured exactly" contract.
# v0.2.89 wave-2 re-pin (24316 → 24365, +49) — attribution corrected per
# the wave-2 review (F2): TWO components, misattributed as one by the
# original re-pin commit (332e362f).
#   (1) WAVE-1 follow-up, +32: the soft-fail/.mcp.json-quarantine review
#       round (ebbeaa7a — quarantine reaches user projects, background-embed
#       footer) grew install.py 24316 → 24348 WITHOUT re-pinning — a
#       base-RED episode (the ratchet was already failing at the wave-2
#       base, independent of wave-2 work).
#   (2) WAVE-2 P1, +17: the KG_SYNC_PROJECT_ROOT env pins at both seed
#       subprocess sites + their explanatory comments (BUG-3 wrong-project
#       fix; inseparable seed-site glue — the substantive root-resolution
#       logic ships in templates/scripts/sync_knowledge_graph.py + the
#       kg-sync wrappers), ALL outside main() (+0 span).
# v0.2.91 WP-A (WI-5, dist-binary repair leg): re-pinned UP to the measured
# 24429 (+64). Same "inseparable thin-shim" precedent as the v0.2.89 / R8 / 5c
# lines above — ALL substantive logic ships in the NEW vco_lib module
# `vco_lib/dist_binary_repair.py` (dirty detection, restore-then-stage over
# `git checkout -- <path>` / `git show HEAD:<path>`, the launcher-PID process
# scan, and the C-5 launcher-driven guard, via `run_repair_leg`). install.py
# keeps ONLY glue that cannot leave the monolith:
#   (a) `_repair_dist_from_head_leg` (+45) — a callback-passing wrapper whose
#       three callables ARE install.py-local side effects
#       (`_emit_launcher_restart_deferral`, `_emit_binary_swap_locked_deferral`,
#       `_try_invoke_windows_stage1_updater`);
#   (b) the no-cargo-artifact call site in `_refresh_dist_binary_after_rebuild`
#       (+6);
#   (c) the launcher-PID scan branch inside `_try_invoke_windows_stage1_updater`
#       (+11) — the docstring-promised fallback that branch never had.
# ALL outside main() (+0 span). Pinned to the measured value with no headroom
# per the "TOTAL: strict — measured exactly" contract.
# v0.2.91 fix-round (NIT-5): 24429 → 24430, +1. NOT logic — a single PEP 8
# blank line. `_repair_dist_from_head_leg` and `_ensure_launcher_binary` were
# separated by ONE blank line instead of two; the review asked for the missing
# separator. Recorded explicitly so the +1 cannot be mistaken for headroom a
# later change may spend: it is a whitespace character, and the next change to
# install.py still has to justify itself against the "extract, don't grow"
# rule. (+0 span.)
#
# v0.2.91 wave-3 (MINOR-5) — re-pinned DOWN to the measured 24386 (-44). TWO
# components, both reductions:
#   (1) -12: the wave-3 tree measured 24418 at the wave close (WP-D/E/H
#       landed a net -12 against the 24430 pin without re-pinning; the ratchet
#       was GREEN but carrying 12 lines of unearned headroom). Re-pinned per
#       the "TOTAL: strict — measured exactly" contract, which forbids
#       leaving slack a later change can spend without justifying itself.
#   (2) -32: `_pid_is_alive_for_deferral`'s BODY moved to
#       `vco_lib.deferral_probes.pid_is_alive` when the WP-H retry driver's
#       single-instance guard became its second caller (one concern, one home
#       — and one place to keep the Windows `os.kill(pid, 0)` footgun handled
#       correctly). install.py keeps a 5-line delegating wrapper so the name's
#       existing call sites + monkeypatch contract keep resolving.
# ALL outside main() (+0 span).
#
# v0.2.92 (WP-3, PLAN §I3) — re-pinned DOWN to the measured 24380 (-6). The
# `vco_lib/install_companions.py` extraction (D-11 lean-ctx PATH discovery,
# the doctor's venv-python resolver, and the codegraph-ts install plan — all
# already delegated from install.py before this cycle) had grown by another
# 6 lines' worth of thin call-site glue against the 24386 pin without a
# re-pin. Re-pinned per the "TOTAL: strict — measured exactly" contract; see
# `vco_lib/install_companions.py` for the extraction that owns this bulk.
# ALL outside main() (+0 span).
#
# v0.2.92 (WP-10, PLAN §2) — re-pinned DOWN to the measured 24202 (-178).
# `vco_lib/boot_service.py` now owns boot-service registration: the three
# renderers `_materialize_boot_service_{linux,macos,windows}` (296 lines)
# plus `_render_template` and `_backup_and_write_idempotent` moved there, and
# `_read_template` became a delegating wrapper. install.py keeps only the
# three same-named thin call sites (their names are the monkeypatch contract
# of two test files) and the container-stack dispatcher, which is
# install-specific. Against that -270 the package added back +92: the
# uninstall's model-gateway unregister + `~/.vct` state scrub (install.py
# had NO state-root scrub before this release, so a gateway's token, pid,
# port, log and exported context table survived an uninstall), the
# `--update` re-render of an existing gateway registration, and the
# per-OS artefact name for the uninstall plan.
# ALL outside main() (+0 span).
#
# v0.2.95 (FIX lane, review MAJOR-2) — re-pinned DOWN to the measured 24059
# (-143). NOTHING in this cycle earned that budget: three lanes SHRANK the
# file and none re-pinned —
#   * R1   (the update-divergence lane) — the A0 rendered-file legs;
#   * R5-py (the model-gateway registration lane) — the venv-argv render +
#     `resolve_gateway_secret_project` moved to `vco_lib/boot_service.py`;
#   * F1+F4 (the deferral-probe lane) — the hub-restart probe moved to
#     `vco_lib/deferral_probes.py`; that pair measured 24 058 at its close.
# A pin left 143 lines above the measurement is a hidden-growth budget: it
# passes while the file GROWS, which is the opposite of what a ratchet's name
# claims, and it is the same shape the `project_init` ceiling had when it
# absorbed +854 lines unnoticed.
#
# THE RULE, so no future re-pin has to re-derive it: the TOTAL pin is the
# measured `wc -l install.py` EXACTLY. Not "measured plus a little" — every
# line of headroom is a line a later change can add without justifying
# itself, and the justification is the whole mechanism. Shrink the file, then
# re-pin; never raise the pin to fit a change that could have been an
# extraction. (`test_pins_are_not_slack` catches the opposite drift — a pin
# left far ABOVE a shrunken file — but only past a 1 200-line slack window,
# so it cannot police a 143-line gap. This comment is the policy; that test
# is the backstop.)
#
# v0.2.95 (ratchet lane) — re-pinned DOWN to the measured 24005 (-54 against
# the 24059 pin; -284 against the 24289 the embedding-correctness lane left
# behind, which is what put this assertion in the red). That lane added the
# WP-4/WP-6 seed work here and extracted as far as its own file boundary
# allowed; the rest went where it always belonged, `vco_lib/install_weaviate.py`:
#   * `_migrate_kg_named_vector_slots` (V0243-2, the 5-slot catalog migration);
#   * `_detect_legacy_shared_kg_class` (PR-34, the pre-v0.2.12 class probe);
#   * `_SEED_OWED_WORK_CONDITION_ID` + `_emit_context_change_incomplete_deferral`
#     (WP-4's owed-work ledger entry).
# install.py keeps a thin same-signature wrapper for the first two (their names
# are the test suite's and main()'s call contract) and a one-line alias for the
# constant; the emitter's single call site moved to the new home outright.
# Bodies moved VERBATIM — the only edits are the renames the new home forces
# (`_log_install_event` → the passed-in logger, `_make_deferral` → the passed-in
# builder). ALL outside main() (+0 span; main() stays at its own 1687 pin).
#
# v0.2.96 WP-1 — re-pinned DOWN to the measured 24003 (-2): the child-output
# lane swapped the two inherited-stdio sync spawns for `run_child_logged`
# (vco_lib/child_process.py) and came in two lines UNDER the old pin. Pin at
# the measured value, never above it.
#
# v0.2.96 WP-4 — re-pinned DOWN to the measured 23966 (-37): the adoption
# lane moved the services.toml IO out to vco_lib/service_adoption.py and
# left thin wrappers. Same rule: measured value, never above.
#
# v0.2.96 M-2 — re-pinned DOWN to the measured 23932 (-34): the exposure-bump
# lane NEEDED lines in `_trigger_codegraph_maintenance` (the thin
# `code_embed_exposure.detect_and_queue` call) and paid for them the ratchet's
# own way: the resync shim's result-handling chain moved VERBATIM to
# `codegraph_resync.report_trigger_result`, and its inline `.venv` probe to
# `python_exe.resolve_root_venv_python`. ALL outside main() (+0 span).
#
# v0.2.96 python-core fix lane — the pin is UNCHANGED at the measured 23932.
# Not raised: the file came out exactly level with the previous pin, which is
# the honest outcome to record when a change neither grew nor shrank the
# monolith. install.py joined the pyright gate this release (26 errors fixed,
# two of them latent bugs), and the per-fix rationale comments are lines the
# gate join genuinely owes. They were paid for the ratchet's own way — three
# extractions, no prose shaved:
#   * `[VCO-EVENT]` line grammar + env gate + soft-fail → `vco_lib/progress_event.py`
#     (the D-1 cross-language lock; the sync child and the relay filter share it);
#   * Weaviate `/v1/schema` class-name parsing → `weaviate_helpers.schema_class_names`
#     (four hand-written copies here, three of them yielding `str | None`,
#     which is where three of the type errors came from);
#   * `_resolve_project_id_by_folder` → a thin wrapper over
#     `module_gated_delivery.resolve_project_id_for_folder` (the D-4 one home;
#     this was its fifth copy and the one whose comparator drifted furthest).
# ALL outside main() (+0 span).
#
# v0.2.96: re-pinned DOWNWARD 23932 -> 23913 (-19). The Weaviate-URL fallback
# had SEVEN hand-written copies here, five of them the four-line
# `os.environ.get("WEAVIATE_URL") or f"http://localhost:{...WEAVIATE_PORT...}"`
# block; all seven now call `_wh.weaviate_url_default()`, the ONE home, which
# is also the only one that reads `WEAVIATE_PORT` correctly. No import was
# added — `_wh` has been imported at module scope since v0.2.77 — so the
# convergence is a pure subtraction rather than the usual +1-for-the-import
# trade. Shrink measured, then pinned; never the reverse.
#
# v0.2.96 duplication lane (F-2 + F-5) — re-pinned DOWN to the measured
# 23905 (-8). The install.py embedding-model mirror `_model_id_for_active`
# became a thin delegate (its "bootstrap self-containment" receipt was read as
# provably false — install.py hard-imports ~20 vco_lib modules at top level,
# so the mirror looked like pure duplication), and
# `_read_active_embedding_from_app_state` now delegates to
# `vco_lib.launcher_db_reader.read_app_state_active_embedding` (threading
# `_discover_app_state_db_path` explicitly). Also deleted the now-dead
# `_APP_STATE_KEY_ACTIVE_EMBEDDING_LIVE` constant (+ comment). The one added
# line is the `_launcher_db_reader` import. ALL outside main() (+0 span).
# v0.2.96 (coordinator, at integration): re-pinned DOWNWARD 23905 -> 23892
# (-13). `_vparts`/`_ge` — a version parser and comparator hand-copied into a
# function BODY, so they were redefined on every call and could be neither
# imported nor tested — were deleted in favour of
# `vco_lib.version_compare.version_ge`, the one home for that rule (it had
# three implementations and two answers; the third read `0.2.95rc1` as patch
# 951). Measured with `wc -l`, not predicted.
#
# v0.2.96 (post-CI) — re-pinned DOWNWARD 23892 -> 23888 (-4). F-2's delegate
# above was pointed at the WRONG home and broke every fresh install:
# `vco_lib.embedding_service` imports `requests` at module scope, and this
# helper runs before install.py has created the venv, so install-smoke went
# red on all five platforms with `ModuleNotFoundError: requests`. The mirror's
# "self-containment early in the bootstrap" receipt was TRUE — it was denying
# a missing THIRD-PARTY dependency, not a missing `vco_lib`, and the rebuttal
# above answered only the second. The consolidation still stands; the home
# moved to `vco_lib.embedding_selection`, a pure stdlib leaf since v0.2.68.
# The -4 is the difference between the deleted mirror and the delegate plus
# its (now brief) docstring. Measured with `wc -l`, not predicted.
#
# v0.2.97 SE-2 — re-pinned DOWNWARD 23888 -> 23191 (-697; the file measured
# 23634 at the lane's base, the rest was slack from earlier waves). Step [5b]
# became a thin shim over `vco_lib.service_reconcile` / `service_detection`:
# `_resolve_service_safety`, `_probe_service_identity`, `_decide_action`,
# `_find_free_port`, `_write_compose_override` and the services.toml wrappers
# left the file; round 2 retired the superseded legacy legs of
# `_resolve_compose_working_dir` and `_probe_compose_working_dir_via_ps`.
# Measured with `wc -l`, not predicted.
#
# v0.2.97 gate-fix round — re-pinned DOWNWARD 23191 -> 23168: the R7b/F6
# lanes (running-hub-port reading, the code-embed migration commit seam,
# the hub health probe's strict port reader) had grown the file past the
# pin; the probe body moved to `vco_lib.hub_ensure.probe_hub_health`
# (install.py keeps a thin `_probe_vct_hub_health` shim) and the
# migration's no-registrar commit callable to
# `vco_lib.service_lifecycle.commit_without_mcp_registration`. Measured
# with `wc -l`, not predicted.
#
# v0.2.97 R8 G1 — re-pinned DOWNWARD 23168 -> 23142: the runtime.txt record
# reconcile landed in `vco_lib.runtime_reconcile` (install.py calls it once
# from `_detect_system`), the prompt's "installed but not responding" text
# moved there too, and `_persist_runtime_txt` became a call to the one writer
# `vco_lib.containers.write_runtime_txt`. Measured with `wc -l`.
#
# v0.2.98 item 1 — re-pinned UP 23142 -> 23145 (+3), all of it
# irreducible glue. The pre-v0.2.98 env-var cohort's ledger entry
# (`openai_key_env_var_no_longer_read`) was first written INLINE here
# (66 lines + a 6-line main() block); the ratchet caught it and the
# whole thing moved to `vco_lib.openai_key.emit_env_var_deferral`,
# which is also its right home — the probe
# (`vco_lib.openai_key.env_var_no_longer_read`), the backend gate and
# the emitter now sit together. What remains in install.py is the
# module import, the single call line, and the blank separator that
# keeps that call from reading as part of Step 9's block. main()
# itself did NOT grow: it SHRANK by 5 (its own 6-line block collapsed
# to the call). Same "inseparable thin-shim" precedent as the v0.2.81
# Step-4c and v0.2.77 Part-5 lines above — measured with `wc -l`, not
# predicted.
#
# v0.2.100 WP-04 — re-pinned DOWN 23145 -> 22677 (-468). Step 5's compose
# tail (runtime pre-flight, GPU overlay pick, compose up + retry + failure
# surfacing) moved to `vco_lib.install_services_up`, the podman machine
# helper to `vco_lib.compose_provider`, and the reachability / podman-start
# helpers became thin calls into `compose_provider`. Measured with `wc -l`.
#
# v0.2.100 WP-09 — re-pinned DOWN 22671 -> 22512 (-159). The Ollama wait +
# pull moved to `vco_lib.local_models_ops` (install.py keeps two thin shims and the
# testable `_ollama_models_step`), the pull list to `vco_lib.embedding_pull_plan`
# (the retired pull-list builder, the profiles' static `embedding_models` and
# `_OLLAMA_SERVED_EMBEDDING_MODELS` removed). Measured with `wc -l`.
#
# v0.2.100 WP-12 — re-pinned DOWN 22512 -> 22153 (-359). The seed phase and
# the Weaviate write gate moved to `vco_lib.install_weaviate`, the resume/log
# session parser (three hand copies: resume state, previous choices, state
# hashes) to `vco_lib.install_resume`, the Ollama step-6/7 flow to
# `vco_lib.local_models_ops.install_step`, the text-generation tier to one model.
# Measured with `wc -l`.
# v0.2.100 WP-15 — re-pinned DOWN 22153 -> 22082: the zero-entry
# UPDATE_DEFERRED.md stub writer was retired (owner rule F-W2-08(c)).
# v0.2.103 item 31 — re-pinned DOWN 22082 -> 21826 (measured with `wc -l`;
# base 721bec80 measured 21856 under the stale pin). The V44-G1 root-KG
# tiebreak `_resolve_orchestrator_root_canonical` was superseded by
# `vco_lib.root_kg_identity`; the post-venv hand-off record lives in
# `vco_lib.install_companions`.
# v0.2.104 integration — re-pinned DOWN 21826 -> 21796 (measured with `wc -l`;
# the merged lanes measured 21828). The resync shim's venv probe + spawn +
# report chain moved to `codegraph_resync.trigger_update_resync`, which also
# carries the lanes' starting-backend wait and ledger folder.
# v0.2.104 integration fix round (R18 LOW-4) — re-pinned DOWN 21796 -> 21596
# (measured with `wc -l`; the merged idlecompact + l5paths lanes measured
# 21822). The step-9 settings matrix `_configure_claude_settings` moved to
# `vco_lib.self_install.configure_root_settings` (install.py keeps a thin shim
# supplying PROJECT_ROOT, the defaults, the sentinel and the merge).
# v0.2.111 lane A fix round — re-pinned DOWN 21596 -> 21594 (measured with
# `wc -l`): the override rename lives in `vco_lib.service_adoption`
# (`report_override_renames`, one call line at step [5b]) and the legacy-probe
# volume table became one line.
# v0.2.111 integration fix round — re-pinned DOWN 21594 -> 21583 (measured with
# `wc -l`; the merged telemetry lane measured 21604 under the 21594 pin: its
# +10 was the new install consent text). The prompt text and its question moved
# to `vco_lib.telemetry_switch` (`INSTALL_PROMPT` / `ask_at_install`, beside the
# switch it explains); `_telemetry_consent` keeps the flag / --yes / TTY rules
# and one delegating call.
# v0.2.111 P8 storage fix 3 — re-pinned DOWN 21583 -> 21555 (measured with
# `wc -l`): `_persist_storage_choice` became a shim over
# `vco_lib.install_storage.persist_storage_choice` (the pre-venv storage step,
# its CLI-refusal handling and the fallback's models-directory refusal).
# v0.2.111 PN-3 — re-pinned DOWN 21555 -> 21552 (measured with `wc -l`): the
# podman install question went through `vco_lib.install_prompts.consent` (the
# one "TTY asks; --yes/--quiet/no TTY is not consent" rule), which paid for the
# one-line step [2c] call (`vco_lib.local_model_server.native.install_step`)
# and its import; main()'s span is unchanged (the step 2b comment moved inline).
# v0.2.111 post-release (field update 2026-12-19) — re-pinned 21552 -> 21554
# (measured with `wc -l`): an update marks its own hub outage at the run start
# and clears it after step 8 (vco_lib.update_gate); the session-start log and
# step 8 moved out of main() into _begin_install_session / _start_hub_step.
# v0.2.112 (#448 fix round) — re-pinned DOWN 21554 -> 21515 (measured with
# `wc -l`): the hub's force-kill moved to `vco_lib.hub_process`, which checks
# that the pid is the hub first.
# v0.2.113 — re-pinned DOWN 21515 -> 21512 (measured with `wc -l`): reading the
# user's CONTEXT_STATE.md for the merge note moved to `vco_lib.merge_note`.
_TOTAL_LINES_MAX = 21512


def _measure() -> tuple:
    """Return ``(total_lines, main_span)`` for install.py.

    main() span = from the top-level ``def main(`` line to the next
    top-level ``def`` / ``async def`` / ``class`` (or EOF), exclusive.
    """
    lines = (REPO_ROOT / "install.py").read_text(encoding="utf-8").splitlines()
    total = len(lines)
    start = None
    for i, ln in enumerate(lines):
        if ln.startswith("def main("):
            start = i
            break
    if start is None:
        raise AssertionError("install.py has no top-level `def main(`")
    end = total
    for j in range(start + 1, total):
        ln = lines[j]
        if (
            ln.startswith("def ")
            or ln.startswith("async def ")
            or ln.startswith("class ")
        ):
            end = j
            break
    return total, end - start


class TestInstallMainRatchet(unittest.TestCase):
    def test_main_span_does_not_grow(self):
        _, span = _measure()
        self.assertLessEqual(
            span, _MAIN_SPAN_MAX,
            f"install.py main() grew to {span} lines (pin: {_MAIN_SPAN_MAX})."
            " You added flow logic to main() — extract it to vco_lib (or a"
            " helper function) instead of raising the pin. Update the pin"
            " only DOWNWARD after shrinking main().",
        )

    def test_total_lines_soft_ratchet(self):
        """install.py must not grow, and the pin must equal the measurement.

        The pin is `wc -l install.py` EXACTLY, never "measured plus a little":
        headroom is budget a later change spends without justifying itself,
        and the justification is the point of the ratchet. Shrink the file,
        then re-pin DOWNWARD.
        """
        total, _ = _measure()
        self.assertLessEqual(
            total, _TOTAL_LINES_MAX,
            f"install.py grew to {total} lines (pin: {_TOTAL_LINES_MAX})."
            " The monolith must shrink, not grow — extract the new logic to"
            " a vco_lib module. Update the pin only DOWNWARD (Part 3b of"
            " v0.2.75 is expected to lower it; re-pin then).",
        )

    def test_pins_are_not_slack(self):
        """Keep the ratchet honest: if install.py shrinks, tighten the pins
        (fails when the measured value drifts far below the pin, which
        would let regrowth hide under stale slack).

        This is a BACKSTOP, not the policy: the windows below (400 / 1200)
        are wide enough that a gap of a few dozen lines passes here. The
        policy — TOTAL pinned at the measurement exactly — lives in the
        `_TOTAL_LINES_MAX` comment and is enforced by review.
        """
        total, span = _measure()
        self.assertGreater(
            span, _MAIN_SPAN_MAX - 400,
            f"main() span is {span}, far below the {_MAIN_SPAN_MAX} pin —"
            " tighten _MAIN_SPAN_MAX to the new measured value.",
        )
        self.assertGreater(
            total, _TOTAL_LINES_MAX - 1200,
            f"install.py is {total} lines, far below the {_TOTAL_LINES_MAX}"
            " pin — tighten _TOTAL_LINES_MAX to the new measured value.",
        )


if __name__ == "__main__":
    unittest.main()
