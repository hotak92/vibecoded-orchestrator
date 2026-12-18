# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The ONE archive extractor (v0.2.111 PN-3): zip and tar(.gz) into a fresh
staging directory, refusing anything that could land outside it.

Before v0.2.111 VCO unpacked nothing it downloaded in Python (the launcher
shims unpack with OS tools; the tarslip fix 99ebec36 was test-only). The native
local model server runtime (:mod:`vco_lib.local_model_server.native`) is the
first archive VCO extracts itself, and the archive arrives over the network, so
the rules are strict and decided BEFORE anything is written:

* the archive is read and EVERY member checked first; one bad member refuses
  the whole archive and nothing is written (no half-extracted tree to clean);
* refused: an absolute path, a drive letter or UNC prefix, a ``..`` component,
  a backslash or ``:`` in a name (a Windows path or an NTFS stream in
  disguise), a NUL byte, an empty name;
* refused: a device node, a FIFO, or any other special member;
* a tar symlink is kept only when its target is RELATIVE, resolves inside
  the staging dir and does not traverse another symlink member; a tar
  hardlink only when it names an earlier regular-file member; a zip symlink (a Unix ``S_IFLNK`` mode in ``external_attr``) is
  always refused — ``zipfile`` would silently write it as a text file;
* a member whose path runs THROUGH a symlink extracted earlier is refused, so
  a link to an inside directory cannot be used as a stepping stone;
* two members that name ONE path on a case-insensitive file system (Windows,
  default macOS: ``A.dll`` / ``a.dll``, a file ``lib`` beside a directory
  ``LIB/``, a link ``Lib`` beside ``lib/x``, or the same name twice) are
  refused — compared by a portable key (NFC, case-folded) for the member, its
  ancestors and its links, and, for a second archive into the same staging
  dir, against what is already there;
* the total uncompressed size and the member count are capped (an archive
  bomb is refused before a byte is written).

Members are written one by one by this module (no ``extractall``): regular
files get ``0o755`` when the archive marks them executable, else ``0o644`` —
never a setuid/setgid/sticky bit, never group/other write. Raises
:class:`UnsafeArchive` (a refusal) or :class:`OSError`. A refusal of the member
list writes nothing; a failure DURING the writes (I/O, a member longer than the
archive states) can leave files, but only inside the staging dir, which the
caller discards — it never treats a raised extraction as a result.
"""
from __future__ import annotations

import os
import posixpath
import shutil
import stat
import tarfile
import unicodedata
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

__all__ = [
    "DEFAULT_MAX_MEMBERS",
    "DEFAULT_MAX_TOTAL_BYTES",
    "UnsafeArchive",
    "safe_extract",
]

#: Generous ceilings: the largest pinned archive (the Windows ROCm build)
#: holds 56 members and 1.5 GB uncompressed.
DEFAULT_MAX_TOTAL_BYTES = 8 * 1024 ** 3
DEFAULT_MAX_MEMBERS = 10_000

_COPY_CHUNK = 1024 * 1024


class UnsafeArchive(ValueError):
    """The archive holds a member that could escape the staging dir (or is
    not an archive this module extracts). Nothing was written."""


@dataclass(frozen=True)
class _Member:
    name: str          # normalised, relative, "/"-separated
    kind: str          # "dir" | "file" | "symlink" | "hardlink"
    size: int = 0
    executable: bool = False
    link: str = ""     # symlink target (as stored) or hardlink source (normalised)
    ref: object = None  # the ZipInfo / TarInfo


def _normalise(raw: str) -> str:
    """The member's relative ``/`` path, or raise :class:`UnsafeArchive`."""
    if not raw or "\x00" in raw:
        raise UnsafeArchive(f"member name is empty or carries a NUL byte: {raw!r}")
    if "\\" in raw or ":" in raw:
        raise UnsafeArchive(f"member name is a Windows path or stream: {raw!r}")
    if raw.startswith("/"):
        raise UnsafeArchive(f"member name is absolute: {raw!r}")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise UnsafeArchive(f"member name climbs out with '..': {raw!r}")
    if not parts:
        raise UnsafeArchive(f"member name names the staging dir itself: {raw!r}")
    return "/".join(parts)


def _link_target_inside(member: str, target: str) -> bool:
    """Whether a symlink at ``member`` pointing at ``target`` stays inside."""
    if not target or "\x00" in target or "\\" in target or ":" in target:
        return False
    if target.startswith("/"):
        return False
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(member), target))
    return not (joined == ".." or joined.startswith("../") or joined.startswith("/"))


def _link_traversal_hits_symlink(member: str, target: str, links: set[str]) -> bool:
    """Whether any component traversed by a link target is itself a symlink.

    Lexical ``normpath`` is not enough: for ``l -> .`` and ``e -> l/..`` the
    latter normalises to ``.`` but resolves on disk to the staging parent.
    Walk the UNnormalised components and refuse before such a link is written.
    """
    current = posixpath.dirname(member)
    # Only INTERMEDIATE hops are dangerous here. A final hop that is itself a
    # symlink is the normal VERSION/SOVERSION chain and is validated as its own
    # member. Keeping the final '..' out of the walk still catches 'l/..'
    # because 'l' is an intermediate component.
    for part in target.split("/")[:-1]:
        if part in ("", "."):
            continue
        if part == "..":
            current = posixpath.dirname(current)
            continue
        current = posixpath.join(current, part) if current else part
        if _fold(current) in links:
            return True
    return False


# --------------------------------------------------------------------------
# reading the member list (no writes)
# --------------------------------------------------------------------------

def _zip_members(zf: zipfile.ZipFile) -> list[_Member]:
    out: list[_Member] = []
    for info in zf.infolist():
        name = _normalise(info.filename)
        mode = (info.external_attr >> 16) & 0xFFFF
        fmt = stat.S_IFMT(mode)
        if info.is_dir():
            out.append(_Member(name, "dir", ref=info))
            continue
        if fmt == stat.S_IFLNK:
            raise UnsafeArchive(f"zip member is a symlink (refused): {info.filename!r}")
        if fmt not in (0, stat.S_IFREG):
            raise UnsafeArchive(f"zip member is a special file (refused): {info.filename!r}")
        out.append(_Member(name, "file", size=int(info.file_size),
                           executable=bool(mode & 0o111), ref=info))
    return out


def _tar_members(tf: tarfile.TarFile) -> list[_Member]:
    out: list[_Member] = []
    for info in tf.getmembers():
        name = _normalise(info.name)
        if info.isdir():
            out.append(_Member(name, "dir", ref=info))
        elif info.isreg():
            out.append(_Member(name, "file", size=int(info.size),
                               executable=bool(info.mode & 0o111), ref=info))
        elif info.issym():
            if not _link_target_inside(name, info.linkname):
                raise UnsafeArchive(
                    f"tar symlink {info.name!r} -> {info.linkname!r} points outside the staging dir")
            out.append(_Member(name, "symlink", link=info.linkname, ref=info))
        elif info.islnk():
            try:
                source = _normalise(info.linkname)
            except UnsafeArchive as exc:
                raise UnsafeArchive(
                    f"tar hardlink {info.name!r} -> {info.linkname!r} points outside "
                    f"the staging dir ({exc})") from None
            out.append(_Member(name, "hardlink", link=source, ref=info))
        else:
            raise UnsafeArchive(f"tar member is a device, FIFO or other special file: {info.name!r}")
    return out


def _fold(name: str) -> str:
    """The portable identity of a relative ``/`` path: one key for every
    spelling a case-insensitive (and, on macOS, normalisation-insensitive)
    file system treats as the same path."""
    return unicodedata.normalize("NFC", name).casefold()


def _existing_keys(staging: Path) -> dict[str, bool]:
    """``{folded relative path: is a real directory}`` for what is already in
    ``staging`` (a link, even to a directory, is NOT a directory here)."""
    out: dict[str, bool] = {}
    for root, dirs, files in os.walk(staging):
        rel = os.path.relpath(root, staging)
        for name in (*dirs, *files):
            path = os.path.join(root, name)
            key = name if rel == "." else f"{rel.replace(os.sep, '/')}/{name}"
            out[_fold(key)] = os.path.isdir(path) and not os.path.islink(path)
    return out


def _check_set(members: list[_Member], max_total_bytes: int, max_members: int,
               existing: Optional[dict[str, bool]] = None) -> None:
    if len(members) > max_members:
        raise UnsafeArchive(f"archive holds {len(members)} members (limit {max_members})")
    total = sum(m.size for m in members)
    if total > max_total_bytes:
        raise UnsafeArchive(f"archive expands to {total} bytes (limit {max_total_bytes})")
    existing = existing or {}
    regular_before: set[str] = set()
    links: set[str] = set()           # folded keys of symlink members
    all_links = {_fold(m.name) for m in members if m.kind == "symlink"}
    seen: dict[str, bool] = {}        # folded key -> is a directory (explicit or implied)
    for m in members:
        key = _fold(m.name)
        parts = key.split("/")
        for i in range(1, len(parts)):
            ancestor = "/".join(parts[:i])
            # a member whose path runs through a symlink member is refused
            if ancestor in links:
                raise UnsafeArchive(f"member {m.name!r} runs through a symlink member")
            if seen.get(ancestor, True) is False or existing.get(ancestor, True) is False:
                raise UnsafeArchive(f"member {m.name!r} would be written under a file or link of "
                                    "the same name (case-insensitively)")
        is_dir = m.kind == "dir"
        prior, there = seen.get(key), existing.get(key)
        if is_dir:
            if prior is False or there is False:
                raise UnsafeArchive(f"directory member {m.name!r} names the same path as a file or "
                                    "link (case-insensitively)")
        elif prior is not None or there is not None:
            raise UnsafeArchive(f"member {m.name!r} names a path already taken (case-insensitively, "
                                "or the same name twice)")
        for i in range(1, len(parts)):
            seen.setdefault("/".join(parts[:i]), True)
        seen[key] = is_dir
        if m.kind == "hardlink" and m.link not in regular_before:
            raise UnsafeArchive(
                f"tar hardlink {m.name!r} -> {m.link!r} names no earlier regular-file member")
        if m.kind == "symlink":
            if _link_traversal_hits_symlink(m.name, m.link, all_links):
                raise UnsafeArchive(f"tar symlink {m.name!r} target passes through a symlink member")
            links.add(key)
        if m.kind == "file":
            regular_before.add(m.name)


# --------------------------------------------------------------------------
# writing
# --------------------------------------------------------------------------

def _dest(staging: Path, real_staging: str, name: str) -> Path:
    """The destination of ``name``, after checking every existing parent is a
    real directory inside the staging dir (belt and braces over the checks
    made on the member list)."""
    dest = staging.joinpath(*name.split("/"))
    cur = staging
    for part in name.split("/")[:-1]:
        cur = cur / part
        if cur.is_symlink():
            raise UnsafeArchive(f"member {name!r} would be written through a link")
    parent_real = os.path.realpath(dest.parent)
    if not (parent_real == real_staging or parent_real.startswith(real_staging + os.sep)):
        raise UnsafeArchive(f"member {name!r} resolves outside the staging dir")
    if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
        raise UnsafeArchive(f"member {name!r} appears twice in the archive")
    return dest


def _write_stream(src, dest: Path, executable: bool, limit: int) -> None:
    mode = 0o755 if executable else 0o644
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(dest, flags, mode)
    written = 0
    with os.fdopen(fd, "wb") as out:
        while True:
            chunk = src.read(_COPY_CHUNK)
            if not chunk:
                break
            written += len(chunk)
            if written > limit:
                raise UnsafeArchive(f"member {dest.name!r} is larger than the archive states")
            out.write(chunk)
    os.chmod(dest, mode)


def _iter_writes(members: list[_Member]) -> Iterator[_Member]:
    # directories first is not required (parents are created on demand), but
    # hardlinks must follow their source and symlinks come last so no write
    # ever goes through one
    yield from (m for m in members if m.kind in ("dir", "file", "hardlink"))
    yield from (m for m in members if m.kind == "symlink")


def safe_extract(
    archive: Path,
    staging: Path,
    *,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    max_members: int = DEFAULT_MAX_MEMBERS,
    require_empty: bool = True,
) -> list[Path]:
    """Extract ``archive`` (``.zip``, ``.tar``, ``.tar.gz``/``.tgz``) into the
    EMPTY directory ``staging`` and return the paths written.

    ``staging`` must already exist, be a real directory (not a link) and be
    empty. Every member is checked before the first write (module docstring);
    a refusal raises :class:`UnsafeArchive` with nothing written.
    ``require_empty=False`` lets a SECOND archive of the same staging dir land
    beside the first (the CUDA build and its runtime DLLs share one
    directory); a member that would replace an existing path — compared
    case-insensitively, before anything is written — is refused.
    """
    staging = Path(staging)
    if staging.is_symlink() or not staging.is_dir():
        raise UnsafeArchive(f"staging dir {staging} is not a real directory")
    if require_empty and any(staging.iterdir()):
        raise UnsafeArchive(f"staging dir {staging} is not empty")
    real_staging = os.path.realpath(staging)
    existing = None if require_empty else _existing_keys(staging)
    archive = Path(archive)
    name = archive.name.lower()
    written: list[Path] = []
    if name.endswith(".zip"):
        try:
            zf = zipfile.ZipFile(archive)
        except zipfile.BadZipFile as exc:
            raise UnsafeArchive(f"{archive.name} is not a readable zip ({exc})") from None
        with zf:
            members = _zip_members(zf)
            _check_set(members, max_total_bytes, max_members, existing)
            for m in _iter_writes(members):
                dest = _dest(staging, real_staging, m.name)
                if m.kind == "dir":
                    dest.mkdir(parents=True, exist_ok=True)
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(m.ref) as src:  # type: ignore[arg-type]
                    _write_stream(src, dest, m.executable, m.size)
                written.append(dest)
        return written
    if name.endswith((".tar.gz", ".tgz", ".tar")):
        try:
            tf = tarfile.open(archive, "r:*")
        except tarfile.TarError as exc:
            raise UnsafeArchive(f"{archive.name} is not a readable tar ({exc})") from None
        with tf:
            members = _tar_members(tf)
            _check_set(members, max_total_bytes, max_members, existing)
            for m in _iter_writes(members):
                dest = _dest(staging, real_staging, m.name)
                if m.kind == "dir":
                    dest.mkdir(parents=True, exist_ok=True)
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                if m.kind == "file":
                    src: Optional[object] = tf.extractfile(m.ref)  # type: ignore[arg-type]
                    if src is None:
                        raise UnsafeArchive(f"tar member {m.name!r} has no data")
                    with src:  # type: ignore[attr-defined]
                        _write_stream(src, dest, m.executable, m.size)
                elif m.kind == "hardlink":
                    source = staging.joinpath(*m.link.split("/"))
                    if source.is_symlink() or not source.is_file():
                        raise UnsafeArchive(f"tar hardlink {m.name!r} source is not a regular file")
                    shutil.copyfile(source, dest, follow_symlinks=False)
                    os.chmod(dest, stat.S_IMODE(source.stat().st_mode) & 0o755)
                else:  # symlink, target checked to stay inside
                    os.symlink(m.link, dest)
                written.append(dest)
        return written
    raise UnsafeArchive(f"{archive.name}: not a .zip or .tar(.gz) archive")
