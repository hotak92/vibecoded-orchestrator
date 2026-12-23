# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Atomic file writes with crash-safety (vco_lib.atomic — v0.2.53).

Centralises the ``<x>.tmp + os.replace`` pattern used 8+ times in
install.py and matches the existing
``vco_lib.env_template._atomic_write_text`` (which v0.2.53 DEDUP-5
migrated install.py's ``.claude.json`` write site onto).

Per docs/INSTALL_ARCHITECTURE_v2.md §7.1.

Design constraints:

* **Cross-OS atomic rename**: ``os.replace`` is documented atomic on
  POSIX (rename(2)) and Windows (MoveFileExW with
  ``MOVEFILE_REPLACE_EXISTING``). The tempfile lives in the SAME
  directory as the target so the rename stays on one filesystem
  (cross-FS rename raises EXDEV on Linux).

* **Crash-safety**: ``tmp.flush()`` + ``os.fsync()`` BEFORE
  ``os.replace``. Closes the power-loss-leaves-empty-file bug noted
  in :file:`.claude/context/audits/install-py-dedup-2026-06-10.md`
  finding #13. Fsync errors on pseudo-filesystems (procfs, tmpfs in
  containers) are tolerated (caller may opt-out via ``fsync=False``).

* **Cleanup — the precise ".tmp" contract** (v0.2.111; the exception half
  closed CORRECT-1 in v0.2.53): every exception path — including
  ``KeyboardInterrupt`` and ``SystemExit`` — unlinks the tempfile before
  re-raising, and an ``atexit`` registry unlinks any temp still registered
  at normal interpreter exit. What NO in-process mechanism can cover:
  ``SIGKILL``, ``SIGTERM`` under the default handler (it exits without
  running ``atexit``), and power loss — the writer dies between
  ``mkstemp`` and ``os.replace`` and the sibling stays. For those, the
  NEXT atomic write to the same target sweeps stale siblings matching
  this module's own ``mkstemp`` scheme (``<name>.<8 chars>.tmp``, or the
  caller's ``tmp_prefix``) older than :data:`STALE_TMP_AGE_S`, and
  :func:`sweep_state_dir` (``python -m vco_lib.atomic sweep``) sweeps a
  whole VCO state dir on demand. So no ``.tmp`` leak survives the next
  write to its target: exception paths clean up immediately, kill paths
  are swept. The sweep is conservative — exact temp-name shape for that
  target only, regular files only, never symlinks or directories, and a
  removal failure is logged to stderr, never raised.

Public surface:

* :func:`atomic_write_text` — write str to file, atomically.
* :func:`atomic_write_bytes` — write bytes to file, atomically; the ONE
  byte-level writer (``mode=`` and ``symlink_safe=`` options, v0.2.92).
* :func:`atomic_text_stream` — ``contextmanager`` yielding a text handle
  for callers that cannot hold the whole body in memory (v0.2.94; optional
  ``backup=`` performs the "keep the previous version" link here rather
  than at the call site, and never overwrites an existing backup;
  ``mode=`` as in :func:`atomic_write_bytes`).
* :func:`rotate_tail_lines` — truncate an append-only log to its tail
  atomically (v0.2.92; was inline in two resolver modules).
* :func:`atomic_write_json` — write JSON object, atomically.
* :func:`atomic_copy_file` — copy a file to a destination atomically,
  metadata-preserving (``copy2`` semantic), with an optional V47-B
  symlink-safe redirect and a best-effort ``soft_fail`` mode. Added in
  the pre-beta cycle (WP-E) as the shared replacement for install.py's
  raw ``shutil.copy2`` overwrite sites.
* :func:`exclusive_file_lock` — cross-platform exclusive file lock
  (``contextmanager``); best-effort no-lock on platforms without
  ``fcntl`` (Windows).
* :func:`claim_once` — ``O_CREAT|O_EXCL`` "first concurrent run wins"
  claim with a stale-takeover age (v0.2.101 N2); holds on Windows too and
  outlives the winner's process.
* :func:`portable_exclusive_lock` — a lock that HOLDS on Windows too:
  ``flock`` where it exists, else an ``O_CREAT|O_EXCL`` sidecar spin-lock
  (the protocol ``kg-update-nudge.ps1`` uses) with a stale takeover
  (v0.2.102 W6-C2 fix round, review R4c-2).
* :func:`claim_by_rename` / :func:`release_rename_claim` /
  :func:`claim_owner_gone` — the per-pid RENAME claim (``<name><mark><pid>``)
  two processes use to agree who owns a queue file, and the one "is this
  claim abandoned?" rule (dead pid; or older than a stale age with the pid's
  holder proven to be a REUSE — review R5-4). Used by the
  RL citation drain and the subagent alert channel (v0.2.102 W6-C2 fix
  round, reviews R4c-1/R4c-2).
* :func:`sweep_stale_tmp` / :func:`sweep_state_dir` — the stale-temp sweep
  (v0.2.111): the first runs automatically before every write in this
  family, the second is the on-demand whole-state-dir form a doctor pass
  or session-start hook can call, also exposed as
  ``python -m vco_lib.atomic sweep [--root DIR] [--max-age-s N] [--dry-run]``.
  :func:`sweep_stale_tmp` takes a ``suffix`` for a caller-staged temp of
  another shape, and :func:`registered_temp` holds such a temp in the atexit
  registry for its whole life (provisioning's ``.part`` download).

v0.2.53 landed the module with these three exports. v0.2.54 Track J
completed the consolidation this paragraph used to queue: the sibling
copies in ``env_template`` / ``config_projection`` /
``deferral_report`` / ``cli/codegraph_diagram`` (plus the inline block
in ``DeferralReport.write``) are now thin delegates to
:func:`atomic_write_text`. install.py's ``.claude.json`` write site
keeps importing ``env_template._atomic_write_text`` (same
implementation, one hop).

v0.2.83 (WP-B1) moved the ``fcntl.flock`` idiom that
``vco_lib.resolver_warn`` had hand-written (``_acquire_lock`` /
``_release_lock``) into :func:`exclusive_file_lock` here — one-home
modularity — so the deferral emitter (``vco_lib.deferral_emit``) and
``resolver_warn`` share ONE cross-platform lock implementation.
"""

from __future__ import annotations

import atexit
import collections
import contextlib
import errno
import functools
import json
import os
import re
import sys
import shutil
import stat
import tempfile
from pathlib import Path
from typing import Any, Iterator, Optional


# ── v0.2.111: the ".tmp" leak contract — exception cleanup + stale sweep ──

#: A leftover ``<name>.<8 chars>.tmp`` sibling older than this is a dead
#: writer's and is swept by the next atomic write to that target. 10 minutes:
#: a LIVE writer's tempfile is seconds old — the largest targets this module
#: writes (launcher/hub binaries in the tens of MB) copy+fsync in well under
#: a minute even on a slow disk, and config writes take milliseconds — so the
#: threshold sits orders of magnitude above any live write while still
#: reclaiming a killed writer's leftover at the next write.
STALE_TMP_AGE_S = 600.0

#: Tempfiles this process has created and not yet replaced/unlinked. The
#: atexit hook below is the last in-process net for a normal interpreter
#: exit; a signal that cannot be caught (SIGKILL) or that exits without
#: atexit (SIGTERM under the default handler) is covered by the sweep.
_LIVE_TEMPS: set[str] = set()


def _cleanup_live_temps() -> None:
    """atexit hook: unlink any tempfile still registered. Never raises."""
    for tmp in list(_LIVE_TEMPS):
        try:
            os.unlink(tmp)
        except OSError:
            pass
    _LIVE_TEMPS.clear()


atexit.register(_cleanup_live_temps)


class _RegisteredTemp:
    """Context manager behind :func:`registered_temp`; never swallows."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    def __enter__(self) -> Path:
        _LIVE_TEMPS.add(str(self._path))
        return self._path

    def __exit__(self, *exc_info: object) -> None:
        _LIVE_TEMPS.discard(str(self._path))


def registered_temp(path: Path) -> _RegisteredTemp:
    """Hold ``path`` in :data:`_LIVE_TEMPS` for the duration of a ``with`` block.

    For a caller that stages its OWN tempfile over a long operation (a
    multi-gigabyte download in ``vco_lib.local_model_server.provision``):
    the atexit net covers the temp for its whole life, not only the final
    :func:`atomic_replace_staged` step. The caller still removes the temp
    itself; this only registers it."""
    return _RegisteredTemp(path)


@functools.lru_cache(maxsize=128)
def _tmp_sibling_re(prefix: str, suffix: str = ".tmp") -> re.Pattern[str]:
    """EXACT shape of this module's mkstemp sibling for a given prefix:
    ``<prefix><8 chars><suffix>`` (suffix ``.tmp`` unless a caller-staged
    temp uses another, e.g. provisioning's ``.part``) where the 8 chars come
    from CPython tempfile's alphabet ``[a-z0-9_]``. Matching that exact
    shape — not a loose ``*.tmp`` glob — is what keeps a user's
    ``notes.tmp`` or ``backup.2026.tmp`` beside the target untouched.
    ``vco_lib.uninstall_state._MKSTEMP_TMP_RE`` mirrors this shape."""
    return re.compile(re.escape(prefix) + r"[a-z0-9_]{8}" + re.escape(suffix))


#: The same mkstemp shape with ANY base name — :func:`sweep_state_dir`'s
#: pattern for a whole state dir (the shape ``vco_lib.uninstall_state``
#: already treats as VCO-owned: ``<owned>.<8 chars>.tmp``). The name alone
#: is NOT proof of ownership — ``backup.20261214.tmp`` has this shape — so
#: :func:`sweep_state_dir` also requires mkstemp's footprint (see there).
_STATE_TMP_RE = re.compile(r".+\.[a-z0-9_]{8}\.tmp")


def _is_own_private_file(info: os.stat_result) -> bool:
    """True when ``info`` carries mkstemp's footprint: owned by this
    process's uid AND mode exactly 0600. Without POSIX ownership (Windows)
    nothing can be proven, so nothing qualifies."""
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        return False
    return info.st_uid == getuid() and stat.S_IMODE(info.st_mode) == 0o600


def _sweep_entries(
    entries: list[os.DirEntry[str]],
    pattern: re.Pattern[str],
    *,
    max_age_s: float,
    dry_run: bool = False,
    own_private_only: bool = False,
) -> list[Path]:
    """The ONE conservative sweep loop: exact name shape, regular files
    only (never a symlink, a directory or anything else), older than
    ``max_age_s``; with ``own_private_only`` also owned by this uid with
    mode 0600 (:func:`_is_own_private_file`); a removal failure is logged
    to stderr, never raised."""
    import time  # noqa: PLC0415 — matches this module's deferred-import style

    now = time.time()
    removed: list[Path] = []
    for entry in entries:
        try:
            if not pattern.fullmatch(entry.name):
                continue
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            info = entry.stat(follow_symlinks=False)
            if now - info.st_mtime < max_age_s:
                continue
            if own_private_only and not _is_own_private_file(info):
                continue
            if not dry_run:
                os.unlink(entry.path)
            removed.append(Path(entry.path))
        except OSError as exc:
            sys.stderr.write(
                f"[vct] atomic: could not remove stale temp {entry.path}: {exc}\n"
            )
    return removed


def sweep_stale_tmp(
    target: Path,
    *,
    tmp_prefix: Optional[str] = None,
    suffix: str = ".tmp",
    max_age_s: float = STALE_TMP_AGE_S,
) -> list[Path]:
    """Remove DEAD writers' temp siblings of ``target`` — best effort, never raises.

    Matches ONLY this module's own mkstemp scheme for this target
    (``<name>.<8 chars>.tmp``, or ``tmp_prefix`` / ``suffix`` when the writer
    passes them — provisioning's caller-staged ``.<name>.<8 chars>.part``),
    ONLY regular files older than ``max_age_s``, never symlinks, never
    directories, never any other name. A removal failure is logged to stderr
    and skipped. Every writer in this family calls it BEFORE creating its
    own tempfile, so a writer killed between ``mkstemp`` and ``os.replace``
    (SIGKILL, SIGTERM, power loss) cannot leak a ``.tmp`` past the next write
    to the same target. Returns the paths removed.
    """
    target = Path(target)
    prefix = tmp_prefix if tmp_prefix is not None else target.name + "."
    try:
        entries = list(os.scandir(target.parent))
    except OSError:
        return []
    return _sweep_entries(entries, _tmp_sibling_re(prefix, suffix), max_age_s=max_age_s)


def sweep_state_dir(
    root: Path,
    *,
    max_age_s: float = STALE_TMP_AGE_S,
    dry_run: bool = False,
) -> list[Path]:
    """Sweep stale mkstemp-shaped temps at the TOP level of a VCO state dir.

    The on-demand companion of :func:`sweep_stale_tmp` for a doctor pass or
    a session-start hook: every ``<base>.<8 chars>.tmp`` regular file older
    than ``max_age_s`` directly under ``root`` — the exact shape this
    module's writers create, the same shape ``vco_lib.uninstall_state``
    treats as VCO-owned — AND carrying mkstemp's footprint: owned by this
    process's uid with mode exactly 0600. Across a whole directory the name
    alone is not enough (a user's ``backup.20261214.tmp`` or
    ``notes.old_copy.tmp`` has the same shape and is normally 0644); the
    per-target :func:`sweep_stale_tmp` needs no such check because its
    prefix is the target's own name. Without POSIX ownership (Windows) this
    sweep removes nothing. Symlinks, directories and every other name are
    left alone; failures are logged, never raised; nothing below the top
    level is touched. ``dry_run=True`` reports without removing. Returns the paths
    removed (or that would be removed). CLI:
    ``python -m vco_lib.atomic sweep [--root DIR] [--max-age-s N] [--dry-run]``
    (default root: this machine's ``vct_root_dir()``).
    """
    root = Path(root)
    try:
        entries = list(os.scandir(root))
    except OSError:
        return []
    return _sweep_entries(
        entries, _STATE_TMP_RE, max_age_s=max_age_s, dry_run=dry_run, own_private_only=True,
    )


def atomic_write_text(
    path: Path,
    body: str,
    *,
    encoding: str = "utf-8",
    fsync: bool = True,
    mode: Optional[int] = None,
) -> None:
    """Write ``body`` to ``path`` atomically with the given encoding.

    Args:
        path: Destination file path.
        body: Text content (LF line endings will be preserved as-is
            from ``body``; this helper does NOT translate line endings).
        encoding: Character encoding (default ``"utf-8"``).
        fsync: Whether to fsync before rename (default True). Set
            False for pseudo-filesystems where fsync may raise
            spuriously.
        mode: Optional unix permission bits applied to the FINAL path
            after the rename (``os.chmod``). ``mkstemp`` creates the
            tempfile 0600, so the file is never briefly MORE permissive
            than ``mode`` — only less. A chmod ``OSError`` is swallowed
            (chmod is a documented no-op on Windows).

    Crash-safety: tempfile is fsync'd to disk before ``os.replace``.
    On any exception (including ``KeyboardInterrupt`` / ``SystemExit``)
    the tempfile is unlinked and the exception re-raised; a kill no
    in-process handler can catch is covered by the stale-sibling sweep
    on the next write — see the module docstring's ".tmp" contract.
    """
    atomic_write_bytes(
        path, body.encode(encoding), fsync=fsync, mode=mode,
    )


def atomic_rewrite_text(path: Path, body: str, *, encoding: str = "utf-8") -> None:
    """:func:`atomic_write_text` that keeps an EXISTING file's permission bits.

    ``mkstemp`` creates the replacement 0600, so a plain atomic rewrite turns a
    group-readable ``.env`` / settings file unreadable to its group (v0.2.97
    review R4 F29 / R5 F36). The mode is read before the write and re-applied
    after the rename; a file that does not exist yet is created 0600, as
    before. The ONE home for "rewrite a user's file in place" — the ``.env``
    writer (``env_template``) and the env-surface editor
    (``config_projection``) both delegate here.
    """
    try:
        mode: Optional[int] = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        mode = None
    atomic_write_text(path, body, encoding=encoding, mode=mode)


def warn_symlink_redirect(target, redirect) -> None:
    """Tell the install log that a symlink-safe write was redirected (NEW-8).

    The ONE wording of the notice every symlink-safe writer prints when
    :func:`atomic_write_bytes` (``symlink_safe=True``) refused to write
    through a symlink and wrote the ``.vco-new`` sibling instead.
    """
    sys.stderr.write(
        f"[vct] NEW-8 symlink-blocking: refusing to write through symlink "
        f"at {target}; redirecting to {redirect}. "
        f"The .vco-new sibling holds the orchestrator's intended content; "
        f"the symlink and its destination are untouched. Merge manually "
        f"when ready.\n"
    )


def new_temp_in(folder: Path, *, prefix: str, suffix: str) -> tuple[int, str]:
    """``tempfile.mkstemp`` in *folder*, which also ENDS in a folder this user
    may not write to: ``PermissionError``, on every system.

    On Windows ``mkstemp`` takes a refused file for a name already in use and
    tries the next one, ``os.TMP_MAX`` (2**31 - 1) times: the write hung for
    hours (found 2026-12-23). A hundred random names are more than enough.
    """
    if os.name == "nt":
        tempfile.TMP_MAX = min(tempfile.TMP_MAX, 100)
    try:
        return tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=str(folder))
    except FileExistsError as exc:
        raise PermissionError(errno.EACCES, "cannot create a file in this folder", str(folder)) from exc


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    fsync: bool = True,
    mode: Optional[int] = None,
    symlink_safe: bool = False,
    tmp_prefix: Optional[str] = None,
) -> Optional[Path]:
    """Write ``data`` to ``path`` atomically (binary mode).

    v0.2.92 (duplication-merge, PLAN-EXTENSION §3.13): this is now the ONE
    byte-level atomic writer — :func:`atomic_write_text` encodes and
    delegates here, and ``vco_lib.project_init._write_file_atomic`` (the
    per-project bundle writer, formerly a 100-line sibling implementation)
    is a thin wrapper over this function with ``symlink_safe=True``.

    Args:
        path: Destination file path.
        data: Bytes to write.
        fsync: Whether to fsync the tempfile before rename (default
            True). Bulk writers (hundreds of small bundle files) may pass
            False to keep the historical no-fsync behaviour.
        mode: Optional unix permission bits applied to the final path
            after the rename; see :func:`atomic_write_text`.
        symlink_safe: When True, if ``path`` (or any ancestor directory)
            is a symlink the bytes are NOT written through it: they land
            at the NEW-8 / V47-B ``.vco-new`` redirect target computed by
            :func:`_symlink_safe_redirect_target` (same convention as
            :func:`atomic_copy_file`), and that target is returned. The
            symlink and its destination are untouched.
        tmp_prefix: Prefix of the same-directory tempfile, in place of the
            default ``<name>.``. For a caller whose destination name sits
            inside a glob something else polls: the default tempfile
            ``<name>.<rand>.tmp`` of a ``<x>.delivering.<pid>`` claim would
            itself match ``*.delivering.*`` and, left by a crash, read as a
            fake claim (``vco_lib.agent_alerts`` passes a dot-led prefix that
            no ``agent_alerts_*`` glob matches).

    Returns:
        ``None`` on a normal write; the redirect ``Path`` when
        ``symlink_safe`` redirected around a symlink. Existing callers
        that ignore the return value are unaffected.
    """
    target = Path(path)
    redirect: Optional[Path] = None
    if symlink_safe:
        redirect = _symlink_safe_redirect_target(target)
        if redirect is not None:
            target = redirect

    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    sweep_stale_tmp(target, tmp_prefix=tmp_prefix)
    fd, tmp_path_str = new_temp_in(
        parent, prefix=tmp_prefix if tmp_prefix is not None else target.name + ".", suffix=".tmp",
    )
    tmp_path = Path(tmp_path_str)
    _LIVE_TEMPS.add(tmp_path_str)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            if fsync:
                try:
                    os.fsync(f.fileno())
                except OSError:
                    # fsync can fail on pseudo-filesystems; don't
                    # fail the write over it.
                    pass
        os.replace(str(tmp_path), str(target))
        if mode is not None:
            try:
                os.chmod(str(target), mode)
            except OSError:
                # chmod is a no-op on Windows; don't fail.
                pass
    except BaseException:
        # BaseException, not Exception: a SIGINT-delivered KeyboardInterrupt
        # or a SystemExit mid-write must clean the tempfile too (v0.2.111).
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    finally:
        _LIVE_TEMPS.discard(tmp_path_str)
    return redirect


#: Errnos that mean "this filesystem or path cannot hard-link", i.e. the ONLY
#: reason :func:`atomic_text_stream` falls back from ``os.link`` to a rename.
#: Everything else — ``EEXIST`` first among them — is a real error and is
#: raised. ``EOPNOTSUPP`` and ``ENOTSUP`` are the same value on Linux and
#: different ones elsewhere, so both names are resolved defensively.
_LINK_UNSUPPORTED_ERRNOS = frozenset(
    getattr(errno, name)
    for name in ("EPERM", "EXDEV", "ENOSYS", "ENOTSUP", "EOPNOTSUPP", "EMLINK", "EACCES")
    if hasattr(errno, name)
)


@contextlib.contextmanager
def atomic_text_stream(
    path: Path,
    *,
    encoding: str = "utf-8",
    errors: str = "strict",
    newline: str = "",
    fsync: bool = True,
    backup: Optional[Path] = None,
    mode: Optional[int] = None,
) -> Iterator[Any]:
    """The STREAMING member of this family: yields a text handle, replaces on exit.

    :func:`atomic_write_text` and :func:`atomic_write_bytes` take the whole
    body as a VALUE, which is the right shape for a config file and the wrong
    one for a caller rewriting a multi-gigabyte file line by line — it would
    have to hold the entire result in memory to use them. That gap is why
    ``vco_lib.transcript_repair`` (Claude Code session ``.jsonl`` repair;
    real files reach hundreds of megabytes) would otherwise have hand-rolled
    the tmp+rename dance a fifth time. Same crash-safety contract as the rest
    of the family: same-directory tempfile, fsync before the rename, tempfile
    unlinked on any exception, and a kill no in-process handler can catch
    covered by the stale-sibling sweep on the next write (the module
    docstring's ".tmp" contract).

    Args:
        path: destination, replaced atomically when the block exits cleanly.
        encoding / errors / newline: passed to ``open`` on the tempfile.
            ``newline=""`` (the default here, unlike ``open``'s) keeps the
            caller's line endings verbatim — a rewriter that silently
            translated CRLF would corrupt the very lines it is preserving.
            ``errors="surrogateescape"`` pairs with a reader opened the same
            way to round-trip bytes that are not valid UTF-8.
        fsync: fsync the tempfile before the rename.
        backup: when given AND ``path`` exists, the previous version is kept
            here. It is taken as a HARD LINK before the single replace, not as
            a rename after it: two renames leave a window in which ``path``
            does not exist at all, so a crash between them loses the file the
            caller was trying to protect. A hard link makes the backup and the
            original the same inode until the replace swings ``path`` to the
            new one — there is no moment when either name is missing. Where
            hard links are unavailable (FAT, some network mounts, a
            cross-device path) it falls back to the rename, which is still
            better than no backup. O(1) either way: no copy, so backing up a
            gigabyte costs nothing.

            **An existing backup is NEVER overwritten**: the link fails with
            ``EEXIST`` and that error is raised. The fallback rename is
            reserved for the errnos that mean "this filesystem cannot link"
            (:data:`_LINK_UNSUPPORTED_ERRNOS`) — catching every ``OSError``
            let ``EEXIST`` through to a ``replace`` that destroyed the
            EARLIER backup, which is the one worth having when the second
            repair is the one that went wrong. Naming the file so this
            cannot happen is the caller's job; a same-second timestamp is not
            a unique name.
        mode: optional unix permission bits applied to the FINAL path after
            the replace, exactly as in :func:`atomic_write_bytes`. Without
            it the destination inherits the tempfile's ``mkstemp`` mode,
            0600 — a NARROWING for a file that was more permissive, never a
            widening. A caller rewriting a file whose mode must survive
            passes the original's ``st_mode``; the BACKUP always keeps it,
            because a hard link shares the inode that carries it.

    Raises:
        Whatever the body raises, after the tempfile is cleaned up. The
        destination is untouched in that case: a failed repair leaves the
        original exactly as it was. ``FileExistsError`` when ``backup``
        already exists (see above), before the destination is touched.
    """
    target = Path(path)
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    sweep_stale_tmp(target)
    fd, tmp_path_str = new_temp_in(parent, prefix=target.name + ".", suffix=".tmp")
    tmp_path = Path(tmp_path_str)
    _LIVE_TEMPS.add(tmp_path_str)
    try:
        with os.fdopen(
            fd, "w", encoding=encoding, errors=errors, newline=newline,
        ) as handle:
            yield handle
            handle.flush()
            if fsync:
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    # fsync can fail on pseudo-filesystems; don't fail
                    # the write over it (same tolerance as the family).
                    pass
        if backup is not None and target.exists():
            try:
                os.link(str(target), str(backup))
            except (NotImplementedError, AttributeError):
                # No os.link on this platform at all.
                os.replace(str(target), str(backup))
            except OSError as exc:
                if exc.errno not in _LINK_UNSUPPORTED_ERRNOS:
                    # EEXIST above all: the backup name is already taken, and
                    # replacing it would destroy the earlier version. Anything
                    # else unexpected is not a "this filesystem cannot link"
                    # signal either, and guessing that it is turns a real
                    # error into a silent rename.
                    raise
                # FAT, some network mounts, a cross-device path. Fall back to
                # the rename: a one-instant window is worse than the link,
                # better than no backup.
                os.replace(str(target), str(backup))
        os.replace(str(tmp_path), str(target))
        if mode is not None:
            try:
                os.chmod(str(target), mode)
            except OSError:
                # chmod is a no-op on Windows; don't fail the write over it.
                pass
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    finally:
        _LIVE_TEMPS.discard(tmp_path_str)


def atomic_replace_staged(
    staged: Path,
    target: Path,
    *,
    mode: Optional[int] = None,
) -> None:
    """The CALLER-STAGED member of this family: rename bytes the caller
    already produced and verified into place (v0.2.111).

    :func:`atomic_write_bytes` takes the whole body as a value and
    :func:`atomic_text_stream` yields a handle this module owns; neither
    fits the streaming-download case, where the bytes arrive over the
    network into a tempfile the CALLER created and are verified (size AND
    sha256) before the final name exists —
    ``vco_lib.local_model_server.provision._place`` stages a multi-gigabyte
    model file that way, and a hardlinked Ollama blob the same way. This
    home performs the last step only and creates NO second tempfile.

    The caller guarantees ``staged`` sits in ``target``'s directory (one
    filesystem, so the rename is atomic) and holds the verified bytes.
    Here: ``staged`` is fsync'd (best effort — the family's tolerance for
    pseudo-filesystems), ``os.replace``'d onto ``target``, and ``mode``,
    when given, applied to the FINAL path after the rename (a chmod
    ``OSError`` is swallowed, as in :func:`atomic_write_bytes`; chmod is a
    no-op on Windows). Pass ``mode=None`` to keep the staged file's own
    mode: a HARDLINKED file must never be chmod'ed, because the mode lives
    on the inode it shares with the Ollama store's blob.

    ``staged`` is registered in :data:`_LIVE_TEMPS` while in flight, so the
    atexit net covers it too. On ANY exception (``BaseException`` — a
    SIGINT-delivered ``KeyboardInterrupt`` included) ``staged`` is unlinked
    and the exception re-raised; a failed replace leaves ``target``
    untouched. The rename replaces the NAME, never the inode — nothing is
    ever written through a file that already existed.
    """
    staged = Path(staged)
    target = Path(target)
    staged_str = str(staged)
    _LIVE_TEMPS.add(staged_str)
    try:
        try:
            fd = os.open(staged_str, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            # fsync can fail on pseudo-filesystems; don't fail the
            # rename over it (same tolerance as the family).
            pass
        os.replace(staged_str, str(target))
        if mode is not None:
            try:
                os.chmod(str(target), mode)
            except OSError:
                # chmod is a no-op on Windows; don't fail.
                pass
    except BaseException:
        try:
            staged.unlink()
        except OSError:
            pass
        raise
    finally:
        _LIVE_TEMPS.discard(staged_str)


def rotate_tail_lines(
    path: Path,
    *,
    max_bytes: int,
    keep_lines: int,
    in_place: bool = False,
) -> bool:
    """Truncate an append-only text log to its last ``keep_lines`` lines
    once it exceeds ``max_bytes`` — atomically, via :func:`atomic_write_text`.

    v0.2.92 (duplication-merge): ``vco_lib.access_resolver`` and
    ``vco_lib.resolver_warn`` each carried this rotation inline (read all
    lines, keep the tail, write a ``.rot.tmp`` sibling, ``os.replace``).
    Two copies of a routine that decides what data to DISCARD is the wrong
    thing to let drift, so it lives here once.

    Args:
        path: the log.
        max_bytes: rotate only once the file is bigger than this.
        keep_lines: how many trailing lines survive.
        in_place: rewrite the SAME inode (truncate) instead of replacing the
            path with a new one. Required — v0.2.94 — when a live process
            holds the file open in append mode and the rotator is that same
            process or a sibling: ``os.replace`` gives the path a new inode
            while every open descriptor keeps pointing at the old, now
            unlinked one, so the rotation looks done and every subsequent
            write disappears into a file with no name. That is exactly the
            shape of an init system's ``StandardError=append:`` redirect.
            The cost is a window in which the file is short: the tail is
            written from the start of the same inode and the remainder
            truncated, so a crash mid-way leaves a partial log rather than
            no log. For a diagnostic log that is the right trade; for
            anything a reader parses as a whole, use the default.

    Soft-fail by contract: rotation must never break the emit path it
    serves. Any ``OSError`` (unreadable, unwritable, vanished mid-way)
    returns ``False`` and leaves the file as it was — the next call
    retries. Returns ``True`` only when the file was actually rewritten.
    """
    path = Path(path)
    try:
        if not path.is_file() or path.stat().st_size <= max_bytes:
            return False
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            # Only the kept lines are ever in memory: the log may be large.
            tail = "".join(collections.deque(fh, maxlen=keep_lines))
        if in_place:
            with path.open("r+", encoding="utf-8", errors="replace") as fh:
                fh.seek(0)
                fh.write(tail)
                fh.truncate()
            return True
        atomic_write_text(path, tail, fsync=False)
        return True
    except OSError:
        return False


def atomic_copy_file(
    src: Path,
    dst: Path,
    *,
    preserve_metadata: bool = True,
    symlink_safe: bool = False,
    fsync: bool = True,
    soft_fail: bool = False,
    on_error: Optional[Any] = None,
) -> Optional[Path]:
    """Copy the file ``src`` to ``dst`` atomically, metadata-preserving.

    The drop-in replacement for ``shutil.copy2(src, dst)`` at call sites
    that overwrite (or may overwrite) an existing destination: unlike
    ``copy2``, which ``open(dst, "wb")``-truncates the FINAL path and
    streams into it, this writes the bytes to a tempfile in ``dst``'s
    parent directory, fsyncs, then ``os.replace``'s it into place. A
    kill / power-loss / disk-full mid-copy therefore leaves either the
    old file intact or the fully-written new one — never a truncated
    node the next step would consume.

    Args:
        src: Source file to copy (read whole into memory once, like the
            small config/binary files at the migrated install.py sites).
        dst: Destination path. Overwritten atomically if it exists.
        preserve_metadata: When True (default) copy ``src``'s stat
            metadata (mtime, mode, …) onto the result via
            :func:`shutil.copystat` — the ``copy2`` semantic. A
            ``copystat`` failure is NOT swallowed: it PROPAGATES (raising
            by default, or routed through ``soft_fail`` / ``on_error``
            when set) so partial-success — a dest left at ``mkstemp``'s
            0600 mode with ``src``'s mtime un-applied — is never silent.
            This matches ``shutil.copy2``, which also propagates copystat
            errors (F-2).
        symlink_safe: When True, if ``dst`` (or any ancestor directory
            under it) is a symlink, VCO does NOT write through it. The
            redirect happens at the SAME LEVEL the symlink lives, matching
            the NEW-8 convention at ``project_init._write_file_atomic``:
            if ``dst`` itself is the symlink the bytes land at ``dst``'s
            ``.vco-new`` sibling; if an ANCESTOR is the symlink the bytes
            land under that ancestor's ``.vco-new`` sibling with the path
            tail replicated (``.claude`` symlinked + ``dst
            == .claude/agents/x`` → ``.claude.vco-new/agents/x``). Either
            way nothing is written through the link into its target, and
            the redirect Path is returned. When False (default) the caller
            is responsible for any symlink decision BEFORE calling (the
            install.py adopt-project sites already gate on
            ``is_symlink_blocking`` / preserve upstream, so they pass False
            to stay behaviour-identical).
        fsync: Whether to fsync the tempfile before rename (default
            True). See :func:`atomic_write_bytes`.
        soft_fail: When True, an ``OSError`` / ``shutil.Error`` during
            the copy is swallowed (``on_error`` is invoked if given) and
            ``None`` is returned instead of raising — for best-effort
            call sites that already sat inside a ``try/except OSError``.
            When False (default) the exception propagates, for load-
            bearing copies.
        on_error: Optional callable invoked with the caught exception
            when ``soft_fail`` swallows it (e.g. a logger). Ignored when
            ``soft_fail`` is False.

    Returns:
        The Path the bytes actually landed at: normally ``dst``; the
        ``.vco-new`` redirect target when ``symlink_safe`` redirected
        around a symlink (leaf sibling for a symlinked ``dst``, or the
        ancestor's ``.vco-new`` sibling + replicated tail for a symlinked
        ancestor); or ``None`` when ``soft_fail`` swallowed an error.

    Note:
        This helper reads ``src`` fully into memory. That matches every
        migrated call site (config JSON, per-file bundle nodes, launcher
        / hub binaries in the tens-of-MB range). It is NOT intended for
        arbitrarily-large streams; those should keep a streaming copy.
    """
    src = Path(src)
    dst = Path(dst)
    target = dst
    try:
        if symlink_safe:
            # V47-B: never write through a symlink at the destination or
            # any ancestor under it. Redirect at the SAME LEVEL the
            # symlink lives — the NEW-8 convention, held once in
            # `_symlink_safe_redirect_target` — so the tempfile+os.replace
            # never touch the symlink's target directory:
            #   * dst itself is a symlink  → `.vco-new` sibling of dst.
            #   * an ANCESTOR is a symlink → `.vco-new` sibling of THAT
            #     ancestor, with the path tail below it replicated
            #     (e.g. `.claude` symlinked, dst `.claude/agents/coder.md`
            #     → `.claude.vco-new/agents/coder.md`). A leaf-level
            #     `.vco-new` sibling would still sit INSIDE the symlinked
            #     directory and land bytes in the link's target — the bug
            #     F-1 fixes.
            redirect = _symlink_safe_redirect_target(dst)
            if redirect is not None:
                target = redirect

        data = src.read_bytes()
        atomic_write_bytes(target, data, fsync=fsync)
        if preserve_metadata:
            # F-2: match copy2's failure semantics — copy2 PROPAGATES a
            # copystat error, so we must NOT silently swallow it. Let it
            # flow to the outer handler below, which raises (default) or
            # routes through soft_fail/on_error. A silent pass here left the
            # dest at mkstemp's 0600 mode + src mtime un-applied with no
            # signal (partial-success drift). NOTE: the bytes are already
            # durably written by this point, so under soft_fail the dest is
            # a complete file with best-effort (possibly un-copied) metadata
            # — still safer than a truncated copy2.
            shutil.copystat(str(src), str(target))
        return target
    except (OSError, shutil.Error) as exc:
        if soft_fail:
            if on_error is not None:
                try:
                    on_error(exc)
                except Exception:  # noqa: BLE001 — logger must not re-raise
                    pass
            return None
        raise


def _symlink_safe_redirect_target(dst: Path) -> Optional[Path]:
    """Compute the V47-B ``.vco-new`` redirect target for ``dst`` when a
    symlink blocks the write, or ``None`` when no symlink is in the way.

    The NEW-8 convention (v0.2.53, originally inline in
    ``vco_lib.project_init._write_file_atomic``; since v0.2.92 that writer
    is a thin wrapper over :func:`atomic_write_bytes` with
    ``symlink_safe=True`` and THIS is the only copy of the walk) — the
    redirect happens at the SAME LEVEL the symlink lives, never at the leaf
    when the symlink is an ancestor:

      * ``dst`` itself is a symlink  → ``compute_vco_new_path(dst)``
        (leaf sibling — correct, the symlink is the leaf).
      * an ANCESTOR of ``dst`` is a symlink → ``.vco-new`` sibling of THAT
        ancestor with the path tail below it replicated. E.g. ``.claude``
        is a symlink and ``dst == .claude/agents/coder.md`` →
        ``.claude.vco-new/agents/coder.md``. This is the key correctness
        point of F-1: a leaf-level ``child.txt.vco-new`` would still resolve
        INSIDE the symlinked directory, so the bytes would land in the
        link's target — which the "hands-off symlinks" rule forbids.

    Returns the redirect target Path, or ``None`` when neither ``dst`` nor
    any ancestor is a symlink (the caller writes straight to ``dst``).
    """
    from vco_lib.symlink_handler import (  # noqa: PLC0415
        compute_vco_new_path,
        is_symlink_blocking,
    )

    # Case 1: dst itself is a symlink → leaf sibling (the symlink IS the leaf).
    if is_symlink_blocking(dst):
        return compute_vco_new_path(dst)

    # Case 2: walk ancestors; redirect at the FIRST symlinked ancestor,
    # replicating the path tail below it under the ancestor's .vco-new
    # sibling (exactly like project_init.py NEW-8).
    ancestor = dst.parent
    seen: set[str] = set()
    while True:
        ancestor_str = os.fspath(ancestor)
        if ancestor_str in seen:  # defensive: cyclic / root fixed point
            return None
        seen.add(ancestor_str)
        try:
            blocked = is_symlink_blocking(ancestor)
        except OSError:
            return None
        if blocked:
            vco_new_anc = compute_vco_new_path(ancestor)
            try:
                rel = dst.relative_to(ancestor)
            except ValueError:
                # Defensive: shouldn't happen on the ancestor walk; fall
                # back to the filename only.
                rel = Path(dst.name)
            return vco_new_anc / rel
        parent = ancestor.parent
        if parent == ancestor:  # reached filesystem root
            return None
        ancestor = parent


def atomic_write_json(
    path: Path,
    obj: Any,
    *,
    indent: Optional[int] = 2,
    sort_keys: bool = False,
    fsync: bool = True,
    mode: Optional[int] = None,
) -> None:
    """Serialize ``obj`` as JSON and write to ``path`` atomically.

    ``mode`` is applied to the final path after the rename (see
    :func:`atomic_write_text`); the sentinel / lock writers in
    ``vco_lib.collection_rename`` use it to keep claim files owner-only.
    """
    body = json.dumps(obj, indent=indent, sort_keys=sort_keys, ensure_ascii=False)
    # Append a trailing newline for POSIX-friendly diffs.
    if not body.endswith("\n"):
        body = body + "\n"
    atomic_write_text(path, body, fsync=fsync, mode=mode)


class LockTimeout(TimeoutError):
    """:func:`exclusive_file_lock` could not take the lock within ``timeout_s``."""


#: How often a bounded :func:`exclusive_file_lock` retries its non-blocking take.
_LOCK_RETRY_INTERVAL_S = 0.1


def _take_flock(fh: Any, timeout_s: Optional[float], lock_path: Path) -> str:
    """Take an exclusive lock on ``fh`` (bounded by ``timeout_s`` when given).

    Returns the mechanism that is holding the lock — ``"fcntl"`` (POSIX) or
    ``"msvcrt"`` (Windows byte-region lock) — so the release path unlocks the
    same way; ``""`` where NEITHER exists (an exotically stripped-down
    platform — the block runs without mutual exclusion, the historical
    best-effort degrade). Raises :class:`LockTimeout` when the bound expires.

    v0.2.103: the Windows branch is new. Pre-v0.2.103 a platform without
    ``fcntl`` degraded to NO locking; the per-project code-graph walk claim
    (``vco_lib.codegraph_walk``) must exclude on Windows too, so the helper
    now locks there via ``msvcrt.locking`` (LockFile under the hood — a real
    cross-process exclusion, released on handle close / process death, i.e.
    flock semantics). ``msvcrt.locking`` has no truly-blocking mode
    (``LK_LOCK`` gives up after ~10 s), so both the bounded and the unbounded
    case share the 0.1 s retry loop; ``timeout_s=None`` retries as long as
    the holder keeps the lock, matching blocking ``LOCK_EX``.
    """
    try:
        import fcntl  # noqa: PLC0415 — POSIX-only, deferred import
    except ImportError:
        fcntl = None  # type: ignore[assignment]
    if fcntl is not None:
        if timeout_s is None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                return "fcntl"
            except (AttributeError, OSError):
                return ""
        import time  # noqa: PLC0415

        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return "fcntl"
            except AttributeError:
                return ""
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                    return ""  # no flock on this filesystem — best effort, as before
            if time.monotonic() >= deadline:
                raise LockTimeout(f"{lock_path} is held by another process (waited {timeout_s:g}s)")
            time.sleep(_LOCK_RETRY_INTERVAL_S)
    try:
        import msvcrt  # noqa: PLC0415 — Windows-only, deferred import
    except ImportError:
        return ""
    import time  # noqa: PLC0415

    deadline = None if timeout_s is None else time.monotonic() + max(0.0, float(timeout_s))
    while True:
        try:
            # The byte region starts at the CURRENT file position — pin it
            # so the unlock below addresses the same byte (LK_UNLCK requires
            # an identical range). The per-line ignores: pyright runs on
            # Linux where the typeshed msvcrt stub is attribute-less (the
            # try/except feature detection is deliberate — a sys.platform
            # check would miss non-Windows fcntl platforms like cygwin).
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
            return "msvcrt"
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EDEADLK, errno.EAGAIN):
                return ""  # not a contention answer — degrade, never wedge the caller
        if deadline is not None and time.monotonic() >= deadline:
            raise LockTimeout(f"{lock_path} is held by another process (waited {timeout_s:g}s)")
        time.sleep(_LOCK_RETRY_INTERVAL_S)


@contextlib.contextmanager
def exclusive_file_lock(
    lock_path: Path, *, timeout_s: Optional[float] = None,
) -> Iterator[Optional[int]]:
    """Hold an exclusive advisory lock on ``lock_path`` for the block.

    ``timeout_s`` (v0.2.97 R9 H7): ``None`` (the default) waits as long as the
    holder keeps the lock — the historical blocking ``LOCK_EX``. A number
    bounds the wait: the lock is taken NON-blocking (``LOCK_EX | LOCK_NB``)
    and retried every 0.1 s until the deadline, then :class:`LockTimeout` is
    raised BEFORE the block runs (nothing done unlocked). A caller that must
    never stall — the boot wrapper's ledger write while an update holds the
    lock — passes one.

    Cross-platform: on POSIX the lock is a real ``fcntl.flock(LOCK_EX)`` on a
    sidecar lockfile, so concurrent processes serialize (the second blocks
    until the first exits the ``with`` block). On Windows it is a real
    ``msvcrt.locking`` byte-region lock (v0.2.103) — same cross-process
    exclusion, same release-on-close/death semantics. Only a platform with
    NEITHER degrades to no mutual exclusion (the block still runs). The
    pre-v0.2.103 posture (no locking at all on Windows) mirrored the
    historical ``resolver_warn._acquire_lock`` / ``_release_lock`` idiom
    (v0.2.83 WP-B1 moved that idiom here so it lives once).

    The lockfile's parent directory is created if missing. The lockfile
    is opened in ``"a+"`` mode (created on first use, never truncated).
    On exit the flock is released (POSIX) and the handle is closed;
    closing implicitly releases the lock too, so a crash inside the
    block can never leave the lock held past process exit.

    Args:
        lock_path: Path to the sidecar lockfile. It is a pure lock token
            — its contents are irrelevant and it is safe to leave on
            disk between runs (typically under a git-ignored directory).

    Yields:
        The lockfile's descriptor when the lock is a POSIX ``flock`` — the
        one mechanism whose ownership a child process SHARES when it
        inherits that descriptor (``subprocess.Popen(pass_fds=...)``: the
        lock then lives until the last holder of the open file description
        exits; ``vco_lib.codegraph_walk`` relies on it, v0.2.103 final
        review L-5) — else ``None`` (a Windows byte-range lock belongs to
        this process alone). Most callers ignore it and just do the locked
        work inside the ``with``.
    """
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+")  # noqa: SIM115 — handle closed in finally
    mechanism = ""
    try:
        mechanism = _take_flock(fh, timeout_s, lock_path)
        yield fh.fileno() if mechanism == "fcntl" else None
    finally:
        if mechanism == "fcntl":
            try:
                import fcntl  # noqa: PLC0415

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except (ImportError, AttributeError, OSError, ValueError):
                pass
        elif mechanism == "msvcrt":
            try:
                import msvcrt  # noqa: PLC0415

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined] — see _take_flock
            except (ImportError, AttributeError, OSError, ValueError):
                pass
        try:
            fh.close()
        except Exception:  # noqa: BLE001 — closing must never raise into caller
            pass


#: Start times closer than this are the same process (psutil ``create_time``
#: is derived from boot time + clock ticks, so it can wobble by a tick).
_START_TIME_TOLERANCE_S = 1.0


def _slot_holder_path(slot_dir: Path, i: int) -> Path:
    return Path(slot_dir) / f"slot-{i}.holder.json"


def _slot_takeover_lock_path(slot_dir: Path, i: int) -> Path:
    return Path(slot_dir) / f"slot-{i}.takeover.lock"


def _this_process_holder(*, takeover: bool) -> dict:
    from vco_lib.update_lock import process_start_time  # noqa: PLC0415

    pid = os.getpid()
    return {"pid": pid, "start_time": process_start_time(pid), "takeover": takeover}


def _read_slot_holder(path: Path) -> Optional[dict]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def slot_holder_provably_dead(holder: Optional[dict]) -> bool:
    """PURE-ish (reads the process table): is the recorded slot holder PROVABLY
    gone? True only when ``update_lock.pid_alive`` says False, when the pid now
    belongs to a different process (start time differs from the recorded one —
    pid reuse), or when the holder is THIS process (a re-entrant take must not
    wait on itself). Everything unknown — no record, a malformed one, an
    undeterminable liveness or start time — counts as ALIVE."""
    if not isinstance(holder, dict):
        return False
    pid = holder.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    from vco_lib.update_lock import pid_alive, process_start_time  # noqa: PLC0415

    if pid == os.getpid():
        return True  # this process (or a dead one whose pid we now carry)
    if pid_alive(pid) is False:
        return True
    recorded = holder.get("start_time")
    if isinstance(recorded, (int, float)) and not isinstance(recorded, bool):
        now = process_start_time(pid)
        if now is not None and abs(float(recorded) - now) > _START_TIME_TOLERANCE_S:
            return True
    return False


def _write_slot_holder(path: Path, payload: Optional[dict]) -> None:
    """Best-effort: a holder record that cannot be written only means waiters
    read the slot's holder as unknown (= alive) — conservative, never unsafe."""
    try:
        if payload is None:
            Path(path).unlink(missing_ok=True)
        else:
            atomic_write_json(path, payload)
    except OSError:
        pass


@contextlib.contextmanager
def machine_slot(
    slot_dir: Path,
    *,
    slots: int,
    wait_s: float,
    poll_s: float = 5.0,
    on_wait: Optional[Any] = None,
    on_takeover: Optional[Any] = None,
) -> Iterator[Optional[int]]:
    """Hold ONE of ``slots`` machine-wide slots under ``slot_dir`` for the block
    — a counting semaphore built from :func:`exclusive_file_lock` (v0.2.102
    W1-C), one lock file per slot (``slot-<i>.lock``).

    Queue, never drop:
    * each poll tries every slot non-blocking, and the first free one is held
      for the block; the holder records itself in ``slot-<i>.holder.json``
      (pid + process start time) and removes the record on exit;
    * when all are busy, ``on_wait(waited_s)`` is called (the caller logs a
      line) — once when the wait starts, then once per further ``wait_s``
      period ("still queued") — and the take retries every ``poll_s``;
    * after ``wait_s`` (v0.2.102 W6-U) the driver keeps waiting while every
      holder is alive — it does NOT run over a live holder. It takes over a
      busy slot only when that slot's recorded holder is PROVABLY dead
      (:func:`slot_holder_provably_dead`; unknown counts as alive). The
      takeover happens under a non-blocking ``slot-<i>.takeover.lock`` held for
      the block, so of N expired waiters exactly one takes a given slot, and
      the taker rewrites the holder record with itself, so other waiters see a
      live holder; on exit it restores the dead holder's record, so a slot
      whose flock stays held (a lock fd leaked into a surviving child) can be
      taken over again. ``on_takeover(slot, dead_holder)`` lets the caller log.

    Known limit (narrow overlap window): the holder record is written just
    AFTER the flock is taken. A crashed holder leaves its record behind (its
    flock is released with the process); if a new holder takes that freed
    flock and an expired waiter reads the stale dead record in the instant
    before the new holder overwrites it, the waiter takes over a slot that is
    in fact live — two drivers run on one slot until one finishes. The same
    holds when a dead holder's lock fd survives in a child process that is
    still working. Both need an expired wait AND a crash; the cost is one
    over-cap run, never a lost or corrupted one.

    A slot is released when the block exits. Because ``flock`` belongs to the
    open file description, it is also released when the holder process exits
    or crashes.

    Best-effort exactly like :func:`exclusive_file_lock`: POSIX locks with
    ``flock`` and Windows with ``msvcrt.locking`` (since v0.2.103), so the slot
    count holds on both. Only where NEITHER works (a filesystem without
    ``flock``, a platform with neither module) the first slot "succeeds"
    without exclusion, so the block runs unbounded, as it did before. The
    yielded value is always a slot index (``Optional`` only for callers typed
    against the pre-W6-U contract, which yielded ``None`` on expiry).
    """
    import time  # noqa: PLC0415

    n = max(1, int(slots))
    period = max(0.0, float(wait_s))
    started = time.monotonic()
    deadline = started + period
    next_notice: Optional[float] = None

    def _notify(cb: Optional[Any], *args: Any) -> None:
        if cb is None:
            return
        try:
            cb(*args)
        except Exception:  # noqa: BLE001 — a log hook never blocks the queue
            pass

    while True:
        for i in range(n):
            cm = exclusive_file_lock(Path(slot_dir) / f"slot-{i}.lock", timeout_s=0)
            try:
                cm.__enter__()
            except LockTimeout:
                continue
            holder_path = _slot_holder_path(slot_dir, i)
            mine = _this_process_holder(takeover=False)
            _write_slot_holder(holder_path, mine)
            try:
                yield i
            finally:
                if _read_slot_holder(holder_path) == json.loads(json.dumps(mine)):
                    _write_slot_holder(holder_path, None)
                cm.__exit__(None, None, None)
            return
        now = time.monotonic()
        if now >= deadline:
            for i in range(n):
                holder_path = _slot_holder_path(slot_dir, i)
                if not slot_holder_provably_dead(_read_slot_holder(holder_path)):
                    continue
                tcm = exclusive_file_lock(_slot_takeover_lock_path(slot_dir, i), timeout_s=0)
                try:
                    tcm.__enter__()
                except LockTimeout:
                    continue  # another waiter is taking this slot over
                try:
                    dead = _read_slot_holder(holder_path)  # re-read under the lock
                    if not slot_holder_provably_dead(dead):
                        continue
                    _write_slot_holder(holder_path, _this_process_holder(takeover=True))
                    _notify(on_takeover, i, dead)
                    try:
                        yield i
                    finally:
                        _write_slot_holder(holder_path, dead)
                    return
                finally:
                    tcm.__exit__(None, None, None)
        if next_notice is None or now >= next_notice:
            _notify(on_wait, now - started)
            # then "still queued" once per wait period (floored: wait_s=0 never spams)
            next_notice = (next_notice or started) + max(period, 10 * float(poll_s))
        time.sleep(max(0.05, float(poll_s)))


@contextlib.contextmanager
def try_machine_slot(slot_dir: Path, *, slots: int) -> Iterator[Optional[int]]:
    """Take a FREE :func:`machine_slot` slot without waiting, or none.

    Yields the slot index when one of ``slots`` was free (held for the block,
    with the same holder record :func:`machine_slot` writes), else ``None`` —
    the caller then skips its work and retries at its next chance. For
    low-priority periodic jobs (v0.2.107 CG-3: the daily code-graph path
    reconciliation) that must neither run beside a bulk writer nor queue a
    detached waiter behind one.
    """
    for i in range(max(1, int(slots))):
        cm = exclusive_file_lock(Path(slot_dir) / f"slot-{i}.lock", timeout_s=0)
        try:
            cm.__enter__()
        except LockTimeout:
            continue
        holder_path = _slot_holder_path(slot_dir, i)
        mine = _this_process_holder(takeover=False)
        _write_slot_holder(holder_path, mine)
        try:
            yield i
        finally:
            if _read_slot_holder(holder_path) == json.loads(json.dumps(mine)):
                _write_slot_holder(holder_path, None)
            cm.__exit__(None, None, None)
        return
    yield None


#: v0.2.107 (A-003): the ONE pool every machine-wide bulk writer counts
#: against — the code-graph resync drivers (``codegraph_resync``) and the
#: owed-work worker (``owed_work``). The directory name predates the second
#: user and is kept so a resync driver of either version shares the pool.
BULK_SLOT_DIRNAME = "resync-driver-slots"
#: Env override for the slot count — the name the resync drivers already read.
BULK_SLOTS_ENV = "VCO_RESYNC_DRIVER_SLOTS"
#: Slot count when the machine's RAM cannot be read (the pre-v0.2.107 value).
BULK_SLOTS_DEFAULT = 2
#: ``(RAM below GiB, slots)`` — a bulk writer (a KG ``--all``, a code-graph
#: walk) drives Weaviate's heap and an embedding model at once, so a small
#: machine runs one at a time. 64 GiB and up: 4.
_BULK_SLOTS_BY_RAM = ((12.0, 1), (32.0, 2), (64.0, 3))
_BULK_SLOTS_MAX = 4


def bulk_slot_dir() -> Path:
    """``<vct_root_dir>/state/resync-driver-slots`` — the slot directory
    :func:`machine_slot` is given by every bulk writer on this machine."""
    from vco_lib.paths import vct_root_dir  # noqa: PLC0415

    return vct_root_dir() / "state" / BULK_SLOT_DIRNAME


def machine_slot_count(*, ram_gb: Optional[float] = None,
                       env: Optional[Any] = None) -> int:
    """How many :func:`machine_slot` slots the bulk-writer pool has.

    ``VCO_RESYNC_DRIVER_SLOTS`` (a positive integer) wins; otherwise the count
    follows the machine's total RAM (``_BULK_SLOTS_BY_RAM``); a RAM figure that
    cannot be read (``0`` / ``None`` from the probe) gives
    :data:`BULK_SLOTS_DEFAULT`, the count every driver used before. ``ram_gb``
    and ``env`` are test seams.
    """
    source = os.environ if env is None else env
    raw = str(source.get(BULK_SLOTS_ENV) or "").strip()
    if raw:
        try:
            value = int(float(raw))
        except ValueError:
            value = 0
        if value >= 1:
            return value
    if ram_gb is None:
        try:
            from vco_lib.host_probe import probe_system_ram_gb  # noqa: PLC0415

            ram_gb = probe_system_ram_gb()
        except Exception:  # noqa: BLE001 — unreadable RAM is the default case
            ram_gb = 0.0
    if not ram_gb or ram_gb <= 0:
        return BULK_SLOTS_DEFAULT
    for below, slots in _BULK_SLOTS_BY_RAM:
        if ram_gb < below:
            return slots
    return _BULK_SLOTS_MAX


def try_machine_slot_free(slot_dir: Path, *, slots: int) -> Optional[int]:
    """Index of a slot of ``slot_dir`` nobody holds right now, or ``None``.

    A non-blocking PEEK (each lock is taken and released at once), so a
    caller can decide not to start a wait at all — the owed-work worker
    leaves its job queued instead of parking a process on a full pool. The
    answer can be stale a moment later; :func:`machine_slot` stays the
    one that actually holds a slot.
    """
    for i in range(max(1, int(slots))):
        try:
            with exclusive_file_lock(Path(slot_dir) / f"slot-{i}.lock", timeout_s=0):
                return i
        except LockTimeout:
            continue
    return None


def claim_once(path: Path, *, stale_after_s: float) -> Optional[bool]:
    """Claim *path* ATOMICALLY by creating it with ``O_CREAT | O_EXCL``.

    v0.2.101 (N2): the "first of N concurrent runs wins, the rest stand down"
    primitive. ``O_CREAT|O_EXCL`` is atomic on POSIX and on Windows, so of two
    processes racing for the same name exactly one creates it — unlike a
    check-then-write (``exists()`` / ``find -mmin`` before writing), where both
    can see "absent" and both proceed. Unlike :func:`exclusive_file_lock` it
    needs no ``fcntl``, so it holds on Windows too, and the claim OUTLIVES the
    winner's process: a straggler arriving after the winner exited still loses.

    Returns:
        ``True``  — this call created the claim: proceed.
        ``False`` — a claim younger than *stale_after_s* already exists: another
                    run got there first; stand down.
        ``None``  — could not decide (the directory cannot be created, the
                    filesystem refuses the create, the claim cannot be
                    inspected). The CALLER picks the fail mode — this helper
                    does not know whether a duplicate or a skipped run is the
                    cheaper mistake for it.

    A claim older than *stale_after_s* is a previous run's leftover: it is
    removed and the create retried ONCE. That takeover is the one non-atomic
    step (unlink-then-create): two racers that both find the SAME stale claim
    can, in a microsecond interleaving, both proceed. Callers whose claim
    names are unique per run never hit it; callers that reuse a name accept it
    as the rare degradation to "no claim". The claim file holds the winner's
    pid (diagnostic only — nothing reads it back).
    """
    import time  # noqa: PLC0415 — matches this module's deferred-import style

    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:  # incl. FileExistsError for a FILE in the parent chain
        return None
    for attempt in (0, 1):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if attempt:
                return False
            try:
                age = time.time() - path.stat().st_mtime
            except FileNotFoundError:
                continue  # removed between our create and our stat: try again
            except OSError:
                return None
            if age < stale_after_s:
                return False
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                return None
            continue
        except OSError:
            return None
        try:
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass  # the CREATE is the claim; its body is diagnostic only
        finally:
            os.close(fd)
        return True
    return False


# ── v0.2.102 W6-C2 fix round (review R4c-2): a lock that holds on Windows ──

#: Suffix of the O_EXCL sidecar :func:`portable_exclusive_lock` uses where
#: ``flock`` does not exist. Distinct from the flock lockfile (which is
#: created and LEFT on disk), so the two protocols never share a name.
EXCL_SIDECAR_SUFFIX = ".excl"


def _flock_available() -> bool:
    import importlib.util  # noqa: PLC0415

    return importlib.util.find_spec("fcntl") is not None


@contextlib.contextmanager
def excl_sidecar_lock(lock_path: Path, *, spin_s: float = 5.0,
                      stale_after_s: float = 30.0) -> Iterator[bool]:
    """``O_CREAT|O_EXCL`` spin-lock on ``<lock_path>.excl``; yields whether
    the lock is held. Atomic on POSIX and Windows. A sidecar older than
    ``stale_after_s`` is a crashed holder's and is taken over; after
    ``spin_s`` without the lock the block runs unlocked (best effort — the
    callers' work must not be dropped because a lock was busy), exactly the
    ``kg-update-nudge.ps1`` posture. The sidecar is removed on exit only by
    the holder that created it."""
    import time  # noqa: PLC0415

    side = Path(str(lock_path) + EXCL_SIDECAR_SUFFIX)
    try:
        side.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    fd = None
    deadline = time.monotonic() + max(0.0, float(spin_s))
    while True:
        try:
            fd = os.open(str(side), os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            break
        except FileExistsError:
            try:
                if time.time() - side.stat().st_mtime >= stale_after_s:
                    side.unlink()
                    continue
            except OSError:
                pass
        except OSError:
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.02)
    try:
        yield fd is not None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                side.unlink()
            except OSError:
                pass


@contextlib.contextmanager
def portable_exclusive_lock(lock_path: Path, *, use_flock: Optional[bool] = None,
                            spin_s: float = 5.0,
                            stale_after_s: float = 30.0) -> Iterator[None]:
    """Exclusive lock that holds on every OS: :func:`exclusive_file_lock`
    (a real ``flock``, released by the kernel if the holder dies) where
    ``fcntl`` exists, otherwise :func:`excl_sidecar_lock`. ``use_flock``
    forces one protocol (tests drive the Windows path on POSIX with
    ``False``); ``None`` picks by platform. Never raises for a busy lock."""
    if use_flock is None:
        use_flock = _flock_available()
    if use_flock:
        with exclusive_file_lock(Path(lock_path)):
            yield
    else:
        with excl_sidecar_lock(Path(lock_path), spin_s=spin_s, stale_after_s=stale_after_s):
            yield


def claim_owner_gone(pid: int, age_s: float, *, stale_after_s: float) -> bool:
    """True when a per-pid rename claim (``<name>.<tag>.<pid>``) is
    abandoned. This process's own claims are never abandoned. Never raises.

    * pid provably dead (or no pid in the name) — abandoned;
    * pid ALIVE — abandoned only when the claim is older than
      ``stale_after_s`` AND pid reuse is PROVEN: the process now holding
      that pid started after the claim was made (its start time is later
      than the claim's mtime, ``now - age_s``). A live holder that is just
      slow (a CPU-only embedding compute running past the age) keeps its
      claim — taking it over would score the work twice (review R5-4), and
      slow work is never killed or pre-empted here. Start time unknown ->
      left alone (conservative default);
    * liveness undecidable — the age alone decides."""
    if pid == os.getpid():
        return False
    if pid <= 0:
        return True
    try:
        from vco_lib.update_lock import pid_alive  # noqa: PLC0415 — one liveness rule

        alive = pid_alive(pid)
    except Exception:  # noqa: BLE001 — undecidable -> age decides
        alive = None
    if alive is False:
        return True
    if age_s < stale_after_s:
        return False
    if alive is None:
        return True
    try:
        import time  # noqa: PLC0415

        from vco_lib.update_lock import process_start_time  # noqa: PLC0415 — one start-time rule

        started = process_start_time(pid)
        if started is None:
            return False
        return float(started) > time.time() - float(age_s)
    except Exception:  # noqa: BLE001 — unprovable reuse -> leave the claim
        return False


def claim_by_rename(path: Path, mark: str) -> Optional[Path]:
    """Take ``path`` for this process: atomic rename to
    ``<name><mark><pid>`` with its mtime set to now (the claim's age, read
    by :func:`claim_owner_gone`). Of two processes racing for one file
    exactly one wins. ``None`` when the file is gone (another process took
    or consumed it). Never raises."""
    src = Path(path)
    claimed = src.with_name(f"{src.name}{mark}{os.getpid()}")
    try:
        os.replace(src, claimed)
    except OSError:
        return None
    try:
        os.utime(claimed, None)
    except OSError:
        pass
    return claimed


def release_rename_claim(claimed: Path, path: Path, *, newer_wins: bool = True) -> bool:
    """Hand a :func:`claim_by_rename` claim back under its original name.
    When a file of that name appeared meanwhile and ``newer_wins``, the
    newer file is kept and the claim dropped. Returns ``False`` when the
    rename failed (the claim stays on disk for a later re-adoption). Never
    raises."""
    claimed, path = Path(claimed), Path(path)
    try:
        if newer_wins and path.exists():
            claimed.unlink()
        else:
            os.replace(claimed, path)
        return True
    except OSError:
        return False


def move_file(src: Path, dst: Path) -> None:
    """Move ``src`` to ``dst`` with one atomic rename (same filesystem).

    The one home for a plain file MOVE (as opposed to a tmp+rename write):
    the bundle engine parks and restores agent definitions between
    ``.claude/agents/`` and ``.claude/agents.disabled/`` with it. The parent
    of ``dst`` is created. Like ``os.replace`` it overwrites an existing
    ``dst`` — callers that must never overwrite check first. Raises
    ``OSError`` on failure; nothing is left half-moved (a rename either
    happened or did not).
    """
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.replace(src, dst)


def _main(argv: Optional[list[str]] = None) -> int:
    """CLI: ``python -m vco_lib.atomic sweep [--root DIR] [--max-age-s N]
    [--dry-run]`` — the on-demand :func:`sweep_state_dir` a doctor pass or a
    session-start hook can call. Default root: this machine's
    ``vct_root_dir()``. Prints each removed (or would-be-removed) path and a
    count + byte total; always exits 0 (the sweep is best-effort by contract).
    """
    import argparse  # noqa: PLC0415 — CLI-only import

    parser = argparse.ArgumentParser(
        prog="python -m vco_lib.atomic",
        description="Sweep stale atomic-write tempfiles left by killed writers.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sweep = sub.add_parser(
        "sweep", help="sweep a VCO state dir (default: this machine's)",
    )
    sweep.add_argument(
        "--root", type=Path, default=None,
        help="state dir to sweep (default: vct_root_dir())",
    )
    sweep.add_argument(
        "--max-age-s", type=float, default=STALE_TMP_AGE_S,
        help=f"minimum age in seconds (default {STALE_TMP_AGE_S:g})",
    )
    sweep.add_argument(
        "--dry-run", action="store_true",
        help="list what would be removed, remove nothing",
    )
    args = parser.parse_args(argv)
    root = args.root
    if root is None:
        from vco_lib.paths import vct_root_dir  # noqa: PLC0415

        root = vct_root_dir()
    # One dry pass first so the byte total is measured while the files still
    # exist; the real pass then removes exactly what the age rule selects.
    found = sweep_state_dir(root, max_age_s=args.max_age_s, dry_run=True)
    total = 0
    for p in found:
        try:
            total += p.stat().st_size
        except OSError:
            pass
    if args.dry_run:
        removed = found
        verb = "would remove"
    else:
        removed = sweep_state_dir(root, max_age_s=args.max_age_s)
        verb = "removed"
    for p in removed:
        print(p)
    print(
        f"[vct] atomic sweep: {verb} {len(removed)} stale temp file(s), "
        f"{total} bytes, under {root}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
