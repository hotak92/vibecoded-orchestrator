# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113: an Intel Mac never runs the Apple Silicon launcher, and the
launcher is built with the package manager its lockfile belongs to.

A clone tracks ``launcher/dist/macos-arm64/`` only, so on an Intel Mac the
start script used to pick, and exec, a binary that cannot run there. And both
build scripts preferred pnpm whenever it was on PATH, while the repo has only
``launcher/package-lock.json`` (ERR_PNPM_NO_LOCKFILE).

The REAL scripts run here, in a scratch root, with ``uname`` / ``sysctl`` /
``npm`` / ``pnpm`` / ``npx`` / ``curl`` shims first on PATH: no network, no
build, no write outside ``tmp_path``.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.common.child_env import child_env

REPO_ROOT = Path(__file__).resolve().parent.parent
_BASH = shutil.which("bash")

posix_only = pytest.mark.skipif(
    os.name == "nt" or _BASH is None,
    reason="macOS scripts; the package-manager rule below also runs on Windows",
)


def _write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _mac_shims(shims: Path, machine: str, *, apple_silicon: bool | None = None) -> None:
    if apple_silicon is None:
        apple_silicon = machine == "arm64"
    _write_exec(shims / "uname",
                f'case "${{1:-}}" in -m) echo {machine} ;; *) echo Darwin ;; esac\n')
    _write_exec(shims / "sysctl", "echo 1\n" if apple_silicon else "exit 1\n")


def _launcher(root: Path, rel: str) -> Path:
    """A runnable fake launcher that passes the embedded-frontend check."""
    refs = "".join(f"# _app/immutable/chunks/{i}.js\n" for i in range(12))
    return _write_exec(root / rel, f'{refs}echo "RAN {rel}"\n')


def _env(tmp_path: Path, shims: Path) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = dict(child_env())
    env.update(PATH=f"{shims}{os.pathsep}{env['PATH']}", HOME=str(home),
               VCT_STATE_DIR=str(tmp_path / "vct"),
               OSTYPE="darwin24")  # bash keeps an OSTYPE it is given
    return env


# ── start-launcher.command ───────────────────────────────────────────────

ARM = "launcher/dist/macos-arm64/vct-launcher"
X64 = "launcher/dist/macos-x64/vct-launcher"


def _start(tmp_path: Path, machine: str, *binaries: str,
           apple_silicon: bool | None = None) -> subprocess.CompletedProcess[str]:
    root = tmp_path / "root"
    (root / "scripts").mkdir(parents=True)
    shutil.copytree(REPO_ROOT / "scripts" / "lib", root / "scripts" / "lib")
    shutil.copy2(REPO_ROOT / "start-launcher.command", root)
    for rel in binaries:
        _launcher(root, rel)
    _mac_shims(tmp_path / "shims", machine, apple_silicon=apple_silicon)
    return subprocess.run(
        ["bash", str(root / "start-launcher.command")], capture_output=True, text=True,
        timeout=60, stdin=subprocess.DEVNULL, env=_env(tmp_path, tmp_path / "shims"))


@posix_only
@pytest.mark.parametrize("machine,want", [("x86_64", X64), ("arm64", ARM)])
def test_start_launcher_runs_the_machines_own_binary(tmp_path, machine, want):
    res = _start(tmp_path, machine, ARM, X64)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == f"RAN {want}"


@posix_only
def test_rosetta_shell_on_apple_silicon_still_gets_the_native_binary(tmp_path):
    res = _start(tmp_path, "x86_64", ARM, apple_silicon=True)
    assert res.stdout.strip() == f"RAN {ARM}", res.stderr


@posix_only
def test_intel_mac_with_only_the_arm_binary_gets_a_clear_message(tmp_path):
    res = _start(tmp_path, "x86_64", ARM)
    assert res.returncode == 1
    assert "RAN" not in res.stdout
    assert "Apple Silicon" in res.stderr and "Intel" in res.stderr
    assert "first-install.command" in res.stderr  # the way out: download or build


# ── the package-manager rule ─────────────────────────────────────────────


def _choose(tmp_path: Path, lockfiles: tuple[str, ...], tools: tuple[str, ...]
            ) -> subprocess.CompletedProcess[str]:
    project = tmp_path / "launcher"
    project.mkdir()
    for name in lockfiles:
        (project / name).write_text("{}\n", encoding="utf-8")
    shims = tmp_path / "bin"
    shims.mkdir()
    for tool in tools:
        _write_exec(shims / tool, "exit 0\n")
    lib = REPO_ROOT / "scripts" / "lib" / "js-package-manager.sh"
    # PATH is replaced inside bash: only the shims are visible to the rule.
    return subprocess.run(
        ["bash", "-c", f'. "{lib.as_posix()}"; cd "{shims.as_posix()}" && PATH="$PWD"; '
                       f'launcher_js_package_manager "{project.as_posix()}"'],
        capture_output=True, text=True, timeout=60)


@pytest.mark.skipif(_BASH is None, reason="no bash on PATH")
@pytest.mark.parametrize("lockfiles,tools,want", [
    (("package-lock.json",), ("pnpm", "npm"), "npm"),  # the repo, with pnpm on PATH
    (("pnpm-lock.yaml",), ("pnpm", "npm"), "pnpm"),
    (("pnpm-lock.yaml",), ("npm",), "npm"),
    # An earlier pnpm build left its git-ignored lockfile beside ours.
    (("package-lock.json", "pnpm-lock.yaml"), ("pnpm", "npm"), "npm"),
    ((), ("pnpm", "npm"), "npm"),
])
def test_the_lockfile_picks_the_package_manager(tmp_path, lockfiles, tools, want):
    res = _choose(tmp_path, lockfiles, tools)
    assert (res.returncode, res.stdout.strip()) == (0, want), res.stderr


@pytest.mark.skipif(_BASH is None, reason="no bash on PATH")
def test_no_usable_package_manager_names_what_is_missing(tmp_path):
    res = _choose(tmp_path, ("package-lock.json",), ("pnpm",))
    assert res.returncode == 1 and res.stdout == ""
    assert "npm is not on PATH" in res.stderr


def _build_shims(tmp_path: Path, launcher: Path) -> tuple[Path, Path]:
    """npm / pnpm / npx that only log their argv; `npx tauri build` leaves a
    launcher binary where the real one lands."""
    shims, calls = tmp_path / "shims", tmp_path / "calls.log"
    calls.write_text("", encoding="utf-8")
    _write_exec(shims / "node", "echo v20.0.0\n")
    _write_exec(shims / "npm", f'echo "npm $*" >> "{calls}"\n')
    _write_exec(shims / "pnpm", f'echo "pnpm $*" >> "{calls}"\nexit 1\n')
    built = launcher / "src-tauri" / "target" / "release" / "vct-launcher"
    seed = _launcher(tmp_path, "seed-launcher")
    _write_exec(shims / "npx", f'echo "npx $*" >> "{calls}"\n'
                               f'mkdir -p "{built.parent}" && cp "{seed}" "{built}"\n')
    return shims, calls


@posix_only
def test_build_bundled_launcher_uses_npm_when_pnpm_is_on_path(tmp_path):
    root = tmp_path / "root"
    shutil.copytree(REPO_ROOT / "scripts" / "lib", root / "scripts" / "lib")
    shutil.copy2(REPO_ROOT / "scripts" / "build-bundled-launcher.sh", root / "scripts")
    launcher = root / "launcher"
    launcher.mkdir()
    (launcher / "package-lock.json").write_text("{}\n", encoding="utf-8")
    shims, calls = _build_shims(tmp_path, launcher)
    _mac_shims(shims, "x86_64")
    res = subprocess.run(["bash", str(root / "scripts" / "build-bundled-launcher.sh")],
                         capture_output=True, text=True, timeout=60,
                         env=_env(tmp_path, shims))
    # The shim frontend build writes no assets: the script stops right after.
    assert "launcher/build/ is empty" in res.stderr, res.stdout + res.stderr
    assert calls.read_text().splitlines() == ["npm ci", "npm run build"]
    assert "target arch: macos-x64" in res.stdout


@posix_only
def test_first_install_builds_with_npm_on_an_intel_mac(tmp_path):
    """The whole post-install helper on an Intel Mac whose clone holds only
    the arm64 binary: not picked, no prebuilt reachable -> built from source
    with npm, never pnpm, and staged into macos-x64/."""
    root = tmp_path / "root"
    shutil.copytree(REPO_ROOT / "scripts", root / "scripts")
    shutil.copytree(REPO_ROOT / "vco_lib", root / "vco_lib",
                    ignore=shutil.ignore_patterns("__pycache__"))
    launcher = root / "launcher"
    _launcher(root, ARM)
    (launcher / "package-lock.json").write_text("{}\n", encoding="utf-8")
    shims, calls = _build_shims(tmp_path, launcher)
    _mac_shims(shims, "x86_64")
    for tool in ("curl", "wget", "brew", "sudo"):  # no network, no installs
        _write_exec(shims / tool, "exit 1\n")
    res = subprocess.run(
        ["bash", str(root / "scripts" / "post-install-launcher.sh"), str(root),
         "--yes", "--no-auto-launch"],
        capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
        env=_env(tmp_path, shims))
    out = res.stdout + res.stderr
    assert res.returncode == 0, out
    assert calls.read_text().splitlines() == [
        "npm ci", "npx tauri build --no-bundle"], out
    assert (root / X64).is_file(), out
    assert f"Selected {root / ARM}" not in out


def test_first_install_bat_applies_the_same_lockfile_rule():
    """cmd cannot source the shell rule; its copy MUST MATCH
    scripts/lib/js-package-manager.sh (cmd does not run on the Linux CI)."""
    text = (REPO_ROOT / "first-install.bat").read_text(encoding="utf-8")
    block = text[text.index("\n:node_install_done\n"):text.index("\nREM Re-probe.\n")]
    assert "npm install -g pnpm" not in block
    assert ('if exist pnpm-lock.yaml if not exist package-lock.json '
            'where /q pnpm && set "JS_PM=pnpm"') in block
    assert "call npm ci" in block
