# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Doctor probes for the infrastructure boundary (v0.2.102 W5-A).

Kept out of :mod:`vco_lib.doctor` (past 5 000 lines — the modularity rule):
``doctor`` registers each probe through a one-line shim in its ``PROBES``
table, and the deferral entry through ``_ENTRY_BUILDERS``. The ``Finding``
type, the status constants and the resolver seam stay ``doctor``'s, imported
lazily so this module never imports at ``doctor``'s import time.

* :func:`probe_infra_declarations` (M3) — what the projects on this machine
  declared their own (external collections, unmanaged containers, local
  ports), and who declared each: the "reason shown" every skipping surface
  points back to. Informational; no condition.
* :func:`probe_compose_override_pair` (P299-B2) — do the two override
  auto-load names carry the same config, in every directory the install-time
  rename pass walks? Self-resolving ``compose_override_pair_diverged``, the
  one condition for that state (it superseded the rename pass's
  ``compose_override_filename_conflict``).
* :func:`probe_local_models_gpu` (v0.2.111 PN-4) — does the local model
  server really use its GPU: L0 + L1 of :mod:`vco_lib.gpu_verify`, plus the
  L2 test load in the on-demand ``vco doctor`` only. L0/L1 conditions are
  reported-not-owned (``gpu_verify`` owns them).
"""

from __future__ import annotations

from pathlib import Path

#: condition_id of a divergent override pair (registered ``action_required``;
#: clear probe ``compose_override_pair_still_diverged`` = the same
#: :func:`vco_lib.compose_override_pair.pair_state` reading).
from vco_lib.compose_override_pair import CID_PAIR_DIVERGED as CID_COMPOSE_OVERRIDE_PAIR_DIVERGED  # noqa: E402


def _is_install_root(folder: Path) -> bool:
    return (Path(folder) / "vco_lib" / "__init__.py").is_file()


def probe_infra_declarations(folder: Path, res, ctx: dict) -> list:
    """Report every honoured declaration with its declarer.

    Nothing declared → no finding (the majority machine; a line saying "none"
    on every run is noise). Declarations that exist but cannot be read →
    ``unknown``: every consumer that would act on a container refuses in that
    state, and the reader should know why.
    """
    from vco_lib import doctor as d
    from vco_lib import infra_declarations as infra

    decl = res.resolve_infra_declarations()
    if decl is None:
        return []
    if not decl.resolvable:
        return [d.Finding(
            probe="infra_declarations",
            status=d.STATUS_UNKNOWN,
            summary=("project infrastructure declarations could not be read from "
                     "launcher.db — heals of VCO's own containers refuse until they can"),
        )]
    if not decl.rows:
        return []
    labels = {
        infra.KIND_EXTERNAL_COLLECTION: "external collections",
        infra.KIND_UNMANAGED_CONTAINER: "unmanaged containers",
        infra.KIND_LOCAL_PORT: "local ports",
    }
    parts: list[str] = []
    detail: dict = {}
    for kind in infra.KINDS:
        values = sorted(decl.values(kind), key=(int if kind == infra.KIND_LOCAL_PORT else str))
        if not values:
            continue
        detail[kind] = [{"value": v, "declared_by": list(decl.sources(kind, v))} for v in values]
        listed = ", ".join(f"{v} ({', '.join(decl.sources(kind, v))})" for v in values)
        parts.append(f"{labels[kind]}: {listed}")
    return [d.Finding(
        probe="infra_declarations",
        status=d.STATUS_OK,
        summary=("honouring what projects declared their own — VCO never reports, heals, "
                 "re-creates or adopts these: " + "; ".join(parts)),
        detail=detail,
    )]


def probe_compose_override_pair(folder: Path, res, ctx: dict) -> list:
    """Is every override pair of the install one configuration? (P299-B2)

    Install roots only; the pairs walked are
    :data:`vco_lib.compose_override_pair.SEARCH_SUBDIRS` — the same ones the
    install-time rename pass walks, so both emitters of
    ``compose_override_pair_diverged`` read the same state. A divergent pair is
    a problem finding the doctor emits; none is an OK finding CARRYING the
    cid, so the same reading clears an earlier entry (the ``disk_space``
    contract).
    """
    from vco_lib import compose_override_pair as cop
    from vco_lib import doctor as d

    root = Path(folder)
    if not _is_install_root(root):
        return []
    states = {sub: cop.pair_state(root / sub) for sub in cop.SEARCH_SUBDIRS}
    pairs = cop.divergent_pairs(root)
    detail = {"states": states, "divergent": [[str(a), str(b)] for a, b in pairs]}
    if not pairs:
        return [d.Finding(
            probe="compose_override_pair",
            status=d.STATUS_OK,
            condition_id=CID_COMPOSE_OVERRIDE_PAIR_DIVERGED,
            summary="compose override pairs: " + ", ".join(f"{k} {v}" for k, v in states.items()),
            detail=detail,
        )]
    return [d.Finding(
        probe="compose_override_pair",
        status=d.STATUS_PROBLEM,
        summary=cop.divergent_pairs_summary(pairs),
        fix=d.FIX_DEFER,
        condition_id=CID_COMPOSE_OVERRIDE_PAIR_DIVERGED,
        command=cop.pair_remediation(pairs),
        detail=detail,
    )]


def default_local_models_gpu(
    *,
    test_load=False,
    row=None,
    runtime=None,
    run=None,
    which=None,
    spawn=None,
    platform_name=None,
):
    """The real reading behind :func:`probe_local_models_gpu` (the
    ``DoctorResolvers.local_models_gpu`` default): ``(row, runtime,
    verdicts)`` — L0 + L1, plus the L2 test load when ``test_load``. The row
    is the install record's (:func:`vco_lib.gpu_verify.recorded_gpu_row`)
    with its ``gpu`` resolved; every process dependency is injectable."""
    from vco_lib import gpu_verify as gv

    base = dict(row) if row is not None else gv.recorded_gpu_row()
    runtime = runtime or gv.session_runtime()
    gpu_row = gv.resolve_gpu_row(base, runtime=runtime, run=run, which=which)
    verdicts = gv.verify_gpu(
        gpu_row, include_l0=True, include_l2=bool(test_load), runtime=runtime,
        run=run, which=which, spawn=spawn, platform_name=platform_name,
    )
    return gpu_row, runtime, verdicts


def probe_local_models_gpu(folder: Path, res, ctx: dict) -> list:
    """v0.2.111 PN-4: L0 + L1 of :mod:`vco_lib.gpu_verify` — the
    container's device (Linux) and the backend's device list — and, only
    when the context carries ``doctor.CTX_GPU_TEST_LOAD`` (the on-demand
    ``vco doctor``, never install's doctor phase; owner ruling 2026-12-16),
    L2: one short test load whose ``offloaded N/M layers to GPU`` line
    proves layers reach the GPU. One finding per layer that ran; install
    roots only (the local model server is the machine's, and its conditions
    live in the install root's ledger).

    L2 runs nowhere else, so ``local_models_gpu_not_offloading`` is
    doctor-owned and self-resolving (its entry is built by
    :func:`local_models_gpu_entry` through ``gpu_verify``'s one builder). L0
    and L1 are REPORTED-not-owned: ``compose_gpu_device_missing`` and
    ``local_models_gpu_unavailable`` are emitted and resolved by install and
    the session-start check, so this probe names them and their command but
    writes no row for them. The reading comes through the
    ``DoctorResolvers.local_models_gpu`` seam (default
    :func:`default_local_models_gpu`)."""
    from vco_lib import doctor as d
    from vco_lib import gpu_verify as gv

    if not _is_install_root(folder):
        return []
    found = res.resolve_local_models_gpu(test_load=bool(ctx.get(d.CTX_GPU_TEST_LOAD)))
    if found is None:
        return []
    gpu_row, runtime, verdicts = found
    findings = []
    for verdict in verdicts:
        problem = verdict.kind in (gv.GPU_MISSING, gv.GPU_NOT_OFFLOADING)
        status = (d.STATUS_PROBLEM if problem else
                  d.STATUS_UNKNOWN if verdict.kind == gv.GPU_UNKNOWN else d.STATUS_OK)
        entry = gv.verdict_deferral_entry(
            verdict, gpu_row, runtime=runtime, infra_dir=Path(folder) / "infrastructure",
        ) if problem else None
        # A SKIP (a CPU row: no GPU expected) is no problem to report, and no
        # evidence either: it maps to NO condition, so the doctor's
        # resolve-on-OK (`doctor.healthy_condition_ids`) can never clear
        # `local_models_gpu_not_offloading` without a test load's offload
        # line (Kimi review 2026-12-16 #5).
        cid = verdict.condition_id
        if verdict.kind == gv.GPU_SKIP:
            cid = ""
        findings.append(d.Finding(
            probe=f"local_models_gpu_{(verdict.layer or 'L1').lower()}",
            status=status,
            summary=verdict.detail,
            condition_id=cid,
            command=entry.command_to_apply if entry is not None else "",
            detail={"layer": verdict.layer, "kind": verdict.kind, "evidence": verdict.evidence,
                    "gpu": gpu_row.get("gpu"), "backend": gpu_row.get("backend"),
                    "runtime": runtime, "container": gpu_row.get("container_name") or ""},
        ))
    return findings


def local_models_gpu_entry(finding):
    """The ``local_models_gpu_not_offloading`` row an L2 problem finding owes
    — rebuilt through :func:`vco_lib.gpu_verify.l2_deferral_entry`, the one
    builder of that row."""
    from vco_lib import gpu_verify as gv

    detail = finding.detail or {}
    return gv.l2_deferral_entry(
        gv.GPUVerdict(gv.GPU_NOT_OFFLOADING, finding.summary, layer="L2"),
        gpu=str(detail.get("gpu") or "cpu"),
    )


def compose_override_pair_entry(finding):
    """The deferral the divergent-pair reading owes — the ONE builder in
    :func:`vco_lib.compose_override_pair.divergent_pairs_entry`, shared with
    the install-time rename pass."""
    from vco_lib import compose_override_pair as cop

    pairs = [(Path(a), Path(b)) for a, b in finding.detail.get("divergent") or []]
    return cop.divergent_pairs_entry(pairs, detected=finding.summary)
