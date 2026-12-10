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
exists AND carries the shape VCO's retired script wrote, with the exact
command that removes it, for the user to run once they no longer want it.

``DocumentChunks`` is a generic class name: VCO adopts foreign Weaviates,
which may host another application's class of that name (VCO's own marker
detector, :func:`vco_lib.service_detection.weaviate_vco_markers`, does not
count it as VCO evidence either). A destructive command is printed only for
a condition positively confirmed, so the probe reads the class's schema
(``GET /v1/schema/DocumentChunks``, :func:`vco_lib.weaviate_helpers.fetch_schema`)
and names the class only when it holds EVERY property the retired script
created (:data:`VCO_SHAPE_PROPERTIES`, :func:`is_vco_shape`). A class of
that name with another shape is reported OK and never named for deletion;
an unreadable schema is ``unknown``, again without a command.

The command is spelled for the shell the user has: ``curl.exe`` on Windows
(in Windows PowerShell 5.1 ``curl`` is an alias of ``Invoke-WebRequest``,
which rejects ``-X``), ``curl`` elsewhere.

No registered deferral condition: nothing VCO runs can clear the finding
(only the user's choice can), so — like the other full-only probes without
a condition — the launcher's boot counter never points at it. The finding
disappears by itself once the class is gone.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Optional

#: The retired class name (exact; the old script hard-coded it).
LEGACY_CLASS = "DocumentChunks"
PROBE_NAME = "legacy_document_chunks"

#: The properties the retired ``process_documents.py`` created on the class
#: (``git show e50237ee:templates/scripts/process_documents.py``, the
#: ``collections.create`` call) beside ``content``. Together they are the
#: class's fingerprint; a foreign ``DocumentChunks`` lacks at least one.
VCO_SHAPE_PROPERTIES: "frozenset[str]" = frozenset({
    "content", "source_id", "source_title", "source_path", "document_type",
    "chunk_number", "token_count",
})


def is_vco_shape(schema: Any) -> bool:
    """True when ``schema`` (``GET /v1/schema/<class>``) carries every
    property of :data:`VCO_SHAPE_PROPERTIES` — the retired script's class.
    Anything else (no schema, no property list, a missing property) is
    ``False``: not positively VCO's."""
    if not isinstance(schema, dict):
        return False
    props = schema.get("properties")
    if not isinstance(props, list):
        return False
    names = {str(p.get("name") or "") for p in props if isinstance(p, dict)}
    return VCO_SHAPE_PROPERTIES <= names


def drop_command(weaviate_url: str, *, windows: Optional[bool] = None) -> str:
    """The exact command that deletes the retired class (and its objects),
    spelled for this OS's shell (``windows`` is a test seam)."""
    on_windows = (os.name == "nt") if windows is None else windows
    curl = "curl.exe" if on_windows else "curl"
    return f"{curl} -X DELETE {weaviate_url.rstrip('/')}/v1/schema/{LEGACY_CLASS}"


def probe(folder: Path, res: Any, ctx: dict, *,
          listing: Optional[Callable[[], Any]] = None,
          schema: Optional[Callable[[], Any]] = None,
          weaviate_url: Optional[str] = None) -> list:
    """The ``legacy_document_chunks`` doctor probe. ``listing`` /
    ``schema`` / ``weaviate_url`` are test seams (default: the machine's
    Weaviate; ``schema`` returns the class schema dict, ``None`` for 404,
    and raises when it cannot be read)."""
    from vco_lib.doctor import STATUS_OK, STATUS_PROBLEM, STATUS_UNKNOWN, Finding
    from vco_lib.weaviate_helpers import (
        fetch_schema,
        probe_class_listing,
        weaviate_url_default,
    )

    url = weaviate_url or weaviate_url_default()
    result = (listing or (lambda: probe_class_listing(url)))()
    if result.is_unknown():
        return [Finding(probe=PROBE_NAME, status=STATUS_UNKNOWN,
                        summary=f"Weaviate class listing unavailable: {result.reason}")]
    names = result.require() or []
    if LEGACY_CLASS not in names:
        return [Finding(probe=PROBE_NAME, status=STATUS_OK,
                        summary=f"no retired `{LEGACY_CLASS}` class on this Weaviate")]
    try:
        class_schema = (schema or (lambda: fetch_schema(LEGACY_CLASS, url)))()
    except Exception as exc:  # noqa: BLE001 - unreadable: unconfirmed, no command
        return [Finding(probe=PROBE_NAME, status=STATUS_UNKNOWN,
                        summary=(f"a `{LEGACY_CLASS}` class exists but its schema "
                                 f"could not be read ({exc}), so whether it is "
                                 f"VCO's retired class is unknown"))]
    if not is_vco_shape(class_schema):
        return [Finding(
            probe=PROBE_NAME, status=STATUS_OK,
            summary=(f"a `{LEGACY_CLASS}` class exists but does not have the "
                     f"shape VCO's retired document pipeline wrote - it belongs "
                     f"to something else and VCO leaves it alone"),
            detail={"class": LEGACY_CLASS, "vco_shape": False})]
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


__all__ = ["LEGACY_CLASS", "PROBE_NAME", "VCO_SHAPE_PROPERTIES", "drop_command",
           "is_vco_shape", "probe"]
