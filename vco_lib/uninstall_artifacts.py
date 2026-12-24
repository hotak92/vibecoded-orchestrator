# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Uninstall step [7]: what the install places OUTSIDE the clone.

``install.py --uninstall`` (``_run_uninstall``) promises it "removes ONLY
orchestrator-managed paths". Until v0.2.103 it removed the launcher DB, the
boot services and the model-gateway state, but nothing else VCO writes outside
the clone (review V02103-FINAL2 M-1):

* the prebuilt launcher ``first-install.bat`` downloads WITHOUT a prompt into
  ``%LOCALAPPDATA%\\vct-launcher\\`` (``vct-launcher.exe``, ``vct-hub.exe``,
  ``vct-updater.exe``) and the ``VCT Launcher.lnk`` shortcuts it writes on the
  Desktop and in the Start Menu (``first-install.bat`` /
  ``scripts/post-install-launcher.ps1``);
* the macOS ``VCT Launcher.app`` ``scripts/post-install-launcher.sh`` copies
  into ``/Applications`` (or ``~/Applications``) and the ``~/Applications``
  link it refreshes; the flat binary it stages in
  ``~/.local/share/vct-launcher/`` (Linux, and the macOS no-bundle fallback);
* the ``vct-launcher.desktop`` entries (menu + ``~/Desktop``) written by that
  script and by the launcher's ``desktop_shortcut.rs``;
* state files this cycle added under the VCO state root:
  ``state/engine-start.lock`` (``container_engine_start``),
  ``state/ensure-{hub,gateway,launcher}.lock`` (``ensure_lock``),
  ``state/launcher-instance.{lock,ready}`` (the launcher's
  ``instance_lock.rs``), the MCP servers' heartbeat records
  ``run/mcp/*.json`` (``mcp_stdio_lifetime.heartbeat_dir``; the emptied
  ``run/mcp`` and ``run`` folders are pruned),
  ``state/codegraph-walk-claims/*.lock`` and their ``*.holder`` sidecars
  (``codegraph_walk``),
  ``model-guidance.json`` (``model_selection``), the engine starter's log
  ``logs/engine-start.log`` (bounded in place, no rotated siblings) and the
  native local model server runtime ``local-models-runtime/`` (v0.2.111,
  :mod:`vco_lib.local_model_server.native`; removed as a tree, a link to it
  only as the link).
  Since the v0.2.103 field run these are planned here only when the
  whole-state-dir step [8] (:mod:`vco_lib.uninstall_state`) REFUSED the state
  dir, or removes only VCO's own entries from a ``$VCT_STATE_DIR`` not named
  ``.vct`` (``include_state``); otherwise that step removes them with the dir.

Ownership is decided per path, never by a directory walk: an exact name VCO
writes AND, where the name alone could be a user's, a VCO signature in the
content (a ``.lnk`` naming ``vct-launcher``, a ``.desktop`` entry with
``Name=VCT Launcher``, an ``.app`` whose ``CFBundleIdentifier`` is the
launcher's). A directory is removed only when it is empty after its named
files are gone, so a file someone else put there survives.

``backups/kg-reviewer-outside/`` is NEVER removed: it holds copies of the
user's own bytes (the KG reviewer backs up before it reverts). The plan lists
it as left in place so the user decides.

A running ``vct-hub`` is stopped first (its own ``--stop``, through
:func:`vco_lib.uninstall_quiesce.stop_hub` — uninstall step [3] normally
stopped it already) because Windows cannot delete a running ``.exe``; a file that still cannot be removed (the
launcher GUI is open) is reported with what to do, and the step continues.
Never raises.
"""
from __future__ import annotations

import os
import plistlib
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

__all__ = [
    "LAUNCHER_BUNDLE_ID", "WINDOWS_LAUNCHER_EXES", "Plan", "Removal",
    "build_plan", "plan_lines", "execute", "launcher_exe_paths",
]

#: ``identifier`` in ``launcher/src-tauri/tauri.conf.json`` (must match).
LAUNCHER_BUNDLE_ID = "com.vibecodedtools.launcher"
#: ``productName`` in ``tauri.conf.json`` -> the bundle / shortcut name.
LAUNCHER_PRODUCT_NAME = "VCT Launcher"
#: What ``scripts/lib/download-launcher-asset.ps1`` lands in -DestDir.
WINDOWS_LAUNCHER_EXES = ("vct-launcher.exe", "vct-hub.exe", "vct-updater.exe")
#: ``first-install.bat`` ``DEST_DIR=%LOCALAPPDATA%\\vct-launcher``.
WINDOWS_LAUNCHER_DIRNAME = "vct-launcher"
LNK_NAME = f"{LAUNCHER_PRODUCT_NAME}.lnk"
#: The launcher's single-instance lock and its "ready" marker under
#: ``<vct_root>/state/`` (v0.2.107). Must match ``LOCK_BASENAME`` /
#: ``READY_BASENAME`` in ``launcher/src-tauri/src/instance_lock.rs`` (the Rust
#: launcher takes the lock before any interpreter is available, so the names
#: are mirrored; tests/test_v02103_uninstall_artifacts.py pins the parity).
LAUNCHER_INSTANCE_FILES = ("launcher-instance.lock", "launcher-instance.ready")
DESKTOP_ENTRY_NAME = "vct-launcher.desktop"
APP_BUNDLE_NAME = f"{LAUNCHER_PRODUCT_NAME}.app"

_LNK_SIGNATURES = (b"vct-launcher", "vct-launcher".encode("utf-16-le"))


@dataclass(frozen=True)
class Removal:
    path: Path
    #: "file" (unlink), "link" (unlink the symlink only), "tree" (rmtree a
    #: verified VCO .app bundle).
    kind: str
    label: str


@dataclass
class Plan:
    remove: list[Removal] = field(default_factory=list)
    #: Directories removed only when empty after the named files are gone.
    prune_if_empty: list[Path] = field(default_factory=list)
    #: (path, reason) — VCO wrote it but it holds the user's bytes.
    keep: list[tuple[Path, str]] = field(default_factory=list)
    #: A ``vct-hub`` binary to ``--stop`` before removal (Windows locks).
    hub_binaries: list[Path] = field(default_factory=list)


# --------------------------------------------------------------------------
# ownership predicates
# --------------------------------------------------------------------------

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _is_reparse(path: Path) -> bool:
    """A symlink, or an NTFS junction / other reparse point (``is_symlink`` is
    False for a junction): never followed, never pruned (review R29 N-2)."""
    if path.is_symlink():
        return True
    isjunction = getattr(os.path, "isjunction", None)  # Python 3.12+
    if isjunction is not None and isjunction(path):
        return True
    try:
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def _is_vco_exe(path: Path) -> bool:
    """A PE image (``MZ``) that names itself: every VCO binary embeds its own
    stem (``vct-hub`` …) in ASCII or UTF-16LE. A user's file that merely
    shares the name is left in place (review R29 N-1); a real VCO binary that
    somehow fails this is reported as left, never guessed at."""
    try:
        stem = path.stem.lower().encode("ascii")
    except UnicodeEncodeError:
        return False
    sigs = (stem, stem.decode("ascii").encode("utf-16-le"))
    overlap = max(len(s) for s in sigs)
    try:
        if _is_reparse(path) or not path.is_file():
            return False
        with path.open("rb") as fh:
            if fh.read(2) != b"MZ":
                return False
            tail = b""
            while chunk := fh.read(1 << 20):
                window = (tail + chunk).lower()
                if any(sig in window for sig in sigs):
                    return True
                tail = window[-overlap:]
    except OSError:
        return False
    return False


def _is_vco_lnk(path: Path) -> bool:
    try:
        if _is_reparse(path) or not path.is_file():
            return False
        data = path.read_bytes()[: 64 * 1024].lower()
    except OSError:
        return False
    return any(sig in data for sig in _LNK_SIGNATURES)


def _is_vco_desktop_entry(path: Path) -> bool:
    try:
        if _is_reparse(path) or not path.is_file():
            return False
        text = path.read_text(encoding="utf-8", errors="replace")[: 64 * 1024]
    except OSError:
        return False
    lines = {ln.strip() for ln in text.splitlines()}
    return "[Desktop Entry]" in lines and f"Name={LAUNCHER_PRODUCT_NAME}" in lines


def _bundle_id(app: Path) -> Optional[str]:
    try:
        with (app / "Contents" / "Info.plist").open("rb") as fh:
            data = plistlib.load(fh)
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None
    value = data.get("CFBundleIdentifier") if isinstance(data, dict) else None
    return value if isinstance(value, str) else None


def _is_vco_app(app: Path) -> bool:
    return _bundle_id(app) == LAUNCHER_BUNDLE_ID


# --------------------------------------------------------------------------
# plan
# --------------------------------------------------------------------------

def _windows_desktop_dirs(env: Mapping[str, str]) -> list[Path]:
    """``%USERPROFILE%\\Desktop`` (first-install.bat) and the shell's known
    Desktop folder (post-install-launcher.ps1 — OneDrive may redirect it)."""
    dirs: list[Path] = []
    profile = env.get("USERPROFILE")
    if profile:
        dirs.append(Path(profile) / "Desktop")
    known = _known_windows_desktop() if os.name == "nt" else None
    if known is not None and known not in dirs:
        dirs.append(known)
    return dirs


def _known_windows_desktop() -> Optional[Path]:  # pragma: no cover - Windows
    try:
        import ctypes
        from ctypes import wintypes

        buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
        # CSIDL_DESKTOPDIRECTORY = 0x10, SHGFP_TYPE_CURRENT = 0
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf) == 0:  # type: ignore[attr-defined]
            return Path(buf.value)
    except Exception:  # noqa: BLE001 — best effort; USERPROFILE covers .bat
        return None
    return None


def _through_real_dirs(path: Path, anchor: Path) -> bool:
    """Every directory between ``anchor`` (exclusive — a user may relocate
    ``~/.vct`` itself with a link) and ``path`` is a real directory, never a
    symlink or junction, so the removal cannot land outside VCO's own tree
    (review R32 F1)."""
    try:
        rel = path.parent.relative_to(anchor)
    except ValueError:
        return False
    cur = anchor
    for part in rel.parts:
        cur = cur / part
        if _is_reparse(cur):
            return False
    return True


def _add_file(plan: Plan, path: Path, label: str, anchor: Path) -> None:
    """Plan ``path`` (a file, or a link itself — unlinking a link never
    touches its target) when it is reached only through real directories."""
    if not (path.is_file() or path.is_symlink()):
        return
    if _through_real_dirs(path, anchor):
        plan.remove.append(Removal(path, "file", label))
    else:  # reported, never silently dropped (FINAL3 L-1)
        plan.keep.append((path, f"{label} behind a symlink or junction — not followed"))


def build_plan(
    *,
    os_name: str,
    home: Path,
    vct_root: Path,
    env: Optional[Mapping[str, str]] = None,
    system_applications: Path = Path("/Applications"),
    include_state: bool = True,
) -> Plan:
    """Every VCO-written path outside the clone that exists on this machine.

    Pure apart from reads; ``os_name`` is ``platform.system()``.
    ``include_state=False`` leaves out the files under ``vct_root``: the
    uninstall's whole-state-dir step [8] (:mod:`vco_lib.uninstall_state`)
    removes them, so they are not listed twice. They are planned here only
    when that step refused the state dir (the exact-name fallback) or keeps
    the dir and its generic-named folders (``state/``, ``logs/``).
    """
    env = os.environ if env is None else env
    plan = Plan()
    if include_state:
        _plan_state_files(plan, vct_root)
    _plan_launcher(plan, os_name=os_name, home=home, env=env,
                   system_applications=system_applications)
    return plan


def _plan_state_files(plan: Plan, vct_root: Path) -> None:
    """VCO state files added this cycle (every OS) — exact names only."""
    state = vct_root / "state"
    _add_file(plan, state / "engine-start.lock", "container-engine start lock", vct_root)
    # the names have ONE home (review R34-4 posture: imported, not re-typed)
    from vco_lib.ensure_lock import SERVICES, ensure_lock_path

    for service in SERVICES:
        _add_file(plan, ensure_lock_path(service, vct_root), f"{service} ensure lock", vct_root)
    for basename in LAUNCHER_INSTANCE_FILES:
        _add_file(plan, state / basename, "launcher single-instance lock", vct_root)
    from vco_lib.container_session_answer import ANSWER_REL
    from vco_lib.log_sweep import CLAIM_REL

    _add_file(plan, vct_root.joinpath(*CLAIM_REL), "log-sweep claim", vct_root)
    answer = vct_root.joinpath(*ANSWER_REL)
    for path in (answer, answer.with_name(answer.name + ".lock")):
        _add_file(plan, path, "container-runtime answer", vct_root)
    claims = state / "codegraph-walk-claims"
    if claims.is_dir() and _through_real_dirs(claims / "x", vct_root):
        for lock in sorted(claims.glob("*.lock")):
            _add_file(plan, lock, "code-graph walk claim", vct_root)
        for holder in sorted(claims.glob("*.holder")):  # v0.2.105 holder sidecar
            _add_file(plan, holder, "code-graph walk claim holder", vct_root)
        plan.prune_if_empty.append(claims)
    elif claims.is_dir():
        plan.keep.append((claims, "code-graph walk claims behind a symlink or junction — not followed"))
    plan.prune_if_empty.append(state)
    _add_file(plan, vct_root / "model-guidance.json", "model-guidance record", vct_root)
    # MCP liveness heartbeats (v0.2.107): the directory has ONE home
    from vco_lib.mcp_stdio_lifetime import heartbeat_dir

    beats = heartbeat_dir(vct_root)
    if beats.is_dir() and _through_real_dirs(beats / "x", vct_root):
        for record in sorted(beats.glob("*.json")):
            _add_file(plan, record, "MCP server heartbeat record", vct_root)
        plan.prune_if_empty.append(beats)
        plan.prune_if_empty.append(beats.parent)
    elif beats.is_dir():
        plan.keep.append((beats, "MCP heartbeat records behind a symlink or junction — not followed"))
    logs = vct_root / "logs"
    # the two log names have ONE home; imported here, not at module load, so
    # the uninstaller does not pull in the container stack (review R34-4)
    from vco_lib.container_engine_start import ENGINE_START_LOG, ENGINE_START_STDERR_LOG

    _add_file(plan, logs / ENGINE_START_LOG, "container-engine start log", vct_root)
    _add_file(plan, logs / ENGINE_START_STDERR_LOG, "container-engine start stderr", vct_root)
    # v0.2.111 PN-3: the native local model server runtime (llama.cpp builds
    # VCO downloaded and verified); the directory name has ONE home
    from vco_lib.local_model_server.launch import RUNTIME_DIRNAME

    runtime = vct_root / RUNTIME_DIRNAME
    if runtime.is_symlink():
        plan.remove.append(Removal(runtime, "link", "native local model server runtime link"))
    elif runtime.is_dir() and _through_real_dirs(runtime, vct_root):
        plan.remove.append(Removal(runtime, "tree", "native local model server runtime"))
    elif runtime.is_dir():
        plan.keep.append((runtime, "native local model server runtime behind a symlink or junction — not followed"))
    # v0.2.111 NETX: the local model server's API key (owner-only; its path
    # has ONE home) — a credential, removed with the rest of VCO's state.
    from vco_lib.local_model_server.api_key import key_path

    key = key_path(vct_root)
    _add_file(plan, key, "local model server API key", vct_root)
    if key.parent.is_dir() and _through_real_dirs(key, vct_root):
        plan.prune_if_empty.append(key.parent)
    outside = vct_root / "backups" / "kg-reviewer-outside"
    if outside.exists():
        plan.keep.append((outside, "backups of your own files made by the KG reviewer"))


def _plan_launcher(plan: Plan, *, os_name: str, home: Path, env: Mapping[str, str],
                   system_applications: Path) -> None:
    """Launcher binaries + shortcuts."""
    if os_name == "Windows":
        local = env.get("LOCALAPPDATA")
        if local:
            dest = Path(local) / WINDOWS_LAUNCHER_DIRNAME
            if dest.is_dir() and _through_real_dirs(dest / "x", Path(local)):
                for exe in WINDOWS_LAUNCHER_EXES:
                    candidate = dest / exe
                    if _is_vco_exe(candidate):
                        _add_file(plan, candidate, "prebuilt launcher binary", Path(local))
                    elif candidate.exists() or candidate.is_symlink():
                        plan.keep.append((candidate, "not recognised as VCO's launcher binary"))
                if _is_vco_exe(dest / "vct-hub.exe"):
                    plan.hub_binaries.append(dest / "vct-hub.exe")
                plan.prune_if_empty.append(dest)
            elif dest.is_dir():
                plan.keep.append((dest, "prebuilt launcher folder behind a symlink or junction — not followed"))
        lnk_dirs = list(_windows_desktop_dirs(env))
        appdata = env.get("APPDATA")
        if appdata:
            lnk_dirs.append(
                Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
            )
        for d in lnk_dirs:
            lnk = d / LNK_NAME
            if _is_vco_lnk(lnk):
                plan.remove.append(Removal(lnk, "file", "launcher shortcut"))
        return

    # Linux, and the macOS no-.app fallback, stage the flat binary here.
    flat_dir = home / ".local" / "share" / "vct-launcher"
    if flat_dir.is_dir() and _through_real_dirs(flat_dir / "x", home):
        _add_file(plan, flat_dir / "vct-launcher", "prebuilt launcher binary", home)
        plan.prune_if_empty.append(flat_dir)
    elif flat_dir.is_dir():
        plan.keep.append((flat_dir, "prebuilt launcher folder behind a symlink or junction — not followed"))

    if os_name == "Linux":
        xdg = env.get("XDG_DATA_HOME")
        apps = Path(xdg) / "applications" if xdg else home / ".local" / "share" / "applications"
        for entry in (apps / DESKTOP_ENTRY_NAME, home / "Desktop" / DESKTOP_ENTRY_NAME):
            if _is_vco_desktop_entry(entry):
                plan.remove.append(Removal(entry, "file", "launcher desktop entry"))
    elif os_name == "Darwin":
        for apps_dir in (system_applications, home / "Applications"):
            app = apps_dir / APP_BUNDLE_NAME
            if app.is_symlink():
                if _is_vco_app(app):  # follows the link to read the plist
                    plan.remove.append(Removal(app, "link", "launcher Applications link"))
            elif app.is_dir() and _is_vco_app(app):
                plan.remove.append(Removal(app, "tree", "launcher app bundle"))


def launcher_exe_paths(
    *,
    os_name: str,
    home: Path,
    env: Optional[Mapping[str, str]] = None,
    clone_root: Optional[Path] = None,
    system_applications: Path = Path("/Applications"),
) -> list[Path]:
    """Every exact path a VCO launcher GUI binary runs from on this machine:
    the locations above (``%LOCALAPPDATA%\\vct-launcher``, the flat
    ``~/.local/share/vct-launcher``, a VCO ``VCT Launcher.app``), the clone's
    ``launcher/dist/`` slots, ``~/.vct/bin`` and ``$VCT_LAUNCHER_BIN`` (the
    discovery chain of :func:`vco_lib.hub_ensure.find_dist_binary`).

    The uninstaller stops a running launcher only when its executable is one
    of these paths (:mod:`vco_lib.uninstall_quiesce`) — never on a name match.
    """
    env = os.environ if env is None else env
    names = ("vct-launcher.exe", "vct-launcher") if os_name == "Windows" else ("vct-launcher",)
    dirs: list[Path] = [home / ".vct" / "bin"]
    if os_name == "Windows":
        local = env.get("LOCALAPPDATA")
        if local:
            dirs.append(Path(local) / WINDOWS_LAUNCHER_DIRNAME)
    else:
        dirs.append(home / ".local" / "share" / "vct-launcher")
    if clone_root is not None:
        dist = Path(clone_root) / "launcher" / "dist"
        dirs.append(dist)
        try:
            dirs += sorted(d for d in dist.iterdir() if d.is_dir() and not _is_reparse(d))
        except OSError:
            pass
    out = [d / n for d in dirs for n in names]
    pinned = (env.get("VCT_LAUNCHER_BIN") or "").strip()
    if pinned:
        out.append(Path(pinned))
    if os_name == "Darwin":
        for apps_dir in (system_applications, home / "Applications"):
            app = apps_dir / APP_BUNDLE_NAME
            if _is_vco_app(app):
                try:
                    out += sorted((app / "Contents" / "MacOS").iterdir())
                except OSError:
                    pass
    return out


def plan_lines(plan: Plan) -> list[str]:
    """The ``[7]`` lines of the uninstall plan (``--dry-run`` prints them)."""
    if not plan.remove and not plan.keep:
        return ["  [7] [skip] No launcher binaries, shortcuts or VCO state files outside the clone"]
    out = ["  [7] Remove launcher binaries, shortcuts and VCO state files outside the clone:"]
    out += [f"       - {r.path}  ({r.label})" for r in plan.remove]
    if plan.hub_binaries:
        out.append("       (a running vct-hub is stopped first: `vct-hub --stop`)")
    out += [f"       LEFT IN PLACE: {p}  ({why})" for p, why in plan.keep]
    return out


# --------------------------------------------------------------------------
# execute
# --------------------------------------------------------------------------

def _default_hub_running() -> bool:
    try:
        from vco_lib import hub_ensure

        return hub_ensure.is_running()
    except Exception:  # noqa: BLE001 — treat as not running; removal reports locks
        return False


def _default_runner(cmd: Sequence[str], timeout: int = 15) -> Optional[int]:
    from vco_lib.boot_service import run_quiet

    return run_quiet(cmd, timeout=timeout)


def execute(
    plan: Plan,
    *,
    dry_run: bool = False,
    extra_hub_binaries: Sequence[Optional[Path]] = (),
    hub_running: Optional[Callable[[], bool]] = None,
    runner: Optional[Callable[..., Optional[int]]] = None,
) -> list[str]:
    """Remove the planned paths. Returns audit lines; never raises."""
    audit: list[str] = []
    if dry_run:
        return [f"would remove {r.path}" for r in plan.remove] + [
            f"left in place: {p} ({why})" for p, why in plan.keep
        ]

    # Normally a no-op: uninstall step [3] already stopped the hub before any
    # removal. Kept so this step is safe on its own (Windows locks a running
    # .exe); ONE implementation, :func:`vco_lib.uninstall_quiesce.stop_hub`.
    from vco_lib.uninstall_quiesce import stop_hub

    audit += stop_hub([*plan.hub_binaries, *extra_hub_binaries],
                      hub_running=hub_running or _default_hub_running,
                      runner=runner or _default_runner, report_idle=False)

    for item in plan.remove:
        try:
            if item.kind == "tree":
                shutil.rmtree(item.path)
            else:
                item.path.unlink()
            audit.append(f"removed {item.path}")
        except FileNotFoundError:
            audit.append(f"no {item.path} (already gone)")
        except OSError as exc:
            audit.append(
                f"WARN: could not remove {item.path}: {exc} — if the launcher or "
                "vct-hub is running from it, close the launcher, run "
                "`vct-hub --stop`, then remove it by hand or re-run the uninstall"
            )

    for d in plan.prune_if_empty:
        try:
            if d.is_dir() and not _is_reparse(d) and not any(d.iterdir()):
                d.rmdir()
                audit.append(f"removed empty {d}")
        except OSError:
            pass  # not empty / in use: left in place, nothing to report

    for p, why in plan.keep:
        audit.append(f"left in place: {p} ({why})")
    return audit
