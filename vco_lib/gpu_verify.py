# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""vco_lib.gpu_verify — did the GPU the spec asked for reach the container?

v0.2.101 (plan items 1 + 5). Every hardware-spec choice (GPU overlay,
embedding tier, low-resource, ROCm) was proven only up to the compose argv
or the ``.env`` write — never at the RUNNING container. On 2026-09-29 an
external docker-compose provider silently dropped the podman CDI device
``nvidia.com/gpu=all`` from the GPU overlay: ``vco_local_models`` started
CPU-only ("offloaded 0/29 layers to GPU"), ``install.py`` exited 0, and
nothing said so for days.

This module is the ONE post-start verifier (pure decision + ONE thin
probe, every dependency injectable):

* :func:`probe` asks the runtime what the container actually holds —
  ``<runtime> inspect`` over ``HostConfig.Devices`` (the device-node list,
  where podman's CDI spec lands) and, on docker only,
  ``HostConfig.DeviceRequests`` (where the compose GPU overlay's
  ``deploy.resources.reservations.devices`` block maps — the documented
  Docker Engine API shape; see :func:`probe`). Positive evidence from the
  container itself, not from the spec. A GPU-less container answers with
  empty/non-matching lists on BOTH fields; that is the incident's exact
  shape.
* :func:`decide` is the pure truth table: GPU not expected → ``skip`` (no
  check, no row); expected + device present → ``ok``; expected + the
  container answers with NO matching device → ``missing``; the probe could
  not tell (container absent, inspect failed, unparseable output) →
  ``unknown`` — and UNKNOWN DOES NOTHING (the conservative default; no
  ledger row on uncertainty).
* :func:`deferral_entry` renders the ``compose_gpu_device_missing`` row
  (registered in ``vco_lib/deferral_conditions.toml``) with the recipe
  that repairs it: a compose tool that keeps the CDI ``devices:`` spec,
  the nvidia-ctk CDI regeneration, the CDI refresh unit, the recreate
  command, the ``--update`` re-run.

Callers (no shell mirror — the wrappers shell into the CLI):

* install.py step 5 (``vco_lib.install_services_up.compose_up_step``):
  after a successful compose-up whose argv carried the GPU overlay, and
  BEFORE it when the detected provider cannot deliver CDI devices at all
  (a podman runtime whose only compose tool delegates to docker-compose);
* the GPU-safe wrappers ``scripts/launch-claude-mcp-stack.{sh,ps1}`` on
  their success path — including the CDI-wait CPU degrade — via
  ``python -m vco_lib.gpu_verify``.

v0.2.111 PN-4 adds two layers above that container check (L0), both for
the local model server (llama.cpp ``llama-server``), container or native:

* **L1** — does the BACKEND see the GPU? ``llama-server --list-devices``
  (``<runtime> exec <container> /app/llama-server`` or the native binary)
  must list a device whose name starts with the prefix of the row's ``gpu``
  kind (:data:`GPU_DEVICE_PREFIXES`). ``(none)`` or only other-kind devices
  → ``local_models_gpu_unavailable``.
* **L2** — did a LOADED model offload layers? Its ``/models`` child args
  carry a positive ``-ngl`` and its log says ``offloaded N/M layers to GPU``
  with N > 0. Otherwise → ``local_models_gpu_not_offloading``.

Where they run: every session start (``templates/hooks/ensure-containers.
{sh,ps1}`` → ``python -m vco_lib.gpu_verify --session``: L1, plus L0 for a
Linux container row, never L2; CPU rows probe nothing; the verdict is cached
in ``<install root>/.claude/state/local_models_gpu.json``) and ``vco doctor``
(``vco_lib.doctor_infra.probe_local_models_gpu``: L0 + L1 + L2 on demand).
"""
from __future__ import annotations

import argparse
import json
import platform
import re
import shlex
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from vco_lib import tool_search_dirs as _tsd
from vco_lib.deferral_report import DeferralEntry

__all__ = [
    "CID_COMPOSE_GPU_DEVICE_MISSING",
    "CID_LOCAL_MODELS_GPU_UNAVAILABLE", "CID_LOCAL_MODELS_GPU_NOT_OFFLOADING",
    "GPU_OK", "GPU_MISSING", "GPU_UNKNOWN", "GPU_SKIP", "GPU_NOT_OFFLOADING",
    "LOCAL_MODELS_CONTAINER", "OLLAMA_CONTAINER", "checked_container",
    "REASON_OVERLAY", "REASON_DEGRADED", "REASON_NO_CDI_TOOL",
    "GPUVerdict", "probe", "decide", "deferral_entry", "main",
    "GPU_DEVICE_PREFIXES", "GPU_STATE_REL", "parse_list_devices", "parse_l1", "probe_l1",
    "l1_deferral_entry", "check_l2", "probe_l2", "l2_deferral_entry", "container_gpu_kind",
    "verify_gpu", "resolve_gpu_row", "verdict_deferral_entry", "recorded_gpu_row",
    "local_models_gpu_state_path", "session", "session_runtime",
    "vendors_of_devices", "vendor_of_devices", "vendor_of_compose_service",
]

#: The registered deferral condition (deferral_conditions.toml).
CID_COMPOSE_GPU_DEVICE_MISSING = "compose_gpu_device_missing"
#: v0.2.111 PN-4 L1 (registered by the PN-3 lane) and L2.
CID_LOCAL_MODELS_GPU_UNAVAILABLE = "local_models_gpu_unavailable"
CID_LOCAL_MODELS_GPU_NOT_OFFLOADING = "local_models_gpu_not_offloading"

#: The local model server's canonical container — the compose files pin
#: ``container_name: vco_local_models``. Which container the check inspects is
#: :func:`checked_container`: the one the ``local_models`` row names.
LOCAL_MODELS_CONTAINER = "vco_local_models"
#: The pre-v0.2.111 name of the same constant, kept as a permanent alias
#: (the v0.2.111 rename keeps its old-name shims).
OLLAMA_CONTAINER = LOCAL_MODELS_CONTAINER


def checked_container(db_path: Optional[Path] = None) -> str:
    """The container the check inspects when the caller names none: the one
    the ``local_models`` service row names
    (:func:`vco_lib.service_endpoints.machine_managed_container`). Before
    install's v0.2.111 switch-over that is the Ollama-era ``vco_ollama`` —
    ``vco_local_models`` does not exist yet; after it, ``vco_local_models``."""
    from vco_lib.service_endpoints import machine_managed_container  # noqa: PLC0415

    return machine_managed_container("local_models", db_path)

GPU_OK = "ok"
GPU_MISSING = "missing"
GPU_UNKNOWN = "unknown"
GPU_SKIP = "skip"
GPU_NOT_OFFLOADING = "not-offloading"

#: Why the caller expects a GPU in the container (shapes the row's text).
REASON_OVERLAY = "overlay"            # the GPU overlay was applied
REASON_DEGRADED = "degraded"          # host has a GPU but compose fell back to CPU
REASON_NO_CDI_TOOL = "no-cdi-tool"    # the only compose tool drops CDI devices

_PROBE_TIMEOUT_S = 30

#: Host/device path prefixes that positively answer "a <vendor> GPU is in
#: the container". NVIDIA: the resolved CDI device nodes (the repaired
#: 2026-10-02 container lists /dev/nvidia0, /dev/nvidiactl, …) or the CDI
#: tag itself. AMD ROCm: the compute node /dev/kfd (unambiguous) or the
#: DRM render nodes /dev/dri (present on ROCm overlays).
_DEVICE_PREFIXES = {
    "nvidia": ("/dev/nvidia",),
    "amd": ("/dev/kfd", "/dev/dri"),
    "metal": (),
}
#: CDI vendor tags that may appear verbatim in the device list / inspect
#: output before the runtime resolves them to device nodes.
_CDI_TAGS = {
    "nvidia": ("nvidia.com/gpu",),
    "amd": ("amd.com/gpu",),
    "metal": (),
}


@dataclass(frozen=True)
class GPUVerdict:
    """``kind`` plus the human evidence line that produced it.

    ``layer`` and ``condition_id`` are populated by the L0/L1/L2 orchestration;
    the original L0-only callers' three positional fields keep their meaning.
    """

    kind: str
    detail: str = ""
    evidence: str = ""
    layer: str = ""
    condition_id: str = ""


def _vendor(gpu_vendor: Optional[str]) -> str:
    value = (gpu_vendor or "nvidia").lower()
    return value if value in ("amd", "metal") else "nvidia"


def _device_paths(devices: Any) -> list[str]:
    """Every host/container path the inspect JSON names, strings included."""
    paths: list[str] = []
    if isinstance(devices, list):
        for d in devices:
            if isinstance(d, dict):
                for key in ("PathOnHost", "PathInContainer"):
                    val = d.get(key)
                    if isinstance(val, str) and val:
                        paths.append(val)
            elif isinstance(d, str):
                paths.append(d)
    return paths


def _matching_device(paths: Sequence[str], raw: str, vendor: str) -> Optional[str]:
    prefixes = _DEVICE_PREFIXES[vendor]
    for p in paths:
        if any(p.startswith(pre) for pre in prefixes):
            return p
    for tag in _CDI_TAGS[vendor]:
        if tag in raw:
            return tag
    return None


def vendors_of_devices(devices: Any) -> tuple[str, ...]:
    """EVERY GPU vendor a device list positively names, sorted: ``"amd"``
    for the ROCm compute node ``/dev/kfd`` or an ``amd.com/gpu`` CDI tag,
    ``"nvidia"`` for a ``/dev/nvidia*`` node or an ``nvidia.com/gpu`` CDI
    tag; ``()`` when it names none (``/dev/dri`` alone: Intel and AMD both
    expose it). Both vendors in one list is evidence of BOTH — a caller
    that must pick one overlay refuses on it
    (:func:`vco_lib.service_adoption.choose_gpu_vendor`)."""
    named: set[str] = set()
    for p in _device_paths(devices):
        if p.startswith("/dev/kfd") or "amd.com/gpu" in p:
            named.add("amd")
        if p.startswith("/dev/nvidia") or "nvidia.com/gpu" in p:
            named.add("nvidia")
    return tuple(sorted(named))


def vendor_of_devices(devices: Any) -> Optional[str]:
    """The GPU vendor a container's (or a compose stanza's) DEVICE list
    positively names, or ``None``: ``"amd"`` for the ROCm compute node
    ``/dev/kfd`` or an ``amd.com/gpu`` CDI tag, ``"nvidia"`` for a
    ``/dev/nvidia*`` node or an ``nvidia.com/gpu`` CDI tag. ``/dev/dri``
    alone names no vendor (Intel and AMD both expose it), and a list naming
    BOTH vendors is ambiguous → ``None``. Accepts the ``inspect
    .HostConfig.Devices`` dicts and plain compose ``devices:`` strings
    (``/dev/kfd:/dev/kfd``, ``nvidia.com/gpu=all``)."""
    named = vendors_of_devices(devices)
    return named[0] if len(named) == 1 else None


def vendor_of_compose_service(stanza: Any) -> Optional[str]:
    """The GPU vendor a compose SERVICE stanza positively declares, or
    ``None``: its ``devices:`` list (:func:`vendor_of_devices`) and its
    ``deploy.resources.reservations.devices`` requests (``driver: nvidia`` /
    ``amd``-family, or a vendor CDI tag in ``device_ids``). Both vendors
    named → ``None`` (ambiguous, never a guess)."""
    if not isinstance(stanza, Mapping):
        return None
    named: set[str] = set()
    direct = vendor_of_devices(stanza.get("devices"))
    if direct:
        named.add(direct)
    deploy = stanza.get("deploy")
    resources = deploy.get("resources") if isinstance(deploy, Mapping) else None
    reservations = resources.get("reservations") if isinstance(resources, Mapping) else None
    requests = reservations.get("devices") if isinstance(reservations, Mapping) else None
    for req in requests if isinstance(requests, list) else []:
        if isinstance(req, Mapping):
            vendor = _request_vendor({"Driver": req.get("driver"),
                                      "DeviceIDs": req.get("device_ids")})
            if vendor:
                named.add(vendor)
    return named.pop() if len(named) == 1 else None


def _request_vendor(req: Mapping) -> Optional[str]:
    """The vendor ONE DeviceRequest names, when it names one: the ``Driver``
    (``nvidia`` / ``amd``-family per the Docker Engine API's documented
    driver strings) or a CDI-style vendor tag in ``DeviceIDs``
    (``nvidia.com/gpu=…`` / ``amd.com/gpu=…``). ``None`` = the request
    carries NO vendor evidence (empty driver, no vendor ids) — a bare
    capability request docker satisfies with whatever GPU the host has.

    Only THIS request's fields are read — never the whole inspect payload —
    so one request's tag cannot satisfy another's vendor question."""
    driver = str(req.get("Driver") or "").lower()
    if driver == "nvidia":
        return "nvidia"
    if driver in ("amd", "rocm", "amdgpu"):
        return "amd"
    ids = req.get("DeviceIDs")
    id_str = " ".join(str(i) for i in ids) if isinstance(ids, list) else ""
    if "nvidia.com/gpu" in id_str:
        return "nvidia"
    if "amd.com/gpu" in id_str:
        return "amd"
    return None


def _request_matches(req: Mapping, vendor: str) -> Optional[bool]:
    """Does ONE docker DeviceRequest (Engine API ``HostConfig.
    DeviceRequests``: ``Driver`` / ``Count`` / ``DeviceIDs`` /
    ``Capabilities`` / ``Options``) ask for THIS vendor's GPU?

    Tri-state, and vendor-discriminating by design (SF-2):

    * ``True`` — the request names THIS vendor's GPU: ``Driver: nvidia`` /
      an ``nvidia.com/gpu`` device id for nvidia, the amd driver family or
      an ``amd.com/gpu`` id for amd (:func:`_request_vendor`).
    * ``False`` — the request names a DIFFERENT vendor, or names none and
      asks for no GPU capability at all: it cannot be this vendor's device,
      so it never satisfies the expectation (the false-ok SF-2 named).
    * ``None`` — the request asks for a bare ``gpu`` capability but carries
      NO vendor evidence (empty ``Driver``, no vendor ``DeviceIDs``).
      Docker allocates whichever GPU the host has, so the probe cannot tell
      whose device this is: the CALLER answers ``unknown`` (no ledger row)
      — never a false ``ok``, never a false ``missing``."""
    named = _request_vendor(req)
    if named is not None:
        return named == vendor
    caps = req.get("Capabilities")
    flat_caps = {str(c).lower() for row in caps if isinstance(row, list)
                 for c in row} if isinstance(caps, list) else set()
    return None if "gpu" in flat_caps else False


def _request_evidence(req: Mapping) -> str:
    driver = str(req.get("Driver") or "")
    caps = req.get("Capabilities")
    flat_caps = [str(c) for row in caps if isinstance(row, list)
                 for c in row] if isinstance(caps, list) else []
    count = req.get("Count")
    parts = [f"driver={driver or '?'}"]
    if flat_caps:
        parts.append(f"capabilities={','.join(flat_caps)}")
    if count is not None:
        parts.append(f"count={count}")
    return " ".join(parts)


def probe(
    runtime: str,
    container: Optional[str] = None,
    gpu_vendor: Optional[str] = None,
    *,
    run: Optional[Callable[..., Any]] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
    timeout_s: int = _PROBE_TIMEOUT_S,
) -> GPUVerdict:
    """ONE thin probe: what does ``<runtime> inspect`` say the container
    holds? ``ok`` / ``missing`` (positive answers) / ``unknown`` (the probe
    could not tell — never a verdict on uncertainty).

    TWO inspect fields, because the runtimes attach GPUs differently:

    * ``HostConfig.Devices`` — the device-node list. This is where PODMAN's
      CDI spec lands (resolved into ``/dev/nvidia*`` entries; the CDI tag
      itself may appear verbatim). Podman's inspect HAS no
      ``DeviceRequests`` field (verified live: the template errors with
      "can't evaluate field DeviceRequests"), so podman never asks.
    * ``HostConfig.DeviceRequests`` — docker's DeviceRequest objects
      (``Driver`` / ``Count`` / ``DeviceIDs`` / ``Capabilities`` /
      ``Options``), the documented Docker Engine API shape exposed by
      ``docker inspect`` (https://docs.docker.com/engine/api/ —
      ContainerInspect's ``HostConfig.DeviceRequests``). The docker compose
      GPU overlay's ``deploy.resources.reservations.devices`` block maps
      HERE, not into ``Devices``
      (https://docs.docker.com/compose/how-ts/gpu/) — so a correct
      docker+NVIDIA container answers ``[]`` for devices and holds its GPU
      in a request with ``Driver: "nvidia"`` (or an ``nvidia.com/gpu`` id);
      a request that asks for a bare ``gpu`` capability with no vendor
      evidence is ambiguous and answers ``unknown`` (never a false ``ok``).
      Only docker asks, and only when the device list alone did not answer.

    *container*: default :func:`checked_container` (the row's container).
    """
    container = container or checked_container()
    vendor = _vendor(gpu_vendor)
    if vendor == "metal":
        return GPUVerdict(GPU_SKIP, "Metal uses the native server; container L0 does not apply")
    _run = run or _tsd.run
    exe = (which or _tsd.which)(runtime) or runtime

    def _inspect(field_fmt: str) -> "GPUVerdict | str":
        """One inspect call: the raw answer, or an ``unknown`` verdict."""
        try:
            res = _run([exe, "inspect", "--format", field_fmt, container],
                       capture_output=True, text=True, timeout=timeout_s)
        except (subprocess.TimeoutExpired, OSError) as exc:
            return GPUVerdict(GPU_UNKNOWN, f"`{runtime} inspect {container}` could not run ({exc})")
        if res.returncode != 0:
            err = (res.stderr or "").strip().splitlines()
            tail = err[-1] if err else f"exit {res.returncode}"
            return GPUVerdict(GPU_UNKNOWN, f"`{runtime} inspect {container}` failed: {tail}")
        raw = (res.stdout or "").strip()
        if not raw:
            # rc 0 but no output is an anomalous answer, not evidence of a
            # GPU-less container — never a verdict on it.
            return GPUVerdict(GPU_UNKNOWN, f"`{runtime} inspect {container}` printed nothing")
        return raw

    def _parse(raw: str) -> "list | None":
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, list) else None

    got = _inspect("{{json .HostConfig.Devices}}")
    if isinstance(got, GPUVerdict):
        return got
    devices = _parse(got)
    if devices is None:
        return GPUVerdict(GPU_UNKNOWN, f"`{runtime} inspect {container}` printed unparseable JSON")
    hit = _matching_device(_device_paths(devices), got, vendor)
    if hit is not None:
        return GPUVerdict(GPU_OK, f"{container} holds the {vendor} device {hit}", evidence=hit)

    requests: list = []
    raw_requests = ""
    if runtime == "docker":
        got_req = _inspect("{{json .HostConfig.DeviceRequests}}")
        if isinstance(got_req, GPUVerdict):
            return got_req
        parsed_req = _parse(got_req)
        if parsed_req is None:
            return GPUVerdict(GPU_UNKNOWN,
                              f"`{runtime} inspect {container}` printed unparseable device requests")
        requests, raw_requests = parsed_req, got_req
        ambiguous: Optional[Mapping] = None
        for req in requests:
            if not isinstance(req, dict):
                continue
            matched = _request_matches(req, vendor)
            if matched is True:
                return GPUVerdict(GPU_OK,
                                  f"{container} asks for the {vendor} GPU via a device request "
                                  f"({_request_evidence(req)})",
                                  evidence=raw_requests[:400])
            if matched is None:
                ambiguous = req
        if ambiguous is not None:
            # A bare `gpu` capability with no vendor evidence: the request
            # cannot be another vendor's (docker allocates whatever GPU the
            # host has), but it also cannot be positively confirmed as THIS
            # vendor's — so answer unknown and record NOTHING (SF-2).
            return GPUVerdict(
                GPU_UNKNOWN,
                f"{container} asks for a GPU via a device request with no vendor "
                f"evidence ({_request_evidence(ambiguous)}) — cannot tell whether it is "
                f"the expected {vendor} device",
                evidence=raw_requests[:400])

    named = ", ".join(_device_paths(devices)) or "(none)"
    if runtime == "docker":
        req_named = ", ".join(_request_evidence(r) for r in requests if isinstance(r, dict)) or "(none)"
        return GPUVerdict(
            GPU_MISSING,
            f"{container} exposes no {vendor} GPU device — devices: {named}; "
            f"device requests: {req_named}",
            evidence=(got + " | " + raw_requests)[:400],
        )
    return GPUVerdict(
        GPU_MISSING,
        f"{container} exposes no {vendor} GPU device — inspect lists: {named}",
        evidence=got[:400],
    )


def decide(gpu_expected: bool, verdict: GPUVerdict) -> GPUVerdict:
    """The pure truth table. Not expected → ``skip`` (no check was owed);
    otherwise the probe's verdict stands — ``unknown`` stays ``unknown``
    and the CALLER must do nothing on it."""
    if not gpu_expected:
        return GPUVerdict(GPU_SKIP, "no GPU was expected in the container")
    return verdict


#: Why the GPU was expected — one line per caller shape, rendered into the
#: ledger row's ``detected`` text.
_REASON_TEXT = {
    REASON_OVERLAY: "The GPU compose overlay was applied, but the running container "
                    "holds no GPU device.",
    REASON_DEGRADED: "The host reports an NVIDIA GPU, but the stack composed "
                     "CPU-only (the CDI spec was not ready within the wait).",
    REASON_NO_CDI_TOOL: "This podman host has no compose tool that keeps the CDI "
                        "`devices:` spec (only a docker-compose delegate) — the "
                        "overlay's GPU device cannot reach the container.",
}


def _overlay_name(runtime: str, gpu_vendor: Optional[str]) -> str:
    """The overlay name the recipe recreates with (display only — the
    SELECTION rule stays in :mod:`vco_lib.compose_provider`)."""
    stem = "podman-compose" if runtime == "podman" else "docker-compose"
    if _vendor(gpu_vendor) != "amd":
        return f"{stem}.gpu.yml"
    from vco_lib.compose_provider import AMD_BACKEND_VULKAN, amd_gpu_backend  # noqa: PLC0415

    return f"{stem}.vulkan.yml" if amd_gpu_backend() == AMD_BACKEND_VULKAN else f"{stem}.rocm.yml"


def _recipe(runtime: str, container: str, gpu_vendor: Optional[str],
            infra_dir: Optional[Path], rerun_cmd: str) -> str:
    vendor = _vendor(gpu_vendor)
    overlay = _overlay_name(runtime, gpu_vendor)
    infra = str(infra_dir) if infra_dir else "<infrastructure dir>"
    if vendor == "amd":
        prep = ("# a compose tool that keeps the devices: spec (podman hosts), then\n"
                "# make sure the ROCm compute nodes exist on the host (amdgpu + ROCm):\n"
                "ls /dev/kfd /dev/dri/*\n")
        tool = "podman-compose" if runtime == "podman" else "docker compose"
    elif runtime == "docker":
        prep = ("# Docker needs the NVIDIA Container Toolkit integrated with the daemon:\n"
                "sudo nvidia-ctk runtime configure --runtime=docker\n"
                "sudo systemctl restart docker\n")
        tool = "docker compose"
    else:
        prep = ("# 1. a compose tool that keeps the CDI `devices:` spec (if missing):\n"
                "pip install --user podman-compose\n"
                "# 2. regenerate the CDI spec and keep it fresh across driver updates:\n"
                "sudo nvidia-ctk cdi generate --output=/var/run/cdi/nvidia.yaml\n"
                "systemctl enable --now nvidia-cdi-refresh.path 2>/dev/null || true\n")
        tool = "podman-compose"
    return (
        f"{prep}"
        f"# 3. recreate the stack with the GPU overlay (run inside {infra}):\n"
        f"cd {infra}\n"
        f"{tool} -f docker-compose.yml -f {overlay} --profile gpu up -d --force-recreate local_models\n"
        f"# 4. verify the device reached the container, then re-run:\n"
        f"{runtime} inspect --format '{{{{json .HostConfig.Devices}}}}' {container}   "
        f"# must list a {vendor} device\n"
        f"{rerun_cmd}"
    )


def deferral_entry(
    verdict: GPUVerdict,
    *,
    reason: str = REASON_OVERLAY,
    runtime: str = "podman",
    container: Optional[str] = None,
    gpu_vendor: Optional[str] = None,
    infra_dir: Optional[Path] = None,
    rerun_cmd: str = "python install.py --update",
) -> Optional[DeferralEntry]:
    """The ``compose_gpu_device_missing`` row for a ``missing`` verdict —
    ``None`` for every other kind (``unknown`` does NOTHING). *container*:
    default :func:`checked_container`."""
    if verdict.kind != GPU_MISSING:
        return None
    container = container or checked_container()
    why = _REASON_TEXT.get(reason, _REASON_TEXT[REASON_OVERLAY])
    return DeferralEntry(
        condition_id=CID_COMPOSE_GPU_DEVICE_MISSING,
        title="Container runs CPU-only — the GPU never reached it",
        detected=(f"{why} Evidence from the running container: {verdict.detail}"),
        why_deferred=("The local model server serves every embedding on the CPU in this state (the "
                      "2026-09-29 incident ran silently CPU-only for days). The "
                      "container is left exactly as it is; the recipe recreates it "
                      "with a compose tool that keeps the GPU device spec."),
        command_to_apply=_recipe(runtime, container, gpu_vendor, infra_dir, rerun_cmd),
        severity="warning",
        kg_node_refs=[],
    )


# ---------------------------------------------------------------------------
# v0.2.111 PN-4 — L1 (does the BACKEND see the GPU?) and L2 (did a LOADED
# model offload layers to it?), plan PLAN-V02111-NATIVE-GPU §5. L0 above stays
# the container-device check; all three share GPUVerdict and the rule that
# UNKNOWN writes nothing.
# ---------------------------------------------------------------------------

#: The session verdict cache, beside the install record
#: (``vco_lib.embedding_pull_plan.RECORD_REL``) under the install root's
#: git-excluded ``.claude/state/``. The Services page reads it (PN-6).
GPU_STATE_REL = Path(".claude") / "state" / "local_models_gpu.json"

#: Device-name prefixes ``llama-server --list-devices`` prints per ``gpu``
#: kind of the record. Only ``CUDA`` is verified on hardware (``CUDA0``, this
#: lane's on-machine L1). The HIP build of ggml-cuda registers its devices
#: under ``GGML_CUDA_NAME`` = ``ROCm``, and ggml-metal names its device
#: ``MTL<n>``; the plan's spellings ``HIP`` / ``Metal`` are kept beside them.
#: Must match ``[backends.*].device_prefixes`` in
#: ``vco_lib/local_model_server/native_assets.toml`` (PN-3).
GPU_DEVICE_PREFIXES: Mapping[str, tuple[str, ...]] = {
    "cuda": ("CUDA",),
    "hip": ("ROCm", "HIP"),
    "vulkan": ("Vulkan",),
    "metal": ("MTL", "Metal"),
}

#: The L0 container vendor a ``gpu`` kind implies (Linux container rows only).
_GPU_L0_VENDORS = {"cuda": "nvidia", "hip": "amd", "vulkan": "amd"}

#: The ``gpu`` kind the local model container's IMAGE serves, by image tag
#: (``infrastructure/docker-compose.yml`` ships the CPU ``:server`` image; the
#: GPU overlays swap in ``:server-cuda`` / ``:server-rocm`` /
#: ``:server-vulkan``). A container install records no ``gpu``; the image the
#: running container was created from is the overlay choice install made.
_IMAGE_TAG_GPU = (
    (":server-cuda", "cuda"),
    (":server-rocm", "hip"),
    (":server-vulkan", "vulkan"),
    (":server@", "cpu"),
)

#: ``  NAME: DESC (N MiB, M MiB free)`` — ``common/arg.cpp``'s printer.
_DEVICE_LINE = re.compile(r"^\s+([A-Za-z][A-Za-z0-9_]*):\s+(.+?)\s+\((\d+) MiB,\s*(\d+) MiB free\)\s*$")
#: ``load_tensors: offloaded 25/25 layers to GPU`` — llama.cpp's model loader;
#: printed only at log verbosity >= 4 (b13043; see :func:`check_l2`).
_OFFLOADED_LINE = re.compile(r"offloaded\s+(\d+)\s*/\s*(\d+)\s+layers\s+to\s+GPU")
#: The router prefixes every line of a child server with ``[<child port>]``.
_CHILD_PREFIX = re.compile(r"^\[(\d+)\]\s?")


def _gpu_kind(gpu: Optional[str]) -> str:
    return (gpu or "cpu").strip().lower()


def parse_list_devices(text: str) -> Optional[list[str]]:
    """Device names from ``llama-server --list-devices``: the indented block
    after ``Available devices:``, one ``NAME: DESC (N MiB, M MiB free)`` line
    per device or ``(none)`` (CPU-type devices are never printed).

    ``[]`` for ``(none)``; ``None`` when the output is no device list (no
    block, a block with no parseable entry, or ``(none)`` beside devices) —
    the caller's UNKNOWN. The one parser for the container (``exec``) and the
    native probe; same contract as PN-3's ``native.parse_list_devices``, which
    the merge folds into this one."""
    lines = (text or "").splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip() == "Available devices:"), None)
    if start is None:
        return None
    names: list[str] = []
    none_seen = False
    for line in lines[start + 1:]:
        if not line.strip() or not line.startswith((" ", "\t")):
            break
        if line.strip() == "(none)":
            none_seen = True
            continue
        match = _DEVICE_LINE.match(line)
        if match:
            names.append(match.group(1))
    if none_seen and names:
        return None
    if not names and not none_seen:
        return None
    return names


def parse_l1(output: str, gpu: str) -> GPUVerdict:
    """L1 verdict for the row's ``gpu`` kind: OK when a listed device name
    starts with one of :data:`GPU_DEVICE_PREFIXES`; MISSING for ``(none)`` or
    only other-kind devices (a software Vulkan device never satisfies a CUDA
    row); UNKNOWN when the output is no device list; SKIP for a CPU row."""
    kind = _gpu_kind(gpu)
    if kind == "cpu":
        return GPUVerdict(GPU_SKIP, "L1: CPU row, no GPU device expected", layer="L1",
                          condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE)
    prefixes = GPU_DEVICE_PREFIXES.get(kind)
    if prefixes is None:
        return GPUVerdict(GPU_UNKNOWN, f"L1: unknown local-models gpu kind {gpu!r}", layer="L1",
                          condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE)
    devices = parse_list_devices(output)
    if devices is None:
        return GPUVerdict(GPU_UNKNOWN, "L1: llama-server printed no readable device list",
                          layer="L1", condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE)
    if not devices:
        return GPUVerdict(GPU_MISSING, f"L1: llama-server lists no device ((none)); a {kind} "
                          f"device ({'/'.join(prefixes)}…) was expected",
                          evidence="(none)", layer="L1",
                          condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE)
    matches = [name for name in devices if name.startswith(prefixes)]
    if matches:
        return GPUVerdict(GPU_OK, f"L1: llama-server sees {', '.join(matches)} ({kind})",
                          evidence=", ".join(matches), layer="L1",
                          condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE)
    return GPUVerdict(GPU_MISSING, f"L1: llama-server lists {', '.join(devices)} — none of "
                      f"them a {kind} device ({'/'.join(prefixes)}…)",
                      evidence=", ".join(devices), layer="L1",
                      condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE)


def _failed_tail(result: Any) -> str:
    lines = (result.stderr or "").strip().splitlines()
    return lines[-1] if lines else f"exit {result.returncode}"


def probe_l1(
    gpu: str,
    *,
    runtime: str = "podman",
    container: Optional[str] = None,
    exe: "Optional[Path | str]" = None,
    run: Optional[Callable[..., Any]] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
    timeout_s: int = _PROBE_TIMEOUT_S,
) -> GPUVerdict:
    """Run ``--list-devices`` and apply :func:`parse_l1`: the native binary
    when *exe* is given, else ``<runtime> exec <container> /app/llama-server``.
    A CPU row spawns nothing. A probe that cannot run is UNKNOWN."""
    if _gpu_kind(gpu) == "cpu":
        return parse_l1("", gpu)
    _run = run or _tsd.run
    if exe is not None:
        argv = [str(exe), "--list-devices"]
        label = f"`{exe} --list-devices`"
    else:
        container = container or checked_container()
        runtime_exe = (which or _tsd.which)(runtime) or runtime
        argv = [runtime_exe, "exec", container, "/app/llama-server", "--list-devices"]
        label = f"`{runtime} exec {container} /app/llama-server --list-devices`"
    try:
        result = _run(argv, capture_output=True, text=True, timeout=timeout_s)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return GPUVerdict(GPU_UNKNOWN, f"L1: {label} could not run ({exc})", layer="L1",
                          condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE)
    if result.returncode != 0:
        return GPUVerdict(GPU_UNKNOWN, f"L1: {label} failed: {_failed_tail(result)}", layer="L1",
                          condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE)
    return parse_l1(result.stdout or "", gpu)


#: Per-kind remedy for an L1 MISSING (plan §5: driver, runtime, device node,
#: gfx id). VCO never installs graphics drivers.
_L1_REMEDY = {
    "cuda": ("Check the NVIDIA driver (`nvidia-smi`). In a podman container the CDI spec must be "
             "current (`sudo nvidia-ctk cdi generate --output=/var/run/cdi/nvidia.yaml`); the "
             "native Windows build needs driver 528.33 or newer."),
    "hip": ("Check that the ROCm kernel driver is loaded and that your user can open /dev/kfd and "
            "/dev/dri (`sudo usermod -aG video,render $USER`, then log in again). A card ROCm does "
            "not support may need a gfx override: set VCT_ROCM_GFX_VERSION (for example 10.3.0 on "
            "RDNA2) and re-run the update."),
    "vulkan": ("Check the GPU's Vulkan driver (`vulkaninfo --summary`) and that your user can open "
               "/dev/dri (`sudo usermod -aG video,render $USER`, then log in again). A software "
               "renderer (llvmpipe) does not count."),
    "metal": "Check that this Mac exposes a Metal GPU (System Information → Graphics/Displays).",
}


def _l1_check_command(row_backend: str, runtime: str, container: str, exe: Optional[str]) -> str:
    if row_backend == "native" and exe:
        return f"{exe} --list-devices"
    return f"{runtime} exec {container} /app/llama-server --list-devices"


def l1_deferral_entry(
    verdict: GPUVerdict,
    *,
    gpu: str = "cuda",
    runtime: str = "podman",
    container: Optional[str] = None,
    backend: str = "container",
    exe: Optional[str] = None,
) -> Optional[DeferralEntry]:
    """The ``local_models_gpu_unavailable`` row for an L1 MISSING; every other
    kind (UNKNOWN included) writes nothing."""
    if verdict.kind != GPU_MISSING:
        return None
    kind = _gpu_kind(gpu)
    container = container or checked_container()
    return DeferralEntry(
        condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE,
        title="Local model server cannot see its GPU",
        detected=(f"This install's local model server is the {kind} build, but llama-server "
                  f"does not list a {kind} device, so it serves on the CPU. {verdict.detail}"),
        why_deferred=(f"{_L1_REMEDY.get(kind, '')} VCO does not install or change graphics "
                      "drivers itself. The next session start re-checks and clears this entry "
                      "once the device is listed."),
        command_to_apply=(f"{_l1_check_command(backend, runtime, container, exe)}\n"
                          "python install.py --update"),
        severity="warning",
        kg_node_refs=[],
    )


def _model_args(entry: Mapping[str, Any]) -> Any:
    status = entry.get("status")
    if isinstance(status, Mapping) and "args" in status:
        return status["args"]
    return entry.get("args")


def _model_loaded(entry: Mapping[str, Any]) -> bool:
    status = entry.get("status")
    if isinstance(status, Mapping):
        return str(status.get("value", "")).lower() == "loaded"
    return isinstance(status, str) and status.lower() == "loaded"


def _arg_list(raw_args: Any) -> Optional[list[str]]:
    if isinstance(raw_args, str):
        try:
            return shlex.split(raw_args)
        except ValueError:
            return None
    if isinstance(raw_args, Sequence):
        return [str(arg) for arg in raw_args]
    return None


def _arg_value(args: Sequence[str], names: Sequence[str]) -> Optional[str]:
    """The LAST value given for any of *names* (``--x v`` or ``--x=v``)."""
    value: Optional[str] = None
    for index, arg in enumerate(args):
        if arg in names:
            value = args[index + 1] if index + 1 < len(args) else None
            continue
        for name in names:
            if arg.startswith(name + "="):
                value = arg.split("=", 1)[1]
    return value


def _positive_int(value: Optional[str]) -> bool:
    try:
        return value is not None and int(value) > 0
    except ValueError:
        return False


def _child_log_lines(log_text: str, port: Optional[str]) -> list[str]:
    """The log lines of ONE child: the router tags each child line with
    ``[<port>]``. A log with no such tags (a single, non-router server) is
    all one child's; a router log without this child's tag has none."""
    lines = (log_text or "").splitlines()
    if port:
        tag = f"[{port}]"
        own = [_CHILD_PREFIX.sub("", line, count=1) for line in lines if line.startswith(tag)]
        if own:
            return own
    if any(_CHILD_PREFIX.match(line) for line in lines):
        return []
    return lines


def _l2_one(entry: Mapping[str, Any], log_text: str) -> GPUVerdict:
    name = str(entry.get("id") or "?")
    args = _arg_list(_model_args(entry))
    if args is None:
        return GPUVerdict(GPU_UNKNOWN, f"L2: {name}: /models carries no readable child args",
                          layer="L2", condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING)
    ngl = _arg_value(args, ("-ngl", "--n-gpu-layers", "--gpu-layers"))
    if not _positive_int(ngl):
        return GPUVerdict(GPU_NOT_OFFLOADING,
                          f"L2: {name} was started with "
                          f"{'no -ngl/--n-gpu-layers' if ngl is None else f'--n-gpu-layers {ngl}'}"
                          " — it runs on the CPU",
                          evidence=f"n-gpu-layers={ngl}", layer="L2",
                          condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING)
    port = _arg_value(args, ("--port",))
    found = [m for line in _child_log_lines(log_text, port) for m in _OFFLOADED_LINE.finditer(line)]
    if not found:
        return GPUVerdict(GPU_UNKNOWN,
                          f"L2: {name} requests {ngl} GPU layers, but its log has no "
                          "'offloaded N/M layers to GPU' line (llama-server prints it only at "
                          "log verbosity 4 or more)",
                          layer="L2", condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING)
    last = found[-1]  # the latest load of this child
    if int(last.group(1)) > 0:
        return GPUVerdict(GPU_OK, f"L2: {name}: {last.group(0)}", evidence=last.group(0),
                          layer="L2", condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING)
    return GPUVerdict(GPU_NOT_OFFLOADING, f"L2: {name} requests {ngl} GPU layers, but the log "
                      f"says {last.group(0)}", evidence=last.group(0), layer="L2",
                      condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING)


def check_l2(models: Any, log_text: str, gpu: str) -> GPUVerdict:
    """L2 for every LOADED model of ``GET /models``: its child args carry a
    positive ``-ngl``/``--n-gpu-layers`` AND that child's log reports a
    positive ``offloaded N/M layers to GPU``.

    NOT_OFFLOADING when any loaded model lacks a positive layer count or its
    latest offload line says 0; OK when every loaded model is proven; UNKNOWN
    otherwise — nothing loaded, an unreadable response, or no offload line
    (llama-server b13043 prints it only at verbosity >= 4, so a server at the
    default verbosity 3 cannot confirm and is never reported as failing)."""
    if _gpu_kind(gpu) == "cpu":
        return GPUVerdict(GPU_SKIP, "L2: CPU row, no GPU layers expected", layer="L2",
                          condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING)
    try:
        payload = json.loads(models) if isinstance(models, (str, bytes)) else models
    except ValueError:
        payload = None
    entries = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(entries, list):
        return GPUVerdict(GPU_UNKNOWN, "L2: /models answered no data list", layer="L2",
                          condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING)
    loaded = [e for e in entries if isinstance(e, Mapping) and _model_loaded(e)]
    if not loaded:
        return GPUVerdict(GPU_UNKNOWN, "L2: no model is loaded right now (nothing to confirm)",
                          layer="L2", condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING)
    verdicts = [_l2_one(entry, log_text) for entry in loaded]
    bad = [v for v in verdicts if v.kind == GPU_NOT_OFFLOADING]
    if bad:
        return GPUVerdict(GPU_NOT_OFFLOADING, "; ".join(v.detail for v in bad),
                          evidence="; ".join(v.evidence for v in bad), layer="L2",
                          condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING)
    kind = GPU_OK if all(v.kind == GPU_OK for v in verdicts) else GPU_UNKNOWN
    return GPUVerdict(kind, "; ".join(v.detail for v in verdicts),
                      evidence="; ".join(v.evidence for v in verdicts if v.evidence), layer="L2",
                      condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING)


def _fetch_text(url: str, timeout_s: int) -> str:
    with urllib.request.urlopen(url, timeout=timeout_s) as response:  # noqa: S310 — the local model server's own URL
        return response.read().decode("utf-8")


def probe_l2(
    gpu: str,
    *,
    models: Any = None,
    log_text: Optional[str] = None,
    runtime: str = "podman",
    container: Optional[str] = None,
    base_url: Optional[str] = None,
    run: Optional[Callable[..., Any]] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
    fetch: Optional[Callable[[str], Any]] = None,
    timeout_s: int = _PROBE_TIMEOUT_S,
) -> GPUVerdict:
    """``GET <base_url>/models`` plus the server log — ``<runtime> logs
    <container>``, or *log_text* (the native supervisor's capture) — into
    :func:`check_l2`. A CPU row reads nothing."""
    if _gpu_kind(gpu) == "cpu":
        return check_l2(None, "", gpu)
    if models is None:
        if base_url is None:
            from vco_lib.service_endpoints import machine_service_urls  # noqa: PLC0415

            base_url = str(machine_service_urls()["local_models_url"])
        url = base_url.rstrip("/") + "/models"
        try:
            models = fetch(url) if fetch is not None else _fetch_text(url, timeout_s)
        except (OSError, ValueError) as exc:
            return GPUVerdict(GPU_UNKNOWN, f"L2: GET {url} failed: {exc}", layer="L2",
                              condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING)
    if log_text is None:
        container = container or checked_container()
        _run = run or _tsd.run
        argv = [(which or _tsd.which)(runtime) or runtime, "logs", container]
        try:
            result = _run(argv, capture_output=True, text=True, timeout=timeout_s)
        except (subprocess.TimeoutExpired, OSError) as exc:
            return GPUVerdict(GPU_UNKNOWN, f"L2: `{runtime} logs {container}` could not run ({exc})",
                              layer="L2", condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING)
        if result.returncode != 0:
            return GPUVerdict(GPU_UNKNOWN, f"L2: `{runtime} logs {container}` failed: "
                              f"{_failed_tail(result)}", layer="L2",
                              condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING)
        # The server logs to stderr; `<runtime> logs` replays it on stderr too.
        log_text = (result.stdout or "") + (result.stderr or "")
    return check_l2(models, log_text or "", gpu)


def l2_deferral_entry(
    verdict: GPUVerdict,
    *,
    gpu: str = "cuda",
    runtime: str = "podman",
    container: Optional[str] = None,
    backend: str = "container",
) -> Optional[DeferralEntry]:
    """The ``local_models_gpu_not_offloading`` row for an L2 NOT_OFFLOADING;
    every other kind writes nothing."""
    if verdict.kind != GPU_NOT_OFFLOADING:
        return None
    container = container or checked_container()
    logs = (f"{runtime} logs {container}" if backend != "native"
            else "# the native server's log: the hub log under ~/.vct/logs/")
    return DeferralEntry(
        condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING,
        title="A local model is loaded without its GPU layers",
        detected=(f"The {_gpu_kind(gpu)} device is there, but a loaded model is not using it, "
                  f"so it runs on the CPU. {verdict.detail}"),
        why_deferred=("Usually the GPU memory was full when the model loaded. Free GPU memory "
                      "(close other GPU programs) or pick a smaller local chat model, then run "
                      "`vco doctor` again; if it persists, report it with the log below."),
        command_to_apply=f"{logs}\nvco doctor",
        severity="warning",
        kg_node_refs=[],
    )


def container_gpu_kind(
    runtime: str,
    container: Optional[str] = None,
    *,
    run: Optional[Callable[..., Any]] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
    timeout_s: int = _PROBE_TIMEOUT_S,
) -> Optional[str]:
    """The ``gpu`` kind the running local model container's image serves
    (:data:`_IMAGE_TAG_GPU`), or ``None`` when that cannot be read."""
    container = container or checked_container()
    _run = run or _tsd.run
    argv = [(which or _tsd.which)(runtime) or runtime, "inspect", "--format",
            "{{.Config.Image}}", container]
    try:
        result = _run(argv, capture_output=True, text=True, timeout=timeout_s)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    image = (result.stdout or "").strip()
    for tag, kind in _IMAGE_TAG_GPU:
        if tag in image:
            return kind
    if image.endswith(":server"):
        return "cpu"
    return None


def verify_gpu(
    row: Mapping[str, Any],
    *,
    include_l0: bool,
    include_l2: bool,
    runtime: str = "podman",
    run: Optional[Callable[..., Any]] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
    fetch: Optional[Callable[[str], Any]] = None,
    platform_name: Optional[str] = None,
) -> list[GPUVerdict]:
    """Run the requested layers for one local-models row (``gpu``,
    ``backend``, ``exe``, ``container_name``; :func:`resolve_gpu_row`)."""
    backend = str(row.get("backend") or "container").strip().lower()
    container = str(row.get("container_name") or checked_container())
    gpu = row.get("gpu")
    if not isinstance(gpu, str) or not gpu.strip():
        return [GPUVerdict(GPU_UNKNOWN, "L1: which GPU this server should use is not known "
                           "(no recorded gpu, no readable container image)", layer="L1",
                           condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE)]
    gpu = _gpu_kind(gpu)
    # A CPU row: L0 has no vendor for it, probe_l1 / probe_l2 answer SKIP
    # without spawning anything.
    verdicts: list[GPUVerdict] = []
    system = platform_name or platform.system()
    vendor = _GPU_L0_VENDORS.get(gpu)
    if include_l0 and system == "Linux" and backend == "container" and vendor is not None:
        l0 = probe(runtime, container, vendor, run=run, which=which)
        verdicts.append(replace(l0, detail=f"L0: {l0.detail}", layer="L0",
                                condition_id=CID_COMPOSE_GPU_DEVICE_MISSING))
    exe = (row.get("exe") or None) if backend == "native" else None
    if backend == "native" and not exe:
        verdicts.append(GPUVerdict(GPU_UNKNOWN, "L1: the native row records no llama-server "
                                   "executable", layer="L1",
                                   condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE))
    else:
        verdicts.append(probe_l1(gpu, runtime=runtime, container=container, exe=exe,
                                 run=run, which=which))
    if include_l2:
        verdicts.append(probe_l2(
            gpu, models=row.get("models"),
            log_text=row.get("log_text") if backend == "native" else None,
            runtime=runtime, container=container, base_url=row.get("url"),
            run=run, which=which, fetch=fetch,
        ))
    return verdicts


def verdict_deferral_entry(
    verdict: GPUVerdict,
    row: Mapping[str, Any],
    *,
    runtime: str = "podman",
    infra_dir: Optional[Path] = None,
) -> Optional[DeferralEntry]:
    """The one row a layer's failed verdict owes (None for any other)."""
    gpu = _gpu_kind(str(row.get("gpu") or ""))
    backend = str(row.get("backend") or "container").strip().lower()
    container = str(row.get("container_name") or checked_container())
    if verdict.layer == "L0":
        return deferral_entry(verdict, runtime=runtime, container=container,
                              gpu_vendor=_GPU_L0_VENDORS.get(gpu), infra_dir=infra_dir)
    if verdict.layer == "L2":
        return l2_deferral_entry(verdict, gpu=gpu, runtime=runtime, container=container,
                                 backend=backend)
    return l1_deferral_entry(verdict, gpu=gpu, runtime=runtime, container=container,
                             backend=backend, exe=row.get("exe"))


def resolve_gpu_row(
    row: Mapping[str, Any],
    *,
    runtime: str = "podman",
    run: Optional[Callable[..., Any]] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
) -> dict[str, Any]:
    """*row* with its ``gpu`` filled in: a container install records none
    (only PN-3's native step writes ``gpu``), so it is the running container
    image's kind (:func:`container_gpu_kind`); left unset when unreadable."""
    resolved = dict(row)
    resolved.setdefault("backend", "container")
    gpu = resolved.get("gpu")
    if (not isinstance(gpu, str) or not gpu.strip()) and resolved["backend"] == "container":
        derived = container_gpu_kind(runtime, resolved.get("container_name") or None,
                                     run=run, which=which)
        if derived is not None:
            resolved["gpu"] = derived
    return resolved


def recorded_gpu_row(roots: Optional[Sequence[Path]] = None) -> dict[str, Any]:
    """The install record's local-models runtime keys (``backend``, ``gpu``,
    ``exe`` — PN-3's ``embedding_pull_plan.record_runtime``) plus ``_root``,
    the install root it was read from. A record without them is a container
    install (``gpu`` then comes from :func:`resolve_gpu_row`)."""
    from vco_lib.embedding_pull_plan import read_record  # noqa: PLC0415
    from vco_lib.summary_model import _orchestrator_roots  # noqa: PLC0415 — the record's root ladder

    candidates = list(roots) if roots is not None else list(_orchestrator_roots())
    for root in candidates:
        record = read_record(Path(root))
        if isinstance(record, dict):
            row = {k: record[k] for k in ("backend", "gpu", "exe") if record.get(k)}
            row.setdefault("backend", "container")
            row["_root"] = str(root)
            return row
    return {"backend": "container", "_root": str(candidates[0]) if candidates else ""}


def local_models_gpu_state_path(root: "Path | str") -> Path:
    """``<install root>/.claude/state/local_models_gpu.json`` (:data:`GPU_STATE_REL`)."""
    return Path(root) / GPU_STATE_REL


def session(
    row: Mapping[str, Any],
    *,
    runtime: str = "podman",
    state_path: Optional[Path] = None,
    run: Optional[Callable[..., Any]] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
    platform_name: Optional[str] = None,
    emit: Optional[Callable[[DeferralEntry], Any]] = None,
    resolve: Optional[Callable[[str], Any]] = None,
    now: Optional[Callable[[], datetime]] = None,
) -> GPUVerdict:
    """The session-start check (plan §5): L1, plus L0 for a Linux container
    row; never L2. A CPU row spawns no probe. Each failed layer emits its
    row; each OK layer resolves its own condition; UNKNOWN does neither and
    leaves the cache as it was. The overall verdict (kind, detail, time) is
    written to *state_path* — the Services page's source."""
    resolved = resolve_gpu_row(row, runtime=runtime, run=run, which=which)
    verdicts = verify_gpu(resolved, include_l0=True, include_l2=False, runtime=runtime,
                          run=run, which=which, platform_name=platform_name)
    for verdict in verdicts:
        if verdict.kind in (GPU_OK, GPU_SKIP) and resolve is not None and verdict.condition_id:
            resolve(verdict.condition_id)
        if emit is not None:
            entry = verdict_deferral_entry(verdict, resolved, runtime=runtime)
            if entry is not None:
                emit(entry)
    if any(v.kind == GPU_MISSING for v in verdicts):
        kind = GPU_MISSING
    elif all(v.kind == GPU_OK for v in verdicts):
        kind = GPU_OK
    elif all(v.kind == GPU_SKIP for v in verdicts):
        kind = GPU_SKIP
    else:
        kind = GPU_UNKNOWN
    detail = "; ".join(v.detail for v in verdicts if v.detail)
    l1 = next((v for v in verdicts if v.layer == "L1"), None)
    result = GPUVerdict(kind, detail, evidence=l1.evidence if l1 is not None else "", layer="session")
    if kind != GPU_UNKNOWN and state_path is not None:
        stamp = (now or (lambda: datetime.now(timezone.utc)))().isoformat()
        try:
            from vco_lib.atomic import atomic_write_text  # noqa: PLC0415

            state_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(state_path, json.dumps({
                "kind": kind, "detail": detail, "gpu": resolved.get("gpu"),
                "backend": resolved.get("backend"), "time": stamp,
            }, indent=2) + "\n")
        except OSError:
            pass  # a cache that cannot be written must never fail the session
    return result


def session_runtime() -> str:
    """The container runtime this install uses (no daemon/compose probe)."""
    from vco_lib import containers  # noqa: PLC0415

    resolved = containers.resolve(probe_daemon=False, probe_compose=False)
    return resolved.runtime or "podman"


def _installed_clone(root: Path) -> bool:
    """Only an INSTALLED clone has a ledger to write (``state/install/``,
    the same test as ``runtime_reconcile.record_boot_refusal``)."""
    return (Path(root) / "state" / "install").is_dir()


def _session_main(args: argparse.Namespace) -> int:
    row = recorded_gpu_row([Path(args.install_root)] if args.install_root else None)
    root = Path(args.install_root or row.get("_root") or Path(__file__).resolve().parent.parent)
    runtime = args.runtime or session_runtime()
    emit: Optional[Callable[[DeferralEntry], Any]] = None
    resolve: Optional[Callable[[str], Any]] = None
    if _installed_clone(root):
        from vco_lib import deferral_emit as _de  # noqa: PLC0415 — the emitter home

        def _log(msg: str) -> None:
            print(msg, file=sys.stderr, flush=True)

        def _emit(entry: DeferralEntry) -> Any:
            return _de.emit(root, entry, log=_log, keep_first_detected=True)

        def _resolve(cid: str) -> Any:
            return _de.resolve_conditions(root, (cid,))

        emit, resolve = _emit, _resolve
    cache = local_models_gpu_state_path(root)
    verdict = session(row, runtime=runtime, state_path=cache, emit=emit, resolve=resolve)
    if args.json:
        print(json.dumps({"kind": verdict.kind, "detail": verdict.detail, "cache": str(cache)}))
    else:
        print(f"gpu-verify: session {verdict.kind} — {verdict.detail}")
    return 0


def _human(verdict: GPUVerdict, ledger: Optional[Path]) -> str:
    if verdict.kind == GPU_MISSING:
        where = (f"deferral {CID_COMPOSE_GPU_DEVICE_MISSING} written to "
                 f"{ledger / '.claude' / 'context' / 'UPDATE_DEFERRED.md'}"
                 if ledger else "NOT ledgered (no --install-root given)")
        return f"gpu-verify: MISSING — {verdict.detail}; {where}"
    return f"gpu-verify: {verdict.kind} — {verdict.detail}"


def main(argv: Optional[Sequence[str]] = None) -> int:
    """``python -m vco_lib.gpu_verify`` — the wrappers' entry point.

    The caller decides the GPU was expected (it invokes this only then);
    a ``missing`` verdict writes the ledger row under ``--install-root``
    via :func:`vco_lib.deferral_emit.emit` (the ONE emitter home). Always
    exits 0: a verification must never fail the boot that succeeded."""
    parser = argparse.ArgumentParser(
        prog="python -m vco_lib.gpu_verify",
        description="Post-start check: did the GPU reach the running container?")
    parser.add_argument("--runtime", required=False, default=None, help="podman | docker")
    parser.add_argument("--session", action="store_true",
                        help="bounded session-start check: L1 plus Linux container L0, never L2")
    parser.add_argument("--container", default=None,
                        help="default: the container the local_models service row names")
    parser.add_argument("--vendor", default="nvidia", choices=["nvidia", "amd", "metal"])
    parser.add_argument("--reason", default=REASON_OVERLAY,
                        choices=[REASON_OVERLAY, REASON_DEGRADED, REASON_NO_CDI_TOOL],
                        help="why the GPU was expected")
    parser.add_argument("--infra-dir", default=None, help="the compose dir (for the recipe)")
    parser.add_argument("--install-root", default=None,
                        help="the orchestrator root whose UPDATE_DEFERRED.md the row lands in")
    parser.add_argument("--json", action="store_true", help="machine-readable verdict on stdout")
    args = parser.parse_args(argv)
    if args.session:
        return _session_main(args)
    if not args.runtime:
        parser.error("--runtime is required unless --session is used")
    args.container = args.container or checked_container()

    verdict = decide(True, probe(args.runtime, args.container, args.vendor))
    root = Path(args.install_root) if args.install_root else None
    entry = deferral_entry(verdict, reason=args.reason, runtime=args.runtime,
                           container=args.container, gpu_vendor=args.vendor,
                           infra_dir=Path(args.infra_dir) if args.infra_dir else None)
    if entry is not None and root is not None:
        from vco_lib.deferral_emit import emit  # noqa: PLC0415 — the emitter home

        emit(root, entry, log=lambda msg: print(msg, file=sys.stderr, flush=True))
    if args.json:
        print(json.dumps({"kind": verdict.kind, "detail": verdict.detail,
                          "container": args.container, "condition": CID_COMPOSE_GPU_DEVICE_MISSING}))
    else:
        print(_human(verdict, root))
    return 0


if __name__ == "__main__":  # pragma: no cover — the wrappers shell in here
    raise SystemExit(main())
