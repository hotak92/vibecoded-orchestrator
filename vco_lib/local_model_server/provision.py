# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Place VCO's model files by sha256 (v0.2.111, P3 of the llama.cpp migration).

The ACTING half of provisioning: :mod:`.provision_plan` decides per registry
row what will happen, this module does it. :func:`provision` is the one entry
point for a caller; ``python -m vco_lib.local_model_server.provision`` is the
command line. Every row ends in exactly one of :data:`OUTCOMES`.

What a row gets (owner decisions of the migration):

1. **Already present** — the file is in the model directory and its sha256 is
   one the row's sources pin: nothing is done. This is what makes a second
   run a no-op.
2. Otherwise the row's ``sources`` are tried in order, and the first whose
   bytes verify is placed:

   * **an Ollama blob** (``ollama-blob:<tag>``) — hardlinked into the model
     directory, copied only when the filesystem refuses the link (another
     filesystem, a filesystem without hard links, a store VCO may read but not
     link). Reusing a blob never downloads anything, and the Ollama store is
     never written: a link shares the blob's inode, so nothing may ever be
     written through it — every file here is put in place by RENAME, never by
     writing into an existing one, and a linked file is never chmod'ed.
   * **a download** (``hf:<repo>/<file>``) — from huggingface.co into a
     temporary name in the SAME directory, checked, then renamed into place.

The check before any rename is the same for every way of obtaining the bytes
(:func:`verify_file`): the file's size in bytes AND its sha256 must be the
candidate's. On a mismatch, a failed download or a failed copy the temporary
file is deleted, nothing is written into place, and the NEXT candidate is
tried. A row whose every candidate failed is ``failed`` with a message naming
the row and, per candidate, its reason (the expected digest and the one
received, for a mismatch). The candidates of a row are the same model; no row
ever falls back to a different model.

A file that is already at the target with the WRONG digest is reported and the
row fails — it is replaced only when the caller passes ``replace=True``
(``--replace`` on the command line, off by default). A broken table (an
unknown source kind, a row whose ``file`` is not a plain name) fails the row
loudly; nothing is guessed.

Stdlib only, like the rest of the package's bootstrap path: the rename home
(:mod:`vco_lib.atomic`) imports only the stdlib at module level.
"""

from __future__ import annotations

import argparse
import errno
import http.client
import json
import os
import shutil
import stat
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

from vco_lib.atomic import atomic_replace_staged, registered_temp, sweep_stale_tmp
from vco_lib.hashing import sha256_file
from vco_lib import subprocess_progress
from vco_lib.subprocess_progress import ByteTicker
from vco_lib.local_model_server.provision_plan import (
    ACTION_DOWNLOAD,
    ACTION_FAIL,
    ACTION_LINK_OR_COPY,
    ACTION_PRESENT,
    NO_STORE_GIVEN,
    Attempt,
    PlanStep,
    ProvisionError,
    Source,
    inspect_target,
    parse_source,
    plan,
    resolve_blob,
    sources_failed_text,
)
from vco_lib.local_model_server import registry
from vco_lib.local_model_server.registry import ModelSpec

__all__ = [
    "ACTION_DOWNLOAD",
    "ACTION_FAIL",
    "ACTION_LINK_OR_COPY",
    "ACTION_PRESENT",
    "Attempt",
    "DEFAULT_OLLAMA_STORE",
    "HF_BASE_URL",
    "HF_REVISION",
    "OLLAMA_MODELS_ENV",
    "OUTCOMES",
    "PlanStep",
    "ProvisionError",
    "RemovalError",
    "Result",
    "Source",
    "default_ollama_store",
    "hf_url",
    "inspect_target",
    "main",
    "parse_source",
    "plan",
    "provision",
    "remove",
    "resolve_blob",
    "verify_file",
]

#: Where an ``hf`` source is downloaded from. ``HF_REVISION`` is the branch the
#: pinned ``repo/file`` is read on; the sha256, not the branch, is the pin.
HF_BASE_URL = "https://huggingface.co"
HF_REVISION = "main"
#: The Ollama models directory upstream Ollama uses when nothing else is
#: configured — the directory that holds ``manifests/`` and ``blobs/``
#: (Ollama's ``OLLAMA_MODELS``), which is what ``--ollama-store`` expects.
#: Unexpanded on purpose: :func:`default_ollama_store` is what a run uses.
DEFAULT_OLLAMA_STORE = Path("~/.ollama/models")
#: Ollama's own override of its models directory; when set it wins.
OLLAMA_MODELS_ENV = "OLLAMA_MODELS"

STATUS_PRESENT = "already_present"
STATUS_REUSED = "reused_ollama_blob"
STATUS_COPIED = "copied_ollama_blob"
STATUS_DOWNLOADED = "downloaded"
STATUS_FAILED = "failed"
#: How a row can end.
OUTCOMES = (STATUS_PRESENT, STATUS_REUSED, STATUS_COPIED, STATUS_DOWNLOADED, STATUS_FAILED)

#: ``errno`` values that mean "this filesystem cannot hardlink", the only
#: cases where the blob is copied instead (EOPNOTSUPP is not defined on every
#: platform's ``errno``, hence the lookup). Anything else — no space, a
#: read-only directory, a blob that vanished — is a failure, never a copy.
_LINK_FALLBACK = frozenset(
    code for code in (
        errno.EXDEV,        # another filesystem
        errno.EPERM,
        errno.EACCES,       # Linux protected_hardlinks: a blob VCO does not own
        errno.EMLINK,       # too many links to the blob
        errno.ENOSYS,
        getattr(errno, "EOPNOTSUPP", None),  # a filesystem without hard links
    )
    if code is not None
)

#: Inactivity limit of one download socket operation — NOT a total deadline:
#: a multi-gigabyte model on a slow line may take as long as it keeps moving.
DOWNLOAD_TIMEOUT_S = 60.0

_CHUNK = 4 * 1024 * 1024
_PLANNED = {
    ACTION_PRESENT: STATUS_PRESENT,
    ACTION_LINK_OR_COPY: STATUS_REUSED,
    ACTION_DOWNLOAD: STATUS_DOWNLOADED,
    ACTION_FAIL: STATUS_FAILED,
}
_VERB = {
    STATUS_PRESENT: "already present",
    STATUS_REUSED: "reuse the Ollama blob",
    STATUS_COPIED: "copy the Ollama blob",
    STATUS_DOWNLOADED: "download",
}


@dataclass(frozen=True)
class Result:
    """How one row ended: ``status`` is one of :data:`OUTCOMES`, ``path`` the
    row's file in the model directory, ``detail`` how it was obtained or why
    it failed."""

    model_id: str
    status: str
    path: str
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status != STATUS_FAILED

    def to_dict(self) -> dict[str, str]:
        return {
            "model": self.model_id,
            "file": Path(self.path).name,
            "status": self.status,
            "path": self.path,
            "detail": self.detail,
        }


class RemovalError(ProvisionError):
    """A refused model-file removal, with the caller's stable reason code."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


def default_ollama_store() -> Path:
    """The Ollama store a run reads when ``--ollama-store`` is not given:
    ``$OLLAMA_MODELS`` when set (as Ollama itself does), else
    :data:`DEFAULT_OLLAMA_STORE` — ``~`` expanded in both."""
    configured = os.environ.get(OLLAMA_MODELS_ENV, "").strip()
    return Path(configured or DEFAULT_OLLAMA_STORE).expanduser()


def hf_url(source: Source, base_url: str = HF_BASE_URL) -> str:
    """The download URL of an ``hf`` source (the ``resolve`` endpoint of the
    pinned ``repo/file`` on :data:`HF_REVISION`)."""
    return f"{base_url.rstrip('/')}/{source.repo}/resolve/{HF_REVISION}/{source.file}"


def verify_file(path: Path, *, model_id: str, sha256: str, size_bytes: int) -> None:
    """Raise :class:`ProvisionError` unless ``path`` is exactly ``size_bytes``
    long and hashes to ``sha256``. The message names the row, the expected
    digest and the one received."""
    try:
        size = path.stat().st_size
        digest = sha256_file(path, _CHUNK)
    except OSError as exc:
        raise ProvisionError(
            f"model {model_id!r}: {path} cannot be verified ({exc}) — expected sha256 {sha256}"
        ) from exc
    if size != size_bytes or digest != sha256:
        raise ProvisionError(
            f"model {model_id!r}: refused {path.name}: expected sha256 {sha256} ({size_bytes} bytes), "
            f"received sha256 {digest} ({size} bytes)"
        )


class _FetchError(Exception):
    """A download the hub did not complete (the message carries the status)."""


def _download(url: str, tmp: Path, on_bytes: Optional[Callable[[int], None]] = None) -> None:
    """Stream ``url`` into ``tmp``; raises on any failure. The caller names
    the row — nothing here knows which model it is fetching. ``on_bytes`` is
    told the bytes written so far after every chunk."""
    try:
        with urllib.request.urlopen(url, timeout=DOWNLOAD_TIMEOUT_S) as response:
            if response.status != 200:
                raise _FetchError(f"HTTP {response.status} {response.reason}")
            with tmp.open("wb") as out:
                written = 0
                while chunk := response.read(_CHUNK):
                    out.write(chunk)
                    written += len(chunk)
                    if on_bytes is not None:
                        on_bytes(written)
    except urllib.error.HTTPError as exc:
        raise _FetchError(f"HTTP {exc.code} {exc.reason}") from exc


def _stage(step: PlanStep, attempt: Attempt, tmp: Path, hf_base_url: str) -> tuple[str, str]:
    """Obtain one candidate's bytes into ``tmp``: ``(status, how)``. Nothing
    here writes into any file that already had a name before this call."""
    if attempt.action == ACTION_DOWNLOAD:
        url = hf_url(attempt.source, hf_base_url)
        # A multi-gigabyte download says where it is: bytes done of the size
        # the registry pins (a real total), as throttled progress events the
        # launcher turns into a line and a bar (install step 7, "Download
        # now"). Printed only under VCO_PROGRESS_STREAM=1.
        ticker = ByteTicker(step.model_id)
        ticker.update(0, attempt.size_bytes)
        _download(url, tmp, lambda written: ticker.update(written, attempt.size_bytes))
        return STATUS_DOWNLOADED, f"from {url}"
    blob = attempt.blob
    if attempt.action != ACTION_LINK_OR_COPY or blob is None:
        raise ProvisionError(f"model {step.model_id!r}: internal error — asked to place an unplanned source")
    tmp.unlink()  # os.link needs the name free
    try:
        os.link(blob, tmp)
        return STATUS_REUSED, f"hardlink of {blob}"
    except OSError as exc:
        if exc.errno not in _LINK_FALLBACK:
            raise
        refused = exc.strerror or str(exc)
    _copy_exclusive(blob, tmp)
    return STATUS_COPIED, f"copy of {blob} (the filesystem refused the hardlink: {refused})"


def _copy_exclusive(src: Path, dst: Path) -> None:
    """Copy ``src`` into a NEW file at ``dst``. The name was freed for the
    link attempt, so something may have been planted there since: O_EXCL
    (and O_NOFOLLOW where it exists) refuses any existing name, a symlink
    included, instead of writing through it (``FileExistsError``)."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(dst, flags, 0o600)
    with os.fdopen(fd, "wb") as out, src.open("rb") as source:
        shutil.copyfileobj(source, out, _CHUNK)


def _discard(tmp: Path) -> None:
    try:
        tmp.unlink(missing_ok=True)
    except OSError:
        pass  # the temporary file of THIS run; the row's failure is already reported


#: Every way obtaining the bytes can fail: the filesystem (``OSError``, which
#: covers urllib's ``URLError``), a body that stopped short, a hub error status.
_OBTAIN_ERRORS = (OSError, http.client.HTTPException, _FetchError)
#: Suffix of the staged temp ``.<file>.<8 chars>.part`` beside the target.
_PART_SUFFIX = ".part"


def _cannot_obtain(step: PlanStep, attempt: Attempt, exc: BaseException) -> ProvisionError:
    return ProvisionError(
        f"model {step.model_id!r}: could not obtain {step.target.name}: {exc} "
        f"— the source pins sha256 {attempt.sha256} ({attempt.size_bytes} bytes)"
    )


def _place(step: PlanStep, attempt: Attempt, hf_base_url: str) -> tuple[str, str]:
    """Obtain one candidate's bytes under a temporary name in the target's
    directory, verify them, and only then rename the file into place."""
    target = step.target
    prefix = f".{target.name}."
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # A run killed mid-download (SIGKILL, power loss) leaves its
        # multi-gigabyte .part behind: the next run for this target reclaims
        # it through the ONE sweep home (exact shape, regular files only,
        # older than its stale age — never a live run's temp).
        sweep_stale_tmp(target, tmp_prefix=prefix, suffix=_PART_SUFFIX)
        fd, name = tempfile.mkstemp(dir=target.parent, prefix=prefix, suffix=_PART_SUFFIX)
        os.close(fd)
    except OSError as exc:
        raise _cannot_obtain(step, attempt, exc) from exc
    tmp = Path(name)
    try:
        # Registered for its whole life, not only during the rename: the
        # atexit net covers a download interrupted at any point.
        with registered_temp(tmp):
            try:
                status, detail = _stage(step, attempt, tmp, hf_base_url)
            except _OBTAIN_ERRORS as exc:
                raise _cannot_obtain(step, attempt, exc) from exc
            verify_file(tmp, model_id=step.model_id, sha256=attempt.sha256, size_bytes=attempt.size_bytes)
            try:
                # The rename goes through the ONE atomic home (vco_lib.atomic):
                # fsync, replace, mode after the rename. mkstemp makes a private
                # file; a downloaded or copied model file is readable like any
                # downloaded file. A LINKED one keeps the blob's mode: chmod
                # would change the Ollama store's file, so it gets mode=None.
                atomic_replace_staged(
                    tmp, target, mode=None if status == STATUS_REUSED else 0o644,
                )
            except OSError as exc:
                raise _cannot_obtain(step, attempt, exc) from exc
    finally:
        _discard(tmp)
    if step.replaces:
        detail = f"replaced the file that had the wrong digest; {detail}"
    return status, detail


def _not_used_first(reasons: Sequence[tuple[Source, str]]) -> str:
    """The candidates tried before the one used, each with why it was not."""
    return "".join(f"; not used: {source} ({why})" for source, why in reasons)


def _planned_detail(step: PlanStep, hf_base_url: str) -> str:
    if step.action == ACTION_PRESENT:
        return "sha256 verified"
    chosen = step.chosen
    if chosen is None:
        return step.reason
    skipped = [(a.source, a.reason) for a in step.attempts[:step.attempts.index(chosen)]]
    if chosen.action == ACTION_DOWNLOAD:
        how = f"from {hf_url(chosen.source, hf_base_url)}"
    else:
        how = f"hardlink of {chosen.blob} (a copy if the filesystem refuses the link)"
    return how + _not_used_first(skipped)


def _act(step: PlanStep, hf_base_url: str) -> Result:
    if step.action == ACTION_PRESENT:
        return Result(step.model_id, STATUS_PRESENT, str(step.target))
    if step.action == ACTION_FAIL:
        return Result(step.model_id, STATUS_FAILED, str(step.target), step.reason)
    reasons: list[tuple[Source, str]] = []
    for attempt in step.attempts:
        if attempt.action == ACTION_FAIL:
            reasons.append((attempt.source, attempt.reason))
            continue
        try:
            status, detail = _place(step, attempt, hf_base_url)
        except ProvisionError as exc:
            reasons.append((attempt.source, str(exc)))
            continue
        except OSError as exc:
            # _place converts what it expects; any other filesystem error is
            # still this candidate's failure, never an exception that hides
            # the next candidate or the other rows.
            reasons.append((attempt.source, str(_cannot_obtain(step, attempt, exc))))
            continue
        return Result(step.model_id, status, str(step.target), detail + _not_used_first(reasons))
    return Result(step.model_id, STATUS_FAILED, str(step.target),
                  sources_failed_text(step.model_id, step.target.name, reasons))


def provision(
    specs: Optional[Sequence[ModelSpec]] = None,
    *,
    dest: Path,
    ollama_store: Optional[Path] = None,
    replace: bool = False,
    dry_run: bool = False,
    hf_base_url: Optional[str] = None,
    no_store: str = NO_STORE_GIVEN,
) -> tuple[Result, ...]:
    """Make every row of ``specs`` (the shipped registry by default) present
    in ``dest``, one :class:`Result` per row.

    ``dry_run`` plans and reports (statuses are what a real run would do) and
    writes nothing, downloads nothing. ``ollama_store`` is the directory
    holding Ollama's ``manifests/`` and ``blobs/``; without it an
    ``ollama-blob`` candidate is not used (``no_store`` says why) and the
    row's next candidate is tried. ``replace`` lets a file with the wrong
    digest be replaced. ``hf_base_url`` overrides :data:`HF_BASE_URL` (tests
    serve the files from loopback). One row's failure never stops the others;
    this function does not raise for a row."""
    rows = tuple(registry.load_registry() if specs is None else specs)
    base = hf_base_url or HF_BASE_URL
    steps = plan(rows, dest=Path(dest), ollama_store=ollama_store, replace=replace, no_store=no_store)
    if dry_run:
        return tuple(
            Result(step.model_id, _PLANNED[step.action], str(step.target), _planned_detail(step, base))
            for step in steps
        )
    return tuple(_act(step, base) for step in steps)


#: Whether this platform can inspect and unlink a name relative to an open
#: directory (POSIX; not Windows). Decided once, at import.
_DIR_FD_UNLINK = os.unlink in os.supports_dir_fd and os.stat in os.supports_dir_fd


def _unlink_in(base: Path, name: str) -> Optional[os.stat_result]:
    """Unlink the regular file ``name`` directly inside ``base``; return its
    ``lstat`` (``None``: it was already absent).

    On POSIX the directory is opened once and ``name`` is inspected and
    unlinked RELATIVE to that descriptor, so a parent directory swapped for
    a symlink between the check and the unlink cannot redirect it; a
    ``name`` swapped for a symlink is only unlinked as a link (its target
    is never touched), and one swapped for a directory fails the unlink.
    Where ``dir_fd`` is unsupported (Windows) the same two calls run on the
    path. Raises :class:`RemovalError`."""
    def refuse_non_regular(info: os.stat_result) -> None:
        if not stat.S_ISREG(info.st_mode):
            raise RemovalError(
                "unsafe_target",
                f"{base / name} is a symlink or not a regular file; nothing was removed")

    if _DIR_FD_UNLINK:
        try:
            dir_fd = os.open(base, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise RemovalError("unsafe_target", f"cannot open {base} safely ({exc})") from exc
        try:
            try:
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise RemovalError("unsafe_target", f"cannot inspect {base / name} safely ({exc})") from exc
            refuse_non_regular(info)
            try:
                os.unlink(name, dir_fd=dir_fd)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise RemovalError("unlink_failed", f"could not remove {base / name} ({exc})") from exc
            return info
        finally:
            os.close(dir_fd)
    target = base / name
    try:
        info = target.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RemovalError("unsafe_target", f"cannot inspect {target} safely ({exc})") from exc
    refuse_non_regular(info)
    try:
        os.unlink(target)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RemovalError("unlink_failed", f"could not remove {target} ({exc})") from exc
    return info


def remove(spec: ModelSpec, *, dest: Path) -> Optional[int]:
    """Unlink only ``spec``'s provisioned name in ``dest``; return the bytes
    that freed.

    ``None`` means the name was already absent. ``0`` means the name was
    unlinked but its bytes stay on disk under another hard link (an Ollama
    store blob the provisioner linked in), so nothing was freed. A second
    registry row naming the same file — compared case-insensitively, as a
    case-insensitive filesystem would — a non-plain file name, a symlink
    and a non-regular target are all refused. This never constructs or
    touches an Ollama-store path: when ``dest / spec.file`` is a hardlink,
    unlinking this name leaves the store's own link and bytes intact.
    """
    folded = spec.file.casefold()
    if any(row.id != spec.id and row.file.casefold() == folded for row in registry.load_registry()):
        raise RemovalError(
            "shared_file",
            f"model {spec.id!r}: {spec.file} is also named by another registry row; the file stays where it is",
        )
    base = Path(dest)
    if (base / spec.file).name != spec.file or spec.file in (".", ".."):
        raise RemovalError(
            "unsafe_target", f"model {spec.id!r}: {spec.file!r} is not a plain file name; nothing was removed")
    try:
        info = _unlink_in(base, spec.file)
    except RemovalError as exc:
        raise RemovalError(exc.reason, f"model {spec.id!r}: {exc}") from exc
    if info is None:
        return None
    # st_nlink counted before the unlink: above 1, another name keeps the bytes.
    return 0 if info.st_nlink > 1 else info.st_size


# ── the command line ────────────────────────────────────────────────────────


def _select(model: Optional[str], role: Optional[str]) -> tuple[ModelSpec, ...]:
    if model is not None:
        spec = registry.lookup(model)
        if spec is None:
            known = ", ".join(sorted(row.id for row in registry.load_registry()))
            raise ProvisionError(f"{model!r} is not a model VCO ships (known ids: {known})")
        return (spec,)
    if role is not None:
        return registry.embedding_models() if role == "embed" else registry.chat_models()
    return registry.load_registry()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m vco_lib.local_model_server.provision",
        description="Place VCO's model files in a directory, each checked against the sha256 its registry row pins.",
    )
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--model", metavar="ID", help="one model: its id or an alias")
    what.add_argument("--role", choices=("embed", "chat"), help="every model of that role")
    what.add_argument("--all", action="store_true", help="every model of the registry")
    parser.add_argument("--dest", type=Path, required=True, help="the model directory (created when absent)")
    parser.add_argument("--ollama-store", type=Path, default=None,
                        help="the directory holding Ollama's manifests/ and blobs/ "
                             f"(default: ${OLLAMA_MODELS_ENV} when set, else {DEFAULT_OLLAMA_STORE})")
    parser.add_argument("--dry-run", action="store_true",
                        help="print what would be done; write nothing, download nothing")
    parser.add_argument("--replace", action="store_true",
                        help="replace a file whose sha256 differs from the registry (off by default: "
                             "such a row fails and the file is left untouched)")
    parser.add_argument("--json", action="store_true", help="machine-readable result on stdout")
    return parser


def _report(results: Sequence[Result], *, dest: Path, dry_run: bool, as_json: bool) -> int:
    failed = [r for r in results if not r.ok]
    if as_json:
        print(json.dumps({
            "ok": not failed,
            "dry_run": dry_run,
            "dest": str(dest),
            "results": [r.to_dict() for r in results],
        }, indent=2))
        return 1 if failed else 0
    for r in results:
        if r.ok:
            what = f"would {_VERB[r.status]}" if dry_run else r.status
            detail = f" ({r.detail})" if dry_run and r.detail else ""
            print(f"  {r.model_id} ... {what} -> {r.path}{detail}")
        else:
            verdict = "WOULD FAIL" if dry_run else "FAILED"
            print(f"  {r.model_id} ... {verdict}: {r.detail}", file=sys.stderr)
    placed = sum(1 for r in results if r.status in (STATUS_REUSED, STATUS_COPIED, STATUS_DOWNLOADED))
    present = sum(1 for r in results if r.status == STATUS_PRESENT)
    summary = f"{placed} placed, {present} already present, {len(failed)} failed"
    print(summary, file=sys.stderr if failed else sys.stdout)
    return 1 if failed else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        specs = _select(args.model, args.role)
    except RuntimeError as exc:  # ProvisionError, or the registry reader's "broken install"
        print(f"error: {exc}", file=sys.stderr)
        return 2
    results = provision(
        specs,
        dest=args.dest,
        ollama_store=default_ollama_store() if args.ollama_store is None else args.ollama_store.expanduser(),
        replace=args.replace,
        dry_run=args.dry_run,
    )
    return _report(results, dest=args.dest, dry_run=args.dry_run, as_json=args.json)


if __name__ == "__main__":
    raise SystemExit(main())
