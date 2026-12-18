# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The local model server's API key — the ONE home (v0.2.111 NETX).

Owner ruling 2026-12-16 (plan PLAN-V02111-NATIVE-GPU, "network exposure"):
``llama-server`` — the container AND the native build — runs with
``--api-key-file <path>``, one key per machine, and every VCO client of
``LOCAL_MODELS_URL`` sends it. Measured on the pinned build b13043 (fixture
``tests/fixtures/local_models_api_key_probe/``): with a key file, every route
answers ``401 {"error": {"type": "authentication_error"}}`` without the key —
``/v1/embeddings``, ``/v1/chat/completions``, ``/models``, ``/v1/models``,
``/models/load``, ``/models/unload``, ``/slots``, ``/props`` — and only
``/health`` (and ``/v1/health``) stay public.

What this module decides, and nothing else does:

* :func:`key_path` — ``<vct root>/keys/local-models.key``. The directory is
  ``0700`` on POSIX; the file ``0600`` on POSIX and an owner-only ACL on
  Windows (:func:`model_router.fileperms.restrict_to_owner`, the one strict
  cross-OS implementation; a file that cannot be locked down is removed and
  the error raised).
* :func:`ensure_key` — creates the key ONCE (``secrets.token_urlsafe``) and
  never replaces an existing one: the file is published with a hard link from
  a private temp file, which fails when the name already exists, so two
  concurrent installs cannot leave clients and server with different keys.
  A present but unusable file (empty, wrong shape) is an error naming the
  fix, never silently regenerated.
* :func:`read_key` / :func:`auth_headers` / :func:`auth_headers_for` — the
  validated key/header and the URL-origin guard every Python client uses. A
  missing key or a non-own URL raises :class:`LocalModelsKeyError`; a client
  never retries without the key or sends it to a shell-stated foreign URL.

The key itself is never printed, logged, put in argv, an env file, the launch
descriptor or the KG: llama-server reads the FILE (``--api-key-file``), compose
mounts the FILE read-only (``infrastructure/.env`` carries its PATH under
:data:`KEY_FILE_ENV_KEY`), and the Rust side asks this module for the path
(``python -m vco_lib.local_model_server.launch paths --json`` → ``api_key``).
"""

from __future__ import annotations

import os
import re
import secrets
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

__all__ = [
    "CONTAINER_KEY_FILE_ENV",
    "CONTAINER_KEY_PATH",
    "KEY_DIRNAME",
    "KEY_FILENAME",
    "KEY_FILE_ENV_KEY",
    "LocalModelsKeyError",
    "REMEDY",
    "auth_headers",
    "auth_headers_for",
    "ensure_key",
    "install_step",
    "key_path",
    "main",
    "read_key",
]

KEY_DIRNAME = "keys"
KEY_FILENAME = "local-models.key"
#: Where compose mounts the key file (read-only) inside the ``local_models``
#: and ``code_embed`` containers. MUST MATCH infrastructure/docker-compose.yml
#: (pinned by tests/test_v02111_netx_exposure.py).
CONTAINER_KEY_PATH = "/run/vco/local-models.key"
#: ``infrastructure/.env`` key carrying the key file's HOST path (the mount
#: source) — written by :mod:`vco_lib.compose_env`, never the value.
KEY_FILE_ENV_KEY = "VCT_LOCAL_MODELS_KEY_FILE"
#: The code_embed container's env var naming the key file it reads (the image
#: has no vco_lib — claude_mcp_servers/code_embedding_service/server.py).
CONTAINER_KEY_FILE_ENV = "LOCAL_MODELS_API_KEY_FILE"
REMEDY = "python install.py --update"

#: ``secrets.token_urlsafe(32)`` → 43 characters of ``[A-Za-z0-9_-]``. A key
#: never starts with ``#`` (llama-server reads lines starting with a hash as
#: comments) and never contains whitespace or a newline.
_TOKEN_BYTES = 32
_KEY_SHAPE = re.compile(r"[A-Za-z0-9_-]{32,256}")


class LocalModelsKeyError(RuntimeError):
    """The local model server key is missing, unreadable or malformed (a
    broken install: :func:`ensure_key` runs on every install and update)."""


def _vct_root(vct_root: Optional[Path]) -> Path:
    if vct_root is not None:
        return Path(vct_root)
    from vco_lib.paths import vct_root_dir

    return vct_root_dir()


def key_path(vct_root: Optional[Path] = None) -> Path:
    """``<vct root>/keys/local-models.key`` (the file may not exist yet)."""
    return _vct_root(vct_root) / KEY_DIRNAME / KEY_FILENAME


def _restrict(path: Path) -> None:
    """Owner-only, loud (the gateway's strict helper; see module docstring)."""
    from vco_lib.gateway_package import ensure_importable

    ensure_importable()
    from model_router.fileperms import restrict_to_owner  # pyright: ignore[reportMissingImports]

    restrict_to_owner(path)


def _make_private_dir(directory: Path) -> None:
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        raise LocalModelsKeyError(f"cannot create the key directory {directory}: {exc}") from exc
    if directory.is_symlink() or not directory.is_dir():
        raise LocalModelsKeyError(f"{directory} is not a real directory — refusing to keep the key there")
    if os.name != "nt":
        # Windows: the file itself gets the owner-only ACL (_restrict); the
        # directory keeps its inherited ACL so the owner can still delete the
        # file (an (R,W)-only grant on the directory would drop DELETE_CHILD).
        try:
            os.chmod(directory, 0o700)
        except OSError as exc:
            raise LocalModelsKeyError(f"cannot make {directory} owner-only: {exc}") from exc


def _read_raw(path: Path) -> str:
    if path.is_symlink():
        raise LocalModelsKeyError(
            f"the local model server key {path} is a symlink — refusing it; remove it and run {REMEDY}")
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError as exc:
        raise LocalModelsKeyError(
            f"the local model server key {path} is missing — run {REMEDY} to create it") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise LocalModelsKeyError(
            f"the local model server key {path} cannot be read ({type(exc).__name__}: {exc}) — "
            f"check its permissions, or run {REMEDY}") from exc


def read_key(vct_root: Optional[Path] = None) -> str:
    """The key, validated. Raises :class:`LocalModelsKeyError` (naming the
    path and :data:`REMEDY`, never the key) when it is missing, unreadable or
    not the shape :func:`ensure_key` writes."""
    path = key_path(vct_root)
    value = _read_raw(path)
    if not _KEY_SHAPE.fullmatch(value):
        raise LocalModelsKeyError(
            f"the local model server key {path} is not a key VCO wrote (empty or malformed) — "
            f"delete it and run {REMEDY} to create a new one")
    return value


def auth_headers(vct_root: Optional[Path] = None) -> dict[str, str]:
    """``{"Authorization": "Bearer <key>"}`` — the ONE header every Python
    client of the local model server sends."""
    return {"Authorization": f"Bearer {read_key(vct_root)}"}


def auth_headers_for(url: str, vct_root: Optional[Path] = None,
                     row: Optional[Any] = None) -> dict[str, str]:
    """Headers for *url*, strictly refusing a non-own local-models origin.

    This includes shell ``OLLAMA_URL`` / ``LOCAL_MODELS_URL`` fallbacks: those
    strings select a request URL but can never authorize sending the machine
    key. A caller surfaces :class:`LocalModelsKeyError`; it must not retry
    without authentication or silently send the key to the stated URL. Install
    may supply its already-decided in-memory *row* when launcher.db is
    unavailable; that row still passes exactly the same origin checks.
    """
    from vco_lib.service_probe_http import _managed_local_models_row, key_origin_required  # noqa: PLC0415

    authorized_row = row if row is not None else _managed_local_models_row()
    if not key_origin_required(url, authorized_row):
        raise LocalModelsKeyError(
            "refusing to send the local model server key to a URL that is not VCO's own "
            "vco_managed loopback local_models endpoint"
        )
    return auth_headers(vct_root)


def ensure_key(vct_root: Optional[Path] = None) -> Path:
    """Create the key once; return its path. An existing valid key is kept
    (and its owner-only permission re-applied); an existing INVALID one raises
    — it is never replaced without the user deleting it."""
    path = key_path(vct_root)
    _make_private_dir(path.parent)
    if path.exists() or path.is_symlink():
        read_key(vct_root)  # validates; raises on a broken file
        try:
            _restrict(path)
        except Exception as exc:  # noqa: BLE001 — PermissionHardeningError and friends
            raise LocalModelsKeyError(
                f"the local model server key {path} could not be restricted to your user "
                f"account ({exc})") from exc
        return path
    tmp = path.parent / f".{KEY_FILENAME}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    data = (secrets.token_urlsafe(_TOKEN_BYTES) + "\n").encode("ascii")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            # Windows: POSIX 0600 does not restrict an inherited ACL. Harden
            # the temporary inode BEFORE either of its names is published.
            _restrict(tmp)
        except Exception as exc:  # noqa: BLE001 — PermissionHardeningError and friends
            raise LocalModelsKeyError(
                f"the local model server key {tmp} could not be restricted to your user "
                f"account ({exc}); it was not published") from exc
        try:
            # Publish without ever replacing: link() fails when the name
            # exists, so a concurrent ensure_key keeps the FIRST key (a
            # rename would swap the inode under a running container's
            # bind mount).
            os.link(tmp, path)
        except FileExistsError:
            pass
    except OSError as exc:
        raise LocalModelsKeyError(f"cannot create the local model server key {path}: {exc}") from exc
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    read_key(vct_root)
    try:
        _restrict(path)
    except Exception as exc:  # noqa: BLE001 — PermissionHardeningError and friends
        try:
            path.unlink()
        except OSError:
            pass
        raise LocalModelsKeyError(
            f"the local model server key {path} could not be restricted to your user account "
            f"({exc}); it was removed") from exc
    return path


def install_step(project_root: Path) -> None:
    """install.py step 2 (every install and update): create the key once
    (:func:`ensure_key`) and state its PATH and the published ports' bind host
    in ``<project_root>/infrastructure/.env``
    (:func:`vco_lib.compose_env.write_network_keys`) BEFORE any compose render
    — the update's Ollama-era switch (step 5d) and the data-identity
    ``compose config`` run before step 6 writes the rest, and the key mount
    does not interpolate without it. A key that cannot be created or written
    stops the install (exit 1) with the reason: every client sends the key
    and the server refuses everything without it."""
    try:
        path = ensure_key()
    except LocalModelsKeyError as exc:
        print(f"  ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(f"  Local model server API key: {path} (owner-only)")
    infra = Path(project_root) / "infrastructure"
    if infra.is_dir():
        from vco_lib.compose_env import write_network_keys

        ok, msg = write_network_keys(infra)
        if not ok:
            print(f"  ERROR: could not write infrastructure/.env: {msg}", file=sys.stderr)
            raise SystemExit(1)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """``python -m vco_lib.local_model_server.api_key ensure|path [--json]`` —
    prints the PATH only (never the key)."""
    import argparse
    import json

    parser = argparse.ArgumentParser(description="The local model server's API key file.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (("ensure", "create the key once (kept when present) and print its path"),
                       ("path", "print where the key file is")):
        cmd = sub.add_parser(name, help=text)
        cmd.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        path = ensure_key() if args.command == "ensure" else key_path()
    except LocalModelsKeyError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"ok": True, "path": str(path)}))
    else:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
