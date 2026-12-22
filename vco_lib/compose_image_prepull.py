# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Pull a service's pinned image BEFORE install force-recreates it (v0.2.105).

Why: ``compose up --force-recreate <svc>`` removes the running container
first and lets the engine pull the new image while creating the replacement.
When that pull fails — a registry rate limit (Docker Hub, which also serves
``cr.weaviate.io``, refuses anonymous pulls past a quota), no network — the old
container is already gone and nothing replaces it: the service stays DOWN
until a later run succeeds (verified under podman-compose 1.5: the container
was removed and the create failed). An image bump (Weaviate 1.28.4 → 1.37.18)
makes every existing install hit that path once.

So step 5 pulls the pinned image of each service it is about to recreate
first. A service whose image is present (or pulls) is recreated as planned; a
service whose image cannot be pulled is NOT recreated this run — it keeps
running on its current image — and the run records
``service_image_pull_failed`` so the next update retries. Only the services
VCO pulls from a registry are checked (a locally built image, code_embed, is
the build step's business).

A-021 (v0.2.107): before that pull, the image has to FIT. A pinned-image bump
of Ollama pulled ~10 GB while the old image was still in use and took a test
machine's system drive from 11.4 GB free to 0 (under Docker Desktop the image
store is a growing disk image on the host drive, so the engine does not fail
first — the user's disk does). :func:`pull_space_shortfall` compares the free
space where the engine stores images with an estimate of what the pull needs;
when it does not fit, the service is not recreated (it keeps running on its
current image) and the run records ``service_image_no_disk_space`` naming both
numbers and the place to free. When either number is unknown the pull runs as
before.

v0.2.108: the image VCO BUILDS (code_embed, whose ``--build`` step 5 adds when
the running image is not provably built from the checkout) gets the same
check: :func:`build_space_shortfall` estimates the build from the image the
service's existing container runs — the previous build of the same compose
image — with the same factor and floor. A rebuild reuses the Dockerfile's base
image from the engine's store, so only the layers above it count when that
base is stored locally (:func:`built_image_size`); otherwise the whole image
does. When it does not fit, ``--build`` is
dropped, the container keeps running on its current image, and the same
``service_image_no_disk_space`` row is recorded. No existing container (a
first build) or an unreadable size → the build runs as before. The two other
paths that rebuild that image ask the same :func:`build_space_shortfall`:
``service_lifecycle.migrate_managed_service`` (the launcher's service move and
install's code_embed migration) refuses the recreate before anything is
stopped, and ``python -m vco_lib.service_lifecycle up --build`` leaves the
service alone (exit 3) and records the same row. Each prints
:func:`no_space_line`.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Sequence
from vco_lib.console_text import subprocess_text_kwargs as _text_kwargs

#: The deferral a refused pull records (``vco_lib/deferral_conditions.toml``).
CID_PULL_FAILED = "service_image_pull_failed"
#: The deferral a pull refused for disk space records (A-021).
CID_NO_DISK_SPACE = "service_image_no_disk_space"
#: Services whose pinned image comes from a registry.
PULLED_SERVICES: tuple[str, ...] = ("weaviate", "local_models")
#: Services whose image VCO builds from source (compose ``build:``).
BUILT_SERVICES: tuple[str, ...] = ("code_embed",)

#: A-021 — what a pull needs, estimated WITHOUT a network call: the on-disk
#: (uncompressed) size of the image of the SAME repository already installed
#: (the one the running container uses — a new tag of a repository is about
#: the size of the old one) times this factor, plus the doctor's free-space
#: floor (``VCT_DISK_SPACE_MIN_FREE_GB``, 2 GiB by default). The factor covers
#: the compressed layer blobs that sit next to the extracted layers while the
#: pull runs (about half the extracted size for these images). It is an
#: estimate: layers the new tag shares with the old one need no space, so the
#: real need is usually lower — the check refuses only a pull that this
#: estimate says cannot fit.
PULL_SPACE_FACTOR = 1.5
_GIB = 1024 ** 3

#: v0.2.111 — the on-disk (uncompressed) size of each image VCO pins from a
#: repository a machine may not hold yet, keyed by ``repository:tag`` (the
#: digest ignored). The first update after the local model server moved from
#: ``ollama/ollama`` to llama.cpp finds no image of the new repository, so the
#: "same repository" estimate above has nothing to read and the pull would run
#: unchecked — the exact ~10 GB case A-021 was written for. The estimate is
#: then the LARGER of this size and any installed image of the repository (a
#: CPU image present does not size a CUDA pull). Measured on build b13119
#: (``podman image inspect --format {{.Size}}``) for the CPU and CUDA images —
#: the current pin b13043's CUDA image measures 4_432_846_426, within 0.02%;
#: the ROCm and Vulkan images were not pulled on the measuring machine, so
#: their sizes are ESTIMATES from the published compressed layer sizes (7.75 GB
#: / 0.33 GB) times the measured CPU-image expansion (about 2.9×), rounded up.
#: A tag missing here is "unknown" (the pull then runs as before). Pinned
#: against every compose pin by tests/test_v02111_local_models_runtime.py.
NOMINAL_IMAGE_BYTES: dict[str, int] = {
    "ghcr.io/ggml-org/llama.cpp:server": 899_879_553,
    "ghcr.io/ggml-org/llama.cpp:server-cuda": 4_433_728_090,
    "ghcr.io/ggml-org/llama.cpp:server-rocm": 22_500_000_000,
    "ghcr.io/ggml-org/llama.cpp:server-vulkan": 1_000_000_000,
}


def nominal_image_size(image: str) -> Optional[tuple[int, str]]:
    """``(bytes, basis)`` from :data:`NOMINAL_IMAGE_BYTES` for *image*
    (its ``repository:tag``, digest dropped), or ``None``."""
    ref = (image or "").strip().split("@", 1)[0]
    size = NOMINAL_IMAGE_BYTES.get(ref)
    return (size, f"{ref} (VCO's recorded size)") if size else None

RunFn = Callable[..., Any]


def _run(run: Optional[RunFn], argv: list[str], timeout: float) -> tuple[int, str]:
    try:
        proc = (run or subprocess.run)(argv, capture_output=True, **_text_kwargs(), timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, f"{type(exc).__name__}: {exc}"
    err = (getattr(proc, "stderr", "") or "").strip().splitlines()
    return int(getattr(proc, "returncode", 1)), (err[-1] if err else "")


#: Google's official Docker Hub mirror (pull-through cache of Docker Hub).
MIRROR_HOST = "mirror.gcr.io"
#: Registries served by Docker Hub — the ones whose rate limit the mirror avoids.
_DOCKER_HUB_HOSTS = ("docker.io", "registry-1.docker.io", "index.docker.io", "cr.weaviate.io")
_RATE_LIMITED = re.compile(r"toomanyrequests|\b429\b|pull rate limit", re.IGNORECASE)
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def is_rate_limited(stderr: str) -> bool:
    """A registry refusal by quota (Docker Hub: ``toomanyrequests``, HTTP 429,
    "pull rate limit") — the one failure the mirror fallback answers."""
    return bool(_RATE_LIMITED.search(stderr or ""))


def mirror_ref(image: str) -> Optional[str]:
    """The SAME repository path + tag/digest on :data:`MIRROR_HOST`, for a
    Docker-Hub-served image; ``None`` for any other registry (ghcr.io, quay.io,
    localhost, …). ``cr.weaviate.io/semitechnologies/weaviate:T`` →
    ``mirror.gcr.io/semitechnologies/weaviate:T``; ``docker.io/ns/img:T`` →
    ``mirror.gcr.io/ns/img:T``; ``img:T`` / ``docker.io/img:T`` →
    ``mirror.gcr.io/library/img:T``."""
    ref = (image or "").strip()
    if not ref:
        return None
    first, _, rest = ref.partition("/")
    has_host = bool(rest) and ("." in first or ":" in first or first == "localhost")
    if has_host and first not in _DOCKER_HUB_HOSTS:
        return None
    path = rest if has_host else ref
    if "/" not in path.split("@", 1)[0].split(":", 1)[0]:
        path = f"library/{path}"
    return f"{MIRROR_HOST}/{path}"


def _capture(run: Optional[RunFn], argv: list[str], timeout: float) -> tuple[int, str]:
    try:
        proc = (run or subprocess.run)(argv, capture_output=True, **_text_kwargs(), timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, f"{type(exc).__name__}: {exc}"
    return int(getattr(proc, "returncode", 1)), str(getattr(proc, "stdout", "") or "")


def _manifest_digests(run: Optional[RunFn], runtime: str, ref: str) -> set[str]:
    """Every manifest digest ``<runtime> manifest inspect <ref>`` names (a
    multi-arch list names one per platform); empty when the engine cannot
    read it (no such subcommand, the registry refuses, no network)."""
    rc, out = _capture(run, [runtime, "manifest", "inspect", ref], 120.0)
    return set(_DIGEST.findall(out)) if rc == 0 else set()


def _local_digests(run: Optional[RunFn], runtime: str, ref: str) -> set[str]:
    rc, out = _capture(run, [runtime, "image", "inspect", "--format",
                             "{{json .RepoDigests}}", ref], 60.0)
    return set(_DIGEST.findall(out)) if rc == 0 else set()


def _pull_from_mirror(runtime: str, image: str, refusal: str, *, run: Optional[RunFn],
                      timeout: float, note: Optional[Callable[[str], None]]) -> tuple[bool, str]:
    """The rate-limit fallback (owner ruling 2026-11-12): pull the same path +
    tag from :data:`MIRROR_HOST`, check it against the original registry's
    digests when the engine can read them (refused on a mismatch), then tag it
    under *image* so compose finds it."""
    mirror = mirror_ref(image)
    if mirror is None:
        return False, refusal
    rc, err = _run(run, [runtime, "pull", mirror], timeout)
    if rc != 0:
        return False, f"{refusal}; mirror {mirror} also failed: {err or f'exit {rc}'}"
    origin = _manifest_digests(run, runtime, image)
    if origin:
        pulled = _manifest_digests(run, runtime, mirror) | _local_digests(run, runtime, mirror)
        if not origin & pulled:
            _run(run, [runtime, "rmi", mirror], 60.0)
            return False, (f"{refusal}; mirror {mirror} refused: its digest does not match "
                           f"{image}'s")
    rc, err = _run(run, [runtime, "tag", mirror, image], 60.0)
    if rc != 0:
        return False, f"{refusal}; mirror {mirror} pulled but `{runtime} tag` failed: {err}"
    if note is not None:
        check = ("digest matches the original registry's" if origin else
                 "the original registry's digest was not readable, so it is unverified")
        note(f"{image} pulled from Google's Docker Hub mirror {mirror} after the registry "
             f"refused ({refusal}); {check}")
    return True, ""


# ---------------------------------------------------------------------------
# A-021: does the pull fit?
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SpaceShortfall:
    """A pull or build refused because it does not fit (both numbers in bytes)."""

    service: str
    image: str
    need_bytes: int
    free_bytes: int
    where: str
    basis: str  # what the estimate was made from


def decide_pull_fits(need_bytes: Optional[int], free_bytes: Optional[int]) -> bool:
    """The gate: refuse ONLY when both numbers are known and free < need.
    Unknown → pull as before (a probe that cannot see must not block)."""
    if need_bytes is None or free_bytes is None:
        return True
    return free_bytes >= need_bytes


def _repo_key(ref: str) -> str:
    """Repository of an image reference, normalised across engines: no tag or
    digest, no ``docker.io`` / ``registry-1.docker.io`` / ``index.docker.io``
    host, no ``library/`` (docker lists ``ollama/ollama``, podman
    ``docker.io/ollama/ollama``)."""
    ref = (ref or "").strip().split("@", 1)[0]
    head, _, last = ref.rpartition("/")
    last = last.split(":", 1)[0]
    ref = f"{head}/{last}" if head else last
    first, _, rest = ref.partition("/")
    if rest and first in ("docker.io", "registry-1.docker.io", "index.docker.io"):
        ref = rest
    if ref.startswith("library/"):
        ref = ref[len("library/"):]
    return ref


def installed_repo_size(runtime: str, image: str, *, run: Optional[RunFn] = None) -> Optional[tuple[int, str]]:
    """``(bytes, ref)`` of the largest local image of *image*'s repository
    (any tag), or ``None`` when there is none / the engine cannot list them.
    Local only: ``image ls`` + ``image inspect --format {{.Size}}``."""
    rc, out = _capture(run, [runtime, "image", "ls", "--format",
                             "{{.Repository}}:{{.Tag}} {{.ID}}"], 60.0)
    if rc != 0:
        return None
    want = _repo_key(image)
    best: Optional[tuple[int, str]] = None
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 2 or _repo_key(parts[0]) != want:
            continue
        rc, size = _capture(run, [runtime, "image", "inspect", "--format",
                                  "{{.Size}}", parts[1]], 60.0)
        size = size.strip()
        if rc == 0 and size.isdigit() and (best is None or int(size) > best[0]):
            best = (int(size), parts[0])
    return best


def _desktop_vm_dirs(is_podman: bool) -> list[Path]:
    """Host folders holding the engine VM's growing disk image (Docker Desktop,
    podman machine) — where an image pull lands on the HOST under Windows and
    macOS. Never the VM's virtual size: the host drive is what fills."""
    home = Path.home()
    if is_podman:
        return [home / ".local" / "share" / "containers" / "podman" / "machine"]
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        return [Path(local) / "Docker" / "wsl"] if local else []
    if sys.platform == "darwin":
        return [home / "Library" / "Containers" / "com.docker.docker" / "Data"]
    return []


def engine_storage_path(runtime: str, *, run: Optional[RunFn] = None) -> Optional[Path]:
    """The HOST path whose filesystem receives a pulled image, or ``None``.

    The engine's own image store first (podman ``Store.GraphRoot``, docker
    ``DockerRootDir`` from ``<runtime> info``) when it exists on this host —
    native Linux. Under a VM engine that path is inside the VM, so the host
    folder of the VM's disk image is used instead (:func:`_desktop_vm_dirs`).
    Never the repository's disk: the two are often different drives."""
    is_podman = "podman" in Path(runtime).name.lower()
    fmt = "{{.Store.GraphRoot}}" if is_podman else "{{.DockerRootDir}}"
    rc, out = _capture(run, [runtime, "info", "--format", fmt], 60.0)
    root = out.strip() if rc == 0 else ""
    if root and os.path.isabs(root) and Path(root).is_dir():
        return Path(root)
    for candidate in _desktop_vm_dirs(is_podman):
        if candidate.is_dir():
            return candidate
    return None


def _free_bytes(path: Path) -> Optional[int]:
    try:
        return int(shutil.disk_usage(path).free)
    except OSError:
        return None


def _floor_bytes() -> int:
    try:
        from vco_lib.doctor import disk_min_free_bytes  # noqa: PLC0415 — the one floor

        return disk_min_free_bytes()[0]
    except Exception:  # noqa: BLE001
        return 2 * _GIB


def _shortfall(service: str, image: str, previous: Optional[tuple[int, str]], runtime: str,
               *, run: Optional[RunFn],
               free: Optional[Callable[[Path], Optional[int]]],
               ) -> Optional[SpaceShortfall]:
    """The one estimate: *previous* ``(bytes, ref)`` x :data:`PULL_SPACE_FACTOR`
    + the free-space floor, against the free space where the engine stores
    images. ``None`` when it fits or any number is unknown."""
    if previous is None:
        return None
    where = engine_storage_path(runtime, run=run)
    if where is None:
        return None
    free_b = (free or _free_bytes)(where)
    need = int(previous[0] * PULL_SPACE_FACTOR) + _floor_bytes()
    if free_b is None or decide_pull_fits(need, free_b):
        return None
    return SpaceShortfall(service=service, image=image, need_bytes=need,
                          free_bytes=int(free_b), where=str(where),
                          basis=f"{previous[1]}, {previous[0] / _GIB:.1f} GB installed")


def pull_space_shortfall(service: str, runtime: str, image: str, *,
                         run: Optional[RunFn] = None,
                         free: Optional[Callable[[Path], Optional[int]]] = None,
                         ) -> Optional[SpaceShortfall]:
    """A :class:`SpaceShortfall` when pulling *image* would not fit, else
    ``None`` — including whenever the size or the free space cannot be read
    (then the pull runs as before). Never raises."""
    try:
        sizes = [x for x in (installed_repo_size(runtime, image, run=run),
                             nominal_image_size(image)) if x is not None]
        previous = max(sizes, key=lambda x: x[0]) if sizes else None
        return _shortfall(service, image, previous, runtime, run=run, free=free)
    except Exception:  # noqa: BLE001 — a probe fault never blocks the pull
        return None


#: The build context of the code_embed image VCO ships (compose ``build:``):
#: its ``Dockerfile*`` name the base images a rebuild starts FROM.
_CODE_EMBED_CONTEXT = Path(__file__).resolve().parents[1] / "claude_mcp_servers" / \
    "code_embedding_service"
_FROM = re.compile(r"^\s*FROM\s+(?:--\S+\s+)*(\S+)", re.IGNORECASE | re.MULTILINE)


def _image_size_layers(run: Optional[RunFn], runtime: str,
                       ref: str) -> tuple[Optional[int], Optional[list[str]]]:
    """``(bytes, layer diff ids)`` of the LOCAL image *ref*; either is ``None``
    when unreadable. ``image inspect`` answers the same on docker and podman."""
    rc, out = _capture(run, [runtime, "image", "inspect", "--format",
                             "{{.Size}} {{json .RootFS.Layers}}", ref], 60.0)
    if rc != 0:
        return None, None
    size_s, _, layers_s = out.strip().partition(" ")
    size = int(size_s) if size_s.isdigit() else None
    try:
        layers = json.loads(layers_s) if layers_s else None
    except ValueError:
        layers = None
    if not isinstance(layers, list) or not all(isinstance(x, str) for x in layers):
        layers = None
    return size, layers


def dockerfile_bases(context: Path, pattern: str = "Dockerfile*") -> list[str]:
    """The base images the Dockerfiles matching *pattern* in *context* build
    FROM (no ``${ARG}`` refs, no ``scratch``, no earlier stage names), in file
    order."""
    refs: list[str] = []
    for f in sorted(Path(context).glob(pattern)):
        try:
            text = f.read_text(encoding="utf-8")
        except OSError:
            continue
        stages = {m.lower() for m in re.findall(r"(?im)^\s*FROM\s+.*\s+AS\s+(\S+)\s*$", text)}
        for ref in _FROM.findall(text):
            if "$" in ref or ref.lower() == "scratch" or ref.lower() in stages:
                continue
            if ref not in refs:
                refs.append(ref)
    return refs


def _next_dockerfile(context: Path) -> str:
    """The Dockerfile name the next code_embed build uses (the one
    ``infrastructure/.env`` selects for the GPU), or every one when it names
    none in *context*. A build that moves to the other CUDA base pulls that
    base, so the base of the image it replaces must not count as reused."""
    from vco_lib.compose_env import selected_cuda_build  # noqa: PLC0415
    from vco_lib.cuda_build import CODE_EMBED_DOCKERFILES  # noqa: PLC0415

    build = selected_cuda_build(Path(__file__).resolve().parents[1] / "infrastructure")
    name = CODE_EMBED_DOCKERFILES.get(build or "", "")
    return name if name and (Path(context) / name).is_file() else "Dockerfile*"


def _cached_base(run: Optional[RunFn], runtime: str, layers: Sequence[str],
                 context: Path) -> Optional[tuple[int, str]]:
    """``(bytes, ref)`` of the base image a rebuild reuses from the engine's
    store: a Dockerfile base that is stored locally AND whose layers are the
    bottom of *layers* (the built image's). ``None`` when there is none —
    the base was pruned, or the Dockerfile now builds from another one."""
    best: Optional[tuple[int, str, int]] = None
    for ref in dockerfile_bases(context, _next_dockerfile(context)):
        size, base_layers = _image_size_layers(run, runtime, ref)
        if size is None or not base_layers or len(base_layers) >= len(layers):
            continue
        if list(layers[:len(base_layers)]) != list(base_layers):
            continue
        if best is None or len(base_layers) > best[2]:
            best = (size, ref, len(base_layers))
    return (best[0], best[1]) if best else None


def built_image_size(service: str, runtime: str, *, run: Optional[RunFn] = None,
                     context: Optional[Path] = None) -> Optional[tuple[int, str]]:
    """``(bytes, what)`` a rebuild of *service*'s image can add, from the image
    its existing container runs — the previous build of that compose image —
    or ``None`` when no container exists or its image size cannot be read.

    A rebuild reuses the base image (the Dockerfile's ``FROM``) from the
    engine's store and re-creates only the layers the Dockerfile adds above
    it (for code_embed the ``pip install`` layer, a few hundred MB, and the
    ``COPY`` layers, kB), so when that base is stored locally and is the
    bottom of the built image, the need is the built image's size minus the
    base's. When it is not (pruned, or the Dockerfile moved to another base)
    the build pulls the base too, and the whole image size is the honest
    need. Local only: ``inspect`` + ``image inspect``."""
    from vco_lib.containers import all_known_names  # noqa: PLC0415

    for name in all_known_names(service):
        rc, image_id = _capture(run, [runtime, "inspect", "--type", "container", "--format",
                                      "{{.Image}}", name], 60.0)
        image_id = image_id.strip()
        if rc != 0 or not image_id:
            continue
        size, layers = _image_size_layers(run, runtime, image_id)
        if size is None:
            return None
        if layers and service in BUILT_SERVICES:
            base = _cached_base(run, runtime, layers, context or _CODE_EMBED_CONTEXT)
            if base is not None:
                return (max(0, size - base[0]),
                        f"the layers the image of container {name} adds to its base "
                        f"{base[1]}, which the build reuses")
        return size, f"the image of container {name}"
    return None


def build_space_shortfall(service: str, runtime: str, *,
                          run: Optional[RunFn] = None,
                          free: Optional[Callable[[Path], Optional[int]]] = None,
                          ) -> Optional[SpaceShortfall]:
    """A :class:`SpaceShortfall` when rebuilding *service*'s image would not
    fit, else ``None`` — including a first build (no previous image) and any
    unreadable number (then the build runs as before). Never raises."""
    try:
        return _shortfall(service, f"{service} (built from source)",
                          built_image_size(service, runtime, run=run),
                          runtime, run=run, free=free)
    except Exception:  # noqa: BLE001 — a probe fault never blocks the build
        return None


def split_no_space(services: Sequence[str], *, runtime: str, root: Path,
                   run: Optional[RunFn] = None,
                   pinned: Optional[Callable[[str, Path], Optional[str]]] = None,
                   free: Optional[Callable[[Path], Optional[int]]] = None,
                   ) -> tuple[list[str], list[SpaceShortfall]]:
    """``(services to go on with, shortfalls)``: a service whose pinned image
    is NOT present locally and whose pull does not fit is taken out. A present
    image needs no pull and is never checked."""
    if pinned is None:
        from vco_lib.service_adoption import pinned_image as pinned  # noqa: PLC0415
    go_on: list[str] = []
    short: list[SpaceShortfall] = []
    for svc in services:
        image = pinned(svc, root) if svc in PULLED_SERVICES else None
        if image and _run(run, [runtime, "image", "inspect", image], 60.0)[0] != 0:
            sf = pull_space_shortfall(svc, runtime, image, run=run, free=free)
            if sf is not None:
                short.append(sf)
                continue
        go_on.append(svc)
    return go_on, short


def _gb(n: int) -> str:
    return f"{n / _GIB:.1f} GB"


def no_space_entry(short: Sequence[SpaceShortfall], *, runtime: str, rerun: str):
    from vco_lib.deferral_report import DeferralEntry  # noqa: PLC0415

    lines = "\n".join(
        f"  - {s.service}: `{s.image}` needs about {_gb(s.need_bytes)} free on {s.where}; "
        f"{_gb(s.free_bytes)} free (estimate from {s.basis})" for s in short)
    gap = max(s.need_bytes - s.free_bytes for s in short)
    return DeferralEntry(
        condition_id=CID_NO_DISK_SPACE,
        title="A service's new image does not fit on the disk; it was not updated",
        detected=f"VCO did not download or build the new image of:\n{lines}",
        why_deferred=(
            "Getting it would have filled the drive the container engine stores images "
            "on. The service keeps running on its current image and its data is untouched. "
            f"Free at least {_gb(gap)} on that drive (`{runtime} system df` shows what the "
            f"engine holds; `{runtime} image prune` removes images no container uses), then "
            "run the command below; every update checks again."),
        command_to_apply=rerun,
        severity="warning",
        kg_node_refs=[],
    )


def ensure_image(runtime: str, image: str, *, run: Optional[RunFn] = None,
                 timeout: float = 900.0,
                 note: Optional[Callable[[str], None]] = None) -> tuple[bool, str]:
    """``(True, "")`` when *image* is present locally or pulls; else
    ``(False, <last stderr line>)``. ``image inspect`` answers the same way
    on docker and podman. A pull refused by a rate limit is retried from
    :data:`MIRROR_HOST` (:func:`_pull_from_mirror`); *note* receives the line
    naming the mirror used. Any other failure is returned as it was."""
    rc, _ = _run(run, [runtime, "image", "inspect", image], 60.0)
    if rc == 0:
        return True, ""
    rc, err = _run(run, [runtime, "pull", image], timeout)
    if rc == 0:
        return True, ""
    err = err or f"`{runtime} pull` exited {rc}"
    if is_rate_limited(err):
        return _pull_from_mirror(runtime, image, err, run=run, timeout=timeout, note=note)
    return False, err


def split_recreates(services: Sequence[str], *, runtime: str, root: Path,
                    run: Optional[RunFn] = None, timeout: float = 900.0,
                    pinned: Optional[Callable[[str, Path], Optional[str]]] = None,
                    note: Optional[Callable[[str], None]] = None,
                    ) -> tuple[list[str], list[tuple[str, str, str]]]:
    """``(services to recreate, [(service, image, error), ...] to keep)``.
    A service with no pinned image, or one VCO does not pull, is recreated as
    planned (nothing to check). *note* gets each mirror-fallback line."""
    if pinned is None:
        from vco_lib.service_adoption import pinned_image as pinned  # noqa: PLC0415
    keep_recreating: list[str] = []
    refused: list[tuple[str, str, str]] = []
    for svc in services:
        image = pinned(svc, root) if svc in PULLED_SERVICES else None
        if not image:
            keep_recreating.append(svc)
            continue
        ok, err = ensure_image(runtime, image, run=run, timeout=timeout, note=note)
        if ok:
            keep_recreating.append(svc)
        else:
            refused.append((svc, image, err))
    return keep_recreating, refused


def deferral_entry(refused: Sequence[tuple[str, str, str]], *, runtime: str, rerun: str):
    from vco_lib.deferral_report import DeferralEntry  # noqa: PLC0415

    lines = "\n".join(f"  - {svc}: `{image}` — {err}" for svc, image, err in refused)
    pulls = " && ".join(f"{runtime} pull {image}" for _, image, _ in refused)
    return DeferralEntry(
        condition_id=CID_PULL_FAILED,
        title="A service's new image could not be downloaded; it was not updated",
        detected=f"The update could not pull the pinned image of:\n{lines}",
        why_deferred=("Recreating the container would have removed the running one with "
                      "no image to replace it, so it was left running on its current "
                      "image. Its data is untouched. The next update retries the pull."),
        command_to_apply=f"{pulls} && {rerun}",
        severity="warning",
        kg_node_refs=[],
    )


def no_space_line(s: SpaceShortfall, doing: str, *, runtime: str, then: str) -> str:
    """The one-line refusal every path prints for *s*: need, free, where, what
    to free, and *then* (the caller's retry). *doing*: ``downloading`` /
    ``building``."""
    return (f"{s.service}: {s.image} needs about {_gb(s.need_bytes)} free on {s.where}, "
            f"{_gb(s.free_bytes)} is free. Not {doing} it; keeping the running container. "
            f"Free at least {_gb(s.need_bytes - s.free_bytes)} there (`{runtime} system df` "
            f"shows what the engine holds; `{runtime} image prune` removes images no "
            f"container uses), then {then}.")


def _report_no_space(short: Sequence[SpaceShortfall], doing: str, event: str, *,
                     runtime: str, rerun: str, deferral_report: Any,
                     log_event: Optional[Callable[..., None]]) -> None:
    """Print, install-log and ledger refused pulls/builds (one home)."""
    for s in short:
        print(f"  [!] {no_space_line(s, doing, runtime=runtime, then='re-run the update')}")
    if log_event is not None:
        log_event("5/10", "warn", event,
                  data={"refused": [[s.service, s.image, s.need_bytes, s.free_bytes,
                                     s.where] for s in short]})
    if deferral_report is not None:
        deferral_report.add_entry(no_space_entry(short, runtime=runtime, rerun=rerun))


def drop_unfittable_builds(build_services: list, services_to_recreate: list,
                           recreate_for_rebuild: list, *, runtime: str,
                           deferral_report: Any, rerun: str, run: Optional[RunFn] = None,
                           log_event: Optional[Callable[..., None]] = None,
                           free: Optional[Callable[[Path], Optional[int]]] = None) -> None:
    """Step 5's build check (v0.2.108, A-021 for builds): for each service in
    *build_services* whose rebuild does not fit (:func:`build_space_shortfall`),
    remove it (in place) from *build_services*, and from *recreate_for_rebuild*
    and *services_to_recreate* where it was there only for the rebuild — so
    compose gets no ``--build`` and the container keeps running on its current
    image — then print why and record :data:`CID_NO_DISK_SPACE`. An unknown
    estimate keeps the build. Never raises."""
    if not build_services or not runtime:
        return
    try:
        short = [sf for sf in (build_space_shortfall(svc, runtime, run=run, free=free)
                               for svc in build_services if svc in BUILT_SERVICES)
                 if sf is not None]
    except Exception as exc:  # noqa: BLE001 — a probe fault keeps the old plan
        print(f"  [!] image build disk-space check failed ({exc}); continuing as planned")
        return
    if not short:
        return
    refused = {sf.service for sf in short}
    build_services[:] = [s for s in build_services if s not in refused]
    for svc in [s for s in recreate_for_rebuild if s in refused]:
        recreate_for_rebuild.remove(svc)
        # in recreate_for_rebuild = recreated ONLY for the rebuild (plan_rebuild);
        # a config reason moves it out first (code_embed_image.fold_config_recreate)
        if svc in services_to_recreate:
            services_to_recreate.remove(svc)
    _report_no_space(short, "building", "image build refused: not enough disk space",
                     runtime=runtime, rerun=rerun, deferral_report=deferral_report,
                     log_event=log_event)


def pinned_for_overlay(gpu_overlay: Optional[str]) -> Callable[[str, Path], Optional[str]]:
    """The ``pinned`` reader for a compose chain that carries *gpu_overlay*
    (v0.2.111: the GPU overlays swap the local model server's image)."""
    from vco_lib.service_adoption import pinned_image  # noqa: PLC0415

    def pinned(service: str, root: Path) -> Optional[str]:
        return pinned_image(service, root, gpu_overlay=gpu_overlay)

    return pinned


def drop_unpullable_recreates(services_to_recreate: list, *, runtime: str, root: Path,
                              deferral_report: Any, rerun: str,
                              run: Optional[RunFn] = None, timeout: float = 900.0,
                              log_event: Optional[Callable[..., None]] = None,
                              gpu_overlay: Optional[str] = None) -> None:
    """Step 5's call: check that each new image fits (A-021), pull first, then
    remove (in place) every service whose image does not fit or could not be
    pulled from *services_to_recreate*, print why, and record
    :data:`CID_NO_DISK_SPACE` / :data:`CID_PULL_FAILED`. *gpu_overlay* is the
    overlay file the compose run carries (its image is the one checked).
    Never raises."""
    if not services_to_recreate or not runtime:
        return
    pinned = pinned_for_overlay(gpu_overlay)
    try:
        fits, short = split_no_space(list(services_to_recreate), runtime=runtime,
                                     root=root, run=run, pinned=pinned)
    except Exception as exc:  # noqa: BLE001 — a probe fault keeps the old plan
        print(f"  [!] image disk-space check failed ({exc}); continuing as planned")
        fits, short = list(services_to_recreate), []
    if short:
        services_to_recreate[:] = fits
        _report_no_space(short, "downloading", "image pull refused: not enough disk space",
                         runtime=runtime, rerun=rerun, deferral_report=deferral_report,
                         log_event=log_event)
    if not services_to_recreate:
        return
    try:
        keep, refused = split_recreates(list(services_to_recreate), runtime=runtime,
                                        root=root, run=run, timeout=timeout,
                                        pinned=pinned, note=_mirror_reporter(log_event))
    except Exception as exc:  # noqa: BLE001 — a probe fault keeps the old plan
        print(f"  [!] image pre-pull check failed ({exc}); recreating as planned")
        return
    if not refused:
        return
    services_to_recreate[:] = keep
    for svc, image, err in refused:
        print(f"  [!] {svc}: could not download {image} ({err}). Keeping the running "
              f"container; the next update retries.")
    if log_event is not None:
        log_event("5/10", "warn", "image pull refused; recreate skipped",
                  data={"refused": [list(r) for r in refused]})
    if deferral_report is not None:
        deferral_report.add_entry(deferral_entry(refused, runtime=runtime, rerun=rerun))


def _mirror_reporter(log_event: Optional[Callable[..., None]]) -> Callable[[str], None]:
    """Print + install-log the line naming the mirror an image came from."""
    def note(line: str) -> None:
        print(f"  [i] {line}")
        if log_event is not None:
            log_event("5/10", "info", "image pulled from the Docker Hub mirror",
                      data={"detail": line, "mirror": MIRROR_HOST})
    return note


def prepull_starts(services_to_start: Sequence[str], *, runtime: str, root: Path,
                   run: Optional[RunFn] = None, timeout: float = 900.0,
                   log_event: Optional[Callable[..., None]] = None,
                   pinned: Optional[Callable[[str, Path], Optional[str]]] = None,
                   gpu_overlay: Optional[str] = None) -> None:
    """Step 5, services it STARTS (a fresh install's Weaviate / local model
    server): pull their pinned image first through :func:`ensure_image`, so a
    registry rate limit is answered by the mirror before ``compose up`` would
    hit it. *gpu_overlay* as for :func:`drop_unpullable_recreates`. A failure
    changes nothing — ``compose up`` then pulls and reports exactly as before.
    Never raises."""
    if not services_to_start or not runtime:
        return
    try:
        if pinned is None:
            pinned = pinned_for_overlay(gpu_overlay)
        note = _mirror_reporter(log_event)
        for svc in services_to_start:
            image = pinned(svc, root) if svc in PULLED_SERVICES else None
            if image:
                ensure_image(runtime, image, run=run, timeout=timeout, note=note)
    except Exception as exc:  # noqa: BLE001 — best effort; compose up still runs
        print(f"  [!] image pre-pull before start skipped ({exc})")
