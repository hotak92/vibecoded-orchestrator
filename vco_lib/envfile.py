# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Line-level parsing for ``.env`` / ``.claude/env`` managed-block text.

**One concern, one home** (v0.2.84 fix-pass): two readers had grown a
byte-identical copy of the SAME line-oriented env parse — split on universal
newlines, strip whitespace, drop an optional ``export`` prefix, skip
comments/blanks, ``partition("=")`` on the first ``=``, and strip one matching
pair of single/double quotes. This module owns that PARSING concern; each caller
keeps its own POLICY (managed-block scope vs whole-file, key filter) on top of
the shared ``(key, value)`` stream.

The parse rule is deliberately identical to the shell/PowerShell resolvers it
mirrors (``vct_secrets_resolve.sh::dotenv_get`` /
``vct_secrets_resolve.ps1::Get-DotenvValue``): line-oriented, ``KEY=VALUE`` or
``export KEY=VALUE``, one matching quote pair stripped, NO variable expansion,
NO command substitution, first match wins (``env_value(..., last_wins=True)``
is the ``source``-semantics lookup for whole-file ``.claude/env`` reads). It is CRLF-safe: ``str.splitlines()``
splits on universal newlines so a Windows ``\\r\\n``-terminated file parses
identically to a ``\\n`` one, and the per-line ``.strip()`` removes any residual
``\\r``.

Values are never logged by this module — callers decide what (if anything) to
do with them.

Reconciled callers:
  * ``vco_lib.install_weaviate._managed_env_value`` — managed-block-scoped key
    lookup for the dev-collection reference check.
  * ``vco_lib.config_projection._read_managed_env_canonical_value`` — the
    projection's own read-back of the ``.claude/env`` managed block (repoint
    audit, ``vco_lib.env_projection_check``). Until v0.2.97 it was a SECOND
    managed-block parser that disagreed with this one on ``\"``: the writer
    escapes ``"`` as ``\"`` inside a double-quoted value, the projection's
    reader reversed that and this module did not. The one rule now: a value
    read from the MANAGED BLOCK (markers given) has the writer's escape
    reversed; a whole-file dotenv read (no markers) does not, matching the
    shell/PowerShell dotenv resolvers.
  * ``vco_lib.knowledge_residue.project_env_value``,
    ``install.py::_read_project_name_from_envfile`` and
    ``vco_lib.hook_retirements._read_disabled_stems`` — whole-file lookups of
    a SOURCED file, so LAST assignment wins (``last_wins=True``, v0.2.102),
    the value the shell sees. ``vco_lib.service_reconcile._read_env_file`` and
    ``vco_lib.project_move`` build a whole-file dict from
    :func:`parse_env_lines` — the same last-wins outcome.
  * ``vco_lib.agent_secrets._parse_dotenv_value`` — whole-file (no managed
    block) dotenv key lookup, tier-3 secret resolution.

NOT reconciled (deliberately): ``vco_lib.config_projection.retained_secret_keys_in``
(the pre-v0.2.73 secret-value detector, moved there from ``project_init`` in
v0.2.97) scans the managed block with a start-anchored regex whose contract
differs on edge cases (REQUIRES the literal ``export`` keyword, matches ONLY a
double-quoted value, tolerates trailing content after the closing quote).
Routing it through this generic parser would change edge behavior for
hand-edited managed blocks, so it keeps its own regex policy
(``config_projection._MANAGED_EXPORT_RE``).
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterator, Optional, Tuple

__all__ = [
    "extract_managed_block",
    "parse_env_line",
    "parse_env_lines",
    "parse_managed_env_lines",
    "env_value",
    "set_assignment",
    "upsert_env_key",
]


def _strip_one_quote_pair(value: str, *, writer_escapes: bool = False) -> str:
    """Strip a single matching pair of leading/trailing single OR double
    quotes. Matches the shell/PowerShell dotenv resolvers exactly — only ONE
    pair, only when the first and last char are the same quote char.

    ``writer_escapes`` (managed-block reads only): inside a double-quoted
    value, reverse the ONE escape VCO's block writer applies
    (``config_projection._build_managed_block``: ``"`` → ``\"``)."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        inner = value[1:-1]
        if writer_escapes and value[0] == '"':
            inner = inner.replace('\\"', '"')
        return inner
    return value


def extract_managed_block(
    text: str, begin_marker: str, end_marker: str,
) -> Optional[str]:
    """Return the substring from ``begin_marker`` up to ``end_marker``, or
    ``None`` when the block is absent / malformed (end before begin, either
    marker missing/empty). The returned slice INCLUDES the begin marker line and
    EXCLUDES everything at/after the end marker — the same ``text[begin:end]``
    slice the managed-block callers historically used, so the marker lines
    themselves (comments) are harmlessly skipped by :func:`parse_env_lines`.

    Scoping to the managed region ensures a user's own out-of-block export can
    never be read as a VCO-managed value.
    """
    if not begin_marker or not end_marker:
        return None
    begin = text.find(begin_marker)
    if begin == -1:
        return None
    # The END that closes THIS block: the first one after BEGIN.
    end = text.find(end_marker, begin + len(begin_marker))
    if end == -1:
        return None
    return text[begin:end]


def parse_env_lines(text: str, *, writer_escapes: bool = False) -> Iterator[Tuple[str, str]]:
    """Yield ``(key, value)`` for each assignment line in ``text``.

    Line rule (CRLF-safe): split on universal newlines; strip each line; drop an
    optional ``export `` prefix; skip blank lines, ``#`` comments, and lines with
    no ``=``; ``partition("=")`` on the FIRST ``=``; strip the key's surrounding
    whitespace; strip one matching quote pair from the value. Keys are yielded in
    file order (first occurrence first) — callers that want "first match wins"
    take the first yielded pair for a given key.
    """
    for line in text.splitlines():  # universal-newline split → CRLF-safe
        pair = parse_env_line(line, writer_escapes=writer_escapes)
        if pair is not None:
            yield pair


def parse_env_line(line: str, *, writer_escapes: bool = False) -> Optional[Tuple[str, str]]:
    """``(key, value)`` of ONE line under the :func:`parse_env_lines` rule, or
    ``None`` for a blank line, a ``#`` comment or a line with no ``=``.

    The single line grammar: callers that must act on individual lines (the
    unregister's per-occurrence secret strip, v0.2.97) parse with this, never a
    copy of it.
    """
    s = line.strip()  # trailing \r stripped here too
    if s.startswith("export "):
        s = s[len("export "):].lstrip()
    if not s or s.startswith("#") or "=" not in s:
        return None
    k, _, v = s.partition("=")
    return k.strip(), _strip_one_quote_pair(v.strip(), writer_escapes=writer_escapes)


def parse_managed_env_lines(
    text: str,
    *,
    begin_marker: Optional[str] = None,
    end_marker: Optional[str] = None,
) -> Iterator[Tuple[str, str]]:
    """Yield ``(key, value)`` assignment pairs from ``text``.

    When BOTH ``begin_marker`` and ``end_marker`` are supplied, parsing is
    scoped to the managed block (via :func:`extract_managed_block`); if the
    block is absent, NOTHING is yielded (there is no VCO-managed region to
    read). When the markers are omitted (e.g. a bare ``.env`` that has no
    managed block), the WHOLE text is parsed.

    This is the single line-level parser the reconciled key-lookup callers
    share; each layers its own policy (scope, key filter) on the yielded stream.
    """
    if begin_marker is not None and end_marker is not None:
        block = extract_managed_block(text, begin_marker, end_marker)
        if block is None:
            return
        # The managed block is written by ONE writer; reverse its escape.
        yield from parse_env_lines(block, writer_escapes=True)
        return
    yield from parse_env_lines(text)


def env_value(
    text: str,
    key: str,
    *,
    begin_marker: Optional[str] = None,
    end_marker: Optional[str] = None,
    last_wins: bool = False,
) -> Optional[str]:
    """Key lookup over :func:`parse_managed_env_lines`.

    Returns the (quote-stripped) value of the matching assignment, or
    ``None`` when the key is absent (or the managed block, when requested, is
    missing).

    Which assignment, when the key appears more than once — this switch is
    PRECEDENCE ONLY: either way the line grammar is the same
    (:func:`parse_env_line`), with no escape reversal beyond the managed-block
    ``writer_escapes`` rule and no variable expansion or command substitution
    (so a value is the literal text a ``source`` would assign only when it
    holds no ``$``, backtick or backslash):

      * ``last_wins=False`` (default) — the FIRST. The contract of the tier-3
        dotenv secret reader (``agent_secrets._parse_dotenv_value``), which
        must match ``vct_secrets_resolve.sh::dotenv_get`` /
        ``Get-DotenvValue``; and of the managed-block-scoped reads, whose
        block has one writer and one line per key.
      * ``last_wins=True`` — the LAST: what a shell holds after ``source``-ing
        the file. Every WHOLE-FILE read of ``.claude/env`` uses this (v0.2.102):
        the managed block tells users to add their own exports after it, and
        the shell honours such an override, so a reader asking "what is this
        project's value?" must too. Mirrored, grammar and precedence, by the
        Rust reader ``vct-launcher-core/src/services/env_file.rs``
        (``parse_env_line`` / ``read_key``; shared case table
        ``tests/fixtures/env_line_grammar_parity.json``) and, for
        ``VCT_PROJECT_ID``, by ``templates/hooks/_lib/route-touched-path.sh``
        / ``.ps1``.
    """
    found: Optional[str] = None
    for k, v in parse_managed_env_lines(
        text, begin_marker=begin_marker, end_marker=end_marker,
    ):
        if k == key:
            if not last_wins:
                return v
            found = v
    return found


def set_assignment(text: str, key: str, value: str, *, last: bool = False) -> str:
    """``text`` with ONE assignment of ``key`` set to ``value``, every other
    byte kept.

    The line is found with THE line grammar (:func:`parse_env_line`, so an
    ``export KEY=`` line counts and keeps its ``export`` and its indent):
    the FIRST such line, or with ``last=True`` the LAST one — the line that
    wins when the file is sourced. Only that line's text changes; it keeps
    its own ending, so a CRLF file stays CRLF. With no such line,
    ``KEY=value`` is appended, ending like the file's other lines, and a
    file that had no trailing newline still has none. An empty ``text``
    gives ``KEY=value\\n``.

    Pure: the callers own the file (read with ``newline=""`` so line endings
    survive, write through :func:`vco_lib.atomic.atomic_rewrite_text`).
    Raises ``ValueError`` for a value with a line break.
    """
    if "\n" in value or "\r" in value:
        raise ValueError(f"{key}: a value cannot contain a line break")
    lines = text.splitlines(keepends=True)
    hits = [i for i, line in enumerate(lines)
            if (pair := parse_env_line(line)) is not None and pair[0] == key]
    if hits:
        i = hits[-1] if last else hits[0]
        body = lines[i].rstrip("\r\n")
        ending = lines[i][len(body):]
        indent = body[: len(body) - len(body.lstrip())]
        export = "export " if body.lstrip().startswith("export ") else ""
        lines[i] = f"{indent}{export}{key}={value}{ending}"
        return "".join(lines)
    eol = "\r\n" if "\r\n" in text else "\n"
    if not text:
        return f"{key}={value}\n"
    if text.endswith("\n"):
        return f"{text}{key}={value}{eol}"
    return f"{text}{eol}{key}={value}"


def upsert_env_key(path: Path, key: str, value: Optional[str]) -> bool:
    """Set (or with ``value=None`` remove) ONE ``KEY=VALUE`` line in a
    plain env file, preserving everything else. Returns whether the file
    content changed.

    MUST MATCH ``launcher/src-tauri/src/commands/claude_env.rs``'s
    ``write_key``/``build_new_content`` — the launcher GUI writes the same
    files (``VCO_LEAN_CTX_DEFAULT``, ``VCO_ASYNC_DISABLED_HOOKS``) through
    that Rust home, and this is the Python side of the SAME format (the
    cross-language mirror tier: a plain line rule locked by tests on both
    sides — ``tests/test_v02101_async_subhook_disable.py`` here, the
    ``claude_env`` unit tests there). Shared semantics:

      * the FIRST occurrence of the key is replaced IN PLACE; any further
        duplicate occurrences are dropped (one line per key afterwards);
      * a key that is absent is appended at end-of-file;
      * ``value=None`` removes every occurrence of the key;
      * comments, blank lines and unrelated ``K=V`` lines are preserved
        verbatim; a non-empty result always ends with exactly one newline;
      * idempotent: when the content already equals the desired output,
        the file is NOT rewritten (no mtime churn) and ``False`` is
        returned;
      * the parent directory is created on the write path; the write goes
        through ``vco_lib.atomic.atomic_rewrite_text`` — the ONE Python
        atomic-write home (sibling ``<file>.tmp`` + rename, existing
        permission bits preserved, new file 0600).

    Unlike the readers above this never parses quotes or ``export``
    prefixes: it writes the plain ``KEY=VALUE`` form both GUI writers
    produce, and it matches keys the same way ``parse_kv_line`` does
    (whole-line key comparison before the first ``=``, comments skipped).
    """
    try:
        original: Optional[str] = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        original = None
    except OSError as exc:
        raise OSError(f"cannot read {path}: {exc}") from exc

    def _is_key_line(line: str) -> bool:
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            return False
        k = line.split("=", 1)[0].strip()
        return bool(k) and k == key

    out_lines: list = []
    replaced = False
    for line in (original or "").splitlines():
        if _is_key_line(line):
            if value is not None and not replaced:
                out_lines.append(f"{key}={value}")
                replaced = True
            # None → drop every occurrence; duplicates → dropped.
            continue
        out_lines.append(line)
    if value is not None and not replaced:
        out_lines.append(f"{key}={value}")

    new_content = "\n".join(out_lines)
    if new_content:
        new_content += "\n"
    if original is not None and original == new_content:
        return False
    if original is None and not new_content:
        return False  # removing a key from an absent file writes nothing

    path.parent.mkdir(parents=True, exist_ok=True)
    # The ONE atomic-write home (vco_lib/atomic.py — a live os.replace
    # anywhere else is a lint-gate failure, tests/test_v0292_atomic_one_home).
    # rewrite_text keeps an EXISTING file's permission bits (a user's
    # .claude/env mode is theirs) and creates a new one 0600.
    from vco_lib.atomic import atomic_rewrite_text

    atomic_rewrite_text(path, new_content)
    return True
