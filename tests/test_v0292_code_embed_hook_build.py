# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.92 BLOCKER-1 — the SessionStart bring-up hooks rebuild and report.

Drives the REAL hook scripts (``ensure-code-embed-service.sh`` and its
``.ps1`` sibling, R42: parity by writing) against a fake container runtime and
a fake compose binary, and reads the argv they actually produced. A hook that
creates the container from a stale image is the same delivery defect one layer
down from ``install.py``, so the flag has to be proven where it is emitted,
not where it is written.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from tests.common.launcher_db_fixture import make_launcher_db
from tests.common.ports import free_port
from vco_lib import service_endpoints as _se
from tests.common.pwsh import PWSH_BASE_FLAGS

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS = REPO_ROOT / "templates" / "hooks"
IS_WINDOWS = os.name == "nt"


def _assert_code_embed_build_up(case: unittest.TestCase, call: str) -> None:
    """The creating `up` names code_embed ALONE, rebuilds it, and carries
    `--no-deps` (v0.2.97 I1: its `depends_on: ollama` must never create an
    Ollama next to an adopted one) plus the gpu profile it lives in."""
    tokens = call.split()
    case.assertEqual(tokens[-1], "code_embed", call)
    for flag in ("up", "-d", "--build", "--no-deps"):
        case.assertIn(flag, tokens, call)
    case.assertIn("--profile gpu", call)




class _Fixture:
    """A fake podman + a fake compose whose argv we can read back.

    The fake runtime reports the container as MISSING until the fake compose
    "creates" it (a marker file), which is what the hook's post-``--build``
    existence check reads — so the retry arm is exercised by a compose that
    fails, not by a stub that always says "created".
    """

    def __init__(self, tmp: Path, compose_fails_on_build: bool = False):
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.bin.mkdir(parents=True, exist_ok=True)
        self.compose_log = tmp / "compose.log"
        self.runtime_log = tmp / "runtime.log"
        self.marker = tmp / "container.created"
        self.compose_dir = tmp / "compose"
        self.compose_dir.mkdir(exist_ok=True)
        # v0.2.100 (L1-F17): the hooks compose only from the ORCHESTRATOR's
        # infrastructure/ — its parent carries vct-module.json id "orchestrator".
        (tmp / "vct-module.json").write_text('{"id": "orchestrator"}\n', encoding="utf-8")
        # v0.2.97: the hook takes its probe PORT from the launcher.db
        # service_endpoints plan, so the fixture owns the rows it reads —
        # a temp state dir with a real-schema launcher.db (VCT_STATE_DIR is
        # how `vco_lib.paths.launcher_db_path` is steered; same shape as
        # tests/test_v0297_lifecycle_hooks.py's _Machine).
        self.state = tmp / "state"
        self.state.mkdir(exist_ok=True)
        self.db = self.state / "launcher.db"
        make_launcher_db(self.db)

        (self.bin / "podman").write_text(textwrap.dedent(f"""\
            #!/usr/bin/env bash
            printf '%s\\n' "$*" >> "{self.runtime_log}"
            case "$1" in
              info) exit 0 ;;
              container)
                if [ "$2" = "inspect" ]; then
                  [ -f "{self.marker}" ] || exit 1
                  echo "running"
                  exit 0
                fi ;;
              compose) exit 1 ;;
            esac
            exit 0
            """))
        # v0.2.100 (L1-F07): `--build` is dropped only on POSITIVE evidence
        # that the compose rejects the flag — the fake says so the way a real
        # compose does ("unknown flag: --build").
        fail_arm = (
            'if printf "%s\\n" "$@" | grep -q -- "--build"; then '
            'echo "Error: unknown flag: --build" >&2; exit 1; fi\n'
            if compose_fails_on_build else ""
        )
        (self.bin / "vco-fake-compose").write_text(
            "#!/usr/bin/env bash\n"
            f'printf "%s\\n" "$*" >> "{self.compose_log}"\n'
            f"{fail_arm}"
            f'touch "{self.marker}"\n'
            "exit 0\n"
        )
        for f in ("podman", "vco-fake-compose"):
            (self.bin / f).chmod(0o755)

    def env(self, port: int) -> dict:
        # The plan's code_embed row: VCO-managed + enabled (so the compose
        # gate lists it) on THIS port — the port the hook must probe.
        _se.write_rows(
            [_se.EndpointRow(service="code_embed", mode="vco_managed",
                             port=port, source="install_probe")],
            db_path=self.db,
        )
        env = dict(os.environ)
        env.update({
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "PYTHONPATH": str(REPO_ROOT),
            "VCT_COMPOSE_CMD": "vco-fake-compose",
            "VCT_COMPOSE_DIR": str(self.compose_dir),
            "VCT_CODE_EMBED_CONTAINER": "vco_code_embed_test",
            # The PLAN (the launcher.db row above) decides which port the
            # hook probes. CODE_EMBED_PORT stays exported here only as the
            # projected transport the staleness-reporter child
            # (`vco_lib.code_embed_image`) still reads — for the hook itself
            # it is a retired input (v0.2.97), and the PlanPortProbeTests
            # prove the hook ignores a value that disagrees with the row.
            "CODE_EMBED_PORT": str(port),
            "VCT_STATE_DIR": str(self.state),
            "TMPDIR": str(self.tmp),
            # Hermeticity pin (2026-09-07 CI red): the hooks resolve their
            # runtime via `python -m vco_lib.containers resolve`, probing
            # podman-then-docker INCLUDING compose availability. The fake
            # podman above answers `version`/`info` but refuses `compose`,
            # so on a machine with no podman-compose but a usable docker
            # (GitHub runners) the resolver hands the hook REAL docker —
            # `container inspect` then never sees this fixture's marker and
            # the compose-invocation accounting goes machine-dependent (CI:
            # `2 != 1 : ['up -d --build code_embed', 'up -d code_embed']`,
            # and `--build` firing for a weaviate-only outage). Pinning the
            # runtime onto the fake podman makes RUNTIME — and therefore
            # which binary answers every inspect — determined by the test.
            "VCT_CONTAINER_RUNTIME": "podman",
        })
        env.pop("VCT_DISABLE_HOOKS", None)
        env.pop("VCO_VENV_PYTHON", None)
        # The venv-resolution INPUTS the sourced helper reads; scrub so an
        # ambient launcher shell cannot steer RUN_PY at a different tree.
        env.pop("VCT_VENV", None)
        env.pop("VCT_INSTALL_ROOT", None)
        # VCT_LAUNCHER_DB_PATH would outrank VCT_STATE_DIR for the plan's
        # launcher.db — scrub so an ambient value cannot point the hook at
        # another tree's rows.
        env.pop("VCT_LAUNCHER_DB_PATH", None)
        # `CODE_EMBED_PORT` above only decides the URL while nothing OUTRANKS
        # it: `code_embed_image.service_base_url` reads
        # `CODE_EMBED_SERVICE_URL` FIRST. An ambient value therefore points
        # the hook at somebody else's service and the fixture's own
        # `_HealthService` is never probed — which is what a developer with
        # that variable exported has always seen, and what the suite-wide
        # W-CODE-EMBED pin (conftest) would make universal. v0.2.97 (lane Y):
        # `CODE_EMBED_URL` is the second URL leg, ranked before the port —
        # popping only the first name let an ambient alias steer the probe at
        # the developer's live :11440 service.
        env.pop("CODE_EMBED_SERVICE_URL", None)
        env.pop("CODE_EMBED_URL", None)
        return env

    def compose_invocations(self) -> list:
        if not self.compose_log.exists():
            return []
        return [ln for ln in self.compose_log.read_text().splitlines() if ln.strip()]

    def runtime_invocations(self) -> list:
        if not self.runtime_log.exists():
            return []
        return [ln for ln in self.runtime_log.read_text().splitlines() if ln.strip()]


@unittest.skipIf(IS_WINDOWS, "bash hook; the .ps1 sibling is covered below")
class BashHookTests(unittest.TestCase):
    def _run(self, fixture: _Fixture, port: int):
        return subprocess.run(
            ["bash", str(HOOKS / "ensure-code-embed-service.sh")],
            env=fixture.env(port), capture_output=True, text=True, timeout=180,
            cwd=str(REPO_ROOT),
        )

    def test_compose_leg_passes_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = _Fixture(Path(tmp))
            proc = self._run(fx, free_port())
            calls = fx.compose_invocations()
            self.assertTrue(calls, f"compose was never invoked:\n{proc.stdout}\n{proc.stderr}")
            _assert_code_embed_build_up(self, calls[0])
            # A successful build must NOT trigger the compatibility retry.
            self.assertEqual(len(calls), 1, calls)
            self.assertNotIn("was NOT rebuilt", proc.stdout)

    def test_a_compose_that_rejects_build_still_brings_the_service_up_and_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = _Fixture(Path(tmp), compose_fails_on_build=True)
            proc = self._run(fx, free_port())
            calls = fx.compose_invocations()
            self.assertEqual(len(calls), 2, f"{calls}\n{proc.stdout}")
            self.assertIn("--build", calls[0])
            self.assertNotIn("--build", calls[1])
            self.assertIn("was NOT rebuilt", proc.stdout)


def _hook_argv(shell: str) -> list:
    if shell == "bash":
        return ["bash", str(HOOKS / "ensure-code-embed-service.sh")]
    return [shell, *PWSH_BASE_FLAGS, "-ExecutionPolicy", "Bypass", "-File",
            str(HOOKS / "ensure-code-embed-service.ps1")]


def _hook_shells() -> list:
    ps = shutil.which("pwsh") or shutil.which("powershell")
    return ([] if IS_WINDOWS else ["bash"]) + ([ps] if ps else [])


class StartupLockTests(unittest.TestCase):
    """v0.2.113 — "Another session is starting the service" is printed exactly
    when another process holds the lock."""

    BUSY = "Another session is starting the service"

    def _run(self, fx: _Fixture, shell: str, port: int):
        env = fx.env(port)
        env["TEMP"] = str(fx.tmp)
        return subprocess.run(_hook_argv(shell), env=env, capture_output=True,
                              text=True, timeout=180, cwd=str(REPO_ROOT))

    def test_a_held_lock_stops_the_hook_and_a_left_over_file_does_not(self):
        for shell in _hook_shells():
            with self.subTest(shell=shell), tempfile.TemporaryDirectory() as tmp, \
                    _HealthService({"status": "ok"}) as svc:
                fx = _Fixture(Path(tmp))
                lock = fx.tmp / "code_embed_service.lock"
                with open(lock, "w", encoding="utf-8") as fh:
                    if not IS_WINDOWS:  # there the open handle alone refuses FileShare.None
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                    held = self._run(fx, shell, svc.port)
                self.assertIn(self.BUSY, held.stdout, held.stderr)
                free = self._run(fx, shell, svc.port)
                self.assertNotIn(self.BUSY, free.stdout, free.stderr)
                self.assertIn(f"Port {svc.port} already in use", free.stdout)

    @unittest.skipIf(IS_WINDOWS, "bash .sh leg; Windows runs the .ps1 sibling: "
                     "tests/test_v0292_code_embed_hook_build.py::"
                     "StartupLockTests::test_a_held_lock_stops_the_hook_and_a_left_over_file_does_not")
    def test_no_flock_command_is_not_another_session(self):
        """macOS ships no ``flock``: the shell answers 127."""
        with tempfile.TemporaryDirectory() as tmp:
            fx = _Fixture(Path(tmp))
            missing = fx.bin / "flock"
            missing.write_text("#!/usr/bin/env bash\nexit 127\n", encoding="utf-8")
            missing.chmod(0o755)
            proc = self._run(fx, "bash", free_port())
            self.assertNotIn(self.BUSY, proc.stdout)
            self.assertTrue(fx.compose_invocations(), proc.stdout + proc.stderr)

    @unittest.skipIf(IS_WINDOWS, "bash .sh leg; Windows runs the .ps1 sibling: "
                     "tests/test_v0292_code_embed_hook_build.py::"
                     "StartupLockTests::test_a_held_lock_stops_the_hook_and_a_left_over_file_does_not")
    def test_a_restarted_containers_monitor_does_not_keep_the_lock(self):
        import fcntl

        with tempfile.TemporaryDirectory() as tmp:
            fx = _Fixture(Path(tmp))
            fx.marker.touch()  # "running", and nothing answers on the port
            podman = fx.bin / "podman"
            podman.write_text(podman.read_text(encoding="utf-8").replace(
                "  compose) exit 1 ;;", "  restart) sleep 8 & exit 0 ;;\n  compose) exit 1 ;;"),
                encoding="utf-8")
            proc = self._run(fx, "bash", free_port())
            self.assertIn("restarting", proc.stdout, proc.stderr)
            with open(fx.tmp / "code_embed_service.lock", "w", encoding="utf-8") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


#: The plan's code_embed port for the port-provenance tests is whatever free
#: port the OS hands the fake health service (port 0): a fixed port collided
#: with a concurrent suite run ("Address already in use").

#: The retired env input's decoy value: port 9 (discard) is unroutable
#: locally — nothing ever answers there, so a hook that still read
#: CODE_EMBED_PORT would probe a CLOSED port and fall through to compose.
RETIRED_ENV_DECOY_PORT = 9


@unittest.skipIf(IS_WINDOWS, "bash hook; the .ps1 sibling is covered below")
class BashPlanPortProbeTests(unittest.TestCase):
    """v0.2.97 — the hook probes the launcher.db plan's port, never env.

    The plan (a code_embed row on a free port, VCO-managed + enabled) says
    one port; env CODE_EMBED_PORT says another (unroutable). The container
    is missing, and a fake health service answers on the PLAN's port — so
    "Port <that port> already in use" proves which port was probed, and no compose
    invocation proves the hook stopped there.
    """

    def test_the_probe_uses_the_plans_port_not_env_code_embed_port(self):
        with tempfile.TemporaryDirectory() as tmp, \
                _HealthService({"status": "ok"}) as svc:
            plan_row_port = svc.port
            fx = _Fixture(Path(tmp))
            env = fx.env(plan_row_port)
            env["CODE_EMBED_PORT"] = str(RETIRED_ENV_DECOY_PORT)
            proc = subprocess.run(
                ["bash", str(HOOKS / "ensure-code-embed-service.sh")],
                env=env, capture_output=True, text=True, timeout=180,
                cwd=str(REPO_ROOT),
            )
            self.assertIn(f"Port {plan_row_port} already in use", proc.stdout,
                          proc.stdout + proc.stderr)
            self.assertEqual(fx.compose_invocations(), [],
                             "the plan's port answered - compose must not run")


@unittest.skipUnless(shutil.which("pwsh") or shutil.which("powershell"),
                     "PowerShell not available")
class PowerShellPlanPortProbeTests(unittest.TestCase):
    """R42 + v0.2.97 — the .ps1 port provenance is proven by RUNNING it."""

    @property
    def shell(self):
        return shutil.which("pwsh") or shutil.which("powershell")

    def test_the_probe_uses_the_plans_port_not_env_code_embed_port(self):
        with tempfile.TemporaryDirectory() as tmp, \
                _HealthService({"status": "ok"}) as svc:
            plan_row_port = svc.port
            fx = _Fixture(Path(tmp))
            env = fx.env(plan_row_port)
            env["CODE_EMBED_PORT"] = str(RETIRED_ENV_DECOY_PORT)
            env["TEMP"] = str(fx.tmp)
            proc = subprocess.run(
                [self.shell, *PWSH_BASE_FLAGS, "-ExecutionPolicy", "Bypass",
                 "-File", str(HOOKS / "ensure-code-embed-service.ps1")],
                env=env, capture_output=True, text=True, timeout=180,
                cwd=str(REPO_ROOT),
            )
            self.assertIn(f"Port {plan_row_port} already in use", proc.stdout,
                          proc.stdout + proc.stderr)
            self.assertEqual(fx.compose_invocations(), [],
                             "the plan's port answered - compose must not run")


def _plan_failing_python(fx: "_Fixture") -> None:
    """Make the hook's RUN_PY a wrapper that fails ONLY the
    `service_lifecycle plan` invocation (exit 1) and delegates everything
    else to the real interpreter — the 'plan unreadable this session' shape
    (a transient Python error; note a corrupt or locked launcher.db cannot
    produce it: every read error in `load_rows` soft-fails to empty rows and
    the plan still exits 0). Steered through VCT_VENV: both venv resolvers
    accept the interpreter file itself as the last tier-1 candidate."""
    wrapper = fx.bin / "vco-plan-fail-python"
    wrapper.write_text(textwrap.dedent(f"""\
        #!/usr/bin/env bash
        if [ "$1" = "-m" ] && [ "$2" = "vco_lib.service_lifecycle" ] && [ "$3" = "plan" ]; then
            exit 1
        fi
        exec "{sys.executable}" "$@"
        """))
    wrapper.chmod(0o755)
    fx.env_plan_unreadable = str(wrapper)


@unittest.skipIf(IS_WINDOWS, "bash hook; the .ps1 sibling is covered below")
class BashUnreadablePlanTests(unittest.TestCase):
    """R9 H3 — an unreadable service_endpoints plan means NO action.

    The container IS running (the runtime says so) but lives on a port the
    hook could not learn (the plan subprocess failed this session). The old
    behaviour probed the compiled default 11440, found it closed, and
    RESTARTED the healthy container. The rule now: one line saying the plan
    was unreadable, and nothing probed, started, restarted or composed.
    """

    def test_unreadable_plan_takes_no_state_changing_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = _Fixture(Path(tmp))
            env = fx.env(free_port())
            _plan_failing_python(fx)
            env["VCT_VENV"] = fx.env_plan_unreadable
            fx.marker.touch()  # the container exists and the runtime reports running
            proc = subprocess.run(
                ["bash", str(HOOKS / "ensure-code-embed-service.sh")],
                env=env, capture_output=True, text=True, timeout=180,
                cwd=str(REPO_ROOT),
            )
            self.assertIn("plan unreadable", proc.stdout, proc.stdout + proc.stderr)
            self.assertIn("nothing probed, started or restarted", proc.stdout,
                          proc.stdout + proc.stderr)
            # Read-only inspect is the ONLY runtime command allowed; every
            # state-changing verb (restart/start/rm/compose) must be absent.
            for call in fx.runtime_invocations():
                self.assertTrue(call.startswith("container inspect"), call)
            self.assertEqual(fx.compose_invocations(), [])


@unittest.skipUnless(shutil.which("pwsh") or shutil.which("powershell"),
                     "PowerShell not available")
class PowerShellUnreadablePlanTests(unittest.TestCase):
    """R9 H3 — the .ps1 sibling is proven by RUNNING it, not by reading it."""

    @property
    def shell(self):
        return shutil.which("pwsh") or shutil.which("powershell")

    def test_unreadable_plan_takes_no_state_changing_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = _Fixture(Path(tmp))
            env = fx.env(free_port())
            _plan_failing_python(fx)
            env["VCT_VENV"] = fx.env_plan_unreadable
            env["TEMP"] = str(fx.tmp)
            fx.marker.touch()
            proc = subprocess.run(
                [self.shell, *PWSH_BASE_FLAGS, "-ExecutionPolicy", "Bypass",
                 "-File", str(HOOKS / "ensure-code-embed-service.ps1")],
                env=env, capture_output=True, text=True, timeout=180,
                cwd=str(REPO_ROOT),
            )
            self.assertIn("plan unreadable", proc.stdout, proc.stdout + proc.stderr)
            self.assertIn("nothing probed, started or restarted", proc.stdout,
                          proc.stdout + proc.stderr)
            for call in fx.runtime_invocations():
                self.assertTrue(call.startswith("container inspect"), call)
            self.assertEqual(fx.compose_invocations(), [])


def _refused_runtime_fixture(tmp: Path) -> "_Fixture":
    """_Fixture's readable plan plus a PINNED runtime the resolver must
    REFUSE: the fake podman answers ``version`` but its daemon is down
    (``info`` fails) while ``VCT_CONTAINER_RUNTIME`` pins podman, so
    ``vco_lib.containers resolve --shell`` exits 3 (state=absent,
    requested=podman) — the exact NON-ZERO resolver answer R10 J1 is about:
    under the hook's ``set -euo pipefail`` a bare ``out="$(cmd)" ; rc=$?``
    aborted the shell at the assignment, so the hook died with the
    resolver's exit code, empty stdout and a leaked
    ``$TMPDIR/vco-containers-resolve.<pid>`` instead of reporting the
    refusal on STDOUT (the R9 H3 contract this hook's plan branch rests
    on). Same refusal shape as ``_refusal_fixture`` below, but with the
    launcher.db the plan read needs."""
    fx = _Fixture(tmp)
    (fx.bin / "podman").write_text(textwrap.dedent("""\
        #!/usr/bin/env bash
        case "$1" in
          version) exit 0 ;;
          info) exit 1 ;;
        esac
        exit 0
        """))
    (fx.bin / "podman").chmod(0o755)
    return fx


@unittest.skipIf(IS_WINDOWS, "bash hook; the .ps1 sibling is covered below")
class BashRefusedRuntimeTests(unittest.TestCase):
    """R10 J1 — a refused runtime pin (resolver exit 3) is an EXPECTED
    answer, not a hook failure: exit 0, the refusal line on STDOUT, no
    leaked resolver temp file."""

    def test_a_refused_pin_is_reported_not_fatal_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = _refused_runtime_fixture(Path(tmp))
            env = fx.env(free_port())
            proc = subprocess.run(
                ["bash", str(HOOKS / "ensure-code-embed-service.sh")],
                env=env, capture_output=True, text=True, timeout=180,
                cwd=str(REPO_ROOT),
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("skipping", proc.stdout,
                          "the refusal must be reported on STDOUT "
                          f"(R9 H3 contract):\n{proc.stdout}\n{proc.stderr}")
            leftovers = list(Path(tmp).glob("vco-containers-resolve.*"))
            self.assertEqual(leftovers, [], f"resolver temp files leaked: {leftovers}")
            # A refused runtime is a skip: compose is never reached.
            self.assertEqual(fx.compose_invocations(), [])


@unittest.skipUnless(shutil.which("pwsh") or shutil.which("powershell"),
                     "PowerShell not available")
class PowerShellRefusedRuntimeTests(unittest.TestCase):
    """R10 J1, .ps1 parity pin — the sibling already handled rc 3/4
    (``-in 0, 3, 4``); this proves it stays that way."""

    @property
    def shell(self):
        return shutil.which("pwsh") or shutil.which("powershell")

    def test_a_refused_pin_is_reported_not_fatal_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = _refused_runtime_fixture(Path(tmp))
            env = fx.env(free_port())
            env["TEMP"] = str(fx.tmp)
            proc = subprocess.run(
                [self.shell, *PWSH_BASE_FLAGS, "-ExecutionPolicy", "Bypass",
                 "-File", str(HOOKS / "ensure-code-embed-service.ps1")],
                env=env, capture_output=True, text=True, timeout=180,
                cwd=str(REPO_ROOT),
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("skipping", proc.stdout, proc.stdout + proc.stderr)
            self.assertEqual(fx.compose_invocations(), [])


@unittest.skipIf(IS_WINDOWS, "bash hook; the .ps1 sibling mirrors it")
class EnsureContainersBuildGateTests(unittest.TestCase):
    """`ensure-containers` rebuilds ONLY when code_embed is among the missing.

    The gate matters both ways: without it a stale image is baked into a
    freshly created container (the defect), and an unconditional `--build`
    would rebuild a 6 GB CUDA image on a session-start hook every time any
    container went away (the over-correction).
    """

    def _run(self, missing: str):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            compose_log = tmp / "compose.log"
            (bin_dir / "podman").write_text(textwrap.dedent(f"""\
                #!/usr/bin/env bash
                if [ "$1" = "info" ]; then exit 0; fi
                if [ "$1" = "inspect" ] && [ "$2" = "--type" ]; then
                  # v0.2.100: the data-identity guard's `inspect --type
                  # container --format FMT NAME` (name LAST).
                  name="${{@: -1}}"
                  case "$name" in
                    {missing}) echo "Error: no such container $name" >&2; exit 125 ;;
                    # Only VCO's three containers exist here: the guard also
                    # probes the historical aliases (W2R-05), which are absent.
                    vco_weaviate|vco_local_models|vco_code_embed) ;;
                    *) echo "Error: no such container $name" >&2; exit 125 ;;
                  esac
                  case "$5" in
                    *Mounts*) echo '[]' ;;
                    *) echo "id-$name" ;;
                  esac
                  exit 0
                fi
                if [ "$1" = "inspect" ]; then
                  case "$2" in
                    {missing}) exit 1 ;;
                  esac
                  # `inspect <name> --format <fmt>`: the format is $4.
                  case "$4" in
                    *State.Pid*) echo 1 ;;
                    *) echo running ;;
                  esac
                  exit 0
                fi
                # v0.2.106: the raft guard looks for a raft log in the data
                # volume of a MISSING Weaviate; this machine has none.
                if [ "$1" = "volume" ] && [ "$2" = "inspect" ]; then
                  echo "Error: no such volume" >&2; exit 125
                fi
                if [ "$1" = "compose" ]; then exit 1; fi
                exit 0
                """))
            (bin_dir / "vco-fake-compose").write_text(
                "#!/usr/bin/env bash\n"
                f'printf "%s\\n" "$*" >> "{compose_log}"\n'
                "exit 0\n"
            )
            for f in ("podman", "vco-fake-compose"):
                (bin_dir / f).chmod(0o755)
            orch = tmp / "orch"       # no scripts/ ⇒ no wrapper ⇒ direct compose
            orch.mkdir()
            compose_dir = tmp / "compose"
            compose_dir.mkdir()
            _raft_guard_compose(tmp)
            # v0.2.100 (L1-F17): compose runs only from the orchestrator's own
            # infrastructure/ — its parent carries vct-module.json id "orchestrator".
            (tmp / "vct-module.json").write_text('{"id": "orchestrator"}', encoding="utf-8")
            env = dict(os.environ)
            env.update({
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "PYTHONPATH": str(REPO_ROOT),
                "VCT_ORCHESTRATOR_ROOT": str(orch),
                "VCT_COMPOSE_CMD": "vco-fake-compose",
                "VCT_COMPOSE_DIR": str(compose_dir),
                "VCT_REQUIRED_CONTAINERS": "vco_weaviate vco_local_models vco_code_embed",
                "TMPDIR": str(tmp),
                # Hermeticity pin — same reason as _Fixture.env: keep
                # vco_lib.containers resolve on THIS fixture's fake podman
                # regardless of what runtimes the host machine offers.
                "VCT_CONTAINER_RUNTIME": "podman",
            })
            env.pop("VCT_DISABLE_HOOKS", None)
            env.pop("VCT_VENV", None)
            env.pop("VCT_INSTALL_ROOT", None)
            proc = subprocess.run(
                ["bash", str(HOOKS / "ensure-containers.sh")],
                env=env, capture_output=True, text=True, timeout=180,
                cwd=str(REPO_ROOT),
            )
            calls = (compose_log.read_text().splitlines()
                     if compose_log.exists() else [])
            return proc, [c for c in calls if c.strip()]

    def test_missing_code_embed_rebuilds(self):
        proc, calls = self._run("vco_code_embed")
        self.assertEqual(len(calls), 1, f"{calls}\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("--build", calls[0])

    def test_missing_weaviate_alone_does_not_rebuild(self):
        proc, calls = self._run("vco_weaviate")
        self.assertEqual(len(calls), 1, f"{calls}\n{proc.stdout}\n{proc.stderr}")
        self.assertNotIn("--build", calls[0])


def _raft_guard_compose(tmp: Path) -> None:
    """v0.2.106: the raft guard reads the compose file the installer merges
    (``<root>/infrastructure/docker-compose.yml``) for the data volume a
    MISSING Weaviate would mount, and refuses when it cannot. A minimal base
    file names that volume; the fake podman says it does not exist yet, so the
    guard lets the create through (a fresh Weaviate has no raft log)."""
    infra = tmp / "infrastructure"
    infra.mkdir(exist_ok=True)
    (infra / "docker-compose.yml").write_text(
        "services:\n"
        "  weaviate:\n"
        "    image: cr.weaviate.io/semitechnologies/weaviate:1.37.18\n"
        "    volumes:\n"
        "      - weaviate_data:/var/lib/weaviate\n"
        "volumes:\n"
        "  weaviate_data: {}\n",
        encoding="utf-8",
    )


@unittest.skipUnless(shutil.which("pwsh") or shutil.which("powershell"),
                     "PowerShell not available")
class EnsureContainersBuildGatePs1Tests(unittest.TestCase):
    """R42: the .ps1 gate is proven by RUNNING it, not by reading the .sh."""

    @property
    def shell(self):
        return shutil.which("pwsh") or shutil.which("powershell")

    def _run(self, missing: str):
        # The hook leaves its detached start behind; on Windows that holds podman.exe.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            tmp = Path(tmp)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            compose_log = tmp / "compose.log"
            (bin_dir / "podman").write_text(textwrap.dedent(f"""\
                #!/usr/bin/env bash
                if [ "$1" = "info" ]; then exit 0; fi
                if [ "$1" = "inspect" ] && [ "$2" = "--type" ]; then
                  # v0.2.100: the data-identity guard's `inspect --type
                  # container --format FMT NAME` (name LAST).
                  name="${{@: -1}}"
                  case "$name" in
                    {missing}) echo "Error: no such container $name" >&2; exit 125 ;;
                    # Only VCO's three containers exist here: the guard also
                    # probes the historical aliases (W2R-05), which are absent.
                    vco_weaviate|vco_local_models|vco_code_embed) ;;
                    *) echo "Error: no such container $name" >&2; exit 125 ;;
                  esac
                  case "$5" in
                    *Mounts*) echo '[]' ;;
                    *) echo "id-$name" ;;
                  esac
                  exit 0
                fi
                if [ "$1" = "inspect" ]; then
                  case "$2" in
                    {missing}) exit 1 ;;
                  esac
                  case "$4" in
                    *State.Pid*) echo 1 ;;
                    *) echo running ;;
                  esac
                  exit 0
                fi
                # v0.2.106: the raft guard looks for a raft log in the data
                # volume of a MISSING Weaviate; this machine has none.
                if [ "$1" = "volume" ] && [ "$2" = "inspect" ]; then
                  echo "Error: no such volume" >&2; exit 125
                fi
                if [ "$1" = "compose" ]; then exit 1; fi
                exit 0
                """))
            (bin_dir / "vco-fake-compose").write_text(
                "#!/usr/bin/env bash\n"
                f'printf "%s\\n" "$*" >> "{compose_log}"\n'
                "exit 0\n"
            )
            for f in ("podman", "vco-fake-compose"):
                (bin_dir / f).chmod(0o755)
            orch = tmp / "orch"
            orch.mkdir()
            compose_dir = tmp / "compose"
            compose_dir.mkdir()
            _raft_guard_compose(tmp)
            # v0.2.100 (L1-F17): compose runs only from the orchestrator's own
            # infrastructure/ — its parent carries vct-module.json id "orchestrator".
            (tmp / "vct-module.json").write_text('{"id": "orchestrator"}', encoding="utf-8")
            env = dict(os.environ)
            env.update({
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "PYTHONPATH": str(REPO_ROOT),
                "VCT_ORCHESTRATOR_ROOT": str(orch),
                "VCT_COMPOSE_CMD": "vco-fake-compose",
                "VCT_COMPOSE_DIR": str(compose_dir),
                "VCT_REQUIRED_CONTAINERS": "vco_weaviate vco_local_models vco_code_embed",
                "TMPDIR": str(tmp),
                "TEMP": str(tmp),
                # Hermeticity pin — same reason as _Fixture.env (keep the
                # resolver on this fixture's fake podman; see that comment).
                "VCT_CONTAINER_RUNTIME": "podman",
            })
            env.pop("VCT_DISABLE_HOOKS", None)
            env.pop("VCT_VENV", None)
            env.pop("VCT_INSTALL_ROOT", None)
            proc = subprocess.run(
                [self.shell, *PWSH_BASE_FLAGS, "-ExecutionPolicy", "Bypass",
                 "-File", str(HOOKS / "ensure-containers.ps1")],
                env=env, capture_output=True, text=True, timeout=180,
                cwd=str(REPO_ROOT),
            )
            calls = (compose_log.read_text().splitlines()
                     if compose_log.exists() else [])
            return proc, [c for c in calls if c.strip()]

    def test_missing_code_embed_rebuilds(self):
        proc, calls = self._run("vco_code_embed")
        self.assertEqual(len(calls), 1, f"{calls}\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("--build", calls[0])

    def test_missing_weaviate_alone_does_not_rebuild(self):
        proc, calls = self._run("vco_weaviate")
        self.assertEqual(len(calls), 1, f"{calls}\n{proc.stdout}\n{proc.stderr}")
        self.assertNotIn("--build", calls[0])


def _refusal_fixture(tmp: Path, installed_clone: bool):
    """A pinned runtime the resolver must REFUSE: `VCT_CONTAINER_RUNTIME`
    names podman, the fake podman's daemon is down (`info` fails), so
    `vco_lib.containers resolve` answers state=absent with requested=podman
    — the refusal shape R9 H4 makes the hook record.

    `installed_clone=True` gives the install root a `state/install/` dir
    (what install.py creates): the ONE emitter then writes the ledger under
    it. Without it (a dev checkout) the emitter writes nothing."""
    bin_dir = tmp / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    orch = tmp / "orch"
    orch.mkdir()
    if installed_clone:
        (orch / "state" / "install").mkdir(parents=True)
        # What every installed clone has, and what makes `VCT_INSTALL_ROOT`
        # count as one (`vco_lib.paths.looks_like_orchestrator_root`): the
        # hook's `record-boot-refusal` writes the ledger of the clone the
        # resolver read (`resolve_install_root`), not a path it guesses.
        (orch / "vco_lib").mkdir()
        (orch / ".claude").mkdir()
    (bin_dir / "podman").write_text(textwrap.dedent("""\
        #!/usr/bin/env bash
        case "$1" in
          version) exit 0 ;;
          info) exit 1 ;;
        esac
        exit 0
        """))
    (bin_dir / "podman").chmod(0o755)
    env = dict(os.environ)
    env.update({
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "PYTHONPATH": str(REPO_ROOT),
        "VCT_ORCHESTRATOR_ROOT": str(orch),
        "VCT_INSTALL_ROOT": str(orch),
        "VCT_COMPOSE_DIR": str(tmp / "compose"),
        "VCT_REQUIRED_CONTAINERS": "vco_weaviate",
        "TMPDIR": str(tmp),
        "VCT_CONTAINER_RUNTIME": "podman",
    })
    env.pop("VCT_DISABLE_HOOKS", None)
    env.pop("VCT_VENV", None)
    env.pop("VCO_VENV_PYTHON", None)
    return env, orch


def _ledger_cids(orch: Path) -> list:
    sidecar = orch / ".claude" / "context" / "UPDATE_DEFERRED.json"
    if not sidecar.exists():
        return []
    return [e.get("condition_id") for e in json.loads(sidecar.read_text())["entries"]]


@unittest.skipIf(IS_WINDOWS, "bash hook; the .ps1 sibling is covered below")
class EnsureContainersRefusalLedgerTests(unittest.TestCase):
    """R9 H4 — a refused runtime pin reaches the deferral ledger from the
    session path, through the ONE emitter the boot wrapper already uses.

    All assertions run INSIDE the TemporaryDirectory (the ledger lives under
    the fixture's own temp install root): reading it after the context exits
    would read a deleted tree.
    """

    def _run(self, installed_clone: bool):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            env, orch = _refusal_fixture(tmp, installed_clone)
            proc = subprocess.run(
                ["bash", str(HOOKS / "ensure-containers.sh")],
                env=env, capture_output=True, text=True, timeout=180,
                cwd=str(REPO_ROOT),
            )
            return (proc.stdout + proc.stderr,
                    _ledger_cids(orch), (orch / ".claude").exists())

    def test_refused_pin_leaves_the_ledger_entry(self):
        out, cids, _ = self._run(installed_clone=True)
        self.assertIn("skipping", out, out)
        self.assertIn("container_runtime_unusable", cids)

    def test_a_dev_checkout_records_nothing(self):
        out, cids, claude_exists = self._run(installed_clone=False)
        self.assertIn("skipping", out, out)
        self.assertFalse(claude_exists,
                         "a root without state/install/ must not grow a ledger")


@unittest.skipUnless(shutil.which("pwsh") or shutil.which("powershell"),
                     "PowerShell not available")
class EnsureContainersRefusalLedgerPs1Tests(unittest.TestCase):
    """R9 H4 — the .ps1 sibling is proven by RUNNING it, not by reading it."""

    @property
    def shell(self):
        return shutil.which("pwsh") or shutil.which("powershell")

    def _run(self, installed_clone: bool):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            env, orch = _refusal_fixture(tmp, installed_clone)
            env["TEMP"] = str(tmp)
            proc = subprocess.run(
                [self.shell, *PWSH_BASE_FLAGS, "-ExecutionPolicy", "Bypass",
                 "-File", str(HOOKS / "ensure-containers.ps1")],
                env=env, capture_output=True, text=True, timeout=180,
                cwd=str(REPO_ROOT),
            )
            return (proc.stdout + proc.stderr,
                    _ledger_cids(orch), (orch / ".claude").exists())

    def test_refused_pin_leaves_the_ledger_entry(self):
        out, cids, _ = self._run(installed_clone=True)
        self.assertIn("skipping", out, out)
        self.assertIn("container_runtime_unusable", cids)

    def test_a_dev_checkout_records_nothing(self):
        out, cids, claude_exists = self._run(installed_clone=False)
        self.assertIn("skipping", out, out)
        self.assertFalse(claude_exists,
                         "a root without state/install/ must not grow a ledger")


class _HealthHandler(BaseHTTPRequestHandler):
    payload: dict = {"status": "ok"}

    def do_GET(self):  # noqa: N802
        body = json.dumps(self.payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # silence
        return


class _HealthService:
    def __init__(self, payload: dict, port: int = 0):
        _HealthHandler.payload = payload
        self.httpd = HTTPServer(("127.0.0.1", port), _HealthHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


@unittest.skipIf(IS_WINDOWS, "bash hook; the .ps1 sibling is covered below")
class BashStalenessReportTests(unittest.TestCase):
    """A RUNNING service that is stale must say so at session start.

    This is the only surface between updates, so it is the one that decides
    whether a user learns their code graph is being embedded through a
    truncating service.
    """

    def _run_against(self, payload):
        with tempfile.TemporaryDirectory() as tmp, _HealthService(payload) as svc:
            fx = _Fixture(Path(tmp))
            fx.marker.touch()  # runtime reports the container as running
            proc = subprocess.run(
                ["bash", str(HOOKS / "ensure-code-embed-service.sh")],
                env=fx.env(svc.port), capture_output=True, text=True, timeout=180,
                cwd=str(REPO_ROOT),
            )
            return proc

    def test_pre_v0292_image_is_reported(self):
        proc = self._run_against({"status": "ok", "dim": 2048})
        self.assertIn("Already running", proc.stdout)
        self.assertIn("predates v0.2.92", proc.stdout, proc.stdout + proc.stderr)

    def test_a_current_service_prints_nothing_extra(self):
        sys.path.insert(0, str(REPO_ROOT))
        from vco_lib import code_embed_image

        sha = code_embed_image.checkout_source_sha(REPO_ROOT)
        proc = self._run_against({"status": "ok", "source_sha": sha})
        self.assertIn("Already running", proc.stdout)
        self.assertNotIn("predates", proc.stdout)
        self.assertNotIn("OLDER source", proc.stdout)


@unittest.skipUnless(shutil.which("pwsh") or shutil.which("powershell"),
                     "PowerShell not available")
class PowerShellHookTests(unittest.TestCase):
    """R42: the .ps1 sibling is proven by RUNNING it, not by reading it."""

    @property
    def shell(self):
        return shutil.which("pwsh") or shutil.which("powershell")

    def test_compose_leg_passes_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = _Fixture(Path(tmp))
            env = fx.env(free_port())
            env["TEMP"] = str(fx.tmp)
            proc = subprocess.run(
                [self.shell, *PWSH_BASE_FLAGS, "-ExecutionPolicy", "Bypass",
                 "-File", str(HOOKS / "ensure-code-embed-service.ps1")],
                env=env, capture_output=True, text=True, timeout=180,
                cwd=str(REPO_ROOT),
            )
            calls = fx.compose_invocations()
            self.assertTrue(calls, f"compose was never invoked:\n{proc.stdout}\n{proc.stderr}")
            _assert_code_embed_build_up(self, calls[0])
            self.assertEqual(len(calls), 1, calls)

    def test_a_compose_that_rejects_build_still_brings_the_service_up(self):
        """Parity with the bash retry arm — proven by running, not by reading."""
        with tempfile.TemporaryDirectory() as tmp:
            fx = _Fixture(Path(tmp), compose_fails_on_build=True)
            env = fx.env(free_port())
            env["TEMP"] = str(fx.tmp)
            proc = subprocess.run(
                [self.shell, *PWSH_BASE_FLAGS, "-ExecutionPolicy", "Bypass",
                 "-File", str(HOOKS / "ensure-code-embed-service.ps1")],
                env=env, capture_output=True, text=True, timeout=180,
                cwd=str(REPO_ROOT),
            )
            calls = fx.compose_invocations()
            self.assertEqual(len(calls), 2, f"{calls}\n{proc.stdout}\n{proc.stderr}")
            self.assertIn("--build", calls[0])
            self.assertNotIn("--build", calls[1])
            self.assertIn("was NOT rebuilt", proc.stdout)

    def test_staleness_is_reported_for_a_running_pre_v0292_service(self):
        with tempfile.TemporaryDirectory() as tmp, \
                _HealthService({"status": "ok", "dim": 2048}) as svc:
            fx = _Fixture(Path(tmp))
            fx.marker.touch()
            env = fx.env(svc.port)
            env["TEMP"] = str(fx.tmp)
            proc = subprocess.run(
                [self.shell, *PWSH_BASE_FLAGS, "-ExecutionPolicy", "Bypass",
                 "-File", str(HOOKS / "ensure-code-embed-service.ps1")],
                env=env, capture_output=True, text=True, timeout=180,
                cwd=str(REPO_ROOT),
            )
            self.assertIn("Already running", proc.stdout)
            self.assertIn("predates v0.2.92", proc.stdout, proc.stdout + proc.stderr)

    def test_single_token_compose_is_invoked_once_not_twice(self):
        """The splitter fix: `podman-compose` must not become its own argument."""
        with tempfile.TemporaryDirectory() as tmp:
            fx = _Fixture(Path(tmp))
            env = fx.env(free_port())
            env["TEMP"] = str(fx.tmp)
            subprocess.run(
                [self.shell, *PWSH_BASE_FLAGS, "-ExecutionPolicy", "Bypass",
                 "-File", str(HOOKS / "ensure-code-embed-service.ps1")],
                env=env, capture_output=True, text=True, timeout=180,
                cwd=str(REPO_ROOT),
            )
            calls = fx.compose_invocations()
            self.assertTrue(calls)
            self.assertNotIn("vco-fake-compose", calls[0],
                             "the compose name leaked into its own argv (1..0 range bug)")


if __name__ == "__main__":
    unittest.main()
