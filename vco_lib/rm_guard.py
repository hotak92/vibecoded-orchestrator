# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""rm guard (v0.2.105): what an agent's ``rm`` may delete. ONE home for the
decision (A>B>C): the pre-tool-use security scanner
(``.claude/scripts/bash_security.py``, run by ``pre-tool-use.{sh,ps1}``)
calls :func:`scan` for every Bash tool call and :func:`confirm_once` to
remember a confirmation; nothing mirrors it. The scanner's flat ``rm_root``
regex is a text backstop for the HARD set only (prose, process
substitution, over-deep ``bash -c`` nests) — it must match
:func:`classify_target`'s hard tier (parity test:
tests/test_v02105_rm_guard.py).

Why: the old ``rm_root`` rule refused ANY rm under the home directory —
every project lives there, so it blocked an agent deleting its own scratch
lane — and it had no word boundary (``confirm /home`` matched). Owner
ruling 2026-10-29: hard-block only the home directory itself and system
paths; a deeper path is allowed, but a recursive or glob delete is refused
ONCE with "are you sure", and the identical retry is allowed.

Tiers, per target of every ``rm`` the command runs (chains, ``bash -c``,
``eval``, substitutions, wrapper verbs, ``xargs``):

* HARD (never confirmable): ``/``, anything at or under a system directory
  (``SYSTEM_DIRS``: ``/etc /usr /var /boot /dev /root /bin /lib /sbin /opt
  /srv /proc /sys /run`` …), ``/home`` / ``/Users``, ``/home/<user>`` (alone,
  trailing slash, ``/*``), ``~`` / ``~user`` / ``$HOME`` / ``${HOME}``
  alone or with ``/`` or ``/*``, the real home directory, a glob in a
  root-level name (``/h*``), and a dot-matching wildcard component
  (``.*``) in ANY position below a home directory (``~/.*/tmp``) — such a
  glob expands to ``..`` and can climb out of the user's home.
* CONFIRM: a deeper path under a home directory, deleted recursively
  (``-r``/``-R``/``--recursive``, combined flags) or through a glob — and
  a recursive or glob delete of a target the command leaves
  indeterminable (``rm -rf build`` with no ``cd`` to place it, ``rm -rf
  $D/x`` with an unassigned ``$D``): never allowed silently, never
  hard-blocked (owner ruling, review R-2). ``$VAR`` targets the command
  itself assigns (``D=~/proj; rm -rf $D/build``) and relative targets a
  ``cd`` in the same command places (``cd ~/proj && rm -rf build``) are
  judged at their real, resolved place.
* Everything else runs: a plain file rm under home, relative paths and
  paths outside home and the system set.

The confirmation store: one file per pending confirmation under
``<project>/.claude/state/rm-confirm/`` (dir 0700, file 0600), named by
the SHA-256 of session + agent + the whitespace-normalised command — the
command text itself is never stored. The second identical attempt within
:data:`CONFIRM_TTL_S` consumes it (allowed); a third needs a new confirm.
The stamp is written losslessly and a stamp up to
:data:`CONFIRM_FUTURE_SKEW_S` in the future still counts as "now", so the
identical retry issued moments later is always the one that is allowed —
the decision depends on session, agent, command and state dir, never on how
the clock rounded in between. Any state error refuses (fail-closed) and
says why.

Function bodies and pipe-fed rm (v0.2.111 r4 reader gaps, owner 2026-12-14):

* A shell function's ``rm`` is judged at the CALL, with the call's arguments
  bound to ``$1..$n`` / ``$@`` / ``$*``. A body target that is literal is
  judged as written; a parameter with no argument at the call (or an
  unresolved one) is indeterminable -> confirm-once with NO hand-off; a
  bound ``~`` / ``$HOME`` / system path is HARD. A parameter-bound target is
  an indirection, so a recursive delete of it is confirm-once even when it
  resolves outside home (hand-off only for a resolved literal, Rule H). A
  definition that is never called runs nothing and is not judged at the
  call; nested calls are bounded by ``bash_command_walk.MAX_NESTING_DEPTH``
  (beyond it, an rm-bearing body is confirm-once, no hand-off).
* ``… | xargs rm -rf`` with NO operands (or an ``xargs -I{}`` placeholder):
  the targets come from the pipe. When the producer's own literal words are
  determinable home/system paths (``printf "~\\n"``, ``echo /etc``,
  ``echo "$HOME"``) the delete is HARD; a listing producer's argument names
  the PARENT of what is deleted (``ls ~`` deletes home's contents ->
  confirm-once; ``ls /etc`` deletes system contents -> HARD). Otherwise the
  list is indeterminable -> confirm-once with NO hand-off, never allowed.

Known limits — this guard is a SEATBELT for the agent's own commands, not a
sandbox (owner ruling 2026-12-14: accept best-effort and document the limits,
rather than chase every Bash shape). Bash cannot be fully parsed, so a
determined or unlucky command can still reach a protected target. The
following classes are NOT fully judged and may run (confirmed by probe,
``.claude/state/scratch/v02111-r4-apireview/probe_check.out``):

* ``find … -delete`` / ``find … -exec rm …`` and rm inside a script FILE the
  command runs (``bash k.sh``, a here-doc body executed later).
* a non-literal ``eval``/``source`` body (``T=~; eval "rm -rf $T"``); only a
  literal eval body is walked.
* a recursive rm whose target the parser cannot fully resolve to a safe
  literal: a function body's pipe (``f(){ echo ~ | xargs rm -rf; }; f``), a
  ``cd`` through a tainted/second-writer variable or inside a called function,
  ``NAME+=`` / ``declare -n`` / array assignments, brace SEQUENCES
  (``/{d..f}tc``) and oversized brace expansions, an indirect call through an
  array or multi-word value (``a=(f); "${a[@]}"``), ``xargs -I % sh -c '… %'``,
  and a wildcard child of a scratch root (``/tmp/*``, ``cd /tmp && rm -rf *``).
* PowerShell ``-Path:<value>`` (parsed as a switch) and an admin share
  (``\\\\localhost\\C$\\Users\\me``); ``foreach``/``switch`` loop variables.
* ``~user`` for a user whose home is outside ``/home`` and ``/Users`` (the
  passwd lookup is best-effort).

The HAND-OFF rule is the part that holds regardless: a refusal never prints a
destructive command for a target it cannot positively resolve (Rule H), so even
an unjudged shape that IS caught never hands the user a wrong "safe" command. A
``$VAR`` or relative target is judged as far as the command itself makes it
determinable and is confirm-once otherwise (see the CONFIRM tier). On the
PowerShell tool only the flat backstop and the PowerShell rule set run.
"""
from __future__ import annotations

import hashlib
import ntpath
import os
import posixpath
import re
import shlex
import time
from typing import List, NamedTuple, Optional, Tuple

from vco_lib import bash_command_walk as bcw

try:  # POSIX only — used to resolve ``~user`` to its REAL home (G8).
    import pwd
except ImportError:  # pragma: no cover - Windows
    pwd = None  # type: ignore[assignment]

HARD = "hard"
CONFIRM = "confirm"

#: Seconds a recorded confirmation stays usable (owner ruling: 10 min).
CONFIRM_TTL_S = 600
#: How far in the FUTURE a recorded stamp may sit and still count as "now".
#: The stamp is a number read back from a text file, so it is never a guess
#: about the size of the negative difference a rounding or a small clock step
#: can produce — it only has to cover that, never to extend the TTL (the TTL
#: bound below is untouched). Review R2 item 8: a millisecond-rounded stamp
#: made a retry issued immediately afterwards read ``now - stamp < 0``, be
#: treated as EXPIRED, and record a fresh confirmation — so the identical
#: retry was refused instead of allowed, at random, whichever test ran first.
CONFIRM_FUTURE_SKEW_S = 1.0
#: The state sub-directory (under ``<project>/.claude/state``).
STATE_SUBDIR = "rm-confirm"

#: Root-level directories protected at any depth. v0.2.111 FINAL G11 widened
#: the set to the common system roots an agent must never delete (bin, lib,
#: sbin, opt, srv, proc, sys, run, …). ``/tmp`` is deliberately NOT here: it is
#: the scratch root, so ``/tmp/x`` stays free; ``/tmp`` ITSELF is a confirm-once
#: no-hand-off target (see :data:`SCRATCH_ROOTS` and :func:`_segment_findings`).
SYSTEM_DIRS = frozenset({"etc", "usr", "var", "boot", "dev", "root",
                         "bin", "lib", "lib32", "lib64", "sbin", "opt",
                         "srv", "proc", "sys", "run", "lost+found"})
#: Root-level directories holding user home directories.
HOME_PARENTS = frozenset({"home", "users"})
#: Scratch roots: deleting the root ITSELF recursively is confirm-once with NO
#: hand-off (it holds every lane's scratch), while a path UNDER it stays free.
#: Owner decision, v0.2.111 FINAL G11: ``/tmp`` is a system dir on Linux but is
#: the scratch root, so it is neither never-delete nor silently free.
SCRATCH_ROOTS = frozenset({"/tmp"})
#: ``/proc/self/root`` (and ``/proc/<pid>/root``) is a symlink to ``/`` — a
#: target spelled through it names the REAL root path (G11). Resolve the prefix
#: before classifying so ``/proc/self/root/etc`` is ``/etc`` (never-delete) and
#: ``/proc/self/root/tmp/x`` is ``/tmp/x`` (free), not "under /proc".
_PROC_ROOT = re.compile(r"^/proc/(?:self|[0-9]+)/root(?=/|$)")

#: Above this size the structural walk is not run (``shlex`` is
#: super-linear on very long words; the scanner answers inside 2 s). Must
#: match kill_guard.SCAN_MAX_CHARS's reasoning.
SCAN_MAX_CHARS = 65536

_GLOB_CHARS = re.compile(r"[*?\[]")
_HOME_VAR = re.compile(r"^\$(?:HOME\b|\{HOME\})")
#: Rule H (v0.2.111 r4 follow-up): a confirm refusal hands the user a command
#: ONLY when every target is a resolved literal path. Any of these characters
#: means the target is not a literal the guard can vouch for: a variable or
#: substitution marker (``$`` / backtick / ``${``), a glob metacharacter, or a
#: brace-expansion opener ``{`` (FINAL G5 — ``{a,b}`` is several targets, not
#: one literal the hand-off can name).
_HANDOFF_META = re.compile(r"[$`*?\[{]")
#: Rule N: a command-substitution body whose own text names the home directory
#: or a system path makes the whole command never-delete (the substitution's
#: output is indeterminable, and it points at a protected root).
_SUBST_DANGER = re.compile(
    r"~|\$\{?HOME\b|/(?:home|users)(?:/|\b)"
    r"|/(?:etc|usr|var|boot|dev|root)(?:/|\b)", re.IGNORECASE)
#: Whole-target relative spellings that name the cwd / its parent itself.
_DOT_WHOLE = frozenset({".", ".."})
#: An ``rm`` command word with a home-ish path later in the same simple
#: command — the conservative reading of a command the walk cannot parse.
_RM_WORD = r"(?<![\w.-])rm\s"
_UNPARSED_HOME_RM = re.compile(
    _RM_WORD + r"(?:(?!" + _RM_WORD + r")[^;&|\n])*"
    r"(?:~|\$\{?HOME|/home/|/users/)", re.IGNORECASE)

#: A positional-parameter reference in a function body's target word:
#: ``$1``..``$n``, ``${1}``, ``$@`` / ``$*`` (and braced). ``$#`` / ``$0``
#: are not paths and are left alone.
_POS_REF = re.compile(r"\$(\{)?([0-9]+|[@*])(?(1)\})")
#: The confirm target shown when rm's operands come from a pipe (the list is
#: indeterminable, so the refusal names the pipe and carries no command).
PIPE_TARGET = "the paths a pipe feeds to rm (indeterminable)"
#: A function call nested past the walk budget whose body runs an rm.
DEEP_CALL_TARGET = "(a function call nested too deep to judge)"
#: A recognised function header whose body never closes but runs an rm
#: (FINAL G1 fail-closed): confirm-once, no hand-off, never a silent allow.
UNTERMINATED_DEF_TARGET = "(a function definition whose body does not close, which runs rm)"


class Finding(NamedTuple):
    tier: str      # HARD or CONFIRM
    target: str    # the target word as written
    unresolved: bool = False  # an unresolved variable / home: no hand-off


def _home_dir(home: Optional[str]) -> Optional[str]:
    h = home if home is not None else os.environ.get("HOME", "")
    h = (h or "").replace("\\", "/").rstrip("/")
    return posixpath.normpath(h) if h.startswith("/") else None


def _user_home(name: str) -> Optional[str]:
    """The REAL home directory of user *name* via passwd (G8), or None when
    the user is unknown / passwd is unavailable. Never guesses ``/home/<name>``
    as a fact — the caller falls back to that spelling for CLASSIFICATION only
    and marks the target unresolved so no assumed path is handed to the user."""
    if pwd is None:
        return None
    try:
        return pwd.getpwnam(name).pw_dir
    except (KeyError, OSError):
        return None


def _is_user_tilde(word: str) -> bool:
    """True for a ``~user/…`` spelling (another user's home), not plain ``~``."""
    return word.startswith("~") and word.partition("/")[0] != "~"


def _absolute(word: str, home: Optional[str]) -> Optional[Tuple[str, bool]]:
    """``(normalised absolute path, spelled_via_home)`` for a target word
    naming an absolute or home-relative path; None for anything else
    (relative paths, other variables)."""
    w = word.replace("\\", "/") if word.startswith(("~", "$")) else word
    if w.startswith("~"):
        head, sep, rest = w.partition("/")
        if head == "~":
            base = home or "/home/~"
        else:
            # G8: resolve ~user to the real home when passwd knows it; the
            # /home/<user> fallback is a classification guess only (the target
            # is marked unresolved in _resolve_word, never handed over).
            base = _user_home(head[1:]) or ("/home/" + head[1:])
        return posixpath.normpath(base + "/" + rest), True
    m = _HOME_VAR.match(w)
    if m:
        rest = w[m.end():]
        if rest and not rest.startswith("/"):
            return None  # $HOMEX, ${HOME}foo — not the home dir
        return posixpath.normpath((home or "/home/~") + "/" + rest), True
    if w.startswith("/"):
        # G11: /proc/self/root/<x> names the real /<x>.
        return posixpath.normpath(_PROC_ROOT.sub("", w) or "/"), False
    return None


def _is_wildcard_name(name: str) -> bool:
    """A name that matches (nearly) every entry: ``*``, ``.*``, ``*.*``."""
    return bool(name) and _GLOB_CHARS.search(name) is not None and \
        re.fullmatch(r"[*?.\[\]]+", name) is not None


def classify_target(word: str, home: Optional[str] = None) -> Optional[str]:
    """HARD, ``"home_deep"`` (a deeper path under a home directory) or None
    (not protected). ``home`` defaults to ``$HOME``."""
    home_dir = _home_dir(home)
    resolved = _absolute(word, home_dir)
    if resolved is None:
        return None
    path, _via_home = resolved
    comps = [c for c in path.split("/") if c]
    if not comps:
        return HARD  # `/`, `/.`, `/..`
    first = comps[0].lower()
    if first in SYSTEM_DIRS:
        return HARD
    if _GLOB_CHARS.search(comps[0]):
        return HARD  # `/h*`, `/*` — may expand to anything at the root
    homes = []
    if first in HOME_PARENTS:
        if len(comps) <= 2:
            return HARD  # /home, /home/*, /home/<user>
        homes.append(comps[:2])
    if home_dir:
        hc = [c for c in home_dir.split("/") if c]
        if hc and comps[:len(hc)] == hc:
            homes.append(hc)
    for hc in homes:
        below = comps[len(hc):]
        if not below:
            return HARD
        if len(below) == 1 and _is_wildcard_name(below[0]):
            return HARD  # ~/*, ~/.*, /home/u/*
        for c in below:
            # A dot-matching wildcard in ANY position (``~/.*/tmp``,
            # ``~/.*/*``) expands to ``..`` too, so the glob can climb out
            # of the user's home (``/home/u/../tmp`` = ``/home/tmp``, and
            # ``~/.*/*`` reaches every user's home) — never confirmable
            # (review R2 rmguard R-1; a plain ``*`` cannot match ``..``).
            if _is_wildcard_name(c) and "." in c:
                return HARD
    if homes:
        return "home_deep"
    if home_dir and home_dir.startswith(path.rstrip("/") + "/"):
        return HARD  # an ancestor of the real home dir (e.g. /Users)
    return None


def _rm_operands(args: List[str]) -> Tuple[bool, List[str]]:
    """``(recursive, targets)`` of an rm argument list (GNU rm permutes:
    options may follow operands, until ``--``)."""
    recursive = False
    targets: List[str] = []
    opts_done = False
    for a in args:
        if not opts_done and a == "--":
            opts_done = True
            continue
        if not opts_done and a.startswith("--"):
            if a in ("--recursive",) or a.startswith("--recursive="):
                recursive = True
            continue
        if not opts_done and a.startswith("-") and len(a) > 1:
            if "r" in a[1:] or "R" in a[1:]:
                recursive = True
            continue
        targets.append(a)
    return recursive, targets


def _rm_force(args: List[str]) -> bool:
    """True when an rm argument list carries ``-f`` / ``--force`` (GNU rm
    permutes options until ``--``). Only the pipe-fed branch needs it."""
    opts_done = False
    for a in args:
        if not opts_done and a == "--":
            opts_done = True
            continue
        if not opts_done and a == "--force":
            return True
        if not opts_done and a.startswith("--"):
            continue
        if not opts_done and a.startswith("-") and len(a) > 1 and "f" in a[1:]:
            return True
    return False


def _xargs_replace(tokens: List[str]) -> bool:
    """True when the segment runs ``xargs -I{}`` / ``-i`` / ``--replace`` —
    the rm operand is a placeholder the pipe's lines substitute, so the
    targets come from the pipe even though an operand token is present."""
    for k, t in enumerate(tokens):
        if bcw.command_basename(t) != "xargs":
            continue
        for o in tokens[k + 1:]:
            if o == "--":
                break
            if o in ("-I", "-i", "--replace") or o.startswith(("-I", "-i", "--replace=")):
                return True
            if not o.startswith("-"):
                break  # reached the wrapped command
        return False
    return False


#: ``if``/``elif``/``while``/``until`` open a CONDITION that is itself a
#: command (FINAL G7). The guard peels them so an ``rm`` used as a condition is
#: judged. This is the GUARD's peel only — the shared walker's
#: ``LEADING_COMPOUND_KEYWORDS`` (wait/kill guards) is deliberately untouched.
_CONDITION_KEYWORDS = frozenset({"if", "elif", "while", "until"})


def _guard_peel(tokens: List[str]) -> Optional[Tuple[List[str], str]]:
    """:func:`bcw.peel_to_command` plus the condition keywords (G7): the
    condition of an ``if``/``while``/``until`` is a command, so an ``rm`` (or a
    ``cd``, or a function call) there is judged like any other segment."""
    toks = list(tokens)
    while toks and bcw.command_basename(toks[0]) in _CONDITION_KEYWORDS:
        toks = toks[1:]
    return bcw.peel_to_command(toks)


def _brace_expand(word: str) -> List[str]:
    """Bash comma brace-expansion of *word* (FINAL G5): ``/{etc,usr}`` ->
    ``/etc``, ``/usr``; ``~/{,x}`` -> ``~/``, ``~/x``. Each alternative is a
    separate target, so any protected expansion is classified on its own.
    ``${…}`` parameter expansions are left alone; a brace with no top-level
    comma is literal; an unterminated / over-large expansion falls back to the
    word as written (indeterminable, never a guess)."""
    n = len(word)
    i = 0
    while i < n:
        if word[i] == "{" and (i == 0 or word[i - 1] != "$"):
            depth = 1
            j = i + 1
            commas: List[int] = []
            while j < n and depth > 0:
                c = word[j]
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        break
                elif c == "," and depth == 1:
                    commas.append(j)
                j += 1
            if depth != 0:
                return [word]  # unterminated brace: cannot expand
            if commas:
                prefix, suffix = word[:i], word[j + 1:]
                alts: List[str] = []
                start = i + 1
                for cpos in commas + [j]:
                    alts.append(word[start:cpos])
                    start = cpos + 1
                out: List[str] = []
                for alt in alts:
                    out.extend(_brace_expand(prefix + alt + suffix))
                    if len(out) > 64:
                        return [word]
                return out
            i = j + 1  # a literal {…} with no comma: skip past it
        else:
            i += 1
    return [word]


#: A shell redirection operator token (``<``, ``<<``, ``<<<``, ``>``, ``>>``,
#: ``2>``, ``&>``, ``>&2``, ``<>``, …). FINAL G12: these are not rm operands.
_REDIR_OP = re.compile(r"^(?:[0-9]*(?:<{1,3}|>{1,2}|<>)|&>|>&[0-9]*)$")
#: A redirection with its target GLUED on (``2>/dev/null``, ``>log``, ``<<<~``).
_REDIR_GLUED = re.compile(
    r"^(?P<op>[0-9]*(?:<{1,3}|>{1,2}|<>)|&>|>&[0-9]*)(?P<tgt>.+)$")


def _rm_args_and_stdin(args: List[str]) -> Tuple[List[str],
                                                Optional[Tuple[str, str]]]:
    """``(operands, (stdin_op, stdin_word))``: the rm argument list with
    redirection operators and their target words removed (G12 — a redirect is
    not an operand), plus the operator and word feeding STDIN (``< file``,
    ``<<< word``, ``<< EOF``) when present, which an ``xargs``-wrapped rm reads
    as its targets (G3). Handles both separated (``> log``) and glued
    (``2>/dev/null``) redirections."""
    operands: List[str] = []
    stdin: Optional[Tuple[str, str]] = None
    i = 0
    while i < len(args):
        a = args[i]
        if _REDIR_OP.fullmatch(a):
            tgt = args[i + 1] if i + 1 < len(args) else None
            # an input redirect (no '>' in the operator) feeds stdin
            if ">" not in a and tgt is not None:
                stdin = (a, tgt)
            i += 2
            continue
        mg = _REDIR_GLUED.match(a)
        if mg:
            op, tgt = mg.group("op"), mg.group("tgt")
            if ">" not in op:
                stdin = (op, tgt)
            i += 1
            continue
        operands.append(a)
        i += 1
    return operands, stdin


def _xargs_argfile(tokens: List[str]) -> Optional[str]:
    """The ``-a FILE`` / ``--arg-file FILE`` value of an ``xargs`` wrapper, else
    None (G3): the rm targets then come from that file, indeterminable here."""
    for k, t in enumerate(tokens):
        if bcw.command_basename(t) != "xargs":
            continue
        rest = tokens[k + 1:]
        for m, o in enumerate(rest):
            if o == "--":
                break
            if o in ("-a", "--arg-file") and m + 1 < len(rest):
                return rest[m + 1]
            if o.startswith("--arg-file="):
                return o.split("=", 1)[1]
            if o.startswith("-a") and len(o) > 2:
                return o[2:]
            if not o.startswith("-"):
                break  # reached the wrapped command
        return None
    return None


def _target_tainted(word: str, had_pos: bool, tainted: Optional[set],
                    home_written: bool, pos_tainted: bool) -> bool:
    """FINAL G4: True when *word*'s value is not a single clean literal the
    hand-off can vouch for — it references a multi-writer / non-clean variable,
    or it is home-derived while the command writes ``HOME``, or it is a
    positional while the body rebinds the positionals (``set --``)."""
    if had_pos and pos_tainted:
        return True
    if home_written and (word.startswith("~") or _HOME_VAR.match(word)):
        return True
    if tainted:
        for m in _VAR_REF.finditer(word):
            if m.group(2) in tainted:
                return True
    return False


def _expand_positional(word: str, posmap: dict) -> Tuple[str, bool]:
    """``(word with the call's positional arguments substituted, had_ref)``.
    An unbound parameter is left AS WRITTEN (indeterminable, never a guess)."""
    had = False

    def sub(m: "re.Match[str]") -> str:
        nonlocal had
        had = True
        return posmap.get(m.group(2), m.group(0))

    return _POS_REF.sub(sub, word), had


def _posmap(args: List[str]) -> dict:
    """The positional bindings of a function call: ``$1..$n`` and ``$@`` /
    ``$*`` (the whole argument list, space-joined)."""
    m = {str(i + 1): a for i, a in enumerate(args)}
    m["@"] = " ".join(args)
    m["*"] = " ".join(args)
    return m


def _echo_printf_words(args: List[str], verb: str) -> List[str]:
    """The literal words an ``echo`` / ``printf`` producer prints — these ARE
    the targets a pipe-fed rm deletes. printf's ``\\n`` / ``\\t`` escapes and
    ``%s``-style format specifiers are removed; echo prints its operands."""
    i = 0
    while i < len(args) and args[i].startswith("-") and args[i] != "-":
        i += 1
    words: List[str] = []
    for op in args[i:]:
        s = op
        if verb == "printf":
            s = s.replace("\\n", " ").replace("\\t", " ")
            s = re.sub(r"%[-+ #0]*[\d.*]*[sdqfxXobeEgGaAcsp%]", " ", s)
        words.extend(s.split())
    return words


def _is_system_or_root(word: str, home: Optional[str]) -> bool:
    """True when a resolved path is ``/``, a system directory, or a
    home-PARENT root (``/home``) — so a listing of its CONTENTS is a delete
    of system / every-home paths (never-delete), not a home-deep confirm."""
    resolved = _absolute(word, _home_dir(home))
    if resolved is None:
        return False
    comps = [c for c in resolved[0].split("/") if c]
    if not comps:
        return True  # /
    first = comps[0].lower()
    if first in SYSTEM_DIRS:
        return True
    if first in HOME_PARENTS and len(comps) <= 1:
        return True  # /home itself: its contents are every user's home
    return False


def _find_maxdepth0(toks: List[str]) -> bool:
    """True when a ``find`` carries ``-maxdepth 0`` — it then prints the
    starting points THEMSELVES, so its argument is the deleted target (G10)."""
    for i, t in enumerate(toks):
        if t == "-maxdepth" and i + 1 < len(toks) and toks[i + 1] == "0":
            return True
    return False


def _pipe_rm_findings(producer: Tuple[str, ...], home: Optional[str],
                      varmap: Optional[dict]) -> List[Finding]:
    """Judge a pipe-fed rm whose operands come from the producer segment.
    HARD only when the producer's literal words positively name a protected
    root; otherwise the list is indeterminable -> confirm-once, no hand-off
    (never allowed, never HARD by guessing)."""
    peeled = _guard_peel(list(producer))
    if peeled is None:
        return [Finding(CONFIRM, PIPE_TARGET, True)]
    toks, _via = peeled
    verb = bcw.command_basename(toks[0])
    if verb.endswith(".exe"):
        verb = verb[:-4]
    if verb in ("echo", "printf"):
        hard: List[str] = []
        for w in _echo_printf_words(toks[1:], verb):
            word, shown, _placed, _fc, unresolved = _resolve_word(
                w, home, None, varmap)
            if unresolved:
                continue  # indeterminable word: falls through to confirm
            if classify_target(word, home) == HARD:
                hard.append(shown)
        if hard:
            return [Finding(HARD, t, True) for t in hard]
        return [Finding(CONFIRM, PIPE_TARGET, True)]
    # G10: a producer that NAMES the target itself — ``realpath`` / ``readlink``
    # canonicalise their argument, and ``find … -maxdepth 0`` prints the starting
    # points themselves. The argument IS the deleted path, so a HARD argument
    # makes the whole command never-delete (not a mere confirm).
    if verb in ("realpath", "readlink") or (verb == "find" and _find_maxdepth0(toks)):
        if verb in ("realpath", "readlink"):
            paths = [a for a in toks[1:] if not a.startswith("-")]
        else:
            paths = []
            for a in toks[1:]:
                if a.startswith("-") or a in ("!", "(", ")"):
                    break
                paths.append(a)
        hard = []
        for a in paths:
            word, shown, _placed, _fc, unresolved = _resolve_word(
                a, home, None, varmap)
            if unresolved:
                continue
            if classify_target(word, home) == HARD:
                hard.append(shown)
        if hard:
            return [Finding(HARD, t, True) for t in hard]
        return [Finding(CONFIRM, PIPE_TARGET, True)]
    # A listing producer (ls, dir, ...): its argument names the PARENT of the
    # deleted entries. System / root contents are never-delete; home contents
    # are a home-deep confirm; anything else is an indeterminable confirm.
    for a in toks[1:]:
        if a.startswith("-"):
            continue
        word, shown, _placed, _fc, unresolved = _resolve_word(
            a, home, None, varmap)
        if unresolved:
            continue
        if classify_target(word, home) == HARD and _is_system_or_root(word, home):
            return [Finding(HARD, shown, True)]
    return [Finding(CONFIRM, PIPE_TARGET, True)]


def _segment_findings(tokens: List[str], home: Optional[str],
                      cwd: Optional[str] = None,
                      varmap: Optional[dict] = None,
                      cwd_proven: bool = True,
                      loop_vars: Optional[dict] = None,
                      cd_seen: bool = False,
                      posmap: Optional[dict] = None,
                      piped_from: Tuple[str, ...] = (),
                      tainted: Optional[set] = None,
                      home_written: bool = False,
                      pos_tainted: bool = False) -> List[Finding]:
    peeled = _guard_peel(list(tokens))
    if peeled is None:
        return []
    toks, _via = peeled
    verb = bcw.command_basename(toks[0])
    if verb.endswith(".exe"):
        verb = verb[:-4]
    if verb != "rm":
        return []
    # G12: a redirection is not an rm operand; capture the stdin source (G3).
    arg_words, stdin = _rm_args_and_stdin(toks[1:])
    recursive, targets = _rm_operands(arg_words)
    force = recursive or _rm_force(arg_words)
    is_xargs = any(bcw.command_basename(t) == "xargs" for t in tokens)
    replace = _xargs_replace(tokens)
    if replace:
        targets = []  # the -I{} placeholder is substituted from the pipe
    # G3: an xargs-wrapped recursive/force rm fed by a pipe, a stdin redirect or
    # ``-a FILE`` appends the producer's lines to its explicit operands — judge
    # the producer ON TOP of the operand findings, never instead of them.
    producer: List[Finding] = []
    if force and is_xargs:
        if piped_from:
            producer = _pipe_rm_findings(piped_from, home, varmap)
        elif stdin is not None:
            op, word = stdin
            if op == "<<<":
                producer = _pipe_rm_findings(("echo", word), home, varmap)
            else:
                producer = [Finding(CONFIRM, PIPE_TARGET, True)]
        elif _xargs_argfile(tokens) is not None:
            producer = [Finding(CONFIRM, PIPE_TARGET, True)]
    out: List[Finding] = []
    home_dir = _home_dir(home)
    # Rule N: a command substitution (``$(…)`` / backticks) whose own text
    # names the home directory or a system path is never-delete. The bodies
    # are read from the JOINED operand text so a backtick pair split across
    # tokens (`` `echo $HOME` ``) is still seen whole.
    operand_text = " ".join(targets)
    for body in bcw.substitution_bodies([operand_text]):
        if _SUBST_DANGER.search(body) or (home_dir and home_dir in body):
            out.append(Finding(HARD, operand_text, True))
            break
    for t in targets:
        had_pos = False
        if posmap:
            t, had_pos = _expand_positional(t, posmap)
        # G4: a multi-writer / non-clean variable, a written HOME, or a rebound
        # positional makes the target indeterminable for the hand-off.
        t_tainted = _target_tainted(t, had_pos, tainted, home_written,
                                    pos_tainted)
        words = _loop_expansions(t, loop_vars or {})
        # G5: brace expansion turns one operand into several targets.
        expanded: List[str] = []
        for w in words:
            expanded.extend(_brace_expand(w))
        for target_word in expanded:
            # Rule N: a whole-dot relative target (``.`` / ``..``) after a
            # ``cd`` to a protected root deletes that root — never-delete.
            if posixpath.normpath(target_word) in _DOT_WHOLE \
                    and cwd and cwd != _UNKNOWN:
                dot_resolved = posixpath.normpath(cwd + "/" + target_word)
                if classify_target(dot_resolved, home) == HARD:
                    out.append(Finding(HARD if cwd_proven else CONFIRM,
                                       dot_resolved, True))
                    continue
            word, shown, placed, from_cwd, unresolved = _resolve_word(
                target_word, home, cwd, varmap)
            unresolved = unresolved or t_tainted
            # Rule N: a list-valued variable expansion (``L="$HOME /tmp";
            # rm -rf $L``) carries SEVERAL targets — classify EACH word, so
            # any home/system word makes the whole command never-delete.
            if (_VAR_REF.search(target_word) or had_pos) and word \
                    and len(word.split()) > 1:
                for part in word.split():
                    tier = classify_target(part, home)
                    if tier == HARD:
                        out.append(Finding(HARD, part, True))
                    elif (tier == "home_deep" or tier is None) \
                            and (recursive or _GLOB_CHARS.search(part)):
                        out.append(Finding(
                            CONFIRM, part,
                            unresolved or cd_seen
                            or not _handoff_eligible(part)))
                continue
            # G11: the scratch root ITSELF (/tmp) is confirm-once, no hand-off;
            # a path UNDER it stays free.
            if posixpath.normpath(word) in SCRATCH_ROOTS \
                    and (recursive or _GLOB_CHARS.search(word)):
                out.append(Finding(CONFIRM, shown, True))
                continue
            tier = classify_target(word, home)
            # Rule H: the hand-off is a POSITIVE decision — only a resolved
            # literal path with no ``cd``/``pushd`` before the delete earns it.
            no_handoff = unresolved or cd_seen or not _handoff_eligible(word)
            if tier == HARD and from_cwd and not cwd_proven:
                # The cwd this relative target was resolved against sits at a
                # walk depth where the walker may have flattened two sibling
                # ``bash -c`` bodies into one chain — the resolution is not
                # proven beyond doubt, so it is confirm-once, never a hard
                # block on an ordinary relative delete (owner ruling, R-2).
                out.append(Finding(CONFIRM, shown, no_handoff))
            elif tier == HARD:
                out.append(Finding(HARD, shown, unresolved))
            elif tier == "home_deep" and (recursive
                                          or _GLOB_CHARS.search(word)
                                          or _GLOB_CHARS.search(target_word)):
                out.append(Finding(CONFIRM, shown, no_handoff))
            elif tier is None and (not placed or _VAR_REF.search(t)
                                   or had_pos) \
                    and (recursive or _GLOB_CHARS.search(word)):
                # A delete the guard cannot place never slips through silently.
                # A variable indirection stays confirm-once even when its value
                # resolves outside a protected root; a loop variable is judged
                # against EVERY listed value above. An unresolved variable is
                # marked so the refusal cannot hand the user a command.
                out.append(Finding(CONFIRM, shown, no_handoff))
    return producer + out


#: A ``$NAME`` / ``${NAME}`` reference in a target word.
_VAR_REF = re.compile(r"\$(\{)?([A-Za-z_]\w*)(?(1)\})")


def _loop_expansions(word: str, loop_vars: dict) -> List[str]:
    """*word* expanded for every value of each ``for`` variable it uses.

    A dangerous value therefore cannot hide behind a benign first value. A
    pathological product of nested loop lists falls back to the unresolved
    word, whose confirm refusal carries no user command.
    """
    words = [word]
    for name, values in loop_vars.items():
        expanded: List[str] = []
        for current in words:
            if not any(m.group(2) == name for m in _VAR_REF.finditer(current)):
                expanded.append(current)
                continue
            for value in values:
                expanded.append(_VAR_REF.sub(
                    lambda m, v=value, n=name: v if m.group(2) == n else m.group(0),
                    current))
        words = expanded
        if len(words) > 64:
            return [word]
    return words


def _has_unresolved_var(word: str) -> bool:
    """True for a variable reference other than the directly-resolved HOME."""
    return any(m.group(2) != "HOME" for m in _VAR_REF.finditer(word))


def _handoff_eligible(word: str) -> bool:
    """Rule H: True only when *word* (the effective target after the simple
    assignments the guard tracks are expanded) is a RESOLVED LITERAL path the
    guard can vouch for, so a confirm refusal may hand the user the command.

    Eligible: an absolute path, ``~/…``, or a relative path naming a place
    from the current directory (``build``, ``build/dist``, ``./node_modules``).
    Ineligible: anything carrying ``$``, a backtick, ``${`` or a glob
    metacharacter; a ``~`` anywhere but the leading home prefix; and ``.``,
    ``..``, ``./``, ``../`` or any ``../…`` climb as a whole target — their
    meaning depends on the current directory, so they are never handed over.
    """
    if not word or _HANDOFF_META.search(word):
        return False
    if "~" in word and not word.startswith("~/"):
        return False  # a tilde that is not the leading home prefix
    if word.startswith("/"):
        return True
    normal = posixpath.normpath(word)
    if normal in _DOT_WHOLE or normal.startswith("../"):
        return False
    return True


def _expand_vars(word: str, varmap: dict) -> Optional[str]:
    """*word* with every ``$VAR`` the command itself assigned expanded.
    ``None`` when a reference stays unresolvable (never guess a value)."""
    def sub(m: "re.Match[str]") -> str:
        return varmap.get(m.group(2), "\0")
    expanded = _VAR_REF.sub(sub, word)
    return None if "\0" in expanded or "$" in expanded else expanded


def _resolve_word(t: str, home: Optional[str], cwd: Optional[str],
                  varmap: Optional[dict]) -> Tuple[str, str, bool, bool, bool]:
    """``(effective word, target as shown, placed, from_cwd, unresolved)``.

    ``placed`` is True when the word is determinable: ``$VAR`` references
    assigned earlier in the SAME command expanded, and a relative word
    resolved against the cwd a ``cd`` in the same command established.
    ``from_cwd`` is True only for that last case — the one resolution the
    caller may need to distrust (see :func:`_segment_findings`). An
    indeterminable word (unresolved ``$VAR``, or relative with no known
    cwd) is returned AS WRITTEN with ``placed=False``, so the caller can
    confirm-once instead of allowing silently; it is never resolved to a
    guess and never hard-blocked. ``unresolved`` separately records a
    variable or home marker that remains unresolved after path placement,
    which suppresses the user hand-off.
    """
    real_home = _home_dir(home)
    word = _expand_vars(t, varmap) if (varmap and "$" in t) else t
    if word is None:
        return t, t, False, False, True
    abs_word = _absolute(word, real_home)
    if abs_word is not None:
        unresolved = _has_unresolved_var(abs_word[0]) or (
            real_home is None and (word.startswith("~") or bool(_HOME_VAR.match(word))))
        if _is_user_tilde(word):
            # G8: another user's home is never a literal the hand-off can vouch
            # for, and the refusal must not show an assumed /home/<name> path.
            return abs_word[0], word, True, False, True
        return abs_word[0], abs_word[0], True, False, unresolved
    if not word.startswith("/") and word not in (".", ".."):
        unresolved = _has_unresolved_var(word)
        if cwd:
            resolved = posixpath.normpath(cwd + "/" + word)
            return resolved, resolved, True, True, unresolved
        return word, t, False, False, unresolved
    return word, t, word.startswith("/"), False, _has_unresolved_var(word)


#: ``cd``-like builtins whose argument can move the shell's cwd. A cd the
#: command cannot resolve (``cd $D`` with unknown ``$D``, ``cd -``) marks
#: the cwd UNKNOWN, so later relative deletes confirm instead of resolving
#: against a directory that may no longer be right.
_CD_UNKNOWN_ARGS = frozenset({"-", "~-", "+", "^"})


def _cd_target(toks: List[str], home: Optional[str],
               varmap: Optional[dict]) -> Optional[Optional[str]]:
    """The cwd after a ``cd`` segment: an absolute path, ``None``-meaning-
    home (``cd`` with no argument), or ``None``-meaning-unknown (the
    sentinel :data:`_UNKNOWN` for a target that cannot be resolved)."""
    args = [a for a in toks[1:] if not a.startswith("-")]
    if not args:
        return home_dir if (home_dir := _home_dir(home)) else _UNKNOWN
    word = _expand_vars(args[0], varmap) if (varmap and "$" in args[0]) \
        else args[0]
    if word is None or word in _CD_UNKNOWN_ARGS:
        return _UNKNOWN
    # G12: resolve against the REAL home, not the raw ``home`` argument (which
    # may be None), so a ``cd ~`` never places the cwd at the literal /home/~.
    resolved = _absolute(word, _home_dir(home))
    if resolved is not None:
        return resolved[0]
    return _UNKNOWN  # a relative cd target: the cwd is real but unknowable


_UNKNOWN = "\0unknown-cwd\0"


def _seg_words(seg: "bcw.ChainSegment") -> List[str]:
    """A body segment's words: its tokens, or its re-joined assignment when
    it is an assignment-ONLY statement (``x=5`` emits empty tokens)."""
    return list(seg.tokens) if seg.tokens else list(seg.assignments)


def _trim_paren(tokens: List[str], depth: int) -> Tuple[List[str], int]:
    """Trim a subshell-bodied function's tokens at the ``)`` that closes the
    body (mirrors the walker's subshell layout); returns the kept tokens and
    the remaining paren depth."""
    trimmed: List[str] = []
    for tok in tokens:
        if depth == 0:
            break
        opens = tok.count("(")
        closes = tok.count(")")
        if closes == 0 or depth + opens - closes > 0:
            trimmed.append(tok)
            depth += opens - closes
        else:
            keep: List[str] = []
            d = depth
            for ch in tok:
                if ch == "(":
                    d += 1
                elif ch == ")":
                    d -= 1
                    if d == 0:
                        break
                keep.append(ch)
            if keep:
                trimmed.append("".join(keep))
            depth = 0
    return trimmed, depth


def _looks_like_def(seg: "bcw.ChainSegment") -> bool:
    """Cheap pre-filter so :func:`_collect_functions` does not run the
    header regexes on every segment of a huge rm chain."""
    ht = seg.tokens
    if not ht:
        return False
    return ht[0] == "function" or "()" in ht[0] \
        or (len(ht) >= 2 and ht[1] == "()")


def _fn_body(segs: List["bcw.ChainSegment"], i: int):
    """``(name, body_segments, end_index)`` when segment *i* opens a function
    definition, else None. ``end_index`` is the last segment of the definition
    (the ``}`` closer, or the subshell segment that closes the body) so the
    caller can suppress the whole span — a definition runs nothing by itself;
    its rm is judged at the CALL. The body is re-walked from its re-quoted
    command text, so a ``bash -c`` / ``eval`` / substitution inside the body is
    walked exactly as the top-level command is (one home:
    :func:`bcw.walk_segments`)."""
    ht = segs[i].tokens
    hdr = bcw.function_header(ht)
    if hdr is None:
        return None
    name, hlen = hdr
    subshell = ht[hlen - 1].endswith("(")
    tail = ht[hlen:]
    d = segs[i].depth
    n = len(segs)
    parts: List[List[str]] = []
    if not subshell:
        # G1: count ``{`` / ``}`` as TOKENS (as bash_command_walk does), not
        # characters — a ``${1}`` in the body must not raise the brace count.
        brace = 1 + tail.count("{")
        if tail:
            parts.append(tail)
        closer = None
        for j in range(i + 1, n):
            if segs[j].depth != d:
                continue
            tj = segs[j].tokens
            if tj and tj[0] == "}":
                brace -= 1
                if brace == 0:
                    closer = j
                    break
            brace += tj.count("{")
        if closer is None:
            return None  # unterminated body: _collect_functions fails closed
        for j in range(i + 1, closer):
            if segs[j].depth == d:
                w = _seg_words(segs[j])
                if w:
                    parts.append(w)
        end = closer
    else:
        depth = 1
        tt, depth = _trim_paren(tail, depth)
        if tt:
            parts.append(tt)
        end = i
        if depth != 0:
            closer = None
            for j in range(i + 1, n):
                if segs[j].depth != d:
                    continue
                tj, depth = _trim_paren(segs[j].tokens, depth)
                if tj:
                    parts.append(tj)
                if depth == 0:
                    closer = j
                    break
            if closer is None:
                return None
            end = closer
    text = "; ".join(" ".join(shlex.quote(w) for w in p) for p in parts if p)
    body = bcw.walk_segments(text, _with_substitutions=True,
                             _with_assignments=True) if text.strip() else []
    return name, body, end


def _refs_name(tok: str, name: str) -> bool:
    """True when *tok* mentions the function *name* as a word: a bare call, an
    indirect ``$name`` / ``${name}``, or an assignment value (``g=f``)."""
    if tok == name or tok in ("$" + name, "${" + name + "}"):
        return True
    if "=" in tok and tok.split("=", 1)[1] == name:
        return True
    return False


def _has_unjudged_reference(segs: List["bcw.ChainSegment"], name: str,
                            all_spans: set) -> bool:
    """FINAL G2: True when the function *name* is referenced OUTSIDE every
    function definition span in a way the walk does not judge as a direct call
    — an indirect ``$g``, a ``trap`` handler, an assignment ``g=f``. Then the
    body must ALSO be judged in place (unbound parameters -> confirm, no
    hand-off), not only at its direct calls. A reference INSIDE another
    function's body is excluded: it is judged when THAT function is called."""
    for idx, seg in enumerate(segs):
        if idx in all_spans:
            continue
        peeled = _guard_peel(list(seg.tokens)) if seg.tokens else None
        verb = ""
        if peeled:
            verb = bcw.command_basename(peeled[0][0])
            if verb.endswith(".exe"):
                verb = verb[:-4]
        direct = (verb == name)
        words = list(seg.tokens) if seg.tokens else list(seg.assignments)
        for t in words:
            if _refs_name(t, name) and not direct:
                return True
    return False


def _unterminated_def_has_rm(segs: List["bcw.ChainSegment"], i: int) -> bool:
    """FINAL G1 fail-closed: a recognised function header whose body never
    closes, but whose header tail / following same-depth segments run an rm."""
    hdr = bcw.function_header(segs[i].tokens)
    if hdr is None:
        return False
    _name, hlen = hdr
    d = segs[i].depth
    cand = [segs[i].tokens[hlen:]]
    for j in range(i + 1, len(segs)):
        if segs[j].depth == d:
            cand.append(segs[j].tokens)
    for toks in cand:
        p = _guard_peel(list(toks))
        if p:
            verb = bcw.command_basename(p[0][0])
            if verb.endswith(".exe"):
                verb = verb[:-4]
            if verb == "rm":
                return True
    return False


def _collect_functions(segs: List["bcw.ChainSegment"]):
    """``(funcs, suppressed, inplace, failclosed)``: name -> body segments for
    every function definition the walk exposes; the definition-span indices to
    suppress (a definition alone runs nothing); the names whose body must ALSO
    be judged in place because a reference is not a judged direct call (G2);
    and fail-closed confirm findings for unterminated rm-bearing bodies (G1).
    A definition nested inside another body is registered when that body is
    re-walked at the call (see :func:`_judge_segments`)."""
    funcs: dict = {}
    suppressed: set = set()
    inplace: List[str] = []
    failclosed: List[Finding] = []
    defs: List[Tuple[str, list, int, int]] = []
    all_spans: set = set()
    for i, seg in enumerate(segs):
        if not _looks_like_def(seg):
            continue
        r = _fn_body(segs, i)
        if r is not None:
            name, body, end = r
            defs.append((name, body, i, end))
            all_spans.update(range(i, end + 1))
        elif _unterminated_def_has_rm(segs, i):
            failclosed.append(Finding(CONFIRM, UNTERMINATED_DEF_TARGET, True))
    for name, body, i, end in defs:
        funcs[name] = body
        suppressed.update(range(i, end + 1))
        if _has_unjudged_reference(segs, name, all_spans):
            inplace.append(name)
    return funcs, suppressed, inplace, failclosed


def _segs_have_rm(segs: List["bcw.ChainSegment"],
                  funcs: Optional[dict] = None) -> bool:
    """True when a body runs an rm directly OR calls a defined function (which
    may itself run an rm) — used past the nesting budget, where the safe
    outcome is confirm-once rather than a silent allow."""
    for s in segs:
        p = _guard_peel(list(s.tokens))
        if p:
            verb = bcw.command_basename(p[0][0])
            if verb.endswith(".exe"):
                verb = verb[:-4]
            if verb == "rm" or (funcs and verb in funcs):
                return True
    return False


def _written_names(segs: List["bcw.ChainSegment"], funcs: dict,
                   depth: int) -> set:
    """The variable NAMES a body assigns (G4): plain / keyword-prefixed
    assignments, ``export``/``readonly``/``local``/``declare``/``read``, and the
    names a called function writes (bounded). Used to taint a caller's variable
    when an intervening call may reassign it."""
    names: set = set()
    if depth > bcw.MAX_NESTING_DEPTH:
        return names
    for seg in segs:
        if not seg.tokens:
            for a in seg.assignments:
                n, eq, _v = a.partition("=")
                if eq and n.isidentifier():
                    names.add(n)
            continue
        core = bcw.command_words(list(seg.tokens))
        assigns, _rest = bcw.split_assignment_prefix(core)
        for a in assigns:
            n, eq, _v = a.partition("=")
            if eq and n.isidentifier():
                names.add(n)
        peeled = _guard_peel(list(seg.tokens))
        if not peeled:
            continue
        toks, _via = peeled
        verb = bcw.command_basename(toks[0])
        if verb.endswith(".exe"):
            verb = verb[:-4]
        if verb in ("export", "readonly", "declare", "typeset", "local",
                    "mapfile", "readarray"):
            for a in toks[1:]:
                if a.startswith("-"):
                    continue
                n, eq, _v = a.partition("=")
                if eq and n.isidentifier():
                    names.add(n)
        elif verb == "read":
            for a in toks[1:]:
                if not a.startswith("-") and a.isidentifier():
                    names.add(a)
        elif verb in funcs:
            names |= _written_names(funcs[verb], funcs, depth + 1)
    return names


def _analyze_writers(segs: List["bcw.ChainSegment"], funcs: dict):
    """``(tainted, home_written, pos_tainted)`` (FINAL G4). A variable is
    hand-off-eligible only when it has exactly ONE writer and that writer is a
    clean depth-0 assignment-only statement separated by ``;``/newline. Any
    other writer — a second assignment, a conditional ``&&``/``||`` one, a
    keyword/env prefix, a subshell, ``export``/``readonly``/``read``/``printf
    -v``/``unset``/``mapfile``/``getopts``, or an intervening call that writes
    it — taints it. A write to ``HOME`` taints home-derived targets; ``set --``
    taints the positionals. ``local``/``declare``/``typeset`` are the body-local
    bindings the guard already resolves, so a single one stays clean."""
    writers: dict = {}
    home_written = False
    pos_tainted = False

    def add(name: str, clean: bool) -> None:
        nonlocal home_written
        writers.setdefault(name, []).append(clean)
        if name == "HOME":
            home_written = True

    for seg in segs:
        if not seg.tokens:
            clean = (seg.depth == 0 and seg.op in ("", ";"))
            for a in seg.assignments:
                n, eq, _v = a.partition("=")
                if eq and n.isidentifier():
                    add(n, clean)
            continue
        core = bcw.command_words(list(seg.tokens))
        assigns, _rest = bcw.split_assignment_prefix(core)
        for a in assigns:
            n, eq, _v = a.partition("=")
            if eq and n.isidentifier():
                add(n, False)  # keyword / env / paren prefix: not clean
        peeled = _guard_peel(list(seg.tokens))
        if not peeled:
            continue
        toks, _via = peeled
        verb = bcw.command_basename(toks[0])
        if verb.endswith(".exe"):
            verb = verb[:-4]
        if verb in ("local", "declare", "typeset"):
            for a in toks[1:]:
                if a.startswith("-"):
                    continue
                n, eq, _v = a.partition("=")
                if eq and n.isidentifier():
                    add(n, True)  # body-local binding the guard resolves
        elif verb in ("export", "readonly"):
            for a in toks[1:]:
                if a.startswith("-"):
                    continue
                n, eq, _v = a.partition("=")
                if eq and n.isidentifier():
                    add(n, False)
        elif verb == "read":
            for a in toks[1:]:
                if not a.startswith("-") and a.isidentifier():
                    add(a, False)
        elif verb == "printf":
            for k, a in enumerate(toks):
                if a == "-v" and k + 1 < len(toks) and toks[k + 1].isidentifier():
                    add(toks[k + 1], False)
        elif verb == "unset":
            for a in toks[1:]:
                if not a.startswith("-") and a.isidentifier():
                    add(a, False)
        elif verb in ("mapfile", "readarray"):
            for a in toks[1:]:
                if not a.startswith("-") and a.isidentifier():
                    add(a, False)
        elif verb == "getopts":
            if len(toks) >= 3 and toks[2].isidentifier():
                add(toks[2], False)
        elif verb == "set":
            if "--" in toks[1:]:
                pos_tainted = True
        elif verb in funcs:
            for nm in _written_names(funcs[verb], funcs, 0):
                add(nm, False)
    tainted = {n for n, flags in writers.items()
               if len(flags) != 1 or not flags[0]}
    return tainted, home_written, pos_tainted


def _judge_segments(segs: List["bcw.ChainSegment"], home: Optional[str],
                    funcs: dict, posmap: Optional[dict] = None,
                    call_depth: int = 0, varmap0: Optional[dict] = None,
                    loop_vars0: Optional[dict] = None,
                    cwd0: Optional[str] = None,
                    cd_seen0: bool = False,
                    suppressed: Optional[set] = None,
                    inplace: Optional[List[str]] = None,
                    failclosed: Optional[List[Finding]] = None
                    ) -> Tuple[List[Finding], Optional[str], bool]:
    """The per-segment judgment loop (the body of the old :func:`scan`),
    reusable for a called function's body: it inherits the caller's varmap /
    cwd / for-loop context and binds the call's positional arguments. A call
    of a defined function is judged by recursing into its body (bounded by
    ``bcw.MAX_NESTING_DEPTH``). ``suppressed`` (top level only) holds the
    definition-span indices whose rm is judged at the call instead, so a
    definition that is never called runs nothing and is not judged. Returns
    ``(findings, cwd, cd_seen)`` so a called body's directory change reaches the
    caller (FINAL G6). ``inplace`` names bodies also judged in place (G2);
    ``failclosed`` carries unterminated-definition confirms (G1)."""
    out: List[Finding] = list(failclosed or [])
    varmap: dict = dict(varmap0 or {})
    loop_vars: dict = dict(loop_vars0 or {})
    cwd: Optional[str] = cwd0          # the established cwd, or _UNKNOWN
    cwd_depth: Optional[int] = None    # the walk depth it was set at
    cwd_pos: int = -1                  # last position seen at that depth
    cd_seen: bool = cd_seen0           # Rule H: a cd/pushd before the delete
    # G4: which variables / HOME / positionals the hand-off cannot vouch for.
    tainted, home_written, pos_tainted = _analyze_writers(segs, funcs)
    # G2: a definition reached through a reference the walk does not judge as a
    # direct call is ALSO judged in place, with unbound parameters (confirm, no
    # hand-off) — its rm cannot hide behind an indirect / trap / condition call.
    for name in (inplace or []):
        body = funcs.get(name)
        if body is None:
            continue
        if call_depth + 1 <= bcw.MAX_NESTING_DEPTH:
            bf, bs, bi, bfc = _collect_functions(body)
            lf = dict(funcs)
            lf.update(bf)
            sub, _scwd, _scd = _judge_segments(
                body, home, lf, posmap=None, call_depth=call_depth + 1,
                varmap0=varmap, loop_vars0=loop_vars, cwd0=cwd,
                cd_seen0=cd_seen, suppressed=bs, inplace=bi, failclosed=bfc)
            out.extend(sub)
        elif _segs_have_rm(body, funcs):
            out.append(Finding(CONFIRM, DEEP_CALL_TARGET, True))
    for idx, seg in enumerate(segs):
        if suppressed is not None and idx in suppressed:
            continue
        if cwd_depth is not None:
            if seg.depth < cwd_depth:
                # Left the sub-chain that cd'd: its cwd does not reach the
                # outer level (`bash -c 'cd /etc'; rm -rf build`).
                cwd, cwd_depth, cwd_pos = None, None, -1
            elif seg.depth == cwd_depth and seg.position == 0 and cwd_pos > 0:
                # A SIBLING sub-chain at the same depth restarts at
                # position 0: it inherits the OUTER cwd, not the previous
                # sibling's (`bash -c 'cd /etc'; bash -c 'rm -rf build'`).
                cwd, cwd_depth, cwd_pos = None, None, -1
            elif seg.depth == cwd_depth:
                cwd_pos = seg.position
        if not seg.tokens:
            # An assignment-ONLY statement persists for the rest of the
            # command (an env-prefix ``D=x rm …`` does not — the shell
            # expands ``$D`` before that assignment takes effect).
            for a in seg.assignments:
                name, eq, value = a.partition("=")
                if eq and name.isidentifier():
                    # HOME is known even though it is not assigned here. Keep
                    # ~ paths spelled that way for _absolute to resolve when
                    # the variable is used; an unknown variable makes the new
                    # assignment unresolved instead of leaving a stale value.
                    known = dict(varmap)
                    real_home = _home_dir(home)
                    if real_home:
                        known.setdefault("HOME", real_home)
                    expanded = _expand_vars(value, known) if "$" in value else value
                    if expanded is None:
                        varmap.pop(name, None)
                    else:
                        varmap[name] = expanded
            continue
        if (len(seg.tokens) >= 4 and seg.tokens[0] == "for"
                and seg.tokens[1].isidentifier() and seg.tokens[2] == "in"):
            # A for variable is multi-valued: _segment_findings judges the rm
            # target once per listed word, so ANY home/system value is HARD.
            loop_vars[seg.tokens[1]] = tuple(seg.tokens[3:])
            varmap.pop(seg.tokens[1], None)
            continue
        peeled = _guard_peel(list(seg.tokens))
        if peeled is not None:
            toks, _via = peeled
            verb = bcw.command_basename(toks[0])
            if verb.endswith(".exe"):
                verb = verb[:-4]
            if verb in ("cd", "pushd", "popd"):
                # Rule H / G6: a cd/pushd/popd anywhere before the delete means
                # no target of a later rm is handed over (its place depends on
                # a directory change the hand-off cannot vouch for).
                cd_seen = True
                if verb == "popd":
                    cwd = None  # popd returns to an unknowable previous dir
                else:
                    cwd = _cd_target(toks, home, varmap)
                    if cwd == _UNKNOWN:
                        cwd = None  # a cd the command cannot resolve: unknowable
                cwd_depth = seg.depth
                cwd_pos = seg.position
                continue
            if verb == "trap":
                # G7: the trap handler is a command string run on the signal —
                # walk it so an rm inside it is judged. ``trap - …`` resets and
                # ``trap`` alone lists: neither runs a command.
                if len(toks) >= 2 and toks[1] not in ("-", "") \
                        and call_depth + 1 <= bcw.MAX_NESTING_DEPTH:
                    hsegs = bcw.walk_segments(
                        toks[1], _with_substitutions=True,
                        _with_assignments=True)
                    hf, hs, hi, hfc = _collect_functions(hsegs)
                    lf = dict(funcs)
                    lf.update(hf)
                    sub, _scwd, _scd = _judge_segments(
                        hsegs, home, lf, posmap=posmap,
                        call_depth=call_depth + 1, varmap0=varmap,
                        loop_vars0=loop_vars, cwd0=cwd, cd_seen0=cd_seen,
                        suppressed=hs, inplace=hi, failclosed=hfc)
                    out.extend(sub)
                continue
            if verb in ("local", "declare", "typeset"):
                # A body-local assignment (``local x="$1"``): bind the name
                # in the body's varmap so a later ``rm -rf "$x"`` resolves.
                rest = toks[1:]
                while rest and rest[0].startswith("-"):
                    rest = rest[1:]
                for a in rest:
                    name, eq, value = a.partition("=")
                    if not (eq and name.isidentifier()):
                        continue
                    if posmap:
                        value, _ = _expand_positional(value, posmap)
                    known = dict(varmap)
                    real_home = _home_dir(home)
                    if real_home:
                        known.setdefault("HOME", real_home)
                    expanded = _expand_vars(value, known) if "$" in value else value
                    if expanded is None:
                        varmap.pop(name, None)
                    else:
                        varmap[name] = expanded
                continue
            if verb == "shift" and posmap is not None:
                # ``shift`` / ``shift N`` renumbers the positional bindings.
                n = 1
                if len(toks) > 1 and toks[1].lstrip("-").isdigit():
                    n = int(toks[1])
                nums = sorted(int(k) for k in posmap if k.isdigit())
                args = [posmap[str(i)] for i in nums]
                posmap = _posmap(args[max(n, 0):])
                continue
            if verb in funcs:
                # Gap 1: a CALL of a defined function — judge its body with
                # the call's arguments bound to $1..$n / $@ / $*.
                args = toks[1:]
                if posmap:
                    args = [_expand_positional(a, posmap)[0] for a in args]
                body = funcs[verb]
                if call_depth + 1 <= bcw.MAX_NESTING_DEPTH:
                    body_funcs, body_suppressed, body_inplace, body_fc = \
                        _collect_functions(body)
                    local_funcs = dict(funcs)
                    local_funcs.update(body_funcs)
                    sub, sub_cwd, sub_cd = _judge_segments(
                        body, home, local_funcs, posmap=_posmap(args),
                        call_depth=call_depth + 1, varmap0=varmap,
                        loop_vars0=loop_vars, cwd0=cwd, cd_seen0=cd_seen,
                        suppressed=body_suppressed, inplace=body_inplace,
                        failclosed=body_fc)
                    out.extend(sub)
                    # G6: the callee's directory change reaches the caller.
                    if sub_cd:
                        cd_seen = True
                    if sub_cwd is not None:
                        cwd = sub_cwd
                        cwd_depth = seg.depth
                        cwd_pos = seg.position
                elif _segs_have_rm(body, funcs):
                    out.append(Finding(CONFIRM, DEEP_CALL_TARGET, True))
                continue
        out.extend(_segment_findings(
            seg.tokens, home, cwd, varmap,
            cwd_proven=(cwd_depth == 0 or seg.depth > (cwd_depth or 0)),
            loop_vars=loop_vars, cd_seen=cd_seen, posmap=posmap,
            piped_from=seg.piped_from, tainted=tainted,
            home_written=home_written, pos_tainted=pos_tainted))
    return out, cwd, cd_seen


def scan(cmd: str, home: Optional[str] = None) -> List[Finding]:
    """Every protected target of every rm the Bash command runs. A command
    the walk cannot parse (or too large to) that runs ``rm`` on a home-ish
    path yields one CONFIRM finding for the whole command (conservative).

    A target the command makes determinable is judged at its real place:
    ``$VAR`` references assigned earlier in the same command are expanded,
    and a relative target is resolved against the cwd a ``cd`` in the same
    command (or an enclosing ``bash -c`` of it) established. A target that
    stays indeterminable never slips past silently: a recursive or glob
    delete of it is confirm-once (owner ruling, review R-2). A called
    function's rm is judged with the call's arguments bound (Gap 1), and a
    pipe-fed ``xargs rm`` with no operands is judged from its producer
    (Gap 2)."""
    if not isinstance(cmd, str) or not cmd.strip():
        return []
    if len(cmd) > SCAN_MAX_CHARS or bcw.tokenize(cmd) is None:
        if _UNPARSED_HOME_RM.search(cmd):
            return [Finding(CONFIRM, "(a command too large or malformed to "
                                     "parse, which runs rm on a home path)")]
        return []
    segs = bcw.walk_segments(cmd, _with_substitutions=True,
                             _with_assignments=True)
    funcs, suppressed, inplace, failclosed = _collect_functions(segs)
    out, _cwd, _cd = _judge_segments(segs, home, funcs, suppressed=suppressed,
                                     inplace=inplace, failclosed=failclosed)
    return out


# ═══════════════════════════════════════════════════════════════════════
# PowerShell (v0.2.111 r4 follow-up): Rules H and N on the PowerShell tool
# ═══════════════════════════════════════════════════════════════════════
#
# The PowerShell tool keeps the flat ``ps_remove_root`` text rule for the
# drive / Windows / Users / profile roots; this structural tier adds the
# confirm-once decision for a deeper recursive delete and the SAME Rule H /
# Rule N hand-off gate the Bash guard uses, so the two shells share one home
# for the messages and the confirmation store. It is deliberately bounded to
# the remove verbs and the shapes the guard can resolve: a target it cannot
# place (an unresolved ``$var`` / ``$env:``, a ``$(…)`` subexpression, or a
# bare ``.`` / ``..``) is confirm-once with NO hand-off, never silently allowed.

_PS_REMOVE_VERBS = frozenset({"remove-item", "ri", "rm", "del", "erase",
                              "rd", "rmdir"})
_PS_CD_VERBS = frozenset({"cd", "set-location", "sl", "pushd", "push-location"})
#: Root-level Windows folders protected at any depth.
_PS_SYSTEM_DIRS = frozenset({"windows", "program files", "program files (x86)"})
#: ``$HOME`` / ``$env:USERPROFILE`` spellings that resolve to the home dir.
_PS_HOME_VAR = re.compile(
    r"^\$(?:\{HOME\}|HOME\b|env:USERPROFILE\b|env:HOME\b)", re.IGNORECASE)
_PS_RECURSE = re.compile(r"^-(?:recurse|r)$", re.IGNORECASE)
_PS_PATH_PARAM = re.compile(r"^-(?:literalpath|path)$", re.IGNORECASE)


def _ps_split(text: str) -> List[str]:
    """Whitespace-split a PowerShell statement, keeping quoted runs and
    ``$(…)`` subexpressions whole and preserving backslashes (Windows paths)."""
    toks: List[str] = []
    cur: List[str] = []
    quote: Optional[str] = None
    depth = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            cur.append(ch)
        elif depth > 0:
            cur.append(ch)
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
        elif ch == "$" and i + 1 < len(text) and text[i + 1] == "(":
            cur.append("$(")
            depth = 1
            i += 1
        elif ch.isspace():
            if cur:
                toks.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
        i += 1
    if cur:
        toks.append("".join(cur))
    return toks


def _ps_unquote(tok: str) -> str:
    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "'\"":
        return tok[1:-1]
    return tok


def _ps_statements(cmd: str) -> List[Tuple[str, bool]]:
    """``(statement, piped)`` pairs, split on top-level ``;`` / newline / ``|``
    and on ``{`` / ``}`` script-block braces (G9 — a remove verb inside a block
    is judged), not inside quotes / ``$(…)``. ``piped`` is True when the
    statement is fed by a ``|`` (its remove verb then reads the piped objects)."""
    out: List[Tuple[str, bool]] = []
    cur: List[str] = []
    quote: Optional[str] = None
    depth = 0
    pending_pipe = False
    i = 0
    while i < len(cmd):
        ch = cmd[i]
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            cur.append(ch)
        elif depth > 0:
            cur.append(ch)
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
        elif ch == "$" and i + 1 < len(cmd) and cmd[i + 1] == "(":
            cur.append("$(")
            depth = 1
            i += 1
        elif ch in ";\n|{}":
            if cur:
                out.append(("".join(cur), pending_pipe))
                cur = []
            pending_pipe = (ch == "|")
        else:
            cur.append(ch)
        i += 1
    if cur:
        out.append(("".join(cur), pending_pipe))
    return out


def _ps_normpath(path: str) -> str:
    """Normalise ``..`` / ``.`` (G9): a drive path through ``ntpath`` (so
    ``C:\\Users\\me\\x\\..\\..`` is ``C:\\Users``), anything else POSIX."""
    if re.match(r"^[a-z]:", path, re.IGNORECASE):
        return ntpath.normpath(path).replace("\\", "/")
    return posixpath.normpath(path.replace("\\", "/"))


def _ps_classify(path: str, home: Optional[str]) -> Optional[str]:
    """HARD / ``home_deep`` / None for a PowerShell target. A drive path is
    judged by its Windows roots; anything else goes through the POSIX
    :func:`classify_target` (a resolved ``$HOME`` on a POSIX host). ``..`` is
    normalised first (G9) so a climb back to a protected root is seen."""
    p = _ps_normpath(path)
    m = re.match(r"^([a-z]):/(.*)$", p, re.IGNORECASE)
    if m:
        comps = [c for c in m.group(2).split("/") if c]
        if not comps:
            return HARD  # a drive root C:\
        first = comps[0].lower()
        if first in _PS_SYSTEM_DIRS:
            return HARD
        if first == "users":
            if len(comps) <= 2:
                return HARD  # C:\Users and the profile root C:\Users\<user>
            return "home_deep"
        return None
    return classify_target(p, home)


def _ps_resolve(tok: str, home_dir: Optional[str], cwd: Optional[str]
                ) -> Tuple[str, bool, bool]:
    """``(effective path, unresolved, placed)`` for one PowerShell target.
    ``$HOME`` / ``$env:USERPROFILE`` resolve to home; another ``$var`` /
    ``$env:`` or a ``$(…)`` subexpression stays unresolved (no hand-off). A
    literal relative name (``build``) is hand-off-eligible but unplaced when
    no ``cd`` fixes the cwd — confirm-once, exactly as the Bash guard treats it.
    """
    t = _ps_unquote(tok)
    if "$(" in t:
        return t, True, False  # a subexpression: its output is indeterminable
    m = _PS_HOME_VAR.match(t)
    if m:
        rest = t[m.end():].replace("\\", "/")
        if rest and not rest.startswith("/"):
            return t, True, False  # $HOMEX / $env:HOMEX — not the home dir
        base = home_dir or "/home/~"
        return posixpath.normpath(base + "/" + rest), False, True
    if t.startswith("$"):
        return t, True, False  # an unresolved $var / $env: target
    if t.startswith("~"):
        rest = t[1:].replace("\\", "/")
        if rest and not rest.startswith("/"):
            return t, True, False  # ~user — another profile, not resolved here
        base = home_dir or "/home/~"
        return posixpath.normpath(base + "/" + rest), False, True
    if not t.startswith("/") and not re.match(r"^[a-z]:", t, re.IGNORECASE):
        if t in (".", "..", "./", "../"):
            return t, True, False  # a whole-dot target: place depends on cwd
        if cwd:
            return (posixpath.normpath(cwd + "/" + t.replace("\\", "/")),
                    False, True)
        return t, False, False  # a literal relative name, no known cwd
    return t.replace("\\", "/"), False, True


def scan_powershell(cmd: str, home: Optional[str] = None) -> List[Finding]:
    """The structural delete guard for the PowerShell tool (Rules H and N).
    Mirrors :func:`scan` for the remove verbs: a home / system / drive-root
    target is HARD; a deeper recursive (or glob) delete and an indeterminable
    target are CONFIRM, with the hand-off only for a resolved literal path."""
    if not isinstance(cmd, str) or not cmd.strip():
        return []
    home_dir = _home_dir(home)
    out: List[Finding] = []
    cwd: Optional[str] = None
    cd_seen = False
    for stmt, piped in _ps_statements(cmd):
        toks = _ps_split(stmt)
        if not toks:
            continue
        verb = os.path.basename(_ps_unquote(toks[0])).lower()
        if verb.endswith(".exe"):
            verb = verb[:-4]
        if verb in _PS_CD_VERBS:
            cd_seen = True
            args = [_ps_unquote(a) for a in toks[1:]
                    if not a.startswith("-")]
            if args:
                resolved, unres, _placed = _ps_resolve(args[0], home_dir, None)
                cwd = resolved if not unres else None
            else:
                cwd = home_dir
            continue
        if verb not in _PS_REMOVE_VERBS:
            continue
        recursive = False
        targets: List[str] = []
        skip_next = False
        for a in toks[1:]:
            if skip_next:
                targets.append(a)
                skip_next = False
                continue
            au = _ps_unquote(a)
            if _PS_RECURSE.match(au):
                recursive = True
            elif _PS_PATH_PARAM.match(au):
                skip_next = True
            elif au.startswith("-"):
                continue  # another switch (-Force, -Confirm, ...)
            else:
                targets.append(a)
        # G9: a pipeline-fed remove verb with NO path deletes the piped
        # objects — indeterminable, confirm-once with no hand-off, never allow.
        if not targets and piped:
            out.append(Finding(CONFIRM, PIPE_TARGET, True))
            continue
        # Rule N: a subexpression whose own text names home / a system path.
        for t in targets:
            tu = _ps_unquote(t)
            if "$(" in tu:
                body = tu[tu.index("$(") + 2:].rstrip(")")
                if _SUBST_DANGER.search(body) or (home_dir and home_dir in body):
                    out.append(Finding(HARD, tu, True))
        for t in targets:
            tu = _ps_unquote(t)
            # Rule N: a whole-dot target after a cd to a protected root.
            if tu in (".", "..", "./", "../") and cwd:
                dot = posixpath.normpath(cwd + "/" + tu)
                if _ps_classify(dot, home) == HARD:
                    out.append(Finding(HARD, dot, True))
                    continue
            effective, unresolved, _placed = _ps_resolve(t, home_dir, cwd)
            if not unresolved:
                effective = _ps_normpath(effective)  # G9: resolve ``..`` climbs
            tier = _ps_classify(effective, home)
            no_handoff = unresolved or cd_seen or not _handoff_eligible(effective)
            if tier == HARD:
                out.append(Finding(HARD, effective, unresolved))
            elif tier == "home_deep" and (recursive or _GLOB_CHARS.search(tu)):
                out.append(Finding(CONFIRM, effective, no_handoff))
            elif tier is None and unresolved \
                    and (recursive or _GLOB_CHARS.search(tu)):
                # An indeterminable target (unresolved ``$var`` / ``$env:``, a
                # ``$(…)`` subexpression, a bare ``.`` / ``..``) never slips
                # through silently. A plain relative literal (``build\out``)
                # stays allowed, as the PowerShell tool has always treated it.
                out.append(Finding(CONFIRM, effective, no_handoff))
    return out


# ═══════════════════════════════════════════════════════════════════════
# Messages
# ═══════════════════════════════════════════════════════════════════════


def hard_message(targets: List[str]) -> str:
    return ("[rm_root] Destructive rm targeting system/home directories (%s). "
            "The home directory itself, /home, / and the system directories "
            "(/etc /usr /var /boot /dev /root /bin /lib /sbin /opt /srv /proc "
            "/sys /run and the rest of SYSTEM_DIRS) are never deleted by an "
            "agent; name the deeper path you mean." % ", ".join(targets))


#: Closing line of a confirm-once refusal whose target is not fully resolved.
#: bash_security uses its presence to omit the command hand-off (R4 A-1).
UNRESOLVED_DELETE_NOTE = (
    "The target is not fully resolved, so this refusal carries no command for "
    "the user. Do not work around it; name the resolved path, or stop and tell "
    "the user in words what you wanted to remove and why.")


def confirm_message(targets: List[str], note: str = "",
                    unresolved: bool = False) -> str:
    msg = ("[rm_confirm] Are you sure you want to delete all the contents of "
           "%s? This is refused once. If you are 100%% sure the target is "
           "right, retry the exact same command; the second identical attempt "
           "(same chat or subagent, within %d minutes) is allowed."
           % (", ".join(targets), CONFIRM_TTL_S // 60))
    if note:
        msg += " " + note
    if unresolved:
        msg += " " + UNRESOLVED_DELETE_NOTE
    return msg


#: The longest command :func:`user_handoff` repeats in full; a longer one is
#: referred to as "the command you just ran" (the agent still has it).
HANDOFF_MAX_CHARS = 2000

#: The shared "no workaround" clause of both lines below.
_NO_WORKAROUND = ("no other tool, agent or session, no rewritten, split or "
                  "renamed command")


def user_handoff(cmd: str, shell: str = "bash", after_retry: bool = False) -> str:
    """The hand-off line of a refused delete whose target an agent MAY
    delete (owner ruling 2026-12-13): the confirm-once refusal of a deeper
    path. Such a delete is never retried in another form, through another
    tool, agent or session, or by renaming; when it is really needed and
    the sanctioned retry is refused too, the USER runs it. The agent gives
    the user the exact command, literally, plus one line on what it deletes
    and why that is safe.

    Never used for a never-delete target (the home directory itself,
    ``/home``, ``/``, a system directory, a drive root or profile root):
    those get :func:`never_delete_note`, which prints NO command — a printed
    command is shipped code, and the guard's own position is that an agent
    never deletes those (review R4-H1).

    ``after_retry`` is the confirm-once variant: the identical retry is the
    sanctioned path, and the hand-off applies when that retry is refused
    too — by this check or by Claude Code's own permission system.
    ``shell`` names the terminal ("powershell" for the PowerShell tool)."""
    terminal = ("their own PowerShell terminal" if shell == "powershell"
                else "their own terminal")
    text = cmd.strip() if isinstance(cmd, str) else ""
    if text and len(text) <= HANDOFF_MAX_CHARS:
        command = "exactly this command:\n    %s\n" % text
    else:
        command = ("exactly the command you just ran (%d characters, too long "
                   "to repeat here), " % len(text))
    lead = ("If that retry is refused as well (by this check or by Claude "
            "Code's permission system), do not work around it"
            if after_retry else "Do not work around this refusal")
    return ("%s: %s. If the deletion is really needed, stop and hand "
            "it to the user: ask them to run, in %s, %sand tell them in one "
            "line what it deletes and why that is safe."
            % (lead, _NO_WORKAROUND, terminal, command))


def never_delete_note() -> str:
    """The closing line of a refusal whose target is NEVER deleted by an
    agent — the HARD tier of :func:`classify_target` (via
    :func:`hard_message`), the scanner's flat ``rm_root`` text backstop and
    the PowerShell ``ps_remove_root`` rule (a drive root, the Windows or
    Users folder, the profile root). It carries NO command: an agent does
    not delete these targets, and it does not hand their deletion to the
    user either (review R4-H1). It asks for the deeper path the agent
    meant, or for the intent in words, so the user decides."""
    return ("This target is never deleted by an agent, and its deletion is "
            "not handed to the user as a command either. Do not work around "
            "this refusal (%s) and do not write a delete command for the "
            "user. If you meant a deeper path, name that path and delete it "
            "instead. If you really meant this target, stop and tell the user "
            "in words what you wanted to remove and why; the decision is "
            "theirs. If the command only mentions such a delete as text (a "
            "commit message, a note), put that text in a file instead."
            % _NO_WORKAROUND)


# ═══════════════════════════════════════════════════════════════════════
# The confirm-once store
# ═══════════════════════════════════════════════════════════════════════


def normalise_command(cmd: str) -> str:
    return " ".join(cmd.split())


def confirm_key(session: str, agent: str, cmd: str) -> str:
    raw = "\0".join((session, agent or "main", normalise_command(cmd)))
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()


def _sweep(directory: str, now: float) -> None:
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for n in names:
        p = os.path.join(directory, n)
        try:
            if now - os.path.getmtime(p) > CONFIRM_TTL_S:
                os.unlink(p)
        except OSError:
            pass


def _read_stamp(path: str) -> Optional[float]:
    """The recorded time, None when absent. Raises OSError on other errors."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    try:
        data = os.read(fd, 64)
    finally:
        os.close(fd)
    try:
        return float(data.decode("ascii").strip())
    except ValueError:
        return 0.0  # unreadable stamp: treat as expired


def _record(path: str, now: float) -> None:
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
             | getattr(os, "O_NOFOLLOW", 0))
    fd = os.open(path, flags, 0o600)
    try:
        # ``repr`` round-trips the float exactly. ``"%.3f"`` rounded the
        # stamp UP by up to 0.5 ms, so a retry issued within that window read
        # a stamp in the future and was refused as expired (review R2
        # item 8). ``CONFIRM_FUTURE_SKEW_S`` covers what a clock step still
        # can do.
        os.write(fd, repr(float(now)).encode("ascii"))
    finally:
        os.close(fd)


def confirm_once(cmd: str, session: str, agent: str, state_dir: str,
                 now: Optional[float] = None) -> Tuple[bool, str]:
    """``(allowed, note)``. First attempt: record and refuse (note "").
    Identical attempt within the TTL: consume and allow. Any state error:
    refuse with the reason in ``note`` (fail-closed)."""
    if not session:
        return False, ("(This check has no chat session id to remember a "
                       "confirmation by, so the command stays refused.)")
    if not state_dir:
        return False, ("(This check has no state directory to remember a "
                       "confirmation in, so the command stays refused.)")
    now = time.time() if now is None else now
    directory = os.path.join(state_dir, STATE_SUBDIR)
    path = os.path.join(directory, confirm_key(session, agent, cmd))
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        if os.path.islink(directory):
            raise OSError("%s is a symlink" % directory)
        if os.name == "posix":
            os.chmod(directory, 0o700)
        _sweep(directory, now)
        stamp = _read_stamp(path)
        if (stamp is not None
                and -CONFIRM_FUTURE_SKEW_S <= now - stamp <= CONFIRM_TTL_S):
            try:
                os.unlink(path)
            except FileNotFoundError:
                stamp = None  # consumed by a concurrent identical call
            else:
                return True, ""
        if stamp is not None:
            os.unlink(path)  # expired
        _record(path, now)
    except OSError as exc:
        return False, ("(The confirmation could not be recorded or read "
                       "(%s), so the command stays refused.)" % exc)
    return False, ""


# Environment the hooks hand the scanner (set by pre-tool-use.{sh,ps1}
# from the hook payload; an agent's command cannot set the hook's env).
ENV_SESSION = "VCO_GUARD_SESSION_ID"
ENV_AGENT = "VCO_GUARD_AGENT_ID"
ENV_STATE_DIR = "VCO_GUARD_STATE_DIR"


def decide(cmd: str, findings: List[Finding],
           env: Optional[dict] = None) -> Optional[str]:
    """The refusal message for ``findings`` (None = allowed). HARD findings
    refuse outright; CONFIRM findings go through :func:`confirm_once` with
    the session / agent / state dir from ``env`` (default ``os.environ``)."""
    if not findings:
        return None
    hard = [f.target for f in findings if f.tier == HARD]
    if hard:
        return hard_message(hard)
    e = os.environ if env is None else env
    allowed, note = confirm_once(cmd, e.get(ENV_SESSION, ""),
                                 e.get(ENV_AGENT, ""), e.get(ENV_STATE_DIR, ""))
    if allowed:
        return None
    seen: List[str] = []
    for f in findings:
        if f.target not in seen:
            seen.append(f.target)
    return confirm_message(
        seen, note, unresolved=any(f.unresolved for f in findings))
