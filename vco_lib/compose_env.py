# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Compose-substitution env helpers (v0.2.54 gpu-audit C-4).

This module writes to ``infrastructure/.env`` (the docker-compose
project's env file), a DIFFERENT surface from the canonical project
``.env`` that ``vco_lib.env_template.apply_env_template`` owns: compose
reads it for the shared services' build knobs, it has no VCO-managed
block and no per-project keys. Contract decision (v0.2.97): this module
is that surface's one writer. The
``test_no_direct_writes_to_dotenv_outside_contract`` lint flags any
``.env`` write; this module is on its ``_OTHER_DOTENV_SURFACE_WRITERS``
allowlist (a separate surface, not a pending migration).

Extracted from install.py per the search-before-add /
extract-before-duplicate discipline.

The two helpers:

- :func:`compose_substitution_env` — derive the ``${...}`` keys that
  docker-compose.yml references but that install.py COMPUTES (not the
  caller's environment): ``CODE_EMBED_BACKEND``, (NVIDIA-only)
  ``CODE_EMBED_DOCKERFILE``, and (v0.2.77 F2) the host-derived
  ``CODE_EMBED_MAX_CONCURRENT`` cap.
  v0.2.105 adds ``VCT_WEAVIATE_MEM_LIMIT`` (Weaviate's container memory
  limit, :mod:`vco_lib.weaviate_memory`).
  v0.2.111 NETX adds ``VCT_BIND_HOST`` (the host address every published
  port binds, :func:`network_bind_host`) and ``VCT_LOCAL_MODELS_KEY_FILE``
  (the HOST path of the local model server's key file — never the key).
- :func:`write_infrastructure_env` — persist those keys to
  ``<infra_dir>/.env`` with managed-line replacement so user lines
  survive re-runs.

Pure functions — caller provides ``embed_config`` + ``infra_dir``;
no install.py module-level state.
"""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence
from vco_lib.code_embed_serving import (
    CODE_EMBED_IN_STACK_KEY,
    code_embed_in_stack,
    code_models_in_use,
)


def code_embed_service_model(embed_config: dict) -> Optional[str]:
    """The model the code_embed container must load for this install: the
    pairing from the ONE serving map (``vco_lib.code_embed_serving``) for the
    backend install chose — ``gpu`` → CodeSage; ``ollama`` → the tier table's
    local model server code model (never CodeSage, which it does not serve); nothing
    otherwise (``openai`` runs no container)."""
    from vco_lib.code_embed_serving import (
        CODE_EMBED_GPU_MODEL,
        CODE_SERVED_BY_OLLAMA,
        code_serving_backend,
    )

    backend = str(embed_config.get("code_backend", "") or "").strip().lower()
    model = str(embed_config.get("code_model", "") or "").strip()
    if backend == "gpu":
        return CODE_EMBED_GPU_MODEL
    if backend == "ollama" and model and code_serving_backend(model) == CODE_SERVED_BY_OLLAMA:
        return model
    return None


#: install's GPU verdict for this host, in ``infrastructure/.env``.
CODE_EMBED_HOST_GPU_KEY = "CODE_EMBED_HOST_GPU"


def _host_gpu(embed_config: dict) -> bool:
    has_gpu = embed_config.get("has_gpu")
    return bool(embed_config.get("gpu_vendor")) if has_gpu is None else bool(has_gpu)


#: Which Dockerfile compose builds code_embed from
#: (``${CODE_EMBED_DOCKERFILE:-Dockerfile}`` in docker-compose.yml).
CODE_EMBED_DOCKERFILE_KEY = "CODE_EMBED_DOCKERFILE"


def wanted_code_embed_dockerfile(embed_config: dict, infra_dir: "Optional[Path]") -> Optional[str]:
    """The ``CODE_EMBED_DOCKERFILE`` this run writes: on an NVIDIA host the
    one for the GPU's CUDA build (``embed_config["cuda_build"]``, stamped by
    :mod:`vco_lib.cuda_build`), so a machine whose GPU changed moves to the
    right build on its next update. ``None`` (nothing written, an existing
    line kept) on any other host, and when the user set a value of their own,
    exported or in ``<infra_dir>/.env``."""
    from vco_lib import cuda_build  # noqa: PLC0415

    if embed_config.get("gpu_vendor") != "nvidia":
        return None
    known = embed_config.get("cuda_build")
    if cuda_build.code_embed_dockerfile(known, os.environ.get(CODE_EMBED_DOCKERFILE_KEY)) is None:
        return None
    current = _read_env_keys(infra_dir).get(CODE_EMBED_DOCKERFILE_KEY) if infra_dir is not None else None
    return cuda_build.code_embed_dockerfile(known, current)


def selected_cuda_build(infra_dir: Path) -> Optional[str]:
    """The CUDA build compose would build code_embed from: an exported
    ``CODE_EMBED_DOCKERFILE`` first (compose's own precedence), else
    ``<infra_dir>/.env``. ``None`` when that names none, or a Dockerfile of
    the user's own."""
    from vco_lib import cuda_build  # noqa: PLC0415

    value = os.environ.get(CODE_EMBED_DOCKERFILE_KEY) or _read_env_keys(infra_dir).get(
        CODE_EMBED_DOCKERFILE_KEY)
    return cuda_build.build_of_dockerfile(value)


def code_embed_container_in_stack(embed_config: dict) -> bool:
    """Whether install starts the code_embed container: a GPU host
    (``has_gpu``, else a probed ``gpu_vendor``) where a code model in use is
    served by it (:func:`vco_lib.code_embed_serving.code_embed_in_stack`)."""
    has_gpu = _host_gpu(embed_config)
    # No resolved install code model (a partial config) is NOT a reason to run
    # the container (v0.2.103 field run, diag 1d — the old fallback was "any
    # GPU host"): the model is then the backend's pairing (``gpu`` → CodeSage,
    # else none), and the one decision still answers from every other model in
    # use (override, Preferences pin and default, recorded graphs) — in the
    # stack only when one is CodeSage.
    install_model = (str(embed_config.get("code_model") or "").strip()
                     or code_embed_service_model(embed_config) or "")
    return code_embed_in_stack(bool(has_gpu), code_models_in_use(install_model))


def read_code_embed_in_stack(infra_dir: Path) -> Optional[bool]:
    """The ``CODE_EMBED_IN_STACK`` marker in ``<infra_dir>/.env``: True /
    False, or None when absent / unreadable / unrecognised (an install from
    before v0.2.102 — callers keep their pre-marker behaviour). MUST MATCH
    ``infra_watchdog.rs::code_embed_in_stack`` (true/1, false/0)."""
    try:
        text = (Path(infra_dir) / ".env").read_text(encoding="utf-8")
    except OSError:
        return None
    value: Optional[str] = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        if key.strip() == CODE_EMBED_IN_STACK_KEY:
            value = val  # last occurrence wins
    if value is None:
        return None
    v = value.strip().lower()
    if v in ("true", "1"):
        return True
    if v in ("false", "0"):
        return False
    return None


#: v0.2.111 NETX (owner ruling 2026-12-16): the host address every
#: compose-published port binds (``${VCT_BIND_HOST:-127.0.0.1}`` in
#: infrastructure/docker-compose.yml).
BIND_HOST_KEY = "VCT_BIND_HOST"
BIND_HOST_LOOPBACK = "127.0.0.1"
BIND_HOST_ALL = "0.0.0.0"
#: The only values :func:`network_bind_host` returns.
BIND_HOST_VALUES = (BIND_HOST_LOOPBACK, BIND_HOST_ALL)


def network_bind_host(app_state: Any = None) -> str:
    """The bind host from its ONE source, the launcher preference
    ``app_state[network.bind_host]``
    (:data:`vco_lib.launcher_db_reader.APP_STATE_KEY_NETWORK_BIND_HOST`):
    ``0.0.0.0`` only when the user opted in, else loopback. An unknown value is
    reported on stderr and read as loopback (never a wider bind than asked).
    ``app_state`` is the reader seam (``key -> Optional[str]``)."""
    from vco_lib.launcher_db_reader import APP_STATE_KEY_NETWORK_BIND_HOST  # noqa: PLC0415

    reader = app_state
    if reader is None:
        from vco_lib.launcher_db_reader import read_app_state_value as reader  # noqa: PLC0415
    raw = (reader(APP_STATE_KEY_NETWORK_BIND_HOST) or "").strip()
    if not raw:
        return BIND_HOST_LOOPBACK
    if raw in BIND_HOST_VALUES:
        return raw
    print(f"  [warn] launcher preference {APP_STATE_KEY_NETWORK_BIND_HOST}={raw!r} is not one of "
          f"{', '.join(BIND_HOST_VALUES)} — publishing the services on {BIND_HOST_LOOPBACK}",
          file=sys.stderr)
    return BIND_HOST_LOOPBACK


def manual_compose_command(
    command: "str | Sequence[str]", *, cwd: "Optional[Path | str]" = None,
    app_state: Any = None, platform: Optional[str] = None,
) -> str:
    """Render a printed compose command for THIS OS with the validated bind
    host. Callers pass no OS choice; ``platform`` is the behavior-test seam.
    ``cwd`` also belongs here so Windows never receives POSIX ``cd ... &&``.
    """
    windows = (platform or sys.platform) == "win32"
    if isinstance(command, str):
        rendered = command
    elif windows:
        # PowerShell's literal form: single-quote EVERY argv element and double
        # embedded apostrophes. The call operator invokes the quoted exe path.
        rendered = "& " + " ".join(
            "'" + str(arg).replace("'", "''") + "'" for arg in command)
    else:
        rendered = shlex.join(command)
    host = network_bind_host(app_state)
    if windows:
        body = f"$env:{BIND_HOST_KEY} = '{host}'; {rendered}"
        if cwd is not None:
            location = str(cwd).replace("'", "''")
            return f"Set-Location -LiteralPath '{location}'; {body}"
        return body
    body = f"{BIND_HOST_KEY}={host} {rendered}"
    return f"cd {shlex.quote(str(cwd))} && {body}" if cwd is not None else body


def compose_process_env(environ: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """The environment for EVERY VCO compose render/up child.

    Compose gives its process environment precedence over ``.env``. Overwrite
    (rather than merely writing the file) so an inherited ``VCT_BIND_HOST``
    cannot bypass the closed-set launcher preference; all other variables keep
    their ordinary inheritance. The input mapping is never mutated.
    """
    child = dict(os.environ if environ is None else environ)
    child[BIND_HOST_KEY] = network_bind_host()
    return child


def compose_substitution_env(embed_config: dict, *,
                             infra_dir: "Optional[Path]" = None) -> dict[str, str]:
    """Keys docker-compose.yml substitutes that install.py COMPUTES
    (rather than inheriting from the caller's environment).

    Pre-v0.2.54 these were written ONLY to ``PROJECT_ROOT/.env``
    (one level above ``infrastructure/``) which compose never reads,
    so ``${CODE_EMBED_DOCKERFILE:-Dockerfile}`` always resolved to the
    CPU multi-arch default — even on NVIDIA hosts. The v0.2.54
    gpu-audit C-4 fix moves the writes to ``infrastructure/.env`` so
    compose actually sees them.

    ``infra_dir`` (the compose project dir) is kept in the call shape every
    install caller uses; nothing here reads it (the container body carries no
    keep-alive since v0.2.111).
    """
    env: dict[str, str] = {}
    backend = str(embed_config.get("code_backend", "") or "")
    if backend:
        env["CODE_EMBED_BACKEND"] = backend
    # v0.2.102 W6-B2 (owner decision 6): the service's MODEL follows its
    # backend. docker-compose.yml hardcoded `codesage/codesage-large-v2`, so an
    # `ollama`-backend service (CPU / AMD-GPU hosts) asked Ollama for a model it
    # does not serve. The model now comes from the SAME tier table the client
    # resolver's install default does (`code_model` after the tier overrides —
    # what install writes as `default_code_embedding` and the pull plan pulls).
    model = code_embed_service_model(embed_config)
    if model:
        env["CODE_EMBED_MODEL"] = model
    # v0.2.103 (Windows field run F1): an ``ollama``-backend container builds
    # its Ollama embed body from THIS resolved template — the image carries no
    # vco_lib, so it cannot call the one builder itself (A>B>C option B: the
    # host resolves from the SSOT, the container parses). Written whenever the
    # container serves an Ollama model; the service refuses a missing or
    # other-model template rather than guessing a num_ctx.
    if model and backend.strip().lower() == "ollama":
        from vco_lib.local_models_embed_body import (  # noqa: PLC0415
            CONTAINER_BODY_ENV_KEY,
            container_body_template,
        )

        env[CONTAINER_BODY_ENV_KEY] = container_body_template(model)
    # v0.2.102 W6-B2: is the code_embed container part of this install at
    # all? ONE decision (vco_lib.code_embed_serving.code_embed_in_stack),
    # projected here so install's compose start and the hub watchdog
    # (infra_watchdog.rs reads this key) follow it — never re-derived.
    env[CODE_EMBED_IN_STACK_KEY] = "true" if code_embed_container_in_stack(embed_config) else "false"
    # The host's GPU verdict install made, kept beside the marker so a later
    # refresh (refresh_code_embed_marker — the hub, on a selection change)
    # decides on the SAME verdict instead of re-probing the hardware.
    env[CODE_EMBED_HOST_GPU_KEY] = "true" if _host_gpu(embed_config) else "false"
    # CUDA Dockerfile only for NVIDIA hosts (AMD ROCm / Apple / CPU stay
    # on the multi-arch CPU default — there is no ROCm code-embed image).
    dockerfile = wanted_code_embed_dockerfile(embed_config, infra_dir)
    if dockerfile is not None:
        env[CODE_EMBED_DOCKERFILE_KEY] = dockerfile
    # v0.2.77 F2: the host-derived code-embed concurrency cap. Pre-fix this
    # was written ONLY to PROJECT_ROOT/.env (which compose never reads) and
    # docker-compose.yml hardcoded "4" — so the derived cap never reached
    # the containerized service and it kept shedding 503s at 4 regardless
    # of host capacity (5c incident). Routing it through infrastructure/.env
    # (the file compose ACTUALLY reads) closes that gap; the compose value
    # is now ${CODE_EMBED_MAX_CONCURRENT:-4}. Honour-explicit-config: an env
    # the user already exported is respected by NOT overriding it here (the
    # user's value flows through compose's own env inheritance), matching
    # code_embed_max_concurrent_env_lines' suppression rule.
    cap = embed_config.get("code_embed_max_concurrent")
    if cap is not None and "CODE_EMBED_MAX_CONCURRENT" not in os.environ:
        env["CODE_EMBED_MAX_CONCURRENT"] = str(int(cap))
    # v0.2.105: Weaviate's container memory limit, 40 % of the smaller of the
    # host RAM install probed (``host_ram_gb``, stamped by
    # install_embed_concurrency.finalize_embed_config_for_host) and the
    # container engine's memory (vco_lib.weaviate_memory). Same
    # honour-explicit-config rule as the cap above; an unknown RAM writes
    # nothing (an earlier run's line is then kept).
    from vco_lib import weaviate_memory  # noqa: PLC0415

    mem_limit = weaviate_memory.env_value(embed_config.get("host_ram_gb"))
    if mem_limit is not None:
        env[weaviate_memory.ENV_KEY] = mem_limit
    # v0.2.111 (P3): the HOST directory the local model container reads
    # /models from — where provisioning places every model file by sha256
    # (vco_lib.local_model_server.provision_wire). Compose's default is a named
    # volume the installer cannot write, so install always states a directory:
    # the one the file already carries (a user's choice is kept), else
    # ~/.vct/local-models. Same honour-explicit-config rule as above.
    from vco_lib.local_model_server import provision_wire  # noqa: PLC0415

    key = provision_wire.LOCAL_MODELS_SOURCE_KEY
    if key not in os.environ:
        # The ONE "as installed" rule the launcher's storage guard also asks
        # (``provision_wire.installed_source``), so the folder that guard
        # protects before install is exactly the one written here.
        env[key] = (provision_wire.installed_source(infra_dir, {}) if infra_dir is not None
                    else str(provision_wire.default_local_models_dir()))
    # v0.2.111 PN-4: ROCm's HSA_GFX override is a card-specific workaround,
    # never a default for every AMD GPU. Persist/export only an explicit opt-in;
    # both ROCm overlays substitute an empty value when it is absent.
    rocm_gfx = os.environ.get("VCT_ROCM_GFX_VERSION", "").strip()
    if rocm_gfx:
        env["VCT_ROCM_GFX_VERSION"] = rocm_gfx
    # v0.2.111 NETX: the published ports' bind host (ONE source: the launcher
    # preference — no env override here, so the GUI toggle is the only
    # switch) and the local model server key FILE compose mounts read-only.
    # The key is created by write_infrastructure_env before this is written;
    # a key FILE that does not exist is not named (compose then stops on the
    # stanza's `:?` with the fix, where Docker would create a directory at a
    # missing bind source).
    env[BIND_HOST_KEY] = network_bind_host()
    from vco_lib.local_model_server import api_key  # noqa: PLC0415

    key_file = api_key.key_path()
    if key_file.is_file():
        env[api_key.KEY_FILE_ENV_KEY] = str(key_file)
    return env


def write_infrastructure_env(
    infra_dir: Path,
    embed_config: dict,
) -> tuple[bool, str]:
    """Persist the compose-substitution keys to ``<infra_dir>/.env``
    (the compose project dir — the file compose ACTUALLY reads), so
    every later compose invocation (the boot wrapper, hooks'
    ensure-containers, a user's manual ``podman-compose up -d``) sees
    the same substitutions as install.py's own compose-up.

    Merge semantics: lines for keys we manage are replaced; all other
    user lines are preserved.

    Returns ``(ok, message)`` so the caller can render its own log
    line. ``ok=False`` with a non-empty message means an OSError
    occurred during write (caller decides whether to warn or escalate).
    A successful no-op (no managed keys to write) returns
    ``(True, "")``.

    v0.2.111: the ``/models`` host directory
    (``VCT_LOCAL_MODELS_SOURCE``) is created here — compose refuses a bind
    whose source does not exist (podman) or creates it root-owned (docker).
    """
    # v0.2.111 NETX: the key compose mounts must exist before .env names it
    # (compose would otherwise bind a missing source). A key that cannot be
    # created or locked down fails the write loudly — never an env that
    # starts an unauthenticated server.
    from vco_lib.local_model_server import api_key  # noqa: PLC0415

    try:
        api_key.ensure_key()
    except api_key.LocalModelsKeyError as exc:
        return False, str(exc)
    managed = compose_substitution_env(embed_config, infra_dir=infra_dir)
    from vco_lib.local_model_server import provision_wire  # noqa: PLC0415

    models_source = managed.get(provision_wire.LOCAL_MODELS_SOURCE_KEY, "")
    if provision_wire.is_host_path(models_source):
        try:
            provision_wire.local_models_dir(infra_dir, {provision_wire.LOCAL_MODELS_SOURCE_KEY: models_source}
                                            ).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            ok, msg = _write_managed_keys(infra_dir, managed)
            return False, f"could not create the local model directory {models_source}: {exc}" + (
                "" if ok else f"; {msg}")
    return _write_managed_keys(infra_dir, managed)


def write_network_keys(infra_dir: Path) -> "tuple[bool, str]":
    """v0.2.111 NETX: create the local model server key and write ONLY the two
    network keys (``VCT_BIND_HOST``, ``VCT_LOCAL_MODELS_KEY_FILE``) into
    ``<infra_dir>/.env``, keeping every other line.

    Install calls this at step 2, before ANY compose render — the update's
    Ollama-era switch (step 5d) and the data-identity ``compose config`` run
    before :func:`write_infrastructure_env`, and the key mount does not
    interpolate without its path. :func:`write_infrastructure_env` writes the
    same two values again with the rest."""
    from vco_lib.local_model_server import api_key  # noqa: PLC0415

    try:
        key_file = api_key.ensure_key()
    except api_key.LocalModelsKeyError as exc:
        return False, str(exc)
    return _write_managed_keys(infra_dir, {
        BIND_HOST_KEY: network_bind_host(),
        api_key.KEY_FILE_ENV_KEY: str(key_file),
    })


def code_embed_body_template_drifted(infra_dir: Path, embed_config: dict) -> bool:
    """Does ``<infra_dir>/.env`` carry a ``CODE_EMBED_OLLAMA_BODY`` other than
    the template this checkout resolves for ``embed_config`` (v0.2.103 R42-L1)?

    The template is built from HOST code (the model table's served name; no
    ``keep_alive`` since v0.2.111 — the hub owns idle unload) that is not part
    of the code_embed image, so a release that edits it for an existing model
    changes the template without changing the image digest: the running
    container would keep the old body while host callers send the new one.
    True only for an ``ollama``-backend
    service (the only backend that reads the key) whose on-disk value is
    missing or different; a ``gpu`` / ``openai`` backend is never drifted.
    The on-disk value is read the way compose reads it (last occurrence)."""
    from vco_lib.local_models_embed_body import CONTAINER_BODY_ENV_KEY  # noqa: PLC0415

    wanted = compose_substitution_env(embed_config, infra_dir=infra_dir).get(CONTAINER_BODY_ENV_KEY)
    if wanted is None:
        return False
    return _read_env_keys(infra_dir).get(CONTAINER_BODY_ENV_KEY) != wanted


def _write_managed_keys(infra_dir: Path, managed: "dict[str, str]") -> "tuple[bool, str]":
    """Replace the lines of the ``managed`` keys in ``<infra_dir>/.env``,
    keeping every other line (and the service-endpoints block) verbatim."""
    from vco_lib.atomic import atomic_rewrite_text  # noqa: PLC0415

    if not managed:
        return True, ""
    infra_env = infra_dir / ".env"
    try:
        existing_lines: list[str] = []
        if infra_env.is_file():
            existing_lines = infra_env.read_text(encoding="utf-8").splitlines()
        # The service-endpoints block (write_service_keys) is ANOTHER writer's
        # region of this file: every line inside it is kept verbatim, so this
        # rewrite can never drop or edit a key the rows project — whatever
        # key names the two writers grow in future.
        kept: list[str] = []
        in_block = False
        for ln in existing_lines:
            marker = ln.strip()
            if marker == _SERVICE_BLOCK_BEGIN:
                in_block = True
            if in_block:
                kept.append(ln)
                if marker == _SERVICE_BLOCK_END:
                    in_block = False
                continue
            if any(marker.startswith(f"{k}=") for k in managed):
                continue
            if marker.startswith("# Managed-by-install.py"):
                continue
            kept.append(ln)
        out = kept + [
            "# Managed-by-install.py: compose ${...} substitution keys for the",
            "# Managed-by-install.py: code-embed image build. Re-running install",
            "# Managed-by-install.py: rewrites these lines; edit via install flags.",
        ] + [f"{k}={v}" for k, v in sorted(managed.items())]
        infra_env.parent.mkdir(parents=True, exist_ok=True)
        atomic_rewrite_text(infra_env, "\n".join(out) + "\n")
        return True, ""
    except OSError as exc:
        return False, str(exc)


# ─── One key the launcher owns (v0.2.97 review R5 F40) ──────────────────

#: Keys of ``infrastructure/.env`` the LAUNCHER sets (not install.py): the
#: volumes page's bind-mount root, read by the compose override as
#: ``${VCT_VOLUMES_PATH}``. Closed set — the setter refuses anything else, so
#: this surface keeps one writer per key.
LAUNCHER_INFRA_ENV_KEYS: frozenset[str] = frozenset({"VCT_VOLUMES_PATH"})


def set_infrastructure_env_key(infra_dir: Path, key: str, value: str) -> str:
    """Set ``key=value`` in ``<infra_dir>/.env``: the first line assigning
    ``key`` is replaced in place, else the line is appended — the one
    line-setter, :func:`vco_lib.envfile.set_assignment` (``export KEY=``
    counts and keeps its ``export``). Every other byte is kept: each line
    keeps its own ending (a CRLF file stays CRLF — review R6 F52), a file
    with no trailing newline still has none, and an existing file keeps its
    mode (:func:`vco_lib.atomic.atomic_rewrite_text`). A new file is
    ``KEY=V\\n``.
    Returns ``"set"`` / ``"unchanged"``. The launcher's volumes page used to
    do this with its own Rust read-modify-write — a second writer of this
    file the single-writer lint could not see until it learned the shape.

    Raises ``ValueError`` for a key outside :data:`LAUNCHER_INFRA_ENV_KEYS`
    or a value with a line break, ``OSError`` on a failed write.
    """
    from vco_lib.atomic import atomic_rewrite_text
    from vco_lib.envfile import set_assignment

    if key not in LAUNCHER_INFRA_ENV_KEYS:
        raise ValueError(f"{key} is not a launcher-owned infrastructure/.env key")
    if "\n" in value or "\r" in value:
        raise ValueError(f"{key}: a value cannot contain a line break")
    infra_env = infra_dir / ".env"
    prior = ""
    if infra_env.is_file():
        with infra_env.open(encoding="utf-8", newline="") as handle:
            prior = handle.read()
    text = set_assignment(prior, key, value)
    if text == prior:
        return "unchanged"
    infra_dir.mkdir(parents=True, exist_ok=True)
    atomic_rewrite_text(infra_env, text)
    return "set"


# ─── The service-endpoint keys (v0.2.97 SE-3) ────────────────────────────
#
# ``infrastructure/.env`` is where compose finds the ``${WEAVIATE_PORT}`` /
# ``${VCT_*_DATA_SOURCE}`` / … substitutions the base file declares. Before
# v0.2.97 nothing wrote them persistently (an alt port lived in one install
# run's ``os.environ``; the data-source knobs were documented as a hand edit),
# so every later compose run — the session hook, the boot wrapper, the
# watchdog — bound the defaults. They are now PROJECTED from the launcher.db
# ``service_endpoints`` rows (the one source of truth) by
# :func:`write_service_keys`, which ``service_endpoints.apply_change`` calls on
# every row change. This module stays the file's one writer.

#: Per-service host-port key compose substitutes (``vco_managed`` rows only).
SERVICE_PORT_KEYS: dict[str, str] = {
    "weaviate": "WEAVIATE_PORT",
    "local_models": "LOCAL_MODELS_PORT",
    "code_embed": "CODE_EMBED_PORT",
}
WEAVIATE_GRPC_PORT_KEY = "WEAVIATE_GRPC_PORT"

#: Per-service data-source knob pair ``(SOURCE, VOLUME_NAME)`` — MUST MATCH
#: ``infrastructure/docker-compose.yml``. A HOST PATH goes in SOURCE (compose
#: then mounts a bind); an existing named volume goes in VOLUME_NAME (SOURCE
#: stays unset so the stanza keeps its declared volume key). code_embed's
#: SOURCE knob is ``…_CACHE_SOURCE`` (documented and tested under that name).
DATA_KNOBS: dict[str, tuple[str, str]] = {
    "weaviate": ("VCT_WEAVIATE_DATA_SOURCE", "VCT_WEAVIATE_VOLUME_NAME"),
    "local_models": ("VCT_OLLAMA_DATA_SOURCE", "VCT_OLLAMA_VOLUME_NAME"),
    "code_embed": ("VCT_CODE_EMBED_CACHE_SOURCE", "VCT_CODE_EMBED_VOLUME_NAME"),
}

#: code_embed's CPU (``CODE_EMBED_BACKEND=ollama``) backend reaches the local
#: model server by the in-network name ``vco_local_models`` — which does not
#: exist when that endpoint is not VCO's compose service. Then this key carries
#: a URL that does resolve.
CODE_EMBED_LOCAL_MODELS_URL_KEY = "CODE_EMBED_LOCAL_MODELS_URL"
#: The container-side projection of the own-managed-loopback key origin rule.
CODE_EMBED_LOCAL_MODELS_KEY_ALLOWED_KEY = "CODE_EMBED_LOCAL_MODELS_KEY_ALLOWED"
#: The port the local model server listens on INSIDE its container — the
#: compose default's ``http://vco_local_models:11434``; the Ollama-era
#: ``vco_ollama`` listened on the same one.
IN_NETWORK_LOCAL_MODELS_PORT = 11434

#: v0.2.111 P7: managed keys whose NAME changed — ``{old: new}``. Compose reads
#: only the new names, so an old-named line is dead. Inside the managed block
#: :func:`write_service_keys` reads an old-named line as its new name (a
#: carried value survives the rename); OUTSIDE the block
#: :func:`rename_env_key_lines` renames it once, unless the new name is
#: already assigned. Class-B data knobs (``VCT_OLLAMA_*``) are not renamed.
RENAMED_SERVICE_KEYS: dict[str, str] = {
    "OLLAMA_PORT": "LOCAL_MODELS_PORT",
    "CODE_EMBED_OLLAMA_URL": CODE_EMBED_LOCAL_MODELS_URL_KEY,
}
#: The address compose maps ``vco-host-gateway`` to inside code_embed
#: (``extra_hosts`` in docker-compose.yml). Docker needs the literal
#: ``host-gateway`` for it; podman reaches the host as
#: ``host.containers.internal`` natively and keeps the inert default, because
#: podman 4.x does not accept ``host-gateway`` (plan risk R4).
CODE_EMBED_HOST_GATEWAY_KEY = "VCT_CODE_EMBED_HOST_GATEWAY"
CODE_EMBED_HOST_GATEWAY_NAME = "vco-host-gateway"

#: Every key :func:`write_service_keys` may own.
SERVICE_KEYS: frozenset[str] = frozenset(
    list(SERVICE_PORT_KEYS.values())
    + [WEAVIATE_GRPC_PORT_KEY, CODE_EMBED_LOCAL_MODELS_URL_KEY, CODE_EMBED_HOST_GATEWAY_KEY,
       CODE_EMBED_LOCAL_MODELS_KEY_ALLOWED_KEY]
    + [k for pair in DATA_KNOBS.values() for k in pair]
)

_SERVICE_BLOCK_BEGIN = (
    "# >>> VCO service endpoints: written from launcher.db service_endpoints; "
    "change them with `python -m vco_lib.service_endpoints` >>>"
)
_SERVICE_BLOCK_END = "# <<< VCO service endpoints <<<"

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})


class ServiceKeysResult:
    """What :func:`write_service_keys` did. ``values``: the managed keys now
    in the block. ``superseded``: ``{key: old_value}`` for lines OUTSIDE the
    block that assigned a key the rows now state (the row is the truth; the
    old value is returned so a caller can report it). ``carried``: block
    keys kept although no row stated them (:func:`write_service_keys`).
    ``renamed``: one report line per outside-block line whose pre-v0.2.111
    key name was renamed or left (:func:`rename_env_key_lines`).
    ``notes``: why a key was not written. ``action``: ``"set"`` /
    ``"unchanged"``."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.carried: dict[str, str] = {}
        self.superseded: dict[str, str] = {}
        self.renamed: list[str] = []
        self.notes: list[str] = []
        self.action = "unchanged"


def _rename_outside_lines(text: str, renames: Mapping[str, str]) -> "tuple[str, list[str]]":
    """Pure: *text* with every assignment of an old key name OUTSIDE the
    managed block renamed to its new name (``renames`` = ``{old: new}``),
    unless the new name is already assigned anywhere in the file — then the
    old line is left exactly as it is. Returns the new text and one report
    line per old-named line. Idempotent: a second pass finds no old name. Line
    endings, comments, quoting and every other line are kept byte for byte."""
    import re  # noqa: PLC0415

    from vco_lib.envfile import parse_env_line  # noqa: PLC0415

    lines = text.splitlines(keepends=True)
    assigned: set[str] = set()
    for line in lines:
        pair = parse_env_line(line.rstrip("\r\n"))
        if pair is not None:
            assigned.add(pair[0])
    reports: list[str] = []
    out: list[str] = []
    in_block = False
    for line in lines:
        bare = line.rstrip("\r\n")
        marker = bare.strip()
        if marker == _SERVICE_BLOCK_BEGIN:
            in_block = True
        elif marker == _SERVICE_BLOCK_END:
            in_block = False
        pair = None if in_block else parse_env_line(bare)
        new = renames.get(pair[0]) if pair is not None else None
        if pair is None or new is None:
            out.append(line)
            continue
        old, value = pair
        if new in assigned:
            reports.append(
                f"infrastructure/.env: {old}={value} left as is — {new} is already "
                f"assigned (compose reads only {new}; {old} is the pre-v0.2.111 name)"
            )
            out.append(line)
            continue
        renamed = re.sub(rf"^(\s*(?:export\s+)?){re.escape(old)}(?=\s*=)", rf"\g<1>{new}", line, count=1)
        reports.append(f"infrastructure/.env: renamed {old}={value} to {new}={value} (v0.2.111)")
        assigned.add(new)
        out.append(renamed)
    return "".join(out), reports


def rename_env_key_lines(
    infra_dir: Path, renames: Optional[Mapping[str, str]] = None,
) -> "list[str]":
    """The §3.3 pass on its own: rename every outside-block line of
    ``infrastructure/.env`` that assigns a pre-v0.2.111 key name
    (:data:`RENAMED_SERVICE_KEYS`) to its new name, unless the new name is
    already assigned. Returns one report line per old-named line (empty: no
    old name, nothing written). :func:`write_service_keys` runs the same pass
    on every call, so the managed block and the user's lines move together."""
    from vco_lib.atomic import atomic_rewrite_text  # noqa: PLC0415

    infra_env = Path(infra_dir) / ".env"
    if not infra_env.is_file():
        return []
    with infra_env.open(encoding="utf-8", newline="") as handle:
        prior = handle.read()
    text, reports = _rename_outside_lines(prior, RENAMED_SERVICE_KEYS if renames is None else renames)
    if text != prior:
        atomic_rewrite_text(infra_env, text)
    return reports


def _env_value(value: str) -> str:
    """One ``.env`` value, quoted when it needs to be. Single quotes: compose
    and python-dotenv (podman-compose's reader) take them literally, so a
    ``$`` in a path is never interpolated."""
    if "\n" in value or "\r" in value:
        raise ValueError(f"a value cannot contain a line break: {value!r}")
    if value and all(c.isalnum() or c in "/._-:+@%,=" for c in value):
        return value
    if "'" in value:
        raise ValueError(f"a value with a single quote cannot be written safely: {value!r}")
    return f"'{value}'"


def _host_alias_for(runtime: Optional[str]) -> Optional[str]:
    if runtime == "podman":
        return "host.containers.internal"
    if runtime == "docker":
        return CODE_EMBED_HOST_GATEWAY_NAME
    return None


def service_key_values(
    rows: "Mapping[str, Any]", *, runtime: Optional[str] = None,
) -> tuple[dict[str, str], list[str]]:
    """Pure: the managed keys *rows* state (``""`` = stated ABSENT), plus
    notes for keys it could not decide.

    A service with NO row states no endpoint/data values (compose's default
    key permission is deny, and this writer never carries an earlier allow).
    PORT keys come from container-backed ``vco_managed`` rows
    only. A DATA knob comes from ANY container-backed row that carries an
    observed mount, whatever its mode: the mount is a fact about the data location, not about who owns
    the container, and compose substitutes ``${VCT_*_DATA_SOURCE:-<empty
    volume>}`` for ANY recreate — install step 5 and the deferral's printed
    command both. On a real machine Ollama is often ``adopted_container``
    (item 2: gating the knob on ``vco_managed`` pointed such a recreate at
    the empty named volume). A row without a mount states NO knob — this
    function never states one absent — and :func:`write_service_keys` then
    KEEPS the knob the file already carries (in its block or outside it): a
    missing mount never re-points the service at compose's default
    (possibly empty) volume (v0.2.100 W2R-01; the v0.2.98 knob loss).
    ``CODE_EMBED_LOCAL_MODELS_URL`` is stated when the local-models row is
    native or NOT ``vco_managed``; *runtime* picks the host alias for a local
    native server or an adopted Ollama on this machine (``podman``/``docker``)."""
    from vco_lib.containers import canonical_name  # noqa: PLC0415
    from vco_lib.service_endpoints import managed_container, render_grpc_port, render_url  # noqa: PLC0415

    values: dict[str, str] = {}
    notes: list[str] = []
    for service, port_key in SERVICE_PORT_KEYS.items():
        row = rows.get(service)
        if row is None:
            continue
        native = getattr(row, "backend", "container") == "native"
        if row.mode == "vco_managed" and not native:
            values[port_key] = str(int(row.port))
            if service == "weaviate":
                values[WEAVIATE_GRPC_PORT_KEY] = str(render_grpc_port(row))
        mount = None if native else row.data_mount
        if mount:
            source_key, volume_key = DATA_KNOBS[service]
            kind, source = mount.get("kind"), str(mount.get("source") or "")
            if kind == "bind" and source:
                values[source_key] = source
                values[volume_key] = ""
            elif kind == "volume" and source:
                values[volume_key] = source
                values[source_key] = ""
    ollama = rows.get("local_models")
    if ollama is not None:
        key_allowed = bool(ollama.mode == "vco_managed" and ollama.host in _LOCAL_HOSTS)
        values[CODE_EMBED_LOCAL_MODELS_KEY_ALLOWED_KEY] = "1" if key_allowed else "0"
    if ollama is not None and (ollama.mode != "vco_managed"
                               or getattr(ollama, "backend", "container") == "native"):
        if ollama.host in _LOCAL_HOSTS:
            alias = _host_alias_for(runtime)
            if alias is None:
                notes.append(
                    f"{CODE_EMBED_LOCAL_MODELS_URL_KEY} not written: the container runtime is "
                    "unknown, so the host alias code_embed must use for this machine's "
                    "local model server cannot be chosen"
                )
            else:
                values[CODE_EMBED_LOCAL_MODELS_URL_KEY] = f"{ollama.scheme}://{alias}:{int(ollama.port)}"
                values[CODE_EMBED_HOST_GATEWAY_KEY] = "host-gateway" if runtime == "docker" else ""
        else:
            values[CODE_EMBED_LOCAL_MODELS_URL_KEY] = render_url("local_models", ollama)
            values[CODE_EMBED_HOST_GATEWAY_KEY] = ""
    elif ollama is not None and managed_container("local_models", ollama) != canonical_name("local_models"):
        # VCO's container-backed compose service, but its row names another
        # container: before install's v0.2.111 switch-over that is the
        # Ollama-era `vco_ollama` (same compose network, same in-container
        # port) and the compose default's `vco_local_models` does not exist
        # yet. The switch rewrites the row, and this key leaves with the next
        # block rewrite. (A native row never reaches here: the branch above.)
        name = managed_container("local_models", ollama)
        values[CODE_EMBED_LOCAL_MODELS_URL_KEY] = (
            f"http://{name}:{IN_NETWORK_LOCAL_MODELS_PORT}")
        values[CODE_EMBED_HOST_GATEWAY_KEY] = ""
    # When the row names VCO's canonical container the in-network default is
    # right and nothing is stated: a URL this writer put in its block earlier
    # leaves with the block rewrite, and a user line OUTSIDE the block (the
    # documented power-user override to a server on the host) is kept.
    return values, notes


def _carried_keys(rows: "Mapping[str, Any]", stated: Mapping[str, str]) -> list[str]:
    """The block keys :func:`write_service_keys` keeps although *rows* do
    not state them (its docstring): the data knobs of every container-backed
    service whose row states neither half of its pair, and every key of a
    service with no row at all. A native row carries neither."""
    keys: list[str] = []
    for service, pair in DATA_KNOBS.items():
        row = rows.get(service)
        if row is not None and getattr(row, "backend", "container") == "native":
            # A native endpoint has no compose port or data mount to carry.
            continue
        if not any(k in stated for k in pair):
            keys.extend(pair)
        if rows.get(service) is None:
            keys.append(SERVICE_PORT_KEYS[service])
            if service == "weaviate":
                keys.append(WEAVIATE_GRPC_PORT_KEY)
    if rows.get("local_models") is None:
        keys += [CODE_EMBED_LOCAL_MODELS_URL_KEY, CODE_EMBED_HOST_GATEWAY_KEY]
    return [k for k in keys if k not in stated]


def _refuse_data_binds_over_models(infra_dir: Path, stated: Mapping[str, str]) -> None:
    """Raise ``ValueError`` when a data knob *stated* would bind a service's
    data to a folder that overlaps the local model files directory (the same
    refusal the launcher's storage settings apply:
    :func:`vco_lib.local_model_server.provision_wire.bind_path_refusals`).

    Such a mount is an observed fact about a running container, so it is not
    silently dropped (the next recreate would re-point the service at its
    empty default volume, W2R-01) nor projected (provisioning would then
    place model files in that service's data). The caller refuses: the
    recreate guard reports it and stops nothing, ``apply_change`` records it."""
    from vco_lib.local_model_server import provision_wire  # noqa: PLC0415

    binds = {source_key: stated[source_key] for source_key, _volume_key in DATA_KNOBS.values()
             if stated.get(source_key)}
    problems = []
    for key, path in sorted(binds.items()):
        problems += [f"{key}: {why}" for why in provision_wire.bind_path_refusals(infra_dir, [path])]
    if problems:
        raise ValueError("; ".join(problems))


def write_service_keys(
    infra_dir: Path,
    rows: "Mapping[str, Any]",
    *,
    runtime: Optional[str] = None,
) -> ServiceKeysResult:
    """Project the managed ``infrastructure/.env`` keys from the
    ``service_endpoints`` *rows* (``{service: EndpointRow}``).

    The keys live in ONE marker-delimited block this function owns: every
    call rewrites the block from the rows, so a port / URL key a PRESENT row
    no longer states leaves the block. Two kinds of block line are carried
    forward instead (``carried`` lists them), because not stating a key is
    not a statement that it is absent:

    * a DATA KNOB (:data:`DATA_KNOBS`) whose service's row states neither
      half of the pair — no row, or a CONTAINER-BACKED row (of any mode)
      that records no mount. A native row has no compose data mount, so its
      knobs are never carried; a row with no ``backend`` attribute (the
      duck-typed row contract) counts as container-backed. A data knob leaves the block only when the row states the other
      half (a bind replaces a volume name and vice versa).
      Dropping it would make the next compose run recreate the service onto
      its default volume — v0.2.100 W2R-01: a batch that projected service
      B from a map still holding A's NULL row erased A's just-recorded knob;
    * every key of a service with NO row (its port keys; for the local model server, the
      ``CODE_EMBED_LOCAL_MODELS_URL`` pair).

    A carried key that a line OUTSIDE the block also assigns is not carried
    (the outside line stays, and compose never sees two assignments). A line
    OUTSIDE the block that assigns a key the rows now state (a value, or
    stated-absent — the other half of a data-knob pair) is removed, and its
    old value reported in ``superseded``: the row is the source of truth. An
    outside line for a key the rows do NOT state is left exactly as it is.
    Every other byte of the file is kept.

    *runtime* (``podman``/``docker``) is needed only for a native or adopted
    local model server on this machine; ``None`` resolves it (``vco_lib.containers.resolve``) only
    in that case. Raises ``ValueError`` for an unwritable value — including
    a data bind that overlaps the local model files directory
    (:func:`_refuse_data_binds_over_models`) — and ``OSError`` on a failed
    write.
    """
    from vco_lib.atomic import atomic_rewrite_text  # noqa: PLC0415
    from vco_lib.envfile import parse_env_line  # noqa: PLC0415

    ollama = rows.get("local_models")
    if (runtime is None and ollama is not None
            and (ollama.mode != "vco_managed"
                 or getattr(ollama, "backend", "container") == "native")
            and ollama.host in _LOCAL_HOSTS):
        try:
            from vco_lib import containers as _containers  # noqa: PLC0415

            runtime = _containers.resolve(probe_compose=False).runtime
        except Exception:  # noqa: BLE001 — unresolved ⇒ noted, never guessed
            runtime = None
    stated, notes = service_key_values(rows, runtime=runtime)
    _refuse_data_binds_over_models(infra_dir, stated)
    result = ServiceKeysResult()
    result.notes = notes
    written = {k: v for k, v in stated.items() if v != ""}

    infra_env = infra_dir / ".env"
    prior = ""
    if infra_env.is_file():
        with infra_env.open(encoding="utf-8", newline="") as handle:
            prior = handle.read()
    eol = "\r\n" if "\r\n" in prior else "\n"
    # v0.2.111 P7 (§3.3): a user line OUTSIDE the block that still assigns a
    # pre-v0.2.111 name (``OLLAMA_PORT``, ``CODE_EMBED_OLLAMA_URL``) is renamed
    # first, so a port the user moved by hand keeps reaching compose; from
    # here on it is an ordinary outside line under its new name.
    renamed_text, result.renamed = _rename_outside_lines(prior, RENAMED_SERVICE_KEYS)
    kept: list[str] = []
    block_prior: dict[str, str] = {}   # the block's current assignments
    outside: set[str] = set()          # keys assigned by a line kept outside the block
    block_at: Optional[int] = None  # where an existing block stood: rewritten IN PLACE
    in_block = False
    for line in renamed_text.splitlines():
        marker = line.strip()
        if marker == _SERVICE_BLOCK_BEGIN:
            in_block = True
            if block_at is None:
                block_at = len(kept)
            continue
        pair = parse_env_line(line)
        if in_block:
            if marker == _SERVICE_BLOCK_END:
                in_block = False
            elif pair is not None and pair[0] in RENAMED_SERVICE_KEYS:
                # A block this writer wrote before v0.2.111: its old-named
                # line is read under the new name (a value the block already
                # carries under the new name wins).
                block_prior.setdefault(RENAMED_SERVICE_KEYS[pair[0]], pair[1])
            elif pair is not None and pair[0] in SERVICE_KEYS:
                block_prior[pair[0]] = pair[1]
            continue
        if pair is not None and pair[0] in stated:
            if pair[1] != written.get(pair[0], ""):
                result.superseded[pair[0]] = pair[1]
            continue
        if pair is not None:
            outside.add(pair[0])
        kept.append(line)
    for key in _carried_keys(rows, stated):
        value = block_prior.get(key, "")
        if value and key not in outside:
            written[key] = value
            result.carried[key] = value
    block: list[str] = []
    if written:
        block = [_SERVICE_BLOCK_BEGIN]
        block.extend(f"{k}={_env_value(v)}" for k, v in sorted(written.items()))
        block.append(_SERVICE_BLOCK_END)
    if block_at is not None:
        lines = kept[:block_at] + block + kept[block_at:]
    else:
        while kept and not kept[-1].strip():
            kept.pop()
        lines = list(kept)
        if block:
            if lines:
                lines.append("")
            lines.extend(block)
    text = eol.join(lines) + eol if lines else ""
    result.values = written
    if text == prior:
        return result
    infra_dir.mkdir(parents=True, exist_ok=True)
    atomic_rewrite_text(infra_env, text)
    result.action = "set"
    # Every caller discards the result object; a rename of a line the USER
    # wrote is reported where they will see it. It happens once (the pass is
    # idempotent), so a session hook prints it at most one time.
    for line in result.renamed:
        print(line, file=sys.stderr)
    return result


def _read_env_keys(infra_dir: Path) -> "dict[str, str]":
    out: "dict[str, str]" = {}
    try:
        text = (Path(infra_dir) / ".env").read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in line:
            key, _, val = line.partition("=")
            out[key.strip()] = val.strip()
    return out


def refresh_code_embed_marker(infra_dir: Path, *, app_state=None, binding_rows=None,
                              environ=None) -> dict:
    """Recompute ``CODE_EMBED_IN_STACK`` from the ONE decision
    (:func:`vco_lib.code_embed_serving.code_embed_in_stack`) after a code-model
    selection changed — run by the hub watchdog when the selection inputs in
    launcher.db change (v0.2.102 W6-B2, owner ruling "projects actually use
    the selected embedding model"): selecting CodeSage on a GPU host whose
    install runs no container brings it up WITHOUT re-running the installer.

    * GPU verdict: install's ``CODE_EMBED_HOST_GPU`` (absent on an install from
      before this key → probed with ``vco_lib.gpu_device``).
    * In stack → the container's pairing is CodeSage's (``gpu`` backend +
      CodeSage id — the one model it serves), so the watchdog's compose brings
      up a container that serves it.
    * Out of stack → only the marker drops: the watchdog stops supervising;
      the container and its volumes are never touched.

    Returns ``{"ok", "in_stack", "changed"}``."""
    from vco_lib.code_embed_serving import (
        APP_STATE_KEY_DEFAULT_CODE_EMBED,
        CODE_EMBED_GPU_MODEL,
        code_embed_in_stack,
        code_models_in_use,
        container_pairing,
    )

    current = _read_env_keys(infra_dir)
    gpu_raw = current.get(CODE_EMBED_HOST_GPU_KEY, "").lower()
    if gpu_raw in ("true", "false"):
        has_gpu = gpu_raw == "true"
    else:
        try:
            from vco_lib import gpu_device  # noqa: PLC0415

            has_gpu = bool(gpu_device.enumerate_gpus())
        except Exception:  # noqa: BLE001 — unprobeable ⇒ no GPU claimed
            has_gpu = False
    reader = app_state
    if reader is None:
        from vco_lib.launcher_db_reader import read_app_state_value as reader  # noqa: PLC0415
    try:
        install_model = str(reader(APP_STATE_KEY_DEFAULT_CODE_EMBED) or "")
    except Exception:  # noqa: BLE001
        install_model = ""
    in_stack = code_embed_in_stack(has_gpu, code_models_in_use(
        install_model, environ=environ, app_state=reader, binding_rows=binding_rows))
    managed = {CODE_EMBED_IN_STACK_KEY: "true" if in_stack else "false"}
    if in_stack:
        pairing = container_pairing(CODE_EMBED_GPU_MODEL)
        if pairing is not None:
            managed["CODE_EMBED_BACKEND"], managed["CODE_EMBED_MODEL"] = pairing
    changed = any(current.get(k) != v for k, v in managed.items())
    if not changed:
        return {"ok": True, "in_stack": in_stack, "changed": False}
    ok, msg = _write_managed_keys(Path(infra_dir), managed)
    return {"ok": ok, "in_stack": in_stack, "changed": ok, **({"error": msg} if not ok else {})}


def _main(argv: "list[str] | None" = None) -> int:
    """``python -m vco_lib.compose_env set --infra-dir D --key K --value V``
    — one JSON object on stdout (``{"ok": true, "action": …}`` or
    ``{"ok": false, "error": …, "message": …}``)."""
    import argparse
    import json

    parser = argparse.ArgumentParser(prog="python -m vco_lib.compose_env")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_set = sub.add_parser("set", help="set one launcher-owned key in infrastructure/.env")
    p_set.add_argument("--infra-dir", required=True)
    p_set.add_argument("--key", required=True, choices=sorted(LAUNCHER_INFRA_ENV_KEYS))
    p_set.add_argument("--value", required=True)
    p_ref = sub.add_parser("refresh-code-embed-marker",
                           help="recompute CODE_EMBED_IN_STACK after a code-model selection change")
    p_ref.add_argument("--infra-dir", required=True)
    sub.add_parser("bind-host", help="print the validated compose publish bind host")
    args = parser.parse_args(argv)
    if args.cmd == "bind-host":
        print(network_bind_host())
        return 0
    if args.cmd == "refresh-code-embed-marker":
        result = refresh_code_embed_marker(Path(args.infra_dir))
        print(json.dumps(result))
        return 0 if result.get("ok") else 4
    try:
        action = set_infrastructure_env_key(Path(args.infra_dir), args.key, args.value)
    except (ValueError, OSError) as exc:
        print(json.dumps({"ok": False, "error": "set_failed", "message": str(exc)}))
        return 4
    print(json.dumps({"ok": True, "action": action, "key": args.key}))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
