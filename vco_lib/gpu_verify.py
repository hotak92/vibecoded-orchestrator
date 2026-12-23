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
  ``unknown`` — and UNKNOWN WRITES NO LEDGER ROW (the conservative
  default; no ledger row on uncertainty — the session cache does record
  it, see :func:`session`).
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
* **L2** — does a model really offload layers? ``vco doctor`` only (owner
  ruling 2026-12-16): ONE short test load of the smallest present model,
  separate from the running server, at verbosity 4 with every layer
  requested on the GPU; its ``offloaded N/M layers to GPU`` line with N > 0
  passes, N = 0 → ``local_models_gpu_not_offloading``. No line, a failed
  load, a timeout or no model file is UNKNOWN and writes nothing (the
  shipped preset keeps the default verbosity, which prints no such line).

Where they run: every session start (``templates/hooks/ensure-containers.
{sh,ps1}`` → ``python -m vco_lib.gpu_verify --session``: L1, plus L0 for a
Linux container row, never L2; CPU rows probe nothing; the verdict is cached
in ``<install root>/.claude/state/local_models_gpu.json``) and the doctor
(``vco_lib.doctor_infra.probe_local_models_gpu``: L0 + L1 in every full pass,
install's doctor phase included; L2 only in the on-demand ``vco doctor``).
"""
from __future__ import annotations

import argparse
import json
import platform
import queue
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from vco_lib import tool_search_dirs as _tsd
from vco_lib.deferral_report import DeferralEntry
from vco_lib.console_text import subprocess_text_kwargs as _text_kwargs

__all__ = [
    "CID_COMPOSE_GPU_DEVICE_MISSING",
    "CID_LOCAL_MODELS_GPU_UNAVAILABLE", "CID_LOCAL_MODELS_GPU_NOT_OFFLOADING",
    "GPU_OK", "GPU_MISSING", "GPU_UNKNOWN", "GPU_SKIP", "GPU_NOT_OFFLOADING",
    "LOCAL_MODELS_CONTAINER", "OLLAMA_CONTAINER", "checked_container",
    "REASON_OVERLAY", "REASON_DEGRADED", "REASON_NO_CDI_TOOL",
    "GPUVerdict", "probe", "decide", "deferral_entry", "main",
    "GPU_DEVICE_PREFIXES", "GPU_STATE_REL", "ListedDevice", "is_software_device",
    "parse_device_list", "l1_verdict", "parse_l1", "probe_l1",
    "l1_deferral_entry", "probe_l2_test_load", "test_load_args", "parse_offload",
    "smallest_present_model", "l2_deferral_entry", "container_gpu_kind",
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
                       capture_output=True, **_text_kwargs(), timeout=timeout_s)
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
    from vco_lib.compose_env import manual_compose_command  # noqa: PLC0415

    compose = manual_compose_command(
        f"{tool} -f docker-compose.yml -f {overlay} --profile gpu up -d "
        "--force-recreate local_models", cwd=infra,
    )
    return (
        f"{prep}"
        f"# 3. recreate the stack with the GPU overlay (run inside {infra}):\n"
        f"{compose}\n"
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
# UNKNOWN writes no ledger row (the session CACHE does record ``unknown``:
# it replaces the earlier verdict instead of leaving a stale one).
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
#: The ONE prefix table: PN-3's native promotion
#: (:mod:`vco_lib.local_model_server.native`) decides through
#: :func:`l1_verdict` too, so no second copy exists.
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
#: printed only at log verbosity >= 4 (b13043; see :func:`probe_l2_test_load`).
_OFFLOADED_LINE = re.compile(r"offloaded\s+(\d+)\s*/\s*(\d+)\s+layers\s+to\s+GPU")


def _gpu_kind(gpu: Optional[str]) -> str:
    return (gpu or "cpu").strip().lower()


@dataclass(frozen=True)
class ListedDevice:
    """One ``--list-devices`` entry: ``name`` (``ggml_backend_dev_name``,
    e.g. ``Vulkan0``) and ``description`` (``ggml_backend_dev_description``,
    e.g. the GPU's product name — or ``llvmpipe (LLVM 15.0.6, 256 bits)``)."""

    name: str
    description: str


#: A device that is a CPU rasteriser, not a GPU: Mesa's llvmpipe / lavapipe /
#: softpipe and Google's SwiftShader register as Vulkan devices. The name
#: prefix alone (``Vulkan0``) cannot tell them apart from hardware; the
#: description can. Matched for EVERY gpu kind (Kimi review 2026-12-16 #1).
_SOFTWARE_DEVICE = re.compile(r"\b(llvmpipe|lavapipe|softpipe|swiftshader)\b|software rasteri[sz]er",
                              re.IGNORECASE)


def is_software_device(device: ListedDevice) -> bool:
    """Whether *device* is a software renderer (:data:`_SOFTWARE_DEVICE`)."""
    return bool(_SOFTWARE_DEVICE.search(device.description) or _SOFTWARE_DEVICE.search(device.name))


def parse_device_list(text: str) -> Optional[list[ListedDevice]]:
    """The devices ``llama-server --list-devices`` prints: the indented block
    after ``Available devices:``, one ``NAME: DESC (N MiB, M MiB free)`` line
    per device or ``(none)``. CPU-type devices are never printed, but accelerator
    rows are (macOS b13043: ``BLAS: Accelerate``); :func:`l1_verdict` ignores
    every row that is not of the row's GPU kind.

    ``[]`` for ``(none)``; ``None`` when the output is no device list (no
    block, a block with no parseable entry, or ``(none)`` beside devices) —
    the caller's UNKNOWN. The ONE parser: the container (``exec``) probe, the
    native probe and PN-3's staging check before promotion all read it."""
    lines = (text or "").splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip() == "Available devices:"), None)
    if start is None:
        return None
    devices: list[ListedDevice] = []
    none_seen = False
    for line in lines[start + 1:]:
        if not line.strip() or not line.startswith((" ", "\t")):
            break
        if line.strip() == "(none)":
            none_seen = True
            continue
        match = _DEVICE_LINE.match(line)
        if match:
            devices.append(ListedDevice(match.group(1), match.group(2)))
    if none_seen and devices:
        return None
    if not devices and not none_seen:
        return None
    return devices


def l1_verdict(devices: Optional[Sequence[ListedDevice]], gpu: str, *, failure: str = "") -> GPUVerdict:
    """THE L1 decision for the row's ``gpu`` kind, over a parsed device list:
    OK when a listed device's name starts with one of
    :data:`GPU_DEVICE_PREFIXES` and it is not a software renderer; MISSING for
    ``(none)``, only other-kind devices (a Vulkan device never satisfies a CUDA
    row) or only software ones (llvmpipe never satisfies a Vulkan row);
    UNKNOWN when there is no device list (*failure* names why); SKIP for a
    CPU row. PN-3's promotion and every L1 probe decide here."""
    kind = _gpu_kind(gpu)
    if kind == "cpu":
        return GPUVerdict(GPU_SKIP, "L1: CPU row, no GPU device expected", layer="L1",
                          condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE)
    prefixes = GPU_DEVICE_PREFIXES.get(kind)
    if prefixes is None:
        return GPUVerdict(GPU_UNKNOWN, f"L1: unknown local-models gpu kind {gpu!r}", layer="L1",
                          condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE)
    if devices is None:
        return GPUVerdict(GPU_UNKNOWN, f"L1: {failure or 'llama-server printed no readable device list'}",
                          layer="L1", condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE)
    if not devices:
        return GPUVerdict(GPU_MISSING, f"L1: llama-server lists no device ((none)); a {kind} "
                          f"device ({'/'.join(prefixes)}…) was expected",
                          evidence="(none)", layer="L1",
                          condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE)
    of_kind = [d for d in devices if d.name.startswith(prefixes)]
    matches = [d.name for d in of_kind if not is_software_device(d)]
    if matches:
        return GPUVerdict(GPU_OK, f"L1: llama-server sees {', '.join(matches)} ({kind})",
                          evidence=", ".join(matches), layer="L1",
                          condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE)
    listed = ", ".join(f"{d.name} ({d.description})" for d in devices)
    software = (" — a software renderer is the CPU, not a GPU" if of_kind else "")
    return GPUVerdict(GPU_MISSING, f"L1: llama-server lists {listed} — none of "
                      f"them a hardware {kind} device ({'/'.join(prefixes)}…){software}",
                      evidence=", ".join(d.name for d in devices), layer="L1",
                      condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE)


def parse_l1(output: str, gpu: str, *, returncode: int = 0) -> GPUVerdict:
    """:func:`l1_verdict` over ``--list-devices`` *output*. A run that exited
    non-zero is UNKNOWN whatever it printed (a device list from a failed run
    proves nothing)."""
    if returncode != 0:
        return l1_verdict(None, gpu, failure=f"llama-server --list-devices failed (exit {returncode})")
    return l1_verdict(parse_device_list(output), gpu)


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
        result = _run(argv, capture_output=True, **_text_kwargs(), timeout=timeout_s)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return GPUVerdict(GPU_UNKNOWN, f"L1: {label} could not run ({exc})", layer="L1",
                          condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE)
    if result.returncode != 0:
        return l1_verdict(None, gpu, failure=f"{label} failed: {_failed_tail(result)}")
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


#: L2 — the doctor's on-demand TEST LOAD (owner ruling 2026-12-16, plan
#: PLAN-V02111-NATIVE-GPU "L2 on demand"). The shipped preset keeps the default
#: verbosity (3), at which llama-server b13043 prints no offload line, so the
#: running server's log cannot prove anything. ``vco doctor`` instead starts
#: ONE separate, short-lived ``llama-server`` on the smallest model already
#: present, with every layer requested on the GPU and verbosity 4, reads its
#: ``offloaded N/M layers to GPU`` line and stops it. The running server and
#: its children are never touched. Flags verified against b13043 ``--help``:
#: ``--port 0`` binds a free port (the kernel's pick: no clash with the router
#: or its children), ``--fit off`` keeps ``--n-gpu-layers 99`` literal (as the
#: preset's ``fit = off`` does), ``--no-warmup`` skips the empty first run.
TEST_LOAD_TIMEOUT_S = 120
#: Grace for the in-container ``timeout`` backstop beyond our own bound, and
#: what a doctor probe keeps back from its deadline for the stop itself.
_TEST_LOAD_BACKSTOP_S = 15
_TEST_LOAD_MIN_S = 10
_TEST_LOAD_STOP_TIMEOUT_S = 30
_TEST_LOAD_TAG = "vco-gpu-test-load"
_TEST_LOAD_PID_LINE = re.compile(r"^vco-gpu-test-load pid (\d+)\s*$")
#: llama-server's own load-failure lines (b13043, a missing model file:
#: ``failed to load model``, ``error loading model``, ``exiting due to model
#: loading error``) — the load ended without an offload line: UNKNOWN.
_LOAD_FAILED_LINE = re.compile(
    r"failed to load model|error loading model|exiting due to model loading error")
#: The load finished (b13043: ``srv  server_run_i: model loaded``, then
#: ``listening on http://…``). Seen before any offload line, no line will
#: come — a build with no usable GPU prints none at all (it warns ``no usable
#: GPU found, --gpu-layers option will be ignored`` instead): UNKNOWN, at once.
_LOADED_LINE = re.compile(r"\bmodel loaded\s*$|\blistening on http")
#: llama-server's own "GPU layers ignored" warning, quoted in an UNKNOWN.
_NO_GPU_WARNING = re.compile(r"no usable GPU found.*")
#: The container start script: print our own pid (``$$``, which ``exec``
#: hands to ``timeout`` — the process-group leader of the test load), then
#: run llama-server under an in-container ``timeout`` so the test load ends
#: by itself even if this process loses its exec client.
_CONTAINER_START = ('echo "vco-gpu-test-load pid $$"; t="$1"; shift; '
                    'exec timeout -k 10 "$t" /app/llama-server "$@"')
#: The container stop script: TERM the test load's process GROUP (its own pid,
#: never pid 1 — the running server), KILL it after 5 s, and exit 0 only once
#: no process of that group is left.
_CONTAINER_STOP = (
    'pg="$1"; kill -TERM -"$pg" 2>/dev/null; i=0; '
    'while kill -0 -"$pg" 2>/dev/null; do i=$((i+1)); '
    '[ "$i" -eq 20 ] && kill -KILL -"$pg" 2>/dev/null; '
    '[ "$i" -ge 40 ] && exit 1; sleep 0.25; done; exit 0'
)


def test_load_args(model_path: str) -> list[str]:
    """The llama-server arguments of the L2 test load (b13043 flags).

    No ``--api-key-file`` (v0.2.111 NETX, decided): unlike the router, this
    server is never asked anything over HTTP — the verdict is read from its
    log — it binds ``127.0.0.1`` on a kernel-picked port (inside the
    container: the container's OWN loopback, which no published port maps),
    and it ends within :data:`TEST_LOAD_TIMEOUT_S` (an in-container
    ``timeout`` backstop too). Nothing off this host can reach it, and a key
    would add a credential read to a diagnostic that needs none."""
    return [
        "-m", model_path,
        "--n-gpu-layers", "99",
        "--verbosity", "4",
        "--fit", "off",
        "-c", "256",
        "-np", "1",
        "--no-warmup",
        "--no-webui",
        "--host", "127.0.0.1",
        "--port", "0",
    ]


def parse_offload(text: str) -> Optional[tuple[int, int]]:
    """``(offloaded, total)`` from the LAST ``offloaded N/M layers to GPU``
    line of *text*, else ``None`` (llama-server prints it at verbosity >= 4)."""
    found = list(_OFFLOADED_LINE.finditer(text or ""))
    if not found:
        return None
    return int(found[-1].group(1)), int(found[-1].group(2))


def smallest_present_model(models_dir: "Path | str", specs: Optional[Sequence[Any]] = None) -> Any:
    """The smallest registered model whose file is already in *models_dir*
    (the host directory both the container's ``/models`` and a native server
    read), skipping a row the pinned build does not load; ``None`` when no
    file is there. The registry is the one model table."""
    if specs is None:
        from vco_lib.local_model_server.registry import load_registry  # noqa: PLC0415

        specs = load_registry()
    present = [s for s in specs
               if getattr(s, "loads_on_pinned_build", True) and (Path(models_dir) / s.file).is_file()]
    return min(present, key=lambda s: s.size_bytes, default=None)


def _row_models_dir(row: Mapping[str, Any]) -> Optional[Path]:
    """The row's host model directory: ``models_dir`` when given, else the one
    install mounts as ``/models`` for the row's install root (``None`` when
    that is a container volume or no root is known)."""
    given = row.get("models_dir")
    if given:
        return Path(str(given))
    root = row.get("_root")
    if not root:
        return None
    from vco_lib.local_model_server.provision_wire import models_dir_as_installed  # noqa: PLC0415

    return models_dir_as_installed(Path(str(root)) / "infrastructure")


def _default_spawn(argv: Sequence[str]) -> Any:
    """The test load's own process: a new session / process group (so a
    terminal or hook signal aimed at the doctor's group is not what ends it —
    :func:`_stop_test_load` is), and no console window on Windows."""
    from vco_lib.windowless_spawn import detached_popen_kwargs  # noqa: PLC0415

    return subprocess.Popen(  # noqa: S603 — fixed argv: the server binary or the runtime CLI
        list(argv), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace", **detached_popen_kwargs())


def _effective_timeout(timeout_s: float, clock: Callable[[], float]) -> float:
    """*timeout_s*, shortened to fit a doctor probe's own bound
    (:mod:`vco_lib.probe_bound`) with room left for the stop."""
    from vco_lib import probe_bound  # noqa: PLC0415

    until = probe_bound.deadline()
    if until is None:
        return float(timeout_s)
    return min(float(timeout_s), until - clock() - _TEST_LOAD_STOP_TIMEOUT_S)


def _read_until_verdict(proc: Any, deadline: float, clock: Callable[[], float]) -> tuple[str, list[str], Optional[int]]:
    """Read *proc*'s merged output until the offload line, a load-failure
    line, end of output or *deadline*: ``(why, lines, container pid)``."""
    from vco_lib import probe_bound  # noqa: PLC0415

    lines_q: "queue.Queue[Optional[str]]" = queue.Queue()

    def _pump() -> None:
        try:
            for line in proc.stdout:
                lines_q.put(line)
        except (OSError, ValueError):
            pass
        finally:
            lines_q.put(None)

    threading.Thread(target=_pump, name=_TEST_LOAD_TAG, daemon=True).start()
    lines: list[str] = []
    pid: Optional[int] = None
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            return "timeout", lines, pid
        if probe_bound.cancelled():
            return "cancelled", lines, pid
        try:
            line = lines_q.get(timeout=min(remaining, 0.5))
        except queue.Empty:
            continue
        if line is None:
            return "exited", lines, pid
        line = line.rstrip("\r\n")
        lines.append(line)
        match = _TEST_LOAD_PID_LINE.match(line)
        if match and pid is None:
            pid = int(match.group(1))
            continue
        if _OFFLOADED_LINE.search(line):
            return "offload", lines, pid
        if _LOAD_FAILED_LINE.search(line):
            return "failed", lines, pid
        if _LOADED_LINE.search(line):
            return "loaded", lines, pid


def _stop_test_load(
    proc: Any,
    *,
    container_argv: Optional[Sequence[str]],
    pid: Optional[int],
    run: Callable[..., Any],
) -> str:
    """Stop ONLY the test load: in the container its own process group by
    the pid it printed (never pid 1, the running server), natively the
    process group this module spawned it in — the child and anything it
    started (:func:`vco_lib.hook_supervisor.stop_process_group`). Returns
    ``""`` when it is confirmed gone, else a note for the verdict."""
    if container_argv is None:
        from vco_lib.hook_supervisor import stop_process_group  # noqa: PLC0415

        note = stop_process_group(proc, grace_s=10.0)
        return f"the test load was not confirmed stopped: {note}" if note else ""
    note = ""
    if pid is not None and pid > 1:
        argv = [*container_argv, "/bin/sh", "-c", _CONTAINER_STOP, f"{_TEST_LOAD_TAG}-stop", str(pid)]
        try:
            result = run(argv, capture_output=True, **_text_kwargs(), timeout=_TEST_LOAD_STOP_TIMEOUT_S)
            if result.returncode != 0:
                note = (f"the test load (pid {pid} in the container) was not confirmed stopped; "
                        "its in-container timeout ends it")
        except (subprocess.TimeoutExpired, OSError) as exc:
            note = (f"stopping the test load (pid {pid} in the container) failed ({exc}); "
                    "its in-container timeout ends it")
    elif proc.poll() is None:
        note = "the test load printed no pid; its in-container timeout ends it"
        proc.kill()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            note = note or f"the test load (pid {getattr(proc, 'pid', '?')}) did not exit after kill"
    return note


def probe_l2_test_load(
    gpu: str,
    *,
    backend: str = "container",
    runtime: str = "podman",
    container: Optional[str] = None,
    exe: "Optional[Path | str]" = None,
    models_dir: "Optional[Path | str]" = None,
    specs: Optional[Sequence[Any]] = None,
    spawn: Optional[Callable[[Sequence[str]], Any]] = None,
    run: Optional[Callable[..., Any]] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
    timeout_s: float = TEST_LOAD_TIMEOUT_S,
    clock: Optional[Callable[[], float]] = None,
) -> GPUVerdict:
    """L2: one short TEST LOAD of the smallest present model with every layer
    requested on the GPU at verbosity 4, read for ``offloaded N/M layers to
    GPU`` and stopped as soon as that line (or a load failure) appears, or at
    *timeout_s*. Container: ``<runtime> exec <container> /bin/sh -c …
    /app/llama-server …`` — a NEW process beside the running server, stopped
    by its own process group; native: the placed binary, stopped with its
    own process group. OK when N > 0, NOT_OFFLOADING when N is 0; UNKNOWN (writes
    nothing) for no line, a failed load, a timeout or no model file. A CPU
    row spawns nothing."""
    kind = _gpu_kind(gpu)
    if kind == "cpu":
        return GPUVerdict(GPU_SKIP, "L2: CPU row, no GPU layers expected", layer="L2",
                          condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING)

    def unknown(detail: str) -> GPUVerdict:
        return GPUVerdict(GPU_UNKNOWN, f"L2: {detail}", layer="L2",
                          condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING)

    if kind not in GPU_DEVICE_PREFIXES:
        return unknown(f"unknown local-models gpu kind {gpu!r}")
    native = backend == "native"
    if native and not exe:
        return unknown("the native row records no llama-server executable")
    if models_dir is None:
        return unknown("the host model directory is not known (no install root, or /models "
                       "is a container volume), so no model can be test-loaded")
    try:
        spec = smallest_present_model(models_dir, specs)
    except (OSError, RuntimeError) as exc:
        return unknown(f"the model table could not be read ({exc})")
    if spec is None:
        return unknown(f"no registered model file is in {models_dir} yet, so none can be test-loaded")
    _clock = clock or time.monotonic
    budget = _effective_timeout(timeout_s, _clock)
    if budget < _TEST_LOAD_MIN_S:
        return unknown("not run — too little of this check's time bound is left for a test load")
    _run = run or _tsd.run
    if native:
        from vco_lib.local_model_server.preset import native_model_path  # noqa: PLC0415

        argv = [str(exe), *test_load_args(native_model_path(spec, Path(models_dir)))]
        container_argv: Optional[list[str]] = None
    else:
        from vco_lib.local_model_server.preset import container_model_path  # noqa: PLC0415

        container = container or checked_container()
        container_argv = [(which or _tsd.which)(runtime) or runtime, "exec", container]
        argv = [*container_argv, "/bin/sh", "-c", _CONTAINER_START, _TEST_LOAD_TAG,
                str(int(budget) + _TEST_LOAD_BACKSTOP_S), *test_load_args(container_model_path(spec))]
    label = f"test load of {spec.served_as}"
    try:
        proc = (spawn or _default_spawn)(argv)
    except OSError as exc:
        return unknown(f"the {label} could not start ({exc})")
    why, lines, pid = _read_until_verdict(proc, _clock() + budget, _clock)
    stop_note = _stop_test_load(proc, container_argv=container_argv,
                                pid=pid if not native else None, run=_run)
    suffix = f" ({stop_note})" if stop_note else ""
    offload = parse_offload("\n".join(lines)) if why == "offload" else None
    if offload is None:
        reason = {
            "timeout": f"no offload line within {int(budget)} s",
            "cancelled": "cancelled by the doctor's time bound",
            "failed": f"the model did not load: {lines[-1].strip() if lines else ''}",
            "exited": "llama-server exited without an offload line"
                      + (f": {lines[-1].strip()}" if lines else ""),
            "loaded": "the model loaded, but llama-server printed no offload line",
        }.get(why, why)
        warning = next((m.group(0) for m in map(_NO_GPU_WARNING.search, lines) if m), "")
        if warning:
            reason += f" (it warned: {warning.strip()})"
        return unknown(f"{label}: {reason}{suffix}")
    done, total = offload
    evidence = f"offloaded {done}/{total} layers to GPU"
    if done > 0:
        return GPUVerdict(GPU_OK, f"L2: {label}: {evidence}{suffix}", evidence=evidence,
                          layer="L2", condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING)
    return GPUVerdict(GPU_NOT_OFFLOADING,
                      f"L2: {label} with every layer requested on the {kind} device: "
                      f"{evidence}{suffix}", evidence=evidence, layer="L2",
                      condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING)


def l2_deferral_entry(verdict: GPUVerdict, *, gpu: str = "cuda") -> Optional[DeferralEntry]:
    """The ``local_models_gpu_not_offloading`` row for an L2 NOT_OFFLOADING;
    every other kind writes nothing."""
    if verdict.kind != GPU_NOT_OFFLOADING:
        return None
    kind = _gpu_kind(gpu)
    return DeferralEntry(
        condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING,
        title="The local model server places no model layer on the GPU",
        detected=(f"The local model server lists its {kind} device, but a test load of a local "
                  f"model with every layer requested on the GPU placed none there, so models run "
                  f"on the CPU. {verdict.detail}"),
        why_deferred=("Usually the GPU memory is full (close other programs that use the GPU) or "
                      "the GPU driver does not let the server allocate on the device. VCO does not "
                      "change graphics drivers itself. `vco doctor` repeats the test load and "
                      "clears this entry once layers reach the GPU."),
        command_to_apply="vco doctor",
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
        result = _run(argv, capture_output=True, **_text_kwargs(), timeout=timeout_s)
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
    spawn: Optional[Callable[[Sequence[str]], Any]] = None,
    platform_name: Optional[str] = None,
) -> list[GPUVerdict]:
    """Run the requested layers for one local-models row (``gpu``,
    ``backend``, ``exe``, ``container_name``, ``_root`` / ``models_dir``;
    :func:`resolve_gpu_row`). L2 is the test load
    (:func:`probe_l2_test_load`), only on request — ``vco doctor`` — and
    not after an L1 that found no device (it could only repeat L1)."""
    backend = str(row.get("backend") or "container").strip().lower()
    container = str(row.get("container_name") or checked_container())
    gpu = row.get("gpu")
    if not isinstance(gpu, str) or not gpu.strip():
        return [GPUVerdict(GPU_UNKNOWN, "L1: which GPU this server should use is not known "
                           "(no recorded gpu, no readable container image)", layer="L1",
                           condition_id=CID_LOCAL_MODELS_GPU_UNAVAILABLE)]
    gpu = _gpu_kind(gpu)
    # A CPU row: L0 has no vendor for it, probe_l1 / probe_l2_test_load answer SKIP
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
        if verdicts[-1].kind == GPU_MISSING:
            verdicts.append(GPUVerdict(
                GPU_UNKNOWN, f"L2: not run — L1 found no {gpu} device to load layers onto",
                layer="L2", condition_id=CID_LOCAL_MODELS_GPU_NOT_OFFLOADING))
        else:
            verdicts.append(probe_l2_test_load(
                gpu, backend=backend, runtime=runtime, container=container, exe=exe,
                models_dir=_row_models_dir(row), run=run, which=which, spawn=spawn,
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
        return l2_deferral_entry(verdict, gpu=gpu)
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
    """The endpoint row decides native vs container. Only a native row takes
    ``exe`` / ``gpu`` from the install record; a container row instead lets
    :func:`resolve_gpu_row` derive the running container image's GPU kind."""
    from vco_lib.embedding_pull_plan import read_record  # noqa: PLC0415
    from vco_lib.service_endpoints import load_rows  # noqa: PLC0415
    from vco_lib.summary_model import _orchestrator_roots  # noqa: PLC0415 — the record's root ladder

    endpoint = load_rows().get("local_models")
    backend = endpoint.backend if endpoint is not None and endpoint.mode == "vco_managed" else "container"
    candidates = list(roots) if roots is not None else list(_orchestrator_roots())
    for root in candidates:
        record = read_record(Path(root))
        if isinstance(record, dict):
            row = {k: record[k] for k in ("gpu", "exe") if backend == "native" and record.get(k)}
            if endpoint is not None and endpoint.container_name:
                row["container_name"] = endpoint.container_name
            row["backend"] = backend
            row["_root"] = str(root)
            return row
    return {"backend": backend, "_root": str(candidates[0]) if candidates else ""}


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
    row; each OK layer resolves its own condition; SKIP and UNKNOWN resolve
    nothing. The overall verdict (kind, detail, time) is written to
    *state_path* — the Services page's source — for EVERY kind, ``unknown``
    included: a session that could not tell replaces the earlier verdict
    (a stale ``missing`` or ``ok`` would otherwise stay on the page until a
    check succeeded again; the page renders ``unknown`` as no pill)."""
    resolved = resolve_gpu_row(row, runtime=runtime, run=run, which=which)
    verdicts = verify_gpu(resolved, include_l0=True, include_l2=False, runtime=runtime,
                          run=run, which=which, platform_name=platform_name)
    for verdict in verdicts:
        # Only a positive reading clears a row: a CPU row's SKIP (PN-3 placed
        # the CPU build after the GPU build listed no device) and UNKNOWN are
        # no evidence the GPU works (Kimi review 2026-12-16 #4).
        if verdict.kind == GPU_OK and resolve is not None and verdict.condition_id:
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
    if state_path is not None:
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
    # The verdict cache goes to an installed clone, or to a root that already
    # keeps VCO state (``.claude/state/`` — e.g. the recorded native profile);
    # the session hook never CREATES a ``.claude/`` tree in a bare checkout
    # (test_v0292_code_embed_hook_build). The ledger stays installed-clone only.
    cache: Optional[Path] = None
    if _installed_clone(root) or (root / ".claude" / "state").is_dir():
        cache = local_models_gpu_state_path(root)
    if _installed_clone(root):
        from vco_lib import deferral_emit as _de  # noqa: PLC0415 — the emitter home

        def _log(msg: str) -> None:
            print(msg, file=sys.stderr, flush=True)

        def _emit(entry: DeferralEntry) -> Any:
            return _de.emit(root, entry, log=_log, keep_first_detected=True)

        def _resolve(cid: str) -> Any:
            return _de.resolve_conditions(root, (cid,))

        emit, resolve = _emit, _resolve
    verdict = session(row, runtime=runtime, state_path=cache, emit=emit, resolve=resolve)
    if args.json:
        print(json.dumps({"kind": verdict.kind, "detail": verdict.detail,
                          "cache": str(cache) if cache is not None else None}))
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
