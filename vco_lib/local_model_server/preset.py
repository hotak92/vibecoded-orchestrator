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
* ``[*]`` — ``sleep-idle-seconds``: the caller-side fail-safe from
  ``vco_lib/ollama_model_lifetime.toml`` (``caller_keep_alive``), the same
  value Ollama got on every request, so a model still releases its memory
  when the hub is down; the hub's own idle unload (``POST /models/unload``)
  is the idle-unload port's (P5).

Where each model's FILE is, inside the container (:func:`container_model_path`):

* ``ollama-blob:<tag>`` rows (the embedders VCO used under Ollama) point
  straight at the Ollama store's blob of the SAME bytes —
  ``/root/.ollama/models/blobs/sha256-<sha256>`` — which the compose file
  mounts READ-ONLY from the same source the Ollama container used
  (``VCT_OLLAMA_DATA_SOURCE`` / the ``ollama_data`` volume). Same file,
  different runtime: no download, no re-embed, and the store is never written.
* ``hf:<repo>/<file>`` rows (the chat GGUFs) point at ``/models/<file>``;
  placing them there (download by pinned sha256) is the provisioning phase's
  (P3). The router starts and serves the embedders without them; a request
  for a chat model whose file is absent is answered ``500 … failed to load``.

Stdlib only (install's bootstrap path may render it before the venv exists).
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path
from typing import Iterable, Optional, Sequence

from vco_lib.local_model_server.registry import ModelSpec, load_registry

__all__ = [
    "CONTAINER_PORT",
    "MODELS_MOUNT",
    "OLLAMA_STORE_MOUNT",
    "PRESET_CONTAINER_PATH",
    "PRESET_FILE",
    "container_model_path",
    "duration_seconds",
    "render_preset",
    "sleep_idle_seconds",
]

#: Where the compose file mounts the Ollama data source (read-only). MUST MATCH
#: the ``ollama`` service's volume target in ``infrastructure/docker-compose.yml``
#: and ``vco_lib.service_adoption.CONTAINER_MOUNT_TARGETS["ollama"]`` (a parity
#: test pins all three).
OLLAMA_STORE_MOUNT = "/root/.ollama"
#: Where the chat GGUFs are read from inside the container (P3 mounts it).
MODELS_MOUNT = "/models"
#: Where the compose file mounts the rendered preset. MUST MATCH the compose
#: ``volumes`` entry and ``command`` (pinned by the same test).
PRESET_CONTAINER_PATH = "/etc/vco/local-models.ini"
#: The port llama-server listens on inside the container — the Ollama-era
#: in-container port, so ``${OLLAMA_PORT:-11435}:11434``, the code_embed
#: container's ``http://vco_ollama:11434`` and every in-network URL keep
#: working. MUST MATCH ``vco_lib.service_detection.CONTAINER_PORTS["ollama"]``.
CONTAINER_PORT = 11434
#: The committed rendering (bind-mounted by the compose file).
PRESET_FILE = Path(__file__).resolve().parents[2] / "infrastructure" / "local-models.ini"

_LIFETIME_TABLE = Path(__file__).resolve().parents[1] / "ollama_model_lifetime.toml"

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

_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(h|m|s)")
_UNIT_SECONDS = {"h": 3600.0, "m": 60.0, "s": 1.0}


def duration_seconds(value: str) -> int:
    """Seconds in a Go-style duration (``"45m"``, ``"1h30m"``, ``"90s"``).

    Raises ``ValueError`` for anything else — the lifetime table ships with
    VCO, so an unreadable value is a broken install, never a guessed number."""
    text = (value or "").strip()
    pos = 0
    total = 0.0
    for match in _DURATION_PART.finditer(text):
        if match.start() != pos:
            break
        total += float(match.group(1)) * _UNIT_SECONDS[match.group(2)]
        pos = match.end()
    if not text or pos != len(text) or total <= 0:
        raise ValueError(f"not a positive duration: {value!r}")
    return int(round(total))


def sleep_idle_seconds(table: Path = _LIFETIME_TABLE) -> int:
    """``caller_keep_alive`` from the shared lifetime table, in seconds."""
    with table.open("rb") as fh:
        raw = tomllib.load(fh)["caller_keep_alive"]
    if not isinstance(raw, str):
        raise RuntimeError(f"{table}: caller_keep_alive must be a duration string")
    return duration_seconds(raw)


def container_model_path(spec: ModelSpec) -> str:
    """Where the router reads ``spec``'s GGUF inside the container."""
    kind, _, _rest = spec.source.partition(":")
    if kind == "ollama-blob":
        return f"{OLLAMA_STORE_MOUNT}/models/blobs/sha256-{spec.sha256}"
    if kind == "hf":
        return f"{MODELS_MOUNT}/{spec.file}"
    raise RuntimeError(f"model {spec.id!r}: unknown source {spec.source!r} — broken install")


def _number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def _section(spec: ModelSpec) -> list[str]:
    lines = [f"[{spec.served_as}]", f"model = {container_model_path(spec)}"]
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


def render_preset(specs: Optional[Iterable[ModelSpec]] = None, *,
                  sleep_idle: Optional[int] = None) -> str:
    """The preset text for ``specs`` (the shipped registry by default)."""
    rows = tuple(load_registry() if specs is None else specs)
    idle = sleep_idle_seconds() if sleep_idle is None else sleep_idle
    out = [_HEADER, "version = 1", "", "[*]",
           f"sleep-idle-seconds = {idle}", "fit = off", "webui = 0", "log-colors = off", ""]
    for spec in rows:
        out += _section(spec)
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
