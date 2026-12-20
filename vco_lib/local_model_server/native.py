# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Provision the NATIVE local model server runtime on Windows and macOS
(v0.2.111 PN-3; plan PLAN-V02111-NATIVE-GPU §3, §4, §6).

Linux runs the local model server in its container (the image IS the runtime);
Windows and macOS run the same llama.cpp build (``native_assets.toml``,
b13043) as a native ``llama-server`` that the hub supervises. This module puts
that binary on disk — and nothing else: no driver, no toolkit, no package.

One pass, :func:`provision`:

1. **choose** the backend ladder from the detected hardware (plan §3/§4):
   Windows NVIDIA ``cuda`` → ``cpu`` (driver ≥ 528.33, else straight to CPU
   after the driver prompt: VCO opens the vendor page, never runs an
   installer — D4); Windows AMD ``hip`` → ``vulkan`` → ``cpu``; Windows
   without a usable GPU ``cpu``; Apple Silicon ``metal``; Intel Mac ``cpu``
   (the x64 build, upgraded to ``metal`` when it lists a Metal device).
2. **consent** (:mod:`vco_lib.install_prompts`): a GPU runtime on Windows and
   every macOS download need an interactive yes; ``--yes``, ``--quiet`` or no
   TTY is not consent. The Windows CPU build is VCO's own runtime — the
   native twin of the CPU image the container path pulls without a question —
   and is downloaded without one (plan §6 "Windows, no GPU").
3. **download** each pinned asset, streamed, refused past its pinned size;
4. **verify** its SHA-256 against the pin
   (:func:`vco_lib.launcher_acquire.verify_sha256`) — before anything is
   extracted or run;
5. **extract** with :func:`vco_lib.safe_extract.safe_extract` into
   ``<runtime root>/.staging/<sha256>/``;
6. macOS only (D6): clear ``com.apple.quarantine`` on the files just
   extracted from the verified archive, then warn if ``codesign -dv`` fails;
7. **check** ``llama-server --list-devices`` FROM STAGING through the ONE L1
   decision (:func:`vco_lib.gpu_verify.l1_verdict` — the parser and prefix
   table the session and doctor checks use): a GPU backend is promoted only
   when the run exits 0 and lists a HARDWARE device of its kind (``(none)``,
   other-kind devices, a software renderer such as llvmpipe, or a failed run
   are never placed: the ladder goes down a rung);
8. **promote** by rename to ``<runtime root>/<backend>/`` and record
   ``backend, release, asset, sha256, gpu, exe`` in the local-models profile
   record (:func:`vco_lib.embedding_pull_plan.record_runtime`) and the launch
   descriptor (:mod:`vco_lib.local_model_server.launch`).

A run whose placed backend already matches the pins downloads nothing. Every
way of ending on the CPU while a GPU is present writes a deferral:
``local_models_runtime_missing`` (declined, non-interactive, download or
checksum failure) and/or ``local_models_gpu_unavailable`` (driver too old, no
device of the expected kind from staging). Network and subprocesses are
injectable (``fetch``, ``run``) so the tests never touch either.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Callable, Mapping, Optional, Sequence

from vco_lib import gpu_verify as gv
from vco_lib.atomic import atomic_replace_staged
# The runtime root (``<vct root>/local-models-runtime``, beside the model dir
# ``local-models``) has ONE home, the launch module the hub's supervisor asks
# (``python -m vco_lib.local_model_server.launch paths --json``).
from vco_lib.local_model_server.launch import runtime_root
from vco_lib.console_text import subprocess_text_kwargs as _text_kwargs

__all__ = [
    "AMD_DRIVER_URL", "CID_GPU_UNAVAILABLE", "CID_RUNTIME_MISSING", "Asset", "Host", "NVIDIA_DRIVER_URL",
    "NVIDIA_MIN_DRIVER", "PIN_TABLE", "Pins", "ProvisionResult",
    "install_step", "ladder", "load_pins", "placed_native_exe", "provision",
    "write_launch_descriptor_for_row",
]

PIN_TABLE = Path(__file__).resolve().parent / "native_assets.toml"
STAGING_DIRNAME = ".staging"
DOWNLOADS_DIRNAME = "downloads"
MARKER_NAME = ".vco-runtime.json"

CID_RUNTIME_MISSING = "local_models_runtime_missing"
CID_GPU_UNAVAILABLE = "local_models_gpu_unavailable"

#: CUDA 12.4 minor-version compatibility minimum (Windows; plan §3, D5).
NVIDIA_MIN_DRIVER = (528, 33)
NVIDIA_DRIVER_URL = "https://www.nvidia.com/drivers"
AMD_DRIVER_URL = "https://www.amd.com/en/support"
AMD_HIP_TERMS_URL = "https://www.amd.com/en/developer/resources/rocm-hub/eula/licenses.html"

BACKENDS = ("cuda", "hip", "vulkan", "metal", "cpu")
GPU_BACKENDS = ("cuda", "hip", "vulkan", "metal")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_CHUNK = 1024 * 1024
_UPDATE_CMD = "python install.py --update"

Fetch = Callable[[str], BinaryIO]
Run = Callable[..., "tuple[int, str]"]


# --------------------------------------------------------------------------
# the pin table
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Asset:
    name: str
    size: int
    sha256: str
    url: str
    os: str        # "windows" | "macos"
    arch: str      # "x64" | "arm64"
    backend: str   # one of BACKENDS
    role: str      # "server" (holds llama-server) | "runtime" (libraries beside it)


@dataclass(frozen=True)
class Pins:
    release: str
    url_prefix: str
    assets: tuple[Asset, ...]

    def for_backend(self, os_name: str, arch: str, backend: str) -> tuple[Asset, ...]:
        """The assets of one backend, the server archive first."""
        found = [a for a in self.assets if (a.os, a.arch, a.backend) == (os_name, arch, backend)]
        return tuple(sorted(found, key=lambda a: a.role != "server"))


class PinTableError(ValueError):
    """``native_assets.toml`` is malformed — a broken install, never a fallback."""


def load_pins(path: Path = PIN_TABLE) -> Pins:
    """Parse and validate the pin table (every rule a download relies on)."""
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)
    release = str(raw.get("release") or "")
    prefix = str(raw.get("url_prefix") or "")
    if not re.fullmatch(r"b\d+", release):
        raise PinTableError(f"release {release!r} is not a llama.cpp build tag")
    if prefix != f"https://github.com/ggml-org/llama.cpp/releases/download/{release}/":
        raise PinTableError(f"url_prefix {prefix!r} is not the release's download URL")
    if "backends" in raw:
        raise PinTableError("the pin table declares no backends table: device prefixes live in "
                            "vco_lib.gpu_verify.GPU_DEVICE_PREFIXES")
    assets = []
    for row in raw.get("assets") or []:
        a = Asset(name=str(row["name"]), size=int(row["size"]), sha256=str(row["sha256"]),
                  url=str(row["url"]), os=str(row["os"]), arch=str(row["arch"]),
                  backend=str(row["backend"]), role=str(row.get("role") or "server"))
        if not _SAFE_NAME.match(a.name):
            raise PinTableError(f"asset name {a.name!r} is not a plain file name")
        if not _HEX64.match(a.sha256) or a.size <= 0:
            raise PinTableError(f"asset {a.name}: sha256/size invalid")
        if a.url != prefix + a.name:
            raise PinTableError(f"asset {a.name}: URL is not under the release download URL")
        if a.backend not in BACKENDS or a.role not in ("server", "runtime"):
            raise PinTableError(f"asset {a.name}: backend/role invalid")
        if a.os not in ("windows", "macos") or a.arch not in ("x64", "arm64"):
            raise PinTableError(f"asset {a.name}: os/arch invalid")
        assets.append(a)
    return Pins(release=release, url_prefix=prefix, assets=tuple(assets))


# --------------------------------------------------------------------------
# the hardware and the ladder
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Host:
    os: str                 # "windows" | "macos"
    arch: str               # "x64" | "arm64" | "" (unsupported)
    gpu_vendor: str = ""    # "nvidia" | "amd" | "metal" | ""
    gpu_name: str = ""
    nvidia_driver: Optional[str] = None  # e.g. "552.22"; None = not found


def _driver_tuple(version: Optional[str]) -> Optional[tuple[int, int]]:
    m = re.match(r"^\s*(\d+)\.(\d+)", version or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def nvidia_driver_ok(version: Optional[str]) -> bool:
    found = _driver_tuple(version)
    return found is not None and found >= NVIDIA_MIN_DRIVER


def ladder(host: Host) -> tuple[str, ...]:
    """The backends to try, best first (plan §3/§4 matrix)."""
    if host.os == "macos":
        return ("metal",) if host.arch == "arm64" else ("cpu",)
    if host.gpu_vendor == "nvidia":
        return ("cuda", "cpu") if nvidia_driver_ok(host.nvidia_driver) else ("cpu",)
    if host.gpu_vendor == "amd":
        return ("hip", "vulkan", "cpu")
    return ("cpu",)


def _needs_consent(host: Host, backend: str) -> bool:
    """macOS: always (the quarantine flag is cleared, D6). Windows: GPU runtimes."""
    return host.os == "macos" or backend in GPU_BACKENDS


# --------------------------------------------------------------------------
# texts (plan §6; the licences of D7)
# --------------------------------------------------------------------------

def _mb(nbytes: int) -> str:
    return f"about {max(1, round(nbytes / 1_000_000))} MB"


def _size(pins: Pins, host: Host, *backends: str) -> int:
    return sum(a.size for b in backends for a in pins.for_backend(host.os, host.arch, b))


def consent_text(pins: Pins, host: Host) -> str:
    """The question for the host's best rung (plan §6 table + licences)."""
    if host.os == "macos":
        build = "Metal build" if host.arch == "arm64" else "macOS (Intel) build"
        return (
            f"VCO downloads the {build} of the local model server ({_mb(_size(pins, host, ladder(host)[0]))}) "
            "from the official llama.cpp release on GitHub (MIT licence) and checks it against a pinned "
            "SHA-256. macOS will not know this developer: after verifying the file, VCO marks it as trusted "
            "so it can run (it removes the download-quarantine flag from the verified files only). "
            "Continue? [Y/n] ")
    if host.gpu_vendor == "nvidia":
        return (
            f"Your NVIDIA GPU was detected ({host.gpu_name or 'NVIDIA GPU'}). To use it, VCO downloads two "
            "files from the official llama.cpp release on GitHub "
            f"({_mb(_size(pins, host, 'cuda'))}): the CUDA build of the local model server and NVIDIA's CUDA "
            "runtime libraries. They are checked against a pinned SHA-256 before anything runs. Licences: "
            "llama.cpp is MIT; NVIDIA's CUDA runtime libraries are under the NVIDIA CUDA Toolkit EULA "
            "(Attachment A). Use your GPU? [Y/n] ")
    return (
        f"Your AMD GPU was detected ({host.gpu_name or 'AMD GPU'}). VCO downloads the ROCm build of the "
        f"local model server from the official llama.cpp release on GitHub ({_mb(_size(pins, host, 'hip'))}; "
        "it includes AMD's HIP runtime libraries), checked against a pinned SHA-256. It needs an up-to-date "
        f"AMD graphics driver — get it from {AMD_DRIVER_URL}. Licences: llama.cpp is MIT; the AMD HIP "
        "libraries in that build (amdhip64_7.dll, amd_comgr.dll, rocm_kpack.dll and the others) are governed "
        f"by the AMD HIP SDK terms ({AMD_HIP_TERMS_URL}); VCO fetches them from the llama.cpp release and "
        "does not redistribute them. If the ROCm build cannot use your GPU, VCO tries the Vulkan build "
        f"({_mb(_size(pins, host, 'vulkan'))}, the Vulkan runtime of your graphics driver) next. "
        "Use your GPU? [Y/n] ")


def driver_text(host: Host) -> str:
    found = host.nvidia_driver or "not found"
    return (
        f"Your NVIDIA driver ({found}) is missing or older than the minimum for the CUDA build "
        f"({NVIDIA_MIN_DRIVER[0]}.{NVIDIA_MIN_DRIVER[1]}). VCO does not install or update graphics drivers "
        f"itself. Update it from {NVIDIA_DRIVER_URL} (the installer may ask for administrator rights and a "
        f"restart), then run: {_UPDATE_CMD}. Continue on CPU for now? [Y/n] ")


def cpu_notice(pins: Pins, host: Host, *, gpu_present: bool) -> str:
    lead = "" if gpu_present else "No supported GPU was detected. "
    return (f"{lead}VCO downloads the CPU build of the local model server ({_mb(_size(pins, host, 'cpu'))}) "
            "from the official llama.cpp release on GitHub (MIT licence), checked against a pinned SHA-256.")


def decline_text(host: Host) -> str:
    if host.os == "macos":
        return f"The local model server is not installed. To install it later, run: {_UPDATE_CMD}"
    return f"The local model server will run on the CPU. To enable the GPU later, run: {_UPDATE_CMD}"


# --------------------------------------------------------------------------
# I/O defaults (injectable)
# --------------------------------------------------------------------------

class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if not str(newurl).lower().startswith("https://"):
            raise urllib.error.URLError(f"refused a redirect off HTTPS: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def default_fetch(url: str) -> BinaryIO:
    """Open ``url`` (HTTPS only, redirects included) for streaming."""
    if not url.lower().startswith("https://"):
        raise ValueError(f"refused a non-HTTPS download: {url}")
    opener = urllib.request.build_opener(_HttpsOnlyRedirect())
    request = urllib.request.Request(url, headers={"User-Agent": "vco-installer"})
    return opener.open(request, timeout=60)  # noqa: S310 — https enforced above


def default_run(argv: Sequence[str], *, cwd: Optional[str] = None, timeout: int = 120) -> tuple[int, str]:
    """Run ``argv`` (a list, never a shell); ``(returncode, stdout+stderr)``."""
    try:
        proc = subprocess.run(list(argv), cwd=cwd, capture_output=True, **_text_kwargs(),
                              errors="replace", timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, str(exc)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


# --------------------------------------------------------------------------
# provisioning
# --------------------------------------------------------------------------

class _Failed(Exception):
    """One rung failed; ``kind`` picks the deferral."""

    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(detail)
        self.kind = kind  # "download" | "size" | "checksum" | "extract" | "run" | "no_device" | "place"
        self.detail = detail


@dataclass
class ProvisionResult:
    gpu: str = "cpu"                 # what the placed runtime serves with
    backend: Optional[str] = None    # the placed backend directory, None = nothing placed
    exe: Optional[Path] = None
    asset: Optional[str] = None
    sha256: Optional[str] = None
    downloaded: list[str] = field(default_factory=list)
    deferrals: list[Any] = field(default_factory=list)
    abort: bool = False
    notes: list[str] = field(default_factory=list)
    #: THIS run's staging ``--list-devices`` positively listed a hardware
    #: device of the placed GPU backend — the only evidence on which install
    #: step [2c] clears ``local_models_gpu_unavailable`` (paired-resolution).
    gpu_verified: bool = False


def _real_dir(path: Path, mode: int = 0o700) -> Path:
    """Create ``path`` (and parents); refuse a link anywhere on the way we make."""
    if path.is_symlink():
        raise _Failed("place", f"{path} is a link; refusing to write through it")
    path.mkdir(parents=True, exist_ok=True, mode=mode)
    if path.is_symlink() or not path.is_dir():
        raise _Failed("place", f"{path} is not a real directory")
    return path


def _remove_tree(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def _exe_name(host: Host) -> str:
    return "llama-server.exe" if host.os == "windows" else "llama-server"


def _expected(assets: Sequence[Asset]) -> dict[str, str]:
    return {a.name: a.sha256 for a in assets}


def _placed(root: Path, backend: str, pins: Pins, assets: Sequence[Asset]) -> Optional[dict[str, Any]]:
    """The marker of ``<root>/<backend>`` when it holds exactly these pins."""
    target = root / backend
    if target.is_symlink() or not target.is_dir():
        return None
    try:
        marker = json.loads((target / MARKER_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(marker, dict) or marker.get("release") != pins.release \
            or marker.get("assets") != _expected(assets):
        return None
    exe = target / str(marker.get("exe") or "")
    if not marker.get("exe") or exe.is_symlink() or not exe.is_file():
        return None
    return marker


def _download(asset: Asset, dest: Path, fetch: Fetch) -> None:
    from vco_lib.launcher_acquire import VERIFY_OK, verify_sha256

    if dest.exists() or dest.is_symlink():
        dest.unlink()
    received = 0
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        with fetch(asset.url) as src, os.fdopen(os.open(dest, flags, 0o600), "wb") as out:
            while True:
                chunk = src.read(_CHUNK)
                if not chunk:
                    break
                received += len(chunk)
                if received > asset.size:
                    raise _Failed("size", f"{asset.name}: more than the pinned {asset.size} bytes arrived")
                out.write(chunk)
    except _Failed:
        dest.unlink(missing_ok=True)
        raise
    except Exception as exc:  # noqa: BLE001 — any transport error is one outcome: not downloaded
        dest.unlink(missing_ok=True)
        raise _Failed("download", f"{asset.name}: download failed ({exc})") from None
    if received != asset.size:
        dest.unlink(missing_ok=True)
        raise _Failed("size", f"{asset.name}: {received} bytes arrived, the pin says {asset.size}")
    rc, msg = verify_sha256(dest, expected_sha256=asset.sha256)
    if rc != VERIFY_OK:
        dest.unlink(missing_ok=True)
        raise _Failed("checksum", f"{asset.name}: {msg}")


def _find_exe(stage: Path, host: Host) -> Path:
    name = _exe_name(host)
    found = [p for p in stage.rglob(name) if not p.is_symlink() and p.is_file()]
    if len(found) != 1:
        raise _Failed("extract", f"the archive holds {len(found)} copies of {name} (expected one)")
    return found[0]


def _clear_quarantine(paths: Sequence[Path], run: Run, log: Callable[[str], None]) -> None:
    """D6: only files extracted from the archive just verified by SHA-256."""
    for p in paths:
        if p.is_symlink() or not p.is_file():
            continue
        rc, _ = run(["xattr", "-p", "com.apple.quarantine", str(p)], timeout=30)
        if rc == 0:
            rc, out = run(["xattr", "-d", "com.apple.quarantine", str(p)], timeout=30)
            if rc != 0:
                log(f"  WARN: could not clear the quarantine flag on {p.name}: {out.strip()}")


def _try_backend(backend: str, host: Host, pins: Pins, root: Path, *, fetch: Fetch, run: Run,
                 log: Callable[[str], None], result: ProvisionResult) -> tuple[Path, str]:
    """Download → verify → extract → check → promote one backend. Returns the
    placed exe and the gpu it serves with; raises :class:`_Failed`."""
    from vco_lib.safe_extract import UnsafeArchive, safe_extract

    assets = pins.for_backend(host.os, host.arch, backend)
    if not assets or assets[0].role != "server":
        raise _Failed("download", f"no pinned {backend} build for {host.os}/{host.arch or '?'}")
    _real_dir(root)
    staging = _real_dir(root / STAGING_DIRNAME)
    downloads = _real_dir(staging / DOWNLOADS_DIRNAME)
    archives: list[Path] = []
    try:
        for asset in assets:
            log(f"  Downloading {asset.name} ({_mb(asset.size)}) ...")
            dest = downloads / asset.name
            _download(asset, dest, fetch)
            result.downloaded.append(asset.name)
            archives.append(dest)
        stage = staging / assets[0].sha256
        _remove_tree(stage)
        _real_dir(stage)
        written: list[Path] = []
        try:
            for archive in archives:
                written += safe_extract(archive, stage, require_empty=not written)
        except (UnsafeArchive, OSError) as exc:
            _remove_tree(stage)
            raise _Failed("extract", f"{backend}: extraction refused ({exc})") from None
    finally:
        for archive in archives:
            archive.unlink(missing_ok=True)
    try:
        exe = _find_exe(stage, host)
        if host.os == "macos":
            _clear_quarantine(written, run, log)
            os.chmod(exe, 0o755)
            rc, out = run(["codesign", "-dv", str(exe)], timeout=30)
            if rc != 0:
                log("  WARN: macOS reports no valid signature on llama-server "
                    f"({out.strip()[:200]}). If macOS refuses to run it, allow it in System Settings → "
                    "Privacy & Security → Open Anyway (https://support.apple.com/en-us/102445).")
        rc, out = run([str(exe), "--list-devices"], cwd=str(exe.parent), timeout=120)
        # A device list from a run that exited non-zero proves nothing.
        devices = gv.parse_device_list(out) if rc == 0 else None
        if devices is None:
            raise _Failed("run", f"{backend}: llama-server --list-devices did not answer (exit {rc}): "
                                 f"{out.strip()[:300]}")
        gpu = backend
        if backend in GPU_BACKENDS:
            verdict = gv.l1_verdict(devices, backend)
            if verdict.kind != gv.GPU_OK and backend == "metal":
                gpu = "cpu"  # the only macOS build: placed, it serves on the CPU (owed a deferral)
            elif verdict.kind != gv.GPU_OK:
                raise _Failed("no_device", f"the {backend} build lists no usable {backend} device from "
                                           f"staging ({verdict.detail})")
        elif host.os == "macos" and gv.l1_verdict(devices, "metal").kind == gv.GPU_OK:
            gpu = "metal"  # Intel Mac whose x64 build sees a Metal device (plan §4)
        marker = {"release": pins.release, "backend": backend, "gpu": gpu, "assets": _expected(assets),
                  "exe": exe.relative_to(stage).as_posix(), "devices": [d.name for d in devices]}
        (stage / MARKER_NAME).write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
        target = root / backend
        _promote(stage, target, staging)
        return target / marker["exe"], gpu
    except _Failed:
        _remove_tree(stage)
        raise


def _promote(stage: Path, target: Path, staging: Path) -> None:
    """Rename ``stage`` into ``target``; a previous ``target`` is moved aside
    first and restored if the swap fails (Windows: a running exe locks it)."""
    aside: Optional[Path] = None
    try:
        if target.is_symlink():
            target.unlink()
        elif target.exists():
            aside = staging / f"old-{target.name}-{os.getpid()}-{int(time.time())}"
            atomic_replace_staged(target, aside)
        atomic_replace_staged(stage, target)
    except OSError as exc:
        if aside is not None and not target.exists():
            try:
                atomic_replace_staged(aside, target)
                aside = None
            except OSError:
                pass
        raise _Failed("place", f"could not place {target} ({exc}) — if the local model server is running "
                               f"from it, stop it and run: {_UPDATE_CMD}") from None
    if aside is not None:
        shutil.rmtree(aside, ignore_errors=True)


def _entry(cid: str, title: str, detected: str, why: str, command: str) -> Any:
    from vco_lib.deferral_report import DeferralEntry

    return DeferralEntry(condition_id=cid, title=title, detected=detected, why_deferred=why,
                         command_to_apply=command, severity="warning")


def _runtime_missing(detail: str) -> Any:
    return _entry(
        CID_RUNTIME_MISSING, "Local model server: its native runtime is not installed",
        detail,
        "VCO downloads a third-party runtime only on an interactive yes and only when it matches the pinned "
        "size and SHA-256; --yes, --quiet or a run without a terminal is not consent.",
        f"# In a terminal (no --yes / --quiet), answer Y at the local model server question:\n{_UPDATE_CMD}")


def _gpu_unavailable(detail: str, host: Host) -> Any:
    url = NVIDIA_DRIVER_URL if host.gpu_vendor == "nvidia" else AMD_DRIVER_URL
    return _entry(
        CID_GPU_UNAVAILABLE, "Local model server: the GPU is not usable",
        detail,
        "VCO never installs or updates graphics drivers itself, and never places a GPU build that cannot "
        "see the GPU (the local model server runs on the CPU meanwhile).",
        f"# Install or update the graphics driver from {url}, then:\n{_UPDATE_CMD}")


def provision(
    host: Host,
    *,
    consent: Callable[[str], bool],
    interactive: bool,
    record_root: Optional[Path],
    vct_root: Optional[Path] = None,
    models_dir: Optional[Path] = None,
    fetch: Fetch = default_fetch,
    run: Run = default_run,
    opener: Optional[Callable[[str], Any]] = None,
    log: Callable[[str], None] = print,
    pins: Optional[Pins] = None,
    local_models_port: Optional[int] = None,
) -> ProvisionResult:
    """The whole pass (module docstring). ``record_root`` is the orchestrator
    root holding the profile record (``None``: nothing recorded — tests).
    ``local_models_port`` is the port the launch descriptor listens on;
    ``None`` reads it from the ``local_models`` endpoint row
    (:func:`_row_port`)."""
    pins = pins or load_pins()
    root = runtime_root(vct_root)
    result = ProvisionResult()
    gpu_present = host.os == "windows" and host.gpu_vendor in ("nvidia", "amd")
    rungs = ladder(host)
    if not host.arch or not pins.for_backend(host.os, host.arch, rungs[0]):
        log(f"  No native local model server build for {host.os}/{host.arch or 'this CPU'}.")
        result.deferrals.append(_runtime_missing(
            f"No pinned llama.cpp {pins.release} build exists for {host.os}/{host.arch or 'this CPU'}."))
        return _finish(result, host, pins, record_root, models_dir, local_models_port)

    if host.os == "windows" and host.gpu_vendor == "nvidia" and rungs == ("cpu",):
        if interactive:
            log(f"  Opening {NVIDIA_DRIVER_URL} in your browser.")
            try:
                (opener or _default_opener)(NVIDIA_DRIVER_URL)
            except Exception:  # noqa: BLE001 — a browser that cannot open is not a failure
                pass
            if not consent(driver_text(host)):
                result.abort = True
                log(f"  Stopped. Update the NVIDIA driver, then run: {_UPDATE_CMD}")
                return result
        else:
            log("  " + driver_text(host).rsplit(" Continue on CPU", 1)[0])
        reason = f"NVIDIA driver {host.nvidia_driver or 'not found'} is missing or older than " \
                 f"{NVIDIA_MIN_DRIVER[0]}.{NVIDIA_MIN_DRIVER[1]} (the CUDA 12.4 build's minimum)."
        result.deferrals += [_runtime_missing(reason + " The CUDA runtime was not downloaded."),
                             _gpu_unavailable(reason, host)]

    # A placed best rung that matches the pins: nothing to ask, nothing to fetch.
    best = rungs[0]
    marker = _placed(root, best, pins, pins.for_backend(host.os, host.arch, best))
    if marker is not None:
        log(f"  Local model server runtime: {best} build {pins.release} already in place.")
        return _use_placed(result, root, best, marker, pins, host, record_root, models_dir,
                           local_models_port)

    asked: Optional[bool] = None
    failures: list[_Failed] = []
    for backend in rungs:
        assets = pins.for_backend(host.os, host.arch, backend)
        marker = _placed(root, backend, pins, assets)
        if marker is None and _needs_consent(host, backend):
            if asked is None:
                asked = consent(consent_text(pins, host))
                if not asked:
                    why = ("declined at the prompt" if interactive
                           else "not asked: --yes / --quiet / no terminal is not consent")
                    log("  " + decline_text(host))
                    result.deferrals.append(_runtime_missing(
                        f"The {backend} runtime of the local model server was not downloaded ({why})."))
            if not asked:
                continue
        if marker is not None:
            log(f"  Local model server runtime: {backend} build {pins.release} already in place.")
            return _use_placed(result, root, backend, marker, pins, host, record_root, models_dir,
                               local_models_port)
        if backend == "cpu" and host.os == "windows":
            log("  " + cpu_notice(pins, host, gpu_present=gpu_present))
        try:
            exe, gpu = _try_backend(backend, host, pins, root, fetch=fetch, run=run, log=log, result=result)
        except _Failed as exc:
            log(f"  {backend}: {exc.detail}")
            failures.append(exc)
            continue
        if backend in GPU_BACKENDS and gpu not in GPU_BACKENDS:  # a Metal build that sees no GPU (plan §4)
            failures.append(_Failed("no_device", f"the {backend} build lists no {backend} device; it runs "
                                                 "on the CPU"))
        main = assets[0]
        result.gpu, result.backend, result.exe = gpu, backend, exe
        result.gpu_verified = gpu in GPU_BACKENDS
        result.asset, result.sha256 = main.name, main.sha256
        log(f"  Local model server runtime placed: {backend} ({exe}).")
        break
    else:
        log("  No local model server runtime was placed.")
    _failure_deferrals(result, failures, host)
    return _finish(result, host, pins, record_root, models_dir, local_models_port)


def _failure_deferrals(result: ProvisionResult, failures: Sequence[_Failed], host: Host) -> None:
    """A rung that failed is owed a deferral only when the run ENDS without the
    GPU (a ROCm build that saw nothing, followed by a working Vulkan build, is
    not a problem): ``no_device`` → ``local_models_gpu_unavailable``; download,
    size, checksum, extraction, run and placement failures →
    ``local_models_runtime_missing``."""
    if result.gpu in GPU_BACKENDS or not failures:
        return
    no_device = [f.detail for f in failures if f.kind == "no_device"]
    other = [f.detail for f in failures if f.kind != "no_device"]
    if no_device:
        result.deferrals.append(_gpu_unavailable(" ".join(no_device), host))
    if other or result.backend is None:
        result.deferrals.append(_runtime_missing(" ".join(other) or "No runtime build could be placed."))


def _default_opener(url: str) -> Any:
    import webbrowser

    return webbrowser.open(url)


def _use_placed(result: ProvisionResult, root: Path, backend: str, marker: Mapping[str, Any], pins: Pins,
                host: Host, record_root: Optional[Path], models_dir: Optional[Path],
                local_models_port: Optional[int]) -> ProvisionResult:
    main = pins.for_backend(host.os, host.arch, backend)[0]
    result.gpu = str(marker.get("gpu") or backend)
    result.backend, result.exe = backend, root / backend / str(marker["exe"])
    result.asset, result.sha256 = main.name, main.sha256
    return _finish(result, host, pins, record_root, models_dir, local_models_port)


def placed_native_exe(record_root: Path) -> Optional[Path]:
    """The executable step [2c] placed, on a native-host install only.

    Linux keeps its container even if an install record was copied from a
    Windows/macOS machine. A record without an existing executable is not
    evidence that native serving can be supervised.
    """
    if sys.platform not in ("win32", "darwin"):
        return None
    from vco_lib.embedding_pull_plan import read_record  # noqa: PLC0415

    record = read_record(Path(record_root)) or {}
    raw = record.get("exe") if record.get("backend") == "native" else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    exe = Path(raw)
    return exe if exe.is_file() else None


def write_launch_descriptor_for_row(record_root: Path, row: Any,
                                    models_dir: Optional[Path] = None) -> Path:
    """Write the hub descriptor from a FINAL native ``local_models`` row.

    ``service_endpoints.commit_rows`` calls this after the row is durable, so
    a port selected at [5b] cannot leave [2c]'s descriptor on the old port.
    """
    if row.service != "local_models" or row.mode != "vco_managed" or row.backend != "native":
        raise ValueError("a native launch descriptor needs a vco_managed native local_models row")
    from vco_lib.local_model_server.api_key import ensure_key  # noqa: PLC0415
    from vco_lib.local_model_server.launch import (  # noqa: PLC0415
        native_launch_descriptor, write_native_launch,
    )

    exe = placed_native_exe(Path(record_root))
    if exe is None:
        raise RuntimeError(
            "the native local_models row has no runtime executable from install step [2c]; "
            "run `python install.py --update`"
        )
    if models_dir is None:
        from vco_lib.local_model_server.provision_wire import default_local_models_dir  # noqa: PLC0415

        models_dir = default_local_models_dir()
    descriptor = native_launch_descriptor(
        exe, models_dir, port=row.port, api_key_file=ensure_key(), platform=sys.platform,
    )
    # The install record supplies the executable only; the endpoint row alone
    # decides the serving port (and the GPU check takes backend from the row).
    return write_native_launch(descriptor, models_dir)


def _row_port() -> int:
    """The ``local_models`` endpoint row's port — the one every client's
    ``LOCAL_MODELS_URL`` names (its compiled default, 11435, when launcher.db
    holds no row yet: the row install writes later in the same run carries that
    same default)."""
    from vco_lib.service_endpoints import machine_service_urls

    return int(machine_service_urls()["local_models_port"])


def _finish(result: ProvisionResult, host: Host, pins: Pins, record_root: Optional[Path],
            models_dir: Optional[Path], port: Optional[int]) -> ProvisionResult:
    """Record what is in place (plan §6 "Placement") and the launch descriptor."""
    if record_root is not None:
        from vco_lib.embedding_pull_plan import record_runtime

        record_runtime(record_root, {
            "backend": "native",
            "release": pins.release if result.backend else None,
            "asset": result.asset, "sha256": result.sha256, "gpu": result.gpu,
            "exe": str(result.exe) if result.exe else None,
        })
    if result.exe is not None:
        from vco_lib.local_model_server.api_key import ensure_key
        from vco_lib.local_model_server.launch import native_launch_descriptor, write_native_launch

        # v0.2.111 NETX: the server reads its key from this file
        # (--api-key-file); create it before the descriptor names it.
        key_file = ensure_key()
        if models_dir is None:
            from vco_lib.local_model_server.provision_wire import default_local_models_dir

            models_dir = default_local_models_dir()
        descriptor = native_launch_descriptor(
            result.exe, models_dir, port=_row_port() if port is None else port,
            api_key_file=key_file, platform=_SYS_PLATFORM.get(host.os))
        write_native_launch(descriptor, models_dir)
    return result


# --------------------------------------------------------------------------
# install.py step [2c]
# --------------------------------------------------------------------------

_OS = {"Windows": "windows", "Darwin": "macos"}
#: ``Host.os`` → ``sys.platform`` (the native server's bind host follows the
#: host the descriptor is written for — launch.native_host).
_SYS_PLATFORM = {"windows": "win32", "macos": "darwin"}
_ARCH = {"amd64": "x64", "x86_64": "x64", "x64": "x64", "arm64": "arm64", "aarch64": "arm64"}


def _nvidia_driver_version(run: Run) -> Optional[str]:
    rc, out = run(["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"], timeout=20)
    line = out.strip().splitlines()[0].strip() if rc == 0 and out.strip() else ""
    return line if _driver_tuple(line) else None


def install_step(args: Any, sysinfo: Any, report: Any = None, *, record_root: Path,
                 machine: Optional[str] = None, run: Run = default_run, **provision_kwargs: Any) -> ProvisionResult:
    """Step [2c/10] of ``install.py`` (Windows and macOS; Linux keeps the
    container). Adds the deferrals to ``report``. A "no" at the NVIDIA-driver
    question stops the install (``SystemExit(1)``) before anything changed."""
    import platform

    from vco_lib import install_prompts

    os_name = _OS.get(str(getattr(sysinfo, "os_name", "")))
    if os_name is None:
        return ProvisionResult()
    print("\n[2c/10] Local model server runtime (native) ...")
    vendor = str(getattr(sysinfo, "gpu_vendor", "") or "")
    host = Host(os=os_name, arch=_ARCH.get((machine or platform.machine() or "").lower(), ""),
                gpu_vendor="metal" if os_name == "macos" else (vendor if vendor in ("nvidia", "amd") else ""),
                gpu_name=str(getattr(sysinfo, "gpu_name", "") or ""))
    if host.gpu_vendor == "nvidia":
        host = Host(host.os, host.arch, host.gpu_vendor, host.gpu_name, _nvidia_driver_version(run))
    result = provision(
        host,
        consent=lambda text: install_prompts.consent(args, "  " + text),
        interactive=install_prompts.is_interactive(args),
        record_root=record_root, run=run, **provision_kwargs)
    if report is not None:
        for entry in result.deferrals:
            report.add_entry(entry)
        if result.gpu_verified and CID_GPU_UNAVAILABLE not in {e.condition_id for e in result.deferrals}:
            # paired-resolution (deferral_conditions.toml): this run's staging
            # check listed a hardware GPU device — positive L1 evidence. A
            # re-run on an already-placed build ran no check and clears nothing;
            # the session check (vco_lib.gpu_verify --session) clears it then.
            report.mark_resolved(CID_GPU_UNAVAILABLE)
    if result.abort:
        raise SystemExit(1)
    return result
