# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""A request to THIS machine never goes through a proxy (v0.2.113).

VCO's services are addressed as ``127.0.0.1``. The Windows proxy setting's
usual exception, ``<local>``, covers names without a dot (``localhost``), not
that address, and a ``NO_PROXY=localhost`` does not cover it either: the proxy
was asked for VCO's own services and a healthy one looked dead.

:func:`install` (from ``vco_lib/__init__.py``, on every OS) gives every VCO Python
process the rule, whatever client it uses. "This machine" is
:func:`vco_lib.service_probe_http.is_loopback_host`, the one home of that rule.

* urllib, requests, httpx read the environment AND, on Windows and macOS, the
  system setting. Their own decision is wrapped: "loopback" is added to what
  goes direct, every other host is decided as before. Nothing is imported for
  it; a client imported later is wrapped when it loads.
* gRPC and child processes (curl, node) read only the environment, so where a
  proxy variable is in force the loopback names are ADDED to ``NO_PROXY``.
  aiohttp reads no proxy unless told to (VCO never does). The weaviate client
  is httpx plus gRPC.

**Never set** ``NO_PROXY`` **when no proxy variable is in force.** Any ``*_PROXY``
variable makes urllib and requests ignore the Windows registry altogether, so
downloads, updates and licence checks would stop using the company's proxy.

The shell side: ``curl --noproxy``, and in PowerShell a web session with an
empty ``WebProxy`` (works in 5.1 too, which has no ``-NoProxy``). Rust:
``vct_launcher_core::services::loopback_http``.
"""
from __future__ import annotations

import os
import sys
from typing import Any, Callable, MutableMapping, Optional

__all__ = ["LOOPBACK_NAMES", "add_loopback_to_no_proxy", "install"]

#: What is added to ``NO_PROXY`` (it knows no portable spelling for 127.0.0.0/8).
LOOPBACK_NAMES = ("localhost", "127.0.0.1", "::1")

_MARK = "_vco_loopback_direct"


def add_loopback_to_no_proxy(environ: MutableMapping[str, str]) -> bool:
    """Add the loopback names to ``no_proxy`` / ``NO_PROXY`` when *environ* has
    a proxy variable in force. The user's entries stay, in their order. Both
    spellings are written: clients prefer the lower-case one, and gRPC reads
    only that. Returns whether anything changed."""
    in_force = any(value and name.lower().endswith("_proxy") and name.lower() != "no_proxy"
                   for name, value in environ.items())
    if not in_force:
        return False
    changed = False
    lower, upper = environ.get("no_proxy"), environ.get("NO_PROXY")
    for name, value in (("no_proxy", lower if lower is not None else upper),
                        ("NO_PROXY", upper if upper is not None else lower)):
        entries = [e.strip() for e in (value or "").split(",") if e.strip()]
        if "*" not in entries:
            have = {e.lower() for e in entries}
            entries += [n for n in LOOPBACK_NAMES if n not in have]
        wanted = ",".join(entries)
        if set(entries) != {e.strip() for e in (environ.get(name) or "").split(",") if e.strip()}:
            environ[name] = wanted
            changed = True
    return changed


def _is_loopback(host: object) -> bool:
    """*host* as a client gives it: a name or address, maybe with a port."""
    from urllib.parse import urlsplit  # noqa: PLC0415 - only when a request is made

    from vco_lib.service_probe_http import is_loopback_host  # noqa: PLC0415

    try:
        name = urlsplit(f"//{host}").hostname
    except ValueError:
        return False
    return bool(name) and is_loopback_host(name or "")


def _wrap(module: Any, name: str, make: Callable[[Any], Any]) -> None:
    original = getattr(module, name, None)
    if original is None or getattr(original, _MARK, False):
        return
    wrapped = make(original)
    setattr(wrapped, _MARK, True)
    setattr(module, name, wrapped)


def _patch_urllib(module: Any) -> None:
    def make(original: Any) -> Any:
        def proxy_bypass(host: Any, *args: Any, **kwargs: Any) -> Any:
            return True if _is_loopback(host) else original(host, *args, **kwargs)
        return proxy_bypass
    _wrap(module, "proxy_bypass", make)


def _patch_requests(module: Any) -> None:
    # requests has its own registry reader on Windows, so its own decision is
    # wrapped, not urllib's.
    def make(original: Any) -> Any:
        def should_bypass_proxies(url: Any, *args: Any, **kwargs: Any) -> Any:
            from urllib.parse import urlsplit  # noqa: PLC0415

            try:
                host = urlsplit(url).netloc.rpartition("@")[2]
            except (TypeError, ValueError, AttributeError):
                host = ""
            if host and _is_loopback(host):
                return True
            return original(url, *args, **kwargs)
        return should_bypass_proxies
    _wrap(module, "should_bypass_proxies", make)


def _patch_httpx(module: Any) -> None:
    # httpx asks once per client for a map "URL pattern -> proxy"; ``None`` is
    # "direct". It has no pattern for 127.0.0.0/8.
    def make(original: Any) -> Any:
        def get_environment_proxies(*args: Any, **kwargs: Any) -> Any:
            found = original(*args, **kwargs)
            if found:
                found = {**found, "all://localhost": None, "all://127.0.0.1": None,
                         "all://[::1]": None}
            return found
        return get_environment_proxies
    _wrap(module, "get_environment_proxies", make)
    client = sys.modules.get("httpx._client")
    if client is not None and hasattr(client, "get_environment_proxies"):
        setattr(client, "get_environment_proxies", module.get_environment_proxies)


_PATCHES: "dict[str, Callable[[Any], None]]" = {
    "urllib.request": _patch_urllib,
    "requests.utils": _patch_requests,
    "httpx._utils": _patch_httpx,
}


class _PatchOnImport:
    """Wraps a client's decision when the client is first imported."""

    @staticmethod
    def find_spec(name: str, path: Any = None, target: Any = None) -> Optional[Any]:
        patch = _PATCHES.get(name)
        if patch is None:
            return None
        for finder in sys.meta_path:
            find = getattr(finder, "find_spec", None)
            if finder is _PatchOnImport or find is None:
                continue
            spec = find(name, path, target)
            if spec is not None:
                break
        else:
            return None
        loader = spec.loader
        run = getattr(loader, "exec_module", None)
        if run is None:
            return spec

        def exec_module(module: Any) -> None:
            run(module)
            if module.__name__ == name:
                patch(module)

        try:
            setattr(loader, "exec_module", exec_module)
        except AttributeError:
            return spec  # a loader without attributes: not one Python ships
        return spec


def install() -> None:
    """Give this process the rule. Safe to call twice."""
    add_loopback_to_no_proxy(os.environ)
    for name, patch in _PATCHES.items():
        module = sys.modules.get(name)
        if module is not None:
            patch(module)
    if _PatchOnImport not in sys.meta_path:
        sys.meta_path.insert(0, _PatchOnImport)  # type: ignore[arg-type]
