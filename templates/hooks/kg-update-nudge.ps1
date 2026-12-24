# Parity: kept in step with kg-update-nudge.sh (key incident-fix logic on
# both sides is pinned by tests/test_hook_ps1_body_parity.py; every
# behaviour must match the kg-update-nudge.sh sibling).
# parity-confirmation 2026-05-16 (PR-32, Group K Phase B): full v10.1 body parity
# audit confirmed — every .sh-side incident fix is present in this .ps1 sibling:
#   - stdout-vs-stderr fix (commit f4ebe3e2): nudge text is printed via `print()`
#     in the embedded Python (line ~254), which surfaces as STDOUT — Claude Code
#     renders UserPromptSubmit stdout as a system-reminder.
#   - silent-failure-v3 (commit 5d9606b5): transcript-parse errors are wrapped
#     in `try/except (json.JSONDecodeError, TypeError): sys.exit(0)` (line ~96).
#   - search-first workflow (commit 95d09a52): transcript scan via
#     `TranscriptScanner().scan(transcript_path, on_assistant_message=_on_msg)`
#     runs BEFORE the threshold check + nudge emit (lines ~155-164).
#   - 25k-interval baseline reset (commit 95d09a52): KG-write detection
#     branch resets `current["baseline"]` + `current["fired_once"] = False`
#     (lines ~208-212). Threshold defaults match .sh (175k first, 50k interval).
#   - transcript-based escape hatch (commit f1ac0e3f): NO_KG_UPDATE_MARKER_RE
#     regex (line ~134) + escape_hatch_active branch (lines ~198-201, ~213-216).
# parity-confirmation 2026-05-10: .sh sibling now uses _lib/find-python.sh;
# this .ps1 already used _lib/find-python.ps1 — true parity, no asymmetric fix.
# Parity-touch 2026-05-08: bash shebang of sibling .sh switched from #!/bin/bash
# to #!/usr/bin/env bash for macOS portability. PS1 has no shebang to change;
# this comment is the parity-required modification.
# Parity-touch 2026-12-23: the .sh hands the metrics file to its Python in the
# environment (a Windows path inside the program text lost its backslashes).
#!/usr/bin/env pwsh
# KG-update nudge — PowerShell sibling of kg-update-nudge.sh
# Same v10.1 logic; cross-OS sibling for Windows. Both shells delegate to
# the same Python heredoc that uses claude_token_counter.py.

# Scrub sensitive env vars before any subprocess spawning.
. "$PSScriptRoot/_lib/hook-stdin.ps1"  # UTF-8 payload read + UTF-8 output (before stderr-cap)
. "$PSScriptRoot/_lib/stderr-cap.ps1"

# Canonical list: _lib/scrub-env.ps1; the inline list is the fallback for a missing lib.
if ([System.IO.File]::Exists("$PSScriptRoot/_lib/scrub-env.ps1")) { . "$PSScriptRoot/_lib/scrub-env.ps1"; Invoke-VctScrubSecretEnv } else {
$secretEnvNames = @(
    "SUPABASE_KEY", "SUPABASE_URL", "GITHUB_TOKEN", "GH_TOKEN",
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY",
    "AWS_ACCESS_KEY_ID", "TELEGRAM_BOT_TOKEN", "POSTGRES_PASSWORD",
    "VERCEL_TOKEN", "CLAUDE_API_KEY"
)
foreach ($name in $secretEnvNames) {
    if (Test-Path "Env:$name") { Remove-Item "Env:$name" -ErrorAction SilentlyContinue }
}
}

# VCT_DISABLE_HOOKS escape hatch.
if ($env:VCT_DISABLE_HOOKS) { exit 0 }
# v0.2.110: name this hook in <metrics dir>/hook_timing.jsonl when it runs
# slow or the harness kills it (_lib/hook-timing.ps1; 10 = this hook's
# registered timeout in seconds -- MUST MATCH both settings templates). The
# whole hook runs inside try/finally so every exit path ends the timing.
if ([System.IO.File]::Exists("$PSScriptRoot/_lib/hook-timing.ps1")) {
    try { . "$PSScriptRoot/_lib/hook-timing.ps1"; Start-VcoHookTiming -Hook 'kg-update-nudge' -BudgetS 10 } catch { }
}
try {
# Per-hook bypass.
if ($env:KG_NUDGE_OFF -eq "1") { exit 0 }

# VCO-CENTRALIZED-KG: counter-only hook (PR #171 / 0.1.7).
#   Does NOT query Weaviate KG or codegraph collections. Reads the
#   transcript JSONL via claude_token_counter.py (work_units_total) and
#   detects KG-write events by tool_name ('mcp__weaviate-kg__store_knowledge_node',
#   'Write', 'Edit') + file_path matching knowledge/**/*.md. The access
#   matrix (VCT_KG_ACCESS_LIST / VCT_CODE_GRAPH_ACCESS_LIST) is N/A here —
#   no collections are touched. No centralization possible or needed.

# Read stdin JSON payload.
$input_json = Read-VcoHookStdin
if (-not $input_json) { exit 0 }

# v0.2.102 W6-C1 (F4): on the PostToolUse path, exit IMMEDIATELY when the
# payload carries a non-empty agent_id -- this is a SUBAGENT'S tool call.
# The probe (2026-10-13) showed Pre/PostToolUse fire inside subagents with
# agent_id set while session_id/transcript stay the PARENT'S, so before
# this guard: (a) a lane writing a KG node reset the MAIN chat's nudge
# baseline, and (b) every subagent tool call paid one Python start plus a
# contended lock on the machine-wide kg_update_tokens.jsonl for a row only
# the parent should own. The UserPromptSubmit counting path NEVER carries
# agent_id and is unchanged; the pattern probe below needs no JSON parser.
# MUST MATCH kg-update-nudge.sh.
if ($input_json -match '"tool_name"\s*:\s*"[^"]+"' -and $input_json -match '"agent_id"\s*:\s*"[^"]+"') {
    exit 0
}

# Defaults — match the .sh sibling exactly.
$FIRST_THRESHOLD = if ($env:KG_NUDGE_FIRST) { $env:KG_NUDGE_FIRST } else { "175000" }
$INTERVAL        = if ($env:KG_NUDGE_INTERVAL) { $env:KG_NUDGE_INTERVAL } else { "50000" }
$METRIC_VERSION  = "v10"

# Resolve the metrics dir. v0.2.92 W7: ONE PowerShell-side resolver
# (`_lib/metrics-dir.ps1`, lockstep sibling of `_lib/metrics-dir.sh`) — the
# home moved out of ~/.claude, and this hook used a THIRD home-directory
# convention ($HOME) from its two siblings before the helper existed.
# Missing helper => silent no-op, same discipline as the missing-Python case.
$MetricsLib = Join-Path $PSScriptRoot "_lib/metrics-dir.ps1"
if (-not (Test-Path -LiteralPath $MetricsLib -PathType Leaf)) { exit 0 }
. $MetricsLib
$metricsDir = Get-VcoMetricsDir
if (-not $metricsDir) { exit 0 }
$metricsFile = Join-Path $metricsDir "kg_update_tokens.jsonl"

# Counter continuity across the W7 move: when the new file does not exist yet
# but the frozen archive holds one, seed FROM the archive (a plain read + copy;
# the archive is never written to and never deleted). Without this a machine
# that updates mid-session restarts its work-unit baseline at zero and the
# nudge fires late. Mirrors the .sh sibling.
if (-not (Test-Path -LiteralPath $metricsFile -PathType Leaf)) {
    $legacyCounter = Get-VcoMetricsReadFile -Name "kg_update_tokens.jsonl"
    if ($legacyCounter -and $legacyCounter -ne $metricsFile) {
        try { Copy-Item -LiteralPath $legacyCounter -Destination $metricsFile -ErrorAction Stop } catch { }
    }
}

# Find a Python launcher via the shared `_lib/find-python.ps1`.
# (Pre-0.2.11 this hook tried to read a venv path from BASH_ENV set by
# the legacy lean-ctx shim — that shim was removed in v0.2.11.)
#
# v0.2.92 W7 (R23, pre-existing defect fixed in place): the header comment at
# the top of this file has claimed since 2026-05-10 that this hook "already
# used _lib/find-python.ps1 — true parity". It did not. It probed
# `py` / `python3` / `python` inline — a FOURTH copy of the resolution, in the
# wrong order: `_lib/find-python.ps1` deliberately tries `python` FIRST because
# default Windows installs register `python.exe` and the `py` launcher but not
# `python3` (portability audit 2026-04-30, finding F6). So on a stock Windows
# box this hook could pick a different interpreter from every other hook. The
# comment is now true because the code moved, not because the comment was
# softened.
$FindPy = Join-Path $PSScriptRoot "_lib/find-python.ps1"
if (Test-Path -LiteralPath $FindPy -PathType Leaf) { . $FindPy }
if (-not $PY) {
    # No Python available — fail silently (hook must not block the prompt).
    exit 0
}
$pythonCmd = $PY

# Hand the payload to Python via a temp file whose PATH rides an env var;
# thresholds + paths stay direct env vars (they are ours, and small).
# v0.2.101 E2BIG-parity fix: the payload used to BE the env var value. A
# Windows env var caps at 32,767 chars (and POSIX at MAX_ARG_STRLEN, 128 KB
# - the .sh sibling's "Argument list too long" transcript-bloat class), so a
# fat PostToolUse payload could not reach the interpreter. The temp file
# keeps the 2026-05-07 property (Python reads the payload as DATA, never as
# interpolated source) without the size ceiling. Mirrors kg-update-nudge.sh.
$nudgeInputFile = [System.IO.Path]::GetTempFileName()
try {
    [System.IO.File]::WriteAllText($nudgeInputFile, $input_json)
} catch {
    try { Remove-Item -LiteralPath $nudgeInputFile -Force -ErrorAction SilentlyContinue } catch { }
    exit 0
}
$env:_KG_NUDGE_INPUT_FILE  = $nudgeInputFile
$env:_KG_NUDGE_FIRST       = $FIRST_THRESHOLD
$env:_KG_NUDGE_INTERVAL    = $INTERVAL
$env:_KG_NUDGE_METRICS     = $metricsFile
$env:_KG_NUDGE_VERSION     = $METRIC_VERSION
# v0.2.102 W6-F: the counter module resolves from this hook's own bundle
# (../scripts) first - never from the caller's cwd.
$env:_KG_NUDGE_HOOK_DIR    = $PSScriptRoot

$pythonScript = @'
"""KG-update nudge body — shared by .sh and .ps1 hook shims."""
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

# Read inputs from environment (set by the calling shell shim).
# v0.2.101 E2BIG-parity fix: the payload rides a temp FILE (path via env),
# not the env var itself — a Windows env var caps at 32,767 chars (POSIX:
# MAX_ARG_STRLEN, 128 KB). Mirrors the .sh sibling's KG_NUDGE_INPUT_FILE.
INPUT = ""
_input_file = os.environ.get("_KG_NUDGE_INPUT_FILE", "")
if _input_file:
    try:
        with open(_input_file, "r", encoding="utf-8", errors="replace") as _f:
            INPUT = _f.read()
    except OSError:
        INPUT = ""
FIRST_THRESHOLD = int(os.environ.get("_KG_NUDGE_FIRST", "175000"))
INTERVAL = int(os.environ.get("_KG_NUDGE_INTERVAL", "50000"))
METRICS_FILE = os.environ.get("_KG_NUDGE_METRICS", "")
METRIC_VERSION = os.environ.get("_KG_NUDGE_VERSION", "v10")
# HK-4 / D-7 (v0.2.73): stable-sidecar lockfile guards the read-modify-write
# of the shared JSONL (no-op fcntl-on-mkstemp bug fixed on the .sh side; the
# .ps1 body uses a portable O_CREAT|O_EXCL spin-lock since fcntl is absent on
# Windows). Stale-session GC drops rows older than KG_NUDGE_GC_DAYS.
LOCKFILE = (METRICS_FILE + ".lock") if METRICS_FILE else ""
GC_MAX_AGE_DAYS = int(os.environ.get("KG_NUDGE_GC_DAYS", "14"))

if not INPUT or not METRICS_FILE:
    sys.exit(0)

import time as _time
def _acquire_lock(path, attempts=50, delay=0.02):
    """Portable exclusive lock via O_CREAT|O_EXCL; returns fd or None."""
    if not path:
        return None
    for _ in range(attempts):
        try:
            return os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError:
            _time.sleep(delay)
        except OSError:
            return None
    return None  # gave up — proceed unlocked best-effort

def _release_lock(fd, path):
    if fd is None:
        return
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        os.unlink(path)
    except OSError:
        pass

try:
    payload = json.loads(INPUT)
except (json.JSONDecodeError, TypeError):
    sys.exit(0)

session_id = payload.get("session_id") or "unknown"
tool_name = payload.get("tool_name") or ""
tool_input = payload.get("tool_input") or {}
transcript_path = payload.get("transcript_path") or ""

is_post_tool = bool(tool_name)
is_user_prompt = (not tool_name) and ("prompt" in payload)
is_session_compact = (
    payload.get("hook_event_name") == "SessionStart"
    and payload.get("source") == "compact"
)

# --- Detect KG-write (counter reset) ---
def is_knowledge_path(path: str) -> bool:
    if not path:
        return False
    p = path.replace("\\", "/")
    return "/knowledge/" in p and p.endswith(".md")

is_knowledge_update = False
if is_post_tool:
    if tool_name == "mcp__weaviate-kg__store_knowledge_node":
        is_knowledge_update = True
    elif tool_name in ("Write", "Edit"):
        for k in ("file_path", "path", "filePath"):
            v = tool_input.get(k) or ""
            if is_knowledge_path(v):
                is_knowledge_update = True
                break

# --- Scan transcript for work_units_total + escape markers ---
session_total = 0
escape_marker_token_total = 0
_new_scan_offset = None  # W6-F: resume point to persist (None = no scan ran; 0 IS a valid offset -- a scan that consumed nothing, e.g. a transcript rotated to empty, must persist 0 so the next run does not skip regrown content)

import re
NO_KG_UPDATE_MARKER_RE = re.compile(r"\[No KG update needed:\s*\S[^\]]*\]")

# v9: delegate to shared module. v0.2.102 W6-F: the counter resolves from
# the HOOK'S OWN bundle (../scripts next to this hook) or
# $env:CLAUDE_PROJECT_DIR/.claude/scripts - NEVER from os.getcwd() (the
# pre-W6-F resolution): hooks fire with the caller's cwd, and a session
# working in another checkout imported nothing and silently counted 0. A
# transcript to count with no importable counter is a broken install: loud
# stderr + exit 1 (the shim propagates it; non-blocking for
# UserPromptSubmit), never a silent zero.
_have_scanner = False
_counter_candidates = []
_hook_dir = os.environ.get("_KG_NUDGE_HOOK_DIR", "")
if _hook_dir:
    _counter_candidates.append(
        os.path.normpath(os.path.join(_hook_dir, os.pardir, "scripts")))
_project_dir = os.environ.get("CLAUDE_PROJECT_DIR", "")
if _project_dir:
    _counter_candidates.append(
        os.path.join(_project_dir, ".claude", "scripts"))
for _d in _counter_candidates:
    _f = os.path.join(_d, "claude_token_counter.py")
    if os.path.isfile(_f):
        sys.path.insert(0, _d)
        try:
            from claude_token_counter import (
                TranscriptScanner,
                iter_assistant_text_for_marker_scan,
            )
            _have_scanner = True
        except ImportError:
            try:
                from claude_token_counter import TranscriptScanner, iter_assistant_text
                iter_assistant_text_for_marker_scan = iter_assistant_text
                _have_scanner = True
            except ImportError:
                pass
        break

_want_scan = bool(transcript_path) and os.path.exists(transcript_path)
if not _have_scanner and _want_scan:
    print(
        "[kg-update-nudge] BROKEN INSTALL: .claude/scripts/"
        "claude_token_counter.py is missing or unimportable (looked next to "
        "the hook and under $CLAUDE_PROJECT_DIR); the work-unit counter "
        "cannot run and the KG-update nudge would silently never fire. "
        "Re-run the VCO bundle update to restore it.",
        file=sys.stderr,
    )
    sys.exit(1)

# W6-F incremental scanning: recover this session's resume point BEFORE the
# scan (best-effort, unlocked read - the authoritative read-modify-write is
# the locked one below). Rows written before W6-F carry no scan_offset and
# simply get one last full (or bounded-tail) scan.
_prev_scan_offset = 0
_prev_cumulative = 0
if _want_scan and os.path.exists(METRICS_FILE):
    try:
        with open(METRICS_FILE, "r", encoding="utf-8") as _pf:
            for _pl in _pf:
                _pl = _pl.strip()
                if not _pl:
                    continue
                try:
                    _pe = json.loads(_pl)
                except json.JSONDecodeError:
                    continue
                if _pe.get("session_id") == session_id:
                    if _pe.get("metric_version") == METRIC_VERSION:
                        _prev_scan_offset = int(_pe.get("scan_offset") or 0)
                        _prev_cumulative = int(_pe.get("cumulative_total") or 0)
                    break
    except (OSError, ValueError):
        pass

if _have_scanner and _want_scan:
    _escape_holder = [0]
    def _on_msg(entry, msg, running_units):
        # With incremental scanning the callback only sees NEWLY consumed
        # bytes - a marker in already-consumed bytes was acted on by the
        # scan that consumed them.
        for t in iter_assistant_text_for_marker_scan(msg):
            if NO_KG_UPDATE_MARKER_RE.search(t):
                _escape_holder[0] = running_units
                break
    scan_result = TranscriptScanner().scan(
        transcript_path, on_assistant_message=_on_msg,
        start_offset=_prev_scan_offset)
    # W6-F: the scan's totals are the DELTA over the byte range it scanned;
    # accumulate them onto the persisted cumulative. A scan that did NOT
    # start at the persisted offset (rotated transcript restart, or the
    # bounded tail window of a first scan over an oversized transcript) is
    # a FRESH BASIS - its total replaces the cumulative, it cannot add to
    # it.
    _scan_base = (
        _prev_cumulative
        if scan_result.start_offset_used == _prev_scan_offset
        else 0
    )
    session_total = _scan_base + scan_result.work_units_total
    escape_marker_token_total = (
        _scan_base + _escape_holder[0] if _escape_holder[0] else 0
    )
    _new_scan_offset = scan_result.end_offset

# HK-4 / D-7: acquire the stable lock for the whole read-modify-write.
_lock_fd = _acquire_lock(LOCKFILE)

# --- Read existing state (inside the lock) ---
state = {}
if os.path.exists(METRICS_FILE):
    try:
        with open(METRICS_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    sid = entry.get("session_id")
                    if sid:
                        state[sid] = entry
                except json.JSONDecodeError:
                    continue
    except OSError:
        pass

existing = state.get(session_id)
if existing and existing.get("metric_version") != METRIC_VERSION:
    existing = None
current = existing if existing else {
    "session_id": session_id,
    "baseline": 0,
    "last_nudge_at": 0,
    "last_seen_total": 0,
    "fired_once": False,
    "metric_version": METRIC_VERSION,
}

# --- Escape-hatch: marker in latest assistant turn ---
escape_hatch_active = (
    escape_marker_token_total > 0
    and escape_marker_token_total > int(current.get("baseline", 0))
)

# --- Branch logic ---
if is_session_compact:
    current["baseline"] = session_total
    current["last_nudge_at"] = 0
    current["fired_once"] = False
elif is_post_tool and is_knowledge_update:
    base = session_total if session_total else int(current.get("last_seen_total", 0))
    current["baseline"] = base
    current["last_nudge_at"] = 0
    current["fired_once"] = False
elif escape_hatch_active:
    current["baseline"] = escape_marker_token_total
    current["last_nudge_at"] = 0
    current["fired_once"] = False
elif is_user_prompt:
    delta = session_total - int(current.get("baseline", 0))
    fired_once = bool(current.get("fired_once", False))
    last_nudge_at = int(current.get("last_nudge_at", 0))

    should_fire = False
    if not fired_once and delta >= FIRST_THRESHOLD:
        should_fire = True
    elif fired_once and (session_total - last_nudge_at) >= INTERVAL:
        should_fire = True

    if should_fire:
        kilo = round(delta / 1000)
        if not fired_once:
            preamble = (
                f"📚 KG-update nudge: ~{kilo}k work units accumulated since the last "
                f"knowledge-graph update (cumulative session work, not live context size — "
                f"work units = output tokens + intake from Read/Web/Agent/Bash + file edits authored)."
            )
        else:
            since_last = round((session_total - last_nudge_at) / 1000)
            preamble = (
                f"📚 KG-update nudge ({kilo}k work units since last KG-write, "
                f"{since_last}k since last nudge — escalating because no KG node was written between nudges)."
            )
        msg = preamble + """ Counter resets on Write or Edit to knowledge/**/*.md OR store_knowledge_node calls.

DEFAULT IS TO RUN THE SEARCH. Most sessions of this size produce at least one durable lesson — non-obvious gotcha, post-incident finding, design decision rationale, or discovery that rewrites an old assumption. Treat "nothing to record" as the surprising case, not the default.

Workflow (do these in order — don't skip):
  1. SEARCH: list 2-5 candidate lessons from this session (forensic findings, design decisions, gotchas, anything that future-you would thank you for). For each, run hybrid_search('<topic phrase>') against the KG to find nodes that should ABSORB the new info. If your initial list is empty, look harder — what failed and got fixed? What surprised you?
  2. UPDATE: for each match, Edit the existing node — extend content, set 'valid_until' if old content was superseded. Re-grouping into existing nodes prevents duplicate-KG drift.
  3. CREATE only if no existing node fits. Two near-duplicate nodes hurt future-grep more than the missing node would.

ONE TOPIC PER NODE — a pattern, mechanism, decision, or gotcha; never release/cycle chronicle nodes (those belong in memory/handoffs/CHANGELOG). Over-general "what happened in vX.Y.Z" nodes match everything and focus nothing — capture the specific lesson, not the event.

If — after running step 1's hybrid_search calls — you've genuinely learned nothing worth recording, write [No KG update needed: <one-line reason naming what you searched for>] in your reply (top-level text, not in a tool call). The reason must name the topic(s) you searched and why it didn't yield candidates — bare reasons like "nothing new" or "orthogonal work" are insufficient signal that the search was actually done. Example of acceptable: [No KG update needed: searched 'PR merge order' and 'CI re-trigger flow' — both already covered in workflow-discipline.md].

The escape hatch is for the truly orthogonal turn (deploys, status reports, scrub-only). Default is to write the node."""
        print(msg)
        current["last_nudge_at"] = session_total
        current["fired_once"] = True

# Bookkeeping
if session_total:
    current["last_seen_total"] = session_total
# W6-F: persist the incremental-scan resume point + cumulative basis (only
# when a scan actually ran - a run without a transcript must not wipe the
# resume state).
if _new_scan_offset is not None:
    current["scan_offset"] = _new_scan_offset
    current["cumulative_total"] = session_total
current["updated_at"] = datetime.now(timezone.utc).isoformat()
current["metric_version"] = METRIC_VERSION
state[session_id] = current

# --- HK-4 / D-7: stale-session GC (mirror of the .sh body) ---
if GC_MAX_AGE_DAYS > 0:
    from datetime import timedelta
    _cutoff = datetime.now(timezone.utc) - timedelta(days=GC_MAX_AGE_DAYS)
    _kept = {}
    for sid, entry in state.items():
        if sid == session_id:
            _kept[sid] = entry
            continue
        _ua = entry.get("updated_at")
        try:
            _dt = datetime.fromisoformat(str(_ua))
            if _dt.tzinfo is None:
                _dt = _dt.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            _kept[sid] = entry
            continue
        if _dt >= _cutoff:
            _kept[sid] = entry
    state = _kept

# --- Atomic write (cross-OS via os.replace + temp file in same dir) ---
try:
    dir_ = os.path.dirname(METRICS_FILE)
    fd, tmppath = tempfile.mkstemp(prefix=".kg_update_tokens.", dir=dir_)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for entry in state.values():
                f.write(json.dumps(entry) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmppath, METRICS_FILE)
    except OSError:
        try:
            os.unlink(tmppath)
        except OSError:
            pass
except (OSError, ValueError):
    pass
finally:
    _release_lock(_lock_fd, LOCKFILE)

sys.exit(0)
'@

# Run the Python script. Output (the nudge message) goes to stdout, which
# Claude Code surfaces as a system-reminder for UserPromptSubmit hooks.
# v0.2.102 W6-F: a non-zero exit is the BROKEN-INSTALL loud-fail (the counter
# module missing while a transcript asked to be counted) - propagate it;
# UserPromptSubmit treats exit 1 as non-blocking (only 2 blocks the prompt).
# v0.2.106: the body runs as a temp FILE through _lib/run-python-program.ps1
# - `& $py -c $body` loses every embedded double quote under Windows
# PowerShell 5.1 (SyntaxError on every tool call; the nudge never fired).
. (Join-Path $PSScriptRoot "_lib/run-python-program.ps1")
Invoke-VcoPythonProgram -Python $pythonCmd -Body $pythonScript
$pyRc = $LASTEXITCODE

# Cleanup the temp payload file + the env vars we set (per-process, harmless
# but tidy).
Remove-Item -LiteralPath $nudgeInputFile -Force -ErrorAction SilentlyContinue
Remove-Item Env:_KG_NUDGE_INPUT_FILE, Env:_KG_NUDGE_FIRST, Env:_KG_NUDGE_INTERVAL, Env:_KG_NUDGE_METRICS, Env:_KG_NUDGE_VERSION, Env:_KG_NUDGE_HOOK_DIR -ErrorAction SilentlyContinue

if ($pyRc -ne 0) { exit 1 }
exit 0
} finally {
    if (Get-Command Complete-VcoHookTiming -ErrorAction SilentlyContinue) { Complete-VcoHookTiming }
}
