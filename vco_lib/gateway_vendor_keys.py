# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Which key NAMES the model gateway uses per vendor — the ONE home (v0.2.111).

A vendor of the gateway declares the secret NAMES its key may live under
(``model_router.vendors.Vendor.secret_keys``, tried in order). A user with a
second subscription of the same provider stores a second key under a second
name; this module records, per vendor, the ORDERED list of names the gateway
uses and whether the names after the first may serve as fallbacks. It stores
NAMES ONLY: no value, no prefix of one, ever enters the launcher DB, the
exported file, a log or a project tree.

Two stores, one writer each (the :mod:`vco_lib.gateway_accounts` pattern):

* **Truth** — the launcher DB, ``app_state`` key :data:`APP_STATE_KEY`: one
  JSON document ``{"schema", "vendors": {<vendor_id>: {"keys": [<name>, ...],
  "fallback": bool}}}``. Read and written ONLY here (Rust and the GUI call
  ``python -m vco_lib.gateway_vendor_keys``, rung A of the cross-language
  ladder). ``app_state`` is a plain key/value table: no migration.
* **Gateway contract** — ``<vct_root>/model-gateway/vendor-keys.json``
  (:func:`vendor_keys_path`), the same document. Written by :func:`export`
  after every change; parsed by the gateway through :func:`parse_document`
  (this module), so writer and reader share one parser.

A vendor with NO entry behaves exactly as before: the gateway tries
``vendor.secret_keys`` in order, and nothing else.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

#: Where the truth lives in the launcher DB.
APP_STATE_KEY = "model_gateway.vendor_keys"
SCHEMA_VERSION = 1
_STATE_SUBDIR = "model-gateway"
_EXPORT_BASENAME = "vendor-keys.json"
VENDOR_KEYS_PATH_ENV = "VCT_MODEL_GATEWAY_VENDOR_KEYS"
#: A secret NAME as this module accepts it. ``agent_secrets.get`` itself only
#: refuses a blank name, but the file store makes the name a FILE NAME
#: (``~/.vct-secrets/shared/<name>``), so a separator, whitespace or a dot
#: name is refused here rather than handed to a store that would misread it.
NAME_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")
#: Discovery: ``<declared name>_<n>`` for these ``n`` (a second subscription
#: is stored as ``glm_api_key_2``; ``_1`` is the declared name itself).
DISCOVER_SUFFIXES = tuple(range(2, 10))
#: The vendor-id grammar of ``model_router.vendors`` (lower-case ids).
_VENDOR_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


class VendorKeysError(ValueError):
    """A request this module refuses, with a message a user can act on."""


@dataclass(frozen=True)
class VendorEntry:
    """One vendor's choice: the names in order, and whether the names after
    the first may serve when the first is refused."""

    keys: tuple[str, ...]
    fallback: bool = False

    @property
    def primary(self) -> str:
        return self.keys[0]

    def to_json(self) -> dict:
        return {"keys": list(self.keys), "fallback": self.fallback}


@dataclass(frozen=True)
class Document:
    vendors: Mapping[str, VendorEntry] = field(default_factory=dict)

    def entry(self, vendor_id: str) -> Optional[VendorEntry]:
        return self.vendors.get(vendor_id)


# ── the contract: one parser, one renderer ───────────────────────────────


def valid_name(value: object) -> bool:
    """A usable secret NAME: the file-store-safe grammar, and not shaped like
    a credential (a value pasted into a name field must never be stored)."""
    if not isinstance(value, str) or not NAME_PATTERN.match(value):
        return False
    from vco_lib.credential_shapes import is_credential_shaped_name

    return not is_credential_shaped_name(value)


def valid_vendor_id(value: object) -> bool:
    return isinstance(value, str) and bool(_VENDOR_ID.match(value))


def parse_document(doc: object) -> Document:
    """Parse the DB document or the exported file.

    Raises :class:`VendorKeysError` for a document that is not an object or
    carries an unknown schema. An INDIVIDUAL bad entry (unknown vendor-id
    shape, no valid name) is skipped rather than poisoning the rest — a
    skipped vendor behaves as if it had no entry, which is today's behaviour.
    An invalid NAME inside an otherwise good entry is dropped, duplicates
    keep their first position.
    """
    if not isinstance(doc, dict):
        raise VendorKeysError("the vendor-keys document is not a JSON object")
    schema = doc.get("schema", SCHEMA_VERSION)
    if schema != SCHEMA_VERSION:
        raise VendorKeysError(f"unknown vendor-keys schema {schema!r}")
    raw_vendors = doc.get("vendors") or {}
    if not isinstance(raw_vendors, dict):
        raise VendorKeysError("the vendor-keys document's 'vendors' is not an object")
    vendors: dict[str, VendorEntry] = {}
    for vendor_id, raw in raw_vendors.items():
        if not valid_vendor_id(vendor_id) or not isinstance(raw, dict):
            continue
        keys: list[str] = []
        for name in raw.get("keys") or []:
            if valid_name(name) and name not in keys:
                keys.append(name)
        if not keys:
            continue
        vendors[vendor_id] = VendorEntry(
            keys=tuple(keys), fallback=raw.get("fallback") is True,
        )
    return Document(vendors=vendors)


def render_document(doc: Document) -> dict:
    return {
        "schema": SCHEMA_VERSION,
        "vendors": {vid: doc.vendors[vid].to_json() for vid in sorted(doc.vendors)},
    }


# ── paths ────────────────────────────────────────────────────────────────


def vendor_keys_path() -> Path:
    custom = (os.environ.get(VENDOR_KEYS_PATH_ENV) or "").strip()
    if custom:
        return Path(custom)
    from vco_lib.paths import vct_root_dir

    return vct_root_dir() / _STATE_SUBDIR / _EXPORT_BASENAME


def _db_path(db_path: Optional[Path]) -> Path:
    if db_path is not None:
        return db_path
    from vco_lib.paths import launcher_db_path

    return launcher_db_path()


# ── the launcher DB (truth) ──────────────────────────────────────────────


def load(db_path: Optional[Path] = None) -> Document:
    """The document from the launcher DB; the empty document when absent or
    unreadable (which is "every vendor as before")."""
    path = _db_path(db_path)
    if not path.is_file():
        return Document()
    from vco_lib.launcher_db_reader import sqlite_ro_uri

    conn = sqlite3.connect(sqlite_ro_uri(path), uri=True, timeout=5.0)
    try:
        row = conn.execute(
            "SELECT value FROM app_state WHERE key = ?", (APP_STATE_KEY,),
        ).fetchone()
    except sqlite3.Error:
        return Document()
    finally:
        conn.close()
    if row is None or not isinstance(row[0], str) or not row[0].strip():
        return Document()
    try:
        return parse_document(json.loads(row[0]))
    except (ValueError, VendorKeysError):
        return Document()


def save(doc: Document, db_path: Optional[Path] = None) -> None:
    """Write the document to the launcher DB. Raises on failure — a user's
    change that did not land must not be reported as done."""
    path = _db_path(db_path)
    if not path.is_file():
        raise VendorKeysError(
            f"the launcher database {path} does not exist; start the launcher once first"
        )
    value = json.dumps(render_document(doc), separators=(",", ":"))
    try:
        conn = sqlite3.connect(str(path), timeout=10.0)
        try:
            with conn:
                conn.execute(
                    "INSERT INTO app_state (key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                    "updated_at = excluded.updated_at",
                    (APP_STATE_KEY, value, int(time.time() * 1000)),
                )
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise VendorKeysError(f"could not write the launcher database {path}: {exc}") from exc


def export(doc: Document, path: Optional[Path] = None) -> Path:
    """Write the gateway contract file atomically, owner-only. The running
    gateway sees the new stat stamp on its next request for the vendor."""
    target = path or vendor_keys_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(render_document(doc), indent=2) + "\n"
    from vco_lib.atomic import atomic_write_text

    atomic_write_text(target, payload, mode=0o600)
    return target


# ── mutations ────────────────────────────────────────────────────────────


def set_vendor(doc: Document, vendor_id: str, keys: Sequence[str], *,
               fallback: bool, known_vendors: Optional[Sequence[str]] = None) -> Document:
    """``doc`` with ``vendor_id``'s entry replaced. Refuses an unknown vendor
    (when the vendor list is known), an empty list, an invalid or duplicate
    name — a typo must not silently become a setting nothing reads."""
    vendor_id = (vendor_id or "").strip()
    if not valid_vendor_id(vendor_id):
        raise VendorKeysError(f"vendor id {vendor_id!r} is not valid")
    if known_vendors is not None and vendor_id not in known_vendors:
        raise VendorKeysError(
            f"unknown vendor {vendor_id!r}; the gateway knows {', '.join(sorted(known_vendors))}"
        )
    names = [n.strip() for n in keys if n and n.strip()]
    if not names:
        raise VendorKeysError("name at least one key")
    for name in names:
        if not valid_name(name):
            # The rejected text is NOT echoed: it may be a value pasted into
            # the wrong field.
            raise VendorKeysError(
                "a key name is not valid: use 1-64 letters, digits, '_', '.' or "
                "'-' (no spaces), and a NAME, never the key itself"
            )
    if len(set(names)) != len(names):
        raise VendorKeysError("a key name is listed twice")
    vendors = dict(doc.vendors)
    vendors[vendor_id] = VendorEntry(keys=tuple(names), fallback=bool(fallback))
    return Document(vendors=vendors)


def clear_vendor(doc: Document, vendor_id: str) -> Document:
    vendors = dict(doc.vendors)
    vendors.pop(vendor_id, None)
    return Document(vendors=vendors)


# ── the gateway's view of the rule ───────────────────────────────────────


def candidate_names(declared: Sequence[str], entry: Optional[VendorEntry]) -> tuple[str, ...]:
    """The names the gateway tries for a vendor, in order: the entry's list
    when it allows fallback, its PRIMARY only when it does not, and the
    vendor's declared ``secret_keys`` when there is no entry (today's
    behaviour, unchanged). ``VendorKeyResolver._names_for`` applies the same
    rule to the plan it is handed (it may not import this module at load)."""
    if entry is None:
        return tuple(declared)
    return tuple(entry.keys) if entry.fallback else tuple(entry.keys[:1])


def discover_candidates(declared: Sequence[str],
                        chosen: Sequence[str] = ()) -> tuple[str, ...]:
    """Every NAME a vendor's key may be stored under: its declared names, the
    names its entry already lists (a user may have picked any name), then
    each declared name followed by ``_<n>`` (n = 2..9), the base taken as
    declared and in lower and upper case. Order is stable; no duplicates."""
    out: list[str] = []

    def add(name: str) -> None:
        if name not in out:
            out.append(name)

    for name in (*declared, *chosen):
        add(name)
    for n in DISCOVER_SUFFIXES:
        for base in declared:
            for spelling in (base, base.lower(), base.upper()):
                add(f"{spelling}_{n}")
    return tuple(out)


#: ``name -> "present" | "absent" | "unavailable"``. Name-level: the value a
#: probe may read in-process is never returned, printed or stored.
NameProbe = Callable[[str], str]


def _default_probe() -> NameProbe:
    """Probe a NAME through the gateway's own chain (``agent_secrets.get`` in
    the gateway's secret scope). The value stays inside this function: only
    the presence word leaves it. A store that could not be asked is
    ``unavailable`` — a miss is a miss, never a guess."""
    from vco_lib.agent_secrets import get as _get
    from vco_lib.gateway_package import ensure_importable

    ensure_importable()
    from model_router.secrets import (  # pyright: ignore[reportMissingImports]
        SCOPE_ENV,
        VendorKeyResolver,
        _is_store_unavailable,
    )

    pin = (os.environ.get(SCOPE_ENV) or "").strip() or None
    scope = VendorKeyResolver(project=pin, miss_log_level=logging.DEBUG).effective_project

    def probe(name: str) -> str:
        try:
            present = bool((_get(name, project=scope) or "").strip())
        except Exception as exc:  # noqa: BLE001 — every resolver error is an answer
            return "unavailable" if _is_store_unavailable(exc) else "absent"
        return "present" if present else "absent"

    return probe


def discover(declared: Sequence[str], probe: NameProbe,
             chosen: Sequence[str] = ()) -> list[dict]:
    """``[{"name", "state", "declared"}]`` for every candidate that is
    present or could not be checked, plus every declared or chosen name
    whatever its state; other absent names are left out (a miss is a miss)."""
    rows = []
    declared_set = set(declared)
    listed = declared_set | set(chosen)
    for name in discover_candidates(declared, chosen):
        state = probe(name)
        if state == "absent" and name not in listed:
            continue
        rows.append({"name": name, "state": state, "declared": name in declared_set})
    return rows


def next_free_name(declared: Sequence[str], taken: Sequence[str]) -> Optional[str]:
    """The name "Add another key" pre-fills: the first declared name followed
    by the lowest free ``_<n>``."""
    if not declared:
        return None
    base = declared[0]
    lowered = {t.lower() for t in taken}
    for n in DISCOVER_SUFFIXES:
        name = f"{base}_{n}"
        if name.lower() not in lowered:
            return name
    return None


# ── CLI (the Rust/GUI entry point) ───────────────────────────────────────


def _vendor_registry() -> "tuple[dict, dict]":
    """``(vendor_id -> declared secret_keys, vendor_id -> display name)``
    from the gateway registry."""
    from vco_lib.gateway_package import ensure_importable

    ensure_importable()
    from model_router.vendors import VENDORS  # pyright: ignore[reportMissingImports]

    table = {vid: tuple(v.secret_keys) for vid, v in VENDORS.items()}
    names = {vid: (getattr(v, "display_name", "") or vid) for vid, v in VENDORS.items()}
    return table, names


def _gateway_view() -> dict:
    """The running gateway's ``/health`` ``vendor_key_choice`` block — which
    key NAME serves each vendor with an entry and which are cooling — or a
    reason it is not available. Names and times only; never raises."""
    try:
        from vco_lib.gateway_client import get_json
    except ImportError:  # pragma: no cover — shipped module
        return {"ok": False, "reason": "broken_install"}
    answer = get_json("/health", timeout_s=2.0)
    if not answer.get("ok"):
        return {"ok": False, "reason": answer.get("reason"), "message": answer.get("message")}
    block = (answer.get("payload") or {}).get("vendor_key_choice")
    if not isinstance(block, dict):
        return {"ok": False, "reason": "outdated_gateway",
                "message": "the running gateway predates the key choice; restart it after the update"}
    vendors = block.get("vendors")
    return {"ok": True, "vendors": vendors if isinstance(vendors, dict) else {},
            "file": block.get("file")}


def describe(doc: Document, table: Mapping[str, Sequence[str]],
             display: Optional[Mapping[str, str]] = None) -> dict:
    rows = []
    for vid in sorted(table):
        entry = doc.entry(vid)
        rows.append({
            "vendor": vid,
            "display": (display or {}).get(vid) or vid,
            "declared": list(table[vid]),
            "entry": entry.to_json() if entry is not None else None,
            "candidates": list(candidate_names(table[vid], entry)),
            "fallback": bool(entry and entry.fallback),
        })
    unknown = sorted(v for v in doc.vendors if v not in table)
    return {"ok": True, "vendors": rows, "unknown_entries": unknown,
            "path": str(vendor_keys_path())}


def _discover_row(doc: Document, vendor_id: str, declared: Sequence[str],
                  probe: NameProbe) -> dict:
    entry = doc.entry(vendor_id)
    rows = discover(declared, probe, entry.keys if entry is not None else ())
    return {
        "keys": rows,
        "present": [r["name"] for r in rows if r["state"] == "present"],
        "next_free_name": next_free_name(declared, [r["name"] for r in rows]),
    }


def _emit(obj: Mapping[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, indent=2) + "\n")


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m vco_lib.gateway_vendor_keys",
                                description="Which key names the model gateway uses per vendor")
    p.add_argument("--db", type=Path, default=None, help="launcher DB (tests)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sh = sub.add_parser("show", help="every vendor, its declared names and its entry (JSON)")
    sh.add_argument("--discover", action="store_true",
                    help="also list, per vendor, the key NAMES that resolve (name-level probes)")
    st = sub.add_parser("set", help="choose the ordered key names of one vendor")
    st.add_argument("--vendor", required=True)
    st.add_argument("--keys", required=True, help="comma-separated NAMES, primary first")
    grp = st.add_mutually_exclusive_group()
    grp.add_argument("--fallback", dest="fallback", action="store_true", default=False)
    grp.add_argument("--no-fallback", dest="fallback", action="store_false")
    cl = sub.add_parser("clear", help="drop a vendor's entry (back to its declared names)")
    cl.add_argument("--vendor", required=True)
    dc = sub.add_parser("discover", help="the key NAMES that resolve for a vendor")
    dc.add_argument("--vendor", required=True)
    sub.add_parser("export", help="(re)write the gateway contract file")
    return p


def main(argv: Optional[Sequence[str]] = None, *, probe: Optional[NameProbe] = None,
         table: Optional[Mapping[str, Sequence[str]]] = None,
         gateway: Optional[Callable[[], dict]] = None) -> int:
    """``table`` / ``probe`` / ``gateway`` are test seams: the vendor
    registry, the name-level probe and the running gateway's view."""
    args = _build_parser().parse_args(argv)
    try:
        doc = load(args.db)
        if args.cmd == "export":
            _emit({"ok": True, "path": str(export(doc))})
            return 0
        if table is not None:
            vendors, display = table, {}
        else:
            vendors, display = _vendor_registry()
        if args.cmd == "show":
            out = describe(doc, vendors, display)
            out["gateway"] = (gateway or _gateway_view)()
            if args.discover:
                asked = probe or _default_probe()
                for row in out["vendors"]:
                    row.update(_discover_row(doc, row["vendor"], vendors[row["vendor"]], asked))
            _emit(out)
            return 0
        if args.cmd == "discover":
            if args.vendor not in vendors:
                raise VendorKeysError(f"unknown vendor {args.vendor!r}")
            declared = tuple(vendors[args.vendor])
            found = _discover_row(doc, args.vendor, declared, probe or _default_probe())
            _emit({"ok": True, "vendor": args.vendor, "declared": list(declared), **found})
            # Exit 0 when at least one name resolves, 1 when none does: a
            # script can branch on it; the JSON says which names were asked.
            return 0 if found["present"] else 1
        if args.cmd == "set":
            new = set_vendor(doc, args.vendor, args.keys.split(","),
                             fallback=args.fallback, known_vendors=list(vendors))
        elif args.cmd == "clear":
            if args.vendor not in vendors and args.vendor not in doc.vendors:
                raise VendorKeysError(f"unknown vendor {args.vendor!r}")
            new = clear_vendor(doc, args.vendor)
        else:  # pragma: no cover — argparse enforces the choices
            raise VendorKeysError(f"unknown command {args.cmd}")
        save(new, args.db)
        exported = export(new)
        entry = new.entry(args.vendor)
        _emit({"ok": True, "exported": str(exported), "vendor": args.vendor,
               "entry": entry.to_json() if entry is not None else None})
        return 0
    except VendorKeysError as exc:
        _emit({"ok": False, "error": str(exc)})
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
