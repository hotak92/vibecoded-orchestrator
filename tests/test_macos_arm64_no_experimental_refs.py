# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Regression test for M-P0-2 (v0.2.53).

`experimental_macOS/` was the pre-v0.2.13 dist directory; the canonical
slot is `macos-arm64/` and has been since v0.2.13 (install.py:16956).
Three shell scripts never got the memo and continued to write to /
search the legacy slot, which silently broke every macOS user on a
fresh checkout. This test enforces:

1. Any reference to `experimental_macOS` in shell scripts must appear
   alongside a `macos-arm64` reference in the same file (= retained as
   a legacy fallback only).
2. Critical write targets (e.g. rebuild-dist-binary.sh's ARCH_DIR
   assignment for Darwin) must point at `macos-arm64`, NOT
   `experimental_macOS`.
3. install.py retains a documented legacy comment block — this is
   allowed (it is the historical record).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""


def test_rebuild_dist_binary_targets_macos_arch_aware():
    """rebuild-dist-binary.sh Darwin case must be arch-aware (v0.2.54).

    M-P0-2 (v0.2.53) fixed the legacy `experimental_macOS` slot to
    `macos-arm64`; v0.2.54 Track C made it arch-aware so a local build
    on an Intel Mac stages into `macos-x64/` (matching install.py's
    `_launcher_binary_relative_path` + restart.rs).
    """
    src = _read(REPO_ROOT / "launcher" / "scripts" / "rebuild-dist-binary.sh")
    assert src, "rebuild-dist-binary.sh missing"
    # The slot comes from the one shell home of the arch rule (v0.2.113);
    # test_v02113_intel_mac_launcher_pick.py runs that rule.
    assert 'ARCH_DIR="$(launcher_mac_dist_subdir)"' in src
    # Legacy name must not be the assignment target anywhere.
    assert 'ARCH_DIR="experimental_macOS"' not in src
    # Verify the staging block keys off BOTH canonical names.
    assert (
        'if [ "$ARCH_DIR" = "macos-arm64" ] || [ "$ARCH_DIR" = "macos-x64" ]'
        in src
    ), (
        "rebuild-dist-binary.sh staging block must handle both macOS "
        "arch slots"
    )


def _mac_candidates(machine: str) -> list[str]:
    lib = REPO_ROOT / "scripts" / "lib" / "launcher-arch.sh"
    out = subprocess.run(
        ["bash", "-c", f'. "{lib.as_posix()}"; uname() {{ echo {machine}; }}; '
                       'sysctl() { return 1; }; launcher_mac_dist_candidates /r'],
        capture_output=True, text=True, timeout=30, check=True)
    return out.stdout.splitlines()


@pytest.mark.skipif(os.name == "nt" or shutil.which("bash") is None,
                    reason="macOS-only bash helper, no .ps1 sibling")
def test_mac_candidates_are_the_own_arch_then_the_legacy_slot():
    """One list for start-launcher.command and post-install-launcher.sh:
    macos-arm64 before the legacy experimental_macOS slot (M-P0-2), and
    nothing but macos-x64 on an Intel Mac (v0.2.113)."""
    arm = _mac_candidates("arm64")
    assert arm[0] == "/r/launcher/dist/macos-arm64/vct-launcher"
    assert [("experimental_macOS" in c) for c in arm] == [False] * 3 + [True] * 3
    intel = _mac_candidates("x86_64")
    assert intel and all(c.startswith("/r/launcher/dist/macos-x64/") for c in intel)


def test_both_mac_pickers_use_the_shared_list():
    for rel in ("start-launcher.command", "scripts/post-install-launcher.sh"):
        src = _read(REPO_ROOT / rel)
        assert "launcher_mac_dist_candidates" in src, rel
        assert "launcher/dist/experimental_macOS/" not in src, rel


def test_no_naked_experimental_macos_writes_in_shell_scripts():
    """No shell script outside legacy-fallback contexts should TARGET experimental_macOS.

    A write target is anything that looks like:
        cp ... experimental_macOS/...
        mkdir ... experimental_macOS
        DIST_DIR=experimental_macOS
        ARCH_DIR="experimental_macOS"
    Legacy-fallback READ candidates (in candidates arrays) are allowed
    because they support old checkouts.
    """
    bad_patterns = [
        re.compile(r'ARCH_DIR\s*=\s*"experimental_macOS"'),
        re.compile(r'DIST_DIR\s*=\s*"[^"]*experimental_macOS[^"]*"'),
    ]
    offenders: list[tuple[str, str]] = []
    for suffix in ("*.sh", "*.command"):
        for path in REPO_ROOT.rglob(suffix):
            # Skip vendored / .git / build outputs.
            if any(seg in path.parts for seg in (".git", "node_modules", "vendor", "build")):
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for rx in bad_patterns:
                if rx.search(text):
                    offenders.append((str(path.relative_to(REPO_ROOT)), rx.pattern))
    assert not offenders, (
        "Shell scripts still TARGET experimental_macOS as a write slot "
        "(should be macos-arm64 — M-P0-2):\n"
        + "\n".join(f"  - {p}: {r}" for p, r in offenders)
    )
