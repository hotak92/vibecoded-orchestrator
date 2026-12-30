# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Guarded, mount-reconciling adoption of foreign-owned compose services.

v0.2.96 WP-4.  The field shape (this machine, 2026-09-20 survey): the three
VCO services run healthy and answer on the canonical ports, but their
containers were created by the LEGACY compose home
(``claude_mcp_servers/compose.yaml``, project ``vibecoded``), while the
installer drives ``infrastructure/docker-compose.yml`` (project
``infrastructure``).  ``install_services_guard.apply_recreate_guard``
therefore refuses every ``--force-recreate``/``--build`` for them and defers
``services_foreign_compose_identity`` — correct, but it leaves a silently
truncating 2026-05-16 ``code_embed`` image serving forever, because every
image the installer builds is tagged with the INSTALLER's project name and
the foreign container never loads it.

This module is the one-command remedy the deferral points at::

    python -m vco_lib.service_adoption adopt-services --root <install_root>

What it does, per service (weaviate first — safest, identical volume):

1. **Read ownership** from the container's own compose labels; absolutise the
   owning ``config_files`` against the owning ``working_dir`` and require
   they exist on disk (constraints survey #1: the owning side's EFFECTIVE
   config is read from the machine, never from a repo).
2. **Read the LIVE state** of the container (mounts, env, networks,
   healthcheck, restart, port bindings) via ``inspect`` — the same
   live-vs-config comparison shape as install.py's Weaviate reclaim-drift
   gate, generalized to ``{{json .Mounts}}`` exactly as the guard's Option B
   sketch describes.
3. **Reconcile**: differences between the live state and the installer's
   EFFECTIVE config (base + existing overrides + GPU overlay, merged and
   env-substituted here in Python) are carried into a generated
   ``infrastructure/compose.override.yaml`` in the ``storage_ux.rs`` shapes
   (bind per service / external volume alias), mirrored to
   ``docker-compose.override.yml`` (the C-RT-5 two-name convention).  The
   reconciliation is then VERIFIED by recomputing the effective config with
   the override present — a live BIND must survive byte-for-byte as a bind
   (never become a named volume: the 110 GB ollama models bind is shared
   with another project), a live named volume must resolve to the SAME
   volume name.  Anything that cannot be positively reconciled stays
   foreign, named per-service in the output.
4. **Adopt per service**: stop → ``rm`` the CONTAINER only (never a volume,
   never a project ``down`` — the owning network must survive for the
   services that stay) → ``compose up`` under the installer's project with
   the generated override in the ``-f`` chain → health-verify → post-verify
   (compose project label, mounts identical, ports answering).  The mixed-
   provider stale-network-label refusal on the first recreate is expected
   and handled (empty network → remove → retry once).
5. **Roll back on failure**: a failed service is re-created under the OWNING
   invocation and later services are left untouched (constraints #9).

Every podman/compose interaction goes through the injectable ``run`` seam
and every HTTP probe through ``fetch``; nothing in this module runs at
import time, and the whole flow is unit-testable without a container
runtime (tests/test_v0296_service_adoption.py).

v0.2.97 (service endpoints, plan §4c): the launcher.db ``service_endpoints``
rows replace ``services.toml``. A successful adoption WRITES the adopted
services' rows (``vco_managed``, the container, its compose project and its
observed data mount) through ``vco_lib.service_endpoints`` — it no longer
drops ``services.toml`` rows. ``services=`` limits the flow to named
services: it is automatic for code_embed only
(``service_lifecycle.migrate_code_embed``) and an explicit opt-in ("Let VCO
manage this container") for Weaviate (never the local model server, since v0.2.111). A service whose data-source knob
(``compose_env.DATA_KNOBS``) is set in ``infrastructure/.env`` gets NO mount
fragment in the generated override: the knob is the one home for its data
identity, and the verification gates check the config it produces.

The ``services.toml`` IO kept here serves only the v0.2.97 importer (and the
install.py wrappers it replaces); nothing resolves an endpoint from it.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

# PyYAML is NOT imported at module scope. This module's own comment used to
# say it was "a hard dep of the orchestrator venv (not the install path)" —
# and that was false: `install.py` imports this module at MODULE SCOPE
# (install.py:165), which puts it on the bootstrap path, where the venv does
# not exist yet. `install.py --bootstrap` on a fresh clone therefore died with
# ModuleNotFoundError on every platform (caught by install-smoke, v0.2.96).
#
# The three functions that actually parse or emit YAML import it locally. They
# all run long after the venv exists; the ones install.py calls during
# bootstrap (the services.toml helpers) do not touch YAML at all.

from vco_lib import containers as _containers
from vco_lib import compose_env as _compose_env
from vco_lib import compose_mounts as _compose_mounts
from vco_lib import compose_provider as _compose_provider
from vco_lib import compose_recovery as _compose_recovery
from vco_lib import gpu_verify as _gpu_verify
from vco_lib import service_endpoints as _se
from vco_lib.atomic import atomic_write_text
from vco_lib.local_model_server.llamacpp import MODELS_LIST_PATH
from vco_lib.console_text import console_print as _console_print
from vco_lib.paths import vct_root_dir
from vco_lib.console_text import subprocess_text_kwargs as _text_kwargs

__all__ = [
    "ADOPTION_ORDER",
    "AdoptionResult",
    "LiveServiceState",
    "MountSpec",
    "adopt_services",
    "adopted_row",
    "existing_managed_override",
    "knob_owned_services",
    "live_http_host_port",
    "merge_compose",
    "owning_config_files",
    "read_services_toml",
    "render_adoption_override",
    "services_toml_path",
    "write_services_toml",
    "main",
]

#: Adoption order — constraint #14: sequence per service, never parallel,
#: weaviate first (identical named volume = safest, highest value).
ADOPTION_ORDER: tuple[str, ...] = ("weaviate", "local_models", "code_embed")

#: Container-side mount target per service (mirrors storage_ux.rs's
#: ``container_mount_for`` and the base compose files).
CONTAINER_MOUNT_TARGETS: dict[str, str] = {
    "weaviate": "/var/lib/weaviate",
    "local_models": "/root/.ollama",
    "code_embed": "/cache",
}

#: The container port each service answers HTTP on (the compose stanzas'
#: right-hand side). Weaviate also publishes gRPC 50051, so "the first
#: published port" is NOT the health port — inspect lists ``50051/tcp``
#: before ``8080/tcp``.
HTTP_CONTAINER_PORTS: dict[str, str] = {
    "weaviate": "8080",
    "local_models": "11434",
    "code_embed": "11440",
}
WEAVIATE_GRPC_CONTAINER_PORT = "50051"

#: Canonical compose volume KEY per service (the base file's ``volumes:``
#: key whose ``name:`` the installer pins — storage_ux.rs
#: ``canonical_volume_for``).
CANONICAL_VOLUME_KEYS: dict[str, str] = {
    "weaviate": "weaviate_data",
    "local_models": "ollama_data",
    "code_embed": "code_embed_cache",
}

#: Env keys whose value is behavior-critical (constraints #2): the v0.2.77
#: hook-latency fix, the code-embed tuning, the Weaviate reclaim keys (the
#: same set install.py's drift gate pins), and the Home-L-only weaviate
#: knobs the survey's table marks behavioral.
WEAVIATE_RECLAIM_ENV_KEYS: tuple[str, ...] = (
    "PERSISTENCE_LSM_MAX_SEGMENT_SIZE",
    "TOMBSTONE_DELETION_MIN_PER_CYCLE",
    "TOMBSTONE_DELETION_MAX_PER_CYCLE",
    "TOMBSTONE_DELETION_CONCURRENCY",
    # v0.2.105 memory + compression knobs: a running Weaviate without them
    # keeps the unbounded 2x heap, eager shard loading, or uncompressed new
    # collections, so their absence is drift like the reclaim keys'.
    "GOGC",
    "MEMORY_READONLY_PERCENTAGE",
    "LAZY_LOAD_SHARD_COUNT_THRESHOLD",
    "DEFAULT_QUANTIZATION",
    # v0.2.106: a Weaviate that never takes a raft snapshot replays its whole
    # schema log at every start (vco_lib.weaviate_raft_guard), so a running
    # container without the snapshot settings is drift too. The recreate that
    # applies them goes through data_identity.guard_recreate, which takes a
    # snapshot with the OLD image first when the recreate moves the data to
    # a release with the orphan drop.
    "RAFT_SNAPSHOT_THRESHOLD",
    "RAFT_SNAPSHOT_INTERVAL",
)
BEHAVIOR_CRITICAL_ENV_KEYS: tuple[str, ...] = (
    "OLLAMA_KEEP_ALIVE",
    # v0.2.102 W4-E review E3: the queue cap is behaviour-critical too —
    # Ollama's default 512 answers a shared-model project burst with 503
    # (owner floor: never below 1000). Without it here the reconcile loop
    # never visits the key, and the drift detector never flags an adopted
    # container still on the 512 default.
    "OLLAMA_MAX_QUEUE",
    "OLLAMA_FLASH_ATTENTION",
    "OLLAMA_KV_CACHE_TYPE",
    "CODE_EMBED_BACKEND",
    "CODE_EMBED_MODEL",
    # v0.2.103 F1: the ollama backend cannot embed without it.
    "CODE_EMBED_OLLAMA_BODY",
    "CODE_EMBED_MAX_CONCURRENT",
    *WEAVIATE_RECLAIM_ENV_KEYS,
    "ENABLE_API_BASED_MODULES",
    "ENABLE_MODULES",
    "DISK_USE_WARNING_PERCENTAGE",
    "DISK_USE_IMMUTABLE_PERCENTAGE",
    "DISK_USE_READONLY_PERCENTAGE",
)

#: Env resolution rule (plan-review m-5): for the behavior-critical set the
#: target value is (1) the hard canonical value when VCO's own fix names one,
#: else (2) the INSTALLER's effective config value, else (3) the live
#: container's value.  The installer's values ARE VCO's shipped fixes
#: (0.2.61/73 reclaim tuning, 0.2.77 F2 concurrency cap) — preserving a
#: foreign home's PRE-fix value would preserve a regression, exactly the
#: ``OLLAMA_KEEP_ALIVE`` trap m-5 names.  The DATA plane (mounts) stays
#: live-authoritative; env is fix-authoritative with live as the floor: a
#: key the installer does not set but the live container has is carried so
#: the service keeps behaving as it does today.
CANONICAL_ENV_TARGETS: dict[str, dict[str, str]] = {
    # v0.2.102 W4-E: 24h → 10m (owner ruling 2026-10-08 — the 24h pin held
    # 8.3 GB of VRAM idle after one KG search; 10m releases idle VRAM while
    # consecutive calls still share the resident model). Review E3 adds
    # OLLAMA_MAX_QUEUE so this table agrees with the compose surface
    # (both compose files pin "1000" — owner: never lower) and the drift
    # detector flags an adopted container on Ollama's 512 default.
    "local_models": {"OLLAMA_KEEP_ALIVE": "10m", "OLLAMA_MAX_QUEUE": "1000"},
}

#: Marker both override generators use (storage_ux.rs
#: ``is_launcher_managed_override``); an existing override WITHOUT it is
#: user-authored and must never be clobbered.
_OVERRIDE_MANAGED_MARKER = "Auto-generated by VCT"
_OVERRIDE_HEADER = (
    "# Auto-generated by VCT (v0.2.96 service adoption).\n"
    "# Reconciles services adopted from a foreign compose project: carries\n"
    "# their live bind mounts / env so the installer's compose can own them\n"
    "# WITHOUT changing what they mount or how they behave. Edits will be\n"
    "# overwritten when adoption re-runs.\n"
)
_OVERRIDE_FILES: tuple[str, ...] = (
    "compose.override.yaml",
    "docker-compose.override.yml",
)

#: v0.2.100: the mixed-provider network-label refusal and the GPU overlay
#: choice each have ONE home now — :mod:`vco_lib.compose_recovery` (classify +
#: the attached-containers-proven-empty heal) and
#: :func:`vco_lib.compose_provider.overlay_for_provider` (overlay by the
#: provider's label family). The two functions below delegate.

RunFn = Callable[..., "subprocess.CompletedProcess[str]"]
LogFn = Callable[[str], None]


# ===========================================================================
# ~/.vct/services.toml IO — the ONE home (moved from install.py, v0.2.96)
# ===========================================================================

def services_toml_path() -> Path:
    """Path to ``<VCT_STATE_DIR or ~/.vct>/services.toml`` — shared with
    launcher::services::adoption (Rust). Both sides honour ``VCT_STATE_DIR``
    so a dev launcher's state stays isolated from production state."""
    return vct_root_dir() / "services.toml"


def read_services_toml(path: Optional[Path] = None) -> dict:
    """Parse ``~/.vct/services.toml`` into a list-of-tables dict.

    Returns ``{"services": [{name, mode, external_url, parallel_port}, ...]}``.
    Empty dict on missing file. Empty ``services`` list on parse error — we'd
    rather treat the file as missing than crash mid-run on a corrupted TOML
    the user might have hand-edited (with the same one-line warning
    install.py has always printed).
    """
    target = path if path is not None else services_toml_path()
    if not target.exists():
        return {"services": []}
    try:
        # tomllib is stdlib in Python 3.11+; the orchestrator requires 3.11.
        import tomllib  # noqa: PLC0415

        return tomllib.loads(target.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001 — unreadable ⇒ treat as empty
        print(f"  ! services.toml unreadable ({e}); treating as empty")
        return {"services": []}


def toml_escape(s: str) -> str:
    """Minimal TOML basic-string escaping (backslash + double-quote).

    Sufficient for our payloads — service names, mode tokens, and URLs.
    No newlines, no control chars in any value we ever write here.
    """
    return s.replace("\\", "\\\\").replace('"', '\\"')


def write_services_toml(state: dict, *, path: Optional[Path] = None) -> None:
    """Serialize ``{services: [...]}`` to ``~/.vct/services.toml``.

    Hand-rolled TOML serializer because ``tomli_w`` isn't in the install-time
    venv. The schema is a flat array of tables — the rust launcher's
    ``AdoptionState`` shape — so a hand-rolled writer is trivial and avoids a
    chicken-and-egg dependency. Atomic via temp-file + rename so a crash
    never leaves a half-written services.toml.
    """
    target = path if path is not None else services_toml_path()
    target.parent.mkdir(parents=True, exist_ok=True)

    lines: list[str] = []
    for entry in state.get("services", []):
        lines.append("[[services]]")
        # Order: name, mode (always present), then optional fields.
        lines.append(f'name = "{toml_escape(entry["name"])}"')
        lines.append(f'mode = "{toml_escape(entry["mode"])}"')
        if entry.get("external_url"):
            lines.append(f'external_url = "{toml_escape(entry["external_url"])}"')
        if entry.get("parallel_port") is not None:
            lines.append(f'parallel_port = {int(entry["parallel_port"])}')
        lines.append("")  # blank line between tables

    body = "\n".join(lines).rstrip() + "\n"
    # v0.2.96: the ONE atomic-write home (governance test
    # test_no_live_os_replace_outside_the_home caught two hand-rolled
    # tmp+os.replace writers here on the WP-7a successor's full sweep).
    atomic_write_text(target, body)


# ===========================================================================
# Owning invocation helpers
# ===========================================================================

def owning_config_files(identity) -> list[Path]:
    """The owning compose files, ABSOLUTISED against the owning
    ``working_dir`` (podman-compose records ``config_files`` exactly as the
    user typed them — often relative).  Empty when nothing usable is
    recorded.  Same rule :func:`vco_lib.code_embed_image.rebuild_command`'s
    identity arm applies to its printed command."""
    working_dir = (getattr(identity, "working_dir", "") or "").strip()
    config_files = (getattr(identity, "config_files", "") or "").strip()
    if not working_dir:
        return []
    out: list[Path] = []
    for part in config_files.split(","):
        part = part.strip()
        if not part:
            continue
        candidate = Path(part)
        out.append(candidate if candidate.is_absolute()
                   else Path(working_dir) / candidate)
    return out


def owning_up_argv(argv_prefix: Sequence[str], identity, service: str,
                   ) -> list[str]:
    """The ROLLBACK invocation: re-create ``service`` under the OWNING
    project (constraints #9).  Structured-argv sibling of
    ``code_embed_image.rebuild_command``'s identity arm (which prints a
    shell string for humans; this is what the adoption executes)."""
    files = owning_config_files(identity)
    project = (getattr(identity, "project", "") or "").strip()
    argv = list(argv_prefix)
    for path in files:
        argv.extend(["-f", str(path)])
    if project:
        argv.extend(["-p", project])
    argv.extend(["--profile", "gpu", "up", "-d", service])
    if files:
        return argv
    # No usable file list — pin the directory by cwd instead (the caller
    # runs with cwd=working_dir).
    return [*argv_prefix, "up", "-d", service]


# ===========================================================================
# Live container state
# ===========================================================================

@dataclass(frozen=True)
class MountSpec:
    """One mount, normalised across podman/docker inspect shapes."""

    kind: str          # "bind" | "volume"
    source: str        # host path (bind) or volume NAME (volume)
    destination: str   # container-side path
    options: str       # "Z" when SELinux relabelled, else ""
    read_only: bool = False  # inspect RW=false / Options or Mode containing ro

    def render_short(self) -> str:
        """The compose short syntax for this mount (storage_ux.rs shape)."""
        if self.kind == "volume":
            return f"{self.source}:{self.destination}"
        suffix = f":{self.options}" if self.options else ""
        return f"{self.source}:{self.destination}{suffix}"

    def key(self) -> tuple[str, str, str]:
        return (self.kind, self.source, self.destination)


@dataclass(frozen=True)
class LiveServiceState:
    """What the running container actually has (inspect, read-only)."""

    mounts: tuple[MountSpec, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    networks: tuple[str, ...] = ()
    healthcheck: Optional[dict] = None
    restart: str = ""
    host_ports: dict[str, str] = field(default_factory=dict)  # cont_port → host
    has_devices: bool = False
    #: the GPU vendor the live device list positively names ("amd" for
    #: /dev/kfd, "nvidia" for /dev/nvidia* / the CDI tag), else None —
    #: :func:`vco_lib.gpu_verify.vendor_of_devices`.
    gpu_vendor: Optional[str] = None
    #: EVERY vendor the live device list names
    #: (:func:`vco_lib.gpu_verify.vendors_of_devices`) — both for a container
    #: carrying AMD and NVIDIA devices, which ``gpu_vendor`` reports as None.
    #: A re-create feeds this to :func:`choose_gpu_vendor`, so such a
    #: container is refused, never re-created under one vendor's overlay.
    gpu_vendors: tuple[str, ...] = ()

    def vendor_evidence(self) -> list[Optional[str]]:
        """This container's vendor evidence for :func:`choose_gpu_vendor`."""
        return list(self.gpu_vendors) or [self.gpu_vendor]


def _inspect_json(ref: str, fmt: str, runtime: str, run: RunFn) -> Optional[Any]:
    """One ``inspect --format`` call; ``None`` on any failure (could not
    look is not a verdict)."""
    try:
        res = run([runtime, "inspect", "--type", "container", "--format", fmt, ref],
                  capture_output=True, **_text_kwargs(), timeout=15)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if res.returncode != 0 or not (res.stdout or "").strip():
        return None
    try:
        return json.loads(res.stdout.strip())
    except ValueError:
        return None


def mount_from_inspect(entry: Any) -> Optional[MountSpec]:
    """ONE ``inspect .Mounts`` entry (podman or docker shape) →
    :class:`MountSpec`; ``None`` for anything that is not a bind or a named
    volume with a source and a destination. The one parser of that shape —
    ``service_detection`` (the candidate detector) projects it to its
    row-shaped ``Mount`` (the SELinux relabel option is not part of a data
    source's identity: :meth:`MountSpec.key`)."""
    if not isinstance(entry, dict):
        return None
    kind = str(entry.get("Type", "") or "").lower()
    if kind not in ("bind", "volume"):
        return None
    options = entry.get("Options") or []
    if isinstance(options, str):
        options = [options]
    mode = str(entry.get("Mode", "") or "")
    relabel = any("Z" in str(o) for o in options) or "Z" in mode
    source = str(entry.get("Source", "") or "")
    if kind == "volume":
        # podman/docker: Name is the volume name; Source is the mountpoint.
        source = str(entry.get("Name", "") or "") or source
    destination = str(entry.get("Destination", "") or "")
    if not source or not destination:
        return None
    read_only = (entry.get("RW") is False
                 or any(str(o).strip() == "ro" for o in options)
                 or "ro" in {p.strip() for p in mode.split(",")})
    return MountSpec(kind, source, destination, "Z" if relabel else "", read_only)


def live_service_state(ref: str, runtime: str, run: RunFn) -> Optional[LiveServiceState]:
    """Read the live container's mounts/env/networks/healthcheck/restart/
    ports/devices.  ``None`` when any probe fails — the caller must treat
    that as "cannot positively reconcile", never as "fine"."""
    raw_mounts = _inspect_json(ref, "{{json .Mounts}}", runtime, run)
    raw_env = _inspect_json(ref, "{{json .Config.Env}}", runtime, run)
    raw_net = _inspect_json(ref, "{{json .NetworkSettings.Networks}}", runtime, run)
    raw_hc = _inspect_json(ref, "{{json .Config.Healthcheck}}", runtime, run)
    raw_restart = _inspect_json(ref, "{{json .HostConfig.RestartPolicy}}", runtime, run)
    raw_ports = _inspect_json(ref, "{{json .HostConfig.PortBindings}}", runtime, run)
    raw_dev = _inspect_json(ref, "{{json .HostConfig.Devices}}", runtime, run)
    if not isinstance(raw_mounts, list) or not isinstance(raw_env, list):
        return None

    mounts = tuple(
        m for m in (mount_from_inspect(e) for e in raw_mounts)
        if m is not None
    )
    env: dict[str, str] = {}
    for item in raw_env:
        if isinstance(item, str) and "=" in item:
            k, _, v = item.partition("=")
            env[k] = v
    networks: tuple[str, ...] = tuple(sorted(raw_net)) if isinstance(raw_net, dict) else ()
    restart = ""
    if isinstance(raw_restart, dict):
        restart = str(raw_restart.get("Name", "") or "")
    host_ports: dict[str, str] = {}
    if isinstance(raw_ports, dict):
        for cont_port, bindings in raw_ports.items():
            if isinstance(bindings, list) and bindings:
                first = bindings[0]
                if isinstance(first, dict) and first.get("HostPort"):
                    host_ports[str(cont_port).split("/")[0]] = str(first["HostPort"])
    has_devices = bool(raw_dev) if isinstance(raw_dev, list) else False
    return LiveServiceState(
        mounts=mounts, env=env, networks=networks,
        healthcheck=raw_hc if isinstance(raw_hc, dict) else None,
        restart=restart, host_ports=host_ports, has_devices=has_devices,
        gpu_vendor=_gpu_verify.vendor_of_devices(raw_dev) if has_devices else None,
        gpu_vendors=_gpu_verify.vendors_of_devices(raw_dev) if has_devices else (),
    )


def _host_gpu_vendor() -> str:
    """The vendor of the ONE card install selects on this host
    (:func:`vco_lib.host_probe.selected_gpu_specs`, ``VCT_GPU_VENDOR``
    honoured), lower-cased; ``""`` when no card or the probe fails."""
    try:
        from vco_lib.host_probe import selected_gpu_specs

        return selected_gpu_specs()[1]
    except Exception:  # noqa: BLE001 — a failed probe is "no evidence"
        return ""


def choose_gpu_vendor(evidence: Sequence[Optional[str]],
                      host_vendor: Optional[Callable[[], str]] = None,
                      ) -> tuple[Optional[str], str]:
    """The GPU vendor whose overlay a re-create composes, from the
    containers' OWN evidence first (their live devices, the owning compose
    stanza): ``(vendor, "")``, or ``(None, reason)`` when the evidence names
    BOTH vendors (one chain carries one overlay — refuse rather than pick).
    With no vendor evidence at all, the host's selected card decides
    (``amd`` → ROCm), else NVIDIA — the pre-v0.2.104 answer, unchanged on
    NVIDIA and CPU hosts. A ROCm container is therefore re-created under
    the ROCm overlay (its ``-rocm`` image pin and ``/dev/kfd`` devices),
    never the NVIDIA one.

    ``host_vendor`` defaults to :func:`_host_gpu_vendor`, resolved at CALL
    time (never bound as a default argument) so a test that patches the
    module attribute reaches the probe this function actually runs."""
    named = {v for v in evidence if v in ("amd", "nvidia")}
    if len(named) > 1:
        # The evidence is flattened across containers, so the text covers
        # both cases: one container holding both device families, or two
        # containers naming one vendor each.
        return None, ("the GPU evidence names both GPU vendors (AMD and "
                      "NVIDIA devices, in one container or across the GPU "
                      "services) — one compose chain carries one GPU "
                      "overlay; refusing rather than picking one")
    if named:
        return named.pop(), ""
    probe = host_vendor if host_vendor is not None else _host_gpu_vendor
    return ("amd" if (probe() or "").lower() == "amd" else "nvidia"), ""


# ===========================================================================
# Compose-side: parse / substitute / merge
# ===========================================================================

_SUBST_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::([-?])(.*?))?\}")


def _substitute_str(value: str, env: dict) -> str:
    """``${VAR}``, ``${VAR:-default}`` and ``${VAR:?error}`` (v0.2.111 NETX:
    the local model server key mount). An unset ``:?`` variable reads as
    empty here — this is a read-only model of the config; compose itself
    stops on it with the message when anything is created."""
    def repl(m: "re.Match[str]") -> str:
        name, op, arg = m.group(1), m.group(2), m.group(3)
        got = env.get(name, "")
        if got != "":
            return got
        return arg if op == "-" else ""

    return _SUBST_RE.sub(repl, value)


def _substitute_tree(node: Any, env: dict) -> Any:
    if isinstance(node, str):
        return _substitute_str(node, env)
    if isinstance(node, dict):
        return {k: _substitute_tree(v, env) for k, v in node.items()}
    if isinstance(node, list):
        return [_substitute_tree(v, env) for v in node]
    return node


def load_compose_doc(path: Path, env: dict) -> Optional[dict]:
    """Parse one compose file with ``${VAR}`` / ``${VAR:-default}``
    substitution.  ``None`` when unreadable/unparseable — or when PyYAML is
    not importable in this interpreter (v0.2.97: install.py reaches this on
    the SYSTEM python, post-venv; the degradation is the caller's existing
    "compose chain unusable" refusal, never a crash)."""
    try:
        import yaml  # local: see the module header — not available at bootstrap
    except ImportError:
        return None

    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(raw, dict):
        return None
    return _substitute_tree(raw, env)


#: service keys whose values are LISTS that compose REPLACES (never merges)
#: when a later file redefines them.
_LIST_REPLACE_SERVICE_KEYS = ("volumes", "ports", "devices", "expose")


def merge_compose(base: dict, override: dict) -> dict:
    """Merge two compose documents with the semantics the axes compared by
    adoption actually observe: maps merge recursively, service
    ``volumes``/``ports``/``devices`` lists are REPLACED (the storage_ux
    bind shape relies on exactly that), ``environment``/``networks`` maps
    merge per key."""
    out: dict = dict(base)
    for key, value in override.items():
        if key == "services" and isinstance(value, dict) \
                and isinstance(out.get("services"), dict):
            merged = dict(out["services"])
            for svc, svc_over in value.items():
                if not isinstance(svc_over, dict):
                    merged[svc] = svc_over
                    continue
                svc_base = merged.get(svc)
                if not isinstance(svc_base, dict):
                    merged[svc] = dict(svc_over)
                    continue
                merged_svc = dict(svc_base)
                for sk, sv in svc_over.items():
                    if sk in _LIST_REPLACE_SERVICE_KEYS or not isinstance(sv, (dict, list)):
                        merged_svc[sk] = sv
                    elif isinstance(merged_svc.get(sk), dict) and isinstance(sv, dict):
                        merged_svc[sk] = {**merged_svc[sk], **sv}
                    else:
                        merged_svc[sk] = sv
                merged[svc] = merged_svc
            out["services"] = merged
        elif key in ("volumes", "networks") and isinstance(value, dict) \
                and isinstance(out.get(key), dict):
            out[key] = {**out[key], **value}
        elif isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge_compose(out[key], value)
        else:
            out[key] = value
    return out


def infrastructure_env_for_substitution(infra_dir: Path) -> dict:
    """The substitution env compose itself would see: the process env plus
    ``infrastructure/.env`` (auto-read by compose from the project dir)."""
    env = dict(os.environ)
    dot_env = infra_dir / ".env"
    if dot_env.is_file():
        for line in dot_env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def _compose_entrypoints(need_gpu: bool, gpu_overlay: Optional[str],
                         infra_dir: Path, env: dict) -> tuple[list[Path], dict]:
    """The -f chain (base + existing overrides) and its merged config, plus
    the GPU overlay appended only when the machine actually runs GPU
    containers — selection by RUNTIME EVIDENCE (live container devices, or
    devices declared in the OWNING compose files read from the machine),
    file by compose FORM (constraints #11)."""
    files: list[Path] = []
    cfg: Optional[dict] = None
    for path in [infra_dir / "docker-compose.yml"] + [
        infra_dir / name for name in _OVERRIDE_FILES
    ]:
        if not path.is_file():
            continue
        doc = load_compose_doc(path, env)
        if doc is None:
            if path.name == "docker-compose.yml":
                return [], {}  # no usable base — nothing to adopt into
            continue  # an unparseable override is skipped, not fatal
        files.append(path)
        cfg = doc if cfg is None else merge_compose(cfg, doc)
    if need_gpu and gpu_overlay:
        overlay_path = infra_dir / gpu_overlay
        doc = load_compose_doc(overlay_path, env)
        if doc is not None:
            files.append(overlay_path)
            cfg = merge_compose(cfg, doc) if cfg is not None else doc
    return files, cfg or {}


def pinned_image(service: str, root: Path, *, gpu_overlay: Optional[str] = None) -> Optional[str]:
    """The image VCO's compose pins for *service* — the base file plus the
    managed overrides, read through the SAME chain :func:`_compose_entrypoints`
    builds for ``hand-to-vco`` (so it names the image a hand-over would run),
    plus *gpu_overlay* (a file name in ``infrastructure/``) when given.

    v0.2.111: every GPU overlay swaps the local model server's image (the
    base file pins the CPU build; ``server-cuda`` / ``server-rocm`` /
    ``server-vulkan`` come from the overlays), so a caller that is about to
    compose WITH an overlay — install step 5's pre-pull and disk check — must
    pass it, or it would pull and size the CPU image while compose then pulls
    the GPU one. Without it this is the base pin (the version comparison of
    :func:`vco_lib.service_reconcile.image_drift`, which reads only the
    version). ``None`` when the chain cannot be read or the service names no
    image."""
    infra_dir = Path(root) / "infrastructure"
    _files, cfg = _compose_entrypoints(bool(gpu_overlay), gpu_overlay, infra_dir,
                                       infrastructure_env_for_substitution(infra_dir))
    image = ((cfg.get("services") or {}).get(service) or {}).get("image")
    return (image.strip() or None) if isinstance(image, str) else None


# ===========================================================================
# Reconciliation
# ===========================================================================

@dataclass
class ServicePlan:
    """The per-service verdict before anything is touched."""

    service: str
    container: str = ""
    identity: Optional[Any] = None
    reason: str = ""                 # non-empty → stays foreign
    live: Optional[LiveServiceState] = None
    override_fragments: dict = field(default_factory=dict)
    #: the OWNING compose files (read from the machine) declare GPU devices
    #: for this service — the second runtime-evidence signal for including
    #: the GPU overlay (live container devices are the first).
    owning_declares_devices: bool = False
    #: the GPU vendor the OWNING stanza declares (``/dev/kfd`` → "amd",
    #: ``nvidia.com/gpu`` / ``driver: nvidia`` → "nvidia"), else None.
    owning_gpu_vendor: Optional[str] = None

    @property
    def adoptable(self) -> bool:
        return not self.reason


# The entry shapes (short syntax with Windows drive letters, long syntax) and
# the top-level volume-name rule live in ONE parser, vco_lib.compose_mounts
# (v0.2.100 F-W2-13 / F-W3-10); this module keeps only the adoption's policy.
_split_mount_entry = _compose_mounts.split_mount_entry
_is_bind_source = _compose_mounts.is_bind_source


def config_mounts(service_cfg: dict, top_volumes: dict) -> dict[str, MountSpec]:
    """The installer-side mounts for one service, by destination, read
    through :func:`vco_lib.compose_mounts.parse_mount_entry` (the one parser
    :func:`vco_lib.data_identity.render_mount` also uses).

    Lenient where the adoption gate can afford it: an entry this parser
    cannot read, or an anonymous one, is skipped — the gate then sees that
    destination as absent from the config and refuses any live mount there
    (``_mount_problems``: "lost by the reconciled config"). A named volume
    resolves through :func:`vco_lib.compose_mounts.volume_real_name` (explicit
    ``name:``/``external`` wins — the base file pins all three); a key whose
    real name the Python merge cannot derive (no ``name:``, project not known
    here) stays the bare key."""
    out: dict[str, MountSpec] = {}
    entries = service_cfg.get("volumes") or []
    if isinstance(entries, str):
        entries = [entries]
    for i, raw in enumerate(entries):
        where = f"volumes[{i}]"
        try:
            entry = _compose_mounts.parse_mount_entry(raw, where)
        except _compose_mounts.MountShapeError:
            continue
        if entry is None or not entry.source or not entry.target:
            continue
        kind, source = entry.kind or "volume", entry.source
        if kind == "volume":
            try:
                source = _compose_mounts.volume_real_name(top_volumes, source, where, None)
            except _compose_mounts.MountShapeError:
                pass
        out[entry.target] = MountSpec(kind, source, entry.target, entry.options)
    return out


def _fragment_volume_key(dest: str, service: str) -> str:
    for svc, target in CONTAINER_MOUNT_TARGETS.items():
        if dest == target:
            return CANONICAL_VOLUME_KEYS[svc]
    stem = re.sub(r"[^a-z0-9_]+", "_", dest.strip("/").lower()).strip("_")
    return f"adopted_{service}_{stem or 'data'}"


def knob_owned_services(env: dict) -> set[str]:
    """Services whose data source a ``compose_env.DATA_KNOBS`` key sets in
    the substitution *env* (``infrastructure/.env`` + process env). For
    them the knob — projected from the service_endpoints row — is the ONE
    home of the data identity, so adoption carries no mount fragment."""
    return {
        service for service, pair in _compose_env.DATA_KNOBS.items()
        if any(str(env.get(key, "") or "").strip() for key in pair)
    }


def reconcile_service(service: str, live: LiveServiceState, cfg_service: dict,
                      top_volumes: dict, *, knob_owned: bool = False,
                      ) -> tuple[dict, list[str]]:
    """Plan the override fragments that make the installer's EFFECTIVE
    config match the live container on every compared axis.

    ``knob_owned``: the service's data-source knob is set, so its mounts are
    NOT carried as a fragment (plan §4c.6 — one concern, one home: a mount
    stated in two files could disagree). The verification gates then judge
    the knob's config as-is, and refuse if it differs from the live mounts.

    Returns ``(fragments, refusals)``.  ``refusals`` is ALWAYS EMPTY as of
    WP-4 review MINOR-2 — reconciliation here is total by construction
    (binds survive as binds, volumes alias, env/healthcheck/restart/ports/
    networks carry the live values), so this function has no unreconcilable
    case to name.  The refusal duty belongs to the VERIFICATION gates
    (``_mount_problems`` run on the fragments-simulated config and again on
    the rendered override): they name the exact difference that cannot be
    positively reconciled — including the cases this function cannot model
    (an exotic live mount kind falls through as a volume mismatch and is
    refused there) — and a service with any refusal stays foreign
    (constraints #2/#3/#6).  The channel is kept (not deleted) so a future
    in-function refusal has one home to land in."""
    fragments: dict = {"mounts": [], "volume_aliases": {}, "environment": {},
                       "healthcheck": None, "restart": "", "ports": [],
                       "networks": {}}
    refusals: list[str] = []

    config_mounts_by_dest = config_mounts(cfg_service, top_volumes)
    live_dests = {m.destination for m in live.mounts}
    final_entries: list[str] = []
    aliases: dict[str, str] = {}
    mounts_differ = False

    for live_mount in live.mounts:
        dest = live_mount.destination
        current = config_mounts_by_dest.get(dest)
        if live_mount.kind == "bind":
            # A live BIND must survive byte-for-byte as a bind — never a
            # named volume (the 110 GB shared ollama models bind).
            final_entries.append(live_mount.render_short())
            if (current is None or current.kind != "bind"
                    or current.source != live_mount.source
                    or current.options != live_mount.options):
                mounts_differ = True
        else:
            key = _fragment_volume_key(dest, service)
            current_name = (current.source
                            if current is not None and current.kind == "volume"
                            else "")
            if current_name != live_mount.source:
                aliases[key] = live_mount.source
                mounts_differ = True
            final_entries.append(f"{key}:{dest}")

    # A base-declared mount the LIVE container does not have is carried as
    # ABSENT by the same volumes-list replacement (lists replace on merge,
    # so the override's list is the final list) — the live state is the
    # behavior to preserve, and the final-mounts verifier below proves it.
    if set(config_mounts_by_dest) - live_dests:
        mounts_differ = True

    if knob_owned:
        mounts_differ = False
        aliases = {}
    if mounts_differ:
        fragments["mounts"] = sorted(final_entries)

    # Env (see CANONICAL_ENV_TARGETS): canonical fix value, else the
    # installer's effective value, else the live container's value.
    canonical_for_service = CANONICAL_ENV_TARGETS.get(service, {})
    for key in BEHAVIOR_CRITICAL_ENV_KEYS:
        effective = str((cfg_service.get("environment") or {}).get(key, "") or "")
        canonical = canonical_for_service.get(key)
        target = canonical if canonical is not None else (effective
                                                          or live.env.get(key, ""))
        if target and str(target) != effective:
            fragments["environment"][key] = str(target)

    # Healthcheck presence (model_router's depends_on gates on it).
    if live.healthcheck is not None and not cfg_service.get("healthcheck"):
        test = live.healthcheck.get("Test")
        if isinstance(test, list) and test:
            hc: dict[str, Any] = {"test": test}
            for src, dst, scale in (
                ("Interval", "interval", 1e9), ("Timeout", "timeout", 1e9),
                ("StartPeriod", "start_period", 1e9),
            ):
                raw = live.healthcheck.get(src)
                if isinstance(raw, (int, float)) and raw > 0:
                    hc[dst] = f"{max(1, int(raw // scale))}s"
            retries = live.healthcheck.get("Retries")
            if isinstance(retries, int) and retries > 0:
                hc["retries"] = retries
            fragments["healthcheck"] = hc

    # Restart policy.
    if live.restart and str(cfg_service.get("restart", "") or "") != live.restart:
        fragments["restart"] = live.restart

    # Host ports: carry the live mapping when the effective config maps a
    # container port to a different host port.
    cfg_ports = cfg_service.get("ports") or []
    if isinstance(cfg_ports, str):
        cfg_ports = [cfg_ports]
    effective_ports: dict[str, str] = {}
    for entry in cfg_ports:
        if isinstance(entry, str):
            # `[ip:]host:container[/proto]` — v0.2.111 NETX: every VCO port
            # carries the bind ip (`127.0.0.1:8081:8080`), so the host port is
            # the second-to-last field, never the first.
            parts = entry.split(":")
            if len(parts) >= 2:
                host, cont = parts[-2], parts[-1].split("/")[0]
                effective_ports[cont] = host
        elif isinstance(entry, dict):
            cont = str(entry.get("target", "") or "").split("/")[0]
            host = str(entry.get("published", "") or "")
            if cont and host:
                effective_ports[cont] = host
    for cont_port, live_host in live.host_ports.items():
        if effective_ports.get(cont_port, live_host) != live_host:
            fragments["ports"].append(f"{live_host}:{cont_port}")

    # Networks: keep a leg on every network the live container is on, with
    # the service-name alias — the model_router DNS dependency.
    for net in live.networks:
        fragments["networks"][net] = None  # alias = bare service name

    fragments["volume_aliases"] = aliases
    return fragments, refusals


def _mount_problems(final_service: dict, final_top_volumes: dict,
                    live: LiveServiceState, service: str) -> list[str]:
    """The hard data-plane gate's COMPARISON CORE: require the mounts of an
    arbitrary FINAL effective service config to match the live ones exactly
    (binds byte-for-byte; named volumes by resolved name; nothing added the
    live container does not have).  Called on the fragments-simulated config
    (below) and again on the RENDERED override merged into the base chain
    (:func:`adopt_services`) — the docstring's "verified by recomputing the
    effective config with the override present" promise is the second call."""
    final = config_mounts(final_service, final_top_volumes)
    live_by_dest = {m.destination: m for m in live.mounts}
    problems: list[str] = []
    for dest, live_mount in live_by_dest.items():
        got = final.get(dest)
        if got is None:
            problems.append(f"mount {dest} lost by the reconciled config")
        elif got.kind != live_mount.kind:
            problems.append(
                f"mount {dest}: live {live_mount.kind} would become {got.kind} "
                f"(named-volume replacement attempt — refused)"
            )
        elif got.kind == "bind" and (got.source, got.options) != (live_mount.source, live_mount.options):
            problems.append(
                f"bind {dest}: live {live_mount.source}:{live_mount.options} would "
                f"become {got.source}:{got.options}"
            )
        elif got.kind == "volume" and got.source != live_mount.source:
            problems.append(
                f"volume {dest}: live {live_mount.source} would become {got.source}"
            )
    for dest in set(final) - set(live_by_dest):
        if _is_key_file_mount(final[dest]):
            continue
        problems.append(
            f"mount {dest} absent live would be ADDED by the reconciled config"
        )
    return problems


def _is_key_file_mount(mount: MountSpec) -> bool:
    """Exactly THIS machine's canonical key file, read-only at its one target.

    A different read-only bind source at that destination is not a credential
    VCO installed and receives no exemption.
    """
    from vco_lib.local_model_server.api_key import CONTAINER_KEY_PATH, key_path  # noqa: PLC0415

    options = {o.strip() for o in (mount.options or "").split(",")}
    # Canonical host filesystem paths on BOTH sides: compose may spell the
    # same source with `..` or a symlink. Docker Desktop/WSL may instead
    # report a backend-translated path; VCO does not guess a reverse mapping —
    # an unresolved mismatch remains a refusal rather than over-approving it.
    source = Path(mount.source).expanduser().resolve(strict=False)
    expected = key_path().expanduser().resolve(strict=False)
    return (mount.destination == CONTAINER_KEY_PATH and mount.kind == "bind"
            and source == expected and (mount.read_only or "ro" in options))


def _verify_final_mounts(fragments: dict, cfg_service: dict, top_volumes: dict,
                         live: LiveServiceState, service: str, *,
                         knob_owned: bool = False) -> list[str]:
    """The hard data-plane gate, fragments side: recompute the effective
    config WITH the planned fragments and require the mounts to match the
    live ones exactly.  This is one gate the plan's red-proof mutates —
    accepting a mismatch here must fail the refusal test, not pass
    silently.  A ``knob_owned`` service has no mount fragment: its config
    is judged exactly as the knob renders it."""
    if knob_owned:
        return _mount_problems(cfg_service, top_volumes, live, service)
    simulated = dict(cfg_service)
    volume_entries = []
    for m in live.mounts:
        if m.kind == "bind":
            volume_entries.append(m.render_short())
        else:
            key = _fragment_volume_key(m.destination, service)
            volume_entries.append(f"{key}:{m.destination}")
    simulated["volumes"] = volume_entries
    top = dict(top_volumes)
    for key, name in (fragments.get("volume_aliases") or {}).items():
        top[key] = {"external": True, "name": name}
    return _mount_problems(simulated, top, live, service)


# ===========================================================================
# Override rendering (storage_ux.rs shapes)
# ===========================================================================

def existing_managed_override(infra_dir: Path) -> Optional[dict]:
    """The parsed managed override already in *infra_dir* (the first of the
    two auto-load names that exists and carries the managed marker), or
    ``None``. A user-authored file is never read as ours."""
    try:
        import yaml  # local: see the module header — not available at bootstrap
    except ImportError:
        return None  # same degradation as "no managed override readable"

    for name in _OVERRIDE_FILES:
        target = infra_dir / name
        if not target.is_file():
            continue
        try:
            text = target.read_text(encoding="utf-8")
        except OSError:
            return None
        if _OVERRIDE_MANAGED_MARKER not in text:
            return None
        try:
            doc = yaml.safe_load(text)
        except yaml.YAMLError:
            return None
        return doc if isinstance(doc, dict) else None
    return None


def render_adoption_override(plans: Sequence[ServicePlan], *,
                             preserve: Optional[dict] = None,
                             replacing: Sequence[str] = ()) -> str:
    """Render ``infrastructure/compose.override.yaml`` for the adoptable
    plans — bind/external-alias/healthcheck/env stanzas per service in the
    storage_ux.rs generator shapes, plus the network-preservation block.

    ``preserve`` (the existing managed override) keeps the stanzas of every
    service NOT in ``replacing`` — a ``services=``-limited run (the
    code_embed migration) must not erase what an earlier adoption carried
    for the others. A replaced service's stanza and its canonical volume
    alias come only from this run's plan."""
    services_block: dict[str, Any] = {}
    networks_block: dict[str, Any] = {}
    volumes_block: dict[str, Any] = {}
    if isinstance(preserve, dict):
        replaced = set(replacing)
        replaced_keys = {CANONICAL_VOLUME_KEYS[s] for s in replaced if s in CANONICAL_VOLUME_KEYS}
        # A stanza or adopted volume written under a service's old name
        # (`ollama`, before v0.2.111) belongs to its current service.
        replaced_prefixes = tuple(
            f"adopted_{s}_" for s in replaced | {
                old for old, new in _se.SERVICE_INPUT_ALIASES.items() if new in replaced})
        kept_services: dict[str, Any] = preserve.get("services") or {}
        kept_networks: dict[str, Any] = preserve.get("networks") or {}
        kept_volumes: dict[str, Any] = preserve.get("volumes") or {}
        for kept_name, stanza in kept_services.items():
            name = _se.current_service_name(str(kept_name))
            if name in replaced or not (isinstance(stanza, dict) and stanza):
                continue
            if name != str(kept_name) and name in kept_services:
                continue  # the stanza already under the current name wins
            services_block[name] = stanza
        for net, spec in kept_networks.items():
            networks_block[str(net)] = spec
        for key, spec in kept_volumes.items():
            if key not in replaced_keys and not str(key).startswith(replaced_prefixes):
                volumes_block[key] = spec
    for plan in plans:
        if not plan.adoptable or plan.live is None:
            continue
        frag = plan.override_fragments
        svc: dict[str, Any] = {}
        if frag.get("mounts"):
            svc["volumes"] = sorted(frag["mounts"])
        if frag.get("environment"):
            svc["environment"] = {
                k: v for k, v in sorted(frag["environment"].items())
                if v is not None
            }
        if frag.get("healthcheck"):
            svc["healthcheck"] = frag["healthcheck"]
        if frag.get("restart"):
            svc["restart"] = frag["restart"]
        if frag.get("ports"):
            svc["ports"] = sorted(frag["ports"])
        nets: dict[str, Any] = {}
        for net in sorted((frag.get("networks") or {})):
            nets[net] = {"aliases": [plan.service]}
            networks_block[net] = {"external": True}
        if nets:
            svc["networks"] = {"default": {}, **nets}
        if svc:
            services_block[plan.service] = svc
        for key, name in sorted((frag.get("volume_aliases") or {}).items()):
            volumes_block[key] = {"external": True, "name": name}
    # The service-level "default" leg (dual-homing: the project default network
    # + every live network) must ALSO be declared top-level, or standalone
    # podman-compose refuses the chain with "missing networks: default" (it
    # validates that every service-referenced network is declared; docker
    # compose auto-creates default and is unaffected). Declaring it keeps the
    # two runtimes on the SAME topology — dropping the service leg instead
    # would move podman's default-network services onto the single external
    # net, diverging from docker. Scanning the FINAL `services_block` (not
    # just this run's plans) is what makes the invariant hold on the
    # `preserve=` path too: a partial re-adoption whose plan has no live
    # networks keeps a preserved stanza that already carries the leg, and
    # re-emitting that reference with no declaration would resurrect the exact
    # refusal this fixes.
    if any(
        isinstance(stanza.get("networks"), dict) and "default" in stanza["networks"]
        for stanza in services_block.values()
    ):
        networks_block.setdefault("default", {})
    body = {"services": services_block or {}}
    body["networks"] = networks_block or {}
    body["volumes"] = volumes_block or {}
    try:
        import yaml  # local: see the module header — not available at bootstrap
    except ImportError as exc:
        # Loud, never silent: the override cannot be rendered without PyYAML.
        # The install path never gets here (load_compose_doc's guard already
        # refused the chain); a direct caller learns the reason, not a
        # ModuleNotFoundError from an unrelated frame.
        raise RuntimeError(
            "PyYAML is not importable in this interpreter — the adoption "
            "override cannot be rendered (re-run install.py)"
        ) from exc

    text = yaml.safe_dump(body, default_flow_style=False, sort_keys=True)
    return _OVERRIDE_HEADER + "\n" + text


def write_adoption_override(infra_dir: Path, body: str) -> Optional[str]:
    """Write the override ATOMICALLY to BOTH auto-load names (the C-RT-5
    convention).  REFUSES (returns the reason) when an existing override is
    user-authored (no managed marker) — never clobber a user's file — and
    (v0.2.102 P299-B2) when the two halves already DIVERGE: one of them may be
    a hand edit that kept the marker, and writing one body to both would
    silently discard it (the doctor reports the pair as
    ``compose_override_pair_diverged``)."""
    from vco_lib.compose_override_pair import divergent_pair_refusal

    diverged = divergent_pair_refusal(infra_dir)
    if diverged is not None:
        return diverged
    for name in _OVERRIDE_FILES:
        target = infra_dir / name
        if target.is_file():
            existing = target.read_text(encoding="utf-8")
            if existing.strip() and _OVERRIDE_MANAGED_MARKER not in existing:
                return (f"{target} exists and does not carry the managed-marker "
                        f"header — refusing to overwrite a user-authored override")
    for name in _OVERRIDE_FILES:
        target = infra_dir / name
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, body)
    return None


#: Every file name compose auto-loads as an override beside the base file
#: (the managed pair is :data:`_OVERRIDE_FILES`; a user may have written any).
_AUTOLOAD_OVERRIDE_NAMES: tuple[str, ...] = (
    *_OVERRIDE_FILES, "compose.override.yml", "docker-compose.override.yaml",
)
_SERVICES_LINE_RE = re.compile(r"services:[ \t]*(#.*)?")
_BLOCK_KEY_RE = re.compile(r"(?P<indent> +)(?P<q>[\"']?)(?P<key>[A-Za-z0-9_.-]+)(?P=q):(?P<rest>(?:[ \t].*)?)")


@dataclass(frozen=True)
class OverrideServiceRename:
    """What :func:`rename_override_services` did in one compose directory."""

    #: Managed override files whose old service stanza now has its current name.
    renamed: tuple[Path, ...] = ()
    #: Files VCO must not rewrite that still name an old service, each with the
    #: action the user has to take (compose rejects the merged project).
    needs_action: tuple[tuple[Path, str], ...] = ()


def _rename_service_keys(text: str) -> tuple[str, list[str], list[str]]:
    """Rename every old service key (:data:`vco_lib.service_endpoints.
    SERVICE_INPUT_ALIASES`) that is a direct child of the top-level block
    ``services:`` — the key alone; every other byte, comment and line ending
    stays. Returns ``(text, renamed_old_names, conflicting_old_names)``; an
    old name whose current name is ALSO a key is a conflict and is left."""
    lines = text.splitlines(keepends=True)
    keys: dict[str, tuple[int, "re.Match[str]"]] = {}
    in_services = False
    child_indent: Optional[int] = None
    for i, raw in enumerate(lines):
        line = raw.rstrip("\r\n")
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            in_services = bool(_SERVICES_LINE_RE.fullmatch(line))
            child_indent = None
            continue
        if not in_services:
            continue
        if child_indent is None:
            child_indent = indent
        if indent == child_indent and (m := _BLOCK_KEY_RE.fullmatch(line)):
            keys.setdefault(m.group("key"), (i, m))
    renamed: list[str] = []
    conflicts: list[str] = []
    for old, new in _se.SERVICE_INPUT_ALIASES.items():
        if old not in keys:
            continue
        if new in keys:
            conflicts.append(old)
            continue
        i, m = keys[old]
        ending = lines[i][len(lines[i].rstrip("\r\n")):]
        q = m.group("q")
        lines[i] = f"{m.group('indent')}{q}{new}{q}:{m.group('rest')}{ending}"
        renamed.append(old)
    return "".join(lines), renamed, conflicts


def rename_override_services(compose_dir: Path) -> OverrideServiceRename:
    """v0.2.111: give a pre-rename override's service stanza its current
    name (``services.ollama`` → ``services.local_models``) so compose can
    merge it with the base file, which defines only ``local_models``.

    Rewrites ONLY the managed pair (:data:`_OVERRIDE_FILES` carrying
    :data:`_OVERRIDE_MANAGED_MARKER` — the bind-mode storage override and the
    adoption override); only the key changes, byte for byte. Idempotent: a
    file already on the current name is not touched. An override VCO did not
    write that names an old service, or a managed file naming BOTH names, is
    never rewritten — it is reported with the edit the user has to make.
    Volume keys (``ollama_data``) are data-location names and stay."""
    renamed: list[Path] = []
    needs_action: list[tuple[Path, str]] = []
    for name in _AUTOLOAD_OVERRIDE_NAMES:
        target = compose_dir / name
        if not target.is_file():
            continue
        try:
            raw = target.read_bytes()
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        new_text, old_names, conflicts = _rename_service_keys(text)
        if conflicts:
            needs_action.append((target, "it names both " + ", ".join(
                f"`{o}:` and `{_se.SERVICE_INPUT_ALIASES[o]}:`" for o in conflicts)
                + " under services: — merge the old stanza into the new one and delete it"))
            continue
        if not old_names:
            continue
        if name in _OVERRIDE_FILES and _OVERRIDE_MANAGED_MARKER in text:
            atomic_write_text(target, new_text, mode=target.stat().st_mode & 0o777)
            renamed.append(target)
        else:
            needs_action.append((target, "rename the service key " + ", ".join(
                f"`{o}:` to `{_se.SERVICE_INPUT_ALIASES[o]}:`" for o in old_names)
                + " under services: (the base compose file no longer defines it)"))
    return OverrideServiceRename(renamed=tuple(renamed), needs_action=tuple(needs_action))


def report_override_renames(root: Path, *, log_event: Optional[Callable[..., Any]] = None,
                            out: LogFn = print) -> list[OverrideServiceRename]:
    """:func:`rename_override_services` for every compose directory of the
    install at *root* (``compose_override_pair.SEARCH_SUBDIRS``), each change
    and each needed user action printed. ``install.py`` calls it at the top of
    step [5b], before anything in the run loads the compose project."""
    from vco_lib.compose_override_pair import SEARCH_SUBDIRS  # noqa: PLC0415

    results: list[OverrideServiceRename] = []
    for sub in SEARCH_SUBDIRS:
        result = rename_override_services(root / sub)
        results.append(result)
        for path in result.renamed:
            out(f"  compose override: renamed the service `ollama:` to `local_models:` in {path}")
        for path, action in result.needs_action:
            out(f"  ACTION NEEDED — {path}: {action}. Until then compose rejects the whole "
                "project (\"service has neither an image nor a build context\").")
        if log_event is not None and (result.renamed or result.needs_action):
            log_event("5b/10", "warn" if result.needs_action else "info",
                      "compose override service rename",
                      data={"renamed": [str(p) for p in result.renamed],
                            "needs_action": [str(p) for p, _ in result.needs_action]})
    return results


# ===========================================================================
# Health probes
# ===========================================================================

FetchFn = Callable[[str, float], Optional[int]]

HEALTH_PATHS: dict[str, str] = {
    "weaviate": "/v1/.well-known/ready",
    "local_models": MODELS_LIST_PATH,  # v0.2.111: llama-server and Ollama both answer it
    "code_embed": "/health",
}


def _default_fetch(url: str, timeout: float) -> Optional[int]:
    from vco_lib.local_model_server.api_key import LocalModelsKeyError  # noqa: PLC0415
    from vco_lib.service_probe_http import open_probe  # noqa: PLC0415

    try:
        with open_probe(url, timeout) as resp:  # a redirect is an error, never followed
            return int(resp.status)
    except LocalModelsKeyError:
        raise  # v0.2.111 NETX: a missing key is a broken install, never "not answering"
    except Exception:  # noqa: BLE001 — every failure is "not answering (yet)"
        return None


def live_http_host_port(service: str, live: Optional[LiveServiceState]) -> str:
    """The host port *live* publishes for *service*'s HTTP container port,
    else its first published port that is not Weaviate's gRPC one, else
    ``""``."""
    if live is None:
        return ""
    wanted = live.host_ports.get(HTTP_CONTAINER_PORTS.get(service, ""))
    if wanted:
        return str(wanted)
    for cont, host in live.host_ports.items():
        if not (service == "weaviate" and cont == WEAVIATE_GRPC_CONTAINER_PORT):
            return str(host)
    return ""


def host_port_for(service: str, plans: Sequence[ServicePlan],
                  defaults: Optional[dict[str, int]] = None) -> str:
    """The adopted host port for ``service`` — from the live state when
    known (the adopted container keeps its ports), else the canonical
    default."""
    for plan in plans:
        if plan.service == service and plan.live is not None:
            port = live_http_host_port(service, plan.live)
            if port:
                return port
    defaults = defaults or {"weaviate": 8081, "local_models": 11435, "code_embed": 11440}
    return str(defaults.get(service, 0))


def wait_healthy(service: str, host_port: str, fetch: FetchFn,
                 timeout_s: float = 90.0, interval_s: float = 2.0) -> bool:
    """Poll the service's canonical health endpoint until it answers 200."""
    url = f"http://127.0.0.1:{host_port}{HEALTH_PATHS[service]}"
    deadline = time.monotonic() + timeout_s
    while True:
        if fetch(url, 2.0) == 200:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval_s)


# ===========================================================================
# The adoption flow
# ===========================================================================

@dataclass
class AdoptionResult:
    adopted: list[str] = field(default_factory=list)
    refused: dict[str, str] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    lines: list[str] = field(default_factory=list)
    #: every podman/compose argv executed, in order — the audit trail tests
    #: assert against (never a volume subcommand, never a project down).
    argv_log: list[list[str]] = field(default_factory=list)
    #: ledger rows the compose recovery owes (a refused heal — e.g. a
    #: network another tool labelled, with containers attached — v0.2.100
    #: F-W1-13); the caller adds them to its report.
    entries: list = field(default_factory=list)


def _run_logged(argv: list[str], run: RunFn, result: AdoptionResult, **kw):
    result.argv_log.append(list(argv))
    return run(argv, **kw)




def _collateral_warning(plans: Sequence[ServicePlan], runtime: str, run: RunFn,
                        log: LogFn) -> None:
    """Constraint #4: enumerate every OTHER container in the owning project
    — the services that stay (model_router, neo4j) — and warn that their
    service-name DNS aliases are preserved by the generated override."""
    identities = [p.identity for p in plans if p.identity is not None]
    if not identities:
        return
    project = getattr(identities[0], "project", "")
    if not project:
        return
    try:
        res = run(
            [runtime, "ps", "-a", "--format", "{{.Names}}",
             "--filter", f"label={_containers.COMPOSE_PROJECT_LABEL}={project}"],
            capture_output=True, **_text_kwargs(), timeout=15,
        )
    except (subprocess.TimeoutExpired, OSError):
        return
    if res.returncode != 0:
        return
    adopted_names = {p.container for p in plans}
    others = [n for n in (res.stdout or "").split() if n and n not in adopted_names]
    if others:
        log(
            f"  [collateral] the owning project '{project}' still runs: "
            + ", ".join(others)
        )
        log(
            "  [collateral] their service-name DNS aliases on the shared "
            "network are preserved by the generated override."
        )


def owning_service_config(identity) -> Optional[dict]:
    """The OWNING home's merged ``services:`` mapping, read from the machine
    (labels → working_dir + config_files — read-only evidence, constraints
    #1/#7: the owning files are never written).  ``None`` when the owning
    side cannot be parsed; the caller then falls back to the other runtime
    evidence instead of guessing."""
    files = owning_config_files(identity)
    working_dir = (getattr(identity, "working_dir", "") or "").strip()
    if not files or not working_dir:
        return None
    env = dict(os.environ)
    dot_env = Path(working_dir) / ".env"
    if dot_env.is_file():
        for line in dot_env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                env[k.strip()] = v.strip().strip('"').strip("'")
    cfg: Optional[dict] = None
    for path in files:
        doc = load_compose_doc(path, env)
        if doc is None:
            return None
        cfg = doc if cfg is None else merge_compose(cfg, doc)
    services = (cfg or {}).get("services")
    return services if isinstance(services, dict) else None


def _declares_devices(service_cfg: dict) -> bool:
    """Does a compose service stanza declare GPU devices (CDI ``devices:``
    or ``deploy.resources.reservations.devices``)?"""
    if service_cfg.get("devices"):
        return True
    deploy = service_cfg.get("deploy")
    if isinstance(deploy, dict):
        resources = deploy.get("resources")
        if isinstance(resources, dict):
            reservations = resources.get("reservations")
            if isinstance(reservations, dict) and reservations.get("devices"):
                return True
    return False


def _plan_all(root: Path, runtime: str, run: RunFn, log: LogFn,
              resolution: Optional[Any] = None,
              services: Sequence[str] = ADOPTION_ORDER,
              container_refs: Optional[Mapping[str, str]] = None,
              ) -> tuple[list[ServicePlan], list[Path]]:
    """Read-only phase: per-service verdicts for *services* (in
    :data:`ADOPTION_ORDER`; a service not named is not planned, so it can
    never be touched).  Nothing is stopped here.

    ``container_refs``: service → the EXACT container to plan (``hand-to-vco``
    passes the adopted row's ``container_name``). A named container is never
    substituted by a canonically-named one — a stale ``vco_weaviate`` from an
    earlier install must not be taken over in place of the container the row
    says VCO uses — and a named container that does not exist refuses."""
    unknown = [s for s in services if s not in ADOPTION_ORDER]
    if unknown:
        raise ValueError(f"not adoptable services: {unknown} (known: {ADOPTION_ORDER})")
    infra_dir = root / "infrastructure"
    own_project = _containers.own_compose_project(root)

    compose_argv: list[str] = [runtime, "compose"]
    compose_form: Optional[str] = None
    if resolution is not None:
        if getattr(resolution, "compose", None):
            compose_argv = [str(p) for p in resolution.compose]
        compose_form = getattr(resolution, "compose_form", None)

    env = infrastructure_env_for_substitution(infra_dir)
    knob_owned = knob_owned_services(env)
    plans: list[ServicePlan] = []
    for service in (s for s in ADOPTION_ORDER if s in services):
        plan = ServicePlan(service=service)
        plans.append(plan)
        if container_refs is not None and service in container_refs:
            ref = container_refs[service] or None
            if not ref:
                plan.reason = "no container named — nothing to adopt"
                continue
            # v0.2.105: the ONE shared lookup. THE pre-fix bug lived here:
            # `{{json .Id}}` is the one template form podman 4.9 refuses
            # (exit 125, "can't evaluate field Id in type interface {}" —
            # plain `{{.Id}}` works on podman), so the old probe refused a
            # running container on every podman host.
            container_id = _containers.container_id(ref, runtime, run=run)
            if not (isinstance(container_id, str) and container_id):
                plan.reason = f"container '{ref}' does not exist (or could not be inspected)"
                continue
        else:
            try:
                ref = _containers.find_existing_container(service, runtime)
            except Exception:  # noqa: BLE001 — probe failure → nothing to adopt
                ref = None
        if not ref:
            plan.reason = "no existing container — nothing to adopt"
            continue
        plan.container = ref
        try:
            identity = _containers.compose_identity_of(ref, runtime, run=run)
        except Exception:  # noqa: BLE001
            identity = None
        plan.identity = identity
        own_reason = _containers.foreign_compose_identity(identity, own_project)
        named = container_refs is not None and service in container_refs
        if own_reason is None and not named:
            plan.reason = "already owned by this install's compose project"
            continue
        # A container NAMED by ``hand-to-vco`` that already carries this
        # install's compose project is still re-created: its row says VCO
        # only USES it (``adopted_container`` — e.g. an earlier install's
        # "adopt" decision on VCO's own container), so no update has ever
        # brought it to the shipped image and env. Same guarded flow; the
        # rollback re-creates it under the same (own) project and files.
        own_reason = own_reason or f"named by hand-to-vco under '{own_project}'"
        # Constraint #1: the owner's files must exist on disk — else there
        # is nothing to compare against and nothing to roll back to.
        owning_files = owning_config_files(identity) if identity is not None else []
        if identity is None or not owning_files:
            plan.reason = (
                "owning compose identity could not be read positively "
                f"({own_reason}) — refusing rather than guess"
            )
            continue
        if not all(p.is_file() for p in owning_files):
            plan.reason = (
                f"owning config files missing on disk "
                f"({', '.join(str(p) for p in owning_files)})"
            )
            continue
        live = live_service_state(ref, runtime, run)
        if live is None or not live.mounts:
            plan.reason = "could not positively read the live container's state"
            continue
        plan.live = live
        owning_services = owning_service_config(identity) or {}
        plan.owning_declares_devices = _declares_devices(
            owning_services.get(service) or {}
        )
        plan.owning_gpu_vendor = _gpu_verify.vendor_of_compose_service(
            owning_services.get(service) or {}
        )

    # GPU evidence: live container devices, or the OWNING files (machine
    # evidence) declaring devices for the service.  Either signal selects
    # the overlay; the FILE is chosen by compose FORM (constraints #11).
    gpu_services = [p for p in plans
                    if p.live is not None
                    and (p.live.has_devices or p.owning_declares_devices)]
    # The overlay FILE follows the compose that parses it — the DETECTED
    # provider (a `podman compose` may delegate to either engine), not the
    # bare form (v0.2.100 F-W1-13 / L1-F10) — and the VENDOR follows the
    # containers' own devices, then the host's card (v0.2.104 R2 M2: a ROCm
    # Ollama is re-created under the ROCm overlay and its `-rocm` image).
    gpu_vendor: Optional[str] = None
    vendor_refusal = ""
    if gpu_services:
        gpu_vendor, vendor_refusal = choose_gpu_vendor(
            [v for p in gpu_services
             for v in (p.live.vendor_evidence() if p.live is not None else [None])]
            + [p.owning_gpu_vendor for p in gpu_services])
    gpu_overlay = _compose_provider.overlay_for_provider(
        _compose_provider.detect(runtime, argv=compose_argv, run=run)
        or _compose_provider.provider_from_form(compose_form, runtime=runtime),
        gpu_vendor, infra_dir) if gpu_services and gpu_vendor else None
    overlay_missing = gpu_overlay is None or not (infra_dir / gpu_overlay).is_file()
    if gpu_services and vendor_refusal:
        for plan in gpu_services:
            plan.reason = vendor_refusal
    elif gpu_services and overlay_missing:
        for plan in gpu_services:
            plan.reason = (
                f"the running service uses GPU devices but no overlay matches "
                f"the compose form '{compose_form}' — refusing rather than "
                f"silently dropping the GPUs"
            )
    files, cfg = _compose_entrypoints(bool(gpu_services) and not overlay_missing,
                                      gpu_overlay, infra_dir, env)
    top_volumes = cfg.get("volumes") or {}
    services_cfg = cfg.get("services") or {}

    # Verify the chosen chain (incl. the form-chosen overlay) PARSES under
    # the actual provider before anything is stopped (constraints #11).
    if files and gpu_overlay in {str(p.name) for p in files}:
        probe = [*compose_argv]
        for path in files:
            probe.extend(["-f", str(path)])
        probe.append("config")
        try:
            res = run(probe, capture_output=True, **_text_kwargs(), timeout=60,
                      env=_compose_env.compose_process_env())
            parses = res.returncode == 0
        except (subprocess.TimeoutExpired, OSError):
            parses = False
        if not parses:
            for plan in plans:
                if plan.live is not None and (plan.live.has_devices
                                              or plan.owning_declares_devices):
                    plan.reason = (
                        f"the compose-form GPU overlay ({gpu_overlay}) does not "
                        f"parse under the actual provider — refusing"
                    )
                    plan.live = None

    for plan in plans:
        if plan.live is None:
            continue
        cfg_service = services_cfg.get(plan.service) or {}
        owned_by_knob = plan.service in knob_owned
        fragments, refusals = reconcile_service(
            plan.service, plan.live, cfg_service, top_volumes,
            knob_owned=owned_by_knob,
        )
        mount_problems = _verify_final_mounts(fragments, cfg_service, top_volumes,
                                              plan.live, plan.service,
                                              knob_owned=owned_by_knob)
        refusals.extend(mount_problems)
        if refusals:
            plan.reason = "; ".join(sorted(set(refusals)))
            plan.override_fragments = {}
        else:
            plan.override_fragments = fragments
    return plans, files


def _up_under_installer(compose_argv: list[str], files: Sequence[Path],
                        project: str, service: str, runtime: str, run: RunFn,
                        result: AdoptionResult, timeout: int = 900,
                        build: bool = False) -> tuple[bool, str]:
    """``compose up -d [--build] --no-deps <service>`` under the installer's
    project, with the generated override in the -f chain, through
    :func:`vco_lib.compose_recovery.compose_up_with_recovery` (v0.2.100
    F-W1-13: the one retry/heal home — a stale network label with nothing
    attached is removed and retried, a refused heal is LEDGERED in
    ``result.entries``, never swallowed). ``build``: rebuild the image
    (code_embed, whose image is built from the checkout — a stale one is one
    reason to migrate it)."""
    argv = list(compose_argv)
    for path in files:
        argv.extend(["-f", str(path)])
    argv.extend(["-p", project, "--profile", "gpu", "up", "-d"])
    if build:
        argv.append("--build")
    argv.extend(["--no-deps", service])

    def logged(a, **kw):
        return _run_logged(list(a), run, result, **kw)

    try:
        up = _compose_recovery.compose_up_with_recovery(
            argv, env=_compose_env.compose_process_env(), timeout=timeout, runtime=runtime,
            provider=_compose_provider.detect(runtime, argv=compose_argv, run=run),
            run=logged, compose_run=logged, log=lambda _msg: None)
    except OSError as exc:
        return False, f"compose could not run: {exc}"
    folder = Path(files[0]).parent if files else None
    result.entries.extend(_compose_recovery.deferral_entries(
        up, manual_cmd=_compose_env.manual_compose_command(argv, cwd=folder)))
    if up.timed_out:
        return False, "compose up timed out"
    if up.ok:
        return True, ""
    stderr = up.stderr or up.first_stderr or ""
    return False, (stderr.strip().splitlines() or ["compose up failed"])[-1]


def _rollback_under_owner(plan: ServicePlan, compose_argv: Sequence[str],
                          runtime: str, run: RunFn, result: AdoptionResult) -> str:
    """Constraints #9: re-create the failed service under the OWNING
    invocation (data plane untouched — binds and named volumes live outside
    containers)."""
    identity = plan.identity
    working_dir = (getattr(identity, "working_dir", "") or "").strip()
    argv = owning_up_argv(compose_argv, identity, plan.service)
    cwd = working_dir or None
    try:
        res = _run_logged(argv, run, result, capture_output=True, **_text_kwargs(),
                          cwd=cwd, timeout=600, env=_compose_env.compose_process_env())
    except (subprocess.TimeoutExpired, OSError) as exc:
        return f"rollback under the owning project failed to run: {exc}"
    if res.returncode != 0:
        tail = (res.stderr or "").strip().splitlines()
        return "rollback under the owning project FAILED: " + (
            tail[-1] if tail else f"exit {res.returncode}"
        )
    return ""


ExtraVerifyFn = Callable[[str, str], str]


def _post_verify(plan: ServicePlan, own_project: str, runtime: str, run: RunFn,
                 fetch: FetchFn, extra_verify: Optional[ExtraVerifyFn] = None) -> str:
    """Constraint #10: containers now labeled OUR project; mounts identical
    to the pre-adoption live mounts; the health endpoint answering; and
    ``extra_verify(service, host_port)`` (a caller's stricter check — the
    code_embed migration's "model loaded") returning no problem."""
    ref = plan.container
    try:
        identity = _containers.compose_identity_of(ref, runtime, run=run)
    except Exception:  # noqa: BLE001
        identity = None
    if identity is None or identity.project != own_project:
        return f"container '{ref}' is not labeled project '{own_project}' after up"
    live = live_service_state(ref, runtime, run)
    if live is None:
        return "could not re-read the adopted container's state"
    before = {m.destination: m.key() for m in (plan.live.mounts if plan.live else ())}
    after = {m.destination: m.key() for m in live.mounts}
    added = set(after) - set(before)
    for mount in live.mounts:
        if mount.destination in added and _is_key_file_mount(mount):
            after.pop(mount.destination, None)
            added.discard(mount.destination)
    if before != after:
        return f"mounts changed across the adoption: {before} → {after}"
    host_port = live_http_host_port(plan.service, plan.live)
    if host_port and not wait_healthy(plan.service, host_port, fetch,
                                      timeout_s=90.0, interval_s=2.0):
        # WP-4 review MINOR-1: the verification gate's job is to REFUSE a
        # bad adoption, and a 2 s window manufactured failures on
        # slow-starting services — a false refusal whose rollback then
        # collides on the pinned container name. The module default
        # (90 s, the same budget the up-path health waits use) is the
        # honest window; a genuinely unhealthy service still refuses,
        # just after actually being given a chance.
        return f"health endpoint did not answer on :{host_port}"
    return ""


CommitRowsFn = Callable[[Sequence[Any]], Any]


def adopted_row(service: str, plan: ServicePlan, own_project: str, *,
                prior: Optional[Any], source: str, now_ms: int) -> Any:
    """The ``service_endpoints`` row an adoption leaves: ``vco_managed``,
    the container it now owns, the installer's compose project, the live
    data mount, and the ports the container keeps. A prior row keeps its
    scheme/enabled/autostart/confirmation."""
    live = plan.live
    port_text = live_http_host_port(service, live)
    port = int(port_text) if port_text.isdigit() else (
        prior.port if prior is not None else _se.DEFAULT_PORTS[service])
    grpc: Optional[int] = None
    if service == "weaviate":
        grpc_text = (live.host_ports.get(WEAVIATE_GRPC_CONTAINER_PORT) if live else None) or ""
        grpc = int(grpc_text) if grpc_text.isdigit() else _se.render_grpc_port(prior)
    mount = None
    for m in (live.mounts if live is not None else ()):
        if m.destination == CONTAINER_MOUNT_TARGETS.get(service):
            mount = {"kind": m.kind, "source": m.source, "destination": m.destination}
    return _se.EndpointRow(
        service=service, mode="vco_managed", port=port, grpc_port=grpc,
        scheme=prior.scheme if prior is not None else _se.DEFAULT_SCHEME,
        host=prior.host if prior is not None and prior.host in ("localhost", "127.0.0.1")
        else _se.DEFAULT_HOST,
        container_name=plan.container, compose_project=own_project, data_mount=mount,
        enabled=prior.enabled if prior is not None else True,
        autostart=prior.autostart if prior is not None else True,
        confirmed_by_user=prior.confirmed_by_user if prior is not None else False,
        source=source, verified_at=now_ms,
    )


def _record_adopted_rows(root: Path, plans: Sequence[ServicePlan], adopted: Sequence[str],
                         own_project: str, *, commit_rows: Optional[CommitRowsFn],
                         db_path: Optional[Path], source: str, log: LogFn) -> None:
    """Write the adopted services' rows (the one writer,
    ``vco_lib.service_endpoints``), which runs the follow-up chain. A
    registry that is not there is a WARNING, never a failed adoption: the
    containers are already moved and verified, and the next install run
    re-derives the rows from them."""
    try:
        prior = _se.load_rows(db_path)
    except Exception:  # noqa: BLE001 — unreadable ⇒ no prior row
        prior = {}
    now_ms = int(time.time() * 1000)
    rows = [adopted_row(p.service, p, own_project, prior=prior.get(p.service),
                        source=source, now_ms=now_ms)
            for p in plans if p.service in adopted]
    if not rows:
        return
    try:
        if commit_rows is not None:
            commit_rows(rows)
        else:
            _se.commit_rows(rows, orchestrator_root=root, db_path=db_path, out=log)
        log(f"  [adopt] recorded {', '.join(r.service for r in rows)} as VCO-managed "
            "in launcher.db (service_endpoints).")
    except (_se.ServiceRegistryUnavailable, _se.InvalidEndpointRow, OSError) as exc:
        log(f"  [adopt] WARNING: the service_endpoints rows could not be written ({exc}); "
            "the next `python install.py --update` records them from the running containers.")


def _default_log() -> LogFn:
    """The output the adoption flow uses when the caller supplies none.

    v0.2.106: encoding-safe and unable to abort the run. The field report's
    cp1252 ``UnicodeEncodeError`` on the "stop → remove" arrow killed a
    ``hand-to-vco`` run before its stop step; a progress line must never be a
    precondition of the operation.
    """
    return _console_print  # type: ignore[return-value]


def adopt_services(
    root: Path,
    *,
    services: Sequence[str] = ADOPTION_ORDER,
    runtime: str = "podman",
    run: Optional[RunFn] = None,
    fetch: Optional[FetchFn] = None,
    resolution: Optional[Any] = None,
    log: Optional[LogFn] = None,
    dry_run: bool = False,
    adopt_outcome_cb=None,
    build_services: Sequence[str] = (),
    extra_verify: Optional[ExtraVerifyFn] = None,
    commit_rows: Optional[CommitRowsFn] = None,
    db_path: Optional[Path] = None,
    row_source: str = "user_cli",
    container_refs: Optional[Mapping[str, str]] = None,
    hold_weaviate_image: Optional[str] = None,
) -> AdoptionResult:
    """The whole guarded adoption.  See the module docstring for the flow
    and the constraint map.  ``run``/``fetch``/``resolution`` are injection
    seams (tests drive the entire flow without a container runtime);
    ``adopt_outcome_cb(plans, override_body)`` lets a caller observe the
    plan before execution (the CLI's --dry-run prints from it).

    ``services``: which services to adopt (default: all three, the explicit
    opt-in). Services not named are never planned, stopped or re-created,
    and their stanzas in an existing managed override are preserved.
    ``build_services``: rebuild these images at the up (code_embed).
    ``extra_verify(service, host_port)``: a stricter post-check whose
    problem triggers the same rollback. On success the adopted services'
    ``service_endpoints`` rows are written through ``commit_rows`` (default
    ``service_endpoints.commit_rows`` on ``db_path``) with ``row_source``.
    ``container_refs``: service → the exact container to adopt (see
    :func:`_plan_all`); without it the canonical/historical names are
    searched (the v0.2.96 bulk adoption).

    ``hold_weaviate_image`` (v0.2.107, ``hand-to-vco``): the image the
    Weaviate container runs. The take-over re-creates it on THAT image (a
    one-line compose override appended last,
    :func:`vco_lib.container_upgrade.write_image_override`), so the
    ownership changes and the version does not — the version is then changed
    by :func:`vco_lib.container_upgrade.protect_weaviate_move` alone."""
    run = run or subprocess.run  # type: ignore[assignment]
    fetch = fetch or _default_fetch
    log = log or _default_log()
    root = Path(root)
    result = AdoptionResult()

    plans, files = _plan_all(root, runtime, run, log, resolution=resolution,
                             services=services, container_refs=container_refs)
    if not files:
        result.refused = {p.service: p.reason or "unknown" for p in plans
                          if p.reason}
        result.lines.append("  [adopt] no usable compose chain — nothing done.")
        return result

    adoptable = [p for p in plans if p.adoptable]
    for plan in plans:
        if plan.reason:
            log(f"  [adopt:{plan.service}] stays foreign — {plan.reason}")
            result.refused[plan.service] = plan.reason
    if not adoptable:
        result.lines.append("  [adopt] nothing to adopt.")
        return result

    # Constraint #4: collateral warning (model_router / neo4j stay).
    _collateral_warning(plans, runtime, run, log)

    infra_dir = root / "infrastructure"
    override_body = render_adoption_override(
        plans, preserve=existing_managed_override(infra_dir),
        replacing=[p.service for p in plans],
    )
    if adopt_outcome_cb is not None:
        adopt_outcome_cb(plans, override_body)

    # The docstring's verification promise, RENDERED side: recompute the
    # effective config exactly as the up's -f chain will see it (base + the
    # GENERATED override text, which REPLACES the managed override files)
    # and re-run the hard data-plane gate against THAT — not just against
    # the plan fragments. A renderer bug (or an alias that cannot survive
    # rendering) refuses the service here, before anything is written or
    # stopped, instead of silently replacing a live mount at the up.
    env = infrastructure_env_for_substitution(infra_dir)
    cfg = None
    managed_names = set(_OVERRIDE_FILES)
    for path in files:
        if path.name in managed_names and path.parent == infra_dir:
            continue  # replaced by override_body below
        doc = load_compose_doc(path, env)
        if doc is None:
            continue
        cfg = doc if cfg is None else merge_compose(cfg, doc)
    # v0.2.97: PyYAML is a venv-time package (module header) — an
    # interpreter without it (install.py on the SYSTEM python, post-venv)
    # degrades to "override unreadable" (rendered=None), never a crash.
    # The try/except-ImportError sits AROUND the import only: the YAMLError
    # handler below must not reference a name the failed import left
    # unbound (pyright reportPossiblyUnbound).
    try:
        import yaml  # local: see the module header
    except ImportError:
        rendered = None
    else:
        try:
            rendered = yaml.safe_load(override_body)
        except yaml.YAMLError:
            rendered = None
    cfg = merge_compose(cfg or {}, rendered if isinstance(rendered, dict) else {})
    rendered_top = cfg.get("volumes") or {}
    for plan in list(adoptable):
        if plan.live is None:  # unreachable for adoptable plans; keeps the types honest
            continue
        problems = _mount_problems(
            (cfg.get("services") or {}).get(plan.service) or {},
            rendered_top, plan.live, plan.service,
        )
        if problems:
            plan.reason = "; ".join(sorted(set(problems)))
            adoptable.remove(plan)
            result.refused[plan.service] = plan.reason
            log(f"  [adopt:{plan.service}] stays foreign — {plan.reason}")
    if not adoptable:
        result.lines.append("  [adopt] nothing adoptable after the rendered-"
                            "config verification — nothing touched.")
        return result

    if dry_run:
        result.lines.append("  [adopt] dry run — override NOT written, no"
                            " container touched.")
        return result

    # v0.2.106: taking Weaviate over re-creates it from VCO's pinned image. When
    # that MOVES its data onto a release with the 1.37 orphan drop, a raft
    # snapshot is taken with the container's own image first — or the service
    # stays as it is (vco_lib.weaviate_raft_guard).
    for plan in [p for p in adoptable if p.service == "weaviate"]:
        from vco_lib import weaviate_raft_guard as _rg  # noqa: PLC0415

        target_image = hold_weaviate_image or _rg.pinned_target(root)
        raft = _rg.upgrade_check(service="weaviate", live_state="present", ref=plan.container,
                                 target_image=target_image, data_mount=None, runtime=runtime,
                                 run=run, log=log)
        result.lines.extend(raft.lines)
        if not raft.ok:
            adoptable.remove(plan)
            result.refused[plan.service] = raft.reason
            result.entries.append(_rg.refusal_entry(
                plan.service, plan.container, raft.reason, runtime=runtime,
                target_image=target_image,
                manual_cmd="python -m vco_lib.service_endpoints hand-to-vco --service weaviate"))
            log(f"  [adopt:{plan.service}] stays as it is — {raft.reason}")
    held_file: Optional[Path] = None
    if hold_weaviate_image and any(p.service == "weaviate" for p in adoptable):
        from vco_lib import container_upgrade as _cu  # noqa: PLC0415

        try:
            held_file = _cu.write_image_override(hold_weaviate_image)
        except OSError as exc:
            plan = next(p for p in adoptable if p.service == "weaviate")
            adoptable.remove(plan)
            result.refused["weaviate"] = (f"the compose file keeping {hold_weaviate_image} could "
                                          f"not be written ({exc})")
            log(f"  [adopt:weaviate] stays as it is — {result.refused['weaviate']}")
    if not adoptable:
        result.lines.append("  [adopt] nothing adoptable — nothing touched.")
        return result

    refusal = write_adoption_override(infra_dir, override_body)
    if refusal:
        for plan in adoptable:
            result.refused[plan.service] = refusal
        result.lines.append(f"  [adopt] REFUSED: {refusal}")
        return result
    log(f"  [adopt] wrote {infra_dir / 'compose.override.yaml'} (+ sibling)")
    # ``files`` was computed BEFORE the override existed — the up's -f chain
    # must now include the freshly written override (an explicit -f chain
    # disables compose's auto-load, so omitting it would run the up without
    # the reconciliation we just verified).
    written = [infra_dir / name for name in _OVERRIDE_FILES]
    for path in written:
        if path not in files:
            files.append(path)

    # Constraint #13: the substitution keys must be present before the up.
    try:
        embed_config = _derive_embed_config()
        ok, msg = _compose_env.write_infrastructure_env(infra_dir, embed_config)
        if not ok:
            log(f"  [adopt] WARNING: could not refresh infrastructure/.env: {msg}")
    except Exception as exc:  # noqa: BLE001 — never block adoption on env write
        log(f"  [adopt] WARNING: infrastructure/.env refresh failed: {exc}")

    own_project = _containers.own_compose_project(root)
    compose_argv = [runtime, "compose"]
    if resolution is not None and getattr(resolution, "compose", None):
        compose_argv = [str(p) for p in resolution.compose]

    # Constraint #14: per-service, sequential, weaviate first — downtime is
    # real and bounded to one service at a time.
    for plan in adoptable:
        service, ref = plan.service, plan.container
        log(f"  [adopt:{service}] stop → remove container → up under "
            f"'{own_project}' → verify")
        try:
            res = _run_logged([runtime, "stop", ref], run, result,
                              capture_output=True, **_text_kwargs(), timeout=120)
            if res.returncode != 0:
                raise RuntimeError(f"stop exited {res.returncode}")
            res = _run_logged([runtime, "rm", ref], run, result,
                              capture_output=True, **_text_kwargs(), timeout=120)
            if res.returncode != 0:
                raise RuntimeError(f"rm exited {res.returncode}")
        except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
            rollback_msg = _rollback_under_owner(plan, compose_argv, runtime, run, result)
            detail = f"{exc}" + (f"; {rollback_msg}" if rollback_msg else "")
            result.failed[service] = detail
            log(f"  [adopt:{service}] FAILED ({detail}) — rolled back under the "
                f"owning project; later services untouched.")
            break
        up_files = [*files, held_file] if service == "weaviate" and held_file else list(files)
        ok, err = _up_under_installer(compose_argv, up_files, own_project, service,
                                      runtime, run, result,
                                      build=service in build_services)
        if not ok:
            rollback_msg = _rollback_under_owner(plan, compose_argv, runtime, run, result)
            detail = err + (f"; {rollback_msg}" if rollback_msg else "")
            result.failed[service] = detail
            log(f"  [adopt:{service}] FAILED ({detail}) — rolled back under the "
                f"owning project; later services untouched.")
            break
        problem = _post_verify(plan, own_project, runtime, run, fetch, extra_verify)
        if problem:
            # The installer's container now holds the pinned name: remove
            # IT (the container only — its mount lives outside it) so the
            # owning invocation can re-create the original.
            for step in ([runtime, "stop", ref], [runtime, "rm", ref]):
                try:
                    _run_logged(step, run, result, capture_output=True, **_text_kwargs(), timeout=120)
                except (subprocess.TimeoutExpired, OSError):
                    pass
            rollback_msg = _rollback_under_owner(plan, compose_argv, runtime, run, result)
            detail = problem + (f"; {rollback_msg}" if rollback_msg else "")
            result.failed[service] = detail
            log(f"  [adopt:{service}] FAILED ({detail}) — rolled back under the "
                f"owning project; later services untouched.")
            break
        result.adopted.append(service)
        log(f"  [adopt:{service}] adopted.")

    if result.adopted:
        # v0.2.97: the adopted services are VCO-managed now — say so in the
        # one store every lifecycle surface reads (superseding the v0.2.96
        # services.toml row drop, constraint #12).
        _record_adopted_rows(root, plans, result.adopted, own_project,
                             commit_rows=commit_rows, db_path=db_path,
                             source=row_source, log=log)
        result.lines.append(
            "  [adopt] done. The next `python install.py --update` now reaches "
            "these services (and rebuilds code_embed under the installer's "
            "image name)."
        )
    return result


def _derive_embed_config(install_code_model: Optional[str] = None) -> dict:
    """Minimal embed config for ``compose_env.write_infrastructure_env``:
    GPU vendor from the host probe (the ONE home); the code model is the
    install tier table's answer (``app_state.default_code_embedding``, what
    install.py wrote) and the container backend FOLLOWS it (v0.2.102 W6-B2,
    re-review LOW-7: serving follows the model — CodeSage → the container's
    gpu backend, an Ollama model → ``ollama``, so the written
    ``CODE_EMBED_MODEL`` is one that backend serves).

    v0.2.103 R41 M4: with NO install default recorded (the normal
    ``first-install.bat`` path — ``launcher.db`` does not exist yet), the
    model falls back to the install RECORD, then the hardware ladder — the
    SAME resolver rule :mod:`vco_lib.code_embed_model` uses — never the
    pre-v0.2.102 hardware-blind vendor→CodeSage guess (which wrote
    ``CODE_EMBED_MODEL=codesage`` for any 8 GB NVIDIA host and any AMD host,
    where CodeSage has no ROCm build)."""
    from vco_lib.code_embed_serving import APP_STATE_KEY_DEFAULT_CODE_EMBED, container_pairing

    try:
        from vco_lib.host_probe import selected_gpu_specs

        vendor = selected_gpu_specs()[1]
    except Exception:  # noqa: BLE001 — probe failure ⇒ no substitution keys
        vendor = ""
    if install_code_model is None:
        try:
            from vco_lib.launcher_db_reader import read_app_state_value

            install_code_model = read_app_state_value(APP_STATE_KEY_DEFAULT_CODE_EMBED)
        except Exception:  # noqa: BLE001 — unreadable ⇒ the record/ladder
            install_code_model = None
    model = (install_code_model or "").strip()
    if not model:
        # R41 M4: no install default — the install record, then the
        # hardware ladder (ONE rule on every surface).
        try:
            from vco_lib.code_embed_model import _hardware_code_model, recorded_code_model

            model = (recorded_code_model() or _hardware_code_model() or "").strip()
        except Exception:  # noqa: BLE001 — unreadable ⇒ the bare backend pair
            model = ""
    pairing = container_pairing(model) if model else None
    config: dict = {"gpu_vendor": vendor}
    if vendor == "nvidia":
        from vco_lib import cuda_build  # noqa: PLC0415

        config["cuda_build"] = cuda_build.detect_known_build()
    if pairing is not None:
        return {**config, "code_backend": pairing[0], "code_model": model}
    return {**config, "code_backend": "gpu" if vendor else "ollama"}


# ===========================================================================
# CLI
# ===========================================================================

def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m vco_lib.service_adoption",
        description=(
            "Guarded, mount-reconciling adoption of foreign-owned compose "
            "services into the installer's compose project."
        ),
    )
    parser.add_argument("command", choices=["adopt-services"])
    parser.add_argument("--root", default=None,
                        help="install root (default: this checkout)")
    parser.add_argument("--runtime", default="podman",
                        help="container runtime (default: podman)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the plan + override, touch nothing")
    parser.add_argument("--service", action="append", choices=list(ADOPTION_ORDER),
                        default=None, type=_se.current_service_name,
                        help="adopt only this service (repeatable; default: all three)")
    return parser


def _main(argv: Optional[list[str]] = None) -> int:  # pragma: no cover — CLI
    args = _build_arg_parser().parse_args(argv)

    root = Path(args.root) if args.root else Path(__file__).resolve().parent.parent
    from vco_lib import containers as _c

    resolution: Optional[Any] = None
    try:
        resolution = _c.resolve()
    except Exception:  # noqa: BLE001 — probe never fails the command
        resolution = None
    result = adopt_services(root, services=tuple(args.service or ADOPTION_ORDER),
                            runtime=args.runtime, resolution=resolution,
                            dry_run=args.dry_run)
    for line in result.lines:
        print(line)
    if result.failed:
        return 1
    return 0


main = _main

if __name__ == "__main__":  # pragma: no cover — CLI entry
    sys.exit(_main())
