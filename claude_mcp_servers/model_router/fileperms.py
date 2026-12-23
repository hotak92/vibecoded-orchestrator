# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Owner-only file permissions, cross-OS, in STRICT mode.

The gateway writes three files a second local user must not be able to read:
the host token (it authorises proxying under the user's Claude login and
subscription key), the pid file and the log file. On POSIX that is
``chmod 0600``; Windows has no mode bits, so it is an ACL that breaks
inheritance and grants only the current user.

Why this module exists next to two other answers to the same question
---------------------------------------------------------------------
Three implementations of "restrict this file to its owner" exist in the tree
today and none of them can serve this call site:

* ``vco_lib.secrets_audit.harden_env_perms`` — POSIX only, and returns
  ``(False, "Windows — default ACL")`` on Windows. Soft-fail by contract.
* ``vct_launcher_core::services::boot_token::restrict_file_to_owner_windows``
  (Rust) — has the ``icacls`` invocation this module mirrors, but its
  documented contract is "NEVER fails the caller", and it is not callable
  from Python.
* ``vco_lib.secrets_bootstrap`` — a bare ``os.chmod(target, 0o600)`` with no
  Windows arm at all.

The gateway's ruling is the opposite of the first two: a permission call that
cannot be applied must FAIL LOUDLY rather than silently leave a token file
readable. A silent no-op here is exactly the defect the ruling names. So this
module implements the strict variant. ``vco_lib/`` is outside this change's
file set, so the consolidation of all three into one home is recorded as a
recipe in this package's delivery report rather than attempted here.

This is NOT a mirror of the Rust helper and does not claim to be: it uses the
same two ``icacls`` flags (``/inheritance:r`` and ``/grant:r``) because those
are what the operation requires, and then deliberately differs on both axes
that matter — it grants ``(R,W)`` where the Rust one grants ``F``, and it
raises where the Rust one warns. Calling it a mirror would assert a parity
that no test enforces and that the code does not have.

Probing, not just applying
--------------------------
:func:`owner_only_state` answers "is this file owner-only?" as a TRI-STATE —
``owner_only`` / ``broader`` / ``unknown`` — because the honest answer when a
probe fails is neither yes nor no. ``/health`` and the GUI status card show
``unknown`` rather than a reassuring default.
"""

from __future__ import annotations

import csv
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Literal

#: Tri-state result of :func:`owner_only_state`.
OwnerOnlyState = Literal["owner_only", "broader", "unknown"]

_IS_WINDOWS = sys.platform == "win32"

#: Seconds to wait for ``icacls``. It is an in-box, local-only operation;
#: anything slower than this is a broken system, and hanging the gateway's
#: startup on it would be worse than failing with a named error.
_ICACLS_TIMEOUT_S = 15


class PermissionHardeningError(RuntimeError):
    """Owner-only permissions could not be applied. Never swallowed."""


_SID_SHAPE = re.compile(r"S-[0-9]+-[0-9]+(?:-[0-9]+)*\Z", re.IGNORECASE)


def _valid_sid(value: str) -> bool:
    return _SID_SHAPE.fullmatch(value.strip()) is not None


def _windows_system32_executable(name: str) -> str:
    """Keep this module's strict error type over the shared vco_lib helper."""
    from vco_lib.windowless_spawn import windows_system32_executable  # noqa: PLC0415

    try:
        return windows_system32_executable(name)
    except RuntimeError as exc:
        raise PermissionHardeningError(str(exc)) from exc


def _last_windows_error() -> int:
    import ctypes

    return int(ctypes.get_last_error())  # type: ignore[attr-defined]


def _set_last_windows_error(value: int) -> None:
    import ctypes

    ctypes.set_last_error(value)  # type: ignore[attr-defined]


def _windows_sid_apis() -> tuple[Any, Any]:
    """The two in-box Win32 DLLs used for SID operations (no dependency)."""
    import ctypes

    advapi32 = ctypes.WinDLL("Advapi32.dll", use_last_error=True)  # type: ignore[attr-defined]
    kernel32 = ctypes.WinDLL("Kernel32.dll", use_last_error=True)  # type: ignore[attr-defined]
    return advapi32, kernel32


def _sid_string_from_pointer(sid: Any, advapi32: Any, kernel32: Any) -> str:
    """Convert a Win32 SID pointer to its invariant ``S-1-…`` spelling."""
    import ctypes

    convert = advapi32.ConvertSidToStringSidW
    convert.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    convert.restype = ctypes.c_int
    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p

    text_ptr = ctypes.c_void_p()
    if not convert(sid, ctypes.byref(text_ptr)):
        raise OSError(_last_windows_error(), "ConvertSidToStringSidW failed")
    try:
        if not text_ptr.value:
            raise OSError("ConvertSidToStringSidW returned an empty SID")
        value = ctypes.wstring_at(text_ptr.value)
    finally:
        local_free(text_ptr)
    if not _valid_sid(value):
        raise OSError(f"Windows returned an invalid user SID: {value!r}")
    return value


def _current_user_sid_ctypes() -> str:
    """Current PROCESS TOKEN's user SID via OpenProcessToken/TokenUser."""
    import ctypes
    from ctypes import wintypes

    advapi32, kernel32 = _windows_sid_apis()
    get_current_process = kernel32.GetCurrentProcess
    get_current_process.argtypes = []
    get_current_process.restype = wintypes.HANDLE
    open_token = advapi32.OpenProcessToken
    open_token.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
    ]
    open_token.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    get_info = advapi32.GetTokenInformation
    get_info.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    get_info.restype = wintypes.BOOL

    token = wintypes.HANDLE()
    if not open_token(get_current_process(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
        raise OSError(_last_windows_error(), "OpenProcessToken failed")
    try:
        size = wintypes.DWORD()
        _set_last_windows_error(0)
        get_info(token, 1, None, 0, ctypes.byref(size))  # TokenUser
        error = _last_windows_error()
        if error != 122 or not size.value:  # ERROR_INSUFFICIENT_BUFFER
            raise OSError(error, "GetTokenInformation(TokenUser) sizing failed")
        buffer = (ctypes.c_byte * size.value)()
        if not get_info(token, 1, buffer, size, ctypes.byref(size)):
            raise OSError(_last_windows_error(), "GetTokenInformation(TokenUser) failed")
        sid_ptr = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
        if not sid_ptr:
            raise OSError("GetTokenInformation(TokenUser) returned a null PSID")
        return _sid_string_from_pointer(sid_ptr, advapi32, kernel32)
    finally:
        close_handle(token)


# `whoami` and `icacls` write a pipe in the OEM code page (cp850 for a German or
# Italian Windows). Read as anything else, a localized account name resolves to
# no SID, and some of its bytes end the reader thread. Windows-only codec, used
# only in the Windows branches below.


def _current_user_sid_whoami() -> str:
    """Last-resort token SID lookup when the ctypes Win32 path is unusable."""
    whoami = _windows_system32_executable("whoami")
    try:
        completed = subprocess.run(  # noqa: S603 — fixed argv, no shell
            [whoami, "/user", "/fo", "csv", "/nh"],
            capture_output=True,
            text=True, encoding="oem", errors="replace",
            timeout=_ICACLS_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PermissionHardeningError(
            "cannot resolve the current process token's user SID: whoami failed",
        ) from exc
    if completed.returncode == 0:
        for row in csv.reader(completed.stdout.splitlines()):
            if len(row) >= 2 and _valid_sid(row[1]):
                return row[1].strip()
    raise PermissionHardeningError(
        "cannot resolve the current process token's user SID: "
        "whoami returned no SID",
    )


def _current_user_sid() -> str:
    """Resolve the token user SID, preferring Win32 and never the environment."""
    try:
        sid = _current_user_sid_ctypes()
        if _valid_sid(sid):
            return sid
        raise OSError("the Win32 token lookup returned an invalid SID")
    except Exception as ctypes_error:  # noqa: BLE001 — the whole Win32 boundary may fail
        try:
            return _current_user_sid_whoami()
        except PermissionHardeningError as whoami_error:
            raise PermissionHardeningError(
                "cannot restrict file to owner: the current process token's "
                f"user SID is unavailable (Win32: {ctypes_error}; {whoami_error})",
            ) from whoami_error


def current_user_sid() -> str:
    """Public token-SID resolver shared with Task Scheduler registration."""
    return _current_user_sid()


def _windows_grant_identity() -> str:
    """icacls' SID syntax for the current process token's user (``*S-1-…``)."""
    return f"*{_current_user_sid()}"


def _windows_principal_sid(principal: str) -> str:
    """Resolve an icacls-displayed principal to a SID with LookupAccountNameW."""
    import ctypes
    from ctypes import wintypes

    candidate = principal[1:] if principal.startswith("*") else principal
    if _valid_sid(candidate):
        return candidate

    advapi32, kernel32 = _windows_sid_apis()
    lookup = advapi32.LookupAccountNameW
    lookup.argtypes = [
        wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
    ]
    lookup.restype = wintypes.BOOL
    sid_size = wintypes.DWORD()
    domain_size = wintypes.DWORD()
    sid_use = wintypes.DWORD()
    _set_last_windows_error(0)
    lookup(None, principal, None, ctypes.byref(sid_size), None, ctypes.byref(domain_size), ctypes.byref(sid_use))
    error = _last_windows_error()
    if error != 122 or not sid_size.value:  # ERROR_INSUFFICIENT_BUFFER
        raise OSError(error, f"LookupAccountNameW sizing failed for {principal!r}")
    sid_buffer = (ctypes.c_byte * sid_size.value)()
    domain_buffer = (wintypes.WCHAR * max(1, domain_size.value))()
    if not lookup(
        None, principal, sid_buffer, ctypes.byref(sid_size), domain_buffer,
        ctypes.byref(domain_size), ctypes.byref(sid_use),
    ):
        raise OSError(_last_windows_error(), f"LookupAccountNameW failed for {principal!r}")
    return _sid_string_from_pointer(sid_buffer, advapi32, kernel32)


def restrict_to_owner(path: Path) -> None:
    """Make ``path`` readable/writable by its owner only. Loud on failure.

    Args:
        path: an existing file or directory.

    Raises:
        PermissionHardeningError: the restriction could not be applied. The
            message names the path and the underlying cause.
    """
    if not path.exists():
        raise PermissionHardeningError(
            f"cannot restrict {path}: it does not exist",
        )
    if _IS_WINDOWS:
        _restrict_windows(path)
        return
    target_mode = 0o700 if path.is_dir() else 0o600
    try:
        os.chmod(path, target_mode)
    except OSError as exc:
        raise PermissionHardeningError(
            f"cannot restrict {path} to {oct(target_mode)}: {exc}",
        ) from exc


def _restrict_windows(path: Path) -> None:
    """``icacls <path> /inheritance:r /grant:r "<identity>:(R,W)"``.

    ``/inheritance:r`` removes inherited ACEs; ``/grant:r`` REPLACES the grant
    list so only the named identity survives. Arguments are passed as a list
    (no shell), so a path with spaces or metacharacters cannot inject.
    """
    grant = f"{_windows_grant_identity()}:(R,W)"
    icacls = _windows_system32_executable("icacls")
    try:
        completed = subprocess.run(  # noqa: S603 — fixed argv, no shell
            [icacls, str(path), "/inheritance:r", "/grant:r", grant],
            capture_output=True,
            text=True, encoding="oem", errors="replace",
            timeout=_ICACLS_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise PermissionHardeningError(
            f"cannot restrict {path}: 'icacls' not found on PATH",
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise PermissionHardeningError(
            f"cannot restrict {path}: 'icacls' timed out after "
            f"{_ICACLS_TIMEOUT_S}s",
        ) from exc
    except OSError as exc:
        raise PermissionHardeningError(
            f"cannot restrict {path}: 'icacls' could not be run ({exc})",
        ) from exc
    if completed.returncode != 0:
        # Exit code only. icacls echoes the full path and the identity on
        # stderr; relaying that into a log file adds nothing diagnostic and
        # widens what an unprivileged reader of the log learns.
        raise PermissionHardeningError(
            f"cannot restrict {path}: 'icacls' exited {completed.returncode}",
        )


def owner_only_state(path: Path) -> OwnerOnlyState:
    """Is ``path`` restricted to its owner? Tri-state; never guesses.

    POSIX: ``broader`` when any group/other bit is set.
    Windows: parses ``icacls`` output; ``broader`` when any ACE names a
    principal other than the current identity and the well-known
    always-present ``NT AUTHORITY\\SYSTEM`` / ``BUILTIN\\Administrators``
    entries, which every user-profile file carries and which cannot be
    removed without breaking backup/admin tooling.
    """
    if not path.exists():
        return "unknown"
    if not _IS_WINDOWS:
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            return "unknown"
        return "broader" if mode & 0o077 else "owner_only"
    try:
        owner_sid = _current_user_sid().lower()
        icacls = _windows_system32_executable("icacls")
    except PermissionHardeningError:
        return "unknown"
    try:
        completed = subprocess.run(  # noqa: S603 — fixed argv, no shell
            [icacls, str(path)],
            capture_output=True,
            text=True, encoding="oem", errors="replace",
            timeout=_ICACLS_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if completed.returncode != 0:
        return "unknown"
    return _classify_icacls_output(completed.stdout, owner_sid, str(path))


#: Well-known SIDs every user-profile file may carry. Matching by SID keeps
#: localized names (for example BUILTIN\Administratori) locale-invariant.
_WINDOWS_BENIGN_SIDS = frozenset({
    "s-1-5-18",  # LocalSystem
    "s-1-5-32-544",  # Built-in Administrators
    "s-1-3-4",  # Owner Rights
})


def _classify_icacls_output(
    output: str,
    owner_sid: str,
    path_str: str,
    sid_resolver: Callable[[str], str | None] | None = None,
) -> OwnerOnlyState:
    """Classify icacls output by resolving every displayed name to its SID.

    An unresolvable ACE makes the verdict ``unknown``: treating it as the owner
    would be a false assurance, while calling it broader would invent a fact.
    """
    resolve = sid_resolver or _windows_principal_sid
    expected_sid = owner_sid.removeprefix("*").lower()
    saw_any = False
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith("successfully processed"):
            continue
        # The first line is "<path> <PRINCIPAL>:(perms)"; later lines are
        # just "<PRINCIPAL>:(perms)". Strip a leading path if present.
        if line.startswith(path_str):
            line = line[len(path_str):].strip()
        if ":" not in line:
            continue
        principal = line.rsplit(":(", 1)[0].strip().lower() if ":(" in line else ""
        if not principal:
            continue
        saw_any = True
        try:
            ace_sid = resolve(principal)
        except (OSError, PermissionHardeningError):
            return "unknown"
        if not ace_sid or not _valid_sid(ace_sid):
            return "unknown"
        if ace_sid.lower() in _WINDOWS_BENIGN_SIDS:
            continue
        if ace_sid.lower() == expected_sid:
            continue
        return "broader"
    return "owner_only" if saw_any else "unknown"


__all__ = [
    "OwnerOnlyState",
    "PermissionHardeningError",
    "current_user_sid",
    "owner_only_state",
    "restrict_to_owner",
]
