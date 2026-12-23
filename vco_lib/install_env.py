# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The orchestrator root's ``.env``, as ``install.py`` writes it (v0.2.97).

One writer per concern:

  * the canonical keys (service URLs, embedding profile, KG collections,
    shared-KG flags) live in the VCO-managed block, written by
    :func:`vco_lib.env_template.apply_env_template` — the one ``.env``
    writer, the same one the launcher uses for every project;
  * the install-time-only keys (``WEAVIATE_GRPC_PORT``, the embedding
    model / dims / backend, ``CODE_EMBED_*`` service settings,
    ``EMBEDDING_PROVIDER``, ``VCT_TELEMETRY``) are rendered HERE, by
    :func:`render_install_env_tail`, as the text a NEW file starts with.
    They are user-owned lines from then on: nothing rewrites them, except
    ``VCT_TELEMETRY``, the telemetry master switch, whose one writer is
    :func:`vco_lib.telemetry_switch.set_master` (the launcher,
    ``vct-cli telemetry on|off``).

Before v0.2.97 ``install.py`` wrote the whole file itself on a fresh
install, appended a managed block with placeholder values
(``PROJECT_NAME=<project>``, ``KG_COLLECTION=Project_KnowledgeGraph``) on a
re-install, and appended annotated lines on ``--update`` — three writers,
one file. All three now go through :func:`write_orchestrator_env`.

No third-party imports: ``install.py`` reaches this before its venv is
guaranteed complete.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from vco_lib.cuda_build import code_embed_dockerfile

_SHARED_KG_DEFAULT = "VibeCodedOrchestrator_KnowledgeGraph"


def orchestrator_env_template_keys(
    environ: Mapping[str, str],
    *,
    default_weaviate_port: int,
    default_ollama_port: int,
    default_code_embed_port: int,
    active_embedding: Optional[str] = None,
    project_name: Optional[str] = None,
    code_graph_project: Optional[str] = None,
) -> dict[str, str]:
    """The managed-block keys for the orchestrator root, from install.py's
    resolved state (``environ`` — ``_ensure_collections`` and the embedding
    reconcile publish their results there).

    ``PROJECT_NAME`` / ``CODE_GRAPH_PROJECT`` come ONLY from the explicit
    arguments — install.py passes the root's own resolved identity
    (:func:`vco_lib.project_identity.resolve_identity`, registered rows only)
    — and are never read from ``environ``: install.py never publishes them
    there, so an ``environ`` value is the CALLER's shell, typically another
    project's sourced ``.env`` (review R5 F41). Unknown → not rendered: a
    made-up name (the old ``<project>`` / ``Project`` placeholders) is worse
    than none — every shell that sources the file would carry it.
    """
    weaviate_port = environ.get("WEAVIATE_PORT", str(default_weaviate_port))
    ollama_port = environ.get("LOCAL_MODELS_PORT", str(default_ollama_port))
    code_embed_port = environ.get("CODE_EMBED_PORT", str(default_code_embed_port))
    keys: dict[str, str] = {}
    name = (project_name or "").strip()
    if name:
        keys["PROJECT_NAME"] = name
    prefix = (code_graph_project or "").strip()
    if prefix:
        keys["CODE_GRAPH_PROJECT"] = prefix
    keys.update({
        "KG_COLLECTION": environ.get("KG_COLLECTION", "KnowledgeGraph"),
        "DEVELOPMENT_COLLECTION": environ.get("DEVELOPMENT_COLLECTION", "Development"),
        "SHARED_KG_COLLECTION": environ.get("SHARED_KG_COLLECTION", _SHARED_KG_DEFAULT),
        "SHARED_KG_WRITE_DISABLED": "false",
        "SHARED_KG_OPT_OUT": "false",
        "SHARED_KG_READ_DISABLED": "false",
        "ACTIVE_EMBEDDING": active_embedding or environ.get("ACTIVE_EMBEDDING", "qwen3"),
        "WEAVIATE_URL": f"http://localhost:{weaviate_port}",
        "WEAVIATE_PORT": weaviate_port,
        "LOCAL_MODELS_URL": f"http://localhost:{ollama_port}",
        "LOCAL_MODELS_PORT": ollama_port,
        "CODE_EMBED_URL": f"http://localhost:{code_embed_port}",
        "CODE_EMBED_PORT": code_embed_port,
    })
    return keys


def registered_identity_keys(root: Path) -> tuple[Optional[str], Optional[str]]:
    """``(PROJECT_NAME, CODE_GRAPH_PROJECT)`` for ``root`` from its REGISTERED
    launcher row (:func:`vco_lib.project_identity.resolve_identity`), or
    ``(None, None)`` when the root is not registered yet (a first install
    runs before the launcher adds it) or ``launcher.db`` cannot be read. The
    last-resort basename identity is deliberately NOT used — it is a guess,
    and fill-only would keep it forever."""
    try:
        from vco_lib.project_identity import resolve_identity

        identity, _snapshot = resolve_identity(root)
    except Exception:  # noqa: BLE001 — an unreadable DB means "not known"
        return None, None
    if identity is None or not identity.registered:
        return None, None
    return identity.name or None, identity.codegraph_prefix or None


def render_install_env_tail(
    embed_config: Mapping[str, Any],
    *,
    weaviate_grpc_port: str,
    code_embed_port: str,
    telemetry_enabled: bool,
    concurrency_lines: Sequence[str] = (),
) -> str:
    """The install-time-only part of a fresh orchestrator ``.env``: the
    same lines ``install.py`` wrote before v0.2.97, minus the canonical
    keys (those are the managed block's now). Ends with a blank line; the
    managed block follows it."""
    lines = [
        "# VibeCoded Tools — Orchestrator Configuration",
        "# Generated by install.py — edit as needed",
        "# Service URLs, the embedding profile and the KG collections live in",
        "# the VCO-MANAGED block at the end. To override one, set it anywhere",
        "# OUTSIDE that block — VCO then stops writing it.",
        "",
        "# Weaviate",
        f"WEAVIATE_GRPC_PORT={weaviate_grpc_port}",
        "",
        "# Embedding models",
        f"EMBEDDING_MODEL={embed_config['text_model']}",
        f"EMBEDDING_DIMS={embed_config['text_dims']}",
        f"CODE_EMBED_BACKEND={embed_config['code_backend']}",
        f"CODE_EMBED_MODEL={embed_config['code_model']}",
        f"CODE_EMBED_DIMS={embed_config['code_dims']}",
        f"CODE_EMBED_SERVICE_URL=http://localhost:{code_embed_port}",
        # v0.2.77 5c task 2: hardware-derived in-flight cap (honour-explicit).
        *concurrency_lines,
        # v0.2.50 audit F1: NVIDIA hosts opt into the CUDA code-embed image;
        # the compose file reads ${CODE_EMBED_DOCKERFILE:-Dockerfile} from
        # infrastructure/.env, which compose_env keeps current; this line is
        # the same choice for a shell that sources this file.
        *([f"CODE_EMBED_DOCKERFILE={code_embed_dockerfile(embed_config.get('cuda_build'))}"]
          if embed_config.get("gpu_vendor") == "nvidia" else []),
        "",
        "# Cross-project shared KG (all vco installs on this machine read",
        "# from it alongside their own KG by default — v0.2.46 added a",
        "# symmetric per-project READ opt-out gate, asymmetric-by-default).",
        "# Seeded at install time from vibecoded-orchestrator/knowledge/.",
        "# Set SHARED_KG_WRITE_DISABLED=true to gate WRITES from this project,",
        "# SHARED_KG_READ_DISABLED=true to gate READS. SHARED_KG_OPT_OUT is",
        "# the legacy write alias kept for ~3 releases (target removal:",
        "# 2026-08); no read alias because the read path was unconditional",
        "# pre-v0.2.46.",
        "",
    ]
    if embed_config.get("openai_key"):
        # v0.2.97: the KEY itself is never written here — install.py stores
        # it (vco_lib.openai_key) in the launcher keychain or the file store,
        # where every reader resolves it.
        lines += [
            "# OpenAI embeddings — the API key is in the launcher keychain /",
            "# ~/.vct-secrets (slot `openai_api_key`), never in this file.",
            "EMBEDDING_PROVIDER=openai",
            "",
        ]
    else:
        lines += ["# Embedding provider", "EMBEDDING_PROVIDER=ollama", ""]
    lines += [
        "# Anonymous telemetry (default: off — README promise)",
        "# Set to 'true' to enable; collector + uploader both honour this.",
        # B7: canonical key is VCT_TELEMETRY; VIBECODED_TELEMETRY is a
        # read-time alias in the telemetry module only.
        f"VCT_TELEMETRY={'true' if telemetry_enabled else 'false'}",
        "",
    ]
    return "\n".join(lines) + "\n"


def write_orchestrator_env(
    root: Path,
    keys: Mapping[str, str],
    *,
    tail: Optional[str] = None,
) -> dict[str, list[str]]:
    """Write ``<root>/.env`` through the one ``.env`` writer.

    A missing file is created as ``tail`` + the managed block. An existing
    file is refreshed FILL-ONLY (``keep_existing_values``): install.py's
    resolution on a re-install or ``--update`` is not authoritative over a
    file the user (or an earlier install) settled, so keys are added,
    never changed or dropped; a key the user sets outside the block is
    never rendered at all. Returns :func:`apply_env_template`'s report.
    """
    from vco_lib.env_template import apply_env_template

    return apply_env_template(
        keys, project_folder=root, scaffold=tail, keep_existing_values=True
    )


__all__ = [
    "orchestrator_env_template_keys",
    "render_install_env_tail",
    "write_orchestrator_env",
]
