# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""``.vcoignore``: a project's own list of what its code graph leaves out.

One file at the root of the project (and one at the root of an extra code
folder, for that folder), in ``.gitignore`` syntax. It adds to the folders and
file names left out by default (``vco_lib.codegraph_row_classify``), and a
line starting with ``!`` brings something back, a default included.

The whole decision for one file is :func:`vco_lib.codegraph_source_filter.
exclusion_reason`, which asks :meth:`IgnoreRules.decide` first; every walk,
listing, row check and count goes through it.

Syntax: ``#`` comments, blank lines, ``\\`` escapes, ``*`` ``?`` ``[...]``
inside one path part, ``**`` across parts, a leading or inner ``/`` ties the
pattern to the root, a trailing ``/`` matches folders only. The LAST matching
line wins. One simplification against git: a line that matches a folder speaks
for everything below it, so ``!work/keep/`` after ``work/**/*.json`` brings
back the files in ``work/keep`` (git would want ``!work/keep/**``), also from
inside an excluded folder. A ``!`` line that names a folder does not bring
back what is left out by default BELOW it (``!vendor/ours/`` leaves
``vendor/ours/node_modules`` out). Version-control folders, ``.claude/state``,
``.claude/worktrees`` and ``*.vco-lanes`` can never be brought back.

A file that cannot be used (unreadable, not text, too large, or one that leaves
out every file) changes nothing: the rules the graph was last built with stay
in force and the reason is printed. Those rules are kept per code graph and
root in ``<state>/codegraph_ignore/``, written when an unscoped walk has
applied them; that record also tells a run that the file changed
(:func:`change_pending`), and which files to add (:func:`with_unignored`).
A brought-back file that could not be stored is kept there by name and tried
again, :data:`MAX_FILE_TRIES` times in all; the rest counts as done. One walk
reads the file once (:func:`hold`): what it records is what it applied.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = ["IGNORE_FILE", "IgnoreRules", "parse", "rules_for", "applied_rules",
           "change_pending", "forget", "hold", "last_note", "with_unignored", "record_walk", "status"]

IGNORE_FILE = ".vcoignore"
MAX_BYTES = 256 * 1024
MAX_RULES = 2000
#: A cached answer is trusted this long before the file is looked at again
#: (one walk asks for every file it sees).
_RECHECK_S = 1.0
#: Walks that try to store one brought-back file before it is given up.
MAX_FILE_TRIES = 3
#: Walks whose clean-up did not finish after which the rules count as applied.
#: Every later walk and the daily check remove what is still left out anyway.
MAX_UNFINISHED_WALKS = 2
#: File systems whose names do not distinguish case, as git treats them.
_RE_FLAGS = re.IGNORECASE if os.name == "nt" or sys.platform == "darwin" else 0


@dataclass(frozen=True)
class _Rule:
    text: str
    bring_back: bool
    dirs_only: bool
    regex: "re.Pattern[str]"
    #: one regex per path part of a pattern tied to the root (``None`` = a
    #: ``**`` part); ``None`` for a pattern that can match at any depth.
    segments: "Optional[Tuple[Optional[re.Pattern[str]], ...]]" = None

    def reaches_below(self, parts: "Tuple[str, ...]") -> bool:
        """Can the pattern match something below the folder ``parts``?"""
        if self.segments is None:
            return True
        for i, part in enumerate(parts):
            if i >= len(self.segments):
                return False
            segment = self.segments[i]
            if segment is None:
                return True
            if not segment.match(part):
                return False
        return len(self.segments) > len(parts)


def _translate(pattern: str) -> str:
    """One gitignore pattern (no ``!``, no trailing ``/``) as a regex for a
    root-relative POSIX path."""
    anchored = "/" in pattern
    pattern = pattern.lstrip("/")
    out = "" if anchored else "(?:.*/)?"
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "*":
            j = i
            while j < n and pattern[j] == "*":
                j += 1
            starts = i == 0 or pattern[i - 1] == "/"
            if j - i >= 2 and starts and pattern[j:j + 1] == "/":
                out, i = out + "(?:.*/)?", j + 1
            elif j - i >= 2 and starts and j == n:
                out, i = out + ".+", j
            else:
                out, i = out + "[^/]*", j
            continue
        if c == "?":
            out += "[^/]"
        elif c == "[":
            j = i + 1
            if pattern[j:j + 1] in ("!", "^"):
                j += 1
            if pattern[j:j + 1] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 2 if pattern[j] == "\\" else 1
            if j >= n:
                out += re.escape(c)
            else:
                body = pattern[i + 1:j]
                negated = body[:1] in ("!", "^")
                body = body[1:] if negated else body
                body = body.replace("[", "\\[")
                body = "\\]" + body[1:] if body.startswith("]") else body
                out += f"(?!/)[{'^' if negated else ''}{body}]"
                i = j
        elif c == "\\" and i + 1 < n:
            i += 1
            out += re.escape(pattern[i])
        else:
            out += re.escape(c)
        i += 1
    return out


def _parse_line(line: str) -> Optional[_Rule]:
    text = line.rstrip("\r\n")
    while text.endswith(" ") and not text.endswith("\\ "):
        text = text[:-1]
    if not text or text.startswith("#"):
        return None
    pattern = text
    bring_back = pattern.startswith("!")
    if bring_back:
        pattern = pattern[1:]
    dirs_only = pattern.endswith("/")
    pattern = pattern.rstrip("/")
    if not pattern:
        return None

    def compiled(piece: str) -> "re.Pattern[str]":
        return re.compile(_translate(piece) + r"\Z", _RE_FLAGS | re.DOTALL)

    segments = None
    try:
        regex = compiled(pattern)
        # A "/" inside [...] cannot be split on: such a pattern may match anywhere.
        if "/" in pattern and not re.search(r"\[[^\]]*/", pattern):
            segments = tuple(None if piece == "**" else compiled(piece)
                             for piece in pattern.lstrip("/").split("/"))
    except re.error:
        return None  # a pattern that means nothing matches nothing, as in git
    return _Rule(text, bring_back, dirs_only, regex, segments)


@dataclass
class IgnoreRules:
    """The rules in force for one root."""

    rules: "Tuple[_Rule, ...]" = ()
    #: why the file on disk is not used (the last applied rules are, instead).
    problem: str = ""
    #: a ``.vcoignore`` exists.
    present: bool = False
    #: the folder the rules are for ("" = unknown).
    root: str = ""
    #: answers of ``codegraph_source_filter`` about folders that need a manifest.
    manifests: "Dict[Tuple[str, ...], bool]" = field(default_factory=dict, repr=False)
    _dirs: "Dict[Tuple[str, ...], Tuple[int, int]]" = field(default_factory=dict, repr=False)

    @property
    def text(self) -> str:
        """The effective lines: what is recorded and compared."""
        return "\n".join(r.text for r in self.rules)

    def _match(self, parts: "Tuple[str, ...]", is_dir: bool) -> "Tuple[int, int]":
        """``(last rule matching the path or a folder above it, deepest level
        a '!' rule matched)``; -1 / 0 when none did."""
        if not parts:
            return -1, 0
        if is_dir and parts in self._dirs:
            return self._dirs[parts]
        last, back = self._match(parts[:-1], True)
        path = "/".join(parts)
        for n, rule in enumerate(self.rules):
            if (n > last or rule.bring_back) and (is_dir or not rule.dirs_only) \
                    and rule.regex.match(path):
                last = max(last, n)
                if rule.bring_back:
                    back = len(parts)
        if is_dir:
            self._dirs[parts] = (last, back)
        return last, back

    def decide(self, parts: Sequence[str], *, is_dir: bool = False
               ) -> "Tuple[Optional[str], int]":
        """``(rule text, 0)`` when the path is left out by a rule; ``(None,
        n)`` when not, ``n`` = how many leading parts a ``!`` rule brought back
        (the defaults apply from there on; 0 = to the whole path)."""
        if not self.rules:
            return None, 0
        last, back = self._match(tuple(parts), is_dir)
        if last < 0:
            return None, 0
        rule = self.rules[last]
        return (None, back) if rule.bring_back else (rule.text, 0)

    def may_hold_brought_back(self, parts: Sequence[str]) -> bool:
        """Can a ``!`` rule name something in this folder? (A pruning walk
        must then look inside a folder that is left out by default.)"""
        from vco_lib.codegraph_source_filter import never_indexed

        folder = tuple(parts)
        if not folder or not self.rules or never_indexed(folder) is not None:
            return False
        return self.decide(folder, is_dir=True)[1] == len(folder) or any(
            r.bring_back and r.reaches_below(folder) for r in self.rules)


def parse(text: str) -> "Tuple[_Rule, ...]":
    lines = text.lstrip("\ufeff").splitlines()
    return tuple(r for r in map(_parse_line, lines) if r is not None)


def _leaves_out_everything(rules: "Tuple[_Rule, ...]") -> bool:
    if any(r.bring_back for r in rules):
        return False
    probe = IgnoreRules(rules)
    return all(probe.decide(p)[0] is not None for p in (
        ("vco-probe.vcoprobe",), ("vco-probe-a", "vco-probe-b", "vco-probe.vcoprobe")))


# ── what the graph was last built with ──────────────────────────────────────


def _record_path(root: str) -> Path:
    from vco_lib.paths import vct_root_dir

    digest = hashlib.sha256(root.encode("utf-8", "surrogateescape")).hexdigest()[:16]
    return vct_root_dir() / "state" / "codegraph_ignore" / f"{digest}.json"


def _key(root: "str | Path") -> str:
    return os.path.normcase(os.path.realpath(str(root)))


def _graph(project: str) -> str:
    from vco_lib.codegraph_naming import sanitize_collection_prefix

    try:
        return sanitize_collection_prefix(project) or project
    except Exception:  # noqa: BLE001 — an unusable name is still a key
        return project


def _applied(root: "str | Path") -> "Dict[str, Dict[str, Any]]":
    try:
        data = json.loads(_record_path(_key(root)).read_text(encoding="utf-8"))
        applied = data["applied"]
        return {k: v for k, v in applied.items()
                if isinstance(v, dict) and isinstance(v.get("rules"), str)}
    except Exception:  # noqa: BLE001 — absent or damaged: nothing recorded
        return {}


def applied_rules(root: "str | Path", project: str) -> IgnoreRules:
    """The rules ``project``'s graph of ``root`` was last built with."""
    return IgnoreRules(parse(_entry(root, project).get("rules", "")), root=str(root))


def _entry(root: "str | Path", project: str) -> "Dict[str, Any]":
    return _applied(root).get(_graph(project), {})


def _retry(entry: "Dict[str, Any]") -> "Dict[str, int]":
    """``{file: walks that failed to store it}`` of one record."""
    raw = entry.get("retry")
    return {k: v for k, v in raw.items() if isinstance(v, int)} if isinstance(raw, dict) else {}


def last_note(root: "str | Path", project: str) -> str:
    """What the last walk that applied the rules could not finish, or ""."""
    return str(_entry(root, project).get("note") or "")


def _record(root: "str | Path", project: str, rules: str, **more: Any) -> None:
    from vco_lib.atomic import atomic_write_json, exclusive_file_lock

    path = _record_path(_key(root))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with exclusive_file_lock(path.with_name(path.name + ".lock")):
            applied = _applied(root)
            applied[_graph(project)] = {
                "rules": rules, "at": time.time(), **{k: v for k, v in more.items() if v}}
            atomic_write_json(path, {"root": _key(root), "applied": applied})
    except Exception as exc:  # noqa: BLE001 — the next walk asks again
        print(f"⚠️  {IGNORE_FILE}: the applied rules could not be recorded ({exc})",
              file=sys.stderr)


def forget(root: "str | Path", project: str) -> None:
    """Drop the record of a folder whose rows were deleted from ``project``'s
    graph (a code folder removed, a project moved away). Best effort."""
    from vco_lib.atomic import atomic_write_json, exclusive_file_lock

    if not _entry(root, project):
        return
    path = _record_path(_key(root))
    try:
        with exclusive_file_lock(path.with_name(path.name + ".lock")):
            applied = _applied(root)
            applied.pop(_graph(project), None)
            if applied:
                atomic_write_json(path, {"root": _key(root), "applied": applied})
            else:
                path.unlink(missing_ok=True)
    except Exception as exc:  # noqa: BLE001 — a leftover record is read by nobody
        print(f"⚠️  {IGNORE_FILE}: the record of {root} could not be removed ({exc})",
              file=sys.stderr)


# ── the file ────────────────────────────────────────────────────────────────

_CACHE: "Dict[str, Tuple[float, object, IgnoreRules]]" = {}
_SAID: "set[Tuple[str, str]]" = set()
#: The rules one running walk works with, under every spelling of its roots.
_HELD: "Dict[str, IgnoreRules]" = {}


def hold(roots: Sequence[Path]) -> "List[Path]":
    """Read the file of each root now and answer :func:`rules_for` with that
    until :func:`record_walk`, whatever is saved meanwhile. Returns ``roots``."""
    _HELD.clear()
    read = {}
    for root in roots:
        _CACHE.pop(str(root), None)
        real = Path(os.path.realpath(root))
        read.update(dict.fromkeys(
            (str(root), Path(root).as_posix(), str(real), real.as_posix()), rules_for(root)))
    _HELD.update(read)
    return list(roots)


def _read(path: Path) -> "Tuple[Optional[Tuple[_Rule, ...]], str]":
    """``(rules, "")`` or ``(None, why the file cannot be used)``."""
    try:
        if not path.is_file():
            return None, "it is not a regular file"
        with path.open("rb") as fh:
            raw = fh.read(MAX_BYTES + 1)
    except OSError as exc:
        return None, f"it cannot be read ({exc.strerror or exc})"
    if len(raw) > MAX_BYTES:
        return None, f"it is larger than {MAX_BYTES // 1024} KB"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, "it is not UTF-8 text"
    if "\0" in text:
        return None, "it is not a text file"
    rules = parse(text)
    if len(rules) > MAX_RULES:
        return None, f"it has more than {MAX_RULES} lines"
    if _leaves_out_everything(rules):
        return None, "it leaves out every file"
    return rules, ""


def rules_for(root: "str | Path | None") -> IgnoreRules:
    """The rules in force for ``root`` (cached; see the module docstring)."""
    if not root:
        return IgnoreRules()
    raw = str(root)
    if raw in _HELD:
        return _HELD[raw]
    now = time.monotonic()
    hit = _CACHE.get(raw)
    if hit is not None and now - hit[0] < _RECHECK_S:
        return hit[2]
    path = Path(raw) / IGNORE_FILE
    try:
        st = os.stat(path)
        stamp: object = (st.st_mtime_ns, st.st_size, st.st_ino, st.st_mode)
    except (FileNotFoundError, NotADirectoryError):
        stamp = None
    except (OSError, ValueError) as exc:
        stamp = f"error {exc}"
    if hit is not None and hit[1] == stamp and not hit[2].problem:
        _CACHE[raw] = (now, stamp, hit[2])
        return hit[2]
    if stamp is None:
        found = IgnoreRules(root=raw)
    else:
        parsed, why = _read(path)
        if parsed is not None:
            found = IgnoreRules(parsed, present=True, root=raw)
        else:
            last = max(_applied(raw).values(), key=lambda v: v.get("at") or 0, default={})
            found = IgnoreRules(parse(str(last.get("rules", ""))), problem=why, present=True,
                                root=raw)
            if (raw, why) not in _SAID:
                _SAID.add((raw, why))
                print(f"⚠️  {path} is not used: {why}. "
                      + ("The rules the code graph was last built with stay in force."
                         if found.rules else "Only the default exclusions apply."),
                      file=sys.stderr)
    _CACHE[raw] = (now, stamp, found)
    return found


def change_pending(root: "str | Path", project: str) -> bool:
    """The rules in force are not the ones ``project``'s graph was built with,
    or a file they brought back is still to be stored."""
    rules, entry = rules_for(root), _entry(root, project)
    return not rules.problem and bool(
        rules.text != applied_rules(root, project).text or _retry(entry))


# ── the analyzer's calls ────────────────────────────────────────────────────


def with_unignored(project: str, root: Path, all_files: Sequence[Path],
                   files: "List[Path]", ignore_dirs: frozenset) -> "List[Path]":
    """``files`` (what an incremental walk would analyze) plus the files the
    last applied rules left out and the current ones keep, plus those an
    earlier walk brought back and could not store."""
    from vco_lib.codegraph_row_classify import CODEGRAPH_SKIP_SUFFIXES
    from vco_lib.codegraph_source_filter import exclusion_reason, walk_rel_parts

    if not change_pending(root, project):
        return files
    old, retry = applied_rules(root, project), _retry(_entry(root, project))
    changed = rules_for(root).text != old.text
    chosen = set(files)

    def owed(path: Path) -> bool:
        parts = walk_rel_parts(path, root)
        return "/".join(parts) in retry or (changed and exclusion_reason(
            parts, ignore_dirs, old, CODEGRAPH_SKIP_SUFFIXES) is not None)

    return files + [f for f in all_files if f not in chosen and owed(f)]


#: Reconcile outcomes after which the rules count as applied: the sweep ran,
#: or a guard answered "delete nothing" for good.
_APPLIED_OUTCOMES = ("ok", "zero_listing", "all_paths_missing")


def record_walk(project: str, roots: Iterable[Path], stats: "Dict[str, Any]",
                language: Optional[str]) -> None:
    """End of an unscoped walk: remember the rules it applied, per root, and
    the brought-back files it could not store. Ends :func:`hold`."""
    try:
        outcomes = stats.get("path_reconcile_outcomes") or {}
        failed = {str(row.get("file") or "") for row in stats.get("insert_error_rows") or []}
        for root in roots if language is None else ():
            outcome = outcomes.get(Path(root).as_posix())
            if outcome is not None and change_pending(root, project):
                _settle(root, project, str(outcome), failed)
    finally:
        _HELD.clear()


def _settle(root: Path, project: str, outcome: str, failed: "set[str]") -> None:
    from vco_lib.codegraph_row_classify import CODEGRAPH_SKIP_SUFFIXES, ignore_dirs
    from vco_lib.codegraph_source_filter import exclusion_reason

    entry, now, old = _entry(root, project), rules_for(root).text, applied_rules(root, project)
    before, notes = _retry(entry), []
    again: "Dict[str, int]" = {}
    for rel in sorted(failed):
        if rel not in before and (now == old.text or exclusion_reason(
                tuple(rel.split("/")), ignore_dirs(index_dot_claude=False), old,
                CODEGRAPH_SKIP_SUFFIXES) is None):
            continue  # not brought back by these rules: the ordinary walk owes it
        again[rel] = before.get(rel, 0) + 1
        if again[rel] >= MAX_FILE_TRIES:
            del again[rel]
            notes.append(f"{rel} could not be stored in {MAX_FILE_TRIES} walks and is no longer tried")
    if now != old.text and outcome not in _APPLIED_OUTCOMES:
        last = entry.get("unfinished")
        walks = 1 + (int(last.get("walks") or 0) if isinstance(last, dict)
                     and last.get("rules") == now else 0)
        if walks < MAX_UNFINISHED_WALKS:
            _record(root, project, old.text, retry=again, unfinished={"rules": now, "walks": walks})
            return
        notes.append(f"removing the files it leaves out ended with '{outcome}' in {walks} walks; "
                     "no further walk is started for it, the daily check removes them")
    note = "; ".join(notes)
    if note:
        print(f"⚠️  {IGNORE_FILE} of {root}: {note}", file=sys.stderr)
    _record(root, project, now, retry=again, note=note)


# ── what the launcher shows ─────────────────────────────────────────────────


def status(root: "str | Path", *, budget_s: float = 60.0) -> "Dict[str, Any]":
    """The file's state and how many source files its rules leave out (or
    bring back) against the defaults alone. ``complete`` is False when the
    count stopped at the time budget."""
    from vco_lib.codegraph_lang.config import CONFIG_NAME_SKIP_SUFFIXES, config_format
    from vco_lib.codegraph_row_classify import CODEGRAPH_SKIP_SUFFIXES, ignore_dirs
    from vco_lib.codegraph_source_filter import exclusion_reason
    from vco_lib.inject_intent import language_for_path
    from vco_lib.paths import looks_like_orchestrator_root

    base = Path(root)
    rules = rules_for(base)
    out: "Dict[str, Any]" = {
        "present": rules.present, "path": str(base / IGNORE_FILE), "rules": len(rules.rules),
        "problem": rules.problem, "excluded_files": 0, "brought_back_files": 0, "complete": True}
    if not rules.rules:
        return out
    dirs = ignore_dirs(index_dot_claude=looks_like_orchestrator_root(base))
    skip = tuple(CODEGRAPH_SKIP_SUFFIXES) + CONFIG_NAME_SKIP_SUFFIXES
    deadline = time.monotonic() + budget_s
    defaults = IgnoreRules(root=str(base))
    for current, dirnames, filenames in os.walk(base):
        if time.monotonic() > deadline:
            out["complete"] = False
            break
        rel = Path(current).relative_to(base).parts
        dirnames[:] = [d for d in dirnames
                       if exclusion_reason((*rel, d), dirs, defaults) is None
                       or rules.may_hold_brought_back((*rel, d))]
        for name in filenames:
            if not (language_for_path(name) or config_format(name)):
                continue
            parts = (*rel, name)
            default = exclusion_reason(parts, dirs, defaults, skip) is not None
            now = exclusion_reason(parts, dirs, rules, skip) is not None
            out["excluded_files"] += int(now and not default)
            out["brought_back_files"] += int(default and not now)
    return out


def _main(argv: "Optional[Sequence[str]]" = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m vco_lib.codegraph_ignore_file",
                                 description=f"What {IGNORE_FILE} does in a folder, as one JSON object.")
    ap.add_argument("status", choices=["status"])
    ap.add_argument("--root", required=True)
    args = ap.parse_args(argv)
    print(json.dumps(status(args.root)))
    return 0


if __name__ == "__main__":
    from vco_lib.console_text import harden_stdio

    harden_stdio()
    raise SystemExit(_main())
