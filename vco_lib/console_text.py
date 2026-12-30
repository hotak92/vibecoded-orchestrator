# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Console-safe stdout/stderr for VCO entry points on Windows (v0.2.103).

The ONE home for "what encoding does VCO print in". Field (Windows, cp1252
locale): em dashes and arrows in install output and in the code-graph
walk's "already running" refusal printed as garbage. Python only renders
Unicode correctly on Windows when it writes to a REAL console (it then uses
the console's wide-character API whatever the code page). Whenever its
output goes through a pipe or a file instead — a PowerShell wrapper
capturing ``2>&1``, a parent decoding with ``text=True``, ``| Tee-Object``
— the bytes are decoded by a reader whose code page Python cannot know:
PowerShell uses the OEM code page (cp437/cp850), the launcher UTF-8, and
a reader that is not VCO's may use the ANSI one (cp1252). Writing UTF-8
(what ``install.py`` used to force) or cp1252 (Python's default) is garbage
to at least one of them. VCO's own Python parents are not such readers:
they read their children as UTF-8 with replacement
(:func:`subprocess_text_kwargs`). The ASCII arm stays for the readers that
are not VCO's — a PowerShell wrapper capturing ``2>&1``, ``| Tee-Object``.

:func:`harden_stdio` therefore picks, per stream, on Windows only:

* a real console → leave the encoding alone (the console API renders
  Unicode), just never crash on a glyph (``errors="replace"``);
* a pipe/file whose reader DECLARED UTF-8 (``PYTHONUTF8=1`` / UTF-8 mode, or
  ``PYTHONIOENCODING=utf-8`` — the launcher sets both for ``install.py``)
  → UTF-8;
* any other pipe/file → ASCII, with typographic characters transliterated
  (``—`` → ``-``, ``→`` → ``->``, ``✓`` → ``[ok]``, unknown → ``?``). ASCII
  is the one encoding every Windows reader decodes identically.

POSIX: a no-op (terminals and pipes are UTF-8 there).

A CLI whose stdin / stdout is a JSON contract with another program (the
launcher: Rust reads and writes UTF-8) does not depend on any of this: it
prints plain ``json.dumps`` (ASCII, ``\\u`` escapes) and reads its request
with :func:`read_stdin_utf8`.
"""

from __future__ import annotations

import codecs
import os
import sys
from typing import Any, Iterable, Optional

#: The codec error handler that maps a non-ASCII character to its ASCII
#: stand-in. Registered on first use of :func:`harden_stdio`.
ASCII_ERROR_HANDLER = "vco_console_ascii"

#: Typographic characters VCO's user-facing strings use, with their ASCII
#: stand-ins. Anything else outside ASCII becomes ``?``.
ASCII_FALLBACKS: dict = {
    "—": "-",     # em dash
    "–": "-",     # en dash
    "‒": "-",     # figure dash
    "−": "-",     # minus sign
    "→": "->",    # rightwards arrow
    "←": "<-",    # leftwards arrow
    "↔": "<->",
    "⇒": "=>",
    "…": "...",   # ellipsis
    "‘": "'", "’": "'", "“": '"', "”": '"',
    "«": '"', "»": '"',
    "•": "*", "·": "*",
    "≥": ">=", "≤": "<=", "≠": "!=", "≈": "~",
    "×": "x",
    " ": " ",
    "✓": "[ok]", "✔": "[ok]", "✅": "[ok]",
    "✗": "[x]", "✘": "[x]", "❌": "[x]",
    "⚠": "[!]", "️": "",  # warning sign; variation selector-16 drops
    "ℹ": "[i]",
    "─": "-", "━": "-", "═": "=", "│": "|",
}


def to_console_ascii(text: str) -> str:
    """*text* with every non-ASCII character replaced by its stand-in."""
    return "".join(ch if ord(ch) < 128 else ASCII_FALLBACKS.get(ch, "?") for ch in text)


def _ascii_error_handler(exc: UnicodeError) -> "tuple[str, int]":
    if isinstance(exc, UnicodeDecodeError):
        # A stream that is also read back (a captured output file) can hold the
        # bytes of a child that printed UTF-8 into it.
        return "\N{REPLACEMENT CHARACTER}", exc.end
    if not isinstance(exc, UnicodeEncodeError):
        raise exc
    return to_console_ascii(exc.object[exc.start:exc.end]), exc.end


def subprocess_text_kwargs() -> dict[str, Any]:
    """Return shared kwargs for a locale-independent text-mode subprocess.

    Child output is decoded as UTF-8 with ``errors="replace"``: a non-UTF-8
    byte from a third-party tool becomes U+FFFD in a log line instead of
    aborting an install. A fresh dictionary keeps one caller from mutating
    another caller's decoding policy.
    """
    return {"text": True, "encoding": "utf-8", "errors": "replace"}


#: Interpreter flags for a Python child whose captured output carries DATA (a
#: path, a name). The parent decodes UTF-8 (above), but without these a child
#: on Windows writes the ANSI code page into a pipe. A flag, not
#: ``PYTHONUTF8``: it also holds under ``-I``, which ignores the environment.
UTF8_PYTHON_FLAGS: tuple[str, ...] = ("-X", "utf8")


#: How long :func:`read_stdin_utf8` waits for the END of its input. Far above
#: the longest hook timeout: a reader still waiting then belongs to nobody.
STDIN_LIMIT_S = 900.0


def _leave_orphaned(limit_s: float) -> None:
    try:
        os.write(2, b"vco: the program that started this one never finished its input "
                    b"(%d s); leaving.\n" % int(limit_s))
    except OSError:
        pass
    os._exit(1)  # the main thread is blocked in a read nothing else can end


def read_stdin_utf8(limit_s: float = STDIN_LIMIT_S) -> str:
    """All of stdin as UTF-8, whatever the locale. ``sys.stdin.read()`` decodes
    with the ANSI code page on Windows, so a path like ``C:/Users/José`` in the
    launcher's request arrived as another path. A UTF-8 mark is dropped, line
    ends become ``\\n``; a replaced stdin without bytes (a test's ``StringIO``)
    is read as it is.

    The PROCESS ends after *limit_s* without an end of input (v0.2.113). On
    Windows, children of hooks that had been killed were found a day and a
    half later, still waiting here: the end of the pipe never came."""
    import threading  # noqa: PLC0415

    raw = getattr(sys.stdin, "buffer", None)
    if raw is None:
        return sys.stdin.read()
    guard = threading.Timer(limit_s, _leave_orphaned, args=(limit_s,))
    guard.daemon = True
    guard.start()
    try:
        data = raw.read()
    finally:
        guard.cancel()
    text = data.decode("utf-8-sig", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def console_print(*args: Any, file: Any = None, **kwargs: Any) -> bool:
    """``print`` that can never abort the caller (v0.2.106 field report).

    The Windows ``hand-to-vco`` run died with ``UnicodeEncodeError`` on an
    arrow BEFORE it reached its stop step: the message was fine, the WRITE
    failed, and the exception propagated out of a progress line and aborted
    a container operation halfway. :func:`harden_stdio` prevents that for a
    console it can reconfigure, but it cannot cover every stream (a stream
    replaced by a host process, a reader that changed its encoding after
    start), so the one output helper VCO's operation CLIs use also guards
    the write itself: on an encode failure the text is retransliterated and
    the write retried, and any remaining I/O failure is swallowed. Output is
    a report, never a precondition of the operation.

    Returns True when a line was written, False when it could not be.
    """
    stream = file if file is not None else getattr(sys, "stdout", None)
    if stream is None:
        return False
    try:
        print(*args, file=stream, **kwargs)
        return True
    except UnicodeEncodeError:
        try:
            print(*(to_console_ascii(str(arg)) for arg in args),
                  file=stream, **kwargs)
            return True
        except (UnicodeEncodeError, OSError, ValueError):
            return False
    except (OSError, ValueError):
        return False


def _register_handler() -> None:
    try:
        codecs.lookup_error(ASCII_ERROR_HANDLER)
    except LookupError:
        codecs.register_error(ASCII_ERROR_HANDLER, _ascii_error_handler)


def _is_real_console(stream: Any) -> bool:
    """True when *stream* writes through the Windows console API."""
    raw = getattr(getattr(stream, "buffer", None), "raw", None)
    return type(raw).__name__ == "_WindowsConsoleIO"


def _reader_declared_utf8(environ: "os._Environ[str] | dict[str, str]") -> bool:
    if getattr(sys.flags, "utf8_mode", 0):
        return True
    enc = (environ.get("PYTHONIOENCODING") or "").split(":", 1)[0].strip().lower()
    return enc.replace("-", "").replace("_", "") in ("utf8", "utf8sig")


def stream_plan(stream: Any, *, environ: Optional[dict] = None) -> "dict[str, str] | None":
    """The ``reconfigure`` keywords :func:`harden_stdio` applies to *stream*
    on Windows (``None`` → leave it alone). Pure decision, unit-testable."""
    if stream is None or not hasattr(stream, "reconfigure"):
        return None
    if _is_real_console(stream):
        return {"errors": "replace"}
    if _reader_declared_utf8(os.environ if environ is None else environ):
        return {"encoding": "utf-8", "errors": "replace"}
    return {"encoding": "ascii", "errors": ASCII_ERROR_HANDLER}


def harden_stdio(streams: Optional[Iterable[str]] = None, *, platform: Optional[str] = None,
                 environ: Optional[dict] = None) -> None:
    """Make ``sys.stdout`` / ``sys.stderr`` (or the named *streams*) print
    readable text on any Windows reader — see the module docstring. A no-op
    off Windows. Never raises: a stream that cannot be reconfigured
    (detached, replaced by a test harness) is left as it is."""
    if (platform or sys.platform) != "win32":
        return
    _register_handler()
    for name in (streams or ("stdout", "stderr")):
        stream = getattr(sys, name, None)
        plan = stream_plan(stream, environ=environ)
        if plan is None:
            continue
        try:
            stream.reconfigure(**plan)  # type: ignore[union-attr]
        except (AttributeError, OSError, ValueError, LookupError):
            continue


def never_fail_on_a_character(streams: Iterable[str] = ("stdout", "stderr")) -> None:
    """Keep each stream's encoding, but print the ASCII stand-in of a character
    that encoding lacks instead of ending the program. ``vco_lib`` calls it for
    every ``python -m vco_lib.<module>`` on Windows; a CLI that prints for
    people calls :func:`harden_stdio` as well, which picks the encoding."""
    _register_handler()
    for name in streams:
        stream = getattr(sys, name, None)
        # `surrogateescape` is what Python gives a piped stdout on Windows; it
        # ends the program on an arrow just as `strict` does.
        if getattr(stream, "errors", None) not in ("strict", "surrogateescape"):
            continue  # stderr escapes already; a chosen handler stays
        try:
            stream.reconfigure(errors=ASCII_ERROR_HANDLER)  # type: ignore[union-attr]
        except (AttributeError, OSError, ValueError, LookupError):
            continue


__all__ = ["ASCII_ERROR_HANDLER", "ASCII_FALLBACKS", "console_print", "harden_stdio",
           "never_fail_on_a_character",
           "STDIN_LIMIT_S", "UTF8_PYTHON_FLAGS", "read_stdin_utf8", "stream_plan", "subprocess_text_kwargs", "to_console_ascii"]
