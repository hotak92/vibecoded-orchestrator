# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The native ``llama-server`` launch descriptor (v0.2.111 PN-2).

Python owns every router argument and writes ``launch.json`` beside the native
preset in VCO's model directory. The hub supervisor executes that descriptor;
it does not grow a second list of llama-server flags. The container remains
the reference behavior: :func:`native_launch_descriptor` substitutes the host
executable and preset path and chooses the host working directory; every other
``argv`` value matches the compose ``local_models.command`` values.

The JSON object has exactly ``exe``, ``argv``, ``env``, ``cwd`` and ``port``.
``argv`` excludes ``exe`` and keeps each argument as its own array item, so a
path containing spaces needs no quoting or shell. ``env`` contains explicit
environment overrides only (empty when the child inherits its supervisor's
environment); ``cwd`` defaults to the executable's directory, where a native
build's bundled runtime libraries live.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional

from vco_lib.atomic import atomic_write_json
from vco_lib.local_model_server.preset import CONTAINER_PORT

__all__ = [
    "LAUNCH_FILENAME",
    "MODELS_MAX",
    "NATIVE_PRESET_FILENAME",
    "ROUTER_HOST",
    "LaunchDescriptor",
    "native_launch_descriptor",
    "write_native_launch",
]

LAUNCH_FILENAME = "launch.json"
NATIVE_PRESET_FILENAME = "models.ini"
ROUTER_HOST = "0.0.0.0"
MODELS_MAX = 4


@dataclass(frozen=True)
class LaunchDescriptor:
    """Everything the native supervisor needs to spawn the router."""

    exe: str
    argv: tuple[str, ...]
    env: dict[str, str] = field(default_factory=dict)
    cwd: str = ""
    port: int = CONTAINER_PORT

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
    env: Optional[Mapping[str, str]] = None,
) -> LaunchDescriptor:
    """Describe the native router over the provisioned ``models_dir``.

    The executable and preset paths are expanded but otherwise kept verbatim;
    they need not exist yet while provisioning assembles the descriptor. The
    working directory is the executable's parent so native libraries beside it
    resolve on every supported OS.
    """
    exe = Path(executable).expanduser()
    models = Path(models_dir).expanduser()
    # MUST MATCH infrastructure/docker-compose.yml's local_models.command;
    # tests/test_v02111_local_models_runtime.py pins every value and order.
    argv = (
        "--models-preset", str(models / NATIVE_PRESET_FILENAME),
        "--host", ROUTER_HOST,
        "--port", str(CONTAINER_PORT),
        "--models-max", str(MODELS_MAX),
        "--no-webui",
    )
    return LaunchDescriptor(
        exe=str(exe),
        argv=argv,
        env=dict(env or {}),
        cwd=str(exe.parent),
        port=CONTAINER_PORT,
    )


def write_native_launch(descriptor: LaunchDescriptor, models_dir: Path) -> Path:
    """Atomically write ``<models_dir>/launch.json`` and return its path."""
    path = Path(models_dir).expanduser() / LAUNCH_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, descriptor.to_dict(), mode=0o644)
    return path
