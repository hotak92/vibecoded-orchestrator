# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""F-8 — resolver triplet must handle CORRUPT hub-discovery inputs identically.

Three resolver clients discover the launcher hub from the SAME inputs
(``$VCT_HUB_PORT`` / ``$VCT_HUB_TOKEN`` env, ``<state>/hub.port`` /
``hub.token`` files):

  * Python — ``vco_lib/project_config.py::_discover_hub``
  * Bash   — ``templates/scripts/vct_project_config.sh`` (``hub_port`` / ``hub_token``)
  * PowerShell — ``templates/scripts/vct_project_config.ps1`` (``Get-HubPort`` / ``Get-HubToken``)

Before F-8, the three DIVERGED on corrupt inputs (finding
``.claude/context/reviews/v0273-fable-review/findings/F-findings.md`` §F-8):
a garbage ``hub.port`` was used verbatim by bash (→ malformed URL),
validated-and-defaulted by ps1, and RAISED by python; a non-integer
``$VCT_HUB_PORT`` threw an UNCAUGHT terminating error in ps1 that took the
Windows hook host down. This file pins the ONE unified contract:

  CONTRACT
  --------
  * corrupt PORT (non-integer ``$VCT_HUB_PORT``, non-integer ``hub.port``
    file, or unreadable ``hub.port``) → warn to stderr + fall through to
    the default port (7700). NEVER crash. NEVER emit a garbage/partial
    resolution.
  * unreadable / absent ``hub.token`` → warn (unreadable case) + treat as
    "no token" → the hub is genuinely unreachable (the token has no sane
    default). NEVER crash with a raw traceback.

The SAME synthetic corrupt-input fixtures are driven through all three
implementations so a future divergence in any one of them fails here.
The ps1 subset gates on a PowerShell runtime being on PATH (mirrors
``tests/test_resolver_schema_version_warning.py``). All fixtures are
synthetic — no project-identifying strings, no real secrets.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from tests.common.pwsh import PWSH_BASE_FLAGS
from tests.common.resolver_library import resolver_library
from tests.common.unreadable import unreadable


REPO_ROOT = Path(__file__).resolve().parent.parent
BASH_CLIENT = REPO_ROOT / "templates" / "scripts" / "vct_project_config.sh"
PS1_CLIENT = REPO_ROOT / "templates" / "scripts" / "vct_project_config.ps1"

# Prefer pwsh (cross-platform PowerShell Core); fall back to
# powershell.exe (Windows in-box PS 5.1) when only that is available.
_PWSH = shutil.which("pwsh") or shutil.which("powershell")

# Synthetic corrupt-input values shared by all three implementations.
GARBAGE_PORT = "77O0"          # letter O, not zero — partial/typo write.
NON_NUMERIC_PORT = "not-a-port"
VALID_PORT = "7700"

# The port a corrupt resolution MUST fall through to.
DEFAULT_PORT = "7700"

# stderr warning-kind tokens the three implementations agree on. Each
# implementation prints its own line, but every line contains the kind so
# a test can assert the SAME kind fired for the SAME corrupt input.
KIND_PORT_INVALID = "hub_port_invalid"
KIND_PORT_UNREADABLE = "hub_port_unreadable"
KIND_TOKEN_UNREADABLE = "hub_token_unreadable"


# v0.2.97 (owner ruling 2026-09-24): an INVALID `VCT_HUB_PORT` warns and
# falls through to `hub.port` — the file names the running hub — before the
# default. A valid port is an integer in 1..65535, for env and file alike.
FILE_PORT = "7811"
OUT_OF_RANGE_PORTS = ("0", "70000")


def _fresh_state_dir() -> str:
    return tempfile.mkdtemp(prefix="vct-corrupt-test-")


def _bash_library() -> str:
    """Return a path to the bash client with its final ``main "$@"``
    invocation stripped, so we can source the discovery helpers without
    triggering the CLI entry-point (mirrors the established pattern in
    ``templates/scripts/test_vct_project_config_rate_limit.sh``)."""
    src = BASH_CLIENT.read_text(encoding="utf-8")
    lines = [ln for ln in src.splitlines() if ln.strip() != 'main "$@"']
    return resolver_library("\n".join(lines) + "\n")


def _ps1_library() -> str:
    """Return a path to the ps1 client with (a) the top
    ``[CmdletBinding()] param(...)`` block removed — so dot-sourcing does
    not demand the Mandatory ``-Project`` argument — and (b) the bottom
    ``# ── Main`` block removed — so no hub-dependent resolve flow runs.
    The discovery functions (``Get-HubPort`` / ``Get-HubToken``) and their
    ``Emit-Warning`` dependency are all defined between those boundaries."""
    src = PS1_CLIENT.read_text(encoding="utf-8")
    # Strip the CmdletBinding/param block: from `[CmdletBinding` up to and
    # including the closing `)` on its own line (the block ends at line 44
    # `)` at base). Match conservatively by finding the param-close.
    cb_idx = src.find("[CmdletBinding")
    if cb_idx != -1:
        # The param() block closes with a line that is exactly ")".
        after = src.find("\n)\n", cb_idx)
        if after != -1:
            src = src[:cb_idx] + src[after + len("\n)\n"):]
    marker = "# ── Main"
    idx = src.find(marker)
    body = src[:idx] if idx != -1 else src
    fd, path = tempfile.mkstemp(prefix="vct-cfg-lib-", suffix=".ps1")
    os.close(fd)
    # Preserve the UTF-8 BOM the original ships with (BOM discipline).
    Path(path).write_text("﻿" + body, encoding="utf-8")
    return path


# ─── Bash driver ────────────────────────────────────────────────────────
#
# We source the library portion and call `hub_port` / `hub_token` directly
# rather than the full resolve flow — that isolates the discovery contract
# from any hub round-trip and keeps the test hermetic (no listener needed).


def _run_bash_fn(
    fn: str,
    *,
    env_extra: dict[str, str],
    state_dir: str,
    before: str = "",
) -> subprocess.CompletedProcess[str]:
    """Source the bash client library and invoke ``fn`` (``hub_port`` or
    ``hub_token``). Returns the CompletedProcess (stdout = fn's stdout,
    stderr = any warning). Never raises for a non-zero rc — the caller
    asserts on it."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": "/tmp",
        "VCT_STATE_DIR": state_dir,
        # Route the rate-limit warn-state file into the tempdir so we don't
        # pollute $HOME/.vct/cache, and force every warning through (no
        # 5-min suppression) so the test observes it deterministically.
        "VCO_HOOK_DEBUG": "1",
    }
    env.update(env_extra)
    lib = _bash_library()
    try:
        snippet = f'source "{lib}"; {before}{fn}'
        return subprocess.run(
            ["bash", "-c", snippet],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
    finally:
        try:
            os.unlink(lib)
        except OSError:
            pass


def _skip_if_bash_reads(path: Path) -> None:
    """Git Bash of an administrator (every Windows CI runner) can read a file
    that refuses Python. The failed read itself is tested on every system by
    ``test_bash_a_file_that_passes_the_access_check_but_cannot_be_read``."""
    if os.name == "nt" and subprocess.run(["bash", "-c", 'cat -- "$1"', "_", str(path)],
                                          capture_output=True, timeout=60).returncode == 0:
        raise unittest.SkipTest("this account's Git Bash reads past the refusal")


class BashCorruptDiscoveryTest(unittest.TestCase):
    def test_bash_garbage_port_file_warns_and_defaults(self) -> None:
        state = _fresh_state_dir()
        (Path(state) / "hub.port").write_text(GARBAGE_PORT, encoding="utf-8")
        r = _run_bash_fn("hub_port", env_extra={}, state_dir=state)
        self.assertEqual(r.returncode, 0, f"stderr={r.stderr!r}")
        self.assertEqual(r.stdout.strip(), DEFAULT_PORT,
                         f"garbage port must default; stdout={r.stdout!r}")
        self.assertIn(KIND_PORT_INVALID, r.stderr, r.stderr)

    def test_bash_non_integer_env_port_warns_and_defaults(self) -> None:
        state = _fresh_state_dir()
        r = _run_bash_fn(
            "hub_port",
            env_extra={"VCT_HUB_PORT": NON_NUMERIC_PORT},
            state_dir=state,
        )
        self.assertEqual(r.returncode, 0, f"stderr={r.stderr!r}")
        self.assertEqual(r.stdout.strip(), DEFAULT_PORT, r.stdout)
        self.assertIn(KIND_PORT_INVALID, r.stderr, r.stderr)

    def test_bash_valid_env_port_no_warning(self) -> None:
        state = _fresh_state_dir()
        r = _run_bash_fn(
            "hub_port",
            env_extra={"VCT_HUB_PORT": VALID_PORT},
            state_dir=state,
        )
        self.assertEqual(r.returncode, 0, f"stderr={r.stderr!r}")
        self.assertEqual(r.stdout.strip(), VALID_PORT, r.stdout)
        self.assertNotIn(KIND_PORT_INVALID, r.stderr, r.stderr)

    def test_bash_invalid_env_port_falls_through_to_the_file(self) -> None:
        state = _fresh_state_dir()
        (Path(state) / "hub.port").write_text(FILE_PORT, encoding="utf-8")
        r = _run_bash_fn(
            "hub_port", env_extra={"VCT_HUB_PORT": NON_NUMERIC_PORT}, state_dir=state
        )
        self.assertEqual(r.returncode, 0, f"stderr={r.stderr!r}")
        self.assertEqual(r.stdout.strip(), FILE_PORT, r.stdout)
        self.assertIn(KIND_PORT_INVALID, r.stderr, r.stderr)

    def test_bash_out_of_range_ports_are_invalid(self) -> None:
        for bad in OUT_OF_RANGE_PORTS:
            with self.subTest(bad=bad):
                state = _fresh_state_dir()
                (Path(state) / "hub.port").write_text(bad, encoding="utf-8")
                r = _run_bash_fn(
                    "hub_port", env_extra={"VCT_HUB_PORT": bad}, state_dir=state
                )
                self.assertEqual(r.stdout.strip(), DEFAULT_PORT, r.stdout)
                self.assertIn(KIND_PORT_INVALID, r.stderr, r.stderr)

    def test_bash_unreadable_port_warns_and_defaults(self) -> None:
        state = _fresh_state_dir()
        pf = Path(state) / "hub.port"
        pf.write_text(VALID_PORT, encoding="utf-8")
        with unreadable(pf):
            _skip_if_bash_reads(pf)
            r = _run_bash_fn("hub_port", env_extra={}, state_dir=state)
        self.assertEqual(r.returncode, 0, f"stderr={r.stderr!r}")
        self.assertEqual(r.stdout.strip(), DEFAULT_PORT, r.stdout)
        self.assertIn(KIND_PORT_UNREADABLE, r.stderr, r.stderr)

    def test_bash_unreadable_token_warns_and_empty(self) -> None:
        state = _fresh_state_dir()
        tf = Path(state) / "hub.token"
        tf.write_text("some-token", encoding="utf-8")
        with unreadable(tf):
            _skip_if_bash_reads(tf)
            r = _run_bash_fn("hub_token", env_extra={}, state_dir=state)
        self.assertEqual(r.returncode, 0, f"stderr={r.stderr!r}")
        self.assertEqual(r.stdout.strip(), "",
                         f"unreadable token must be empty; stdout={r.stdout!r}")
        self.assertIn(KIND_TOKEN_UNREADABLE, r.stderr, r.stderr)

    def test_bash_a_file_that_passes_the_access_check_but_cannot_be_read(self) -> None:
        """Windows: another program holds the file. ``-r`` says yes, the read
        fails; both were taken for an empty file, without a word."""
        broken = 'cat() { return 1; }; tr() { [ -t 0 ] || command cat >/dev/null; }; '
        for fn, name, kind, answer in (("hub_port", "hub.port", KIND_PORT_UNREADABLE, DEFAULT_PORT),
                                       ("hub_token", "hub.token", KIND_TOKEN_UNREADABLE, "")):
            with self.subTest(fn):
                state = _fresh_state_dir()
                (Path(state) / name).write_text("7811", encoding="utf-8")
                r = _run_bash_fn(fn, env_extra={}, state_dir=state, before=broken)
                self.assertEqual((r.returncode, r.stdout.strip()), (0, answer), r.stderr)
                self.assertIn(kind, r.stderr)


# ─── PowerShell driver ──────────────────────────────────────────────────


@unittest.skipIf(
    _PWSH is None,
    "no PowerShell runtime on PATH (pwsh / powershell.exe). PS1 "
    "corrupt-discovery tests skipped — install PowerShell Core 7+ to "
    "exercise this matrix on non-Windows hosts.",
)
class PowerShellCorruptDiscoveryTest(unittest.TestCase):
    def _run_ps1_fn(
        self,
        fn: str,
        *,
        env_extra: dict[str, str],
        state_dir: str,
    ) -> subprocess.CompletedProcess[str]:
        """Dot-source the ps1 client and invoke ``fn`` (``Get-HubPort`` /
        ``Get-HubToken``). Returns the CompletedProcess."""
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": "/tmp",
            "VCT_STATE_DIR": state_dir,
            "VCO_HOOK_DEBUG": "1",
        }
        env.update(env_extra)
        # This class is @skipIf(_PWSH is None), so _PWSH is a str here.
        assert _PWSH is not None
        # Dot-source the library portion (Main block stripped) then call
        # the discovery function directly — no hub round-trip needed.
        lib = _ps1_library()
        try:
            cmd = f'. "{lib}"; {fn}'
            return subprocess.run(
                [_PWSH, *PWSH_BASE_FLAGS, "-NonInteractive", "-Command", cmd],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
        finally:
            try:
                os.unlink(lib)
            except OSError:
                pass

    def test_ps1_garbage_port_file_warns_and_defaults(self) -> None:
        state = _fresh_state_dir()
        (Path(state) / "hub.port").write_text(GARBAGE_PORT, encoding="utf-8")
        r = self._run_ps1_fn("Get-HubPort", env_extra={}, state_dir=state)
        self.assertEqual(r.returncode, 0, f"stderr={r.stderr!r}")
        self.assertIn(DEFAULT_PORT, r.stdout, f"stdout={r.stdout!r}")
        self.assertIn(KIND_PORT_INVALID, r.stderr, r.stderr)

    def test_ps1_non_integer_env_port_warns_no_throw(self) -> None:
        # The pre-F-8 bug: `[int]$Env:VCT_HUB_PORT` on a non-numeric value
        # threw a TERMINATING error. Post-fix it must warn + default and
        # exit 0 (no unhandled exception).
        state = _fresh_state_dir()
        r = self._run_ps1_fn(
            "Get-HubPort",
            env_extra={"VCT_HUB_PORT": NON_NUMERIC_PORT},
            state_dir=state,
        )
        self.assertEqual(r.returncode, 0,
                         f"ps1 must not throw on non-int env port; "
                         f"stderr={r.stderr!r}")
        self.assertIn(DEFAULT_PORT, r.stdout, r.stdout)
        self.assertIn(KIND_PORT_INVALID, r.stderr, r.stderr)

    def test_ps1_valid_env_port_no_warning(self) -> None:
        state = _fresh_state_dir()
        r = self._run_ps1_fn(
            "Get-HubPort",
            env_extra={"VCT_HUB_PORT": VALID_PORT},
            state_dir=state,
        )
        self.assertEqual(r.returncode, 0, f"stderr={r.stderr!r}")
        self.assertIn(VALID_PORT, r.stdout, r.stdout)
        self.assertNotIn(KIND_PORT_INVALID, r.stderr, r.stderr)

    def test_ps1_invalid_env_port_falls_through_to_the_file(self) -> None:
        state = _fresh_state_dir()
        (Path(state) / "hub.port").write_text(FILE_PORT, encoding="utf-8")
        r = self._run_ps1_fn(
            "Get-HubPort", env_extra={"VCT_HUB_PORT": NON_NUMERIC_PORT}, state_dir=state
        )
        self.assertEqual(r.returncode, 0, f"stderr={r.stderr!r}")
        self.assertEqual(r.stdout.strip(), FILE_PORT, r.stdout)
        self.assertIn(KIND_PORT_INVALID, r.stderr, r.stderr)

    def test_ps1_out_of_range_ports_are_invalid(self) -> None:
        for bad in OUT_OF_RANGE_PORTS:
            with self.subTest(bad=bad):
                state = _fresh_state_dir()
                (Path(state) / "hub.port").write_text(bad, encoding="utf-8")
                r = self._run_ps1_fn(
                    "Get-HubPort", env_extra={"VCT_HUB_PORT": bad}, state_dir=state
                )
                self.assertEqual(r.stdout.strip(), DEFAULT_PORT, r.stdout)
                self.assertIn(KIND_PORT_INVALID, r.stderr, r.stderr)

    def test_ps1_unreadable_token_warns_no_throw(self) -> None:
        state = _fresh_state_dir()
        tf = Path(state) / "hub.token"
        tf.write_text("some-token", encoding="utf-8")
        with unreadable(tf):
            r = self._run_ps1_fn("Get-HubToken", env_extra={}, state_dir=state)
        self.assertEqual(r.returncode, 0,
                         f"ps1 must not throw on unreadable token; "
                         f"stderr={r.stderr!r}")
        self.assertIn(KIND_TOKEN_UNREADABLE, r.stderr, r.stderr)


# ─── Python driver ──────────────────────────────────────────────────────


class PythonCorruptDiscoveryTest(unittest.TestCase):
    """Drives ``vco_lib/project_config.py::_discover_hub`` directly against
    the SAME corrupt fixtures, asserting warn+default on port and
    warn+HubUnreachable on token (never a raw OSError/ValueError)."""

    def setUp(self) -> None:
        from vco_lib import project_config

        self.pc = project_config
        self.state = _fresh_state_dir()
        self.pc._test_clear_cache()
        # Point vct_root_dir at our tempdir so file reads hit the fixtures.
        self._patch = mock.patch.object(
            self.pc, "vct_root_dir", return_value=Path(self.state)
        )
        self._patch.start()
        # Clear any ambient hub env so the file branch is exercised.
        self._env_patch = mock.patch.dict(
            os.environ, {}, clear=False
        )
        self._env_patch.start()
        os.environ.pop("VCT_HUB_PORT", None)
        os.environ.pop("VCT_HUB_TOKEN", None)

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._patch.stop()
        self.pc._test_clear_cache()

    def _capture_discover(self) -> tuple[int | None, Exception | None, str]:
        """Run _discover_hub, capturing stderr.

        Returns ``(port, exc, stderr)``: on success ``port`` is the resolved
        port and ``exc`` is None; on failure ``port`` is None and ``exc`` is
        the raised exception. Exactly one of ``port`` / ``exc`` is set."""
        captured: list[str] = []
        with mock.patch.object(
            self.pc.sys.stderr, "write",
            side_effect=lambda s: captured.append(s),
        ):
            try:
                port, _token = self.pc._discover_hub()
                return port, None, "".join(captured)
            except Exception as exc:  # noqa: BLE001 — test asserts the type
                return None, exc, "".join(captured)

    def test_py_garbage_port_file_warns_and_defaults(self) -> None:
        (Path(self.state) / "hub.port").write_text(GARBAGE_PORT, encoding="utf-8")
        (Path(self.state) / "hub.token").write_text("t", encoding="utf-8")
        port, exc, stderr = self._capture_discover()
        self.assertIsNone(exc, f"garbage port must NOT raise; got {exc!r}")
        self.assertEqual(port, int(DEFAULT_PORT), port)
        self.assertIn(KIND_PORT_INVALID, stderr, stderr)

    def test_py_non_integer_env_port_warns_and_defaults(self) -> None:
        os.environ["VCT_HUB_PORT"] = NON_NUMERIC_PORT
        (Path(self.state) / "hub.token").write_text("t", encoding="utf-8")
        port, exc, stderr = self._capture_discover()
        self.assertIsNone(exc, f"non-int env port must NOT raise; got {exc!r}")
        self.assertEqual(port, int(DEFAULT_PORT), port)
        self.assertIn(KIND_PORT_INVALID, stderr, stderr)

    def test_py_valid_env_port_no_warning(self) -> None:
        os.environ["VCT_HUB_PORT"] = VALID_PORT
        (Path(self.state) / "hub.token").write_text("t", encoding="utf-8")
        port, exc, stderr = self._capture_discover()
        self.assertIsNone(exc, exc)
        self.assertEqual(port, int(VALID_PORT), port)
        self.assertNotIn(KIND_PORT_INVALID, stderr, stderr)

    def test_py_invalid_env_port_falls_through_to_the_file(self) -> None:
        os.environ["VCT_HUB_PORT"] = NON_NUMERIC_PORT
        (Path(self.state) / "hub.port").write_text(FILE_PORT, encoding="utf-8")
        (Path(self.state) / "hub.token").write_text("t", encoding="utf-8")
        port, exc, stderr = self._capture_discover()
        self.assertIsNone(exc, exc)
        self.assertEqual(port, int(FILE_PORT), port)
        self.assertIn(KIND_PORT_INVALID, stderr, stderr)

    def test_py_out_of_range_ports_are_invalid(self) -> None:
        (Path(self.state) / "hub.token").write_text("t", encoding="utf-8")
        for bad in OUT_OF_RANGE_PORTS:
            with self.subTest(bad=bad):
                self.pc._test_clear_cache()
                with mock.patch.object(self.pc, "_discovery_warned_kinds", set()):
                    os.environ["VCT_HUB_PORT"] = bad
                    (Path(self.state) / "hub.port").write_text(bad, encoding="utf-8")
                    port, exc, stderr = self._capture_discover()
                self.assertIsNone(exc, exc)
                self.assertEqual(port, int(DEFAULT_PORT), port)
                self.assertIn(KIND_PORT_INVALID, stderr, stderr)

    def test_py_unreadable_port_warns_and_defaults(self) -> None:
        pf = Path(self.state) / "hub.port"
        pf.write_text(VALID_PORT, encoding="utf-8")
        (Path(self.state) / "hub.token").write_text("t", encoding="utf-8")
        with unreadable(pf):
            port, exc, stderr = self._capture_discover()
        self.assertIsNone(exc, f"unreadable port must NOT raise; got {exc!r}")
        self.assertEqual(port, int(DEFAULT_PORT), port)
        self.assertIn(KIND_PORT_UNREADABLE, stderr, stderr)

    def test_py_unreadable_token_warns_and_hubunreachable(self) -> None:
        (Path(self.state) / "hub.port").write_text(VALID_PORT, encoding="utf-8")
        tf = Path(self.state) / "hub.token"
        tf.write_text("some-token", encoding="utf-8")
        with unreadable(tf):
            port, exc, stderr = self._capture_discover()
        # Token has no default → HubUnreachable (the caller's env-fallback
        # path), NOT a raw OSError, and the warning kind matches sh/ps1.
        self.assertIsNone(port, f"expected raise, got port={port!r}")
        self.assertIsInstance(exc, self.pc.HubUnreachable, repr(exc))
        self.assertIn(KIND_TOKEN_UNREADABLE, stderr, stderr)


# ─── v0.2.76 Part 4: per-project token preference (triplet parity) ──────
#
# `hub_token`/`Get-HubToken`/`_project_token` must, given the SAME
# fixtures, behave identically:
#   * a readable `hub.token.<id>` present → return the SCOPED token;
#   * absent → fall back to the global `hub.token` (compat window);
#   * `VCT_HUB_TOKEN` env pinned → wins over BOTH.
# Same synthetic values across all three so a future divergence fails here.

SCOPED_PROJECT_ID = "proj-parity"
SCOPED_TOKEN = "scoped-parity-token"
GLOBAL_TOKEN = "global-parity-token"
ENV_PIN_TOKEN = "env-pinned-parity-token"


class BashProjectTokenParityTest(unittest.TestCase):
    def _seed(self, state: str, *, scoped: bool) -> None:
        (Path(state) / "hub.token").write_text(GLOBAL_TOKEN, encoding="utf-8")
        if scoped:
            (Path(state) / f"hub.token.{SCOPED_PROJECT_ID}").write_text(
                SCOPED_TOKEN, encoding="utf-8"
            )

    def test_bash_prefers_scoped_token(self) -> None:
        state = _fresh_state_dir()
        self._seed(state, scoped=True)
        r = _run_bash_fn(
            f"hub_token {SCOPED_PROJECT_ID}", env_extra={}, state_dir=state
        )
        self.assertEqual(r.returncode, 0, f"stderr={r.stderr!r}")
        self.assertEqual(r.stdout.strip(), SCOPED_TOKEN, r.stdout)

    def test_bash_falls_back_to_global_when_scoped_absent(self) -> None:
        state = _fresh_state_dir()
        self._seed(state, scoped=False)
        r = _run_bash_fn(
            f"hub_token {SCOPED_PROJECT_ID}", env_extra={}, state_dir=state
        )
        self.assertEqual(r.returncode, 0, f"stderr={r.stderr!r}")
        self.assertEqual(r.stdout.strip(), GLOBAL_TOKEN, r.stdout)

    def test_bash_no_project_arg_uses_global(self) -> None:
        # by-path path: hub_token called with NO project id → global.
        state = _fresh_state_dir()
        self._seed(state, scoped=True)
        r = _run_bash_fn("hub_token", env_extra={}, state_dir=state)
        self.assertEqual(r.returncode, 0, f"stderr={r.stderr!r}")
        self.assertEqual(r.stdout.strip(), GLOBAL_TOKEN, r.stdout)

    def test_bash_env_pin_wins_over_scoped(self) -> None:
        state = _fresh_state_dir()
        self._seed(state, scoped=True)
        r = _run_bash_fn(
            f"hub_token {SCOPED_PROJECT_ID}",
            env_extra={"VCT_HUB_TOKEN": ENV_PIN_TOKEN},
            state_dir=state,
        )
        self.assertEqual(r.returncode, 0, f"stderr={r.stderr!r}")
        self.assertEqual(r.stdout.strip(), ENV_PIN_TOKEN, r.stdout)


@unittest.skipIf(
    _PWSH is None,
    "no PowerShell runtime on PATH (pwsh / powershell.exe).",
)
class PowerShellProjectTokenParityTest(unittest.TestCase):
    def _seed(self, state: str, *, scoped: bool) -> None:
        (Path(state) / "hub.token").write_text(GLOBAL_TOKEN, encoding="utf-8")
        if scoped:
            (Path(state) / f"hub.token.{SCOPED_PROJECT_ID}").write_text(
                SCOPED_TOKEN, encoding="utf-8"
            )

    def _run(self, fn: str, *, env_extra: dict[str, str], state_dir: str):
        # Reuse the ps1 driver from PowerShellCorruptDiscoveryTest.
        return PowerShellCorruptDiscoveryTest._run_ps1_fn(
            PowerShellCorruptDiscoveryTest(), fn, env_extra=env_extra, state_dir=state_dir
        )

    def test_ps1_prefers_scoped_token(self) -> None:
        state = _fresh_state_dir()
        self._seed(state, scoped=True)
        r = self._run(
            f"Get-HubToken -ProjectId {SCOPED_PROJECT_ID}",
            env_extra={},
            state_dir=state,
        )
        self.assertEqual(r.returncode, 0, f"stderr={r.stderr!r}")
        self.assertIn(SCOPED_TOKEN, r.stdout, r.stdout)
        self.assertNotIn(GLOBAL_TOKEN, r.stdout, r.stdout)

    def test_ps1_falls_back_to_global_when_scoped_absent(self) -> None:
        state = _fresh_state_dir()
        self._seed(state, scoped=False)
        r = self._run(
            f"Get-HubToken -ProjectId {SCOPED_PROJECT_ID}",
            env_extra={},
            state_dir=state,
        )
        self.assertEqual(r.returncode, 0, f"stderr={r.stderr!r}")
        self.assertIn(GLOBAL_TOKEN, r.stdout, r.stdout)

    def test_ps1_no_project_arg_uses_global(self) -> None:
        state = _fresh_state_dir()
        self._seed(state, scoped=True)
        r = self._run("Get-HubToken", env_extra={}, state_dir=state)
        self.assertEqual(r.returncode, 0, f"stderr={r.stderr!r}")
        self.assertIn(GLOBAL_TOKEN, r.stdout, r.stdout)
        self.assertNotIn(SCOPED_TOKEN, r.stdout, r.stdout)

    def test_ps1_env_pin_wins_over_scoped(self) -> None:
        state = _fresh_state_dir()
        self._seed(state, scoped=True)
        r = self._run(
            f"Get-HubToken -ProjectId {SCOPED_PROJECT_ID}",
            env_extra={"VCT_HUB_TOKEN": ENV_PIN_TOKEN},
            state_dir=state,
        )
        self.assertEqual(r.returncode, 0, f"stderr={r.stderr!r}")
        self.assertIn(ENV_PIN_TOKEN, r.stdout, r.stdout)


class PythonProjectTokenParityTest(unittest.TestCase):
    """`_project_token` matches the sh/ps1 preference rules."""

    def setUp(self) -> None:
        from vco_lib import project_config

        self.pc = project_config
        self.state = _fresh_state_dir()
        self.pc._test_clear_cache()
        self._patch = mock.patch.object(
            self.pc, "vct_root_dir", return_value=Path(self.state)
        )
        self._patch.start()
        self._env_patch = mock.patch.dict(
            os.environ,
            {k: v for k, v in os.environ.items() if k != "VCT_HUB_TOKEN"},
            clear=True,
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._patch.stop()
        self.pc._test_clear_cache()

    def _seed(self, *, scoped: bool) -> None:
        (Path(self.state) / "hub.token").write_text(
            GLOBAL_TOKEN, encoding="utf-8"
        )
        if scoped:
            (Path(self.state) / f"hub.token.{SCOPED_PROJECT_ID}").write_text(
                SCOPED_TOKEN, encoding="utf-8"
            )

    def test_py_prefers_scoped_token(self) -> None:
        self._seed(scoped=True)
        self.assertEqual(
            self.pc._project_token(SCOPED_PROJECT_ID, GLOBAL_TOKEN),
            SCOPED_TOKEN,
        )

    def test_py_falls_back_to_global_when_scoped_absent(self) -> None:
        self._seed(scoped=False)
        self.assertEqual(
            self.pc._project_token(SCOPED_PROJECT_ID, GLOBAL_TOKEN),
            GLOBAL_TOKEN,
        )

    def test_py_env_pin_wins_over_scoped(self) -> None:
        self._seed(scoped=True)
        with mock.patch.dict(os.environ, {"VCT_HUB_TOKEN": ENV_PIN_TOKEN}):
            # _discover_hub would return the env token as `global`; the
            # per-project file must NOT override it.
            self.assertEqual(
                self.pc._project_token(SCOPED_PROJECT_ID, ENV_PIN_TOKEN),
                ENV_PIN_TOKEN,
            )


if __name__ == "__main__":
    unittest.main()
