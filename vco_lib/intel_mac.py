# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""What an Intel Mac needs told differently (best effort, v0.2.113).

Podman 6.0.0's release notes: "Support for running on Intel Macs has been
removed"; its releases carry an arm64 installer only, while the 5.8.x ones
still carry ``podman-installer-macos-amd64.pkg``. Homebrew's ``podman``
formula requires arm64, and ``podman-compose`` depends on it. So neither
``brew install`` hint can work there. Sources: docs/macos-install.md.

Stdlib only: install.py uses it before the venv exists. install.sh prints the
same Podman hint (MUST MATCH ``PODMAN_HINT``).
"""
from __future__ import annotations

import platform
import subprocess

__all__ = ["PODMAN_HINT", "PODMAN_COMPOSE_COMMAND", "is_intel_mac", "print_podman_install_hint"]

PODMAN_HINT = (
    "Intel Mac: Podman 6 and Homebrew's podman are Apple Silicon only. Install the newest 5.8.x "
    "podman-installer-macos-amd64.pkg from https://github.com/podman-container-tools/podman/releases, "
    "then run: podman machine init && podman machine start")

#: podman-compose is pure Python; ~/.local/bin is where
#: ``containers.compose_command`` looks for it besides PATH.
PODMAN_COMPOSE_COMMAND = (
    "python3 -m venv ~/.podman-compose && ~/.podman-compose/bin/pip install podman-compose && "
    "mkdir -p ~/.local/bin && ln -sf ~/.podman-compose/bin/podman-compose ~/.local/bin/podman-compose")


def is_intel_mac() -> bool:
    """An x86_64 Mac. A Python running under Rosetta on Apple Silicon reports
    x86_64 too; ``hw.optional.arm64`` tells them apart (same rule as
    scripts/lib/launcher-arch.sh)."""
    if platform.system() != "Darwin" or platform.machine().lower() not in ("x86_64", "amd64"):
        return False
    try:
        probe = subprocess.run(["sysctl", "-n", "hw.optional.arm64"], capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return True
    return (probe.stdout or "").strip() != "1"


def print_podman_install_hint() -> None:
    """The "Install one of" line of install.py's macOS container-runtime help."""
    if is_intel_mac():
        print(f"      {PODMAN_HINT}")
    else:
        print("      brew install podman                                     # if Homebrew is installed")
        print("      Then: podman machine init && podman machine start")
