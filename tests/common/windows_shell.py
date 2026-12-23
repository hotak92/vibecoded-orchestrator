# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Let a test written for a POSIX shell RUN on Windows (v0.2.113).

``tests/conftest.py`` calls :func:`install` on Windows; elsewhere nothing here
does anything. These rules all apply ONLY to a call written in
``tests/``. A call made by product code reaches Windows unchanged, so a product
that starts a bare ``bash`` still fails its test there, as it fails its user.

* ``bash`` / ``sh`` (also ``/bin/bash`` ...) is Git for Windows' one. A bare
  ``bash`` is WSL's launcher, which cannot open a Windows path.
* A ``#!`` file the test wrote starts through its interpreter, and gets a twin
  Windows can start (:func:`add_windows_twin`) for the product code that starts it.
* A hand-made child ``env`` still carries the variables Windows gives every
  process. Without ``SystemRoot`` a child has no sockets and no .NET.
* ``<venv>/bin/python``, written or linked, is also ``<venv>/Scripts/python.exe``.
* A program the test put first on ``PATH`` is first in Git Bash too, whose
  starter puts its own ``curl``, ``git``, ``python`` ... in front.
* The temp folder has its long name (``C:\\Users\\RUNNER~1`` on a CI machine).
* Text is UTF-8 with ``\\n``: read from a child, sent to it, written as a fixture.
"""
from __future__ import annotations

import functools
import importlib.util
import io
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Mapping, Optional

from vco_lib.windows_bash import find_bash

WINDOWS = sys.platform == "win32"
_TESTS = os.path.normcase(str(Path(__file__).resolve().parent.parent)) + os.sep
_HERE = os.path.normcase(os.path.abspath(__file__))
_PLUMBING = frozenset(os.path.normcase(os.path.abspath(m.__file__ or ""))
                      for m in (subprocess, shutil, functools, pathlib)) | {_HERE}
_POSIX_SHELLS = {f"{folder}{name}": name for folder in ("", "/bin/", "/usr/bin/")
                 for name in ("bash", "sh")}
#: npm installs these as ``<name>.cmd``.
_NPM_PROGRAMS = frozenset({"claude", "npm", "npx", "pnpm", "yarn"})
#: What CreateProcess gives every ordinary process on Windows.
_WINDOWS_ENV = ("SystemRoot", "SystemDrive", "windir", "ComSpec", "PATHEXT", "TEMP", "TMP",
                "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE")


def called_from_a_test() -> bool:
    """Whether the first frame outside the plumbing is a file of ``tests/``."""
    frame = sys._getframe(1)
    while frame is not None:
        name = os.path.normcase(os.path.abspath(frame.f_code.co_filename))
        if name not in _PLUMBING:
            return name.startswith(_TESTS)
        frame = frame.f_back
    return False


def _shell(name: str) -> Optional[str]:
    bash = find_bash()
    if bash is None:
        return None
    if name == "bash":
        return bash
    shell = Path(bash).with_name("sh.exe")
    return str(shell) if shell.is_file() else None


def _shebang(program: str) -> "list[str] | None":
    """The interpreter argv of a ``#!`` file, or ``None`` when it is not one."""
    try:
        with open(program, "rb") as fh:
            first = fh.readline(400)
    except OSError:
        return None
    if not first.startswith(b"#!"):
        return None
    words = first[2:].decode("utf-8", "replace").strip()
    if "python" in words.lower():
        return [sys.executable]
    shell = _shell("bash")
    return [shell] if shell else None


def _script_with_slashes(argv: "list[str]") -> "list[str]":
    """Bash builds ``${0%/*}`` from the script path: give it with ``/``."""
    for i, arg in enumerate(argv[1:], start=1):
        if arg.startswith("-") and "c" in arg and not arg.startswith("--"):
            return argv
        if not arg.startswith("-"):
            return [*argv[:i], arg.replace("\\", "/"), *argv[i + 1:]] if ":\\" in arg[:3] else argv
    return argv


def windows_argv(args: Any) -> Any:
    """``args`` as the test meant it, startable by Windows."""
    if isinstance(args, (str, bytes, os.PathLike)) or not args:
        return args
    argv = [os.fspath(a) for a in args]
    if not all(isinstance(a, str) for a in argv):
        return args
    shell = _shell(_POSIX_SHELLS[argv[0]]) if argv[0] in _POSIX_SHELLS else None
    if shell:
        argv[0] = shell
    elif argv[0] == "python3":  # Windows has the Store's placeholder under that name
        argv[0] = sys.executable
    elif not Path(argv[0]).suffix or Path(argv[0]).suffix in (".sh", ".py"):
        interpreter = _shebang(argv[0]) if os.path.isfile(argv[0]) else None
        if interpreter:
            argv = [*interpreter, *argv]
    if Path(argv[0]).name.lower() in ("bash.exe", "sh.exe"):
        argv = _script_with_slashes(argv)
    return argv


def windows_env(env: Mapping[str, str]) -> "dict[str, str]":
    """``env`` plus the variables every Windows process has. A sandboxed
    ``HOME`` is the sandboxed ``USERPROFILE`` too, also where the test copied
    the real one along with the rest of ``os.environ``."""
    have = {k.upper() for k in env}
    out = dict(env)
    for name in _WINDOWS_ENV:
        if name.upper() not in have and name in os.environ:
            out[name] = os.environ[name]
    inherited = env.get("USERPROFILE") == os.environ.get("USERPROFILE") \
        and env.get("HOME") != os.environ.get("HOME")
    if "HOME" in have and ("USERPROFILE" not in have or inherited):
        out["USERPROFILE"] = out["HOME"]
    return out


def _with_vco_python(argv: Any, env: Mapping[str, str]) -> "dict[str, str]":
    """``env`` for a ``.ps1`` hook: this interpreter is the VCO venv unless the
    test says otherwise. On Windows a hook starts every background program
    through that Python and refuses loudly without one. Conftest names this
    checkout as the install root; on a CI machine it has no ``.venv``."""
    have = {k.upper() for k in env}
    root = env.get("VCT_INSTALL_ROOT")
    other_root = root and os.path.normcase(os.path.abspath(root)) != os.path.dirname(_TESTS.rstrip(os.sep))
    if have & {"VCT_VENV", "VCO_FIND_PYTHON_PATH_ONLY"} or other_root \
            or not any(str(a).endswith(".ps1") for a in argv):
        return dict(env)
    return {**env, "VCT_VENV": sys.executable}


def native_path(text: str) -> str:
    """A path a script printed, in this OS's own form. Git Bash says
    ``/c/Users/u`` or ``C:\\Users\\u/bin/python`` for ``C:\\Users\\u\\bin\\python``."""
    if not WINDOWS:
        return text
    from vco_lib.paths import msys_drive_path_to_windows  # noqa: PLC0415

    return msys_drive_path_to_windows(text) or text.replace("/", "\\")


def git_bash_path(path: "str | os.PathLike[str]") -> str:
    """``path`` as a shell script writes an absolute path: ``/c/Users/u`` on
    Windows, unchanged elsewhere. For text a test puts INTO a script."""
    text = os.fspath(path)
    if not WINDOWS or text[1:2] != ":":
        return text
    return f"/{text[0].lower()}{text[2:]}".replace("\\", "/")


def startable(script: Path) -> Path:
    """What a program other than a shell starts for the ``#!`` file ``script``."""
    return add_windows_twin(script) if WINDOWS else script


def _keep_path_order(env: Mapping[str, str], inherited: "frozenset[str]") -> "dict[str, str]":
    """``env`` in which Git Bash finds first what the test put first on ``PATH``."""
    path = next((v for k, v in env.items() if k.upper() == "PATH"), "")
    added = [d for d in path.split(os.pathsep) if d[1:3] == ":\\" and d.lower() not in inherited]
    if not added or "BASH_ENV" in env:
        return dict(env)
    front = ":".join(f"/{d[0].lower()}{d[2:]}".replace("\\", "/") for d in added)
    return {**env, "VCO_TEST_PATH_FIRST": front, "BASH_ENV": Path(_HERE).with_name("git_bash_path.sh").as_posix()}


def install() -> None:
    """Apply the module's rules in this process. Windows only, once."""
    if not WINDOWS or getattr(subprocess.Popen.__init__, "_vco_windows_shell", False):
        return
    real_init, real_which, real_write, real_symlink, real_read = (
        subprocess.Popen.__init__, shutil.which, Path.write_text, os.symlink, Path.read_text)
    tempfile.tempdir = os.environ["TEMP"] = os.environ["TMP"] = os.path.realpath(tempfile.gettempdir())
    inherited = frozenset(d.lower() for d in os.environ.get("PATH", "").split(os.pathsep))

    @functools.wraps(real_init)
    def popen_init(self: Any, args: Any, *rest: Any, **kwargs: Any) -> None:
        if called_from_a_test():
            if not kwargs.get("shell") and not kwargs.get("executable"):
                args = windows_argv(args)
            if kwargs.get("env") is not None:
                kwargs["env"] = windows_env(kwargs["env"])
            if isinstance(args, list):
                kwargs["env"] = _with_vco_python(args, kwargs.get("env") or os.environ)
            if isinstance(args, list) and Path(str(args[0])).name.lower() in ("bash.exe", "sh.exe"):
                kwargs["env"] = _keep_path_order(kwargs.get("env") or os.environ, inherited)
            if (kwargs.get("text") or kwargs.get("universal_newlines")) \
                    and not kwargs.get("encoding"):
                kwargs["encoding"] = "utf-8"
                kwargs["errors"] = kwargs.get("errors") or "backslashreplace"
        real_init(self, args, *rest, **kwargs)
        if isinstance(self.stdin, io.TextIOWrapper) and called_from_a_test():
            self.stdin.reconfigure(newline="\n")

    @functools.wraps(real_which)
    def which(cmd: Any, mode: int = os.F_OK | os.X_OK, path: Any = None) -> Any:
        if path is None and cmd in _POSIX_SHELLS and called_from_a_test():
            return _shell(_POSIX_SHELLS[cmd])
        found = real_which(cmd, mode, path)
        if found is None and path is None and called_from_a_test() and (bash := _shell("bash")):
            # `cat`, `dirname`, ...: Git's own, also where they are not on PATH.
            git_tool = Path(bash).parents[1] / "usr" / "bin" / f"{cmd}.exe"
            found = str(git_tool) if git_tool.is_file() else None
        return found

    @functools.wraps(real_write)
    def write_text(self: Path, data: str, encoding: Any = None, errors: Any = None,
                   newline: Any = None) -> int:
        if called_from_a_test():
            encoding, newline = encoding or "utf-8", "\n" if newline is None else newline
            written = real_write(self, data, encoding=encoding, errors=errors, newline=newline)
            if data.startswith("#!") and not self.suffix and ".claude" not in self.parts:
                add_windows_twin(self)
            elif (stub := _venv_python(self)) is not None:  # only has to exist
                stub.parent.mkdir(exist_ok=True)
                stub.write_bytes(data.encode("utf-8"))
            return written
        return real_write(self, data, encoding=encoding, errors=errors, newline=newline)

    @functools.wraps(real_read)
    def read_text(self: Path, encoding: Any = None, *rest: Any, **kwargs: Any) -> str:
        if encoding is None and called_from_a_test():
            encoding = "utf-8"
        return real_read(self, encoding, *rest, **kwargs)

    @functools.wraps(real_symlink)
    def symlink(src: Any, dst: Any, *rest: Any, **kwargs: Any) -> None:
        real_symlink(src, dst, *rest, **kwargs)
        link = Path(os.fspath(dst))
        stub = _venv_python(link) if called_from_a_test() else None
        # A venv's python.exe reads pyvenv.cfg beside ITSELF: start it by its own path.
        if stub is not None and link.is_file():
            _write_relay(stub, os.path.join(link.parent, os.fspath(src)))

    from vco_lib import console_text  # noqa: PLC0415

    real_harden = console_text.harden_stdio

    @functools.wraps(real_harden)
    def harden_stdio(*args: Any, **kwargs: Any) -> None:
        # A CLI's main() called in this process must not turn pytest's own
        # capture into ASCII.
        if args or kwargs or not type(sys.stdout).__module__.startswith("_pytest"):
            real_harden(*args, **kwargs)

    setattr(console_text, "harden_stdio", harden_stdio)
    setattr(popen_init, "_vco_windows_shell", True)
    setattr(subprocess.Popen, "__init__", popen_init)
    setattr(shutil, "which", which)
    setattr(os, "symlink", symlink)
    setattr(Path, "write_text", write_text)
    setattr(Path, "read_text", read_text)


def add_windows_twin(script: Path) -> Path:
    """The file Windows starts for the ``#!`` program ``script``: ``<name>.exe``
    beside it, or ``<name>.cmd`` for the programs npm installs as a ``.cmd``
    (an ``.exe`` would hide a product that cannot start one)."""
    interpreter = (_shebang(str(script)) or [sys.executable])[0]
    if script.name in _NPM_PROGRAMS:
        twin = script.with_name(script.name + ".cmd")
        twin.write_bytes(f'@"{interpreter}" "%~dp0{script.name}" %*\r\n'.encode("utf-8"))
        return twin
    twin = _venv_python(script) or script.with_name(script.name + ".exe")
    return _write_relay(twin, interpreter, script.as_posix())


def _venv_python(program: Path) -> Optional[Path]:
    """``Scripts/python.exe`` of the fake venv whose ``bin/python`` is
    ``program``: where a Windows venv has its interpreter. Else ``None``."""
    venv = program.parent.parent
    if program.name in ("python", "python3") and program.parent.name == "bin" \
            and "venv" in venv.name.lower():
        return venv / "Scripts" / "python.exe"
    return None


def _write_relay(exe: Path, *command: str) -> Path:
    """A real ``.exe`` that runs ``command`` with its own arguments added."""
    exe.parent.mkdir(parents=True, exist_ok=True)
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        # noglob: started by a Windows program, Git's bash expands the braces and
        # stars of its arguments ({{.State.Pid}} arrived as .State.Pid).
        archive.writestr("__main__.py", "import os, subprocess, sys\n"
                         "os.environ['MSYS'] = (os.environ.get('MSYS', '') + ' noglob').strip()\n"
                         f"command = {command!r}\n"
                         # The one program a fake interpreter does not stand in
                         # for: it starts a hook's background programs, and the
                         # fake must see THOSE.
                         "if sys.argv[1:2] == ['-I'] and 'windowless_spawn.py' in sys.argv[2] \\\n"
                         "        and not os.environ.get('VCO_TEST_FAKE_SEES_ALL'):\n"
                         f"    command = ({sys.executable!r},)\n"
                         "sys.exit(subprocess.call([*command, *sys.argv[1:]]))\n")
    exe.write_bytes(_console_launcher() + f'#!"{sys.executable}"\n'.encode("utf-8")
                    + packed.getvalue())
    return exe


@functools.lru_cache(maxsize=1)
def _console_launcher() -> bytes:
    """The console launcher pip puts in front of every entry-point script."""
    spec = importlib.util.find_spec("pip")
    folder = Path(str(spec.origin)).parent / "_vendor" / "distlib" if spec else Path()
    name = "t64-arm.exe" if os.environ.get("PROCESSOR_ARCHITECTURE") == "ARM64" else "t64.exe"
    return (folder / name).read_bytes()
