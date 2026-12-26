# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Remind the assistant about git worktrees whose work is already merged
(v0.2.114).

A SessionStart hook (``templates/hooks/merged-worktree-reminder.{sh,ps1}``)
runs ``python -m vco_lib.merged_worktrees report --project <root>`` and hands
its output to the model as ``additionalContext``. It NEVER deletes anything:
it lists finished worktrees still sitting on disk with the exact commands a
reader can run after asking the user.

WHAT "FINISHED" MEANS
---------------------
A registered linked worktree of the project root's repository or of one of
the project's ENABLED code folders is listed when ALL hold:

* it is not the main checkout, its directory exists and it is not ``prunable``;
* it is on a branch (not detached), the branch is not the default branch
  (``refs/remotes/<remote>/HEAD`` targets, the main checkout's current branch,
  or a local ``main`` / ``master``), and its reflog holds at least one work
  message (``commit``, ``cherry-pick``, ``rebase``) — a branch just created at
  main's tip and never committed on is NOT finished;
* its tip is an ancestor of the main checkout's current branch or of the
  remote-tracking default branch;
* ``git status --porcelain --untracked-files=all`` is empty;
* it is not locked (``git worktree lock``), no process has its cwd inside it
  (the existing ``_wtrec_in_use`` / ``Test-WtrecInUse`` probe in
  ``templates/hooks/_lib/worktree-records.{sh,ps1}`` is invoked, never copied),
  and it does not contain the session's cwd;
* VCO's own reap sweep does not own it (a ``wt-*.json`` record under
  ``.claude/state/worktree-guard/``), so nothing is reported twice.

A squash-merged branch is simply NOT detected (its tip is not an ancestor of
anything and its reflog is not an equivalent patch) — it is never listed.

Ignored files are inspected with ``git status --ignored=matching``: entries
matching the committed generated-paths table (``_lib/worktree-generated-paths.txt``)
are known build/dependency output and the removal command is shown; any other
ignored entry (for example ``.env``) is named by relative path (at most 5 plus
a count, never running git's own content) and that worktree gets NO removal
command, with a note to check those files with the user first — ``git worktree
remove`` deletes ignored files without warning.

NO NETWORK, NO DOUBT
--------------------
The module never fetches: it reads only the refs that are already there. Every
git call has its own timeout, ``GIT_TERMINAL_PROMPT=0``,
``GIT_OPTIONAL_LOCKS=0`` and stdin closed. The whole report runs under a total
time budget (:data:`TOTAL_BUDGET_S`, 15 s) and prints what it has when it runs
out. Any git error, timeout or unanswered question means "not listed".

The pure decision (:func:`verdict` / :func:`is_finished`), the ignored-file
classification (:func:`classify_ignored`) and the text builder
(:func:`build_report`) are separate from the git I/O so they can be tested
without a repository.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional, Sequence

#: Total wall-clock budget for one report, seconds.
TOTAL_BUDGET_S = 15.0
#: Ceiling for ONE git invocation, seconds (clamped by the remaining budget).
GIT_TIMEOUT_S = 5.0
#: Ceiling for ONE in-use probe, seconds (clamped by the remaining budget).
PROBE_TIMEOUT_S = 5.0
#: Most worktrees listed, and most ignored names per worktree.
MAX_WORKTREES = 5
MAX_IGNORED_NAMES = 5
#: Hard ceiling for the reminder text.
MAX_CHARS = 1500

_RECORD_SUBDIR = Path(".claude") / "state" / "worktree-guard"


# ── data + pure decisions ────────────────────────────────────────────────


@dataclass(frozen=True)
class Worktree:
    """One entry of ``git worktree list --porcelain``."""

    path: str
    branch: Optional[str] = None
    head: Optional[str] = None
    locked: bool = False
    prunable: bool = False
    detached: bool = False
    is_main: bool = False
    exists: bool = True


@dataclass(frozen=True)
class WorktreeFacts:
    """Facts gathered by the git I/O. ``None`` means "not known / doubt"."""

    default_branches: frozenset[str] = frozenset()
    sweep_owned: bool = False
    contains_session_cwd: bool = False
    has_own_commits: Optional[bool] = None
    merged: Optional[bool] = None
    clean: Optional[bool] = None
    in_use: Optional[bool] = None


@dataclass(frozen=True)
class Candidate:
    """A finished worktree to mention in the reminder."""

    path: str
    branch: str
    main: str
    unknown_ignored: tuple[str, ...] = ()


@dataclass(frozen=True)
class GeneratedPatterns:
    """The committed build/dependency table, compiled (see the .txt header)."""

    dirs: tuple[re.Pattern[str], ...] = ()
    files: tuple[re.Pattern[str], ...] = ()


def verdict(wt: Worktree, facts: WorktreeFacts) -> Optional[bool]:
    """Pure tri-state decision: ``True`` finished, ``False`` definitively not,
    ``None`` still undecided (a required fact is unknown — run the next probe)."""
    if (wt.is_main or not wt.exists or wt.detached or not wt.branch
            or wt.locked or wt.prunable or not wt.head):
        return False
    if wt.branch in facts.default_branches:
        return False
    if facts.sweep_owned or facts.contains_session_cwd:
        return False
    if facts.has_own_commits is False:
        return False
    if facts.merged is False:
        return False
    if facts.clean is False:
        return False
    if facts.in_use is True:
        return False
    if (facts.has_own_commits is None or facts.merged is None
            or facts.clean is None or facts.in_use is None):
        return None
    return True


def is_finished(wt: Worktree, facts: WorktreeFacts) -> bool:
    """``True`` only when every condition positively holds."""
    return verdict(wt, facts) is True


def _glob_re(pattern: str) -> re.Pattern[str]:
    out = ["^"]
    for ch in pattern:
        if ch == "*":
            out.append(".*")
        elif ch == "?":
            out.append(".")
        else:
            out.append(re.escape(ch))
    out.append("$")
    return re.compile("".join(out))


def parse_generated_patterns(text: str) -> GeneratedPatterns:
    """Parse the committed table (same syntax as ``_wtrec_drop_generated``)."""
    dirs: list[re.Pattern[str]] = []
    files: list[re.Pattern[str]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("/"):
            dirs.append(_glob_re(line[:-1]))
        else:
            files.append(_glob_re(line))
    return GeneratedPatterns(tuple(dirs), tuple(files))


def is_generated(rel_path: str, patterns: GeneratedPatterns) -> bool:
    """True when a porcelain relative path matches the generated table."""
    if not rel_path or rel_path.startswith('"'):
        return False
    is_dir = rel_path.endswith("/")
    body = rel_path.rstrip("/") if is_dir else rel_path
    parts = [p for p in body.split("/") if p]
    if not parts:
        return False
    dir_parts = parts if is_dir else parts[:-1]
    for pat in patterns.dirs:
        if any(pat.match(part) for part in dir_parts):
            return True
    if not is_dir:
        return any(pat.match(parts[-1]) for pat in patterns.files)
    return False


def classify_ignored(entries: Sequence[str], patterns: GeneratedPatterns) -> list[str]:
    """Ignored entries that are NOT known build/dependency output, in order."""
    return [e for e in entries if e and not is_generated(e, patterns)]


def parse_worktree_list(out: str) -> list[Worktree]:
    """Parse ``git worktree list --porcelain``; the first block is the main
    checkout."""
    entries: list[Worktree] = []
    for block in out.split("\n\n"):
        fields: dict[str, str] = {}
        flags: set[str] = set()
        for line in block.splitlines():
            line = line.rstrip("\r")
            if not line.strip():
                continue
            key, _, val = line.partition(" ")
            if key in ("worktree", "HEAD", "branch"):
                fields[key] = val
            elif key in ("locked", "prunable", "detached", "bare"):
                flags.add(key)
        path = fields.get("worktree")
        if not path:
            continue
        branch_ref = fields.get("branch", "")
        branch: Optional[str] = None
        if branch_ref.startswith("refs/heads/"):
            branch = branch_ref[len("refs/heads/"):]
        detached = "detached" in flags or ("branch" in fields and branch is None)
        entries.append(Worktree(
            path=path,
            branch=branch,
            head=fields.get("HEAD") or None,
            locked="locked" in flags,
            prunable="prunable" in flags,
            detached=detached,
            is_main=not entries,
        ))
    return entries


def _shell_word(value: str) -> str:
    """Quote a command argument only when it needs quoting (double quotes)."""
    if value and re.fullmatch(r"[A-Za-z0-9_./:@%+,=~-]+", value):
        return value
    escaped = (value.replace("\\", "\\\\").replace('"', '\\"')
               .replace("$", "\\$").replace("`", "\\`"))
    return f'"{escaped}"'


def _entry_text(c: Candidate) -> str:
    lines = [f"- {c.path} (branch {c.branch})"]
    if c.unknown_ignored:
        shown = ", ".join(c.unknown_ignored[:MAX_IGNORED_NAMES])
        extra = len(c.unknown_ignored) - MAX_IGNORED_NAMES
        if extra > 0:
            shown += f" (+{extra} more)"
        lines.append(f"  ignored files not known build/dependency output: {shown}")
        lines.append("  check them with the user first; no remove command given for this worktree")
    else:
        lines.append(f"  git -C {_shell_word(c.main)} worktree remove {_shell_word(c.path)}")
        lines.append(f"  git -C {_shell_word(c.main)} branch -d {_shell_word(c.branch)}")
    return "\n".join(lines)


def build_report(candidates: Sequence[Candidate], *, max_chars: int = MAX_CHARS,
                 max_items: int = MAX_WORKTREES) -> str:
    """Pure text builder: at most ``max_items`` worktrees, a count for the
    rest, and never more than ``max_chars`` characters."""
    if not candidates:
        return ""
    header = "Merged git worktrees still on disk:"
    footer = ("Never use --force. Ask the user before removing; tell them what was "
              "removed. git deletes ignored files (e.g. .env) with the worktree too.")
    limit = min(max_items, len(candidates))
    report = ""
    for k in range(limit, -1, -1):
        parts = [header, *(_entry_text(c) for c in candidates[:k])]
        omitted = len(candidates) - k
        if omitted:
            parts.append(f"({omitted} more merged worktree(s) not shown.)")
        parts.append(footer)
        report = "\n".join(parts)
        if len(report) <= max_chars:
            break
    if len(report) > max_chars:
        report = report[:max_chars]
    return report + "\n"


# ── paths ────────────────────────────────────────────────────────────────


def _norm(p: str | Path) -> str:
    return os.path.normcase(os.path.realpath(str(p)))


def _is_inside(path: str, root: str) -> bool:
    """``path`` is ``root`` or below it, by whole path components."""
    p = Path(_norm(path))
    r = Path(_norm(root))
    return p == r or r in p.parents


# ── time budget + git I/O ────────────────────────────────────────────────


class _Deadline:
    def __init__(self, budget_s: float) -> None:
        self._end = time.monotonic() + max(0.0, budget_s)

    def remaining(self) -> float:
        return max(0.0, self._end - time.monotonic())

    def expired(self) -> bool:
        return self.remaining() <= 0.0


def _git_env() -> dict[str, str]:
    drop = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
            "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"}
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _git(cwd: str, args: Sequence[str], deadline: _Deadline) -> Optional[tuple[int, str]]:
    """Run one local git call; ``None`` on timeout / spawn error / budget out."""
    if deadline.expired():
        return None
    timeout = min(GIT_TIMEOUT_S, deadline.remaining())
    if timeout <= 0.0:
        return None
    try:
        proc = subprocess.run(  # noqa: S603 — argv is ours, never shell
            ["git", "-C", cwd, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_git_env(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.returncode, proc.stdout or ""


def _rev_parse_commit(repo: str, ref: str, deadline: _Deadline) -> Optional[str]:
    res = _git(repo, ["rev-parse", "--verify", "-q", f"{ref}^{{commit}}"], deadline)
    if res is None or res[0] != 0 or not res[1].strip():
        return None
    return res[1].strip().splitlines()[0].strip()


def _symbolic_ref(repo: str, ref: str, deadline: _Deadline) -> Optional[str]:
    res = _git(repo, ["symbolic-ref", "-q", ref], deadline)
    if res is None or res[0] != 0 or not res[1].strip():
        return None
    return res[1].strip().splitlines()[0].strip()


def _worktree_entries(repo: str, deadline: _Deadline) -> Optional[list[Worktree]]:
    res = _git(repo, ["worktree", "list", "--porcelain"], deadline)
    if res is None or res[0] != 0:
        return None
    entries = parse_worktree_list(res[1])
    if not entries:
        return None
    return [replace(w, exists=os.path.isdir(w.path)) for w in entries]


def _remote_head_refs(main: str, deadline: _Deadline) -> list[tuple[str, str]]:
    """``(branch name, full remote-tracking ref)`` of each ``refs/remotes/*/HEAD``."""
    res = _git(main, ["for-each-ref", "--format=%(refname)%09%(symref)", "refs/remotes/"],
               deadline)
    if res is None or res[0] != 0:
        return []
    out: list[tuple[str, str]] = []
    for line in res[1].splitlines():
        refname, sep, symref = line.partition("\t")
        if not sep or not symref or not refname.endswith("/HEAD"):
            continue
        prefix = refname[:-len("HEAD")]  # refs/remotes/<remote>/
        if symref.startswith(prefix) and len(symref) > len(prefix):
            out.append((symref[len(prefix):], symref))
    return out


def _default_branches(main: str, main_branch: Optional[str],
                      remote_heads: Sequence[tuple[str, str]],
                      deadline: _Deadline) -> frozenset[str]:
    names = {name for name, _ref in remote_heads}
    if main_branch:
        names.add(main_branch)
    for base in ("main", "master"):
        res = _git(main, ["show-ref", "--verify", "-q", f"refs/heads/{base}"], deadline)
        if res is not None and res[0] == 0:
            names.add(base)
    return frozenset(names)


def _has_own_commits(path: str, branch: str, deadline: _Deadline) -> Optional[bool]:
    res = _git(path, ["reflog", "show", "--format=%gs", f"refs/heads/{branch}", "--"],
               deadline)
    if res is None or res[0] != 0:
        return None
    for line in res[1].splitlines():
        if line.strip().startswith(("commit", "cherry-pick", "rebase")):
            return True
    return False


def _merged_into_any(main: str, head: str, targets: Sequence[str],
                     deadline: _Deadline) -> Optional[bool]:
    if not targets:
        return None
    doubt = False
    for target in targets:
        res = _git(main, ["merge-base", "--is-ancestor", head, target], deadline)
        if res is None:
            doubt = True
            continue
        if res[0] == 0:
            return True
        if res[0] != 1:
            doubt = True
    return None if doubt else False


def _status_clean(path: str, deadline: _Deadline) -> Optional[bool]:
    res = _git(path, ["-c", "core.quotepath=off", "status", "--porcelain",
                      "--untracked-files=all"], deadline)
    if res is None or res[0] != 0:
        return None
    return res[1] == ""


def _ignored_entries(path: str, deadline: _Deadline) -> Optional[list[str]]:
    res = _git(path, ["-c", "core.quotepath=off", "status", "--porcelain",
                      "--untracked-files=all", "--ignored=matching"], deadline)
    if res is None or res[0] != 0:
        return None
    out: list[str] = []
    for line in res[1].splitlines():
        if line.startswith("!! "):
            rel = line[3:].strip()
            if rel:
                out.append(rel)
    return out


# ── existing in-use logic (called, never copied) ─────────────────────────


def _find_hook_lib(project: str, repo: str, name: str) -> Optional[Path]:
    bases = [
        Path(project) / ".claude" / "hooks" / "_lib",
        Path(repo) / ".claude" / "hooks" / "_lib",
        Path(__file__).resolve().parents[1] / "templates" / "hooks" / "_lib",
    ]
    for base in bases:
        p = base / name
        if p.is_file():
            return p
    return None


def _probe_env(extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    keep = {"PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LC_ALL", "LANG",
            "SYSTEMROOT", "USERPROFILE", "COMSPEC", "PATHEXT",
            "HOMEDRIVE", "HOMEPATH"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    if extra:
        env.update(extra)
    return env


def _run_bash_probe(bash: str, lib_sh: Path, func: str, path: str,
                    timeout: float) -> Optional[str]:
    script = 'PY="$1"; . "$2" >/dev/null 2>&1 || exit 3; PY="$1" "$3" "$4"'
    argv = [bash, "-c", script, "vco", sys.executable, str(lib_sh), func, path]
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, env=_probe_env(), check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    lines = proc.stdout.strip().splitlines()
    return lines[0].strip() if lines else None


def _run_powershell_probe(ps: str, lib_ps1: Path, path: str,
                          timeout: float) -> Optional[str]:
    cmd = ('. $env:VCO_WTREC_LIB; '
           '$u = Test-WtrecInUse $env:VCO_WT_PATH; '
           "if ($u -eq 'unsupported') { $u = Test-WtrecFolderFree $env:VCO_WT_PATH }; "
           "Write-Output $u")
    argv = [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-Command", cmd]
    env = _probe_env({"VCO_WTREC_LIB": str(lib_ps1), "VCO_WT_PATH": path})
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, env=env, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    lines = proc.stdout.strip().splitlines()
    return lines[0].strip() if lines else None


def _probe_in_use(path: str, project: str, repo: str,
                  deadline: _Deadline) -> Optional[bool]:
    """``True`` in use, ``False`` free, ``None`` cannot tell (any doubt).

    Calls the shipped ``_wtrec_in_use`` (``Test-WtrecInUse`` on Windows, plus
    the folder-rename probe when Windows reports ``unsupported``) — the same
    logic session-worktree-reap uses. It cannot be imported from Python, so it
    is run as a subprocess.
    """
    if deadline.expired():
        return None
    timeout = max(0.2, min(PROBE_TIMEOUT_S, deadline.remaining()))
    bash = shutil.which("bash")
    lib_sh = _find_hook_lib(project, repo, "worktree-records.sh")
    if bash and lib_sh is not None:
        out = _run_bash_probe(bash, lib_sh, "_wtrec_in_use", path, timeout)
        if out == "no":
            return False
        if out == "yes":
            return True
        if out == "unsupported":
            out2 = _run_bash_probe(bash, lib_sh, "_wtrec_folder_free", path,
                                   max(0.2, min(PROBE_TIMEOUT_S, deadline.remaining())))
            return False if out2 == "free" else True
        return None
    ps = shutil.which("pwsh") or shutil.which("powershell")
    lib_ps1 = _find_hook_lib(project, repo, "worktree-records.ps1")
    if ps and lib_ps1 is not None:
        out = _run_powershell_probe(ps, lib_ps1, path, timeout)
        if out in ("no", "free"):
            return False
        if out in ("yes", "in_use", "stuck"):
            return True
        return None
    return None


# ── repository inspection ────────────────────────────────────────────────


def _allowed_repo_roots(project: Path) -> list[str]:
    """The project root + its ENABLED code folders (reusing
    ``lane_reservation.allowed_roots``); the project root alone when the hub
    cannot answer."""
    fallback = [os.path.realpath(str(project))]
    try:
        from vco_lib.lane_reservation import allowed_roots  # noqa: PLC0415
    except Exception:
        return fallback
    try:
        return allowed_roots(project)
    except Exception:
        return fallback


def _repo_toplevels(roots: Sequence[str], deadline: _Deadline) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for root in roots:
        if deadline.expired():
            break
        if not os.path.isdir(root):
            continue
        res = _git(root, ["rev-parse", "--show-toplevel"], deadline)
        if res is None or res[0] != 0 or not res[1].strip():
            continue
        top = os.path.realpath(res[1].strip().splitlines()[0].strip())
        if not os.path.isdir(top) or _norm(top) in seen:
            continue
        seen.add(_norm(top))
        out.append(top)
    return out


def _load_generated_patterns(project: Path, repo: str) -> GeneratedPatterns:
    for base in (project / ".claude" / "hooks" / "_lib",
                 Path(repo) / ".claude" / "hooks" / "_lib",
                 Path(__file__).resolve().parents[1] / "templates" / "hooks" / "_lib"):
        table = base / "worktree-generated-paths.txt"
        if table.is_file():
            try:
                return parse_generated_patterns(table.read_text(encoding="utf-8",
                                                                errors="replace"))
            except OSError:
                continue
    return GeneratedPatterns()


def _sweep_owned_paths(project: str, repo: str) -> set[str]:
    """Paths VCO's session-worktree-reap sweep owns (its launch records)."""
    owned: set[str] = set()
    roots = {_norm(project), _norm(repo)}
    for root in roots:
        d = Path(root) / _RECORD_SUBDIR
        if not d.is_dir():
            continue
        try:
            records = sorted(d.glob("wt-*.json"))
        except OSError:
            continue
        for p in records:
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(rec, dict) and isinstance(rec.get("path"), str) and rec["path"]:
                owned.add(_norm(rec["path"]))
    return owned


def _candidates_for_repo(project: str, top: str, cwd: str,
                         deadline: _Deadline,
                         patterns: Optional[GeneratedPatterns] = None) -> list[Candidate]:
    entries = _worktree_entries(top, deadline)
    if not entries:
        return []
    main_entry = entries[0]
    if not main_entry.is_main or not main_entry.exists:
        return []
    main = main_entry.path
    main_sym = _symbolic_ref(main, "HEAD", deadline)
    main_branch: Optional[str] = None
    if main_sym and main_sym.startswith("refs/heads/"):
        main_branch = main_sym[len("refs/heads/"):]
    main_head = _rev_parse_commit(main, main_sym, deadline) if main_sym else None
    remote_heads = _remote_head_refs(main, deadline)
    defaults = _default_branches(main, main_branch, remote_heads, deadline)
    targets: list[str] = []
    if main_head:
        targets.append(main_head)
    for _name, ref in remote_heads:
        sha = _rev_parse_commit(main, ref, deadline)
        if sha and sha not in targets:
            targets.append(sha)
    owned = _sweep_owned_paths(project, top)
    if patterns is None:
        patterns = _load_generated_patterns(Path(project), top)

    out: list[Candidate] = []
    for wt in entries:
        if wt.is_main or not wt.exists:
            continue
        facts = WorktreeFacts(
            default_branches=defaults,
            sweep_owned=_norm(wt.path) in owned,
            contains_session_cwd=bool(cwd) and _is_inside(cwd, wt.path),
        )
        if verdict(wt, facts) is False:
            continue
        if not wt.branch or not wt.head:
            continue
        facts = replace(facts, has_own_commits=_has_own_commits(wt.path, wt.branch, deadline))
        if verdict(wt, facts) is False:
            continue
        facts = replace(facts, merged=_merged_into_any(main, wt.head, targets, deadline))
        if verdict(wt, facts) is False:
            continue
        facts = replace(facts, clean=_status_clean(wt.path, deadline))
        if verdict(wt, facts) is False:
            continue
        facts = replace(facts, in_use=_probe_in_use(wt.path, project, top, deadline))
        if not is_finished(wt, facts):
            continue
        ignored = _ignored_entries(wt.path, deadline)
        if ignored is None:
            continue  # a git error is a doubt: not listed
        unknown = tuple(classify_ignored(ignored, patterns))
        out.append(Candidate(path=wt.path, branch=wt.branch, main=main,
                             unknown_ignored=unknown))
    return out


def report(project: Path, session_cwd: Optional[str] = None,
           budget_s: float = TOTAL_BUDGET_S) -> str:
    """The reminder text (empty when there is nothing to say). Never raises."""
    try:
        proj = Path(os.path.realpath(str(project)))
        if not proj.is_dir():
            return ""
        cwd = session_cwd or os.getcwd()
        deadline = _Deadline(budget_s)
        roots = _allowed_repo_roots(proj)
        candidates: list[Candidate] = []
        seen: set[str] = set()
        for top in _repo_toplevels(roots, deadline):
            if deadline.expired():
                break
            patterns = _load_generated_patterns(proj, top)
            for c in _candidates_for_repo(str(proj), top, cwd, deadline, patterns):
                key = _norm(c.path)
                if key not in seen:
                    seen.add(key)
                    candidates.append(c)
        candidates.sort(key=lambda c: c.path)
        return build_report(candidates)
    except Exception:
        return ""


# ── CLI ──────────────────────────────────────────────────────────────────


def _cmd_report(a: argparse.Namespace) -> int:
    text = report(Path(a.project), session_cwd=a.cwd)
    if text:
        try:
            sys.stdout.write(text)
            sys.stdout.flush()
        except Exception:
            pass
    return 0


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m vco_lib.merged_worktrees",
                                 description="List merged git worktrees still on disk.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("report", help="print the reminder text (or nothing); exit 0 always")
    r.add_argument("--project", required=True, help="the project root")
    r.add_argument("--cwd", help="the session's cwd (never list a worktree that contains it)")
    r.set_defaults(fn=_cmd_report)
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        a = _parser().parse_args(argv)
    except SystemExit:
        return 0
    try:
        return int(a.fn(a))
    except Exception:
        return 0


if __name__ == "__main__":
    sys.exit(main())
