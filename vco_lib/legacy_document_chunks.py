# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The retired ``DocumentChunks`` class: named once, never dropped (v0.2.111).

``templates/scripts/process_documents.py`` used to write ``documents/`` into
its own Weaviate class, ``DocumentChunks``, which no search ever read.
v0.2.111 indexes ``documents/`` through the Development collection
(:mod:`vco_lib.dev_doc_index`), so nothing writes or reads that class any
more. An install that ran the old script still HAS it, and its objects are
the user's data: VCO never drops it on its own (the "don't auto-destroy user
data" rule). This ``vco doctor`` probe (``full`` scope, read-only: one
``GET /v1/schema``) names it when — and only when — the class positively
exists, with the exact command that removes it, for the user to run once
they no longer want it.

No registered deferral condition: nothing VCO runs can clear the finding
(only the user's choice can), so — like the other full-only probes without
a condition — the launcher's boot counter never points at it. The finding
disappears by itself once the class is gone.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

#: The retired class name (exact; the old script hard-coded it).
LEGACY_CLASS = "DocumentChunks"
PROBE_NAME = "legacy_document_chunks"


def drop_command(weaviate_url: str) -> str:
    """The exact command that deletes the retired class (and its objects)."""
    return f"curl -X DELETE {weaviate_url.rstrip('/')}/v1/schema/{LEGACY_CLASS}"


def probe(folder: Path, res: Any, ctx: dict, *,
          listing: Optional[Callable[[], Any]] = None,
          weaviate_url: Optional[str] = None) -> list:
    """The ``legacy_document_chunks`` doctor probe. ``listing`` /
    ``weaviate_url`` are test seams (default: the machine's Weaviate)."""
    from vco_lib.doctor import STATUS_OK, STATUS_PROBLEM, STATUS_UNKNOWN, Finding
    from vco_lib.weaviate_helpers import probe_class_listing, weaviate_url_default

    url = weaviate_url or weaviate_url_default()
    result = (listing or (lambda: probe_class_listing(url)))()
    if result.is_unknown():
        return [Finding(probe=PROBE_NAME, status=STATUS_UNKNOWN,
                        summary=f"Weaviate class listing unavailable: {result.reason}")]
    names = result.require() or []
    if LEGACY_CLASS not in names:
        return [Finding(probe=PROBE_NAME, status=STATUS_OK,
                        summary=f"no retired `{LEGACY_CLASS}` class on this Weaviate")]
    return [Finding(
        probe=PROBE_NAME, status=STATUS_PROBLEM,
        summary=(f"the retired `{LEGACY_CLASS}` class is still on Weaviate: "
                 f"nothing reads or writes it since v0.2.111 (documents/ is now "
                 f"indexed in each project's Development collection). It holds "
                 f"your old document chunks, so VCO leaves it; delete it when you "
                 f"no longer need them"),
        command=drop_command(url),
        detail={"class": LEGACY_CLASS, "weaviate_url": url},
    )]


__all__ = ["LEGACY_CLASS", "PROBE_NAME", "drop_command", "probe"]
