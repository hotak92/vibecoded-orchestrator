# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The llama-server router preset (``models.ini``), generated from the registry.

v0.2.111 (P2 of the llama.cpp migration). VCO's local model container runs
upstream ``llama-server`` in router mode: one router process that starts one
child per model on demand. Every per-model flag lives in ONE preset file the
router reads (``--models-preset``); this module renders that file from
``model_registry.toml`` — the one table of served models — so no second model
list exists anywhere. The rendered text is committed as
``infrastructure/local-models.ini`` (the compose file bind-mounts it), and
``tests/test_v02111_local_models_runtime.py`` fails the moment the committed
file and this renderer disagree; ``python -m vco_lib.local_model_server.preset
write`` regenerates it.

What each section carries (every flag verified on build b13119, P0 spike):

* embedders — ``embeddings = true``, the row's ``pooling`` and
  ``embd-normalize``, and ``c`` / ``b`` / ``ub`` from the row's ``context`` /
  ``batch`` / ``ubatch``. The registry enforces ``batch >= ubatch >= context``:
  a pooled embedding must fit ONE ubatch, so an input longer than ``ub`` is
  refused even inside the window, and llama.cpp clamps ``ub`` to ``b``.
* chat models — the Ollama-era sampling (``temp`` / ``top-k`` / ``top-p`` /
  ``presence-penalty``) and ``reasoning = off`` where the row says so: Qwen3.5
  otherwise spends the whole answer budget in ``reasoning_content`` and leaves
  ``content`` empty. That is the SERVER half of "no thinking where VCO needs
  none"; the per-request half (``chat_template_kwargs``) belongs to the chat
  client (P4), which builds its body from the same registry row
  (:attr:`ModelSpec.reasoning`).
* every model — ``n-gpu-layers = 99`` (every layer on the GPU where the image
  has one; a CPU image ignores it), ``np = 1`` (one slot: one copy, one queue),
  the Ollama-era KV cache (``q8_0``, flash attention on — what
  ``OLLAMA_KV_CACHE_TYPE`` / ``OLLAMA_FLASH_ATTENTION`` set before), and
  ``fit = off`` so the window never floats with free memory.
* ``[*]`` — ``sleep-idle-seconds = -1``: the server's OWN idle timer is
  OFF. The background hub (``launcher/src-tauri/vct-hub/src/local_models_lifetime.rs``)
  is the one owner of unloading: it unloads a model after the idle time the
  user picks in Preferences, never unloads one on the "Keep loaded" list, and
  loads a listed model once the server is up. Measured on build b13119
  (2026-12-13): the server's timer runs in each model's child whatever the
  hub does, and when it fires the child releases its weights — so with any
  value it would unload a model the user said to keep, and a timer above the
  hub's maximum would still fire for "never". ``-1`` is llama-server's own
  "disabled" (its default); ``POST /models/unload`` and ``POST /models/load``
  are unaffected by it.

Where each model's FILE is, inside the container (:func:`container_model_path`):
``/models/<file>`` for EVERY row, whichever of the row's sources placed it.
The compose file mounts ``/models`` read-only from the host directory install
names in ``VCT_LOCAL_MODELS_SOURCE``; provisioning puts each file there by its
pinned sha256 (:mod:`vco_lib.local_model_server.provision_wire`) — an
embedder VCO used under Ollama is hardlinked (or copied) from the Ollama
store's blob of the SAME bytes, so nothing is re-embedded, and downloaded from
Hugging Face only where no store holds it. A request for a model whose file is
absent is answered ``500 … failed to load``.

A native ``llama-server`` reads the SAME provisioned files through their host
paths instead: call :func:`render_preset` with ``path_mapper`` bound to
:func:`native_model_path` and the host model directory. The mapper is the only
difference between the two renderings; every window, pooling and runtime flag
is shared. The default mapper remains :func:`container_model_path`, so the
committed container preset is unchanged.

Stdlib only (install's bootstrap path may render it before the venv exists).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence

from vco_lib.local_model_server.registry import ModelSpec, load_registry

__all__ = [
    "CONTAINER_PORT",
    "MODELS_MOUNT",
    "OLLAMA_STORE_MOUNT",
    "PRESET_CONTAINER_PATH",
    "PRESET_FILE",
    "SLEEP_IDLE_DISABLED",
    "ModelPathMapper",
    "container_model_path",
    "native_model_path",
    "render_preset",
]

#: The router preset's ``sleep-idle-seconds``: llama-server's own "disabled".
#: The hub owns unloading (see the module docstring) — this value MUST stay
#: ``-1``; ``tests/test_v02111_local_models_runtime.py`` pins the renderer
#: and the committed file.
SLEEP_IDLE_DISABLED = -1

#: Where the compose file mounts the Ollama data source (read-only). The
#: router reads no model from it; provisioning reads the same source from the
#: host to link its blobs into :data:`MODELS_MOUNT`. MUST MATCH the
#: ``local_models`` service's volume target in ``infrastructure/docker-compose.yml``
#: and ``vco_lib.service_adoption.CONTAINER_MOUNT_TARGETS["local_models"]`` (a
#: parity test pins all three).
OLLAMA_STORE_MOUNT = "/root/.ollama"
#: Where every model file is read from inside the container. MUST MATCH the
#: ``local_models`` service's ``${VCT_LOCAL_MODELS_SOURCE:-local_models}``
#: volume target (pinned by ``tests/test_v02111_local_model_provision_wire.py``).
MODELS_MOUNT = "/models"
#: Where the compose file mounts the rendered preset. MUST MATCH the compose
#: ``volumes`` entry and ``command`` (pinned by the same test).
PRESET_CONTAINER_PATH = "/etc/vco/local-models.ini"
#: The port llama-server listens on inside the container — the Ollama-era
#: in-container port, so ``${OLLAMA_PORT:-11435}:11434``, the code_embed
#: container's in-network URL (port 11434) and every other in-network URL keep
#: working. MUST MATCH ``vco_lib.service_detection.CONTAINER_PORTS["local_models"]``.
CONTAINER_PORT = 11434
#: The committed rendering (bind-mounted by the compose file).
PRESET_FILE = Path(__file__).resolve().parents[2] / "infrastructure" / "local-models.ini"

#: Registry ``sampling`` keys → llama-server preset keys (``arg.cpp`` names).
_SAMPLING_KEYS = {
    "temperature": "temp",
    "top_k": "top-k",
    "top_p": "top-p",
    "presence_penalty": "presence-penalty",
}

#: Flags every model gets (see the module docstring).
_COMMON = (
    ("n-gpu-layers", "99"),
    ("np", "1"),
    ("cache-type-k", "q8_0"),
    ("cache-type-v", "q8_0"),
    ("flash-attn", "on"),
)

def container_model_path(spec: ModelSpec) -> str:
    """Where the router reads ``spec``'s GGUF inside the container — the same
    place whichever of the row's sources provided the file."""
    return f"{MODELS_MOUNT}/{spec.file}"


#: One model-to-path decision for :func:`render_preset`. The container and a
#: native server share every setting except this path.
ModelPathMapper = Callable[[ModelSpec], str]


def native_model_path(spec: ModelSpec, models_dir: Path) -> str:
    """Where a native router reads ``spec``'s provisioned GGUF on the host.

    ``models_dir`` is the host directory returned by
    :func:`vco_lib.local_model_server.provision_wire.local_models_dir` (or its
    default). Provisioning places EVERY source kind there under ``spec.file``,
    so a native preset needs no Ollama-store special case.
    """
    return str(Path(models_dir).expanduser() / spec.file)


def _number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def _section(spec: ModelSpec, path_mapper: ModelPathMapper = container_model_path) -> list[str]:
    lines = [f"[{spec.served_as}]", f"model = {path_mapper(spec)}"]
    if spec.is_embedding:
        lines += [
            "embeddings = true",
            f"pooling = {spec.pooling}",
            f"embd-normalize = {spec.embd_normalize}",
            f"c = {spec.context}",
            f"b = {spec.batch}",
            f"ub = {spec.ubatch}",
        ]
    else:
        lines.append(f"c = {spec.context}")
        for key in sorted(spec.sampling):
            if key not in _SAMPLING_KEYS:
                raise RuntimeError(f"model {spec.id!r}: unknown sampling key {key!r} — broken install")
            lines.append(f"{_SAMPLING_KEYS[key]} = {_number(spec.sampling[key])}")
        if spec.reasoning:
            lines.append(f"reasoning = {spec.reasoning}")
    lines += [f"{key} = {value}" for key, value in _COMMON]
    return lines


_HEADER = (
    "; GENERATED from vco_lib/local_model_server/model_registry.toml by\n"
    ";   python -m vco_lib.local_model_server.preset write\n"
    "; Do not edit by hand: tests/test_v02111_local_models_runtime.py fails when\n"
    "; this file and the registry disagree. The llama-server router in VCO's local\n"
    "; model container reads it (--models-preset); one section per served model.\n"
)


def render_preset(
    specs: Optional[Iterable[ModelSpec]] = None,
    *,
    path_mapper: ModelPathMapper = container_model_path,
) -> str:
    """The preset text for ``specs`` (the shipped registry by default).

    ``path_mapper`` is the ONLY container/native difference: the default keeps
    the committed in-container rendering byte-identical; pass a partial or
    lambda over :func:`native_model_path` for host model paths.
    """
    rows = tuple(load_registry() if specs is None else specs)
    out = [_HEADER, "version = 1", "", "[*]",
           f"sleep-idle-seconds = {SLEEP_IDLE_DISABLED}", "fit = off", "webui = 0",
           "log-colors = off", ""]
    for spec in rows:
        out += _section(spec, path_mapper)
        out.append("")
    return "\n".join(out).rstrip("\n") + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Render VCO's llama-server preset.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("render", help="print the preset")
    write = sub.add_parser("write", help="write the preset file")
    write.add_argument("--out", type=Path, default=PRESET_FILE)
    check = sub.add_parser("check", help="exit 1 when the preset file is stale")
    check.add_argument("--file", type=Path, default=PRESET_FILE)
    args = parser.parse_args(argv)
    text = render_preset()
    if args.command == "render":
        sys.stdout.write(text)
        return 0
    if args.command == "write":
        args.out.write_text(text, encoding="utf-8")
        print(f"wrote {args.out}")
        return 0
    try:
        current = args.file.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"{args.file}: unreadable ({exc})", file=sys.stderr)
        return 1
    if current != text:
        print(f"{args.file} is stale: run python -m vco_lib.local_model_server.preset write",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
