# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The native ``llama-server`` launch descriptor (v0.2.111 PN-2).

Python owns every router argument and writes ``launch.json`` beside the native
preset in VCO's model directory. The hub supervisor executes that descriptor;
it does not grow a second list of llama-server flags. The container remains
the reference behavior: :func:`native_launch_descriptor` substitutes the host
executable and preset path, chooses the host working directory, and differs in
exactly two more ``argv`` values:

* ``--host`` is :func:`native_host`: ``0.0.0.0`` on Windows and macOS, the
  only OSes the native server runs on today (owner ruling 2026-12-16): there
  the container engine runs in a VM, and a container (code_embed, a module)
  reaches the host as ``host.containers.internal`` — never the host's
  loopback (repo precedent: the hub's widen, vct-hub ``module_supervisor.rs``
  "REAL BIND CONTRACT"). The server is key-gated (``--api-key-file``), so the
  wider bind exposes nothing unauthenticated but ``/health``. Anywhere else
  (Linux, where no native server runs and containers use the compose network)
  it stays ``127.0.0.1``.
* ``--port`` is the ``local_models`` endpoint row's HOST port (default 11435,
  :func:`vco_lib.service_endpoints.machine_service_urls`), passed in by the
  caller — the port every client's ``LOCAL_MODELS_URL`` names. The container
  listens on :data:`~vco_lib.local_model_server.preset.CONTAINER_PORT` (11434)
  only because compose publishes it on the row's port.
* ``--api-key-file`` is the HOST path of the machine's key
  (:func:`vco_lib.local_model_server.api_key.key_path`); the container reads
  the same file mounted read-only at
  :data:`~vco_lib.local_model_server.api_key.CONTAINER_KEY_PATH`. The key
  itself is never in ``argv`` or ``launch.json`` — only its path.

The JSON object has exactly ``exe``, ``argv``, ``env``, ``cwd`` and ``port``.
``argv`` excludes ``exe`` and keeps each argument as its own array item, so a
path containing spaces needs no quoting or shell. ``env`` contains explicit
environment overrides only (empty when the child inherits its supervisor's
environment); ``cwd`` defaults to the executable's directory, where a native
build's bundled runtime libraries live.

Where the supervisor finds things (v0.2.111 PN-5) is decided HERE and only
here: ``python -m vco_lib.local_model_server.launch paths --json`` prints the
descriptor path, the native runtime root (an ``exe`` outside it is refused) and
the supervisor's pid file. The hub asks once per session instead of carrying a
second copy of the path rules.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional, Sequence

from vco_lib.atomic import atomic_write_json

__all__ = [
    "LAUNCH_FILENAME",
    "MODELS_MAX",
    "NATIVE_PRESET_FILENAME",
    "NATIVE_HOST_LOOPBACK",
    "NATIVE_HOST_VM",
    "PID_FILENAME",
    "RUNTIME_DIRNAME",
    "LaunchDescriptor",
    "launch_path",
    "main",
    "native_host",
    "native_launch_descriptor",
    "native_paths",
    "pid_path",
    "runtime_root",
    "write_native_launch",
    "write_native_preset",
]

LAUNCH_FILENAME = "launch.json"
NATIVE_PRESET_FILENAME = "models.ini"
#: :func:`native_host`'s two answers (module docstring).
NATIVE_HOST_LOOPBACK = "127.0.0.1"
NATIVE_HOST_VM = "0.0.0.0"
#: ``sys.platform`` values whose container engine runs in a VM, so a container
#: reaches a host server only on a non-loopback interface.
_VM_ENGINE_PLATFORMS = ("win32", "darwin")
MODELS_MAX = 4
#: ``<vct root>/local-models-runtime`` — the native ``llama-server`` builds,
#: one directory per backend (beside the model dir ``local-models``).
RUNTIME_DIRNAME = "local-models-runtime"
#: ``<vct root>/state/local-models.pid`` — written by the hub for the native
#: server it holds (``{"pid", "start_token", "exe", "port", "hub_pid"}``).
PID_FILENAME = "local-models.pid"


def native_host(platform: Optional[str] = None) -> str:
    """``--host`` of the native server on *platform* (``sys.platform``)."""
    return NATIVE_HOST_VM if (platform or sys.platform) in _VM_ENGINE_PLATFORMS else NATIVE_HOST_LOOPBACK


@dataclass(frozen=True)
class LaunchDescriptor:
    """Everything the native supervisor needs to spawn the router."""

    exe: str
    argv: tuple[str, ...]
    port: int
    env: dict[str, str] = field(default_factory=dict)
    cwd: str = ""

    def to_dict(self) -> dict[str, object]:
        """The JSON shape consumed by the hub (arrays, never a shell string)."""
        return {
            "exe": self.exe,
            "argv": list(self.argv),
            "env": dict(self.env),
            "cwd": self.cwd,
            "port": self.port,
        }


def native_launch_descriptor(
    executable: Path,
    models_dir: Path,
    *,
    port: int,
    env: Optional[Mapping[str, str]] = None,
    api_key_file: Optional[Path] = None,
    platform: Optional[str] = None,
) -> LaunchDescriptor:
    """Describe the native router over the provisioned ``models_dir``,
    listening on ``<native_host(platform)>:<port>`` and gated by the key in
    ``api_key_file`` (default: the machine's key path). ``port`` is the
    ``local_models`` endpoint row's port, resolved by the caller (there is no
    default: a descriptor on any other port is one no client reaches).

    The executable and preset paths are expanded but otherwise kept verbatim;
    they need not exist yet while provisioning assembles the descriptor. The
    working directory is the executable's parent so native libraries beside it
    resolve on every supported OS.
    """
    port = int(port)
    if not 0 < port < 65536:
        raise ValueError(f"not a TCP port: {port}")
    exe = Path(executable).expanduser()
    models = Path(models_dir).expanduser()
    if api_key_file is None:
        from vco_lib.local_model_server.api_key import key_path

        api_key_file = key_path()
    # MUST MATCH infrastructure/docker-compose.yml's local_models.command
    # except the preset path, --host (off Windows/macOS), --port and the key
    # file's path (module docstring); tests/test_v02111_local_models_runtime.py
    # pins every value and order.
    argv = (
        "--models-preset", str(models / NATIVE_PRESET_FILENAME),
        "--host", native_host(platform),
        "--port", str(port),
        "--models-max", str(MODELS_MAX),
        "--no-webui",
        "--api-key-file", str(Path(api_key_file).expanduser()),
    )
    return LaunchDescriptor(
        exe=str(exe),
        argv=argv,
        env=dict(env or {}),
        cwd=str(exe.parent),
        port=port,
    )


def write_native_preset(models_dir: Path) -> Path:
    """Atomically write ``<models_dir>/models.ini`` — the router preset the
    descriptor's ``--models-preset`` names — and return its path.

    The SAME rendering as the container preset
    (:func:`vco_lib.local_model_server.preset.render_preset`), with the model
    files at their host paths (:func:`~vco_lib.local_model_server.preset.native_model_path`).
    Rewritten before every start of the native server, because the models it
    serves change as they are provisioned; a file that is already current is
    rewritten with the same bytes.
    """
    from functools import partial

    from vco_lib.atomic import atomic_write_text
    from vco_lib.local_model_server.preset import native_model_path, render_preset

    models = Path(models_dir).expanduser()
    models.mkdir(parents=True, exist_ok=True)
    path = models / NATIVE_PRESET_FILENAME
    atomic_write_text(path, render_preset(path_mapper=partial(native_model_path, models_dir=models)),
                      mode=0o644)
    return path


def write_native_launch(descriptor: LaunchDescriptor, models_dir: Path) -> Path:
    """Atomically write ``<models_dir>/launch.json`` and return its path.

    The preset the descriptor names is written beside it
    (:func:`write_native_preset`), so a descriptor never points at a missing
    ``models.ini``."""
    path = Path(models_dir).expanduser() / LAUNCH_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    write_native_preset(path.parent)
    atomic_write_json(path, descriptor.to_dict(), mode=0o644)
    return path


def launch_path(models_dir: Optional[Path] = None) -> Path:
    """Where :func:`write_native_launch` puts the descriptor the hub runs:
    ``<models_dir>/launch.json``, the models dir defaulting to install's
    (:func:`vco_lib.local_model_server.provision_wire.default_local_models_dir`)."""
    if models_dir is None:
        from vco_lib.local_model_server.provision_wire import default_local_models_dir

        models_dir = default_local_models_dir()
    return Path(models_dir).expanduser() / LAUNCH_FILENAME


def _vct_root(vct_root: Optional[Path]) -> Path:
    if vct_root is not None:
        return Path(vct_root)
    from vco_lib.paths import vct_root_dir

    return vct_root_dir()


def runtime_root(vct_root: Optional[Path] = None) -> Path:
    """``<vct root>/local-models-runtime``: the only tree a launch descriptor's
    ``exe`` may name."""
    return _vct_root(vct_root) / RUNTIME_DIRNAME


def pid_path(vct_root: Optional[Path] = None) -> Path:
    """``<vct root>/state/local-models.pid``: the hub's record of the native
    server it started."""
    return _vct_root(vct_root) / "state" / PID_FILENAME


def native_paths() -> dict[str, str]:
    """The paths the hub needs, as strings: the native supervisor's three, and
    the local model server's API key FILE (v0.2.111 NETX: every Rust client of
    the server reads the key from it — the path rule stays in
    :mod:`.api_key`)."""
    from vco_lib.local_model_server.api_key import key_path

    return {"launch": str(launch_path()), "runtime_root": str(runtime_root()),
            "pid_file": str(pid_path()), "api_key": str(key_path())}


def main(argv: Optional[Sequence[str]] = None) -> int:
    """``python -m vco_lib.local_model_server.launch paths --json``: print
    ``{"ok": true, "launch": ..., "runtime_root": ..., "pid_file": ...,
    "api_key": ...}`` (paths only — never the key).

    ``python -m vco_lib.local_model_server.launch preset --json``: write the
    native ``models.ini`` beside ``launch.json`` (:func:`write_native_preset`)
    and print ``{"ok": true, "preset": ...}``; the hub runs it before every
    start of the native server."""
    import argparse
    import json

    parser = argparse.ArgumentParser(description="The native local model server's launch paths.")
    sub = parser.add_subparsers(dest="command", required=True)
    paths = sub.add_parser("paths", help="where the hub finds launch.json, the runtime and its pid file")
    paths.add_argument("--json", action="store_true")
    preset = sub.add_parser("preset", help="write models.ini beside launch.json (before every native start)")
    preset.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "preset":
        try:
            written = write_native_preset(launch_path().parent)
        except (OSError, ValueError) as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc)}))
            else:
                print(f"models.ini not written: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({"ok": True, "preset": str(written)}) if args.json else str(written))
        return 0
    reply = native_paths()
    if args.json:
        print(json.dumps({"ok": True, **reply}))
    else:
        for key, value in reply.items():
            print(f"{key}\t{value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
