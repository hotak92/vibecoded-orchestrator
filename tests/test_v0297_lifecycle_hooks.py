# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.97 SE-3 — the session hook and the boot wrapper obey the rows.

Drives the REAL scripts — ``templates/hooks/ensure-containers.{sh,ps1}`` and
``scripts/launch-claude-mcp-stack.{sh,ps1}`` (R42: the .ps1 sibling is
proven by running it) — against a fake container runtime, a fake compose, a
fake ``runc`` and a temp launcher.db, and reads back every argv they issued.

Invariant I1: a compose call names ONLY ``vco_managed`` services, with
``--no-deps``; an adopted service is never composed, removed or re-created,
and an empty list is no compose call at all. The zombie gate: a zombie
ADOPTED container gets its orphan runtime state cleaned and a ``start`` —
never ``rm``.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tests.common.launcher_db_fixture import make_launcher_db
from vco_lib import containers
from vco_lib import service_endpoints as se
from tests.common.pwsh import PWSH_BASE_FLAGS

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS = REPO_ROOT / "templates" / "hooks"
WRAPPER_SH = REPO_ROOT / "scripts" / "launch-claude-mcp-stack.sh"
WRAPPER_PS1 = REPO_ROOT / "scripts" / "launch-claude-mcp-stack.ps1"
IS_WINDOWS = os.name == "nt"
PWSH = shutil.which("pwsh") or shutil.which("powershell")


def _row(service: str, mode: str = "vco_managed", **kw) -> se.EndpointRow:
    defaults = {"weaviate": 8081, "local_models": 11435, "code_embed": 11440}
    kw.setdefault("port", defaults[service])
    kw.setdefault("source", "install_probe")
    if service == "weaviate":
        kw.setdefault("grpc_port", 50052)
    return se.EndpointRow(service=service, mode=mode, **kw)


#: The dogfood shape: Weaviate + Ollama are containers another compose
#: project created, under the vco_* names, adopted; code_embed is VCO's.
DOGFOOD_ROWS = [
    _row("weaviate", "adopted_container", container_name="vco_weaviate",
         source="migrated:legacy_compose"),
    _row("local_models", "adopted_container", container_name="vco_local_models",
         source="migrated:legacy_compose"),
    _row("code_embed"),
]


#: The session reconcile stand-in (via the runner's test seam). It logs
#: "RECONCILE" into the runtime log — so its position relative to the hook's
#: `inspect` calls shows the ORDER — and, on request, sleeps, fails, reports
#: entries, or rewrites the weaviate row to `adopted_container` (what the real
#: reconcile does when a "VCO-managed" row's container belongs to the legacy
#: compose project).
FAKE_RECONCILE = """\
import json, os, sys, time
from dataclasses import replace
from pathlib import Path
with open(os.environ["FAKE_RECONCILE_LOG"], "a") as fh:
    fh.write("RECONCILE\\n")
time.sleep(float(os.environ.get("FAKE_RECONCILE_SLEEP", "0")))
if os.environ.get("FAKE_RECONCILE_ADOPT_WEAVIATE"):
    from vco_lib import service_endpoints as se
    db = Path(os.environ["VCT_STATE_DIR"]) / "launcher.db"
    row = se.load_rows(db)["weaviate"]
    se.write_rows([replace(row, mode="adopted_container", container_name="vco_weaviate",
                           source="live_reconcile")], db_path=db)
if os.environ.get("FAKE_RECONCILE_EXIT"):
    print("reconcile blew up", file=sys.stderr)
    sys.exit(int(os.environ["FAKE_RECONCILE_EXIT"]))
print(json.dumps({"schema": 1, "entries": os.environ.get("FAKE_RECONCILE_ENTRIES", "").split()}))
"""


#: Above Linux's largest possible pid_max (2**22): never a live process.
NO_SUCH_PID = "99999999"


class _Machine:
    """A temp state dir (launcher.db + rows) and a bin dir of fakes.

    ``states`` maps container → ``missing`` | ``running`` | ``zombie`` |
    ``exited``. A zombie reports ``running`` with PID 0 (dead to both
    hooks' liveness probes); ``unknown-pid`` reports ``running`` with a PID this
    host does not have (dead on a local engine, meaningless on a remote one);
    ``running`` reports THIS test process's PID."""

    def __init__(self, tmp: Path, rows, states: dict):
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.bin.mkdir()
        self.state = tmp / "state"
        self.state.mkdir()
        db = self.state / "launcher.db"
        make_launcher_db(db)
        if rows:
            se.write_rows(rows, db_path=db)
        self.rt_log = tmp / "runtime.log"
        self.compose_log = tmp / "compose.log"
        self.runc_log = tmp / "runc.log"
        self.compose_dir = tmp / "infrastructure"
        self.compose_dir.mkdir()
        (self.compose_dir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
        # v0.2.100 (L1-F17): the hooks compose only from the ORCHESTRATOR's
        # infrastructure/ — its parent carries vct-module.json id "orchestrator".
        (tmp / "vct-module.json").write_text('{"id": "orchestrator"}\n', encoding="utf-8")
        self.config_log = tmp / "compose-config.log"
        # Built line by line: a shebang that is not at column 0 is no shebang,
        # and only bash (not pwsh) would still run such a file.
        script = [
            "#!/usr/bin/env bash",
            f'printf "%s\\n" "$*" >> "{self.rt_log}"',
            'case "$1" in',
            '  info) case "$*" in *ServiceIsRemote*) echo "${FAKE_ENGINE_REMOTE-false}" ;; '
            '*Host.Hostname*) echo "${FAKE_ENGINE_HOST:-}" ;; esac; exit 0 ;;',
            "  version) exit 0 ;;",
            "  compose) exit 1 ;;",
            "  ps)",
            '    case "$*" in',
        ]
        for name, st in states.items():
            if st in ("running", "zombie", "unknown-pid"):
                script.append(f'      *"name=^{name}\\$"*) echo {name} ;;')
        script += [
            "    esac",
            "    exit 0 ;;",
            "  inspect)",
            # v0.2.100: the data-identity guard asks `inspect --type container
            # --format FMT NAME` (name LAST); the hooks ask `inspect NAME --format FMT`.
            '    if [ "$2" = "--type" ]; then name="${@: -1}"; fmt="$5"; else name="$2"; fmt="$4"; fi',
            '    STATUS=""',
            '    case "$name" in',
        ]
        for name, st in states.items():
            if st == "missing":
                script.append(f'      {name}) echo "Error: no such container {name}" >&2; exit 125 ;;')
            else:
                status = "running" if st in ("running", "zombie", "unknown-pid") else st
                pid = {"zombie": "0", "unknown-pid": NO_SUCH_PID}.get(st, str(os.getpid()))
                script.append(f"      {name}) STATUS={status}; PID={pid} ;;")
        script += [
            '      *) echo "Error: no such container $name" >&2; exit 125 ;;',
            "    esac",
            '    case "$fmt" in',
            # v0.2.105: the container-id lookup asks `inspect --type container
            # NAME` with NO template; a real engine answers the full JSON
            # array (whose "Id" key is what the lookup reads).
            '      "") echo \'[{"Id":"id-\'"$name"\'"}]\' ;;',
            '      *State.Pid*) echo "$PID" ;;',
            '      *ConmonPidFile*) echo "${FAKE_CONMON_PIDFILE:-}" ;;',
            '      *.Id*) echo "id-$name" ;;',
            # the canonical default volume at each service's data path — what
            # the fake compose `config` below renders too (data identity holds)
            '      *Mounts*) case "$name" in',
            '          *weaviate*) echo \'[{"Type":"volume","Name":"vco_weaviate_data","Destination":"/var/lib/weaviate"}]\' ;;',
            '          *local_models*|*ollama*) echo \'[{"Type":"volume","Name":"vco_ollama_data","Destination":"/root/.ollama"}]\' ;;',
            '          *) echo \'[{"Type":"volume","Name":"vco_code_embed_cache","Destination":"/cache"}]\' ;;',
            "        esac ;;",
            '      *) echo "$STATUS" ;;',
            "    esac",
            "    exit 0 ;;",
            "esac",
            "exit 0",
        ]
        (self.bin / "podman").write_text("\n".join(script) + "\n", encoding="utf-8")
        # A curl that never reaches anything: verify-container-ports probes
        # the literal default ports, and a test must never touch a real service.
        (self.bin / "curl").write_text("#!/usr/bin/env bash\nexit 7\n", encoding="utf-8")
        config_yaml = (
            "services:\n"
            "  weaviate: {volumes: [{type: volume, source: weaviate_data, target: /var/lib/weaviate}]}\n"
            "  ollama: {volumes: [{type: volume, source: ollama_data, target: /root/.ollama}]}\n"
            "  code_embed: {volumes: [{type: volume, source: code_embed_cache, target: /cache}]}\n"
            "volumes:\n"
            "  weaviate_data: {name: vco_weaviate_data}\n"
            "  ollama_data: {name: vco_ollama_data}\n"
            "  code_embed_cache: {name: vco_code_embed_cache}\n")
        for fake, log in (("vco-fake-compose", self.compose_log), ("podman-compose", self.compose_log)):
            # `config` (the data-identity guard's read-only render) is logged
            # apart, so compose.log holds the `up` calls only.
            (self.bin / fake).write_text(
                "#!/usr/bin/env bash\n"
                'if [ "${@: -1}" = "config" ]; then\n'
                f'  printf "%s\\n" "$*" >> "{self.config_log}"\n'
                f"  cat <<'YAML'\n{config_yaml}YAML\n"
                "  exit 0\n"
                "fi\n"
                f'printf "%s\\n" "$*" >> "{log}"\nexit 0\n', encoding="utf-8")
        (self.bin / "runc").write_text(
            f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{self.runc_log}"\nexit 0\n', encoding="utf-8")
        # No GPU on the fake host (the wrapper would otherwise wait for CDI).
        (self.bin / "nvidia-smi").write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
        self.reconcile_script = tmp / "fake_reconcile.py"
        self.reconcile_script.write_text(FAKE_RECONCILE, encoding="utf-8")
        for f in self.bin.iterdir():
            f.chmod(0o755)

    def env(self, **extra) -> dict:
        env = dict(os.environ)
        env.update({
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "PYTHONPATH": str(REPO_ROOT),
            "VCT_STATE_DIR": str(self.state),
            "VCT_CONTAINER_RUNTIME": "podman",
            "VCT_COMPOSE_CMD": "vco-fake-compose",
            "VCT_COMPOSE_DIR": str(self.compose_dir),
            "VCT_ORCHESTRATOR_ROOT": str(self.tmp / "orch-without-wrapper"),
            "VCT_RUNC_ROOT": str(self.tmp),
            "VCO_VENV_PYTHON": sys.executable,
            "TMPDIR": str(self.tmp),
            "TEMP": str(self.tmp),
            "XDG_STATE_HOME": str(self.tmp / "xdg-state"),
            "LOCALAPPDATA": str(self.tmp / "localappdata"),
            "VCT_STACK_WORKING_DIR": str(self.compose_dir),
            "VCT_STACK_LOG_FILE": str(self.tmp / "stack.log"),
            "VCT_STACK_RUNTIME_FILE": str(self.tmp / "no-runtime.txt"),
            "VCO_SESSION_RECONCILE_ARGV": json.dumps([sys.executable, str(self.reconcile_script)]),
            "FAKE_RECONCILE_LOG": str(self.rt_log),
        })
        for key in ("VCT_DISABLE_HOOKS", "VCT_LAUNCHER_DB_PATH", "VCT_REQUIRED_CONTAINERS",
                    "VCT_VENV", "VCT_INSTALL_ROOT", "VCO_COMPOSE_SERVICES", "VCT_STACK_BUILD",
                    "VCO_SESSION_LOCK_HELD"):
            env.pop(key, None)
        env.update(extra)
        return env

    def lines(self, path: Path) -> list[str]:
        return [ln for ln in path.read_text().splitlines() if ln.strip()] if path.exists() else []

    def compose_calls(self) -> list[list[str]]:
        return [ln.split() for ln in self.lines(self.compose_log)]

    def runtime_calls(self) -> list[list[str]]:
        return [ln.split() for ln in self.lines(self.rt_log)]


def _ended(machine: _Machine, log: Path) -> bool:
    """Has the detached half of a hook ended? On Windows a file another process
    has open cannot be renamed; elsewhere that half holds the session lock."""
    if IS_WINDOWS:
        try:
            log.rename(log)
        except OSError:
            return False
        return True
    import fcntl

    lock = machine.state / "locks" / "container-session.lock"
    if not lock.exists():
        return False
    with open(lock, "a", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
    return True


def _to_the_end(machine: _Machine, proc: subprocess.CompletedProcess) -> subprocess.CompletedProcess:
    """*proc* with ALL the hook's output. A hook relays its detached half for a
    few seconds and then names the log it goes on in; on a slow machine what a
    test asserts is said or done after that."""
    late = re.search(r"output continues in (.+?\.log)", proc.stdout)
    if late is None:
        return proc
    log = Path(late[1])
    until = time.monotonic() + 120
    while not _ended(machine, log) and time.monotonic() < until:
        time.sleep(0.2)
    whole = log.read_text(encoding="utf-8", errors="replace")
    proc.stdout = "".join(whole.splitlines(keepends=True)[2:])  # not the relay's own header
    return proc


def _run_hook(machine: _Machine, shell: str, to_the_end: bool = True, **env) -> subprocess.CompletedProcess:
    if shell == "bash":
        argv = ["bash", str(HOOKS / "ensure-containers.sh")]
    else:
        argv = [PWSH, *PWSH_BASE_FLAGS, "-ExecutionPolicy", "Bypass", "-File",
                str(HOOKS / "ensure-containers.ps1")]
    proc = subprocess.run(argv, env=machine.env(**env), capture_output=True, text=True,
                          timeout=180, cwd=str(REPO_ROOT))
    return _to_the_end(machine, proc) if to_the_end else proc


def _run_wrapper(machine: _Machine, shell: str, args: list[str], **env) -> subprocess.CompletedProcess:
    if shell == "bash":
        argv = ["bash", str(WRAPPER_SH), *args]
    else:
        argv = [PWSH, *PWSH_BASE_FLAGS, "-ExecutionPolicy", "Bypass", "-File", str(WRAPPER_PS1), *args]
    return subprocess.run(argv, env=machine.env(**env), capture_output=True, text=True,
                          timeout=180, cwd=str(machine.tmp))


class _Shells:
    def shells(self):
        out = []
        if not IS_WINDOWS:
            out.append("bash")
        if PWSH:
            out.append("pwsh")
        return out

    def left_alone(self, rows, states, run, never=("rm", "start", "restart", "stop")):
        """Off Linux the engine runs in a VM: a dead PID says nothing there
        (ContainerPidRuleTests), so a "zombie" is not touched at all."""
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(rows, states)
                proc = run(m, shell)
                self.assertFalse([c for c in m.runtime_calls() if c[0] in never], proc.stdout)
                self.assertEqual(m.compose_calls(), [], proc.stdout)
                self.assertNotIn("zombie", proc.stdout)


class _TmpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vco_se3_hooks_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self._n = 0

    def machine(self, rows, states: dict) -> _Machine:
        self._n += 1
        sub = self.tmp / f"m{self._n}"
        sub.mkdir()
        return _Machine(sub, rows, states)


def _assert_explicit_managed_only(case: unittest.TestCase, call: list[str],
                                  expected: list[str], forbidden=("weaviate", "local_models")):
    case.assertIn("up", call, call)
    case.assertIn("--no-deps", call, call)
    tail = call[call.index("--no-deps") + 1:]
    case.assertEqual(tail, expected, call)
    for service in forbidden:
        case.assertNotIn(service, call, call)


# ===========================================================================
# (1) the session hook composes only VCO-managed services
# ===========================================================================

class HookComposeListTests(_TmpCase, _Shells):
    def test_adopted_services_never_reach_compose(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(DOGFOOD_ROWS, {"vco_weaviate": "missing", "vco_local_models": "missing",
                                                "vco_code_embed": "missing"})
                proc = _run_hook(m, shell)
                calls = m.compose_calls()
                self.assertEqual(len(calls), 1, f"{calls}\n{proc.stdout}\n{proc.stderr}")
                _assert_explicit_managed_only(self, calls[0], ["code_embed"])
                self.assertIn("--build", calls[0])
                # the adopted, missing containers are reported, not created
                self.assertIn("'vco_weaviate' does not exist", proc.stdout)
                self.assertIn("'vco_local_models' does not exist", proc.stdout)

    def test_only_the_missing_managed_services_are_named(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine([_row("weaviate"), _row("local_models"), _row("code_embed")],
                                 {"vco_weaviate": "missing", "vco_local_models": "running",
                                  "vco_code_embed": "running"})
                proc = _run_hook(m, shell)
                calls = m.compose_calls()
                self.assertEqual(len(calls), 1, f"{calls}\n{proc.stdout}\n{proc.stderr}")
                _assert_explicit_managed_only(self, calls[0], ["weaviate"], forbidden=("local_models",))
                self.assertNotIn("--build", calls[0])

    def test_nothing_missing_means_no_compose_call(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(DOGFOOD_ROWS, {"vco_weaviate": "running", "vco_local_models": "exited",
                                                "vco_code_embed": "running"})
                proc = _run_hook(m, shell)
                self.assertEqual(m.compose_calls(), [], proc.stdout + proc.stderr)
                # the stopped adopted container is started BY NAME
                self.assertIn(["start", "vco_local_models"], m.runtime_calls())


# ===========================================================================
# (2) the zombie-recovery gate
# ===========================================================================

class PowerShellHookGpuWrapperTests(_TmpCase):
    @unittest.skipUnless(PWSH, "no PowerShell")
    def test_a_gpu_service_comes_up_without_bash(self):
        """v0.2.113: the .ps1 hook started the .sh wrapper with ``bash``. On a
        Windows machine with WSL that is WSL's, which cannot open the script,
        so the model server and ``code_embed`` never came up at session start."""
        m = self.machine([_row("local_models")], {"vco_local_models": "missing"})
        real_bash = shutil.which("bash")
        bash_log = m.tmp / "bash.log"
        (m.bin / "bash").write_text(
            "#!/bin/sh\ncase \"$1\" in\n"
            f'  *launch-claude-mcp-stack.sh) echo "$1" >> "{bash_log.as_posix()}"; exit 127 ;;\n'
            f'esac\nexec "{real_bash}" "$@"\n', encoding="utf-8")
        (m.bin / "bash").chmod(0o755)
        proc = _run_hook(m, "pwsh", VCT_ORCHESTRATOR_ROOT=str(REPO_ROOT),
                         VCT_REQUIRED_CONTAINERS="vco_local_models")
        self.assertFalse(bash_log.exists(), proc.stdout + proc.stderr)
        calls = m.compose_calls()
        self.assertEqual(len(calls), 1, f"{calls}\n{proc.stdout}\n{proc.stderr}")
        _assert_explicit_managed_only(self, calls[0], ["local_models"], forbidden=("weaviate",))
        self.assertIn("Ran launch-claude-mcp-stack.ps1 wrapper for: local_models", proc.stdout)


class HookZombieGateTests(_TmpCase, _Shells):
    def test_a_zombie_adopted_container_is_started_never_removed(self):
        if IS_WINDOWS:
            return self.left_alone(DOGFOOD_ROWS, {
                "vco_weaviate": "zombie", "vco_local_models": "running", "vco_code_embed": "running"}, _run_hook)
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(DOGFOOD_ROWS, {"vco_weaviate": "zombie", "vco_local_models": "running",
                                                "vco_code_embed": "running"})
                proc = _run_hook(m, shell)
                rt = m.runtime_calls()
                self.assertFalse([c for c in rt if c[0] == "rm"], f"{rt}\n{proc.stdout}")
                self.assertIn(["start", "vco_weaviate"], rt)
                self.assertEqual(m.compose_calls(), [])
                self.assertIn("delete --force id-vco_weaviate", "\n".join(m.lines(m.runc_log)))

    def test_a_zombie_managed_container_is_removed_and_recomposed_alone(self):
        if IS_WINDOWS:
            return self.left_alone(DOGFOOD_ROWS, {
                "vco_weaviate": "running", "vco_local_models": "running", "vco_code_embed": "zombie"}, _run_hook)
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(DOGFOOD_ROWS, {"vco_weaviate": "running", "vco_local_models": "running",
                                                "vco_code_embed": "zombie"})
                proc = _run_hook(m, shell)
                rt = m.runtime_calls()
                self.assertIn(["rm", "--force", "vco_code_embed"], rt, proc.stdout + proc.stderr)
                calls = m.compose_calls()
                self.assertEqual(len(calls), 1, calls)
                _assert_explicit_managed_only(self, calls[0], ["code_embed"])
                self.assertIn("recovered zombie container 'vco_code_embed'", proc.stdout)


class HookSessionReconcileTests(_TmpCase, _Shells):
    """The hook runs `service_endpoints reconcile --phase session --json`
    BEFORE its lifecycle plan, bounded, and never lets it block the hook."""

    ALL_MANAGED = [_row("weaviate"), _row("local_models"), _row("code_embed")]

    def test_reconcile_runs_before_the_plan_and_the_hook_obeys_the_corrected_row(self):
        """The row said VCO-managed; reconcile finds the container is another
        project's and adopts it. A plan read BEFORE the reconcile would
        `rm --force` that zombie and re-create it on VCO's own volume."""
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(self.ALL_MANAGED, {"vco_weaviate": "zombie", "vco_local_models": "running",
                                                    "vco_code_embed": "running"})
                proc = _run_hook(m, shell, FAKE_RECONCILE_ADOPT_WEAVIATE="1")
                rt = m.runtime_calls()
                self.assertIn(["RECONCILE"], rt, proc.stdout + proc.stderr)
                first_inspect = next(i for i, c in enumerate(rt) if c[0] == "inspect")
                self.assertLess(rt.index(["RECONCILE"]), first_inspect, rt)
                self.assertFalse([c for c in rt if c[0] == "rm"], f"{rt}\n{proc.stdout}")
                if not IS_WINDOWS:  # a dead PID says nothing about a container in a VM
                    self.assertIn(["start", "vco_weaviate"], rt)
                self.assertEqual(m.compose_calls(), [])

    def test_an_unreachable_entry_reaches_the_session(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(DOGFOOD_ROWS, {"vco_weaviate": "running", "vco_local_models": "running",
                                                "vco_code_embed": "running"})
                proc = _run_hook(m, shell, FAKE_RECONCILE_ENTRIES="service_endpoint_unreachable")
                self.assertIn("need attention: service_endpoint_unreachable", proc.stdout,
                              proc.stderr)

    def test_a_failing_reconcile_never_blocks_the_lifecycle(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(DOGFOOD_ROWS, {"vco_weaviate": "running", "vco_local_models": "running",
                                                "vco_code_embed": "missing"})
                proc = _run_hook(m, shell, FAKE_RECONCILE_EXIT="3")
                self.assertEqual(proc.returncode, 0)
                self.assertIn("reconcile exited 3", proc.stdout, proc.stderr)
                calls = m.compose_calls()
                self.assertEqual(len(calls), 1, f"{calls}\n{proc.stdout}")
                _assert_explicit_managed_only(self, calls[0], ["code_embed"])

    def test_a_hung_reconcile_is_bounded_and_the_lifecycle_still_runs(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(DOGFOOD_ROWS, {"vco_weaviate": "running", "vco_local_models": "running",
                                                "vco_code_embed": "missing"})
                started = time.monotonic()
                proc = _run_hook(m, shell, to_the_end=False, FAKE_RECONCILE_SLEEP="60")
                elapsed = time.monotonic() - started
                # 8 s bound + interpreter start-up; well inside the hook's 15 s.
                self.assertLess(elapsed, 14, proc.stdout)
                said = proc.stdout
                late = re.search(r"output continues in (.+?\.log)", said)
                until = time.monotonic() + (60 if late else 0)
                while late and "did not finish within 8 s" not in said and time.monotonic() < until:
                    time.sleep(0.2)
                    said = proc.stdout + Path(late[1]).read_text(encoding="utf-8", errors="replace")
                self.assertIn("did not finish within 8 s", said, proc.stderr)
                # On a slow interpreter (CI's pwsh) the 8 s bound plus start-up
                # can outlast the hook's foreground budget; the hook then says
                # "still working in the background" and the lifecycle finishes
                # detached. The promise is that the lifecycle RUNS, not that it
                # finishes in the foreground, so wait for it in that case.
                deadline = time.monotonic() + (
                    60 if "still working in the background" in proc.stdout else 0
                )
                while not m.compose_calls() and time.monotonic() < deadline:
                    time.sleep(0.2)
                self.assertEqual(len(m.compose_calls()), 1, proc.stdout)


# ===========================================================================
# (1a) a container PID is judged only where the engine runs on this very host
# ===========================================================================

class ContainerPidRuleTests(_TmpCase, _Shells):
    """v0.2.113: on macOS (podman machine) every running container's PID lives
    in the VM, so both hooks called every one of them dead and re-created it at
    every session start."""

    ROWS = [_row("weaviate"), _row("local_models"), _row("code_embed")]
    STATES = {"vco_weaviate": "unknown-pid", "vco_local_models": "unknown-pid",
              "vco_code_embed": "unknown-pid"}

    def _hooks(self, m: _Machine, shell: str, **env) -> None:
        for hook in ("ensure-containers", "verify-container-ports"):
            argv = (["bash", str(HOOKS / f"{hook}.sh")] if shell == "bash" else
                    [PWSH, *PWSH_BASE_FLAGS, "-ExecutionPolicy", "Bypass", "-File",
                     str(HOOKS / f"{hook}.ps1")])
            subprocess.run(argv, env=m.env(**env), capture_output=True, text=True,
                           timeout=180, cwd=str(REPO_ROOT))

    def _assert_untouched(self, m: _Machine) -> None:
        self.assertEqual(m.compose_calls(), [])
        self.assertEqual(m.lines(m.runc_log), [])
        touched = [c for c in m.runtime_calls() if c[0] in ("rm", "start", "restart", "stop")]
        self.assertEqual(touched, [])

    def test_a_remote_engines_pids_are_never_judged(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(self.ROWS, self.STATES)
                self._hooks(m, shell, FAKE_ENGINE_REMOTE="true")
                self._assert_untouched(m)

    def test_an_engine_that_names_this_host_is_judged_like_a_local_one(self):
        """v0.2.113: an old podman has no ServiceIsRemote ("") and one behind
        its socket says "true"; a dead container was then never repaired. The
        engine's own hostname and kernel decide, except under WSL, together
        with its record of the container's PID on this host's disk: two hosts
        cloned from one image share the names, not that record."""
        def uname(m: _Machine, kernel: str) -> None:
            fake = m.bin / "uname"
            fake.write_text("#!/usr/bin/env bash\ncase \"$1\" in -r) echo " + kernel +
                            " ;; -n) echo box ;; *) echo Linux ;; esac\n", encoding="utf-8")
            fake.chmod(0o755)

        wsl = "5.15.167.4-microsoft-standard-WSL2"
        for shell in self.shells():
            for remote, kernel, host, record, judged in (
                    ("", "6.8.0-1", "box 6.8.0-1", NO_SUCH_PID, True),
                    ("true", "6.8.0-1", "box 6.8.0-1", NO_SUCH_PID, True),
                    ("true", "6.8.0-1", "box 6.8.0-1", None, False),  # a cloned host
                    ("true", "6.8.0-1", "box 6.8.0-1", "77", False),  # its own container
                    ("true", "6.8.0-1", "localhost.localdomain 6.9.7", NO_SUCH_PID, False),
                    ("", "6.8.0-1", "", NO_SUCH_PID, False),
                    ("true", wsl, f"box {wsl}", NO_SUCH_PID, False)):
                with self.subTest(shell=shell, remote=remote, host=host, record=record):
                    m = self.machine(self.ROWS, self.STATES)
                    uname(m, kernel)
                    if record is not None:
                        (m.bin / "pidfile").write_text(record, encoding="utf-8")
                    self._hooks(m, shell, FAKE_ENGINE_REMOTE=remote, FAKE_ENGINE_HOST=host,
                                FAKE_CONMON_PIDFILE=(m.bin / "conmon.pid").as_posix())
                    if judged and sys.platform.startswith("linux"):
                        self.assertTrue(m.compose_calls(), m.runtime_calls())
                    else:
                        self._assert_untouched(m)

    @unittest.skipIf(IS_WINDOWS, "bash .sh leg; Windows runs the .ps1 sibling: "
                     "tests/test_v0297_lifecycle_hooks.py::"
                     "ContainerPidRuleTests::test_the_powershell_rule_off_linux_trusts_the_engine")
    def test_a_mac_never_judges_a_pid(self):
        m = self.machine(self.ROWS, self.STATES)
        uname = m.bin / "uname"
        uname.write_text("#!/usr/bin/env bash\necho Darwin\n", encoding="utf-8")
        uname.chmod(0o755)
        self._hooks(m, "bash")
        self._assert_untouched(m)

    def test_a_dead_pid_on_the_local_engine_is_recovered_on_linux_only(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(self.ROWS, self.STATES)
                self._hooks(m, shell)
                if sys.platform.startswith("linux"):
                    self.assertTrue(m.compose_calls(), m.runtime_calls())
                else:
                    self._assert_untouched(m)

    @unittest.skipUnless(PWSH, "needs PowerShell")
    def test_the_powershell_rule_off_linux_trusts_the_engine(self):
        lib = str(HOOKS / "_lib" / "container-pid.ps1").replace("'", "''")
        body = (f". '{lib}'; function Test-VcoLinuxHost {{ $false }}; "
                f"Test-VcoContainerPidAlive -Runtime podman -ContainerPid {NO_SUCH_PID}")
        proc = subprocess.run([PWSH, *PWSH_BASE_FLAGS, "-Command", body],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.stdout.strip(), "True", proc.stderr)


# ===========================================================================
# (1b) R8 follow-up — a stale install record no longer refuses the session
# ============================================================================


def _make_podman_hold_vco_data(machine: _Machine) -> None:
    """Rewrite the fake podman so the READ-ONLY record reconcile sees VCO's
    containers and volumes under it: the reconcile's UNFILTERED listings
    (``ps -a --format {{.Names}}`` / ``volume ls --format {{.Name}}``) answer
    with ``vco_*`` names. The hooks' own FILTERED ``ps`` calls name a
    container and never match these patterns, so lifecycle behaviour is
    unchanged."""
    script = (machine.bin / "podman").read_text(encoding="utf-8")
    script = script.replace(
        "  ps)\n",
        '  ps)\n    case "$*" in\n'
        '      "-a --format {{.Names}}") echo vco_weaviate; echo vco_local_models; exit 0 ;;\n'
        "    esac\n",
        1,
    )
    script = script.replace(
        "esac\nexit 0",
        'volume)\n  case "$*" in\n'
        '    *"ls"*) echo vco_weaviate_data ;;\n'
        "  esac\n"
        "  exit 0 ;;\n"
        "esac\nexit 0",
        1,
    )
    (machine.bin / "podman").write_text(script, encoding="utf-8")


class StaleRecordHookTests(_TmpCase, _Shells):
    """The record names docker, docker is not installed, only podman exists
    and it holds VCO's containers — the hook acts under podman, says what
    happened in ONE line, and never prints the pin refusal (R8 follow-up;
    before it, every session refused until the next update re-recorded)."""

    def _stale_record_root(self, m: _Machine) -> Path:
        root = m.tmp / "stale-record-clone"
        (root / "vco_lib").mkdir(parents=True)  # what looks_like_orchestrator_root
        (root / ".claude").mkdir()            # accepts as a clone
        containers.runtime_txt_path(root).parent.mkdir(parents=True)
        containers.runtime_txt_path(root).write_text("docker\n", encoding="utf-8")
        return root

    @staticmethod
    def _path_without_docker(m: _Machine) -> str:
        """A PATH with NO docker on it anywhere: every executable of the
        current PATH symlinked into a farm dir, minus docker / docker-compose
        (the host's real docker must never be probed — and its presence would
        flip the scenario from "record names a runtime that is not installed"
        to "installed but refusing"). The fake bin stays first, so the fake
        podman wins over the host's real one."""
        farm = m.tmp / "pathfarm"
        farm.mkdir(exist_ok=True)
        seen = {"podman", "docker", "docker-compose", "podman-compose"}
        for dir_ in os.environ.get("PATH", "").split(os.pathsep):
            if not dir_:
                continue
            try:
                entries = list(Path(dir_).iterdir())
            except OSError:
                continue
            for exe in entries:
                name = exe.name
                if (name in seen or name.startswith("docker")
                        or not exe.is_file() or not os.access(exe, os.X_OK)):
                    continue
                link = farm / name
                if not link.exists():
                    try:
                        link.symlink_to(exe)
                    except OSError:
                        pass
        return f"{m.bin}{os.pathsep}{farm}"

    def test_the_hook_acts_under_podman_when_the_record_names_a_gone_docker(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine([_row("weaviate"), _row("local_models"), _row("code_embed")],
                                 {"vco_weaviate": "missing", "vco_local_models": "running",
                                  "vco_code_embed": "running"})
                _make_podman_hold_vco_data(m)
                root = self._stale_record_root(m)
                env = m.env(VCT_CONTAINER_RUNTIME="", VCT_INSTALL_ROOT=str(root))
                env["PATH"] = self._path_without_docker(m)
                # The stale root has no venv, and a link to a venv's python.exe
                # does not start: Windows took another Python, without PyYAML.
                env["VCT_VENV"] = sys.executable
                if shell == "bash":
                    argv = ["bash", str(HOOKS / "ensure-containers.sh")]
                else:
                    argv = [PWSH, *PWSH_BASE_FLAGS, "-ExecutionPolicy", "Bypass", "-File",
                            str(HOOKS / "ensure-containers.ps1")]
                proc = _to_the_end(m, subprocess.run(
                    argv, env=env, capture_output=True, text=True, timeout=180, cwd=str(REPO_ROOT)))
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                both = proc.stdout + proc.stderr
                # NOT the pin refusal: the stack is running under podman.
                self.assertNotIn("VCO will NOT drive", both)
                self.assertNotIn("; skipping\n", both, both)
                # ONE line says what happened (the reconcile's reason).
                lines = [ln for ln in both.splitlines() if "stale runtime record" in ln]
                self.assertEqual(len(set(lines)), 1, both)
                self.assertIn("docker is not installed", lines[0])
                self.assertIn("podman", lines[0])
                # And it ACTED under podman: the missing managed service is
                # composed up, the running ones are only inspected.
                calls = m.compose_calls()
                self.assertEqual(len(calls), 1, f"{calls}\n{both}")
                _assert_explicit_managed_only(self, calls[0], ["weaviate"],
                                              forbidden=("local_models",))
                self.assertFalse([c for c in m.runtime_calls() if c[0] == "rm"],
                                 m.runtime_calls())
                # The record itself is untouched — the next update re-records it.
                self.assertEqual(containers.runtime_txt_path(root).read_text(
                    encoding="utf-8").strip(), "docker")


class VerifyContainerPortsZombieGateTests(_TmpCase, _Shells):
    """`verify-container-ports.{sh,ps1}` — the second zombie-recovery site.

    Both shells: the hook checks a container's PID before its port and never
    probes a DEAD one (v0.2.97), and these cases use only zombie (dead-PID)
    or missing containers, so neither the bash `curl` nor the PowerShell
    Invoke-WebRequest / TcpClient probe reaches any port (the managed rows
    are on the unroutable port 9 besides)."""

    def test_an_adopted_zombie_is_never_removed(self):
        if IS_WINDOWS:
            return self.left_alone(DOGFOOD_ROWS, {"vco_weaviate": "zombie"}, _run_verify)
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(DOGFOOD_ROWS, {"vco_weaviate": "zombie"})
                proc = _run_verify(m, shell)
                self.assertIn("zombie state(s) detected", proc.stdout, proc.stderr)
                self.assertFalse([c for c in m.runtime_calls() if c[0] == "rm"], m.runtime_calls())
                self.assertEqual(m.compose_calls(), [])
                self.assertIn("vco_weaviate is not VCO-managed", proc.stdout)

    def test_a_managed_zombie_is_recreated_alone_with_no_deps(self):
        if IS_WINDOWS:
            return self.left_alone(SENTINEL_MANAGED, {"vco_weaviate": "zombie"}, _run_verify)
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(SENTINEL_MANAGED, {"vco_weaviate": "zombie"})
                proc = _run_verify(m, shell)
                self.assertIn(["rm", "--force", "vco_weaviate"], m.runtime_calls(), proc.stdout + proc.stderr)
                calls = m.compose_calls()
                self.assertEqual(len(calls), 1, f"{calls}\n{proc.stdout}")
                _assert_explicit_managed_only(self, calls[0], ["weaviate"], forbidden=("local_models",))


# ===========================================================================
# (3) R7a F3 — no row = ownership unknown: a zombie is started, never removed
# ===========================================================================

def _run_verify(machine: _Machine, shell: str, **env) -> subprocess.CompletedProcess:
    """`verify-container-ports.{sh,ps1}`. Only DEAD-PID (zombie) or missing
    containers are used here: the hook checks the PID first and never probes
    a dead container's port, so no test reaches a real service; the rows'
    ports are unroutable (9) where a row exists."""
    if shell == "bash":
        argv = ["bash", str(HOOKS / "verify-container-ports.sh")]
    else:
        argv = [PWSH, *PWSH_BASE_FLAGS, "-ExecutionPolicy", "Bypass", "-File",
                str(HOOKS / "verify-container-ports.ps1")]
    return _to_the_end(machine, subprocess.run(
        argv, env=machine.env(**env), capture_output=True, text=True, timeout=180, cwd=str(REPO_ROOT)))


#: VCO-managed rows on an unroutable port: a probe (if any) is refused locally.
SENTINEL_MANAGED = [_row("weaviate", port=9), _row("local_models", port=9), _row("code_embed", port=9)]


class NoRowZombieTests(_TmpCase, _Shells):
    """R7a F3: with NO service_endpoints row (registry unavailable, the window
    before the root update) a zombie `vco_*` container may be the legacy
    compose project's, on a bind the installer's compose does not mount — an
    `rm` + compose would bring it back on the installer's EMPTY default
    volume. Both zombie-recovery hooks start it by name, never remove it."""

    def test_ensure_containers_starts_a_rowless_zombie_and_never_removes_it(self):
        if IS_WINDOWS:
            return self.left_alone(None, {
                "vco_weaviate": "running", "vco_local_models": "zombie", "vco_code_embed": "running"}, _run_hook)
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(None, {"vco_weaviate": "running", "vco_local_models": "zombie",
                                        "vco_code_embed": "running"})
                proc = _run_hook(m, shell)
                rt = m.runtime_calls()
                self.assertFalse([c for c in rt if c[0] == "rm"], f"{rt}\n{proc.stdout}\n{proc.stderr}")
                self.assertIn(["start", "vco_local_models"], rt, proc.stdout + proc.stderr)
                self.assertEqual(m.compose_calls(), [], proc.stdout)

    def test_verify_container_ports_never_removes_a_rowless_zombie(self):
        if IS_WINDOWS:
            return self.left_alone(None, {"vco_weaviate": "zombie"}, _run_verify)
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(None, {"vco_weaviate": "zombie"})
                proc = _run_verify(m, shell)
                self.assertIn("zombie state(s) detected", proc.stdout, proc.stderr)
                self.assertFalse([c for c in m.runtime_calls() if c[0] == "rm"], m.runtime_calls())
                self.assertEqual(m.compose_calls(), [])
                self.assertIn("vco_weaviate is not VCO-managed", proc.stdout)


# ===========================================================================
# (3b) verify-container-ports' run log (docs/features/03-agents-skills-hooks.md)
# ===========================================================================

class VerifyContainerPortsLogTests(_TmpCase, _Shells):
    """Every run of `verify-container-ports.{sh,ps1}` appends ONE JSON line
    to `<project>/.claude/logs/container_port_check.jsonl` (<project> =
    CLAUDE_PROJECT_DIR — here a temp project): timestamp, runtime, each
    service's result and the action taken. Soft-fails when it cannot write.
    Containers are zombie (dead PID, never probed) or running on the
    unroutable row port 9, so no probe reaches a real service."""

    def _project(self, m: _Machine) -> Path:
        project = m.tmp / "project"
        project.mkdir(exist_ok=True)
        return project

    def _log(self, project: Path) -> list[dict]:
        path = project / ".claude" / "logs" / "container_port_check.jsonl"
        if not path.exists():
            return []
        return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def test_a_clean_run_logs_each_services_result_and_no_action(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(SENTINEL_MANAGED, {"vco_local_models": "running"})
                project = self._project(m)
                proc = _run_verify(m, shell, CLAUDE_PROJECT_DIR=str(project))
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                lines = self._log(project)
                self.assertEqual(len(lines), 1, f"{lines}\n{proc.stdout}\n{proc.stderr}")
                rec = lines[0]
                self.assertRegex(rec["timestamp"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
                self.assertEqual(rec["hook"], "verify-container-ports")
                self.assertEqual(rec["runtime"], "podman")
                self.assertEqual(rec["action"], "none")
                # A live PID whose port does not answer (row port 9) is "slow".
                self.assertEqual(rec["services"]["local_models"],
                                 {"result": "slow", "container": "vco_local_models", "port": 9})
                self.assertEqual(rec["services"]["weaviate"], {"result": "absent"})
                self.assertEqual(rec["services"]["code_embed"], {"result": "absent"})
                self.assertNotIn("recovery", rec)

    def test_a_recovery_logs_the_zombie_and_what_was_done(self):
        if IS_WINDOWS:
            return self.left_alone(SENTINEL_MANAGED, {"vco_weaviate": "zombie"}, _run_verify)
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(SENTINEL_MANAGED, {"vco_weaviate": "zombie"})
                project = self._project(m)
                proc = _run_verify(m, shell, CLAUDE_PROJECT_DIR=str(project))
                lines = self._log(project)
                self.assertTrue(lines, proc.stdout + proc.stderr)
                last = lines[-1]
                self.assertEqual(last["action"], "recovered", lines)
                self.assertEqual(last["services"]["weaviate"],
                                 {"result": "zombie", "container": "vco_weaviate", "port": 9})
                self.assertEqual(len(last["recovery"]), 1, last)
                step = last["recovery"][0]
                self.assertEqual((step["container"], step["service"], step["action"]),
                                 ("vco_weaviate", "weaviate", "recreated"), last)
                self.assertIn("weaviate", step["detail"])
                # Both shells re-run themselves detached under the session
                # lock (R8 G3): the detection run logs first, the re-run
                # logs the recovery.
                self.assertEqual([r["action"] for r in lines], ["waiting_for_session_lock", "recovered"])

    def test_an_adopted_zombie_is_logged_as_left_as_is(self):
        if IS_WINDOWS:
            return self.left_alone(DOGFOOD_ROWS, {"vco_weaviate": "zombie"}, _run_verify)
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(DOGFOOD_ROWS, {"vco_weaviate": "zombie"})
                project = self._project(m)
                _run_verify(m, shell, CLAUDE_PROJECT_DIR=str(project))
                last = self._log(project)[-1]
                self.assertEqual(last["action"], "recovered")
                self.assertEqual(last["recovery"][0]["action"], "left_as_is")
                self.assertEqual(last["recovery"][0]["detail"], "not VCO-managed")

    def test_a_skipped_run_names_why(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(SENTINEL_MANAGED, {})
                project = self._project(m)
                # A pinned runtime that does not answer (a fake `docker` that
                # fails every call, first on PATH — the host's is never run):
                # the resolver refuses the pin.
                fake_docker = m.bin / "docker"
                fake_docker.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
                fake_docker.chmod(0o755)
                proc = _run_verify(m, shell, CLAUDE_PROJECT_DIR=str(project),
                                   VCT_CONTAINER_RUNTIME="docker")
                lines = self._log(project)
                self.assertEqual(len(lines), 1, f"{lines}\n{proc.stdout}\n{proc.stderr}")
                self.assertEqual(lines[0]["action"], "skipped", f"{lines}\n{proc.stdout}\n{proc.stderr}")
                self.assertTrue(lines[0].get("reason"), lines[0])

    def test_an_unwritable_log_changes_nothing_the_hook_does(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(SENTINEL_MANAGED, {"vco_weaviate": "zombie"})
                project = self._project(m)
                (project / ".claude").write_text("a file where the log directory would go\n")
                proc = _run_verify(m, shell, CLAUDE_PROJECT_DIR=str(project))
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                if IS_WINDOWS:
                    # No recovery there (a PID in the engine's VM says nothing):
                    # the hook must ask exactly what it asks with a log it can write.
                    other = self.machine(SENTINEL_MANAGED, {"vco_weaviate": "zombie"})
                    _run_verify(other, shell, CLAUDE_PROJECT_DIR=str(self._project(other)))
                    self.assertTrue(m.runtime_calls(), proc.stdout + proc.stderr)
                    self.assertEqual(m.runtime_calls(), other.runtime_calls(), proc.stdout + proc.stderr)
                else:
                    self.assertIn(["rm", "--force", "vco_weaviate"], m.runtime_calls(), proc.stdout + proc.stderr)
                    self.assertEqual(len(m.compose_calls()), 1, proc.stdout)
                self.assertTrue((project / ".claude").is_file())


# ===========================================================================
# (4) R7a F10 — the two container hooks are serialised, reconcile first
# ===========================================================================

class _HeldSessionLock:
    """Hold the per-user session lock (the file `service_lifecycle
    session-lock-path` names under the machine's VCT_STATE_DIR) for
    *seconds*, from a thread, then write `RELEASED` into the runtime log —
    so the order of the hook's calls relative to the release is visible."""

    def __init__(self, machine: _Machine, seconds: float):
        import fcntl
        import threading

        lock = machine.state / "locks" / "container-session.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(lock, "a", encoding="utf-8")  # noqa: SIM115 - held across the thread
        fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
        self._log = machine.rt_log
        self._thread = threading.Timer(seconds, self._release)
        self._thread.start()

    def _release(self):
        import fcntl

        with open(self._log, "a", encoding="utf-8") as fh:
            fh.write("RELEASED\n")
        fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        self._fh.close()

    def join(self):
        self._thread.join()


@unittest.skipIf(IS_WINDOWS, "the test holds the lock with fcntl")
class SessionLockTests(_TmpCase, _Shells):
    def test_ensure_containers_waits_for_the_lock_before_its_reconcile(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(DOGFOOD_ROWS, {"vco_weaviate": "running", "vco_local_models": "running",
                                                "vco_code_embed": "running"})
                held = _HeldSessionLock(m, 3.0)
                proc = _run_hook(m, shell)
                held.join()
                rt = m.runtime_calls()
                self.assertIn(["RECONCILE"], rt, proc.stdout + proc.stderr)
                self.assertLess(rt.index(["RELEASED"]), rt.index(["RECONCILE"]), rt)

    def test_verify_recovers_only_after_the_lock_and_the_reconcile(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(SENTINEL_MANAGED, {"vco_weaviate": "zombie"})
                held = _HeldSessionLock(m, 3.0)
                proc = _run_verify(m, shell)
                held.join()
                rt = m.runtime_calls()
                self.assertIn(["rm", "--force", "vco_weaviate"], rt, proc.stdout + proc.stderr)
                released, reconciled = rt.index(["RELEASED"]), rt.index(["RECONCILE"])
                removed = rt.index(["rm", "--force", "vco_weaviate"])
                self.assertLess(released, reconciled, rt)
                self.assertLess(reconciled, removed, rt)
                calls = m.compose_calls()
                self.assertEqual(len(calls), 1, f"{calls}\n{proc.stdout}")
                _assert_explicit_managed_only(self, calls[0], ["weaviate"], forbidden=("local_models",))

    def test_verify_removes_nothing_when_the_rows_could_not_be_rechecked(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(SENTINEL_MANAGED, {"vco_weaviate": "zombie"})
                proc = _run_verify(m, shell, FAKE_RECONCILE_EXIT="3")
                self.assertIn(["RECONCILE"], m.runtime_calls(), proc.stdout + proc.stderr)
                self.assertFalse([c for c in m.runtime_calls() if c[0] == "rm"], m.runtime_calls())
                self.assertEqual(m.compose_calls(), [])
                self.assertIn("could not be re-checked", proc.stdout)

    def test_one_reconcile_serves_both_hooks(self):
        """Whichever hook holds the lock first reconciles; the other reads
        the rows it corrected (the stamp) instead of a second reconcile."""
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(SENTINEL_MANAGED, {"vco_weaviate": "zombie"})
                _run_hook(m, shell)
                proc = _run_verify(m, shell)
                self.assertEqual(m.runtime_calls().count(["RECONCILE"]), 1,
                                 f"{m.runtime_calls()}\n{proc.stdout}")


# ===========================================================================
# (7) the boot / GPU wrapper
# ===========================================================================

class WrapperServiceListTests(_TmpCase, _Shells):
    def test_a_pinned_runtime_that_is_down_starts_nothing_at_boot(self):
        """v0.2.97 (supersedes PR-12 "Bug B"): the boot wrapper follows THE
        pin rule. VCT_CONTAINER_RUNTIME pins docker, docker does not answer
        (a fake that fails every call, first on PATH), podman is up: the
        wrapper exits 3 with ONE line naming the pin and the fix, and
        composes / starts nothing under podman."""
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine([_row("weaviate"), _row("local_models"), _row("code_embed")], {})
                docker = m.bin / "docker"
                docker.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
                docker.chmod(0o755)
                proc = _run_wrapper(m, shell, [], VCT_CONTAINER_RUNTIME="docker")
                self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
                self.assertEqual(m.compose_calls(), [], proc.stdout)
                self.assertFalse([c for c in m.runtime_calls() if c and c[0] in ("start", "compose", "run")],
                                 m.runtime_calls())
                both = proc.stdout + proc.stderr
                lines = [ln for ln in both.splitlines() if "pinned to docker by VCT_CONTAINER_RUNTIME" in ln]
                self.assertEqual(len(set(lines)), 1, both)
                self.assertIn("starting nothing", lines[0])
                self.assertNotIn("no container runtime found", both)

    def test_an_explicit_request_for_adopted_services_composes_nothing(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(DOGFOOD_ROWS, {})
                proc = _run_wrapper(m, shell, ["start", "weaviate", "local_models"])
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(m.compose_calls(), [], proc.stdout)
                self.assertIn("never composed", proc.stdout)

    def test_an_empty_caller_list_is_no_compose_call(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine([_row("weaviate"), _row("local_models"), _row("code_embed")], {})
                proc = _run_wrapper(m, shell, [], VCO_COMPOSE_SERVICES="")
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(m.compose_calls(), [], proc.stdout)

    def test_boot_path_composes_managed_and_starts_adopted_by_name(self):
        rows = [DOGFOOD_ROWS[0], _row("local_models"), _row("code_embed")]
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine(rows, {})
                proc = _run_wrapper(m, shell, [])
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                calls = m.compose_calls()
                self.assertEqual(len(calls), 1, f"{calls}\n{proc.stdout}\n{proc.stderr}")
                # CPU host (fake nvidia-smi fails): code_embed is dropped, as the
                # profile-less whole-stack `up` always left it out.
                _assert_explicit_managed_only(self, calls[0], ["local_models"], forbidden=("weaviate",))
                self.assertIn("docker-compose.yml", calls[0])
                self.assertIn(["start", "vco_weaviate"], m.runtime_calls())

    def test_without_a_working_dir_the_installer_compose_is_the_default(self):
        """The launcher calls the wrapper with no VCT_STACK_WORKING_DIR: the
        installer's infrastructure/ must win over the legacy compose home."""
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine([_row("weaviate"), _row("local_models"), _row("code_embed")], {})
                root = m.tmp / "orch"
                (root / "infrastructure").mkdir(parents=True)
                (root / "infrastructure" / "docker-compose.yml").write_text("services: {}\n")
                (root / "claude_mcp_servers").mkdir()
                (root / "claude_mcp_servers" / "compose.yaml").write_text("services: {}\n")
                env = m.env(VCT_ORCHESTRATOR_ROOT=str(root))
                env.pop("VCT_STACK_WORKING_DIR")
                argv = (["bash", str(WRAPPER_SH), "start"] if shell == "bash" else
                        [PWSH, *PWSH_BASE_FLAGS, "-ExecutionPolicy", "Bypass", "-File",
                         str(WRAPPER_PS1), "start"])
                proc = subprocess.run(argv, env={**env, "VCO_COMPOSE_SERVICES": "weaviate"},
                                      capture_output=True, text=True, timeout=180, cwd=str(m.tmp))
                self.assertIn(f"working_dir={root / 'infrastructure'}", proc.stdout, proc.stderr)
                calls = m.compose_calls()
                self.assertEqual(len(calls), 1, f"{calls}\n{proc.stdout}")
                self.assertIn("docker-compose.yml", calls[0])
                _assert_explicit_managed_only(self, calls[0], ["weaviate"], forbidden=("local_models",))

    def test_a_caller_list_is_intersected_with_the_managed_services(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                m = self.machine([DOGFOOD_ROWS[0], _row("local_models"), _row("code_embed")], {})
                proc = _run_wrapper(m, shell, ["weaviate", "local_models"])
                calls = m.compose_calls()
                self.assertEqual(len(calls), 1, f"{calls}\n{proc.stdout}")
                _assert_explicit_managed_only(self, calls[0], ["local_models"], forbidden=("weaviate",))
                # an explicit list never starts adopted containers
                self.assertNotIn(["start", "vco_weaviate"], m.runtime_calls())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
