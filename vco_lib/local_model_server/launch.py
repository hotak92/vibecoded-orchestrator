# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The native ``llama-server`` launch descriptor (v0.2.111 PN-2).

Python owns every router argument and writes ``launch.json`` beside the native
preset in VCO's model directory. The hub supervisor executes that descriptor;
it does not grow a second list of llama-server flags. The container remains
the reference behavior: :func:`native_launch_descriptor` substitutes the host
executable and preset path, chooses the host working directory, and differs in
exactly two more ``argv`` values:

* ``--host`` is :data:`NATIVE_HOST` (``127.0.0.1``), not the container's
  ``0.0.0.0``. Inside the container ``0.0.0.0`` is the container's own network
  namespace and only the published port reaches it; on the host it would be
  every interface of the machine, and llama-server has no authentication.
* ``--port`` is the ``local_models`` endpoint row's HOST port (default 11435,
  :func:`vco_lib.service_endpoints.machine_service_urls`), passed in by the
  caller — the port every client's ``LOCAL_MODELS_URL`` names. The container
  listens on :data:`~vco_lib.local_model_server.preset.CONTAINER_PORT` (11434)
  only because compose publishes it on the row's port.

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

from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional, Sequence

from vco_lib.atomic import atomic_write_json

__all__ = [
    "LAUNCH_FILENAME",
    "MODELS_MAX",
    "NATIVE_PRESET_FILENAME",
    "NATIVE_HOST",
    "PID_FILENAME",
    "RUNTIME_DIRNAME",
    "LaunchDescriptor",
    "launch_path",
    "main",
    "native_launch_descriptor",
    "native_paths",
    "pid_path",
    "runtime_root",
    "write_native_launch",
]

LAUNCH_FILENAME = "launch.json"
NATIVE_PRESET_FILENAME = "models.ini"
#: The native server listens on loopback only (module docstring). The
#: container's own ``--host 0.0.0.0`` (infrastructure/docker-compose.yml) is
#: deliberately NOT this value.
NATIVE_HOST = "127.0.0.1"
MODELS_MAX = 4
#: ``<vct root>/local-models-runtime`` — the native ``llama-server`` builds,
#: one directory per backend (beside the model dir ``local-models``).
RUNTIME_DIRNAME = "local-models-runtime"
#: ``<vct root>/state/local-models.pid`` — written by the hub for the native
#: server it holds (``{"pid", "start_token", "exe", "port", "hub_pid"}``).
PID_FILENAME = "local-models.pid"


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
) -> LaunchDescriptor:
    """Describe the native router over the provisioned ``models_dir``,
    listening on ``127.0.0.1:<port>``. ``port`` is the ``local_models``
    endpoint row's port, resolved by the caller (there is no default: a
    descriptor on any other port is one no client reaches).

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
    # MUST MATCH infrastructure/docker-compose.yml's local_models.command
    # except the preset path, --host and --port (module docstring);
    # tests/test_v02111_local_models_runtime.py pins every value and order.
    argv = (
        "--models-preset", str(models / NATIVE_PRESET_FILENAME),
        "--host", NATIVE_HOST,
        "--port", str(port),
        "--models-max", str(MODELS_MAX),
        "--no-webui",
    )
    return LaunchDescriptor(
        exe=str(exe),
        argv=argv,
        env=dict(env or {}),
        cwd=str(exe.parent),
        port=port,
    )


def write_native_launch(descriptor: LaunchDescriptor, models_dir: Path) -> Path:
    """Atomically write ``<models_dir>/launch.json`` and return its path."""
    path = Path(models_dir).expanduser() / LAUNCH_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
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
    """The three paths the hub's native supervisor needs, as strings."""
    return {"launch": str(launch_path()), "runtime_root": str(runtime_root()),
            "pid_file": str(pid_path())}


def main(argv: Optional[Sequence[str]] = None) -> int:
    """``python -m vco_lib.local_model_server.launch paths --json``: print
    ``{"ok": true, "launch": ..., "runtime_root": ..., "pid_file": ...}``."""
    import argparse
    import json

    parser = argparse.ArgumentParser(description="The native local model server's launch paths.")
    sub = parser.add_subparsers(dest="command", required=True)
    paths = sub.add_parser("paths", help="where the hub finds launch.json, the runtime and its pid file")
    paths.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    reply = native_paths()
    if args.json:
        print(json.dumps({"ok": True, **reply}))
    else:
        for key, value in reply.items():
            print(f"{key}\t{value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
