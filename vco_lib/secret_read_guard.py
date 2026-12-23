# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Would this shell command PRINT a stored secret? (v0.2.113, A-019)

An agent sees everything a command prints, so a command whose output is a
secret puts the value into the chat transcript. This guard follows the value
from the command that reads it to where its output goes, and reports only a
value that reaches the terminal. The threat model is the owner's: keep values
away from AGENTS by accident-proofing the ordinary spellings. It is not a
sandbox against somebody who wants to get around it.

What reads a value (a *source*):

* ``vct_secrets_resolve.sh`` / ``.ps1`` (not ``resolve-project``);
* ``vct get``; ``vct exec …`` running a program that prints its environment
  (``env``, ``sh -c printenv``, python's ``os.environ``);
* ``git credential fill`` and a credential helper run by hand
  (``git-credential-vct get``): both answer ``password=<token>``;
* a file of the store (``~/.vct-secrets/{shared,projects}/…``, any POSIX or
  Windows spelling) given to a program that prints files: ``cat``, ``head``,
  ``grep``, ``Get-Content``, ``type``, …. The NAMES of store files are followed
  the same way, by one rule: whatever receives them (a loop or ``read``
  variable, ``xargs``, ``find -exec``, a PowerShell pipeline or ``( … )``)
  holds store files, and printing one of those is a read of the store. So is
  printing a file the same command copied or wrote a value to;
* an HTTP GET of the hub's ``/projects/<id>/env`` (not ``/env/presence``);
* ``python -c`` / a python here-doc that prints ``agent_secrets.get(…)``.

What is NOT printing, and passes:

* capture: ``X=$(…)``, ``export X=$(…)``, ``$x = …``, an argument of a program
  that does not echo it;
* a pipe into a program that does not echo its input (``gh auth login
  --with-token``, ``wc -c``, ``grep -q``); a filter that does (``tr``, ``head``,
  ``sed``, ``base64``, ``tee``, …) only passes the value on;
* a redirect to a file or ``/dev/null`` (``/dev/tty`` and stderr do print);
* anything quoted as text: a commit message, a here-doc written to a file.

A variable that captured a value is remembered: ``echo "$X"`` later prints it,
``echo "${#X}"`` and ``[ -n "$X" ]`` do not. Once it is exported, printing the
environment (``env``, ``export -p``, ``gci env:``, ``/proc/self/environ``)
prints it too; ``set`` shows it exported or not.

The same walk answers two more questions, because they need the same
structure. Does the command search a dump of the environment for a
secret-shaped name, quoted or not (``env | grep 'TOKEN'``, ``gci env: | sls
"KEY"``)? A search that leaves names out (``grep -v HOME``) prints all the
others, so it passes only when it leaves the secret-shaped ones out. And does
it print the WHOLE environment (``env``, ``printenv | sort``, ``set``,
``export -p``, ``gci env:``, python's ``print(os.environ)``), which holds
whatever keys the user's shell exported (owner ruling 2026-12-23)? The names
alone (``env | cut -d= -f1``), the lines with some word in them (``env | grep
PATH``), one variable (``printenv HOME``) and a dump sent to a file pass.

A command nested deeper than the guard reads is refused when the part it did
not read could hold a secret, and passes otherwise.

WHY ITS OWN PARSER. ``bash_command_walk`` splits a command into segments and
is what the kill and rm guards need, but by design it drops the three facts
this question turns on: whether a segment sits inside a ``$(…)``, what it is
piped into (a glued ``a|b`` is one word there), and where its output is
redirected. The wrapper peeling (``sudo``, ``timeout``, ``xargs``, …) is still
its :func:`~vco_lib.bash_command_walk.peel_to_command`, and PowerShell text is
tokenized by ``powershell_command``.

Side-effect free: the command is only read; no file, no process, no network.
"""

from __future__ import annotations

import ast
import posixpath
import re
import warnings
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, NamedTuple, Optional, Tuple

from vco_lib import bash_command_walk as bcw
from vco_lib import powershell_command as psc

__all__ = ["Finding", "scan", "MAY_READ_SECRET"]

#: Rule names, as the scanner prints them.
RULE_PRINT = "secret_value_to_stdout"
RULE_ENV_GREP = "env_grep_secrets"
RULE_ENV_DUMP = "env_dump"


class Finding(NamedTuple):
    rule: str
    message: str


#: Cheap prefilter: a command matching none of this has no source.
MAY_READ_SECRET = re.compile(
    r"vct_secrets_resolve|\bvct\b[\"']?\s+(?:get|exec)\b|\.vct-secrets|VCT_SECRETS_DIR"
    r"|/env\b|agent_secrets"
    r"|(?<![\w.-])(?:git-)?credential[\w.-]*\s+(?:fill|get)\b", re.IGNORECASE)
_ENV_WORD = re.compile(
    r"\b(?:env|printenv|set|export|declare|typeset)\b|environmentvariables", re.IGNORECASE)
#: A command that could print the whole environment. ``set`` & co. do only
#: without a name (``set -e`` and ``export A=1``, in most scripts, do not).
_MAY_DUMP_ENV = re.compile(
    r"\b(?:env|printenv|environb?)\b|environmentvariables|\bgetenv\(\s*\)|\$_(?:ENV|SERVER)\b"
    r"|\b(?:set|export|declare|typeset)\b[ \t]*(?:$|[\r\n;&|)<>}\"'`]|\d?>|-[A-Za-z]*[px])",
    re.IGNORECASE)
#: ``env`` with one of these prints no variable of the caller's.
_NOT_THE_ENV = frozenset({"-", "-i", "--ignore-environment", "--help", "--version"})
_PROC_ENVIRON = re.compile(r"/proc/[^/\s]+/(?:task/[^/\s]+/)?environ")
#: One-liners of other interpreters that print the whole environment; a single
#: variable (``process.env.HOME``, ``ENV["HOME"]``) or the names pass.
_NODE_ENV = (r"(?:%s\s*[,)]|\{\s*\.\.\.%s\s*\}|Object\.(?:entries|values)\(\s*%s\s*\)"
             r"(?!\s*(?:\[|\.(?:length|map|filter|find|some|every|reduce|forEach)\b)))"
             % ((r"(?:process\.env|(?P<copy%d>[A-Za-z_$][\w$]*))",) * 3) % (1, 2, 3))
_NODE_WRITES = re.compile(r"(?:console\.\w+|stdout\.write)\(\s*(?:JSON\.stringify\(\s*)?" + _NODE_ENV)
_NODE_COPIES = re.compile(r"([A-Za-z_$][\w$]*)\s*=\s*(?:process\.env\s*(?:[;,\n]|$)|\{\s*\.\.\.process\.env\s*\})")
_ONE_LINERS = {
    "ruby": re.compile(r"\b(?:puts|pp?|print)[\s(]\s*ENV(?:\.(?:to_h|to_a|inspect|to_s))?\s*(?:$|[;)\n])"),
    "perl": re.compile(r"\bprint\b(?:(?!\bkeys\b)[^;]){0,200}%ENV\b|\$ENV\{\$_\}"),
    "php": re.compile(r"\b(?:print_r|var_dump|var_export|json_encode)\s*\(\s*(?:getenv\(\s*\)|\$_ENV|\$_SERVER)\s*[,)]"),
}
_NODES = frozenset({"node", "bun", "deno"})
_NODE_PRINTS = re.compile(r"\s*(?:JSON\.stringify\(\s*)?process\.env\s*(?:$|[,)])")
_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASS|CRED", re.IGNORECASE)
#: What a ``grep -v`` over the environment must leave out to count as hiding.
_MUST_LEAVE_OUT = frozenset({"KEY", "TOKEN", "SECRET", "PASS"})
_LEAVES_OUT = re.compile(r"(?<!\S)(?:-[A-Za-z]*v|--invert-match|/v\b)|-[ic]?not(?:match|like)\b",
                         re.IGNORECASE)
#: Quoting and escapes of both shells, which the parser takes out of a word.
_NO_QUOTING = {ord(c): None for c in "\\'\"`\r\n"}

#: Stands for a substitution's unknown output inside a word's text.
_SUB = "\x01"
_MAX_DEPTH = 8
#: Loops and ``if``s inside each other, per script: past this, read on flat.
_MAX_COMPOUND = 16
#: Commands that run a command that runs a command ….
_MAX_RERUNS = 32
#: Characters the variables of one word may add. Values are filled in to
#: recognise a PATH; ``X=$X$X…`` would otherwise grow without end.
_MAX_EXPANSION = 4096


class _TooDeep(RecursionError):
    """The command is nested deeper than the guard reads."""


def _leave_unread(text: str) -> None:
    """Called for a part nested too deep to read: fine, unless it could read
    a secret."""
    if MAY_READ_SECRET.search(text) or _may_search_env(text):
        raise _TooDeep


# ═══════════════════════════════════════════════════════════════════════
# The parsed command
# ═══════════════════════════════════════════════════════════════════════


@dataclass
class _Word:
    text: str = ""
    quoted: bool = False
    #: ``(kind, script)``: "cmd" ``$(…)``, "proc" ``<(…)``, "paren" / "block"
    #: (PowerShell groups).
    subs: List[Tuple[str, "_Script"]] = field(default_factory=list)
    #: Variables whose VALUE the word expands to (``${#X}`` / ``${X:+y}`` not).
    vars: List[str] = field(default_factory=list)
    #: ``text`` while the word is being read (``+=`` on it copies the word
    #: every time: a megabyte argument took minutes).
    buf: List[str] = field(default_factory=list, repr=False)

    def add(self, piece: str) -> None:
        if piece:
            self.buf.append(piece)

    def done(self) -> "_Word":
        self.text, self.buf = "".join(self.buf), []
        return self


@dataclass
class _Stage:
    """One command of a pipeline."""

    words: List[_Word] = field(default_factory=list)
    #: ``(fd, operator, target)``; fd "" = the operator's default.
    redirs: List[Tuple[str, str, _Word]] = field(default_factory=list)
    #: Here-doc bodies and here-strings, as words (a quoted body expands
    #: nothing, so it has no subs and no vars).
    stdin_text: List[_Word] = field(default_factory=list)
    group: Optional["_Script"] = None
    #: The group is a loop or an ``if``, not ``( … )`` / ``{ … }``.
    compound: bool = False

    def empty(self) -> bool:
        return not (self.words or self.redirs or self.stdin_text) and self.group is None


_Script = List[List[_Stage]]  # statements → pipeline → stages


# ─── Bash ────────────────────────────────────────────────────────────────

_KEYWORDS = frozenset({"if", "then", "elif", "else", "fi", "do", "done", "while",
                       "until", "esac", "!", "time", "coproc"})
#: A loop or ``if`` is one command: its redirects, after the closing word, are
#: the input and output of everything in it.
_COMPOUND = {"while": "done", "until": "done", "for": "done", "if": "fi"}
_NAME = re.compile(r"[A-Za-z_]\w*")
_BRACED = re.compile(r"(#?)!?([A-Za-z_]\w*)(.*)", re.DOTALL)
_WORD_END = " \t\n;&|()<>"
_PLAIN_RUN = re.compile(r"[^ \t\n;&|()<>\\'\"$`]+")
_QUOTED_RUN = re.compile(r"[^\\\"$`]+")


class _Bash:
    def __init__(self, text: str, depth: int = 0):
        self.s = text.replace("\\\r\n", "").replace("\\\n", "")
        self.n = len(self.s)
        self.i = 0
        self.depth = depth
        self.compounds = 0
        self.pending: List[Tuple[_Stage, str, bool]] = []

    def parse(self) -> _Script:
        return self.script("")

    def script(self, closer: str, first: Optional[_Word] = None) -> _Script:
        out: _Script = []
        pipe: List[_Stage] = []
        stage = _Stage(words=[first] if first else [])

        def end_stage() -> None:
            nonlocal stage
            if not stage.empty():
                pipe.append(stage)
            stage = _Stage()

        def end_pipe() -> None:
            nonlocal pipe
            end_stage()
            if pipe:
                out.append(pipe)
            pipe = []

        s = self.s
        while self.i < self.n:
            c = s[self.i]
            two = s[self.i:self.i + 2]
            if c in " \t\r":
                self.i += 1
            elif c == "\n":
                self.i += 1
                self.read_heredocs()
                end_pipe()
            elif c == ";":
                self.i += 1
                end_pipe()
            elif two in ("&&", "||"):
                self.i += 2
                end_pipe()
            elif c == "&" and two != "&>":
                self.i += 1
                end_pipe()
            elif c == "|":
                self.i += 2 if two == "|&" else 1
                end_stage()
            elif c == "#":
                end = s.find("\n", self.i)
                self.i = self.n if end < 0 else end
            elif c == ")":
                self.i += 1
                if closer == ")":
                    break
                stage = _Stage()  # a `case` pattern: `a)`
            elif c == "(":
                if two == "((" and not stage.words:
                    self.skip_arithmetic()
                    continue
                self.i += 1
                if self.depth >= _MAX_DEPTH:
                    continue  # too deep to nest: read on, flat
                if stage.words:  # `name()`: a function; its body follows
                    self.group(")")
                    stage = _Stage()
                else:
                    stage.group = self.group(")")
            elif self.redirect(stage):
                pass
            else:
                word = self.word()
                if not stage.words and not word.quoted:
                    if word.text == "{":
                        if self.depth < _MAX_DEPTH:
                            stage.group = self.group("}")
                        continue
                    if word.text == closer:  # `}`, `done`, `fi`
                        break
                    if word.text in _COMPOUND and self.compounds < _MAX_COMPOUND:
                        self.compounds += 1
                        stage.group = self.script(
                            _COMPOUND[word.text], word if word.text == "for" else None)
                        self.compounds -= 1
                        stage.compound = True
                        continue
                    if word.text in _KEYWORDS:
                        continue
                stage.words.append(word)
        end_pipe()
        return out

    def group(self, closer: str) -> _Script:
        self.depth += 1
        try:
            return self.script(closer)
        finally:
            self.depth -= 1

    def skip_arithmetic(self) -> None:
        end = self.s.find("))", self.i)
        self.i = self.n if end < 0 else end + 2

    _REDIR = re.compile(r"(\d*)(<<<|<<-?|<>|<&|<|&>>|&>|>>|>\||>&|>)")

    def redirect(self, stage: _Stage) -> bool:
        m = self._REDIR.match(self.s, self.i)
        if m is None:
            return False
        op = m.group(2)
        if op in ("<", ">") and self.s[m.end():m.end() + 1] == "(":
            return False  # process substitution: a word
        self.i = m.end()
        while self.i < self.n and self.s[self.i] in " \t":
            self.i += 1
        if op in ("<<", "<<-"):
            start = self.i
            delim = self.word()
            if delim.text:
                quoted = delim.quoted or "\\" in self.s[start:self.i]
                self.pending.append((stage, delim.text, quoted))
            return True
        target = self.word()
        if op == "<<<":
            stage.stdin_text.append(target)
        else:
            stage.redirs.append((m.group(1), op, target))
        return True

    def read_heredocs(self) -> None:
        for stage, delim, quoted in self.pending:
            body: List[str] = []
            while self.i < self.n:
                end = self.s.find("\n", self.i)
                line = self.s[self.i:] if end < 0 else self.s[self.i:end]
                self.i = self.n if end < 0 else end + 1
                if line.strip() == delim:
                    break
                body.append(line)
            text = "\n".join(body)
            if quoted or ("$" not in text and "`" not in text):
                stage.stdin_text.append(_Word(text, quoted=True))
            else:
                sub = _Bash(text, self.depth)
                word = sub.expand_text()
                word.text = text
                stage.stdin_text.append(word)
        self.pending = []

    def expand_text(self) -> _Word:
        """The whole text as one double-quoted word (a here-doc body)."""
        word = _Word(quoted=True)
        while self.i < self.n:
            self.quoted_char(word)
        return word.done()

    def word(self) -> _Word:
        w = _Word()
        s = self.s
        while self.i < self.n:
            c = s[self.i]
            if c in "<>" and s[self.i + 1:self.i + 2] == "(":
                self.i += 2
                w.subs.append(("proc", self.nested()))
                w.add(_SUB)
            elif c == "(" and w.buf and w.buf[-1].endswith("="):  # an array literal
                self.i += 1
                self.nested()
            elif c in _WORD_END:
                break
            elif c == "\\":
                w.add(s[self.i + 1:self.i + 2])
                self.i += 2
            elif c == "'" or s.startswith("$'", self.i):
                ansi = c == "$"
                self.i += 2 if ansi else 1
                w.quoted = True
                while self.i < self.n and s[self.i] != "'":
                    if ansi and s[self.i] == "\\":
                        self.i += 1
                    w.add(s[self.i:self.i + 1])
                    self.i += 1
                self.i += 1
            elif c == '"':
                self.i += 1
                w.quoted = True
                while self.i < self.n and s[self.i] != '"':
                    self.quoted_char(w)
                self.i += 1
            elif c in "$`":
                self.expansion(w)
            else:
                self.run_of(_PLAIN_RUN, w)
        return w.done()

    def run_of(self, pattern: "re.Pattern[str]", w: _Word) -> None:
        """Take the longest run of ordinary characters (at least one)."""
        m = pattern.match(self.s, self.i)
        end = m.end() if m else self.i + 1
        w.add(self.s[self.i:end])
        self.i = end

    def quoted_char(self, w: _Word) -> None:
        """One step inside double quotes."""
        c = self.s[self.i]
        if c == "\\":
            nxt = self.s[self.i + 1:self.i + 2]
            w.add(nxt if nxt in ('"', "\\", "$", "`") else c + nxt)
            self.i += 2
        elif c in "$`":
            self.expansion(w)
        else:
            self.run_of(_QUOTED_RUN, w)

    def nested(self) -> _Script:
        """The script up to the ``)`` closing the one just opened."""
        if self.depth >= _MAX_DEPTH:
            _leave_unread(self.s[self.i:])
            self.i = self.n
            return []
        self.depth += 1
        outer, self.pending = self.pending, []
        try:
            return self.script(")")
        finally:
            self.depth -= 1
            outer.extend(self.pending)
            self.pending = outer

    def expansion(self, w: _Word) -> None:
        s = self.s
        if s[self.i] == "`":
            end = self.i + 1
            while end < self.n and s[end] != "`":
                end += 2 if s[end] == "\\" else 1
            body = re.sub(r"\\([`\\$])", r"\1", s[self.i + 1:end])
            self.i = end + 1
            if self.depth < _MAX_DEPTH:
                w.subs.append(("cmd", _Bash(body, self.depth + 1).parse()))
            else:
                _leave_unread(body)
            w.add(_SUB)
            return
        if s.startswith("$((", self.i):
            self.skip_arithmetic()
            w.add("0")
            return
        if s.startswith("$(", self.i):
            self.i += 2
            w.subs.append(("cmd", self.nested()))
            w.add(_SUB)
            return
        if s.startswith("${", self.i):
            end, depth = self.i + 2, 1
            while end < self.n and depth:
                depth += {"{": 1, "}": -1}.get(s[end], 0)
                end += 1
            inner = s[self.i + 2:end - 1]
            self.i = end
            m = _BRACED.fullmatch(inner)
            if m is None:
                return
            hashed, name, rest = m.groups()
            if not hashed and not rest.startswith((":+", "+", "%%=")):  # `${line%%=*}`: the name
                w.vars.append(name)
            w.add("$" + name if not rest or rest[0] in ":-=" else "${" + inner + "}")
            return
        m = _NAME.match(s, self.i + 1)
        if m is None:
            w.add("$")
            self.i += 1
            return
        w.vars.append(m.group())
        w.add("${" + m.group() + "}" if s[m.end():m.end() + 1].isalnum() else "$" + m.group())
        self.i = m.end()


# ─── PowerShell ──────────────────────────────────────────────────────────

_PS_VAR = re.compile(r"\$\{?(?:env:|script:|global:|local:|private:)?(\w+)\}?(?!\w|\.(?:length|count)\b)",
                     re.IGNORECASE)


def _ps_word(tok: "psc._Tok", depth: int) -> _Word:
    w = _Word(tok.text, tok.quoted, vars=[m.group(1) for m in _PS_VAR.finditer(tok.text)])
    start = tok.text.find("$(")
    if tok.quoted and start >= 0:
        if depth < _MAX_DEPTH:
            w.subs.append(("cmd", _parse_powershell(tok.text[start + 1:], depth + 1)))
        else:
            _leave_unread(tok.text[start:])
    return w


def _parse_powershell(text: str, depth: int = 0) -> _Script:
    toks = psc._tokenize(text)
    pos = 0

    def script(closer: str, level: int) -> _Script:
        nonlocal pos
        out: _Script = []
        pipe: List[_Stage] = []
        stage = _Stage()
        while pos < len(toks):
            tok = toks[pos]
            pos += 1
            op = tok.op
            if op in (")", "}"):
                if op == closer:
                    break
                continue
            if op in ("(", "{"):
                if level >= _MAX_DEPTH:
                    continue  # too deep to nest: read on, flat
                body = script(")" if op == "(" else "}", level + 1)
                stage.words.append(_Word(_SUB, subs=[("paren" if op == "(" else "block", body)]))
            elif op == "|":
                pipe.append(stage)
                stage = _Stage()
            elif op == "&" and (
                    stage.empty() or stage.words and stage.words[-1].text.endswith("=")):
                continue  # the call operator, `& prog` / `$x = & prog`
            elif op in (";", "&&", "||", "&"):
                pipe.append(stage)
                out.append([st for st in pipe if not st.empty()])
                pipe, stage = [], _Stage()
            elif op == "redir":
                fd, arrow, merge = re.fullmatch(r"([\d&]?)(>>?)(&\d)?", tok.text).groups()  # type: ignore[union-attr]
                if merge:
                    stage.redirs.append((fd, ">&", _Word(merge[1:])))
                elif pos < len(toks) and not toks[pos].op:
                    stage.redirs.append(("" if fd == "&" else fd, arrow, _ps_word(toks[pos], depth)))
                    pos += 1
            else:
                stage.words.append(_ps_word(tok, depth))
        pipe.append(stage)
        out.append([st for st in pipe if not st.empty()])
        return [p for p in out if p]

    return script("", 0)


# ═══════════════════════════════════════════════════════════════════════
# What the programs do
# ═══════════════════════════════════════════════════════════════════════

_SHELLS = bcw.SHELL_DASH_C_VERBS
_POWERSHELLS = frozenset({"powershell", "pwsh"})
_PYTHON = re.compile(r"python[\d.]*|py")
_DECLARE = frozenset({"export", "local", "declare", "typeset", "readonly"})
_ECHO = frozenset({"echo", "printf", "print", "write-output", "write-host", "write",
                   "write-error", "write-warning", "write-verbose", "out-host"})
_WINDOWS_GREPS = frozenset({"select-string", "sls", "findstr"})
_GREPS = _WINDOWS_GREPS | {"grep", "egrep", "fgrep", "zgrep", "rg", "ag", "ack"}
#: Take a pattern/program before the files.
_PATTERN_FIRST = _GREPS | {"sed", "awk", "gawk", "mawk", "perl", "jq", "yq"}
#: Print their input: a value piped or read into them comes out again.
_FILTERS = _PATTERN_FIRST | {
    "cat", "tac", "head", "tail", "less", "more", "most", "bat", "batcat", "nl",
    "strings", "xxd", "od", "hexdump", "hd", "base64", "base32", "cut", "tr",
    "sort", "uniq", "rev", "fold", "fmt", "column", "tee", "paste", "dd", "diff",
    "comm", "iconv", "pr", "expand", "envsubst",
    "get-content", "gc", "type", "out-string", "out-default", "select-object",
    "select", "where-object", "where", "?", "tee-object", "sort-object",
    "format-list", "fl", "format-table", "ft", "convertfrom-json",
    "convertto-json", "convertto-csv", "convertto-xml", "format-custom",
}
_HTTP = frozenset({"curl", "wget", "http", "https", "xh", "invoke-restmethod", "irm",
                   "invoke-webrequest", "iwr"})
_LIST_ENV = frozenset({"get-childitem", "gci", "dir", "ls", "get-item", "gi"})
_LISTERS = _LIST_ENV | {"find", "fd", "echo", "printf"}
#: PowerShell pipes file OBJECTS: these open each file they are piped.
_PS_FILE_READERS = frozenset({"get-content", "gc", "type", "cat", "select-string", "sls"})
_FOREACH = frozenset({"foreach-object", "foreach", "%"})
_COPIERS = frozenset({"cp", "mv", "ln", "install", "rsync", "copy-item", "cpi", "copy",
                      "move-item", "mi", "move"})
_REMOVERS = frozenset({"remove-item", "ri", "rm", "del", "erase"})
_ENV_ITEM = re.compile(r"env:[\\/]?(\w+)", re.IGNORECASE)
_READS_NAMES = frozenset({"read", "mapfile", "readarray"})
_RUNNERS = frozenset({"uv", "poetry", "pipenv", "pdm", "hatch", "rye"})
_CHANGE_DIR = frozenset({"cd", "pushd", "chdir", "set-location", "sl", "push-location"})
_PS_CONTROL = frozenset({"if", "elseif", "else", "while", "until", "do", "for",
                         "foreach", "switch", "try", "catch", "finally"})

_ENV_ROUTE = re.compile(r"/projects/[^/?#]+/env/?(?:[?#]|$)")
_STORE = re.compile(r"(?:(?:^|.*[/=:}])\.vct-secrets|^\$\{?(?:env:)?VCT_SECRETS_DIR\}?)(?:/+(.*))?$",
                    re.IGNORECASE | re.DOTALL)
#: What lives in the store beside the secrets.
_STORE_NOT_SECRET = frozenset({"vct", "lib", "tests", "git-credential-vct", "audit.log",
                               "migrate-shared.sh", "readme.md", "migration.md"})
#: Stands for "one of the store's files" where only their names are known.
_STORE_FILE = "~/.vct-secrets/shared/*"
_VAR_REF = re.compile(r"\$\{?(?:env:)?(\w+|@)\}?")
_REDACTING_SED = re.compile(r"^s(.)[^\n]*?=\\?\(?\.[*+]")
_JQ_NAMES_ONLY = re.compile(r"^[\s.|]*(?:keys|keys_unsorted|length|type|has\()[^,]*$")
_DOTNET_READ = re.compile(r"::(?:ReadAll(?:Text|Lines|Bytes)|ReadLines)$", re.IGNORECASE)
_DOTNET_WRITE = re.compile(r"console\]::(?:out\.|error\.)?write(?:line)?$", re.IGNORECASE)
_NOWHERE = frozenset({"/dev/null", "$null", "nul"})
_GIT_CREDENTIAL = "git's credential helper"
_ENVIRONMENT = "the environment"
#: The whole environment, one variable per line / as a program prints it.
_DUMP = "the whole environment"
_PY_DUMP = "code that prints the whole environment"
_CAPTURED = "a variable this command filled from the store"
_INJECTED = "`vct exec` running a command that prints its environment"
_TTY = frozenset({"/dev/stderr", "/dev/tty", "/dev/fd/2", "/proc/self/fd/2", "con"})
_STDOUT = frozenset({"/dev/stdout", "/dev/fd/1", "/proc/self/fd/1", "-"})


def _verb(word: _Word) -> str:
    name = bcw.command_basename(word.text)
    return name[:-4] if name.endswith(".exe") else name


def _short_flags(args: List[_Word]) -> str:
    return "".join(a.text[1:] for a in args if re.fullmatch(r"-[A-Za-z]+", a.text))


def _store_path(text: str) -> str:
    """``"file"`` (a secret, or a glob over secrets), ``"dir"`` (the store or
    one of its folders) or ``""``."""
    m = _STORE.match(text.replace("\\", "/"))
    if m is None:
        return ""
    parts = [p for p in (m.group(1) or "").split("/") if p and p != "."]
    if not parts:
        return "dir"
    if parts[0].lower() in _STORE_NOT_SECRET or parts[-1].lower() in (
            "_readme.md", ".no-shared-fallback"):
        return ""
    if len(parts) == 1 and parts[0].lower().endswith((".sh", ".ps1", ".md")):
        return ""  # a wrapper script kept beside the store
    if parts == ["shared"] or (parts[0] == "projects" and len(parts) < 3):
        return "dir"
    return "file"


class _Walk:
    """Follows values through one command. ``printed`` / ``env_grep`` are the
    two answers; ``values`` and ``tainted`` are what the command itself put in
    its variables."""

    def __init__(self) -> None:
        self.source = ""      # the last source seen, for the message
        self.printed = ""     # the source whose value reached the terminal
        self.env_grep = False
        self.searching = False  # this pipeline's current output is such a search
        #: Of an environment dump that went through a ``grep -v``: the
        #: secret-shaped names it still holds. None = no ``grep -v``, or the
        #: dump was narrowed to other names.
        self.left_in: Optional[frozenset] = None
        self.narrowed = False
        #: Inside ``vct exec``: the environment holds the secrets.
        self.injected = False
        #: What the loop or group being run gets as input: ``(secret, names)``.
        self.stdin = (False, False)
        #: Files this command wrote or copied a value to.
        self.copies: set = set()
        self.values: Dict[str, str] = {}
        self.tainted: set = set()
        #: Exported names, those of them that hold a secret (kept in step, so
        #: a dump costs nothing), and ``set -a``.
        self.exported: set = set()
        self.leaking: set = set()
        self.allexport = False
        #: The dump just seen shows every shell variable (``set``).
        self.dumps_all = False
        #: The names whose values the last such dump showed.
        self.shown: set = set()
        self.cwd = ""
        self.depth = 0
        self.reruns = 0
        self.powershell = False
        #: Whether the output of a script (by ``id``) lists store files. Set by
        #: :meth:`run`, read right after it for a script the caller holds.
        self.lists: Dict[int, bool] = {}

    # ── scripts and pipelines ────────────────────────────────────────────
    def run(self, script: _Script, *, compound: bool = False) -> bool:
        """Whether the script's stdout carries a secret."""
        if self.depth > _MAX_DEPTH:
            _leave_unread(" ".join(_all_text(_Word(subs=[("cmd", script)]))))
            return False
        level = 0 if compound else 1
        self.depth += level
        # Every statement runs (no short-circuit): each may set a variable.
        out = [self.pipeline(p) for p in script]
        self.depth -= level
        self.lists[id(script)] = any(paths for _carry, paths in out)
        return any(carry for carry, _paths in out)

    def run_powershell(self, text: str) -> bool:
        outer, self.powershell = self.powershell, True
        try:
            return self.run(_parse_powershell(text))
        finally:
            self.powershell = outer

    def run_bash(self, text: str, params: List[_Word]) -> bool:
        """``sh -c TEXT $0 $1 …``."""
        outer, was_ps = dict(self.values), self.powershell
        self.powershell = False
        self.values.update({str(i): self.text(w) for i, w in enumerate(params[:10])})
        self.values["@"] = next((_STORE_FILE for w in params[1:] if self.names(w)), "")
        try:
            return self.run(_Bash(text).parse())
        finally:
            self.values, self.powershell = outer, was_ps

    def pipeline(self, stages: List[_Stage]) -> Tuple[bool, bool]:
        """``(output carries a secret, output lists store files)``."""
        target = self.ps_assignment(stages[0])
        carry, paths = self.stdin if _takes_stdin(stages[0]) else (False, False)
        # A `$(…)` in a later stage runs its own pipeline: keep this one's facts.
        outer = self.searching, self.narrowed, self.left_in
        env = self.searching = self.narrowed = False
        self.left_in = None
        for st in stages:
            carry, paths, env = self.stage(st, carry, paths, env)
        if env and self.left_in:
            self.source = _ENVIRONMENT
            carry = self.sink(stages[-1], True) or carry
        elif env and not (carry or self.narrowed or self.searching) and self.left_in is None:
            self.source = _DUMP
            carry = self.sink(stages[-1], True)
        self.env_grep = self.env_grep or self.searching
        self.searching, self.narrowed, self.left_in = outer
        if target:
            self.assign(target, carry)
            if paths:
                self.values[target] = _STORE_FILE
            return False, False
        return carry, paths

    def ps_assignment(self, st: _Stage) -> str:
        """Strip ``$x =`` from a PowerShell statement; the variable's name."""
        if not st.words or st.words[0].quoted:
            return ""
        m = re.fullmatch(r"\$(\w+:)?(\w+)(=?)(.*)", st.words[0].text, re.DOTALL)
        if m is None:
            return ""
        scope, name, glued, rest = m.groups()
        if glued:
            st.words[0] = _Word(rest, vars=[v.group(1) for v in _PS_VAR.finditer(rest)])
            st.words = st.words[0 if rest else 1:]
        elif len(st.words) > 1 and st.words[1].text == "=" and not rest:
            st.words = st.words[2:]
        elif len(st.words) > 1 and st.words[1].text.startswith("=") and not rest:
            st.words[1].text = st.words[1].text[1:]
            st.words = st.words[1:]
        else:
            return ""
        self.values[name] = self.text(st.words[0]) if len(st.words) == 1 else ""
        if (scope or "").lower() == "env:":
            self.export(name)
        return name

    def assign(self, name: str, secret: bool) -> None:
        (self.tainted.add if secret else self.tainted.discard)(name)
        self.export(name, self.allexport or name in self.exported)

    def export(self, name: str, on: bool = True) -> None:
        (self.exported.add if on else self.exported.discard)(name)
        (self.leaking.add if on and name in self.tainted else self.leaking.discard)(name)

    # ── words ────────────────────────────────────────────────────────────
    def text(self, w: _Word) -> str:
        """The word with the variables this command set filled in."""
        out = w.text
        for _ in range(2):
            room = _MAX_EXPANSION

            def value(m: "re.Match[str]") -> str:
                nonlocal room
                known = self.values.get(m.group(1)) or m.group(0)
                room -= len(known)
                return known if room >= 0 else m.group(0)

            out = _VAR_REF.sub(value, out)
        return out

    def carries(self, w: _Word, kinds: Tuple[str, ...] = ("cmd", "paren")) -> bool:
        """Whether the word expands to a secret."""
        hit = [self.run(script) for kind, script in w.subs if kind in kinds]
        return any(hit) or any(v in self.tainted for v in w.vars)

    def store_kind(self, w: _Word) -> str:
        """:func:`_store_path` of the word: variables filled in, from the
        directory the command changed to."""
        text = re.sub(r"^(?:-\w+:|if=)", "", self.text(w))
        if text.startswith("-"):
            return ""
        if text == "/proc/self/environ" and (self.leaking or self.injected):
            return "file"
        if self.copies and (text in self.copies or w.text in self.copies):
            return "file"
        if self.cwd and not re.match(r"[~/$]|[A-Za-z]:", text):
            text = f"{self.cwd}/{text}"
        return _store_path(text)

    def names(self, w: _Word) -> bool:
        """Whether the word names store files, itself or through a
        ``$(find …)`` / ``(gci …)`` in it. Its scripts must have run."""
        return bool(self.store_kind(w)) or any(
            self.lists.get(id(script), False) for kind, script in w.subs
            if kind in ("cmd", "paren"))

    def note_copy(self, w: _Word, name: str = "") -> None:
        """The file ``w`` (or ``name`` in it) now holds a value. The spelling
        is kept too: ``F=$(mktemp)`` has no known text."""
        for text in (w.text, self.text(w)):
            if _SUB not in text and text.lower() not in _NOWHERE:
                self.copies.add(f"{text.rstrip('/')}/{name}" if name else text)

    def is_secret_file(self, w: _Word, *, recursive: bool = False) -> bool:
        kind = self.store_kind(w)
        return kind == "file" or (kind != "dir" or recursive) and self.names(w)

    # ── one command ──────────────────────────────────────────────────────
    def stage(self, st: _Stage, carry: bool, paths: bool, env: bool
              ) -> Tuple[bool, bool, bool]:
        """``(output carries a secret, output lists store paths, output is an
        environment dump)`` for a command whose input had the given three."""
        for _fd, op, target in st.redirs:
            for _kind, script in target.subs:
                self.run(script)  # `< <(find …)`: its output is the input
                paths = paths or (op == "<" and self.lists[id(script)])
        if st.group is not None:
            outer = self.stdin
            if env and not (self.narrowed or self.searching) and self.left_in is None:
                self.source, carry = _DUMP, True  # `env | while read l; do echo "$l"; done`
            self.stdin = (carry or self.reads_secret_stdin(st)
                          or any([self.carries(w) for w in st.stdin_text]),
                          paths or any(self.names(w) for w in st.stdin_text))
            out = self.run(st.group, compound=st.compound)
            self.stdin = outer
            return self.sink(st, out), self.lists[id(st.group)], False
        first = 0
        while first < len(st.words) and self.bash_assignment(st.words[first]):
            first += 1
        words = st.words[first:]
        # `X=… program`: exported for that program only.
        only = [n for n in (w.text.partition("=")[0].rstrip("+") for w in st.words[:first])
                if words and n not in self.exported]
        for name in only:
            self.export(name)
        if not words:
            # `$(< file)` prints the file; plain assignments print nothing.
            return self.sink(st, self.reads_secret_stdin(st)), False, False
        out, out_paths, out_env = self.command(words, st, carry, paths, env)
        if out_env and not env:
            self.shown = self.tainted if self.dumps_all else self.leaking
            if self.injected:
                self.source, out = _INJECTED, True
            elif self.shown:
                self.source, out = _CAPTURED, True
        for name in only:
            self.export(name, False)
        return self.sink(st, out), out_paths, out_env

    def bash_assignment(self, w: _Word) -> bool:
        m = re.match(r"([A-Za-z_]\w*)\+?=", w.text)
        if m is None:
            return False
        self.values[m.group(1)] = w.text[m.end():]
        self.assign(m.group(1), self.carries(w))
        if any(self.lists[id(script)] for kind, script in w.subs if kind == "cmd"):
            self.values[m.group(1)] = _STORE_FILE
        return True

    def reads_secret_stdin(self, st: _Stage) -> bool:
        if any(op == "<" and self.is_secret_file(t) for _fd, op, t in st.redirs):
            self.source = "a file that holds a stored secret"
            return True
        if any(op == "<" and _proc_environ(self.text(t)) for _fd, op, t in st.redirs):
            self.source = _DUMP
            return True
        # `while read -r l; do …; done < <(env)`
        return any(op == "<" and self.carries(t, ("proc",)) for _fd, op, t in st.redirs)

    def sink(self, st: _Stage, secret: bool) -> bool:
        """Apply the stage's redirects: what is left on stdout."""
        if not secret:
            return False
        where = "out"
        for fd, op, target in st.redirs:
            if op.startswith("<") or fd not in ("", "1"):
                continue
            to = self.text(target).lower()
            if op == ">&" and to in ("1", "2"):
                where = "tty" if to == "2" else where
            elif to in _TTY:
                where = "tty"
            elif to not in _STDOUT:
                where = "file"
                if self.source not in (_DUMP, _PY_DUMP):  # `env > before; diff before after`
                    self.note_copy(target)
        if where == "tty":
            self.printed = self.printed or self.source
        return where == "out"

    def command(self, words: List[_Word], st: _Stage, carry: bool, paths: bool,
                env: bool) -> Tuple[bool, bool, bool]:
        words = _with_env_string_split(words)
        first = _verb(words[0])
        if first in ("env", "printenv", "set") and _no_operand(first, words[1:]) and (
                first != "set" or len(words) == 1):
            self.dumps_all = first == "set" and not self.powershell
            # PowerShell's `set` is Set-Variable.
            return False, False, not (first == "set" and self.powershell or any(
                w.text in _NOT_THE_ENV for w in words[1:]))
        xargs = any(_verb(w) == "xargs" for w in words[:4])
        if env and first == "xargs":
            self.dumps_all = False
            peeled = bcw.peel_to_command([w.text or _SUB for w in words])
            if peeled is None or bcw.command_basename(peeled[0][0]) in _ECHO:
                return False, False, True  # `env | xargs -n1 echo`
        if first == "for" and len(words) > 3:
            self.loop_variable(words[1].text, words[3:])
            return False, False, False
        if words[0].subs or first in _PS_CONTROL or words[0].text.startswith(("$", "[")) \
                or (words[0].quoted and len(words) == 1):
            return self.ps_expression(words, first, carry, paths)
        # An empty argument (`read -d ''`) must keep its place.
        peeled = bcw.peel_to_command([w.text or _SUB for w in words])
        if peeled is None:  # wrappers with no command: `sudo env`, `env A=1`
            self.dumps_all = False
            return False, False, _bare_env(words)
        words = words[len(words) - len(peeled[0]):]
        verb, args = _verb(words[0]), words[1:]
        if verb == "printenv" and all(a.text.startswith("-") for a in args):
            self.dumps_all = False  # `sudo printenv`
            return False, False, not any(a.text in _NOT_THE_ENV for a in args)

        if verb in _DECLARE:
            named = [w for w in args if not w.text.startswith("-")]
            flags = _short_flags(args)
            exports = verb == "export" or "x" in flags
            for w in named:
                name = w.text if not self.bash_assignment(w) else w.text.partition("=")[0].rstrip("+")
                if exports:
                    self.export(name, "n" not in flags)
            self.dumps_all = not exports
            if named and "p" in flags and any(w.text in self.tainted for w in named):
                self.source = _CAPTURED
                return True, False, False
            return False, False, not named and re.search("[fF]", flags) is None
        if verb == "unset":
            for w in args:
                self.assign(w.text, False)
                self.export(w.text, False)
            return False, False, False
        if verb == "set":
            for a, b in zip(args, [*args[1:], _Word()]):
                if re.fullmatch(r"[-+][a-z]*a[a-z]*", a.text) or b.text == "allexport":
                    self.allexport = a.text.startswith("-")
        if verb in _REMOVERS:
            for w in args:
                self.export(_ENV_ITEM.sub(r"\1", w.text), False)
        if verb in _CHANGE_DIR:
            to = self.text(args[0]) if args else ""
            self.cwd = to.rstrip("/\\") if _store_path(to) else ""
            return False, False, False
        if verb in _READS_NAMES:
            secret = (carry or self.reads_secret_stdin(st)
                      or any(self.carries(w) for w in st.stdin_text))
            paths = paths or any(self.names(w) for w in st.stdin_text)
            named = [w for w in args if not w.text.startswith("-")]
            if not any(re.fullmatch(r"[A-Za-z_]\w*", w.text) for w in named):
                # No name given: bash fills its own.
                named = [_Word(text="REPLY" if verb == "read" else "MAPFILE")]
                args = [*args, *named]
            # `IFS='=' read -r name value`: only the last one holds the value.
            clean = 1 if len(named) > 1 and self.source == _DUMP and "=" in self.values.get("IFS", "") else 0
            for i, w in enumerate(named):
                if secret:
                    self.assign(w.text, i >= clean)
            for w in args:
                if paths and not w.text.startswith("-"):
                    self.values[w.text] = _STORE_FILE
            return False, False, False
        if verb == "cmd" and [a.text.lower() for a in args[1:]] == ["set"]:
            self.dumps_all = False
            return False, False, True
        if paths and (xargs or (self.powershell and verb in _PS_FILE_READERS)):
            args = _with_file(args, append=True)
        inner = self.inner_command(verb, args, st)
        if inner is not None:
            return inner, False, False
        if verb == "vct" and args and args[0].text == "exec":
            return self.vct_exec(args[1:], st), False, False

        if verb in _COPIERS:
            self.copied(args)
        # Every argument is walked, so a `$(…)` in any of them is seen.
        in_args = [self.carries(w) for w in args]
        proc = [self.carries(w, ("proc",)) for w in args]
        out = self.is_source(verb, args, st) or (verb in _ECHO and any(in_args))
        if verb in _FOREACH:
            self.assign("_", carry)
            self.values["_"] = _STORE_FILE if paths else ""
            blocks = [self.run(s) for w in args for k, s in w.subs if k == "block"]
            out = out or any(blocks)
        if verb in _FILTERS:
            piped = (carry or any(proc) or any(self.carries(w) for w in st.stdin_text)
                     or self.reads_secret_stdin(st))
            if piped and not self.hides_value(verb, args):
                out = True
                if verb in ("tee", "tee-object") and any(
                        self.text(a).lower() in _TTY for a in args):
                    self.printed = self.printed or self.source
        env = env and verb in _FILTERS | _FOREACH and not (
            self.hides_value(verb, args) or _names_only(verb, args))
        if not env:
            self.searching = False  # `… | wc -l`, `… | sed 's/=.*/=…/'`
        elif verb in _PATTERN_FIRST | _FOREACH | {"where-object", "where", "?"}:
            self.search_env(verb, args)
        if verb in _LIST_ENV and any(
                re.fullmatch(r"env:[\\/]?\*?", a.text, re.IGNORECASE) for a in args):
            env, self.dumps_all = True, False
        return out, self.lists_store(verb, args) or (paths and verb in _FILTERS), env

    def search_env(self, verb: str, args: List[_Word]) -> None:
        """A search of an environment dump: for a secret-shaped name, or for
        everything except some names."""
        texts = [t for w in args for t in _all_text(w)]
        bash_grep = verb in _GREPS - _WINDOWS_GREPS
        if (bash_grep and ("v" in _short_flags(args) or "--invert-match" in texts)) or any(
                re.fullmatch(r"(?i)-[ic]?not(?:match|like)|/v", t) for t in texts):
            if not self.narrowed:
                pattern = " ".join(texts)
                if not bash_grep or "i" in _short_flags(args) or "--ignore-case" in texts:
                    pattern = pattern.upper()
                was = _MUST_LEAVE_OUT if self.left_in is None else self.left_in
                self.left_in = frozenset(n for n in was if n not in pattern)
            return
        self.searching = self.searching or any(map(_SECRET_NAME.search, texts))
        if _narrows(verb, args):
            self.narrowed, self.left_in = True, None

    def misses(self, args: List[_Word]) -> bool:
        """``env | grep PROXY`` where no variable holding a secret is called
        that. Only plain words are judged; anything else may match."""
        pattern = [a.text for a in args if not a.text.startswith("-")]
        flags = [a.text for a in args if a.text.startswith("-")]
        if len(pattern) != 1 or len(pattern[0]) > 200 or len(self.shown) > 50 or any(
                re.fullmatch(r"-[iEFhn]+", f) is None for f in flags):
            return False
        looked_for = [w.strip("^=") for w in re.split(r"\\?[|()]", pattern[0]) if w.strip("^=")]
        return bool(looked_for) and all(
            re.fullmatch(r"\w{3,}", w) and not any(w.lower() in n.lower() for n in self.shown)
            for w in looked_for)

    def copied(self, args: List[_Word]) -> None:
        """``cp SECRET… TO``: the copy is a file of the store too."""
        files = [a for a in args if not a.text.startswith("-")]
        for a in files[:-1]:
            if self.is_secret_file(a) and not self.store_kind(files[-1]):
                name = re.split(r"[\\/]", self.text(a))[-1]
                self.note_copy(files[-1])
                self.note_copy(files[-1], name)

    def lists_store(self, verb: str, args: List[_Word]) -> bool:
        if verb not in _LISTERS:
            return False
        where = _find_roots(args) if verb == "find" else args
        if verb not in _ECHO and all(a.text.startswith("-") for a in where):
            return bool(self.cwd)  # `ls` in the store
        return any(self.names(a) for a in where)

    def loop_variable(self, name: str, items: List[_Word]) -> None:
        self.assign(name, any([self.carries(w) for w in items]))
        self.values[name] = next(
            (t for t in map(self.text, items) if _store_path(t)),
            _STORE_FILE if any(self.names(w) for w in items) else "")

    # ── commands that run another command ────────────────────────────────
    def inner_command(self, verb: str, args: List[_Word], st: _Stage) -> Optional[bool]:
        """Whether the command ``verb`` runs prints a secret; None when it
        runs none."""
        if verb in _SHELLS:
            for i, a in enumerate(args):
                if re.fullmatch(r"-[A-Za-z]*c", a.text) and i + 1 < len(args):
                    return self.run_bash(args[i + 1].text, args[i + 2:])
            files = [a for a in args if not a.text.startswith("-")]
            if not files:
                return any([self.run(_Bash(w.text).parse()) for w in st.stdin_text])
            if "n" in _short_flags(args[:args.index(files[0])]):
                return False  # a syntax check
            return self.rerun(args[args.index(files[0]):], st)
        if verb == "eval":
            return self.run(_Bash(" ".join(a.text for a in args)).parse())
        if verb == "lean-ctx" and args and args[0].text in ("-c", "bypass"):
            return self.run(_Bash(args[-1].text).parse())
        if verb in _POWERSHELLS:
            for i, a in enumerate(args):
                flag = a.text.lower()
                if flag in ("-command", "-c") and i + 1 < len(args):
                    return self.run_powershell(" ".join(w.text for w in args[i + 1:]))
                if flag in ("-file", "-f") and i + 1 < len(args):
                    return self.rerun(args[i + 1:], st)
            return False
        if verb in ("invoke-expression", "iex"):
            return self.run_powershell(" ".join(a.text for a in args))
        if verb == "cmd" and args and args[0].text.lower() in ("/c", "//c", "/k"):
            if len(args) == 2:
                return self.run_powershell(args[1].text)
            return self.rerun(args[1:], st)
        if verb in _RUNNERS and args and args[0].text == "run":
            at = next((i for i, a in enumerate(args) if _PYTHON.fullmatch(_verb(a))), None)
            return None if at is None else self.rerun(args[at:], st)
        if verb in _ONE_LINERS or verb in _NODES:
            for a, code in zip(args, args[1:]):
                if re.fullmatch(r"-(?:e|p|r|pe|ne|we|-eval|-print)", a.text) and (
                        (_node_prints_environment(code.text) if verb in _NODES
                         else _ONE_LINERS[verb].search(code.text))
                        or "p" in a.text and verb == "node" and _NODE_PRINTS.match(code.text)):
                    self.source = _PY_DUMP
                    return True
            return None
        if _PYTHON.fullmatch(verb):
            for i, a in enumerate(args):
                if a.text in ("-X", "-W") or i and args[i - 1].text in ("-X", "-W"):
                    continue
                if a.text == "-c" and i + 1 < len(args):
                    return self.python(args[i + 1].text)
                if a.text == "-m":
                    return None
                if not a.text.startswith("-"):
                    return None
            return any([self.python(w.text) for w in st.stdin_text])
        return None

    def rerun(self, words: List[_Word], st: _Stage) -> bool:
        bare = _Stage(words=words, redirs=[r for r in st.redirs if r[1] == "<"],
                      stdin_text=st.stdin_text)
        if self.reruns >= _MAX_RERUNS:
            text = " ".join(w.text for w in words)
            if self.injected and _ENV_WORD.search(text):
                raise _TooDeep
            _leave_unread(text)
            return False
        self.reruns += 1
        try:
            return bool(words) and self.pipeline([bare])[0]
        finally:
            self.reruns -= 1

    def vct_exec(self, args: List[_Word], st: _Stage) -> bool:
        split = next((i for i, a in enumerate(args) if a.text == "--"), None)
        if split is None:
            return False
        for a in args[:split]:
            m = re.fullmatch(r"(?:--secret=)?[\w.-]+=([A-Za-z_]\w*)", a.text)
            if m:
                self.assign(m.group(1), True)
        child = args[split + 1:]
        outer, self.injected = self.injected, True
        try:
            return self.rerun(child, st)
        finally:
            self.injected = outer

    def python(self, code: str) -> bool:
        if _python_prints_secret(
                code, self.tainted if self.injected else self.leaking or None):
            self.source = "python code that prints a stored secret"
            return True
        if _python_prints_environment(code):
            self.source = _PY_DUMP
            return True
        return False

    # ── PowerShell expressions and control flow ──────────────────────────
    def ps_foreach(self, header: _Word) -> None:
        """``foreach ($x in …)``: what ``$x`` holds in the block."""
        for _kind, script in header.subs:
            head = script[0][0].words if script else []
            if len(head) < 3 or head[1].text.lower() != "in":
                continue
            name = head[0].text.lstrip("$")
            script[0][0].words = items = head[2:]
            secret = self.run(script)
            self.loop_variable(name, items)
            if secret:
                self.assign(name, True)
            if self.lists[id(script)]:
                self.values[name] = _STORE_FILE

    def ps_expression(self, words: List[_Word], first: str, carry: bool, paths: bool
                      ) -> Tuple[bool, bool, bool]:
        """A statement that is not a command: ``$x``, ``(…)``, ``if (…) {…}``,
        ``[Type]::Method(…)``."""
        head = words[0]
        if carry:
            self.assign("_", True)
        if first == "foreach" and len(words) > 1:
            self.ps_foreach(words[1])
            words = [head, *words[2:]]
        ran = [[(kind, self.run(script)) for kind, script in w.subs] for w in words]
        blocks = any(hit for subs in ran for kind, hit in subs if kind == "block")
        if first in _PS_CONTROL:  # a condition is tested, not printed
            return blocks, False, False
        if _DOTNET_READ.search(head.text):
            inner = [w for a in words for _k, s in a.subs for p in s for t in p for w in t.words]
            if any(self.is_secret_file(w) for w in inner):
                self.source = "a file that holds a stored secret"
                return True, False, False
        if re.search(r"GetEnvironmentVariables$", head.text, re.IGNORECASE):
            self.dumps_all = False
            names = any(re.match(r"\.(?:keys|count)\b", w.text, re.IGNORECASE) for w in words[1:])
            return False, False, not names
        if _DOTNET_WRITE.search(head.text):
            return any(hit for subs in ran for _k, hit in subs), False, False
        member = words[1].text if len(words) > 1 else ""
        if member and (not member.startswith(".") or re.match(
                r"\.(?:length|count|name|keys?)\b", member, re.IGNORECASE)):
            return blocks, False, False
        value = any(hit for _k, hit in ran[0]) or (
            not head.text.startswith("[") and any(v in self.tainted for v in head.vars))
        return blocks or value, self.names(head), False

    # ── sources and filters ──────────────────────────────────────────────
    def is_source(self, verb: str, args: List[_Word], st: _Stage) -> bool:
        """Its arguments' own scripts must have run (:meth:`carries`)."""
        if _asks_git_credential(verb, args):
            self.source = _GIT_CREDENTIAL
            return True
        if verb in ("vct_secrets_resolve.sh", "vct_secrets_resolve.ps1"):
            if len(args) < 2 or args[0].text == "resolve-project":
                return False
            self.source = f"`{verb}`"
            return True
        if verb == "printenv" and self.injected:
            self.source = "`printenv` under `vct exec`"
            return True
        if self.leaking and (verb == "printenv" and any(a.text in self.leaking for a in args)
                             or verb in _LIST_ENV | _PS_FILE_READERS and any(
                                 _ENV_ITEM.sub(r"\1", a.text) in self.leaking for a in args
                                 if _ENV_ITEM.fullmatch(a.text))):
            self.source = _CAPTURED
            return True
        if verb == "vct" and args and args[0].text == "get":
            if any(a.text in ("-h", "--help") for a in args):
                return False
            self.source = "`vct get`"
            return True
        if verb in _HTTP and any(_ENV_ROUTE.search(self.text(a)) for a in args):
            if not self.http_prints(verb, args):
                return False
            self.source = "the hub's `/env` route"
            return True
        if verb == "find":
            texts = [a.text for a in args]
            run = next((i for i, t in enumerate(texts)
                        if t in ("-exec", "-execdir", "-ok", "-okdir")), None)
            if run is None or not self.lists_store(verb, args):
                return False
            child = [a for a in args[run + 1:] if a.text not in (";", "+")]
            return self.rerun(_with_file(child), st)
        if verb not in _FILTERS or verb in ("tr", "tee", "tee-object"):
            return False
        files = args
        if verb in _PATTERN_FIRST and not any(
                re.match(r"-(?:e|f|-regexp|-file|(?i:pattern|path))\b", a.text) for a in args):
            plain = [a for a in args if not a.text.startswith("-")
                     and not (verb in _GREPS and a.text.isdigit())]  # `-A 3`
            files = [a for a in args if not plain or a is not plain[0]]
        recursive = verb in ("rg", "ag", "ack") or (
            verb in _GREPS and (re.search("[rR]", _short_flags(args)) is not None
                                or any(a.text.startswith("--recursive") for a in args)))
        if not (self.leaking or self.injected) and any(
                _proc_environ(self.text(a)) for a in files):
            self.source = _DUMP
            return not self.hides_value(verb, args)
        if any(self.is_secret_file(a, recursive=recursive) for a in files) \
                and not self.hides_value(verb, args):
            self.source = "a file that holds a stored secret"
            return True
        return False

    def http_prints(self, verb: str, args: List[_Word]) -> bool:
        texts = [self.text(a) for a in args]
        if verb == "wget":  # writes a file unless told otherwise
            joined = " ".join(texts)
            return re.search(r"(?:^|\s)-\w*O\s*-(?:\s|$)|--output-document[= ]-", joined) is not None
        for i, t in enumerate(texts):
            m = re.fullmatch(r"-[a-zA-Z]*o(.*)|--output(?:=(.*))?|-outfile(.*)", t,
                             re.IGNORECASE if verb not in ("curl",) else 0)
            if m and not t.startswith("--output-dir"):
                to = next((g for g in m.groups() if g), None) or (
                    texts[i + 1] if i + 1 < len(texts) else "-")
                return to in _STDOUT or to in _TTY
            if t in ("-I", "--head", "-O", "--remote-name"):
                return False
        return True

    def hides_value(self, verb: str, args: List[_Word]) -> bool:
        """Whether this filter's output says something ABOUT its input rather
        than repeating it (``grep -q``, ``jq keys``, a redacting ``sed``)."""
        texts = [a.text for a in args]
        flags = _short_flags(args)
        if verb in _GREPS:
            if self.source in (_INJECTED, _CAPTURED) and _names_only(verb, args):
                return True
            if self.source == _CAPTURED and self.misses(args):
                return True
            if self.source == _DUMP and (_names_only(verb, args) or (
                    "v" not in flags and _narrows(verb, args)
                    and not any(map(_SECRET_NAME.search, texts)))):
                return True  # `bash -c env | grep PATH`
            if self.source == _GIT_CREDENTIAL and all(
                    re.fullmatch(r"-[iEFhn]+|\^(?:username|host|protocol|path)=?", t) for t in texts):
                return True  # `git credential fill | grep '^username='`
            if "v" in flags and self.source == _GIT_CREDENTIAL and any(
                    "password" in t.lower() for t in texts):
                return True  # `git credential fill | grep -v '^password='`
            if verb in _WINDOWS_GREPS:
                flags = ""  # whole words there: `-CaseSensitive` is no `-c`
            return re.search("[qcl]" if verb == "rg" else "[qclL]", flags) is not None or any(
                re.match(r"--(?:quiet|silent|count|files-with|files-without)|-quiet$", t, re.I)
                for t in texts)
        if verb == "sed":
            return "i" in flags or any(_REDACTING_SED.match(t) for t in texts)
        if verb in ("select-object", "select"):
            return [t.lower() for t in texts if t.lower() not in ("-property", "-expandproperty")
                    ] in (["name"], ["key"])
        if verb in ("jq", "yq"):
            program = next((t for t in texts if not t.startswith("-")), "")
            return _JQ_NAMES_ONLY.match(program) is not None
        if verb == "cut":
            joined = " ".join(texts)
            return re.search(r"-d\s*=", joined) is not None and re.search(
                r"-f\s*1(?!\d|[-,])", joined) is not None
        if verb in ("awk", "gawk", "mawk"):
            return any(t.startswith("-F=") or t == "=" for t in texts) and any(
                re.fullmatch(r"\s*\{\s*print\s+\$1\s*;?\s*\}\s*", t) for t in texts)
        return False


def _names_only(verb: str, args: List[_Word]) -> bool:
    """``env | grep -o '^[A-Z_]*'``, ``… '^[^=]*'``: matches that stop before
    the ``=``. ``gci env: | % { $_.Name }``: a block that uses only the name."""
    if verb in _FOREACH:
        block = " ".join(t for w in args for t in _all_text(w))
        return re.search(r"\$_\.(?:name|key)\b", block, re.IGNORECASE) is not None and re.search(
            r"\$_(?!\.(?:name|key)\b)|\$\{_|psitem|value", block, re.IGNORECASE) is None
    patterns = [a.text for a in args if not a.text.startswith("-")]
    return (verb in _GREPS - _WINDOWS_GREPS and "o" in _short_flags(args) and bool(patterns)
            and all(p.startswith("^") and not re.search(r"[.=\\]|\[\^", p.replace("[^=]", ""))
                    for p in patterns))


def _narrows(verb: str, args: List[_Word]) -> bool:
    """Whether the filter keeps only the lines with some word in them: ``grep
    PATH``, ``sed -n '/PATH/p'``, ``awk '/PATH/'``. ``grep .`` keeps them all."""
    texts = [t for w in args for t in _all_text(w) if len(t) <= 500]
    if verb in _GREPS - _WINDOWS_GREPS:
        plain = [a.text for a in args if not a.text.startswith("-") and not a.text.isdigit()]
        given = [b.text for a, b in zip(args, args[1:]) if a.text in ("-e", "--regexp")]
        if any(re.fullmatch(r"-\w*f|--file.*", a.text) for a in args):
            return False  # patterns this guard does not see
        # Every alternative must ask for a word: `PATH|` matches every line.
        wanted = [w for p in given or plain[:1] for w in re.split(r"\\?\|", p)]
        return bool(wanted) and all(re.search(r"\w{2,}|\$", w) for w in wanted)
    if verb in _GREPS or verb in ("where-object", "where", "?"):
        return any(re.search(r"\w{2,}", t) for t in texts if not t.startswith("-"))
    if verb == "sed":
        return "n" in _short_flags(args) and any(
            re.match(r"\s*/[^/]*\w{2,}[^/]*/I?\s*p", t) for t in texts)
    return verb in ("awk", "gawk", "mawk") and any(
        re.match(r"(?!\s*!)[^{]*(?:(?<!!)~\s*|^\s*)/[^/]*\w{2,}[^/]*/|[^{]*==\s*\"\w", t) for t in texts)


def _proc_environ(path: str) -> bool:
    """``/proc/self/environ``, however it is spelled (``//proc/./self/…``)."""
    return path.startswith("/") and _PROC_ENVIRON.fullmatch(
        "/" + posixpath.normpath(path).lstrip("/")) is not None


def _with_env_string_split(words: List[_Word]) -> List[_Word]:
    """``env -S 'printenv -0'`` as the words it means."""
    at = 0
    while at < len(words) and _verb(words[at]) != "env":
        if _verb(words[at]) not in bcw.WRAPPER_VERBS and not words[at].text.startswith("-"):
            return words
        at += 1
    split = bcw.env_split_string([w.text for w in words[at:]])
    if split is None:
        return words
    return words[:at + split[0]] + [_Word(text=t) for t in split[2]] + words[at + split[1]:]


def _no_operand(verb: str, args: List[_Word]) -> bool:
    """No word but options (and, for ``env``, their values: ``env -u X``)."""
    left = [a.text for i, a in enumerate(args)
            if not a.text.startswith("-") and not (
                verb == "env" and i and args[i - 1].text in bcw.ENV_VALUE_OPTS)]
    return not left


def _bare_env(words: List[_Word]) -> bool:
    """``sudo env``, ``env A=1``: an ``env`` left without a command to run
    prints the environment. ``command -v env`` looks it up."""
    at = next((i for i, w in enumerate(words) if _verb(w) == "env"), None)
    return at is not None and not any(w.text in ("-v", "-V") for w in words[:at]) \
        and not any(w.text in _NOT_THE_ENV for w in words[at + 1:])


def _takes_stdin(st: _Stage) -> bool:
    """Whether the first command of a loop or group reads that group's input:
    ``read``, ``xargs``, or a filter given no file."""
    words = [w for w in st.words if not re.match(r"[A-Za-z_]\w*=", w.text)]
    if not words:
        return st.group is not None
    verb = _verb(words[0])
    files = sum(not w.text.startswith("-") for w in words[1:])
    return verb in _READS_NAMES or verb == "xargs" or (
        verb in _FILTERS and files <= (verb in _PATTERN_FIRST))


def _asks_git_credential(verb: str, args: List[_Word]) -> bool:
    """``git credential fill``, ``git credential-X get``, ``git-credential-X
    get``: what git asks a helper, and the answer holds the password."""
    texts = [a.text for a in args]
    if verb == "git":
        at = next((i for i, t in enumerate(texts) if re.fullmatch(r"credential(?:-[\w-]+)?", t)), None)
        if at is None:
            return False
        verb, texts = "git-" + texts[at], texts[at + 1:]
    if verb == "git-credential":
        return texts[:1] == ["fill"]
    return verb.startswith("git-credential-") and "get" in texts


def _find_roots(args: List[_Word]) -> List[_Word]:
    """Where ``find`` looks: its arguments before the first test."""
    first = next((i for i, a in enumerate(args)
                  if a.text.startswith(("-", "(", "!")) and a.text not in ("-H", "-L", "-P")),
                 len(args))
    return args[:first]


def _with_file(args: List[_Word], *, append: bool = False) -> List[_Word]:
    """The arguments with a store file where ``{}`` stands, or (``append``)
    also at the end: how ``find -exec`` and ``xargs`` hand names over."""
    out = [_Word(a.text.replace("{}", _STORE_FILE), a.quoted, a.subs, a.vars)
           if "{}" in a.text else a for a in args]
    return [*out, _Word(_STORE_FILE)] if append else out


def _all_text(w: _Word) -> List[str]:
    """The word's text and that of every word nested in it."""
    out = [w.text]
    for _kind, script in w.subs:
        for pipe in script:
            for st in pipe:
                for inner in st.words:
                    out += _all_text(inner)
    return out


# ─── Python code ─────────────────────────────────────────────────────────

_PY_KEEP_FUNCS = frozenset({"str", "repr", "format", "ascii", "bytes", "dumps",
                            "b64encode", "hexlify", "join", "dict", "list"})
_PY_KEEP_METHODS = frozenset({"strip", "rstrip", "lstrip", "encode", "decode", "upper",
                              "lower", "replace", "format", "join", "split", "read",
                              "read_text", "read_bytes", "json", "hex", "readlines"})
_PY_PATH_FUNCS = frozenset({"Path", "PurePath", "expanduser", "expandvars", "resolve", "absolute",
                            "abspath", "realpath", "join", "joinpath", "str", "fspath"})
_PY_LISTERS = frozenset({"iterdir", "glob", "rglob", "iglob", "listdir", "scandir", "sorted", "list"})
_PY_LOG_METHODS = frozenset({"debug", "info", "warning", "error", "critical", "exception"})
_PY_WHOLE_FUNCS = frozenset({"str", "repr", "dict", "dumps", "pformat", "format",
                             "list", "sorted", "tuple", "set"})


def _python_tree(code: str) -> Optional[ast.Module]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # the code's own, on the hook's stderr
            return ast.parse(code.strip())
    except (SyntaxError, ValueError, RecursionError):
        return None  # python would not run it either


def _py_name(e: Optional[ast.expr]) -> str:
    return e.id if isinstance(e, ast.Name) else (e.attr if isinstance(e, ast.Attribute) else "")


def _py_writes(node: ast.Call) -> bool:
    """Whether the call writes its arguments to the terminal."""
    writes = _py_name(node.func) in ("print", "pprint", "pp") and not any(
        k.arg == "file" and _py_name(k.value) not in ("stdout", "stderr") for k in node.keywords)
    if isinstance(node.func, ast.Attribute):
        to = _py_name(node.func.value)
        writes = writes or node.func.attr == "write" and to in ("stdout", "stderr", "buffer") \
            or node.func.attr in _PY_LOG_METHODS and to in ("logging", "logger", "log")
    return writes


def _python_prints_secret(code: str, injected: Optional[set] = None) -> bool:
    """Whether this python source prints ``agent_secrets.get(…)`` or what a
    file of the store holds (directly, or through a variable). ``injected``:
    the environment variables that hold secrets, when some do."""
    if not ("agent_secrets" in code or ".vct-secrets" in code
            or injected is not None and "env" in code):
        return False
    tree = _python_tree(code)
    if tree is None:
        return False
    readers = ("get", "lookup_stored")
    getters: set = set()             # `get(…)` imported from agent_secrets
    modules = {"agent_secrets"}      # `agent_secrets.get(…)`, under any alias
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("agent_secrets"):
            getters |= {a.asname or a.name for a in node.names if a.name in readers}
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            modules |= {a.asname for a in node.names
                        if a.asname and a.name.endswith("agent_secrets")}
    tainted: set = set()
    paths: Dict[str, str] = {}       # variables that hold a path in the store

    name_of = _py_name

    def path(e: Optional[ast.expr]) -> str:
        """The path the expression spells, ``?`` for a part not known here."""
        if isinstance(e, ast.Constant):
            return e.value if isinstance(e.value, str) else "?"
        if isinstance(e, ast.Name):
            return paths.get(e.id, "?")
        if isinstance(e, ast.JoinedStr):
            return "".join(path(v.value if isinstance(v, ast.FormattedValue) else v)
                           for v in e.values)
        if isinstance(e, ast.BinOp):
            return path(e.left) + ("/" if isinstance(e.op, ast.Div) else "") + path(e.right)
        if isinstance(e, ast.Call) and name_of(e.func) in _PY_PATH_FUNCS:
            parts = [path(a) for a in e.args]
            if isinstance(e.func, ast.Attribute) and name_of(e.func.value) not in ("os", "path"):
                parts.insert(0, path(e.func.value))
            return "/".join(parts)
        return "?"

    def in_store(e: Optional[ast.expr], kinds: Tuple[str, ...] = ("file",)) -> bool:
        return _store_path(path(e)) in kinds

    def from_env(e: ast.expr) -> bool:
        """``os.environ``, or one secret variable of it."""
        if injected is None:
            return False
        if isinstance(e, ast.Subscript) and name_of(e.value) == "environ":
            key: Optional[ast.expr] = e.slice
        elif isinstance(e, ast.Call) and (name_of(e.func) == "getenv" or (
                isinstance(e.func, ast.Attribute) and name_of(e.func.value) == "environ"
                and e.func.attr == "get")):
            key = e.args[0] if e.args else None
        else:
            return name_of(e) == "environ"
        return not isinstance(key, ast.Constant) or key.value in injected

    def carries(e: Optional[ast.expr]) -> bool:
        if e is None:
            return False
        if isinstance(e, ast.Name) and e.id in tainted or from_env(e):
            return True
        if isinstance(e, ast.Call):
            name = name_of(e.func)
            if isinstance(e.func, ast.Name) and name in getters:
                return True
            if name == "open" and isinstance(e.func, ast.Name):
                return bool(e.args) and in_store(e.args[0])
            if isinstance(e.func, ast.Attribute):
                of = e.func.value
                if name in readers and name_of(of) in modules:
                    return True
                if name in ("read_text", "read_bytes", "open") and in_store(of):
                    return True
                if name in _PY_KEEP_METHODS and carries(of):
                    return True
            return name in _PY_KEEP_FUNCS and any(carries(a) for a in e.args)
        if isinstance(e, ast.JoinedStr):
            return any(carries(v.value) for v in e.values if isinstance(v, ast.FormattedValue))
        if isinstance(e, ast.BinOp):
            return carries(e.left) or carries(e.right)
        if isinstance(e, ast.IfExp):
            return carries(e.body) or carries(e.orelse)
        if isinstance(e, ast.BoolOp):
            return any(carries(v) for v in e.values)
        if isinstance(e, (ast.Tuple, ast.List)):
            return any(carries(v) for v in e.elts)
        if isinstance(e, ast.Dict):
            return any(carries(v) for v in e.values)
        if isinstance(e, ast.Subscript) and name_of(e.value) == "environ":
            return False  # one variable that holds no secret
        if isinstance(e, (ast.Subscript, ast.Starred, ast.NamedExpr)):
            return carries(e.value)
        return False

    def lists(e: ast.expr) -> bool:
        """``STORE.iterdir()``, ``os.listdir(STORE)``, ``sorted(…)`` of one."""
        if not isinstance(e, ast.Call):
            return False
        of = [*e.args, *([e.func.value] if isinstance(e.func, ast.Attribute) else [])]
        return name_of(e.func) in _PY_LISTERS and any(
            in_store(x, ("file", "dir")) or lists(x) for x in of)

    def bind(target: Optional[ast.AST], value: ast.expr, *, loop: bool = False) -> None:
        names = [n.id for n in ast.walk(target) if isinstance(n, ast.Name)] if target else []
        if carries(value):
            tainted.update(names)
        elif loop and lists(value):
            paths.update(dict.fromkeys(names, _STORE_FILE))
        elif not loop and in_store(value, ("file", "dir")):
            paths.update(dict.fromkeys(names, path(value)))

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                bind(target, node.value)
        elif isinstance(node, ast.NamedExpr):
            bind(node.target, node.value)
        elif isinstance(node, ast.withitem):
            bind(node.optional_vars, node.context_expr)
        elif isinstance(node, (ast.For, ast.comprehension)):
            bind(node.target, node.iter, loop=True)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _py_writes(node) and any(carries(a) for a in node.args):
            return True
    return False


def _node_prints_environment(code: str) -> bool:
    """``console.log(process.env)``, also through a variable or its entries."""
    copies = {m.group(1) for m in _NODE_COPIES.finditer(code)}
    return any(all(name is None or name in copies for name in m.groupdict().values())
               for m in _NODE_WRITES.finditer(code))


def _python_prints_environment(code: str) -> bool:
    """``print(os.environ)``, ``print(json.dumps(dict(os.environ)))``. Its names
    (``print(list(os.environ))``) and one variable of it pass."""
    tree = _python_tree(code) if "environ" in code else None

    def whole(e: Optional[ast.expr]) -> bool:
        if isinstance(e, ast.Call):
            name = _py_name(e.func)
            if name in ("copy", "items", "values") and isinstance(e.func, ast.Attribute):
                return whole(e.func.value)
            # Over the mapping itself these give the names.
            return name in _PY_WHOLE_FUNCS and (
                any(whole(a) for a in e.args if isinstance(a, ast.Call) or name not in (
                    "list", "sorted", "tuple", "set"))
                or any(k.arg is None and whole(k.value) for k in e.keywords))
        if isinstance(e, ast.Dict):  # `{**os.environ}`
            return any(k is None and whole(v) for k, v in zip(e.keys, e.values))
        if isinstance(e, ast.JoinedStr):
            return any(whole(v.value) for v in e.values if isinstance(v, ast.FormattedValue))
        if isinstance(e, ast.Starred):
            return isinstance(e.value, (ast.Call, ast.ListComp, ast.GeneratorExp)) and whole(e.value)
        if isinstance(e, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            return loops_over_all(e) and shows(e.elt, *loop_names(e.generators[0]))
        if isinstance(e, ast.DictComp):
            return loops_over_all(e) and shows(e.value, *loop_names(e.generators[0]))
        if isinstance(e, ast.BinOp) and isinstance(e.op, ast.BitOr):  # `os.environ | {…}`
            return whole(e.left) or whole(e.right)
        return _py_name(e) in ("environ", "environb") or isinstance(e, ast.Name) and e.id in copies

    def loop_names(loop: "ast.For | ast.comprehension") -> Tuple[str, str]:
        """The loop's value and its key. One name alone is the key, or over
        ``.values()`` / ``.items()`` the value."""
        names = [n.id for n in ast.walk(loop.target) if isinstance(n, ast.Name)] or [""]
        alone = len(names) == 1 and any(isinstance(n, ast.Attribute) and n.attr in ("values", "items")
                                        for n in ast.walk(loop.iter))
        return names[-1], "" if alone else names[0]

    def loops_over_all(e: "ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp") -> bool:
        """One loop over the whole environment, with nothing left out."""
        loop = e.generators[0]
        return len(e.generators) == 1 and not loop.ifs and (
            whole(loop.iter) or isinstance(loop.iter, ast.Call) and any(whole(a) for a in loop.iter.args))

    def shows(node: ast.AST, value: str, key: str) -> bool:
        """Does it use the loop's value, or look one up by the loop's key?"""
        return any(isinstance(n, ast.Name) and n.id == value and value != key
                   or isinstance(n, ast.Subscript) and whole(n.value)
                   and isinstance(n.slice, ast.Name) and n.slice.id == key
                   for n in unreduced(node))

    def unreduced(node: ast.AST) -> "Iterator[ast.AST]":
        """The parts of an expression, without what only a measure of is used
        (``len(v)``)."""
        yield node
        if not (isinstance(node, ast.Call) and _py_name(node.func) in ("len", "bool", "type", "isinstance")):
            for child in ast.iter_child_nodes(node):
                yield from unreduced(child)

    copies: set = set()
    if tree is None:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and whole(node.value):
            copies.update(t.id for t in node.targets if isinstance(t, ast.Name))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _py_writes(node) and any(whole(a) for a in node.args):
            return True
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)) and loops_over_all(node) \
                and isinstance(node.elt, ast.Call) and _py_writes(node.elt) \
                and shows(node.elt, *loop_names(node.generators[0])):
            return True
        if isinstance(node, ast.For) and (whole(node.iter) or isinstance(node.iter, ast.Call)
                                          and any(whole(a) for a in node.iter.args)):
            # Directly in the body: under an `if`, it prints some of them.
            if any(isinstance(s, ast.Expr) and isinstance(s.value, ast.Call)
                             and _py_writes(s.value) and shows(s.value, *loop_names(node))
                             for s in node.body):
                return True
    return False


# ═══════════════════════════════════════════════════════════════════════


def _may_search_env(cmd: str) -> bool:
    """An environment word with a pipe after it, and somewhere the name a
    search would look for (``TO"K"EN`` included) or a ``-v``. A few searches,
    so linear."""
    m = _ENV_WORD.search(cmd)
    return (m is not None and cmd.find("|", m.end()) >= 0
            and (_SECRET_NAME.search(cmd.translate(_NO_QUOTING)) is not None
                 or _LEAVES_OUT.search(cmd, m.end()) is not None))


def scan(cmd: str, shell: str = "bash") -> Optional[Finding]:
    """The one question the scanner asks: a :class:`Finding`, or None when the
    command prints no stored secret, searches no environment dump for one and
    does not print the whole environment."""
    if not (MAY_READ_SECRET.search(cmd) or _may_search_env(cmd) or _MAY_DUMP_ENV.search(cmd)):
        return None
    walk = _Walk()
    try:
        prints = walk.run_powershell(cmd) if shell == "powershell" else walk.run(_Bash(cmd).parse())
    except RecursionError:
        return Finding(RULE_PRINT, "This is nested too deeply to tell whether it would print a "
                                   "stored secret; run the read as its own short command")
    if prints or walk.printed:
        source = walk.printed or walk.source or "a captured secret"
        if source == _ENVIRONMENT:
            return Finding(RULE_ENV_GREP, "This prints the environment without the names left out, "
                                          "secrets included (names only: `env | cut -d= -f1`)")
        if source in (_DUMP, _PY_DUMP):
            return Finding(RULE_ENV_DUMP, "This prints the whole environment, secrets included. Names "
                                          "only: `env | cut -d= -f1` (PowerShell: `(gci env:).Name`); one "
                                          "variable that holds no secret: `printenv NAME`")
        return Finding(RULE_PRINT, f"This would print a stored secret into the chat (read by {source})")
    if walk.env_grep:
        return Finding(RULE_ENV_GREP, "Searching environment for secrets/credentials")
    return None
