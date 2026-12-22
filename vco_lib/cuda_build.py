# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Which CUDA build of a VCO image this machine's NVIDIA GPU needs (v0.2.112).

VCO builds two images on CUDA PyTorch: code_embed and the RL reranker. No one
PyTorch build covers every NVIDIA generation:

* ``cu126`` (CUDA 12.6): Maxwell to Lovelace (GTX 900 to RTX 40). It has no
  kernels for Blackwell: every operation on an RTX 50 card fails with "no
  kernel image is available for execution on the device".
* ``cu128`` (CUDA 12.8): Turing to Blackwell. It drops Maxwell, Pascal, Volta.

So the build is picked per GPU (owner ruling 2026-12-22): compute capability
10.0 or higher gets ``cu128``; below that, or unknown, gets ``cu126``, the
build VCO always shipped. This module is the ONE home of that threshold: the
installer imports it, the Rust module installer/starter runs
``python -m vco_lib.cuda_build --json``.

The GPU asked about is the one :func:`vco_lib.gpu_device.select_gpu_device`
picks among the NVIDIA cards. Both images also test a kernel at startup and
use the CPU, with a warning, when it does not run.
"""
from __future__ import annotations

import argparse
import json
import re
from dataclasses import asdict, dataclass
from typing import Optional

CU126 = "cu126"
CU128 = "cu128"

#: The lowest compute capability that needs the CUDA 12.8 build.
CU128_MIN_COMPUTE_CAP = (10, 0)

#: code_embed's Dockerfile per build: the only values VCO itself writes to
#: ``CODE_EMBED_DOCKERFILE``. Any other value there is the user's.
CODE_EMBED_DOCKERFILES = {CU126: "Dockerfile.cuda", CU128: "Dockerfile.cuda128"}


@dataclass(frozen=True)
class CudaBuild:
    """The answer for one machine. ``known`` is False when the GPU's compute
    capability could not be read; ``build`` is then the default, and a caller
    must not REPLACE an existing image on the strength of it."""

    build: str
    known: bool
    compute_cap: Optional[str] = None
    gpu: Optional[str] = None


def parse_compute_cap(raw: Optional[str]) -> Optional[tuple[int, int]]:
    """``"12.0"`` → ``(12, 0)``; anything else (``[N/A]``, empty) → ``None``."""
    match = re.fullmatch(r"\s*(\d+)\.(\d+)\s*", raw or "")
    return (int(match.group(1)), int(match.group(2))) if match else None


def build_for_compute_cap(raw: Optional[str]) -> str:
    """Pure: the build for a compute capability as ``nvidia-smi`` prints it."""
    cap = parse_compute_cap(raw)
    return CU128 if cap is not None and cap >= CU128_MIN_COMPUTE_CAP else CU126


def detect() -> CudaBuild:
    """Probe this machine. Never raises: any failure is "unknown"."""
    from vco_lib import gpu_device  # noqa: PLC0415

    try:
        gpu = gpu_device.select_gpu_device(gpu_device.enumerate_gpus(), vendor_pref="nvidia")
        if gpu is None or gpu.vendor != "nvidia":
            return CudaBuild(build=CU126, known=False)
        raw = gpu_device.nvidia_compute_cap(gpu)
    except Exception:  # noqa: BLE001 — a failed probe is "unknown", never a crash
        return CudaBuild(build=CU126, known=False)
    return CudaBuild(build=build_for_compute_cap(raw), known=parse_compute_cap(raw) is not None,
                     compute_cap=raw, gpu=gpu.name or None)


def detect_known_build() -> Optional[str]:
    """:func:`detect`'s build, or ``None`` when the capability is unknown."""
    answer = detect()
    return answer.build if answer.known else None


def build_of_dockerfile(value: Optional[str]) -> Optional[str]:
    """The build a ``CODE_EMBED_DOCKERFILE`` value names, or ``None`` when it
    is not one of the values VCO writes."""
    name = (value or "").strip().strip("'\"")
    return next((b for b, f in CODE_EMBED_DOCKERFILES.items() if f == name), None)


def code_embed_dockerfile(known_build: Optional[str], current: Optional[str] = None) -> Optional[str]:
    """Pure: the ``CODE_EMBED_DOCKERFILE`` VCO writes on an NVIDIA host, or
    ``None`` when *current* (the value already set) is the user's own.

    *known_build* is ``None`` when the capability could not be read: a value
    VCO wrote earlier then stands (one failed probe must not move an RTX 50
    machine back), and a machine with no value gets the ``cu126`` build.
    """
    current_build = build_of_dockerfile(current)
    if (current or "").strip() and current_build is None:
        return None
    return CODE_EMBED_DOCKERFILES[known_build or current_build or CU126]


def _main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m vco_lib.cuda_build",
        description="Print the CUDA build (cu126 / cu128) this machine's NVIDIA GPU needs.")
    parser.add_argument("--json", action="store_true", help="one JSON object on stdout")
    args = parser.parse_args(argv)
    answer = detect()
    print(json.dumps(asdict(answer)) if args.json else answer.build)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
