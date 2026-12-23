# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Keep an Intel Mac's launcher, hub and updater at the installed version.

The other platforms receive their binaries with the source: release.yml
commits ``launcher/dist/{linux-x64,windows-x64,macos-arm64}/`` to main and an
update pulls them. ``launcher/dist/macos-x64/`` is never committed (Intel Macs
are best effort, v0.2.113), so an update would leave the previous binaries in
place for good. :func:`refresh` closes that: when the slot is missing or older
than the source, it takes the three binaries and their sidecars from the
release's ``-macos-x64.zip``, checked against the published SHA-256.

A release without that zip (its build failed, or is still running) changes
nothing: the binaries on disk keep working, and the next update tries again. A
local build of the current version is left alone.
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Callable, Optional

from vco_lib.atomic import atomic_replace_staged
from vco_lib.console_text import subprocess_text_kwargs
from vco_lib.deferral_probes import _on_disk_launcher_version, version_reached
from vco_lib.launcher_acquire import VERIFY_OK, verify_sha256

__all__ = ["SLOT", "BINARIES", "install_step", "refresh"]

SLOT = "macos-x64"
#: Swapped in this order: the launcher (whose sidecar states the slot's
#: version) last, so an interrupted swap is still seen as old and retried.
BINARIES = ("vct-updater", "vct-hub", "vct-launcher")

_RELEASES = "https://github.com/hotak92/vibecoded-orchestrator/releases/download"

Fetch = Callable[[str, Path], bool]


def _curl(url: str, dest: Path) -> bool:
    """curl ships with macOS. Aborts on a stalled transfer, not a slow one."""
    try:
        done = subprocess.run(
            ["curl", "-fsSL", "--connect-timeout", "60", "--speed-limit", "1000",
             "--speed-time", "120", "-o", str(dest), url],
            capture_output=True, timeout=3600, check=False, **subprocess_text_kwargs())
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and dest.is_file()


def _is_current(root: Path, version: str,
                query_version: Callable[[Path], Optional[str]]) -> bool:
    slot = root / "launcher" / "dist" / SLOT
    for name in BINARIES[1:]:  # an absent updater alone is not worth a download
        binary = slot / name
        if not binary.is_file():
            return False
        have = _on_disk_launcher_version(root, f"launcher/dist/{SLOT}", name)
        if have is None and name == "vct-launcher":
            have = query_version(binary)  # a local cargo build has no sidecar
        if have is not None and not version_reached(have, version, what=f"{SLOT} {name}"):
            return False
        if have is None and name == "vct-launcher":
            return False
    return True


def refresh(root: Path, version: Optional[str], subdir: str, *,
            query_version: Callable[[Path], Optional[str]],
            fetch: Fetch = _curl) -> tuple[str, str]:
    """``(status, message)``; ``status`` is ``not-needed`` (another platform, or
    already current), ``updated``, ``unavailable`` (nothing published or not
    reachable) or ``refused`` (the download did not verify or is incomplete).
    Only ``updated`` changes the slot. Never raises."""
    if subdir != SLOT or not version:
        return "not-needed", ""
    try:
        if _is_current(root, version, query_version):
            return "not-needed", ""
        return _refresh(root, version, fetch)
    except (OSError, zipfile.BadZipFile) as exc:
        return "refused", f"the Intel launcher could not be updated: {exc}"


def _refresh(root: Path, version: str, fetch: Fetch) -> tuple[str, str]:
    base = f"vibecoded-orchestrator-{version}-{SLOT}"
    url = f"{_RELEASES}/v{version}/{base}.zip"
    slot = root / "launcher" / "dist" / SLOT
    with tempfile.TemporaryDirectory(prefix="vct-intel-launcher-") as tmp:
        archive, sidecar = Path(tmp) / f"{base}.zip", Path(tmp) / f"{base}.zip.sha256"
        # The small file first: a release without the Intel zip costs one 404.
        if not (fetch(url + ".sha256", sidecar) and fetch(url, archive)):
            return "unavailable", (
                f"no Intel Mac launcher is published for v{version} yet (or it could not be "
                "downloaded); the one on disk, if any, is kept. Run the update again later, or "
                "build it: bash scripts/build-bundled-launcher.sh")
        code, detail = verify_sha256(archive, sidecar, archive.name)
        if code != VERIFY_OK:
            return "refused", f"the Intel launcher download was discarded: {detail}"
        slot.mkdir(parents=True, exist_ok=True)
        # Beside the target, so every replace is atomic: a running binary
        # keeps its old file, which overwriting in place would corrupt.
        staging = Path(tempfile.mkdtemp(prefix=".incoming-", dir=slot))
        try:
            with zipfile.ZipFile(archive) as z:
                members = set(z.namelist())
                names = [f"{b}{ext}" for b in BINARIES for ext in ("", ".metadata.json")]
                missing = [n for n in names if f"{base}/launcher/dist/{SLOT}/{n}" not in members]
                if missing:
                    return "refused", f"the Intel release zip lacks {', '.join(missing)}"
                for name in names:
                    with z.open(f"{base}/launcher/dist/{SLOT}/{name}") as src, \
                            open(staging / name, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    if not name.endswith(".json"):
                        (staging / name).chmod(0o755)
            for name in names:
                atomic_replace_staged(staging / name, slot / name)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    return "updated", f"Intel Mac launcher, hub and updater v{version} installed in launcher/dist/{SLOT}/"


def install_step(root: Path, version: Optional[str], subdir: str, *,
                 query_version: Callable[[Path], Optional[str]],
                 log_event: Callable[..., None]) -> None:
    """install.py's call: :func:`refresh`, said on the console and in the log."""
    status, message = refresh(root, version, subdir, query_version=query_version)
    if message:
        print(f"  {message}")
        log_event("refresh_dist_binary", "ok" if status == "updated" else "warn", message)
