#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.101 WP-A3 — the ONE runner behind every injection surface.

Usage (the thin .sh/.ps1 wrappers of Wave 2 call exactly this)::

    hook_context_router.py <surface> [--intent-out FILE] [--claim]   # hook JSON on stdin

    surfaces: bash | read | write | edit | grep | agent | prompt

Contract
--------
* stdin  — the full Claude Code hook payload (session_id, prompt_id,
  transcript_path, cwd, tool_name, tool_input, tool_response). The query text
  NEVER travels through argv (R31 privacy discipline).
* stdout — the injection text for the wrapper to pass to
  ``emit_additional_context`` (non-agent surfaces), or the full
  ``updatedInput`` JSON envelope (agent surface ONLY — it round-trips every
  original ``tool_input`` field and mutates only ``prompt``; it NEVER emits
  ``permissionDecision``). Empty stdout = inject nothing.
* exit   — ALWAYS 0. A retrieval failure is silence, never a blocked tool.

Mechanism (one interpreter, one home):
* intent/query building — ``vco_lib.inject_intent`` (pure core, §2.1 table);
* concurrent legs — ``hook_dual_search.run_legs`` (the SAME thread-routed
  stdout capture the pre-edit dual driver uses; imported, not re-spawned);
* KG leg  — ``rl_kg_search.main()`` in-process with ``--injection-profile``
  (the §2.1 floors/tiers) and the surface's ``--task-type`` (WP-D: the RL
  retrieval events keep flowing, partitioned per surface);
* CG leg  — ``query_code_graph.main()`` in-process, ``structure callers
  <symbol> --hook-format`` (EXACT symbol lookup — the redesign issues no
  semantic code-graph queries from injection surfaces), one leg per symbol
  but one client and one read for all of them (``--with-symbols``), with
  ``--indexed-revision`` on revision-stamped policies and ``--source-file``
  for the same-language identity check;
* dedupe  — the SAME per-agent files and key format as ``_lib/seen-store.sh``
  (``seen_inject_<sid>.txt`` / ``seen_reads_<sid>.txt`` where ``<sid>`` is
  the per-AGENT state key ``<sid>__<agent_id>`` for subagent calls —
  ``vco_lib.hook_agent_key``, one home mirrored in ``_lib/session-id.*``;
  KG key ``title#sha1(body)[:12]``, CODE key ``full_name``) — MUST MATCH
  that lib; the ``agent`` surface (a brief) skips the dedupe, F10;
* budget  — per-injection 2 500-char soft cap + a per-TURN budget keyed by
  ``prompt_id`` AND the per-agent state key
  (``.claude/state/inject_budget_<sid>[_<aid>]_<pid>``; 6 000 chars for the
  main chat, 20 000 for a subagent run — v0.2.102 W6-C1, owner decision
  2026-10-07, one home ``vco_lib.inject_intent.turn_budget_chars``; past
  budget the blocks degrade to titles one-liners; missing prompt_id fails
  OPEN; the ``agent`` surface skips the turn budget entirely, F10);
* cache   — the shared ``.claude/state/query_cache/`` dir; the key algorithm
  (sha1 over the args joined with 0x1f) is ROUTER-OWNED since the v0.2.101
  retirement of ``_lib/query-cache.{sh,ps1}`` — the ``kgi``/``cgi``
  namespace split is the guard that must hold, so profile-gated blocks can
  never be served to the legacy
  surfaces' keys (and vice-versa). An empty result is cached (300 s) only
  when the lookup FINISHED with nothing above its floor; a timeout or an
  error (a raise, a non-zero producer exit, a KG query that failed on a
  collection) is never cached as empty (v0.2.107; §9 before it).

Kill switch: ``VCO_INJECT_PROFILE=off`` → exit 0 silently (checked first,
beside the wrappers' own check). Per-surface: ``VCO_PROMPT_INJECT=off``
disables ONLY the ``prompt`` surface (checked beside the global switch;
the prompt wrappers also check it before spawning anything).

Env seams (tests + Wave 2):
* ``VCO_ROUTER_KG_SCRIPT`` — path to the KG producer (default: sibling
  ``rl_kg_search.py``);
* ``VCO_CG_SCRIPT`` — path to ``query_code_graph.py`` (default: this
  checkout's ``templates/scripts/query_code_graph.py`` — not the project's
  copy, which is as old as its last bundle update);
* ``VCO_INJECT_BUDGET_S`` (default 6) — whole-run inner bound (fits under
  the smallest shipped surface timeout; injection is the deliberately
  bounded, silence-safe class per the 2026-10-06 owner ruling); counted
  from the hook's start since v0.2.104 E-2 (see ``VCO_HOOK_STARTED_AT``);
* ``VCO_HOOK_STARTED_AT`` — the wrapper's start, epoch seconds, exported by
  a wrapper just before it spawns this script so the budget covers the
  wrapper's own pre-spawn work (:func:`_run_deadline_anchor`);
* ``VCO_INJECT_LEG_TIMEOUT_S`` (default 4) — per-leg join bound;
* ``VCO_INJECT_HARD_DEADLINE_S`` (default 7, v0.2.105) — the run's HARD
  end-to-end deadline from the same anchor: a watchdog ends whatever is
  still running with exit 0 and no further injection
  (:func:`_arm_hard_deadline`);
* ``VCO_QUERY_CACHE_TTL`` (default 900) — the router's cache window; the
  knob's OTHER reader is the pre-edit wrapper's replay cache
  (pre-edit-context-inject), aligned so the replay never outlives the
  semantics it replays;
* ``VCO_CG_INJECT_CAP`` (default 40) — the seen-store's per-session
  code-graph inject cap (SAME counter file, ``seen_cginject_count_<sid>.txt``).

``--intent-out FILE`` writes the classification JSON (bash surface: the
BashIntent; other surfaces: their resolved plan) — the Wave-2 pre-bash
wrapper's ``pre_bash`` outcome-event seam (WP-D 2: intent + targets in the
payload). Best-effort: an unwritable path never fails the run.

``--claim`` (bash surface only, v0.2.101 N2) — one run per tool call: an
``O_CREAT|O_EXCL`` claim (:func:`claim_bash_call`) taken before any side
effect; the duplicate spawn a multi-match ``if`` group starts for the same
call exits 0 silently. The seen-store filter is additionally serialized per
session (:func:`filter_seen_blocks`) for near-simultaneous completions from
DIFFERENT calls.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

#: v0.2.104 E-2: the moment this interpreter reached its first statement —
#: taken BEFORE the vco_lib / producer imports below, so the run deadline
#: covers them. Used as the deadline anchor only for a real hook run
#: (``__main__``); an in-process caller anchors at its own call time.
_PROCESS_T0 = time.monotonic()
_DEADLINE_ANCHOR: Optional[float] = None

_HERE = Path(__file__).resolve().parent          # claude_mcp_servers/scripts
_ORCH_ROOT = _HERE.parent.parent
for _p in (str(_ORCH_ROOT), str(_HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from vco_lib.inject_intent import (  # noqa: E402
    BUDGET_GC_AGE_S,
    CG_SESSION_CAP_DEFAULT,
    INTENT_EDIT,
    INTENT_MECHANICAL,
    INTENT_READ,
    INTENT_SEARCH,
    agent_task_section,
    budget_state_path,
    cap_block,
    cg_policy,
    classify_bash,
    clean_identifier,
    edit_enclosing_symbols,
    file_pub_symbols,
    inject_exclude_folders,
    kg_gate,
    kg_query_for_targets,
    language_for_path,
    pattern_gate,
    prompt_query,
    sanitize_session_id,
    search_symbol_for_pattern,
    task_type_for,
    titles_one_liner,
    turn_budget_chars,
)
from vco_lib.atomic import claim_by_rename  # noqa: E402
from vco_lib.console_text import read_stdin_utf8  # noqa: E402
from vco_lib.env_values import env_float, env_int  # noqa: E402
from vco_lib.hook_agent_key import agent_state_key, sanitize_agent_id  # noqa: E402
from vco_lib.prompt_edit_nudge import nudge_block as _prompt_nudge_block  # noqa: E402

import hook_dual_search as _hds  # noqa: E402 — sibling module (sys.path above)

SURFACES = ("bash", "read", "write", "edit", "grep", "agent", "prompt")

_BASH_PROFILE_BY_INTENT = {
    INTENT_READ: "bash_read",
    INTENT_EDIT: "bash_edit",
    INTENT_SEARCH: "bash_search",
}

# (Wave-3: the dotted-extension FILENAME guard and the command-text symbol
# recovery moved INTO the classifier — inject_intent._recover_clean_symbol /
# _DOT_EXT_TOKEN_RE — one home, so the READ demotion rule can see what was
# recovered. The router keeps only the disk-based file_pub_symbols fallback.)


# --- payload parsing (the pre-bash-context-inject.sh:74-94 discipline) --------


def _first_content_string(obj) -> str:
    """Best-effort extraction of the Read tool_response text: walk the shape
    (it varies across harness versions) for the first plausible content
    string. Bounded — the response is only used for symbol extraction."""
    if isinstance(obj, str):
        return obj[:200_000]
    if isinstance(obj, dict):
        for key in ("content", "text", "file"):
            if key in obj:
                got = _first_content_string(obj[key])
                if got:
                    return got
        for val in obj.values():
            got = _first_content_string(val)
            if got:
                return got
    if isinstance(obj, list):
        for val in obj:
            got = _first_content_string(val)
            if got:
                return got
    return ""


def _resolve_project_root(payload: Dict) -> str:
    """``CLAUDE_PROJECT_DIR``, else the nearest VCO project above the hook
    payload's ``cwd`` (or the process cwd) — :func:`vco_lib.project_root.
    resolve_project_root`, the one home every ``.claude/state`` writer shares.

    ``""`` when no project encloses that directory: every state writer below
    treats an empty root as "no state" (no cache, no seen-store, no claim,
    no budget file). Pre-v0.2.102 the fallback was the BARE cwd, so a run
    from a subfolder planted ``<subfolder>/.claude/state/`` there.
    """
    from vco_lib.project_root import resolve_project_root

    start = str(payload.get("cwd") or "").strip() or None
    root = resolve_project_root(start)
    return str(root) if root is not None else ""


# --- query cache (router-owned namespaces) -----------------------------------
# Key algorithm: sha1 over the args joined with 0x1f (each arg FOLLOWED by
# the separator — printf '%s\x1f' "$@"), stored under
# .claude/state/query_cache/, TTL VCO_QUERY_CACHE_TTL default 900 (the same
# knob the pre-edit wrapper's replay cache reads). Since the v0.2.101
# retirement of _lib/query-cache.{sh,ps1} this algorithm has ONE owner: this
# file. The namespaces ("kgi"/"cgi") are the guard that must hold:
# profile-gated blocks must never
# be served under the legacy surfaces' keys. v0.2.107: a leg that FINISHED
# with nothing above its floor is cached as empty for 300 s; a timeout or
# error is never cached as empty. A zero-byte legacy entry still self-heals.


def _cache_dir(project_root: str) -> Optional[Path]:
    if not project_root:
        return None  # no resolvable project: never a cwd-relative cache
    try:
        d = Path(project_root) / ".claude" / "state" / "query_cache"
        d.mkdir(parents=True, exist_ok=True)
        return d
    except OSError:
        return None


def cache_key(*parts: str) -> str:
    joined = "".join(f"{p}\x1f" for p in parts)
    return hashlib.sha1(joined.encode("utf-8")).hexdigest()


_FINISHED_EMPTY = "\x1e"
FINISHED_EMPTY_TTL_S = 300.0


def cache_get(project_root: str, key: str) -> Optional[str]:
    d = _cache_dir(project_root)
    if d is None or not key:
        return None
    f = d / key
    try:
        if not f.is_file():
            return None
        blob = f.read_text(encoding="utf-8", errors="replace")
        ttl = (FINISHED_EMPTY_TTL_S if blob == _FINISHED_EMPTY else
               float(env_int("VCO_QUERY_CACHE_TTL", 900, minimum=1)))
        age = time.time() - f.stat().st_mtime
        if age >= ttl:
            return None
        if not blob:
            f.unlink(missing_ok=True)  # self-heal a legacy zero-byte poison entry
            return None
        return "" if blob == _FINISHED_EMPTY else blob
    except OSError:
        return None


def cache_leg_output(project_root: str, key: str, blob: str) -> None:
    """Cache a producer leg's output — unless it is the embedding-outage line
    (v0.2.102 W6-B2): that line is SHOWN once per run and never cached, so the
    next run re-probes the backend the watchdog may have healed."""
    from vco_lib.embed_outage import is_hook_unavailable_text

    if not is_hook_unavailable_text(blob):
        cache_put(project_root, key, blob)


def cache_put(project_root: str, key: str, blob: str) -> None:
    if not key or not blob:  # a timeout/error's empty capture is never cached
        return
    d = _cache_dir(project_root)
    if d is None:
        return
    # The atomic tmp+replace writer lives in ONE home (vco_lib.atomic —
    # tests/test_v0292_atomic_one_home.py ratchets hand-rolled copies).
    # fsync=False: the query cache is a performance layer, not a
    # crash-safety record — a lost entry is a stale miss, and the hook path
    # must not pay an fsync per injection.
    from vco_lib.atomic import atomic_write_text

    try:
        atomic_write_text(d / key, blob, fsync=False)
    except OSError:
        pass


def cache_finished_empty(project_root: str, key: str) -> None:
    """Remember an answered-empty leg for 300 s, never a timeout or error."""
    cache_put(project_root, key, _FINISHED_EMPTY)


# --- seen-store (Python parity with _lib/seen-store.sh) ------------------------
# MUST MATCH templates/hooks/_lib/seen-store.sh:
#   * file names  seen_inject_<sid>.txt / seen_reads_<sid>.txt under
#     .claude/state/ (vco_seen_store_path);
#   * KG key      "<title>#<sha1(NORMALIZED body)[:12]>" — normalized body =
#     trailing newline run collapsed to exactly one (empty stays empty);
#   * CODE key    "<full_name>" (first " | "-delimited header field);
#   * key fields  capped at 200 UTF-8 BYTES on a character boundary
#     (vco_cap_key_field);
#   * src rule    the LAST "| src=" occurrence, trailing whitespace trimmed;
#     reads-ledger match tries BOTH path shapes (as-is + the other of
#     absolute/repo-relative — vco_seen_src_matches);
#   * blind mode  an untrustworthy session ("" / "default") gets NO store:
#     every block passes, nothing is recorded.
#   * NOTE key    "<first field>" like CODE (v0.2.102 W6-N F-8: the
#     before-edit prompt-agent nudge, deduped per session per file).
# tests/test_v02101_inject_gates.py::TestSeenStoreParity drives BOTH
# implementations over one corpus.

_HEADER_RE = re.compile(r"^(KG|CODE|NOTE): (.+)$")


def seen_store_path(kind: str, session_id: str, project_root: str) -> str:
    """Mirror of vco_seen_store_path: "" when the session is untrustworthy."""
    if not session_id or session_id == "default" or not project_root:
        return ""
    return os.path.join(project_root, ".claude", "state",
                        f"seen_{kind}_{session_id}.txt")


def cap_key_field(text: str) -> str:
    """Mirror of vco_cap_key_field: 200 UTF-8 bytes, cut on a character
    boundary (continuation bytes 0b10xxxxxx are backed off)."""
    b = text.encode("utf-8")
    if len(b) <= 200:
        return text
    cut = 200
    while cut > 0 and (b[cut] & 0xC0) == 0x80:
        cut -= 1
    return b[:cut].decode("utf-8", "ignore")


def normalize_block_body(body: str) -> str:
    """Mirror of vco_seen_normalize_body: strip the trailing newline RUN,
    restore exactly one (empty body stays empty)."""
    stripped = body.rstrip("\n")
    return stripped + "\n" if stripped else ""


def _seen_lines(path: str) -> List[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return [ln.rstrip("\n") for ln in fh]
    except OSError:
        return []


def _src_matches(reads_file: str, src: str, project_root: str) -> bool:
    """Mirror of vco_seen_src_matches (both path shapes, exact match only)."""
    if not reads_file or not src:
        return False
    lines = _seen_lines(reads_file)
    if src in lines:
        return True
    if not project_root:
        return False
    if src.startswith("/"):
        root_prefix = project_root.rstrip("/") + "/"
        if src.startswith(root_prefix) and src[len(root_prefix):] in lines:
            return True
    else:
        if (project_root.rstrip("/") + "/" + src) in lines:
            return True
    return False


#: v0.2.101 N2: how long a router waits for a concurrent sibling to finish
#: its seen-store read-check-append. The holder's critical section is a few
#: file reads and appends (milliseconds) and a killed holder releases the
#: flock with its process, so expiring this means a holder genuinely stuck
#: mid-filter — see :func:`filter_seen_blocks` for why that injects nothing.
SEEN_LOCK_TIMEOUT_S = 1.0


def filter_seen_blocks(text: str, inject_file: str, reads_file: str,
                       project_root: str = "",
                       suppressed_out: Optional[List[str]] = None) -> str:
    """Mirror of vco_filter_seen_blocks. Parses the KG:/CODE: block stream,
    suppresses already-seen / already-Read blocks, records emitted keys.

    ``suppressed_out`` (v0.2.102 W3R-10, Python-only seam — the filtered
    OUTPUT is byte-identical, so the shell parity contract is unchanged):
    an optional list that receives the dedup key of every SUPPRESSED block
    (the capped first header field — the node title / code full_name). It
    stays EMPTY when the whole call is silenced by lock contention (the
    blocks were neither shown nor recorded), so a caller can tell "all
    suppressed" apart from "decided nothing".

    v0.2.101 N2: the check ("is this key in the store?") and the write
    ("record it") are one critical section under an exclusive lock on the
    ``<inject_file>.lock`` sidecar (:func:`vco_lib.atomic.exclusive_file_lock`,
    the same idiom as the budget and CG-cap counters). Unlocked, two routers
    finishing near-simultaneously for one session both read "unseen" and both
    inject the same block.

    Fail modes, chosen per cause:

    * **lock wait expires** (``LockTimeout``) → inject NOTHING. Contention IS
      the double-inject condition: another router for this session is inside
      the filter right now, and proceeding unlocked would re-create exactly
      the duplicate this lock exists to stop. Silence is this hook class's
      documented safe failure (the router's contract: a retrieval failure is
      silence), and the blocks stay unrecorded, so a later call can still
      inject them.
    * **lock file cannot be created/opened** (``OSError``) → run unlocked, the
      pre-N2 behaviour. Nothing is contending — the state dir is unusable, and
      then the seen-store append fails too, so dedupe is already off; refusing
      would silence injection for a broken state dir rather than for a race.
    * **no ``fcntl``** (Windows) → :func:`exclusive_file_lock` degrades to no
      mutual exclusion, its documented posture; the residual window there is
      the cross-SURFACE near-simultaneous case only — the commonest double
      fire (one multi-match Bash call spawning the wrapper twice) is stopped
      upstream by the bash surface's ``O_EXCL`` claim (``--claim``), which
      holds on every OS.
    """
    if not inject_file:
        return _filter_seen_blocks_unlocked(text, inject_file, reads_file,
                                            project_root, suppressed_out)
    import contextlib

    from vco_lib.atomic import LockTimeout, exclusive_file_lock

    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(exclusive_file_lock(
                Path(inject_file + ".lock"), timeout_s=SEEN_LOCK_TIMEOUT_S))
        except LockTimeout:  # before OSError: LockTimeout IS an OSError
            return ""  # suppressed_out stays empty — nothing was DECIDED
        except OSError:
            pass  # cannot lock at all → the unlocked pre-N2 behaviour
        return _filter_seen_blocks_unlocked(text, inject_file, reads_file,
                                            project_root, suppressed_out)


def _filter_seen_blocks_unlocked(text: str, inject_file: str, reads_file: str,
                                 project_root: str = "",
                                 suppressed_out: Optional[List[str]] = None,
                                 record: bool = True) -> str:
    """The filter body — callers go through :func:`filter_seen_blocks`.

    ``record=False`` is the router's read-only cached-replay check.
    """
    dedup_on = bool(inject_file)
    if dedup_on and record:
        try:
            with open(inject_file, "a", encoding="utf-8"):
                pass  # touch (the shell's `touch "$inject_file"` gate)
        except OSError:
            dedup_on = False

    out: List[str] = []
    cur_prefix = ""
    cur_first = ""
    cur_src = ""
    cur_block: List[str] = []
    cur_body: List[str] = []

    def _flush() -> None:
        nonlocal cur_prefix, cur_first, cur_src, cur_block, cur_body
        if not cur_prefix:
            cur_block, cur_body = [], []
            return
        if cur_prefix == "KG":
            body_norm = normalize_block_body("".join(cur_body))
            bh = hashlib.sha1(body_norm.encode("utf-8")).hexdigest()[:12]
            key = f"{cur_first}#{bh}"
        else:
            key = cur_first
        suppress = False
        if dedup_on:
            if key in _seen_lines(inject_file):
                suppress = True
            if not suppress and cur_src and reads_file and \
                    _src_matches(reads_file, cur_src, project_root):
                suppress = True
        if not suppress:
            out.extend(cur_block)
            if dedup_on and record:
                try:
                    with open(inject_file, "a", encoding="utf-8") as fh:
                        fh.write(key + "\n")
                except OSError:
                    pass
        elif suppressed_out is not None:
            suppressed_out.append(cur_first)  # W3R-10: the post-decision record
        cur_prefix, cur_first, cur_src = "", "", ""
        cur_block, cur_body = [], []

    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()  # the herestring's trailing newline, not a real line
    for line in lines:
        m = _HEADER_RE.match(line)
        if m:
            _flush()
            cur_prefix = m.group(1)
            rest = m.group(2)
            cur_first = cap_key_field(rest.split(" | ", 1)[0])
            cur_src = ""
            if "| src=" in rest:
                cur_src = rest.split("| src=")[-1].rstrip()
            cur_block = [line + "\n"]
            cur_body = []
        elif cur_prefix:
            cur_block.append(line + "\n")
            cur_body.append(line + "\n")
        else:
            if line.strip():
                out.append(line + "\n")
    _flush()
    return "".join(out)


# --- per-session code-graph cap (the seen-store's counter file) ---------------
# MUST MATCH _lib/seen-store.sh vco_cg_inject_count_path / vco_cg_inject_cap /
# vco_cg_inject_capped / vco_cg_inject_record.


def _cg_count_path(session_id: str, project_root: str) -> str:
    if not session_id or session_id == "default" or not project_root:
        return ""
    return os.path.join(project_root, ".claude", "state",
                        f"seen_cginject_count_{session_id}.txt")


def _cg_cap() -> int:
    return env_int("VCO_CG_INJECT_CAP", CG_SESSION_CAP_DEFAULT, minimum=1)


def _cg_capped(count_file: str) -> bool:
    if not count_file or not os.path.isfile(count_file):
        return False  # fail-open: a broken counter never blocks injection
    try:
        with open(count_file, "r", encoding="utf-8") as fh:
            n = int((fh.read() or "0").strip() or 0)
    except (OSError, ValueError):
        return False
    return n >= _cg_cap()


def _cg_record(count_file: str) -> None:
    """Read-modify-write under the shared lock (GLM re-review nit-5 — the
    same race class the budget charge fixed). Fail-open: a lost increment
    only delays the session cap; it never blocks or crashes a hook."""
    if not count_file:
        return
    from vco_lib.atomic import LockTimeout, exclusive_file_lock

    try:
        with exclusive_file_lock(Path(count_file + ".lock"), timeout_s=0.5):
            n = 0
            try:
                with open(count_file, "r", encoding="utf-8") as fh:
                    n = int((fh.read() or "0").strip() or 0)
            except (OSError, ValueError):
                n = 0
            with open(count_file, "w", encoding="utf-8") as fh:
                fh.write(f"{n + 1}\n")
    except (OSError, ValueError, LockTimeout):
        pass


# --- per-turn budget ----------------------------------------------------------
# The state file is the SAME one _lib/inject-budget.{sh,ps1} resolve
# (vco_lib.inject_intent.budget_state_path is the one home for the shape).


def _budget_used(path: Optional[str]) -> int:
    if not path or not os.path.isfile(path):
        return 0
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return int((fh.read() or "0").strip() or 0)
    except (OSError, ValueError):
        return 0


def _budget_charge(path: Optional[str], chars: int) -> None:
    """Read-modify-write UNDER the shared cross-platform lock (GLM review
    nit-4): concurrent hook processes in one turn would otherwise race the
    counter and undercount. Bounded wait (0.5 s) — an unchargeable budget
    degrades to under-counting, never to blocking or crashing the hook."""
    if not path or chars <= 0:
        return
    from vco_lib.atomic import LockTimeout, exclusive_file_lock

    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with exclusive_file_lock(Path(path + ".lock"), timeout_s=0.5):
            used = _budget_used(path)  # READ before the "w" open truncates
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(str(used + chars))
    except (OSError, ValueError, LockTimeout):
        pass


#: v0.2.102 W6-C2 (review R1 C2): age past which a ``warm_leg_*`` claim file
#: is garbage. The claim is only meaningful for ``_WARM_LEG_CLAIM_TTL_S``
#: (300 s); a week is far past any warmer that could still own it.
WARM_LEG_GC_AGE_S = 7 * 24 * 3600.0


def _budget_gc(project_root: str) -> None:
    """Hourly full-scan GC for the router's small state files.

    The scan is never truncated at 200 entries: a young first page must not
    hide older garbage behind it. One stamp read per hook is the normal cost;
    directory scans and the single stamp write happen at most once an hour.
    """
    if not project_root:
        return
    now = time.time()
    state = Path(project_root) / ".claude" / "state"
    stamp = state / "router_gc.stamp"
    try:
        if now - stamp.stat().st_mtime < 3600:
            return
    except OSError:
        pass

    def sweep(directory: Path, max_age: float, predicate) -> None:
        cutoff = now - max_age
        try:
            entries = list(os.scandir(directory))
        except OSError:
            return
        for entry in entries:
            try:
                if not predicate(entry.name) or not entry.is_file(follow_symlinks=False):
                    continue
                if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                    Path(entry.path).unlink()
            except OSError:
                continue

    cache_ttl = float(env_int("VCO_QUERY_CACHE_TTL", 900, minimum=1))
    sweep(state, BUDGET_GC_AGE_S, lambda n: n.startswith("inject_budget_"))
    sweep(state, WARM_LEG_GC_AGE_S, lambda n: n.startswith("warm_leg_"))
    # Per-session files of chats idle for two weeks: the keyword matcher's
    # dedup file (templates/scripts/agent-skill-keyword-match.py writes it in
    # this same state dir; this sweep is its one GC home) and the seen-store.
    sweep(state, 14 * 24 * 3600.0, lambda n: n.startswith((
        "keyword_suggest_", "seen_inject_", "seen_reads_", "seen_cginject_count_")))
    sweep(state / "query_cache", cache_ttl, lambda _n: True)
    sweep(state / _WARM_HELD_DIRNAME, cache_ttl, lambda _n: True)
    try:
        from vco_lib.atomic import atomic_write_text

        atomic_write_text(stamp, str(int(now)) + "\n", fsync=False)
    except OSError:
        pass


# --- plan building (per surface) ----------------------------------------------


def _kg_limit(profile: str) -> int:
    """KG --limit for a profile: its gate's row cap (3 by table; the gate is
    non-None whenever a plan sets kg_profile, but the helper keeps the
    Optional contract honest for the type checker and future callers)."""
    gate = kg_gate(profile)
    return (gate.max_rows if gate else 0) or 3


class _Plan:
    """What the router will query for one hook event (pure data)."""

    def __init__(self) -> None:
        self.kg_query: str = ""
        self.kg_profile: str = ""          # "" → no KG leg
        self.kg_limit: int = 3
        self.cg_symbols: List[Tuple[str, str]] = []   # (symbol, source_file)
        self.cg_profile: str = ""          # "" → no CG leg
        self.rev_pin: str = ""             # resolved sha the CG stamp must match
        self.rev_gate: bool = False        # enforce the stamp comparison
        self.intent_out: dict = {}


def _resolve_rev(rev: str, cwd: str) -> str:
    """``git rev-parse --verify <rev>^{commit}`` — "" when unresolvable.
    Timeout 5 s: a local git metadata call (milliseconds when healthy) sized
    with headroom for slow storage, per the 2026-10-06 owner ruling on
    shipped timeouts — generous for the operation's real cost class."""
    if not rev or not cwd:
        return ""
    try:
        r = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--verify", f"{rev}^{{commit}}"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    sha = (r.stdout or "").strip()
    return sha if r.returncode == 0 and re.fullmatch(r"[0-9a-f]{7,64}", sha) else ""


def _bash_plan(payload: Dict, cwd: str) -> _Plan:
    plan = _Plan()
    command = str((payload.get("tool_input") or {}).get("command") or "")
    # v0.2.102 W5-D: the PowerShell tool feeds the same surface; the
    # classifier reads its command through the Bash-equivalent translation.
    tool = str(payload.get("tool_name") or "Bash")
    bi = classify_bash(command, cwd, tool)
    plan.intent_out = bi.to_dict()
    if bi.intent == INTENT_MECHANICAL:
        return plan  # no query, no injection, no RL retrieval event
    profile = _BASH_PROFILE_BY_INTENT[bi.intent]

    # CG symbol recovery runs BEFORE the KG leg: the in-place EDIT surface's
    # KG query folds the same symbols in (the Edit tool's shape — v0.2.102
    # S16-8 R5).
    policy = cg_policy(profile)
    symbols: List[str] = []
    if policy.enabled:
        symbols = list(bi.symbols)
        # Wave-3: command-text symbol recovery moved INTO the classifier
        # (inject_intent._recover_clean_symbol — one home, so the READ
        # demotion rule can see what was recovered). What remains here is
        # the disk-dependent fallback: a source-file target's own top-level
        # symbols ("only if a clean symbol is recovered; else silent" —
        # recovery from the TARGET is the owner-rule shape: never from
        # command prose). The READ fallback's 2-symbol cap is the §2.1
        # WEAK-surface taper (bash_read: 0.75 floor, titles-only below
        # 0.85, single_chunk above — the table's smallest surface): v0.2.102
        # S16-8 measured full alignment with the Read surface's 5 on the
        # replay corpus — precision 0.625 → 0.556 for NO recall gain
        # (0.857), so the taper stays and the prefix relation is pinned in
        # tests/test_v02102_bash_injection_parity.py instead.
        if bi.intent in (INTENT_READ, INTENT_EDIT) and not symbols:
            cap = 2 if bi.intent == INTENT_READ else 3
            for t in bi.targets:
                abs_t = t if os.path.isabs(t) else os.path.join(cwd, t) if cwd else t
                if language_for_path(abs_t) and os.path.isfile(abs_t):
                    symbols.extend(file_pub_symbols(abs_t)[:cap])
                    if symbols:
                        break
        if policy.require_clean_symbol:
            symbols = [s for s in symbols if clean_identifier(s)]

    # KG leg (none on SEARCH — §2.1)
    if kg_gate(profile) is not None:
        if bi.write_snippet:
            query = bi.write_snippet[:200]
        else:
            topic = kg_query_for_targets(bi.targets, cwd)
            if bi.intent == INTENT_EDIT and bi.write_kind == "inplace":
                # v0.2.102 S16-8 R5: an in-place edit (sed -i / perl -pi)
                # mirrors the Edit tool's KG query — "<topic> <symbols>".
                # Overwrite shapes (tee / redirect / cp) keep the Write
                # tool's topic-only key.
                parts = [p for p in (topic, " ".join(symbols[:3])) if p]
                query = " ".join(parts)[:200]
            else:
                query = topic
        if query:
            plan.kg_query = query
            plan.kg_profile = profile
            plan.kg_limit = _kg_limit(profile)

    # CG leg — exact symbols only (§2.1 "exact def+callers")
    if policy.enabled:
        source_file = bi.targets[0] if bi.targets else ""
        plan.cg_symbols = [(s, source_file) for s in symbols[:3]]
        if plan.cg_symbols:
            plan.cg_profile = profile
        # Revision pin: `git show <rev>:<path>` reads — resolve the rev now;
        # an UNRESOLVABLE rev means the CG stamp can never be confirmed →
        # the CG leg stays silent (rev_gate with rev_pin "" drops everything).
        if policy.revision_stamp and bi.rev_paths:
            rev, _path = bi.rev_paths[0]
            plan.rev_gate = True
            plan.rev_pin = _resolve_rev(rev, cwd)
    return plan


def _read_plan(payload: Dict, cwd: str) -> _Plan:
    plan = _Plan()
    tool_input = payload.get("tool_input") or {}
    file_path = str(tool_input.get("file_path") or "")
    if not file_path:
        return plan
    content = _first_content_string(payload.get("tool_response"))
    profile = "read_code" if language_for_path(file_path) else "read_docs"
    plan.intent_out = {"surface": "read", "file_path": file_path, "profile": profile}
    if kg_gate(profile) is not None:
        query = kg_query_for_targets([file_path], cwd)
        if query:
            plan.kg_query = query
            plan.kg_profile = profile
            plan.kg_limit = _kg_limit(profile)
    policy = cg_policy(profile)
    if policy.enabled:
        syms = file_pub_symbols(file_path, content or None)[:5]
        plan.cg_symbols = [(s, file_path) for s in syms]
        if plan.cg_symbols:
            plan.cg_profile = profile
    return plan


def _write_plan(payload: Dict, cwd: str) -> _Plan:
    plan = _Plan()
    tool_input = payload.get("tool_input") or {}
    file_path = str(tool_input.get("file_path") or "")
    if not file_path:
        return plan
    plan.intent_out = {"surface": "write", "file_path": file_path}
    profile = "write"
    if kg_gate(profile) is not None:
        # KG keyed on module name + sibling dir (the path topic), never on
        # the content (§C3: a new file's own text is not a useful query).
        query = kg_query_for_targets([file_path], cwd)
        if query:
            plan.kg_query = query
            plan.kg_profile = profile
            plan.kg_limit = _kg_limit(profile)
    policy = cg_policy(profile)
    if policy.enabled and os.path.isfile(file_path):
        # A REWRITE: the on-disk file's symbols are in the graph. A brand-new
        # file's symbols are not indexed yet — no CG leg (querying them would
        # return nothing or, worse, a same-named stranger).
        syms = file_pub_symbols(file_path)[:3]
        plan.cg_symbols = [(s, file_path) for s in syms]
        if plan.cg_symbols:
            plan.cg_profile = profile
    return plan


def _edit_plan(payload: Dict, cwd: str) -> _Plan:
    plan = _Plan()
    tool_input = payload.get("tool_input") or {}
    file_path = str(tool_input.get("file_path") or "")
    old_string = str(tool_input.get("old_string") or "")
    if not file_path:
        return plan
    profile = "edit"
    symbols = edit_enclosing_symbols(file_path, old_string) if old_string else []
    plan.intent_out = {"surface": "edit", "file_path": file_path,
                       "symbols": symbols}
    if kg_gate(profile) is not None:
        topic = kg_query_for_targets([file_path], cwd)
        parts = [p for p in (topic, " ".join(symbols)) if p]
        query = " ".join(parts)[:200]
        if query:
            plan.kg_query = query
            plan.kg_profile = profile
            plan.kg_limit = _kg_limit(profile)
    policy = cg_policy(profile)
    if policy.enabled and symbols:
        plan.cg_symbols = [(s, file_path) for s in symbols[:3]]
        plan.cg_profile = profile
    return plan


def _grep_plan(payload: Dict, cwd: str) -> _Plan:
    plan = _Plan()
    tool_input = payload.get("tool_input") or {}
    pattern = str(tool_input.get("pattern") or "")
    plan.intent_out = {"surface": "grep", "pattern_is_identifier": bool(pattern_gate(pattern))}
    # v0.2.102 S16-8 R2: the symbol decision is the classifier's ONE HOME
    # (search_symbol_for_pattern) — the bash SEARCH segment and this surface
    # answer the same question. Before R2 the SF-3 multi-word retry was
    # bash-only, so Grep(pattern='def foo') produced NO key where
    # `grep -n 'def foo' f` produced 'foo'.
    sym = search_symbol_for_pattern(pattern)
    if not sym:
        return plan  # a regex fragment is not an exact-lookup key (pub(crate) class)
    plan.intent_out["symbol"] = sym
    policy = cg_policy("grep")
    if policy.enabled:
        source = str(tool_input.get("path") or "")
        plan.cg_symbols = [(sym, source if os.path.isfile(source) else "")]
        plan.cg_profile = "grep"
    return plan  # no KG leg on grep (§2.1)


def _agent_plan(payload: Dict, cwd: str) -> _Plan:
    plan = _Plan()
    tool_input = payload.get("tool_input") or {}
    prompt = str(tool_input.get("prompt") or "") or str(tool_input.get("description") or "")
    task = agent_task_section(prompt)
    plan.intent_out = {"surface": "agent", "has_task": bool(task)}
    if not task:
        return plan
    profile = "agent_brief"
    gate = kg_gate(profile)
    if gate is not None:
        plan.kg_query = task[:400]
        plan.kg_profile = profile
        plan.kg_limit = gate.max_rows or 3
    return plan  # no CG leg on the agent surface (§2.1: keep the brief small)


def _prompt_plan(payload: Dict, cwd: str) -> _Plan:
    """v0.2.102 W6-F: the UserPromptSubmit surface — the shipped "search the
    KG on every prompt" promise (README.md:108-113, GETTING_STARTED.md:
    321-323). The query is the user's prompt TEXT (:func:`prompt_query`
    owns the trim/skip rule) — the one prose query in the redesign, because
    prose is all a prompt carries. KG leg only: §2.1 issues no semantic
    code-graph queries from injection surfaces, and a prompt yields no
    exact-lookup symbol.

    ``prompt_id`` IS a common hook-input field and is normally PRESENT on
    UserPromptSubmit (it names the prompt being submitted — the field the
    per-turn budget keys on, so the budget applies per turn here as on
    every other surface). It may be ABSENT (the vendor docs' "absent until
    the first user input" edge, older harnesses); the budget then fails
    OPEN for that one turn (budget_state_path's documented None-sentinel).
    The per-injection soft cap bounds the block either way, and the
    surface fires once per prompt by construction."""
    plan = _Plan()
    query = prompt_query(str(payload.get("prompt") or ""))
    plan.intent_out = {"surface": "prompt", "has_query": bool(query)}
    if not query:
        return plan
    gate = kg_gate("prompt")
    if gate is not None:
        plan.kg_query = query
        plan.kg_profile = "prompt"
        plan.kg_limit = gate.max_rows or 3
    return plan


_PLAN_BUILDERS = {
    "bash": _bash_plan,
    "read": _read_plan,
    "write": _write_plan,
    "edit": _edit_plan,
    "grep": _grep_plan,
    "agent": _agent_plan,
    "prompt": _prompt_plan,
}


# --- legs ---------------------------------------------------------------------


HOOK_QUERY_SLOTS = 2
HOOK_QUERY_SLOT_WAIT_S = 5.0


def _run_producer_main(mod) -> None:
    """Run a producer's ``main()`` the way every leg must (v0.2.107 HR-1).

    ``rl_kg_search.main`` is async; the ``VCO_ROUTER_KG_SCRIPT`` /
    ``VCO_CG_SCRIPT`` seams may point at a SYNC stub — accept both (the
    producer contract is "a main() whose argv is pinned"). A non-zero int
    return (``query_code_graph.main`` returns 1 on a connect failure or an
    exception) is an ERROR, raised as ``SystemExit`` so
    ``hook_dual_search._run_leg`` records the leg as ``error``: never cached
    as a finished-empty answer, and eligible for the warmer.
    """
    result = mod.main()
    if inspect.iscoroutine(result):
        result = asyncio.run(result)
    if isinstance(result, int) and not isinstance(result, bool) and result != 0:
        raise SystemExit(result)


@contextlib.contextmanager
def _query_slot(wait_s: Optional[float] = None):
    """Hold one of ``HOOK_QUERY_SLOTS`` machine-wide query slots (A-008).

    Owner ruling (v0.2.107): at most two routers query Weaviate at once across
    every session and project on the machine; a router with no free slot
    WAITS up to five seconds, then skips its legs for that fire (yields
    False) with one stderr line. The slots are :func:`vco_lib.atomic.
    machine_slot`'s — one mechanism, not a second semaphore. ``machine_slot``
    queues forever (a background-driver contract), so the take runs in a
    daemon holder thread: on the interactive timeout the holder is told to
    let go of any slot it takes later without running anything, so a skipped
    fire neither runs unbounded nor leaks a slot.

    If the slot directory itself cannot be used (``machine_slot`` raises),
    the run proceeds unbounded with a stderr line — the same degradation
    ``machine_slot`` applies where file locks are unsupported; the bound is a
    resource cap, never a reason to silence injection for good.
    """
    from vco_lib.atomic import machine_slot
    from vco_lib.paths import vct_root_dir

    if wait_s is None:
        wait_s = HOOK_QUERY_SLOT_WAIT_S
    acquired = threading.Event()
    release = threading.Event()
    failed = threading.Event()

    def hold() -> None:
        try:
            with machine_slot(vct_root_dir() / "hook_router_slots",
                              slots=HOOK_QUERY_SLOTS,
                              wait_s=wait_s, poll_s=0.05):
                acquired.set()
                release.wait()
        except Exception as exc:  # noqa: BLE001
            failed.set()
            acquired.set()
            print(f"[hook_context_router] query slot unusable, running unbounded: {exc!r}",
                  file=sys.stderr)

    holder = threading.Thread(target=hold, name="vco-hook-query-slot", daemon=True)
    holder.start()
    if not acquired.wait(wait_s):
        release.set()
        print(f"[hook_context_router] no query slot within {wait_s:g} s; "
              "skipping injection for this fire", file=sys.stderr)
        yield False
        return
    try:
        yield True
    finally:
        release.set()
        if not failed.is_set():
            holder.join(timeout=0.2)


def _resolve_kg_script() -> Path:
    env = (os.environ.get("VCO_ROUTER_KG_SCRIPT") or "").strip()
    if env:
        return Path(env)
    return _HERE / "rl_kg_search.py"


def _resolve_cg_script() -> Optional[Path]:
    env = (os.environ.get("VCO_CG_SCRIPT") or "").strip()
    if env:
        p = Path(env)
        return p if p.is_file() else None
    p = _ORCH_ROOT / "templates" / "scripts" / "query_code_graph.py"
    return p if p.is_file() else None


def _cg_argv(symbol: str, source_file: str, policy, together: List[str]) -> List[str]:
    """``together``: every symbol this run still has to look up. The first
    leg's process-wide read answers all of them (v0.2.113 A-034)."""
    argv = ["structure", "callers", symbol, "--hook-format",
            "--with-symbols", ",".join(together)]
    if policy.revision_stamp:
        argv.append("--indexed-revision")
    if source_file:
        argv += ["--source-file", source_file]
        if policy.exclude_self_file:
            argv += ["--exclude-file", source_file]
    return argv


def _kg_cache_key(plan: _Plan, prompt_id: str) -> str:
    """The KG leg's cache key — PER TURN (owner decision 2026-11-18, R31).

    ``prompt_id`` is part of the key, so a KG result lives for one turn: a
    later turn re-queries (the result follows that turn's conversation text
    and the current KG). The code-graph leg is keyed per symbol WITHOUT it.
    Excluding profiles also carry their effective folder list, so a result
    cached under one list cannot be served under another. Warmers inherit the
    same environment and receive this already-resolved key.
    """
    extra: List[str] = []
    gate = kg_gate(plan.kg_profile)
    if gate is not None and gate.exclude_folders:
        extra.append(",".join(inject_exclude_folders()))
    return cache_key("kgi", plan.kg_profile, plan.kg_query,
                     str(plan.kg_limit), prompt_id, *extra)


def _run_legs(plan: _Plan, sid: str, prompt_id: str, project_root: str,
              transcript_path: str, deadline: float) -> Tuple[str, str]:
    """Run the enabled (cache-missing) legs concurrently; return (kg, cg)
    raw text. Soft-fail everywhere: any producer problem yields ""."""
    kg_text = ""
    cg_text = ""
    kg_key = ""
    kg_served_key = ""
    cg_keys: Dict[int, Tuple[str, str, str]] = {}

    if plan.kg_profile and plan.kg_query:
        kg_key = _kg_cache_key(plan, prompt_id)
        cached = cache_get(project_root, kg_key)
        if cached is not None:
            kg_text = cached
            kg_served_key = kg_key  # v0.2.105: may carry a warmer-held ctx
            kg_key = ""  # served; nothing to put back
    policy = cg_policy(plan.cg_profile) if plan.cg_profile else None
    cg_symbol_texts: Dict[int, str] = {}
    if policy is not None and policy.enabled and plan.cg_symbols:
        count_file = _cg_count_path(sid, project_root)
        if _cg_capped(count_file):
            plan.cg_symbols = []  # session cap reached — skip the leg entirely
            plan.intent_out["cg_capped"] = True
        else:
            for index, (symbol, source_file) in enumerate(plan.cg_symbols):
                key = cache_key("cgi", plan.cg_profile, symbol, source_file)
                cached = cache_get(project_root, key)
                if cached is not None:
                    cg_symbol_texts[index] = cached
                else:
                    cg_keys[index] = (key, symbol, source_file)
    else:
        plan.cg_symbols = []

    legs: Dict[str, Callable[[], None]] = {}
    # L4: what a detached cache-warmer needs to re-run a timed-out/error leg.
    warm_kg: Dict[str, object] = {}
    warm_cg: Dict[int, Dict[str, object]] = {}

    # v0.2.104 E-2: the producer modules are LOADED inside their leg (the
    # worker thread), never here in the main thread. A cold producer import
    # (weaviate-client, grpc, pydantic: 4.7-11.6 s measured cold) used to run
    # BEFORE the join deadline existed, so a cold Write took import + legs
    # and overran the then 10 s PreToolUse registration. Inside the leg it is
    # bounded by the same deadline as the query itself.
    if kg_key:
        kg_script = _resolve_kg_script()
        if kg_script.is_file():
            try:
                # v0.2.102 W6-F fix-round (review MEDIUM): the producer's
                # lazy weaviate_mcp.server import runs inside the leg, i.e.
                # in run_legs' WORKER thread, and that module registers a
                # SIGHUP handler AT IMPORT TIME — signal.signal raises
                # ValueError off the main thread. The original W6-F fix
                # warmed the import here in the main thread (masked on
                # CG-bearing surfaces by query_code_graph.py's own
                # main-thread module-level import); the ROOT fix now lives
                # in _lib/sighup_handler.py, whose
                # register_sighup_exit_handler is a logged no-op off the
                # main thread — so ANY non-main-thread importer is safe
                # and the warm-import shim is retired (one home, not two).
                argv = [plan.kg_query, "--limit", str(plan.kg_limit),
                        "--hook-format", "--injection-profile", plan.kg_profile,
                        "--task-type", task_type_for(plan.kg_profile)]
                if transcript_path:
                    argv += ["--transcript", transcript_path]
                warm_kg = {"script": str(kg_script), "argv": [str(a) for a in argv]}

                def _kg_leg(script=kg_script, kg_argv=tuple(argv)) -> None:
                    mod = _hds._load_cg_module(script)
                    _hds._pin_argv(mod, list(kg_argv))
                    _run_producer_main(mod)

                legs["kg"] = _kg_leg
            except BaseException as exc:  # noqa: BLE001 — never block the tool
                print(f"[hook_context_router] KG leg setup failed: {exc!r}",
                      file=sys.stderr)

    if cg_keys:
        cg_script = _resolve_cg_script()
        if cg_script is not None:
            try:
                cg_module = None
                cg_module_lock = threading.Lock()
                together = [symbol for _key, symbol, _file in cg_keys.values()]
                for index, (key, symbol, source_file) in cg_keys.items():
                    argv = _cg_argv(symbol, source_file, policy, together)
                    warm_cg[index] = {"script": str(cg_script),
                                      "argv": [str(a) for a in argv]}

                    def _cg_leg(script=cg_script, cg_argv=tuple(argv)) -> None:
                        nonlocal cg_module
                        # One producer import and one argv shim, serialized as
                        # before; only the per-symbol captures are independent.
                        with cg_module_lock:
                            if cg_module is None:
                                cg_module = _hds._load_cg_module(script)
                            _hds._pin_argv(cg_module, [str(a) for a in cg_argv])
                            _run_producer_main(cg_module)

                    legs[f"cg_{index}"] = _cg_leg
            except BaseException as exc:  # noqa: BLE001
                print(f"[hook_context_router] CG leg setup failed: {exc!r}",
                      file=sys.stderr)

    # v0.2.107 (A-008): only a run that has a leg to RUN takes a machine-wide
    # query slot; cache hits never wait. No slot within 5 s → the uncached
    # legs are skipped for this fire (nothing cached, nothing warmed) and
    # only what the cache already held is returned.
    slot = _query_slot() if legs else contextlib.nullcontext(False)
    with slot as acquired:
        if legs and not acquired:
            legs = {}
            kg_key = ""
            cg_keys = {}
        results = None
        if legs:
            remaining = deadline - time.monotonic()
            leg_timeout = min(env_float("VCO_INJECT_LEG_TIMEOUT_S", 4.0, above=0),
                              max(remaining, 0.1))
            results = _hds.run_legs(legs, leg_timeout_s=leg_timeout)
    if results is not None:
        statuses = getattr(results, "status", {})
        warm_spec: Dict[str, Dict] = {}
        if kg_key:
            kg_text = (results.get("kg") or "").strip()
            status = statuses.get("kg", "finished" if kg_text else "timed_out")
            if status == "finished":
                if kg_text:
                    cache_leg_output(project_root, kg_key, kg_text + "\n")
                    kg_text = kg_text + "\n"
                else:
                    cache_finished_empty(project_root, kg_key)
            elif warm_kg:
                warm_spec["kg"] = dict(warm_kg, cache_key=kg_key)
            if kg_text and not kg_text.endswith("\n"):
                kg_text += "\n"
        for index, (key, _symbol, _source) in cg_keys.items():
            name = f"cg_{index}"
            raw = (results.get(name) or "").strip()
            status = statuses.get(name, "finished" if raw else "timed_out")
            if status == "finished":
                if raw:
                    cg_symbol_texts[index] = raw + "\n"
                    cache_leg_output(project_root, key, raw + "\n")
                else:
                    cache_finished_empty(project_root, key)
            elif index in warm_cg:
                warm_spec[name] = dict(warm_cg[index], cache_key=key)
        # Finished-empty is an answer and is cached for 300 s. Only a timeout
        # or error may be warmed; neither is ever written as an empty verdict.
        if warm_spec:
            _spawn_leg_warmer(project_root, warm_spec)
    if kg_served_key:
        # The KG producer is the only leg that stages a citation ctx; a
        # cache entry the L4 warmer filled is a retrieval first SHOWN now.
        _promote_warm_held(project_root, kg_served_key)
    cg_text = "".join(cg_symbol_texts.get(i, "") for i in range(len(plan.cg_symbols)))
    return kg_text, cg_text


def _read_replay_is_fully_seen(plan: _Plan, state_sid: str, project_root: str,
                               prompt_id: str = "") -> bool:
    """True when every cached block for this Read is already suppressed.

    Any cache miss (including a legacy absent/timeout result) returns False so
    the producer runs normally. The seen filter is read-only here; emission
    still owns the atomic check-and-record on a run that has something new.
    """
    texts: List[str] = []
    if plan.kg_profile and plan.kg_query:
        key = _kg_cache_key(plan, prompt_id)
        cached = cache_get(project_root, key)
        if cached is None:
            return False
        texts.append(cached)
    if plan.cg_profile:
        for symbol, source_file in plan.cg_symbols:
            key = cache_key("cgi", plan.cg_profile, symbol, source_file)
            cached = cache_get(project_root, key)
            if cached is None:
                return False
            texts.append(cached)
    combined = "\n".join(text for text in texts if text)
    if not combined.strip():
        return bool(texts)
    inject = seen_store_path("inject", state_sid, project_root)
    reads = seen_store_path("reads", state_sid, project_root)
    if not inject:
        return False
    unseen = _filter_seen_blocks_unlocked(
        combined, inject, reads, project_root, record=False)
    return not unseen.strip()


#: L4: a warmer claim younger than this belongs to a sibling warmer for the
#: SAME cache key — don't stack a second detached producer run on it. Well
#: under the query-cache TTL so the claim never masks a key the cache has
#: already aged out.
_WARM_LEG_CLAIM_TTL_S = 300.0


def _spawn_leg_warmer(project_root: str, legs_spec: Dict[str, Dict]) -> None:
    """L4 (v0.2.102 W6-C1): run the missed legs DETACHED and let them fill
    the query cache for the next identical call.

    The child is this same script with the hidden ``--warm-legs`` argv; the
    job spec (producer script, pinned argv, cache key) rides STDIN as JSON —
    the query text never travels through argv (R31). Detach shape: a new
    session on POSIX (the ``setsid`` discipline of stop-codegraph-drain's
    ``_drain_spawn_detached``), its own windowless console + process group on
    Windows (:func:`vco_lib.windowless_spawn.detached_popen_kwargs`). A per-key
    ``O_CREAT|O_EXCL`` claim (:func:`vco_lib.atomic.claim_once`) stops a
    slow backend from stacking one warmer per interactive call. Soft-fail:
    any spawn problem drops the warming, never the hook."""
    from vco_lib.atomic import claim_once

    claimed: Dict[str, Dict] = {}
    for name, leg in legs_spec.items():
        key = str(leg.get("cache_key") or "")
        if not key or not project_root:
            continue
        claim = Path(project_root) / ".claude" / "state" / \
            f"warm_leg_{hashlib.md5(key.encode('utf-8'), usedforsecurity=False).hexdigest()[:16]}"
        if claim_once(claim, stale_after_s=_WARM_LEG_CLAIM_TTL_S) is False:
            continue  # a sibling warmer already owns this key
        claimed[name] = leg
    if not claimed:
        return
    spec = {"project_root": project_root, "legs": claimed}
    from vco_lib.windowless_spawn import detached_popen_kwargs

    popen_kwargs: Dict[str, object] = detached_popen_kwargs()
    try:
        proc = subprocess.Popen(
            [sys.executable, str(_HERE / "hook_context_router.py"), "--warm-legs"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, **popen_kwargs)
        proc.stdin.write(json.dumps(spec).encode("utf-8"))
        proc.stdin.close()
    except (OSError, ValueError):
        pass


#: v0.2.105: the folder where the L4 warmer HOLDS the citation ctx its
#: producer run would have staged (one ``<cache_key>.json`` per warmed key),
#: instead of staging it into ``rl_pending`` — and, since v0.2.107, the
#: retrieval events it would have posted to the hub. Nobody has seen a warmed
#: retrieval yet; it becomes a real retrieval only when an interactive run
#: serves that cache entry, which then stages the held ctx
#: (:func:`_promote_warm_held`). A held file nobody served expires with the
#: query cache (:func:`_budget_gc`).
_WARM_HELD_DIRNAME = "rl_warm_held"


def _warm_held_path(project_root: str, key: str) -> Optional[Path]:
    if not project_root or not re.fullmatch(r"[0-9a-f]{8,64}", key or ""):
        return None
    return Path(project_root) / ".claude" / "state" / _WARM_HELD_DIRNAME / f"{key}.json"


def _install_warm_hold_interceptor(held: List[Dict], held_events: List[Dict]) -> None:
    """In the ``--warm-legs`` child ONLY: replace
    ``citation_pending.stage_pending`` so a producer run records its staging
    call into ``held`` and writes NOTHING to ``rl_pending``. Same interception
    point as :func:`_install_staged_ctx_run_id_wrapper` (the producers import
    ``stage_pending`` lazily at call time). Returns ``None`` to the producer,
    exactly like a soft-failed stage.

    A-014 / HOOKS-04 (v0.2.107): the producer's RETRIEVAL EVENTS are held the
    same way — ``search_pipeline.hand_off_deferred`` (which the KG producer
    imports at call time and calls after printing) is replaced by a recorder,
    so a warmer run posts nothing to the hub; :func:`_promote_warm_held` sends
    them when an interactive run shows the entry. Before, every warmer run
    wrote its retrieval (and dual-log twin) to ``rl_events`` whether or not
    anyone ever saw it."""
    import claude_mcp_servers.rl_client.citation_pending as _cp
    import claude_mcp_servers.rl_client.search_pipeline as _sp
    from claude_mcp_servers.rl_client.deferred_emit import hold

    def _hold(**kwargs):
        held.append(dict(kwargs))
        return None

    def _hold_events(items) -> str:
        held_events.extend(hold(items))
        return "held"

    _cp.stage_pending = _hold
    _sp.hand_off_deferred = _hold_events


def _write_warm_held(project_root: str, key: str, held: List[Dict],
                     events: Optional[List[Dict]] = None) -> None:
    path = _warm_held_path(project_root, key)
    if path is None or not (held or events):
        return
    from vco_lib.atomic import atomic_write_json

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, {"held": held, "events": list(events or [])},
                          indent=None, fsync=False)
    except (OSError, TypeError, ValueError):
        pass  # the RL label for an unseen retrieval is lost; the cache is not


def _set_staging_transcript_env(transcript_path: str, agent_id: str) -> None:
    """Export this run's exact staging transcript (``VCT_TRANSCRIPT_PATH``,
    read by ``citation_pending.stage_pending``) or pop it when it is not
    known — one rule, ``citation_pending.staging_transcript_for``. A failed
    import pops it (the file is then staged without a path, as before)."""
    try:
        from claude_mcp_servers.rl_client.citation_pending import (
            TRANSCRIPT_ENV,
            staging_transcript_for,
        )
    except Exception:  # noqa: BLE001 — never break the run for RL staging
        os.environ.pop("VCT_TRANSCRIPT_PATH", None)
        return
    own = staging_transcript_for(transcript_path, agent_id)
    if own:
        os.environ[TRANSCRIPT_ENV] = own
    else:
        os.environ.pop(TRANSCRIPT_ENV, None)


def _promote_warm_held(project_root: str, key: str) -> None:
    """An interactive run served cache entry ``key``: if the L4 warmer held a
    citation ctx for it, stage it NOW — through the module attribute, so the
    run-id wrapper stamps it and :func:`_amend_pending_citations` prunes the
    nodes this run does not show, exactly as for a fresh retrieval. The
    session and agent are this run's (``stage_pending`` reads
    ``VCT_AGENT_ID`` / ``VCT_BRIEF_TOOL_USE_ID``; the session resolves as the
    KG producer resolves it), and the stage time is the time it was shown.
    The held file is taken by an atomic rename, so two runs serving the same
    entry stage it once. A run with NO session of its own does not promote at
    all (v0.2.105 fix round): the held kwargs still carry the WARMER child's
    session id — the spawner that missed the deadline, whose transcript never
    showed this retrieval — and staging under it is negative-label noise. The
    held file is left for the next run that can attribute it (and expires with
    its cache entry otherwise). Soft-fail everywhere."""
    path = _warm_held_path(project_root, key)
    if path is None:
        return
    try:
        import claude_mcp_servers.rl_client.citation_pending as _cp
        from claude_mcp_servers.rl_client.telemetry_emit import resolve_session_id
    except Exception:  # noqa: BLE001 — never break the run for RL staging
        return
    session = resolve_session_id("")
    if not session:
        return  # no honest owner for this retrieval: promote nothing
    taken = claim_by_rename(path, ".taken.")
    if taken is None:
        return  # nothing held (the common case), or a sibling run took it
    try:
        doc = json.loads(taken.read_text(encoding="utf-8"))
        held = doc.get("held")
        events = doc.get("events")
    except (OSError, ValueError, AttributeError):
        held = events = None
    finally:
        try:
            taken.unlink()
        except OSError:
            pass
    if isinstance(events, list) and events:
        # The warmer's retrieval events, now that the retrieval is shown —
        # under THIS run's session (A-014 / HOOKS-04).
        try:
            from claude_mcp_servers.rl_client.deferred_emit import release_held

            release_held(events, session_id=session)
        except Exception:  # noqa: BLE001 — never break the run for RL telemetry
            pass
    if not isinstance(held, list):
        return
    for kwargs in held:
        if not isinstance(kwargs, dict) or not isinstance(kwargs.get("ctx"), dict):
            continue
        kwargs = dict(kwargs)
        kwargs.pop("agent_id", None)
        # v0.2.106: the transcript is this run's too (VCT_TRANSCRIPT_PATH).
        kwargs.pop("transcript_path", None)
        kwargs["session_id"] = session
        kwargs["project_root"] = project_root
        try:
            _cp.stage_pending(**kwargs)
        except Exception:  # noqa: BLE001
            continue


#: HR-3 (v0.2.107): the longest a ``--warm-legs`` child holds a machine-wide
#: query slot for one leg (``VCO_WARM_LEG_TIMEOUT_S`` overrides). Far above a
#: healthy lookup; it only stops a producer whose own network timeouts add up
#: from starving every hook of a slot.
WARM_LEG_TIMEOUT_S = 120.0


def _warm_legs_main() -> int:
    """The ``--warm-legs`` child: re-run the specced producer legs with no
    interactive deadline (each leg is bounded only by
    :data:`WARM_LEG_TIMEOUT_S`, HR-3) and write their output into the query
    cache. Emits nothing, records no seen-store, charges no budget, stages NO
    citation ctx and posts NO retrieval event — the interactive run owns all
    of those; this process only warms the cache. A citation ctx and the
    retrieval events the producer would have staged and posted are HELD beside
    the cache entry instead (:func:`_install_warm_hold_interceptor`): until an
    interactive run shows that entry, nobody has seen the retrieval, so it
    is not a training label (v0.2.105). A finished empty output is cached for
    300 s and holds no ctx; a timeout/error — partial output included —
    remains uncached (v0.2.107)."""
    held: List[Dict] = []
    held_events: List[Dict] = []
    _install_warm_hold_interceptor(held, held_events)
    try:
        spec = json.loads(read_stdin_utf8() or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return 0
    if not isinstance(spec, dict):
        return 0
    project_root = str(spec.get("project_root") or "")
    legs_spec = spec.get("legs")
    if not project_root or not isinstance(legs_spec, dict):
        return 0
    modules: Dict[str, object] = {}  # one load each: symbols share one read
    for name, leg in legs_spec.items():
        if not isinstance(leg, dict):
            continue
        key = str(leg.get("cache_key") or "")
        script = Path(str(leg.get("script") or ""))
        argv = leg.get("argv")
        if not key or not isinstance(argv, list) or not script.is_file():
            continue
        if cache_get(project_root, key) is not None:
            continue  # a sibling warmer (or the interactive run) filled it
        try:
            mod = modules.get(str(script)) or _hds._load_cg_module(script)
            modules[str(script)] = mod
        except BaseException:  # noqa: BLE001 — a warmer never raises
            continue
        _hds._pin_argv(mod, [str(a) for a in argv])

        def _run(mod=mod) -> None:
            _run_producer_main(mod)

        held.clear()
        held_events.clear()
        with _query_slot() as acquired:
            if not acquired:
                continue
            # HR-3: the slot is held for at most WARM_LEG_TIMEOUT_S; a leg
            # still running then is abandoned and this process ends (below),
            # which releases the slot (an OS file lock) with it.
            leg_results = _hds.run_legs(
                {str(name): _run},
                leg_timeout_s=env_float("VCO_WARM_LEG_TIMEOUT_S", WARM_LEG_TIMEOUT_S,
                                        above=0))
        if _hds.legs_abandoned():
            _flush_and_exit(0)
        out = (leg_results or {}).get(str(name)) or ""
        status = getattr(leg_results, "status", {}).get(str(name), "error")
        out = out.strip()
        if status != "finished":
            # HR-1: an errored leg (a non-zero producer exit, a raise, or a
            # KG search that failed on a collection) is never cached — not as
            # empty, and not its partial output as the complete answer.
            continue
        if out:
            cache_leg_output(project_root, key, out + "\n")
            if cache_get(project_root, key) is not None:
                _write_warm_held(project_root, key, list(held), list(held_events))
        elif cache_get(project_root, key) is None:
            # A warmer's leg that FINISHED with nothing is a finished-empty
            # answer.
            cache_finished_empty(project_root, key)
    return 0


# --- emission -----------------------------------------------------------------


def _cg_revision_stamp(cg_text: str) -> Optional[str]:
    for line in cg_text.splitlines():
        if line.startswith("CODE-REV:"):
            return line.split(":", 1)[1].strip()
    return None


def _strip_stamp_lines(text: str) -> str:
    return "".join(ln + "\n" for ln in text.splitlines()
                   if not ln.startswith("CODE-REV:"))


def _emit_agent(tool_input: Dict, prompt: str, kg_text: str,
                suggest_text: str = "") -> str:
    """The agent envelope: EVERY original tool_input field echoed verbatim,
    only `prompt` modified, NO permissionDecision (never auto-approve).
    Budget degradation already happened upstream (the per-block titles
    degrade) — this function must not re-transform the text. v0.2.102
    W6-C2 (census F9): the keyword matcher's agent/skill suggestions ride
    the SAME envelope (one PreToolUse hook, one ``updatedInput``)."""
    updated = dict(tool_input)  # JSON round-trip preserves unknown fields
    text = prompt
    injected = kg_text.strip()
    if injected:
        text += f"\n\n[KG context for this task]:\n{injected}"
    suggested = suggest_text.strip()
    if suggested:
        text += f"\n\n[Agent/skill suggestions for this task]:\n{suggested}"
    updated["prompt"] = text
    return json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "updatedInput": updated,
        }
    }, ensure_ascii=False)


# --- W6-C2 (census F9): agent/skill suggestions for a subagent's brief ------

#: The shared keyword matcher (one home with the UserPromptSubmit
#: suggestions, agent-skill-keyword-suggest.{sh,ps1}).
_KEYWORD_MATCHER = "agent-skill-keyword-match.py"


def _resolve_keyword_matcher(project_root: str) -> Optional[Path]:
    """The project's installed matcher first, the orchestrator's template
    copy second (the same chain the shell wrappers use)."""
    for cand in (Path(project_root) / ".claude" / "scripts" / _KEYWORD_MATCHER,
                 _HERE.parent.parent / "templates" / "scripts" / _KEYWORD_MATCHER):
        if project_root and cand.is_file():
            return cand
    return None


def _definition_tools(project_root: str, agent_type: str) -> Optional[List[str]]:
    """The ``tools:`` list of the agent definition named ``agent_type`` (its
    ``name`` frontmatter, else file stem) in the project's then the user's
    agents dir — ``None`` when the definition is unknown or declares no
    ``tools:`` (it then inherits every tool)."""
    if not agent_type:
        return None
    from vco_lib.paths import claude_user_dir

    roots = [Path(project_root) / ".claude" / "agents", claude_user_dir() / "agents"]
    for root in roots:
        try:
            files = sorted(root.glob("*.md"))
        except OSError:
            continue
        for path in files:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            front: Dict[str, str] = {}
            if text.startswith("---"):
                end = text.find("\n---", 3)
                for line in text[3:end if end > 0 else 0].splitlines():
                    m = re.match(r"^([A-Za-z_][\w-]*)\s*:\s*(.*?)\s*$", line)
                    if m:
                        front[m.group(1)] = m.group(2).strip("\"'")
            if front.get("name", path.stem) != agent_type:
                continue
            raw = front.get("tools", "")
            if not raw:
                return None
            return [t for t in re.split(r"[\s,\[\]]+", raw) if t]
    return None


def _agent_suggestions(payload: Dict, project_root: str) -> str:
    """Agent/skill suggestions for the subagent being launched, from its
    brief. SubagentStart carries no launch prompt (probe 2026-10-13), so
    this is the only place the brief and the subagent type both exist.

    Agents are suggested only when the subagent can spawn one (its
    definition's ``tools:`` lists Agent/Task, or declares no list — it then
    inherits every tool; an unknown type over-suggests, the retired hook's
    rule). Workflows are main-loop only. NO per-session dedupe: the reader
    is a fresh context that has seen none of the parent's suggestions (the
    F10 rule the KG half follows). Soft-fail to ""."""
    tool_input = payload.get("tool_input") or {}
    prompt = str(tool_input.get("prompt") or "")
    if not prompt.strip() or not project_root:
        return ""
    matcher = _resolve_keyword_matcher(project_root)
    if matcher is None:
        return ""
    try:
        mod = _hds._load_cg_module(matcher)
        root = Path(project_root)
        tools = _definition_tools(project_root, str(tool_input.get("subagent_type") or ""))
        may_spawn = tools is None or any(t.lower() in ("agent", "task") for t in tools)
        agents = mod.collect_agents(root) if may_spawn else []
        skills = mod.collect_skills(root)
        hit_agents = [(n, sd) for n, kw, sd in agents if mod.any_match(kw, prompt)]
        hit_skills = [(n, sd) for n, kw, sd in skills if mod.any_match(kw, prompt)]
        return str(mod.format_suggestion(hit_agents, hit_skills, []) or "")
    except Exception:  # noqa: BLE001 — a suggestion must never break the brief
        return ""


def _emit_agent_suggestions_only(payload: Dict, suggest_text: str) -> int:
    """The agent surface's exit when no KG block survived: the suggestions
    alone still ride the envelope (when there is a real ``prompt`` field to
    append to — the router never synthesizes one)."""
    tool_input = payload.get("tool_input") or {}
    if suggest_text.strip() and "prompt" in tool_input:
        _emit(_emit_agent(tool_input, str(tool_input.get("prompt") or ""), "",
                          suggest_text))
    return 0


# --- W3R-10: the staged citation ctx must match what reached the transcript --


def _block_titles(text: str) -> List[str]:
    """Capped first header fields (node title / code full_name) of every
    KG:/CODE: block in a leg-output stream — the identity the pending
    citation ctx's node ``title`` is matched against."""
    titles: List[str] = []
    for line in text.splitlines():
        m = _HEADER_RE.match(line)
        if m:
            titles.append(cap_key_field(m.group(2).split(" | ", 1)[0]))
    return titles


#: W3R-10/batch-8: the run id of the router run currently in flight in
#: THIS process (set by :func:`main`, cleared on its exit). Empty outside
#: a run — the staged-ctx wrapper is then a pure passthrough, so importing
#: this module into a LONGER-LIVED process (tests do; the replay harness
#: calls ``main()`` in-process) can never change ``citation_pending``'s
#: behaviour for anyone else.
_CURRENT_RUN_ID = ""

#: v0.2.105: run id → the pending-citation files THIS process staged under
#: it (recorded by the staged-ctx wrapper below). :func:`_amend_pending_citations`
#: amends exactly these and never lists the ``rl_pending`` directory: that
#: directory is shared by every chat of the project and holds one 1-8 MB
#: ctx per retrieval until the Stop drain scores it — 4 800 files / 7 GB
#: were measured on a busy project, a ~90 s read in the hook's main thread
#: AFTER the leg deadline, which is what timed out most injection hooks.
#: The append comes from a leg's worker thread (list.append is atomic).
_STAGED_BY_RUN: Dict[str, List[str]] = {}


def _install_staged_ctx_run_id_wrapper() -> None:
    """Wrap ``citation_pending.stage_pending`` to stamp ``router_run_id``.

    The staging happens inside the KG leg's producer
    (``search_pipeline._populate_citation_cache`` →
    ``citation_pending.stage_pending``), which imports ``stage_pending``
    LAZILY at call time — so wrapping the attribute on the
    ``citation_pending`` module BEFORE the legs run is the one supported
    interception point (no producer file is touched). While a run is in
    flight (``_CURRENT_RUN_ID`` set by :func:`main`), every ctx this
    process stages carries ``ctx["router_run_id"]``, which
    :func:`_amend_pending_citations` requires before it will amend a file:
    a session + mtime window alone cannot tell a sibling concurrent
    router's freshly staged ctx (same session, nodes it DID show) from
    this run's own — the batch-8 review's MEDIUM. Outside a run the
    wrapper changes NOTHING (ctx passed through untouched). Soft-fail: an
    unpatchable staging path simply leaves files unstamped, and unstamped
    files are never amended (the pre-fix behaviour for them).
    """
    try:
        import claude_mcp_servers.rl_client.citation_pending as _cp
    except Exception:  # noqa: BLE001 — never break the run for the stamp
        return
    if getattr(_cp.stage_pending, "_vco_router_run_stamped", False):
        return  # installed already (idempotent per process)
    _original = _cp.stage_pending

    def _stage_with_run_id(**kwargs):
        rid = _CURRENT_RUN_ID
        if not rid:
            return _original(**kwargs)  # no run in flight: untouched
        ctx = kwargs.get("ctx")
        ctx = dict(ctx) if isinstance(ctx, dict) else {}
        ctx["router_run_id"] = rid
        kwargs["ctx"] = ctx
        staged = _original(**kwargs)
        if staged:
            _STAGED_BY_RUN.setdefault(rid, []).append(str(staged))
        return staged

    _stage_with_run_id._vco_router_run_stamped = True  # type: ignore[attr-defined]
    _cp.stage_pending = _stage_with_run_id


def _amend_pending_citations(project_root: str, sid: str,
                             suppressed_titles: List[str],
                             run_id: str,
                             staged: Optional[List[Path]] = None,
                             shown_titles: Optional[List[str]] = None) -> None:
    """Drop never-shown nodes from the pending citation ctx this run staged.

    W3R-10 (v0.2.102): the RL retrieval event + the citation pending file
    are produced INSIDE the KG leg — before this router's seen-store
    suppression and full-suppression exits decide. A repeat query whose
    blocks are all already-seen therefore staged a ctx whose nodes the
    model never saw, and the Stop-hook drain would compute citation labels
    for them (systematic label noise on the repeat cohort). This is the
    router-side half: after the decision, remove the suppressed nodes from
    the ctx (the titles still shown — budget degradation keeps the header —
    stay), record what was dropped, and delete a ctx left with no nodes
    (nothing shown → nothing citable). Soft-fail everywhere; never raises.

    Scope guard (batch-8 MEDIUM): ONLY pending files whose ctx carries
    THIS run's ``router_run_id`` stamp (:func:`_stamp_staged_ctx_with_run_id`)
    AND whose payload ``session_id`` matches are touched — earlier runs'
    files, unstamped files and sibling concurrent routers' files (same
    session, their own run id) own their own ctx.

    Candidates (v0.2.105): ``staged`` — default: the files this process's
    staged-ctx wrapper recorded for ``run_id`` (:data:`_STAGED_BY_RUN`).
    The shared ``rl_pending`` directory is never listed or scanned: the
    cost of this step is the handful of files the run itself wrote, not
    the size of every chat's unscored backlog. The stamp + session checks
    above still apply to every candidate.
    """
    if (not suppressed_titles and shown_titles is None) or not sid or sid == "default" or not project_root:
        return
    if not run_id:
        return
    supp = set(suppressed_titles)
    shown = set(shown_titles) if shown_titles is not None else None
    files = [Path(p) for p in (list(_STAGED_BY_RUN.get(run_id, ()))
                               if staged is None else staged)]
    if not files:
        return
    from claude_mcp_servers.rl_client.citation_pending import write_pending

    for f in files:
        try:
            payload = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict) or payload.get("session_id") != sid:
            continue
        ctx = payload.get("ctx")
        if not isinstance(ctx, dict) or ctx.get("router_run_id") != run_id:
            continue
        file_supp = set(supp)
        if shown is not None:
            for key in ("nodes", "other_nodes"):
                for node in ctx.get(key) or []:
                    if isinstance(node, dict):
                        title = cap_key_field(str(node.get("title", "")))
                        if title not in shown:
                            file_supp.add(title)
        removed: List[str] = []
        for key in ("nodes", "other_nodes"):
            nodes = ctx.get(key)
            if not isinstance(nodes, list):
                continue
            keep = []
            for n in nodes:
                if isinstance(n, dict) and \
                        cap_key_field(str(n.get("title", ""))) in file_supp:
                    removed.append(str(n.get("title", "")))
                else:
                    keep.append(n)
            ctx[key] = keep
        if not removed:
            continue
        prev = ctx.get("router_suppressed_titles")
        merged = sorted(set((prev if isinstance(prev, list) else []) + removed))
        ctx["router_suppressed_titles"] = merged
        if not ctx.get("nodes"):
            # No shown node left → the drain could only compute labels for
            # never-shown context. The staged ctx is dead; remove it.
            try:
                f.unlink()
            except OSError:
                pass
            continue
        try:
            write_pending(f, payload)  # the pending writer: ctx last
        except OSError:
            pass


# --- bash double-fire claim (v0.2.101 N2) -------------------------------------
# The §C1 settings group registers the bash wrapper once per matching `if`
# rule, so ONE multi-match tool call (`cat x | grep y`) spawns it TWICE,
# concurrently, with the same payload. Before N2 both spawns ran the legs,
# both could inject the same block, and the wrapper's pairing dedupe
# (`find -mmin -1` on the state file, BEFORE either spawn wrote it) let two
# cold spawns both write state and both emit a `pre_bash` event — an orphan
# RL event. `--claim` makes the FIRST spawn the only one: an `O_CREAT|O_EXCL`
# claim per tool call, taken before anything with a side effect.

#: A claim younger than this belongs to a sibling spawn of the SAME call. It
#: only bounds the fallback key (no `tool_use_id` in the payload), where a
#: genuine re-run of the identical command inside the window is treated as
#: the same call — the window the pre-N2 `find -mmin -1` guard already used.
BASH_CLAIM_TTL_S = 60.0

#: Claims are one tiny file per Bash call; older than this they are garbage.
#: Far above the TTL so the GC never races a live takeover decision.
_BASH_CLAIM_GC_AGE_S = 3600.0
_BASH_CLAIM_GC_MAX = 200


def bash_claim_path(payload: Dict, project_root: str) -> str:
    """``.claude/state/bash_claim_<sid>_<md5(cmd)[:16]>[_<tool_use_id>]``, or "".

    Both sibling spawns receive the same payload, so they derive the same
    name. ``tool_use_id`` (present in current harness payloads) makes the key
    exactly one tool call — a re-run of the same command is a new id and is
    never suppressed; without it the key falls back to (session, command)
    bounded by :data:`BASH_CLAIM_TTL_S`. The md5 prefix is the same shape as
    the wrapper's pairing hash (naming only — nothing joins on it).
    """
    if not project_root:
        return ""
    command = str((payload.get("tool_input") or {}).get("command") or "")
    if not command:
        return ""
    sid = sanitize_session_id(str(payload.get("session_id") or "")) or "default"
    digest = hashlib.md5(command.encode("utf-8"), usedforsecurity=False).hexdigest()[:16]
    tuid = re.sub(r"[^A-Za-z0-9_-]", "", str(payload.get("tool_use_id") or ""))[:64]
    name = f"bash_claim_{sid}_{digest}" + (f"_{tuid}" if tuid else "")
    return os.path.join(project_root, ".claude", "state", name)


def _bash_claim_gc(state_dir: Path) -> None:
    """Bounded best-effort sweep of old claims (never raises).

    L3 cost note (OD-18, S2N2 re-review): the sweep is one ``glob`` of the
    flat ``.claude/state`` dir capped at ``_BASH_CLAIM_GC_MAX`` (200)
    one-file ``stat`` calls — single-digit milliseconds on spinning disks,
    no index needed because claims are one tiny file per Bash call and the
    1 h GC age sits far above the 60 s TTL, so the GC never races a live
    takeover decision.

    OD-18 separation invariant — EPHEMERAL vs DURABLE state in this dir:

    * EPHEMERAL (this GC and the wrappers' 1-day ``find`` GC may delete):
      ``bash_claim_*`` (this sweep), ``bash_task_*`` / ``bash_intent_*``
      (one-shot pairing + classification handoffs, both re-derivable and
      expired by the wrapper's ``-mtime +1`` sweep).
    * DURABLE (NO claim/pairing GC may EVER touch): the per-session
      seen-store ``seen_inject_<sid>.txt`` / ``seen_reads_<sid>.txt`` /
      ``seen_cginject_count_<sid>.txt`` (the record of what was already
      injected/Read — survives across turns and reboots by design), the
      ``rl_pending/`` citation queue (scored at its chat's end by its own
      owner; abandoned files collected after ``RL_CITATION_ABANDONED_DAYS``) and the
      ``inject_budget_*`` / ``query_cache`` state. The globs here are the
      guard: they match ``bash_claim_*`` ONLY, so the durable stores are
      unreachable from this sweep by construction.

    Root cause of the double fire (OD-18 "fix the cause"): the §C1 settings
    group registers the bash wrapper once per matching ``if`` rule
    (``settings.json.*.template``), so ONE multi-match command spawns it
    once per MATCHING RULE — concurrently, same payload. The per-call
    ``O_EXCL`` claim (:func:`claim_bash_call`) is the cross-rule dedupe;
    this GC only reclaims the claim files that mechanism leaves behind.
    """
    try:
        cutoff = time.time() - _BASH_CLAIM_GC_AGE_S
        for f in list(state_dir.glob("bash_claim_*"))[:_BASH_CLAIM_GC_MAX]:
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                continue
    except OSError:
        pass


def claim_bash_call(payload: Dict, project_root: str) -> bool:
    """True → this spawn proceeds; False → a sibling spawn owns this call.

    Losing is NOT an error: the loser is a duplicate of a run already in
    flight, so it exits 0 with empty stdout and writes no intent file — the
    wrapper then has nothing to inject, no state to write, no event to emit.
    Any output from it could only be a second copy of the winner's.

    Undecidable (``claim_once`` → None: unwritable state dir) proceeds — the
    pre-N2 behaviour. A state dir that cannot take a claim cannot take the
    pairing file either, so the worst case is a duplicate injection; refusing
    would silence every Bash injection for a broken state dir.
    """
    path = bash_claim_path(payload, project_root)
    if not path:
        return True
    from vco_lib.atomic import claim_once

    claim = Path(path)
    _bash_claim_gc(claim.parent)
    return claim_once(claim, stale_after_s=BASH_CLAIM_TTL_S) is not False


def main(argv: Optional[List[str]] = None) -> int:
    global _CURRENT_RUN_ID
    argv = list(sys.argv[1:] if argv is None else argv)
    # L4 (v0.2.102 W6-C1): the detached cache-warmer child. Handled BEFORE
    # the run-id stamp — a warmer shows nothing, so nothing it stages may
    # be treated as this-run ctx (the stamp is the amendment gate).
    if argv and argv[0] == "--warm-legs":
        try:
            return _warm_legs_main()
        except BaseException as exc:  # noqa: BLE001 — a warmer never raises
            print(f"[hook_context_router] warm-legs soft-fail: {exc!r}",
                  file=sys.stderr)
            return 0
    # W3R-10/batch-8: give THIS run an id and let the staged-ctx wrapper
    # stamp it (passthrough outside a run — see _CURRENT_RUN_ID). Cleared
    # on every exit so an in-process caller (tests, embedders) is never
    # left with a stale stamp on later stage_pending calls.
    _CURRENT_RUN_ID = f"router_{os.getpid()}_{time.time_ns()}"
    _install_staged_ctx_run_id_wrapper()
    try:
        return _main(argv)
    except BaseException as exc:  # noqa: BLE001 — exit 0 ALWAYS; a retrieval
        # failure is silence, never a blocked tool call.
        print(f"[hook_context_router] soft-fail: {exc!r}", file=sys.stderr)
        return 0
    finally:
        _STAGED_BY_RUN.pop(_CURRENT_RUN_ID, None)
        _CURRENT_RUN_ID = ""


def _emit_prompt_nudge(payload: Dict, sid: str, project_root: str,
                       prompt_id: str, turn_cap: int) -> None:
    """v0.2.102 W6-N F-8 (owner ruling 2026-10-12): before an Edit/Write of a
    prompt-shaped file, suggest the project's ENABLED prompt-authoring agent
    (:mod:`vco_lib.prompt_edit_nudge` decides both). Printed FIRST, as a
    ``NOTE:`` block that went through the session seen-store, so it is shown
    at most once per session per file — on this run and on the edit
    wrapper's cache replay alike (the shell/PowerShell filters parse NOTE
    too). An untrustworthy session (no store) gets no nudge: without a
    store "at most once" cannot be kept, and silence is the safe side.

    Inside the injection budgets like every other block (W6-N review
    NIT-6): capped by the per-injection soft cap, degraded to its header
    line (which keeps the dedup identity) once the per-turn budget is
    spent, and CHARGED to the per-turn budget before the KG/CODE legs read
    it, so the blocks that follow in the same run see the NOTE's cost.

    ``sid``/``turn_cap`` (v0.2.102 W6-C1): the PER-AGENT state key and its
    budget cap — a subagent's edit nudge charges the subagent's own
    20 000-char bucket, not the main chat's 6 000."""
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}
    file_path = str(tool_input.get("file_path") or "")
    block = _prompt_nudge_block(file_path, project_root, tool_input)
    inject_file = seen_store_path("inject", sid, project_root)
    if not block or not inject_file:
        return
    shown = filter_seen_blocks(block, inject_file, "", project_root)
    if not shown.strip():
        return
    text = cap_block(shown.strip("\n"))
    budget_path = budget_state_path(sid, prompt_id, project_root)
    if _budget_used(budget_path) + len(text) > turn_cap:
        text = text.split("\n", 1)[0]
    _emit(text)
    _budget_charge(budget_path, len(text) + 1)


def _run_deadline_anchor() -> float:
    """The monotonic instant the run's budget is counted from (v0.2.104 E-2).

    The harness timeout (30 s for every injection registration) runs from
    the moment it spawned the WRAPPER, not from when this function body
    starts: interpreter start-up, the module imports and the wrapper's own
    pre-spawn work all spend it. So the anchor is the EARLIEST trustworthy
    start we know of:

    * a real hook run (``__main__``) — this interpreter's first statement
      (``_PROCESS_T0``), not the call to ``_main``;
    * ``VCO_HOOK_STARTED_AT`` — the wrapper's own start, epoch seconds,
      exported just before it spawns this script. Honoured only when it is
      plausible (in the past, under 60 s ago); a stale or garbage value from
      an ambient env is ignored rather than collapsing the budget.

    An in-process caller (tests, embedders) anchors at the call itself.
    """
    now = time.monotonic()
    anchor = _DEADLINE_ANCHOR if _DEADLINE_ANCHOR is not None else now
    raw = (os.environ.get("VCO_HOOK_STARTED_AT") or "").strip()
    if raw and _DEADLINE_ANCHOR is not None:
        try:
            elapsed = time.time() - float(raw)
        except ValueError:
            elapsed = -1.0
        if 0.0 <= elapsed <= 60.0:
            anchor = min(anchor, now - elapsed)
    return anchor


def _hard_exit_if_legs_abandoned(rc: int) -> None:
    """End a hook run NOW when a producer leg was abandoned (v0.2.104 E-2).

    ``run_legs`` abandons a leg that misses the deadline on a daemon thread,
    but a producer that itself started NON-daemon threads (asyncio's default
    executor, a ``concurrent.futures`` pool inside a client library) keeps
    the interpreter alive at exit: ``concurrent.futures`` joins its workers
    in an exit hook, so the process outlived its deadline by the producer's
    own network timeout (measured: a 4 s leg deadline, a 15 s process). The
    output was already written; flush it and leave without the joins."""
    if not _hds.legs_abandoned():
        return
    _flush_and_exit(rc)


def _flush_and_exit(rc: int) -> None:
    """Flush every stdio stream and end the process without the interpreter's
    exit joins (non-daemon threads, ``concurrent.futures`` workers)."""
    for stream in (sys.stdout, sys.__stdout__, sys.stderr, sys.__stderr__):
        try:
            if stream is not None:
                stream.flush()
        except Exception:  # noqa: BLE001 — exiting anyway
            pass
    os._exit(rc)


# --- the HARD end-to-end deadline (v0.2.105) ---------------------------------
# ``VCO_INJECT_BUDGET_S`` bounds only the producer legs' JOIN. Everything the
# main thread does before and after them — the seen-store filter, the
# citation amendment, the budget charge, the warmer spawn, interpreter exit —
# had no bound, and one of them (the amendment's scan of the shared
# rl_pending backlog) took ~90 s on a busy project: injection hooks hit the
# harness's then 10 s timeout on 65-92 % of their runs. The watchdog below is the
# run's last word: at the hard deadline the process ends with exit 0 and
# whatever it has already EMITTED (a block is emitted whole or not at all —
# :data:`_EMIT_LOCK`), i.e. it degrades to "no injection", never to a hook the
# harness has to kill. It is armed only for a real hook run (``__main__``),
# never for an in-process caller and never for the detached ``--warm-legs``
# cache warmer (no hard deadline by design, L4; its hold of a query slot is
# bounded per leg by WARM_LEG_TIMEOUT_S, HR-3).

#: Seconds from the run's anchor (:func:`_run_deadline_anchor` — the wrapper's
#: start when it exported ``VCO_HOOK_STARTED_AT``) to the hard exit. Above the
#: 6 s leg budget (owner ruling 2026-10-06, sized for cold producer imports on
#: slow hardware) and far under the 30 s registration of every injection
#: surface (raised from 10 s in v0.2.113: on a busy machine the interpreter
#: may only reach the watchdog after 8-10 s, and was killed before it could
#: end the run itself). A larger ``VCO_INJECT_BUDGET_S`` does not move it: the hard
#: deadline wins.
HARD_DEADLINE_ENV = "VCO_INJECT_HARD_DEADLINE_S"
HARD_DEADLINE_DEFAULT_S = 7.0
#: How long the watchdog lets an emission already in progress finish.
_EMIT_GRACE_S = 0.5
_EMIT_LOCK = threading.Lock()


def _emit(text: str) -> None:
    """Write one injection payload to stdout and flush it under the lock the
    hard-deadline watchdog takes: no payload starts after the deadline, and
    one already being written gets ``_EMIT_GRACE_S`` to finish. A write
    still blocked after that (a reader that stopped reading) is cut off."""
    with _EMIT_LOCK:
        print(text)
        try:
            sys.stdout.flush()
        except Exception:  # noqa: BLE001 — a closed stdout is the reader's end
            pass


def _hard_deadline_s() -> float:
    return env_float(HARD_DEADLINE_ENV, HARD_DEADLINE_DEFAULT_S, above=0)


def _arm_hard_deadline(anchor: float) -> threading.Thread:
    """Start the watchdog for a hook run anchored at ``anchor`` (monotonic)."""
    fire_at = anchor + _hard_deadline_s()

    def _watch() -> None:
        remaining = fire_at - time.monotonic()
        while remaining > 0:
            time.sleep(remaining)
            remaining = fire_at - time.monotonic()
        got = _EMIT_LOCK.acquire(timeout=_EMIT_GRACE_S)
        try:
            print("[hook_context_router] hard deadline reached; ending the run "
                  "without further injection", file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass
        # The lock is deliberately never released: no emission may start
        # after this point. ``got`` False = an emission is stuck writing (a
        # reader that stopped reading) — exit anyway.
        del got
        _flush_and_exit(0)

    t = threading.Thread(target=_watch, name="vco-router-hard-deadline", daemon=True)
    t.start()
    return t


def _main(argv: List[str]) -> int:
    surface = argv[0] if argv else ""
    if surface not in SURFACES:
        return 0
    intent_out = ""
    if "--intent-out" in argv:
        idx = argv.index("--intent-out")
        if idx + 1 < len(argv):
            intent_out = argv[idx + 1]

    # Kill switch first (beside the wrappers' own check): off → total silence.
    if (os.environ.get("VCO_INJECT_PROFILE") or "").strip().lower() == "off":
        return 0

    # v0.2.102 W6-F fix-round (review MEDIUM): per-surface kill switch for
    # the prompt surface — VCO_PROMPT_INJECT=off disables ONLY UserPromptSubmit
    # injection (the per-prompt python+weaviate-stack spawn is the one
    # surface whose latency sits on the critical path of EVERY prompt).
    # The wrappers check it too, before any spawn; THIS is the enforcement
    # home (one code path for every caller of the router).
    if surface == "prompt" and \
            (os.environ.get("VCO_PROMPT_INJECT") or "").strip().lower() == "off":
        return 0

    try:
        payload = json.loads(read_stdin_utf8() or "{}")
        if not isinstance(payload, dict):
            payload = {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        payload = {}

    project_root = _resolve_project_root(payload)
    # N2: a duplicate spawn of ONE multi-match Bash call stands down here,
    # before the legs, the RL retrieval events, the seen-store, the budget
    # and the intent file — silently (see claim_bash_call).
    if surface == "bash" and "--claim" in argv and not claim_bash_call(payload, project_root):
        return 0

    sid = sanitize_session_id(str(payload.get("session_id") or ""))
    # v0.2.102 W6-C1 (F1/F2/F3): subagent tool events carry agent_id while
    # session_id / prompt_id stay the PARENT'S (probe 2026-10-13), so every
    # per-session store keyed on sid alone was shared by the main chat and
    # all its subagents. state_sid is the PER-AGENT key (one home:
    # vco_lib.hook_agent_key + _lib/session-id.{sh,ps1}); it keys the
    # seen-store, the code-graph cap counter and the per-turn budget. The
    # RAW sid keeps keying what is genuinely session-scoped: the bash
    # claim (per tool_use_id anyway), the VCT_SESSION_ID telemetry export
    # and the pending-citation session match.
    agent_id = sanitize_agent_id(str(payload.get("agent_id") or ""))
    state_sid = agent_state_key(sid, agent_id)
    prompt_raw = str(payload.get("prompt_id") or "")
    prompt_id = prompt_raw if re.fullmatch(r"[A-Za-z0-9_-]+", prompt_raw) else ""
    transcript_path = str(payload.get("transcript_path") or "")
    cwd = str(payload.get("cwd") or "") or os.getcwd()

    # VCT_SESSION_ID export discipline (pre-edit-context-inject.sh:156-169):
    # the RL telemetry's 3-layer session chain reads it from the env; skip
    # the "default" sentinel — rather empty than a fake-key cohort.
    if sid and sid != "default":
        os.environ.setdefault("VCT_SESSION_ID", sid)
    # v0.2.102 W6-C2 (census F12): the KG leg stages its pending citation in
    # THIS process (and the L4 warmer inherits this env), and
    # citation_pending.stage_pending reads VCT_AGENT_ID to tag the file —
    # so the drain scores a subagent's retrieval against the SUBAGENT's
    # transcript (SubagentStop's agent_transcript_path), never the parent's.
    # Set from the payload on every run (popped for the main chat), never
    # inherited from an ambient env.
    if agent_id:
        os.environ["VCT_AGENT_ID"] = agent_id
    else:
        os.environ.pop("VCT_AGENT_ID", None)
    # v0.2.106 (owner ruling R7-3): the EXACT transcript of the chat making
    # this call — the main chat's own, or the subagent's own file beside the
    # parent's (a subagent's payload carries the PARENT's transcript_path) —
    # recorded by stage_pending in the pending file, so the drain scores the
    # citation against exactly that file wherever its transcripts folder is
    # (a worktree lane's included). Same per-run discipline as VCT_AGENT_ID:
    # set from this payload or popped, never inherited.
    _set_staging_transcript_env(transcript_path, agent_id)
    # W6-C2 fix round (review R4c-8): the `agent` surface retrieves for a
    # subagent that does not exist yet (PreToolUse:Agent), so its staged
    # citation carries the CALLER's tag. Mark it with the Agent call's
    # tool_use_id; PostToolUse:Agent (stop-drain-citations) re-tags it with
    # tool_response.agentId (citation_pending.adopt_brief_citations).
    brief_tuid = str(payload.get("tool_use_id") or "") if surface == "agent" else ""
    if brief_tuid:
        os.environ["VCT_BRIEF_TOOL_USE_ID"] = brief_tuid
    else:
        os.environ.pop("VCT_BRIEF_TOOL_USE_ID", None)

    plan = _PLAN_BUILDERS[surface](payload, cwd)
    # W6-C2 (census F9): the agent surface also carries keyword suggestions.
    suggest_text = _agent_suggestions(payload, project_root) if surface == "agent" else ""

    if surface in ("edit", "write"):
        _emit_prompt_nudge(payload, state_sid, project_root, prompt_id,
                           turn_budget_chars(bool(agent_id)))

    def _write_intent_out() -> None:
        """The Wave-2 wrapper's outcome-event seam (WP-D 2: intent +
        targets/symbols in the pre_bash payload). Written on EVERY exit path
        after the legs ran, so late facts (cg_capped) are included.
        Best-effort: an unwritable path never fails the run."""
        if intent_out and plan.intent_out:
            try:
                with open(intent_out, "w", encoding="utf-8") as fh:
                    json.dump(plan.intent_out, fh)
                    fh.write("\n")
            except OSError:
                pass

    if not plan.kg_profile and not plan.cg_profile:
        _write_intent_out()
        if suggest_text:
            return _emit_agent_suggestions_only(payload, suggest_text)
        return 0  # MECHANICAL / no recoverable query → no spawn, no event

    # The hourly GC runs before the early returns below, so a long outage
    # (every fire returning on the down marker) does not stop it.
    _budget_gc(project_root)

    # v0.2.107 (A-063): a fresh "endpoint down" verdict from any hook on this
    # machine ends the fire before any leg — no connect wait per tool call.
    from vco_lib.endpoint_down import endpoint_is_down  # noqa: PLC0415

    if endpoint_is_down():
        _write_intent_out()
        if suggest_text:
            return _emit_agent_suggestions_only(payload, suggest_text)
        return 0
    # v0.2.107 (A-008): an identical re-Read whose cached blocks are all
    # already shown has nothing new to emit — return before any leg.
    if surface == "read" and _read_replay_is_fully_seen(
            plan, state_sid, project_root, prompt_id):
        _write_intent_out()
        return 0

    # F2 (v0.2.102 W6-C1, owner decision 2026-10-07): the budget file and its
    # cap are PER AGENT — a subagent run is its own "turn" with a 20 000-char
    # bucket; the main chat keeps its unchanged 6 000 (one home for the pair:
    # vco_lib.inject_intent.turn_budget_chars). F10: the AGENT surface skips
    # the turn budget entirely — a brief's reader has seen nothing and its
    # own 1 500-char KgGate bound is the cap that matters.
    if surface == "agent":
        budget_path: Optional[str] = None
        turn_cap: Optional[int] = None
    else:
        budget_path = budget_state_path(state_sid, prompt_id, project_root)
        turn_cap = turn_budget_chars(bool(agent_id))
    used = _budget_used(budget_path)
    over_budget = bool(turn_cap) and used >= turn_cap

    # Inner bounds (env-tunable). OWNER RULING 2026-10-06: interactive
    # per-tool-call injection is the DELIBERATELY-BOUNDED, silence-safe
    # class (all its settings timeouts sit at 30 s since v0.2.113) — but the
    # ORDERING must hold with headroom: budget + startup +
    # emit must fit under the harness timeout on SLOW hardware too, or the
    # hook is killed mid-run and the injection is lost (the §9 always-killed
    # root cause). The plan-faithful 6/4 defaults leave ~4 s for interpreter
    # startup + producer imports + emit under the then 10 s registrations (an
    # earlier 8/6 pairing left only ~2 s — measured cold producer imports of
    # 4.7-11.6 s on THIS high-end machine say 2 s is not enough headroom for
    # third-party hardware). A cold run that still exceeds the harness
    # timeout fails OPEN to silence — accepted for this bounded class, and
    # never a licence to tighten the LONG-operation timeouts elsewhere
    # (kg-sync / code-graph analysis / install / seed stay generous).
    deadline = _run_deadline_anchor() + env_float("VCO_INJECT_BUDGET_S", 6.0, above=0)
    # W3R-10: the citation pending files the legs stage during THIS run are
    # amended after the suppression decisions below — the pre-legs snapshot
    # bounds which files this run owns (new or re-staged since).
    # W3R-10 (batch-8): main() set this run's id and installed the
    # staged-ctx wrapper, so every citation ctx THIS run stages carries it
    # and the post-decision amendment below owns ONLY its own files — a
    # session + mtime window could not tell a sibling concurrent router's
    # freshly staged ctx in the same session from this run's own. A DIRECT
    # _main() call (no main()) has no run id → no stamp → no amendment
    # (safe no-op; the production path is main()).
    router_run_id = _CURRENT_RUN_ID
    kg_text, cg_text = _run_legs(plan, state_sid, prompt_id, project_root,
                                 transcript_path, deadline)
    _write_intent_out()

    # Revision gate (wave-4 caveat (a)): a pinned `git show <rev>` read gets
    # CG context ONLY when the graph's stamp matches the resolved rev. An
    # unresolvable rev or an unknown/absent stamp → SILENT (never inject
    # HEAD-derived callers into a pinned-commit review).
    if plan.rev_gate and cg_text:
        stamp = _cg_revision_stamp(cg_text)
        confirmed = bool(plan.rev_pin) and bool(stamp) and stamp != "unknown" and (
            plan.rev_pin.startswith(stamp) or stamp.startswith(plan.rev_pin)
        )
        if not confirmed:
            cg_text = ""
    if cg_text:
        cg_text = _strip_stamp_lines(cg_text)

    combined = kg_text + ("\n" if kg_text and cg_text else "") + cg_text
    suppressed: List[str] = []
    if not combined.strip():
        _amend_pending_citations(project_root, sid, suppressed,
                                 router_run_id, shown_titles=[])
        if suggest_text:
            return _emit_agent_suggestions_only(payload, suggest_text)
        return 0

    # F1: the seen-store files are keyed by the PER-AGENT state key. F10
    # (v0.2.102 W6-C1): the AGENT surface (a brief rewritten via
    # updatedInput) SKIPS the seen-store filter/record entirely — the
    # brief's reader (the subagent being launched) has seen nothing, so the
    # parent's dedupe would strip exactly the most relevant blocks and then
    # wrongly record them as seen for the parent. It keeps its own
    # 1 500-char KgGate bound.
    if surface == "agent":
        inject_file = ""
        reads_file = ""
        filtered = combined
    else:
        inject_file = seen_store_path("inject", state_sid, project_root)
        reads_file = seen_store_path("reads", state_sid, project_root)
        filtered = filter_seen_blocks(combined, inject_file, reads_file,
                                      project_root, suppressed_out=suppressed)
        if not filtered.strip():
            # `suppressed` non-empty = every block was already seen/Read (all
            # dropped by decision). Lock contention ALSO returns "" but
            # leaves `suppressed` empty — nothing was decided, so nothing is
            # amended.
            _amend_pending_citations(project_root, sid, suppressed,
                                     router_run_id, shown_titles=[])
            return 0

    # Per-injection soft cap + per-turn budget (degrade, never drop: past
    # budget the blocks become titles one-liners, §2.1). turn_cap None
    # (F10, the agent surface) means NO turn budget — only the per-block
    # soft cap applies.
    blocks = [b for b in re.split(r"\n(?=(?:KG|CODE): )", filtered) if b.strip()]
    out_blocks: List[str] = []
    emitted = 0
    for block in blocks:
        text = cap_block(block.rstrip("\n"))
        if turn_cap is not None and (
                over_budget or used + emitted + len(text) > turn_cap):
            text = titles_one_liner(text) or text
            if not text:
                continue
        out_blocks.append(text)
        emitted += len(text) + 1

    final = "\n".join(out_blocks)
    if not final.strip():
        # Everything degraded away past the budget — no node title reached
        # the transcript (the budget loop keeps headers, so this is rare,
        # but the staged ctx must not outlive the truth).
        _amend_pending_citations(project_root, sid,
                                 _block_titles(combined), router_run_id)
        if suggest_text:
            return _emit_agent_suggestions_only(payload, suggest_text)
        return 0

    if cg_text and any(b.startswith("CODE:") for b in out_blocks):
        _cg_record(_cg_count_path(state_sid, project_root))
    _budget_charge(budget_path, emitted)

    if surface == "agent":
        tool_input = payload.get("tool_input") or {}
        # GLM review nit-3: `description` is a QUERY-BUILDING fallback only
        # (§C4) — an envelope is emitted ONLY when there is a real `prompt`
        # field to append to; the router never synthesizes a field that did
        # not exist in the tool input.
        if "prompt" not in tool_input:
            # No envelope is emitted — NOTHING reached the transcript.
            _amend_pending_citations(project_root, sid,
                                     _block_titles(combined), router_run_id)
            return 0
        prompt = str(tool_input.get("prompt") or "")
        # The agent brief's own bound (≤1 500 chars) was applied inside the
        # producer (KgGate.max_chars); the budget degradation happened in the
        # per-block loop above.
        _emit(_emit_agent(tool_input, prompt, final, suggest_text))
        return 0

    # W3R-10 normal path: the filter's suppressed titles never reached the
    # transcript (budget degradation keeps every block's header, so the
    # remaining blocks' titles WERE shown).
    _amend_pending_citations(project_root, sid, suppressed, router_run_id,
                             shown_titles=_block_titles(final))
    _emit(final)
    return 0


if __name__ == "__main__":
    _DEADLINE_ANCHOR = _PROCESS_T0
    if sys.argv[1:2] != ["--warm-legs"]:
        _arm_hard_deadline(_run_deadline_anchor())
    _rc = main()
    _hard_exit_if_legs_abandoned(_rc)
    raise SystemExit(_rc)
