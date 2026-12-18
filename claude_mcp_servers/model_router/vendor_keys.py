# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Which key NAMES serve each vendor — the gateway's reader (v0.2.111).

The choice (per vendor, an ordered list of secret NAMES and whether the names
after the first may serve as fallbacks — never a value) is owned by
:mod:`vco_lib.gateway_vendor_keys`; the launcher exports it to
``<vct_root>/model-gateway/vendor-keys.json`` and this module reads that file,
stat-cached, through the SAME parser (the :mod:`model_router.accounts`
pattern).

Cost on the request path: ONE ``os.stat`` of the contract file per vendor
key lookup (:meth:`VendorKeysLoader.plan`), exactly what
:class:`model_router.accounts.RegistryLoader` costs a first-party request.
The file is re-parsed only when its ``(mtime_ns, size, inode)`` stamp changes.

A missing file means "no entries" — every vendor uses its declared
``secret_keys`` exactly as before. A malformed file is logged once per stamp
and ALSO means "no entries": a hand-edited file that does not parse must not
pin the gateway to a choice the user can no longer see.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Optional

from vco_lib.gateway_vendor_keys import (
    Document,
    VendorKeysError,
    parse_document,
)

logger = logging.getLogger(__name__)

#: What the resolver is handed per vendor: ``(names in order, fallback)``,
#: or ``None`` for "no entry".
Plan = Optional[tuple[tuple[str, ...], bool]]


class VendorKeysLoader:
    """``vendor-keys.json``, re-parsed only when its stat stamp changes."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._stamp: Optional[tuple[int, int, int]] = None
        self._doc = Document()
        self.error: Optional[str] = None
        self.source = "absent"
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    def current(self) -> Document:
        with self._lock:
            try:
                st = os.stat(self._path)
            except FileNotFoundError:
                self._stamp = None
                self._doc = Document()
                self.source = "absent"
                self.error = None
                return self._doc
            except OSError as exc:
                self.error = f"cannot stat {self._path}: {exc.strerror or exc}"
                return self._doc
            # The inode too: the launcher writes the file by atomic rename,
            # so a swap of two names (same size) within one coarse mtime tick
            # is still a new stamp.
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            if stamp == self._stamp:
                return self._doc
            self._stamp = stamp
            try:
                with open(self._path, encoding="utf-8") as fh:
                    doc = parse_document(json.load(fh))
            except (OSError, ValueError, VendorKeysError) as exc:
                self.error = f"{self._path} could not be read: {exc}"
                self.source = "unreadable"
                self._doc = Document()
                logger.warning(
                    "model-gateway: vendor-keys file %s is unreadable (%s); every "
                    "vendor uses its declared key names until it is rewritten",
                    self._path, exc,
                )
                return self._doc
            self._doc = doc
            self.source = "file"
            self.error = None
            return doc

    def plan(self, vendor_id: str) -> Plan:
        """The resolver's view of one vendor. One stat, no parse unless the
        file changed."""
        entry = self.current().entry(vendor_id)
        if entry is None:
            return None
        return tuple(entry.keys), entry.fallback

    def health(self) -> dict:
        return {"path": str(self._path), "source": self.source, "error": self.error}


__all__ = ["Plan", "VendorKeysLoader"]
