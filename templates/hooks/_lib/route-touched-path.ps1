# _lib/route-touched-path.ps1
# THE home for "a file was touched: where does it need to go?" -- the
# PowerShell sibling of _lib/route-touched-path.sh (v0.2.95, lane F10).
#
# WHY THIS EXISTS
# ---------------
# Until v0.2.95 every line of this routing lived inside post-file-edit.ps1,
# which is registered on PostToolUse matcher `Edit|Write` ONLY. A file
# written from the CLI -- `cat > knowledge/foo.md <<EOF`, `sed -i` on a
# docs page, `cp` into a source tree -- therefore reached Weaviate NEVER.
# Closing that gap needs a second hook (post-bash-file-sync.ps1) that does
# the SAME routing, and the project's A>B>C rule forbids a second copy.
#
# MUST MATCH: templates/hooks/_lib/route-touched-path.sh -- same routing
# table, same gate semantics, same debounce channels.
#
# CONTRACT FOR CALLERS
#   . $PSScriptRoot/_lib/route-touched-path.ps1
#   Initialize-VcoRoute -HooksDir <dir> -ProjectRoot <dir>
#   Invoke-VcoRouteTouchedPath -Path <abs> -SessionId <id> [-AgentId <id>]
#   # then: emit $script:VcoRouteNudge through Emit-AdditionalContext.
#
# Dot-sourced, never executed. Library, not a hook.

# --- Idempotent double-source guard ---------------------------------------
if ($script:VcoRouteTouchedPathSourced) { return }
$script:VcoRouteTouchedPathSourced = $true
. (Join-Path $PSScriptRoot "utf8-nobom.ps1")  # BOM-free writes (review R5-8)
# The detached dup-scan child dot-sources the same helper by absolute path.
$script:VcoUtf8NoBomLib = Join-Path $PSScriptRoot "utf8-nobom.ps1"
# v0.2.104 E-1: path containment (Test-VcoPathUnderRoot) for the reminder gate.
$script:VcoRouteProjectRootLib = Join-Path $PSScriptRoot "project-root.ps1"
if (Test-Path -LiteralPath $script:VcoRouteProjectRootLib) { . $script:VcoRouteProjectRootLib }

# Accumulates LLM-visible text the caller should emit (currently only the
# pending duplicate-scan report).
$script:VcoRouteNudge = ""

function Add-VcoRouteNudge([string]$msg) {
    if ($script:VcoRouteNudge) {
        $script:VcoRouteNudge = "$script:VcoRouteNudge`n`n$msg"
    } else {
        $script:VcoRouteNudge = $msg
    }
}

# --- Sibling helpers ------------------------------------------------------
# Dot-sourced at TOP LEVEL, never from inside a function: a `.` source
# executed inside a function puts the definitions in that function's LOCAL
# scope, which evaporates when it returns -- the functions would then be
# missing at the moment the routing needs them.
#
# v0.2.54 Track G (G-6): child spawns used a hardcoded `pwsh`, which does
# not exist on PowerShell 5.1-only machines. $PsExe resolves the fallback
# and Start-VcoDetachedPwsh is the ONE guarded spawn home.
$_VcoRouteLibDir = $PSScriptRoot
foreach ($_vcoLib in @("resolve-powershell.ps1", "resolve-vco-venv.ps1", "code-extensions.ps1", "tool-bash.ps1")) {
    $_vcoLibPath = Join-Path $_VcoRouteLibDir $_vcoLib
    if (Test-Path $_vcoLibPath) { . $_vcoLibPath }
}

# The bash for a project that has only the .sh wrappers, quoted for a
# single-quoted literal; "" when there is none. Never WSL's (tool-bash.ps1).
function Get-VcoRouteBash {
    if (-not (Get-Command Get-VcoToolBash -ErrorAction SilentlyContinue)) { return "" }
    return ((Get-VcoToolBash) -replace "'", "''")
}
$script:VcoRoutePsExe = if ($script:PsExe) { $script:PsExe } else { "pwsh" }

    # Debounce helper (2026-06-18, write-amplification fix). Coalesces rapid
    # re-edits of the SAME file into one Weaviate write per quiet-window
    # (VCO_KG_SYNC_DEBOUNCE_SECONDS, default 5; 0 disables). Correctness
    # argument (final state always syncs) + crash-safety reasoning live in
    # the helper header. Identical semantics to _lib/kg-sync-debounce.sh.
    #
    # Conditional source: a partial/old bundle install may lack the lib. If
    # absent we define a passthrough Invoke-KgDebounceSchedule that runs the
    # sync immediately in a detached process (pre-2026-06-18 behaviour), so a
    # missing helper degrades to "no debounce" rather than breaking the hook.
    $DebounceLib = Join-Path $PSScriptRoot "_lib/kg-sync-debounce.ps1"
    if (Test-Path $DebounceLib) {
        . $DebounceLib
    } else {
        function Invoke-KgDebounceSchedule {
            param([string]$ProjectRoot, [string]$FilePath, [string]$WorkingDir,
                  [string]$Command, [string]$Channel = "kg")
            $psExe = if ($script:VcoRoutePsExe) { $script:VcoRoutePsExe } else { "pwsh" }
            $wdEsc = ($WorkingDir -replace "'", "''")
            $child = "if ('$wdEsc') { Set-Location -LiteralPath '$wdEsc' -ErrorAction SilentlyContinue }; try { $Command } catch { }"
            # Through the ONE guarded spawn home (_lib/resolve-powershell.ps1,
            # dot-sourced above): an unguarded `-WindowStyle Hidden` is REJECTED
            # on non-Windows PowerShell and takes the whole spawn with it.
            Start-VcoDetachedPwsh -Command $child -PowerShellExe $psExe
        }
    }

# Initialize-VcoRoute: resolve the per-project facts the routing needs ONCE
# per hook fire -- the project root, the two directory prefixes,
# VCT_PROJECT_ID and the access-matrix checker path. Safe to call more than
# once.
function Initialize-VcoRoute {
    param([string]$HooksDir, [string]$ProjectRoot)

    $script:VcoRouteHooksDir = $HooksDir
    $script:VcoRouteProjectRoot = $ProjectRoot
    $knowledgeRoot = Join-Path $ProjectRoot "knowledge"
    # D-9 (v0.2.73): match on the directory WITH a trailing separator so
    # sibling dirs (knowledge_base/, docs-archive/) don't sync into the KG /
    # development collections. StartsWith on the bare root matched them.
    $script:VcoRouteKnowledgeSep = $knowledgeRoot.TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar

    # Resolve project_id once for the access checks below. Same env-then-
    # .claude/env fallback and the SAME line rule as the bash sibling
    # (`vco_lib.envfile.parse_env_lines`): optional `export ` prefix -- the
    # form the projection's managed block writes -- LAST match wins (what
    # `source` gives: a user's override after the managed block counts;
    # v0.2.102, this took the first before), one matching pair of quotes
    # stripped. MUST MATCH route-touched-path.sh and
    # `vco_lib.envfile.env_value(..., last_wins=True)` (parity test:
    # tests/test_v0297_route_project_id_parity.py).
    $script:VcoRouteProjectId = $Env:VCT_PROJECT_ID
    if (-not $script:VcoRouteProjectId) {
        $envFile = Join-Path $ProjectRoot ".claude/env"
        if (Test-Path $envFile) {
            try {
                $envLines = Get-Content -LiteralPath $envFile -ErrorAction Stop
                foreach ($line in $envLines) {
                    if ($line -match '^\s*(?:export\s+)?VCT_PROJECT_ID=(.*)$') {
                        $v = $Matches[1].Trim()
                        if ($v.Length -ge 2 -and $v[0] -eq $v[$v.Length - 1] -and ($v[0] -eq '"' -or $v[0] -eq "'")) {
                            $v = $v.Substring(1, $v.Length - 2)
                        }
                        # No `break`: a later assignment overrides (last wins).
                        $script:VcoRouteProjectId = $v
                    }
                }
            } catch { }
        }
    }

    # Resolve the access-matrix checker path once for the debounced (gate
    # runs at SYNC time) command strings. The detached child that eventually
    # evals these commands is a SEPARATE process that does NOT inherit
    # functions defined here, so the deferred command must re-run the gate
    # via the EXTERNAL resolver script rather than calling a function by name.
    $script:VcoRouteAccessCheckPs1 = $null
    foreach ($c in @(
        (Join-Path $ProjectRoot "templates/scripts/vct_access_check.ps1"),
        (Join-Path $ProjectRoot ".claude/scripts/vct_access_check.ps1")
    )) { if (Test-Path $c) { $script:VcoRouteAccessCheckPs1 = $c; break } }
}

# v0.2.49 Phase 8 (item #22): access-matrix gate for KG writes.
#
# Before kicking off any kg-sync subprocess (or upload_docs.py), check
# if this project has write access to the target Weaviate collection.
# The check is fail-open: if the hub is unreachable / the project
# isn't registered / the response is malformed, the resolver returns
# "write" + emits a WARNING + logs a dropped-write-metric row, then
# the sync proceeds. This is DELIBERATE (closed-circuit would brick
# all KG writes during launcher restart).
#
# When the gate returns "read" or "none", we SKIP the sync silently +
# the user gets the WARNING from the resolver client about the deny.
#
# Mirrors templates/hooks/post-file-edit.sh's _kg_write_allowed shell
# function. Resolver discovery: templates/scripts/vct_access_check.ps1
# (orchestrator-root) → .claude/scripts/vct_access_check.ps1
# (user-project install) — the bundle install writes that copy, so the
# two are byte-identical the moment they are written; nothing gates the
# copy afterwards (a copy the user has since edited is backed up to
# .claude/backups/bundle-adoptions/<ts>/ and replaced on the next
# bundle update). Prior text here also called this resolver
# "byte-equivalent to the bash sibling". It is not and never was: the
# .sh and .ps1 resolvers are two separate languages. What IS pinned is
# that BOTH flavours exist (a missing .ps1 sibling is a Windows
# outage) and that they stay logically equivalent — the
# `.github/workflows/hook-parity.yml` gate, which is what survived the
# PR-39 / v0.2.12 removal of `scripts/check_template_drift.py`.
# v0.2.49 SB1: emit a dropped_writes.jsonl row when the gate falls
# back to silent-allow because VCT_PROJECT_ID is missing. Mirrors
# templates/hooks/post-file-edit.sh::_kg_emit_gate_skipped_metric and
# the existing emit_metric helper in vct_access_check.ps1. Never
# throws (silent-allow contract must hold).
function Emit-KgGateSkippedMetric {
    param([string]$Collection)
    try {
        $stateDir = if ($Env:VCT_STATE_DIR) { $Env:VCT_STATE_DIR } else {
            Join-Path $Env:USERPROFILE ".vct"
        }
        $cacheDir = Join-Path $stateDir "cache"
        if (-not (Test-Path $cacheDir)) {
            New-Item -ItemType Directory -Path $cacheDir -Force -ErrorAction SilentlyContinue | Out-Null
        }
        $jsonl = Join-Path $cacheDir "dropped_writes.jsonl"
        $ts = [long][DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
        $row = @{
            ts          = $ts
            project_id  = ""
            collection  = $Collection
            reason      = "gate_skipped_no_project_id"
            fail_open   = $true
        } | ConvertTo-Json -Compress
        Add-VcoUtf8Content -Path $jsonl -Value $row
    } catch {
        # Metric-emit failure must not break the silent-allow contract.
    }
}

# v0.2.49 SB1: record an UPDATE_DEFERRED.md entry directing the user to
# resolve the empty-VCT_PROJECT_ID condition (run install.py --update OR
# re-register via Launcher GUI). Silent-allow remains the default at the gate;
# this entry is the user-facing surface.
#
# v0.2.100 WP-17: the entry is written by the ONE locked writer,
# `python -m vco_lib.gate_skipped_deferral` (shared with the weaviate-kg MCP
# server), never by an Add-Content from here. The old append took no lock: it
# raced install.py's finalize (which reads, merges and rewrites the ledger
# under `.claude/context/.update-deferred.lock`) and could lose the entry or
# another writer's. Writers append/merge, never clobber.
#
# Idempotent per (session, project) via a sentinel file in .claude/state/,
# removed again when the write fails so the next write retries. No VCO venv
# (a broken install) is said on stderr — never an unlocked fallback write.
# MUST MATCH route-touched-path.sh's _kg_emit_gate_skipped_deferral.
function Emit-KgGateSkippedDeferral {
    param([string]$Collection)
    if (-not $script:VcoRouteProjectRoot) { return }
    $stateDir = Join-Path $script:VcoRouteProjectRoot ".claude/state"
    $sessionId = if ($Env:VCT_SESSION_ID) { $Env:VCT_SESSION_ID } `
                 elseif ($Env:CLAUDE_SESSION_ID) { $Env:CLAUDE_SESSION_ID } `
                 else { [string]$PID }
    $sentinel = Join-Path $stateDir "gate_skipped_deferral_$sessionId"

    # Per-session dedup. First call writes; subsequent calls in the same
    # session are silent no-ops.
    if (Test-Path -LiteralPath $sentinel) { return }

    try {
        if (-not (Test-Path $stateDir)) {
            New-Item -ItemType Directory -Path $stateDir -Force -ErrorAction SilentlyContinue | Out-Null
        }
        Set-Content -LiteralPath $sentinel -Value "" -ErrorAction SilentlyContinue
    } catch { return }

    $venvPy = $null
    $venvLib = Join-Path $script:VcoRouteHooksDir "_lib/resolve-vco-venv.ps1"
    if (Test-Path -LiteralPath $venvLib) {
        . $venvLib
        $venvPy = Resolve-VcoVenvPython -ScriptDir $script:VcoRouteHooksDir
    }
    if (-not $venvPy) {
        [Console]::Error.WriteLine("[VCO] gate_skipped_no_project_id: the deferral entry was NOT recorded -- the VCO venv is not resolvable (broken install; re-run the orchestrator's install / update).")
        Remove-Item -LiteralPath $sentinel -Force -ErrorAction SilentlyContinue
        return
    }
    try {
        & $venvPy -m vco_lib.gate_skipped_deferral --folder $script:VcoRouteProjectRoot `
            "--collection=$Collection" --surface hook | Out-Null
        $ok = ($LASTEXITCODE -eq 0)
    } catch { $ok = $false }
    if (-not $ok) {
        Remove-Item -LiteralPath $sentinel -Force -ErrorAction SilentlyContinue
    }
}

# NOTE (2026-06-18 debounce): this synchronous gate is RETAINED for
# reference + sibling parity with the bash _kg_write_allowed, but the
# ACTIVE gate now runs at SYNC time inside the debounced flusher. Because
# a detached Start-Process child cannot call PowerShell functions defined
# here, the gate logic is re-expressed inline in Build-GatedSyncCommand
# (it invokes the external vct_access_check.ps1 resolver at flush time).
# The empty-project_id metric+deferral surfaces are emitted by
# Build-GatedSyncCommand directly. Keep this function for the contract it
# documents; do not assume it is on the live sync path.
#
# v0.2.92: the .sh sibling now matches this design exactly. Pre-v0.2.92,
# the .sh sibling embedded a call to its `_kg_write_allowed` bash function
# by NAME inside the eval'd command string, on the (incorrect) assumption
# that the detached flusher shares function scope with post-file-edit.sh —
# it does not (the v0.2.65 "Item 1" hardening pass made the flusher spawn
# via `setsid bash -c '...'`, a genuinely separate process that sources
# only _lib/kg-sync-debounce.sh). That silently broke the ENTIRE
# hook-triggered KG/docs auto-sync path on the bash side for ~2.5 months
# (verified via isolated repro). The fix, `_kg_build_gated_sync_cmd` in
# post-file-edit.sh, now mirrors this file's Build-GatedSyncCommand: the
# empty-project_id branch is decided synchronously at schedule time, and
# only the access-matrix decision itself is embedded as a self-contained
# POSIX snippet that calls vct_access_check.sh directly (no function-name
# dependency).
function Test-KgWriteAllowed {
    param(
        [string]$Project,
        [string]$Collection
    )
    if (-not $Project) {
        # v0.2.49 SB1: empty VCT_PROJECT_ID was a silent bypass. Per
        # user Q1 (2026-06-08), silent-allow stays the default; metric +
        # deferral are the visibility surfaces. Metric-first so the
        # JSONL row lands even if the deferral write hits a permission
        # error.
        Emit-KgGateSkippedMetric -Collection $Collection
        Emit-KgGateSkippedDeferral -Collection $Collection
        return $true   # no project context → allow (legacy path)
    }
    if (-not $Collection) { return $true } # no collection context → allow

    $resolver = $null
    $candidates = @(
        (Join-Path $script:VcoRouteProjectRoot "templates/scripts/vct_access_check.ps1"),
        (Join-Path $script:VcoRouteProjectRoot ".claude/scripts/vct_access_check.ps1")
    )
    foreach ($c in $candidates) {
        if (Test-Path $c) { $resolver = $c; break }
    }
    if (-not $resolver) {
        # Resolver not on disk → allow (pre-v0.2.49 install, or post-
        # update where the script hasn't been bundled yet). Matches the
        # bash sibling's same fallthrough.
        return $true
    }

    try {
        $level = & $script:VcoRoutePsExe -NoProfile -File $resolver $Project $Collection 2>$null
        if ($null -eq $level) { return $true }  # fail-open on null
        $level = ([string]$level).Trim()
    } catch {
        return $true  # fail-open on any invocation error
    }
    return ($level -eq 'write')
}

# Build a self-contained "gate THEN sync" command string for Start-Job.
# Runs the resolver at flush time; only proceeds to the sync command
# when the gate returns "write" (or when the gate cannot apply, matching
# fall-open). $SyncExpr is the PowerShell expression that performs the
# actual sync.
function Build-GatedSyncCommand {
    param([string]$Project, [string]$Collection, [string]$SyncExpr)
    # Empty VCT_PROJECT_ID: preserve the v0.2.49 SB1 user-facing
    # surfaces. Test-KgWriteAllowed emitted the dropped-write metric +
    # the UPDATE_DEFERRED.md remediation entry on this path; both are
    # idempotent (sentinel-guarded per session), so emitting them once
    # synchronously here at schedule time is equivalent — they are a
    # "your project_id is missing" notification, not a per-sync gate
    # decision. The actual write/deny gate still runs at sync time via
    # the resolver for the project-present case below.
    if (-not $Project) {
        if ($Collection) {
            Emit-KgGateSkippedMetric -Collection $Collection
            Emit-KgGateSkippedDeferral -Collection $Collection
        }
        return $SyncExpr   # fall open (legacy silent-allow)
    }
    # No collection context, or no resolver on disk → fall open (allow).
    # Identical to Test-KgWriteAllowed's early returns.
    if ((-not $Collection) -or (-not $script:VcoRouteAccessCheckPs1)) {
        return $SyncExpr
    }
    $pEsc = $Project    -replace "'", "''"
    $cEsc = $Collection -replace "'", "''"
    $rEsc = $script:VcoRouteAccessCheckPs1 -replace "'", "''"
    $psEsc = $script:VcoRoutePsExe -replace "'", "''"
    # Inline gate: invoke resolver; allow on null/error (fail-open) OR
    # exact "write"; deny otherwise.
    return @"
`$lvl = `$null
try { `$lvl = & '$psEsc' -NoProfile -File '$rEsc' '$pEsc' '$cEsc' 2>`$null } catch { `$lvl = `$null }
if ((`$null -eq `$lvl) -or ((([string]`$lvl).Trim()) -eq 'write')) { $SyncExpr }
"@
}


# --- v0.2.102 S16-7: enabled-extra-path membership (cached list, option B) ---
# MUST MATCH _lib/route-touched-path.sh's block of the same name. Is a code
# file under an ENABLED extra code-graph path? Only the end-of-turn reminder
# asks: an edit there is "this project's work item". Since v0.2.107 (CG-3) no
# edit is queued for the code graph -- an extra folder is re-indexed when ITS
# HEAD moves (vco_lib.codegraph_extras_refresh, spawned by the Stop hook).
# The membership decision is computed by Python (the hub /config resolver)
# and cached as a plain table both shells read -- option B of the A>B>C rule,
# because this runs PER EDIT and the list changes only on a launcher-GUI
# extras toggle.
#   cache : .claude/state/codegraph_extra_paths_cache.txt (one path per line)
#   stale : missing, older than VCO_CODEGRAPH_EXTRAS_LIST_TTL_SECONDS
#           (default 300), or older than launcher.db
# A failed refresh keeps the stale cache; no cache at all -> no edit counts
# as an extra-folder edit.
$script:VcoRouteExtrasCacheName = "codegraph_extra_paths_cache.txt"

function Get-VcoRouteExtrasDbPath {
    if ($Env:VCT_LAUNCHER_DB_PATH) { return $Env:VCT_LAUNCHER_DB_PATH }
    $stateRoot = $null
    if ($Env:VCT_STATE_DIR) { $stateRoot = $Env:VCT_STATE_DIR }
    elseif ($Env:USERPROFILE) { $stateRoot = Join-Path $Env:USERPROFILE ".vct" }
    elseif ($Env:HOME) { $stateRoot = Join-Path $Env:HOME ".vct" }
    if (-not $stateRoot) { return "" }
    return (Join-Path $stateRoot "launcher.db")
}

# $true when the cache is STALE (missing / TTL-expired / older than
# launcher.db), $false when fresh. Soft-fail biases to "stale".
function Test-VcoRouteExtrasCacheStale {
    param([string]$Cache)
    if (-not (Test-Path -LiteralPath $Cache)) { return $true }
    $ttl = 300
    if ($Env:VCO_CODEGRAPH_EXTRAS_LIST_TTL_SECONDS -match '^\d+$') {
        $ttl = [int]$Env:VCO_CODEGRAPH_EXTRAS_LIST_TTL_SECONDS
    }
    try { $cacheItem = Get-Item -LiteralPath $Cache -ErrorAction Stop } catch { return $true }
    $age = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - [DateTimeOffset]::new($cacheItem.LastWriteTimeUtc).ToUnixTimeSeconds()
    if ($age -ge $ttl) { return $true }
    $db = Get-VcoRouteExtrasDbPath
    if (Test-Path -LiteralPath $db) {
        try {
            $dbItem = Get-Item -LiteralPath $db -ErrorAction Stop
            if ($dbItem.LastWriteTimeUtc -gt $cacheItem.LastWriteTimeUtc) { return $true }
        } catch { }
    }
    return $false
}

# Best-effort cache rewrite through the ONE Python lister. Never throws: a
# non-zero CLI exit (hub down / unregistered) leaves any previous cache.
function Update-VcoRouteExtrasCache {
    param([string]$Cache)
    $venvPy = Resolve-VcoVenvPython -ScriptDir $script:VcoRouteHooksDir
    if (-not $venvPy) { return }
    $tmp = "$Cache.tmp.$PID"
    try {
        $out = & $venvPy -m vco_lib.codegraph_extras_refresh `
            --list-enabled-extra-paths --project-root $script:VcoRouteProjectRoot 2>$null
        if ($LASTEXITCODE -eq 0) {
            Set-VcoUtf8Content -Path $tmp -Value ($out -join "`n")
            Move-Item -LiteralPath $tmp -Destination $Cache -Force -ErrorAction Stop
        } else {
            Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
        }
    } catch {
        Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
    }
}

# Resolve symlinks component-by-component (the .sh sibling's `cd -P`
# equivalent, v0.2.102 L-A2): registration canonicalises extras via
# dunce::canonicalize, but the touched path arrives as the editor wrote it;
# an edit through a symlinked directory must still prefix-match. Pure .NET,
# no subprocess; on any failure returns the input unchanged.
function Resolve-VcoRoutePhysicalPath {
    param([string]$Path)
    try {
        $dir = [System.IO.Path]::GetDirectoryName($Path)
        if (-not $dir) { return $Path }
        $leaf = [System.IO.Path]::GetFileName($Path)
        $root = [System.IO.Path]::GetPathRoot($dir)
        if (-not $root) { return $Path }
        $cur = $root
        $rel = $dir.Substring($root.Length)
        foreach ($seg in $rel.Split([System.IO.Path]::DirectorySeparatorChar, [StringSplitOptions]::RemoveEmptyEntries)) {
            $cur = Join-Path $cur $seg
            $di = [System.IO.DirectoryInfo]::new($cur)
            if ($di.LinkTarget) {
                $t = $di.ResolveLinkTarget($true)
                if ($t) { $cur = $t.FullName }
            }
        }
        return (Join-Path $cur $leaf)
    } catch { return $Path }
}

# The ENABLED extra path a code edit sits under: returns the first matching
# cache line (trailing separators trimmed), or $null when the edit is not
# under any enabled extra. Only membership matters (the reminder lists the
# edit either way). MUST MATCH _vco_route_extra_member in
# route-touched-path.sh:
#   * an edit inside the project root is the project's -- not an extra edit
#     (the reminder's own root check lists it), so the cache is not read;
#   * matching is on the SYMLINK-RESOLVED path; trailing separators on the
#     cache line are ignored.
function Get-VcoRouteExtraMember {
    param([string]$Path)
    $stateDir = Join-Path (Join-Path $script:VcoRouteProjectRoot ".claude") "state"
    $resolved = Resolve-VcoRoutePhysicalPath -Path $Path
    $projSep = $script:VcoRouteProjectRoot.TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar
    if ($resolved.StartsWith($projSep, [StringComparison]::OrdinalIgnoreCase)) { return $null }

    $cache = Join-Path $stateDir $script:VcoRouteExtrasCacheName
    if (Test-VcoRouteExtrasCacheStale -Cache $cache) {
        if (-not (Test-Path -LiteralPath $stateDir)) {
            New-Item -ItemType Directory -Path $stateDir -Force -ErrorAction SilentlyContinue | Out-Null
        }
        Update-VcoRouteExtrasCache -Cache $cache
    }
    if (-not (Test-Path -LiteralPath $cache)) { return $null }
    $lines = @()
    try { $lines = @(Get-Content -LiteralPath $cache -ErrorAction Stop) } catch { return $null }
    foreach ($ep in $lines) {
        $ep = ([string]$ep).TrimEnd("`r").TrimEnd('\', '/')
        if (-not $ep) { continue }
        $epSep = $ep + [System.IO.Path]::DirectorySeparatorChar
        if ($resolved.StartsWith($epSep, [StringComparison]::OrdinalIgnoreCase)) { return $ep }
    }
    return $null
}


# Should this code edit be listed in the end-of-turn "[Code edit reminder]"?
# v0.2.104 E-1. The reminder is drained by stop-codegraph-reminder.ps1, a
# STOP hook -- it fires for the MAIN agent only (a subagent ends on
# SubagentStop, which drains nothing). A subagent's PostToolUse payload
# carries the PARENT's session_id plus a non-empty agent_id, so before this
# fix every lane edit (in its own worktree, in a temp dir) landed in the
# parent's accumulator.
#   - AgentId non-empty -> NOT listed (skip, rather than key per agent: a
#     per-agent accumulator would have no drainer and grow forever).
#   - path outside the project root (raw OR symlink-resolved) and not under
#     an enabled extra code folder -> NOT listed.
#   - path under the project's own .claude/state/ -> NOT listed (v0.2.110
#     INJECT 4): that tree is VCO's state and the session scratch copies
#     (`cp src/x.py <project>/.claude/state/scratch/<lane>/x.py`,
#     `git show rev:path > ...`). Inside the project root, but a copy of a
#     read-only file is not an edit of it -- the reminder listed files the
#     session had only READ.
# MUST MATCH _vco_route_reminder_wanted in route-touched-path.sh.
# -ExtraPath: the enabled extra path the edit sits under ("" = none).
function Test-VcoRouteReminderWanted {
    param([string]$Path, [string]$AgentId = "", [string]$ExtraPath = "")
    if ($AgentId) { return $false }
    if ($ExtraPath) { return $true }
    # Containment: Test-VcoPathUnderRoot (_lib/project-root.ps1, the one
    # home); absent helper (partial install) -> not listed.
    if (-not (Get-Command Test-VcoPathUnderRoot -ErrorAction SilentlyContinue)) { return $false }
    $stateRoot = Join-Path (Join-Path $script:VcoRouteProjectRoot '.claude') 'state'
    if (Test-VcoPathUnderRoot -Root $stateRoot -Path $Path) { return $false }
    return (Test-VcoPathUnderRoot -Root $script:VcoRouteProjectRoot -Path $Path)
}

# Get-VcoRouteDocKind <Path>  (v0.2.111, context-index lane)
# The doc_kind (doc / document / context) of a file the Development
# collection indexes, "" for any other path, $null when the table
# _lib/dev-doc-roots.txt is missing. The table is rendered from
# vco_lib.dev_doc_index (the sync's own rule). MUST MATCH
# vco_lib.dev_doc_index.classify_rel and _vco_route_doc_kind in
# route-touched-path.sh (tests/test_v02111_context_index.py runs all three):
# project-relative POSIX path with a `<folder>/` prefix (an override env var
# named in the table renames the folder; an absolute value is matched
# against the absolute path), a listed extension (case-insensitive), and an
# exclude glob (`*` crosses `/`, case counts: -clike) wins.
function Get-VcoRouteDocKind {
    param([string]$Path)
    $table = Join-Path (Join-Path $script:VcoRouteHooksDir '_lib') 'dev-doc-roots.txt'
    if (-not (Test-Path -LiteralPath $table)) { return $null }
    $root = $script:VcoRouteProjectRoot.TrimEnd('\', '/')
    $abs = $Path.Replace('\', '/')
    $rootFwd = $root.Replace('\', '/')
    $rel = ""
    # The project-root prefix is compared the way the filesystem compares
    # names: case-insensitively on Windows (`c:\proj` and `C:\Proj` are one
    # folder; `vco_lib.dev_doc_index.project_rel` agrees there), exactly on
    # every other OS. Same rule as Find-VcoProjectRoot (_lib/project-root.ps1).
    # The folder / exclude matching below stays case-exact (the table's rule).
    $rootCmp = if ($IsWindows -or $env:OS -eq 'Windows_NT') { [StringComparison]::OrdinalIgnoreCase } else { [StringComparison]::Ordinal }
    if ($abs.StartsWith($rootFwd + '/', $rootCmp)) {
        $rel = $abs.Substring($rootFwd.Length + 1)
    }
    $leaf = $abs.Substring($abs.LastIndexOf('/') + 1)
    if ($leaf.LastIndexOf('.') -lt 0) { return "" }
    $ext = $leaf.Substring($leaf.LastIndexOf('.')).ToLowerInvariant()
    $kind = ""
    $excludes = @()
    try { $lines = Get-Content -LiteralPath $table -ErrorAction Stop } catch { return $null }
    foreach ($raw in $lines) {
        $f = $raw.TrimEnd("`r").Split("`t")
        if ($f[0] -eq 'exclude' -and $f.Count -ge 2) { $excludes += $f[1]; continue }
        if ($f[0] -ne 'root' -or $f.Count -lt 5 -or $kind) { continue }
        $folder = $f[1]
        if ($f[4] -and $f[4] -ne '-') {
            $override = [Environment]::GetEnvironmentVariable($f[4])
            if ($override) { $folder = $override.Replace('\', '/').TrimEnd('/') }
        }
        $isAbs = $folder.StartsWith('/') -or ($folder -match '^[A-Za-z]:/')
        $subject = if ($isAbs) { $abs } else { $rel }
        if (-not $subject) { continue }
        if (-not $subject.StartsWith($folder + '/', [StringComparison]::Ordinal)) { continue }
        if ((',' + $f[3] + ',').Contains(',' + $ext + ',')) { $kind = $f[2] } else { return "" }
    }
    if (-not $kind) { return "" }
    foreach ($pattern in $excludes) {
        if ($rel -clike $pattern) { return "" }
    }
    return $kind
}

# Invoke-VcoRouteTouchedPath: the whole routing decision for ONE file.
# Idempotent per file per debounce window; safe to call in a loop.
function Invoke-VcoRouteTouchedPath {
    param([string]$Path, [string]$SessionId = "", [string]$AgentId = "")

    if (-not $Path) { return }
    if (-not $script:VcoRouteProjectRoot) { return }
    $ProjectRoot = $script:VcoRouteProjectRoot
    $ScriptDir = $script:VcoRouteHooksDir
    $PsExe = $script:VcoRoutePsExe
    $VctProjectId = $script:VcoRouteProjectId
    $KnowledgeRootSep = $script:VcoRouteKnowledgeSep

    # 1. Knowledge graph auto-sync (background side-effect).
    # D-9: require the trailing separator so knowledge_base/ etc. don't match.
    if ($Path.StartsWith($KnowledgeRootSep, [StringComparison]::OrdinalIgnoreCase)) {
        $relPath = $Path
        if ($Path.StartsWith($ProjectRoot, [StringComparison]::OrdinalIgnoreCase)) {
            $relPath = $Path.Substring($ProjectRoot.Length).TrimStart('\','/')
        }

        # v0.2.49 Phase 8: gate the sync on access-matrix write permission.
        # KG_COLLECTION is the target Weaviate class for primary-KG writes.
        # 2026-06-18: debounced. The gate runs at SYNC time (inside the job's
        # command), not at schedule time, so a coalesced burst consults the
        # access matrix exactly once when the deferred sync fires. The sync
        # re-reads the file from disk → latest content lands.
        $kgSyncPs1 = Join-Path $ProjectRoot ".claude/scripts/kg-sync.ps1"
        $kgSyncSh = Join-Path $ProjectRoot ".claude/scripts/kg-sync"
        $relEsc = $relPath -replace "'", "''"
        $syncExpr = $null
        if (Test-Path $kgSyncPs1) {
            $ps1Esc = $kgSyncPs1 -replace "'", "''"
            $psEscape = $PsExe -replace "'", "''"
            $syncExpr = "& '$psEscape' -NoProfile -File '$ps1Esc' '$relEsc' *> `$null"
        } elseif ((Test-Path $kgSyncSh) -and ($routeBash = Get-VcoRouteBash)) {
            $shEsc = $kgSyncSh -replace "'", "''"
            $syncExpr = "& '$routeBash' '$shEsc' '$relEsc' *> `$null"
        }
        if ($syncExpr) {
            $kgCmd = Build-GatedSyncCommand -Project $VctProjectId -Collection $Env:KG_COLLECTION -SyncExpr $syncExpr
            Invoke-KgDebounceSchedule -ProjectRoot $ProjectRoot -FilePath $Path -WorkingDir $ProjectRoot -Command $kgCmd -Channel "kg"
        }

        # Duplicate detection every 10 edits.
        $editCountFile = Join-Path $ProjectRoot ".claude/logs/.kg_edit_count"
        $logsDir = Split-Path $editCountFile -Parent
        if (-not (Test-Path $logsDir)) { New-Item -ItemType Directory -Path $logsDir -Force | Out-Null }
        $count = 0
        if (Test-Path $editCountFile) {
            try { $count = [int](Get-Content $editCountFile -Raw -ErrorAction Stop).Trim() } catch { $count = 0 }
        }
        $count++
        Set-Content -Path $editCountFile -Value $count -Encoding ascii

        if (($count % 10) -eq 0) {
            # D-8 (v0.2.73): capture the summary into a report file (previously
            # the scan ran hidden and its output was discarded — inert feature).
            # The next KG-file edit surfaces + consumes the report.
            #
            # v0.2.92 (R42 / MAJOR-1): the PowerShell wrapper SHIPS now
            # (templates/scripts/kg-duplicates.ps1 -> .claude/scripts/), so it is
            # the FIRST branch — same shape the kg-sync spawn above uses. The
            # comment this replaced denied the sibling's existence and gated
            # the whole feature on `Get-Command bash`, which left every
            # native-Windows-without-bash machine with no duplicate detection at
            # all while a written, tested .ps1 sat beside it. Parity is achieved by
            # CALLING the .ps1, not by narrowing the feature; the bash wrapper
            # stays as the fallback for a project whose bundle predates the
            # sibling.
            #
            # DETACHED via Start-Process, NOT Start-Job: a job's child is torn
            # down when this hook's PowerShell host exits (measured on Linux pwsh
            # 7 — a 300 ms job never ran), and the scan is a whole-collection
            # Weaviate query that always outlives the hook, so the report was
            # never written even on machines that DID have bash. This is the same
            # reasoning _lib/kg-sync-debounce.ps1 records for its flusher; the
            # bash sibling's `( ... ) &` subshell already survives, so this also
            # restores .sh/.ps1 parity.
            $dupPs1 = Join-Path $ProjectRoot ".claude/scripts/kg-duplicates.ps1"
            $dupSh = Join-Path $ProjectRoot ".claude/scripts/kg-duplicates"
            $dupReport = Join-Path $ProjectRoot ".claude/state/kg_duplicates_report.txt"
            $dupExpr = $null
            if (Test-Path $dupPs1) {
                $psEscape = $PsExe -replace "'", "''"
                $dupEsc = $dupPs1 -replace "'", "''"
                $dupExpr = "& '$psEscape' -NoProfile -File '$dupEsc' '--threshold' '0.95' 2>&1"
            } elseif ((Test-Path $dupSh) -and ($routeBash = Get-VcoRouteBash)) {
                $shEsc = $dupSh -replace "'", "''"
                $dupExpr = "& '$routeBash' '$shEsc' '--threshold' '0.95' 2>&1"
            }
            if ($dupExpr) {
                $stateDir = Split-Path $dupReport -Parent
                if (-not (Test-Path $stateDir)) { New-Item -ItemType Directory -Path $stateDir -Force | Out-Null }
                $reportEsc = $dupReport -replace "'", "''"
                $rootEsc = $ProjectRoot -replace "'", "''"
                $nobomEsc = $script:VcoUtf8NoBomLib -replace "'", "''"
                $dupChild = @"
Set-Location -LiteralPath '$rootEsc' -ErrorAction SilentlyContinue
. '$nobomEsc'
try {
    # Windows: this process has a console of its own, which reads the scan's
    # UTF-8 in the OEM code page. No mark below matched, so no report was written.
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new(`$false)
    # ❌ kept too — the scan's failure line is what the ⚠️ "See the error
    # above." verdict points at (parity with the bash sibling's filter).
    #
    # v0.2.94 (review item 3): `^<tool>: ERROR` joins the pattern. A wrapper
    # REFUSAL carried none of the four markers, so this scan was a silent
    # no-op on exactly the installs that had something to report.
    `$out = $dupExpr | Select-String -Pattern '✅|⚠️|📊|❌|^[A-Za-z0-9_-]+: ERROR' | ForEach-Object { `$_.ToString() }
    if (`$out) {
        `$ts = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
        Set-VcoUtf8Content -Path '$reportEsc' -Value (@("# KG duplicate scan (every-10-edits, `$ts)") + `$out)
    }
} catch { }
"@
                Start-VcoDetachedPwsh -Command $dupChild -PowerShellExe $PsExe
            }
        }

        # D-8: surface a PENDING duplicate-scan report (from a prior fire)
        # through the additionalContext envelope, then consume it.
        $dupReport = Join-Path $ProjectRoot ".claude/state/kg_duplicates_report.txt"
        if (Test-Path $dupReport) {
            $dupBody = (Get-Content $dupReport -Raw -ErrorAction SilentlyContinue)
            if ($dupBody) {
                Add-VcoRouteNudge "[KG duplicate scan] The periodic duplicate check found candidates worth reviewing:`n$dupBody`nRun .claude/scripts/kg-duplicates for detail, or ignore if these are intentional siblings."
            }
            Remove-Item $dupReport -Force -ErrorAction SilentlyContinue
        }
    }

    # 2. Docs auto-sync (background side-effect).
    # v0.2.46 post-adversarial: the shared resolver (dot-sourced once by
    # Initialize-VcoRoute) instead of the inline VCT_INSTALL_ROOT-or-ProjectRoot
    # fallback, which pointed at the USER's venv (no vco_lib + weaviate-client).
    # v0.2.111: every folder the Development collection indexes (docs/,
    # documents/ incl. .pdf, .claude/context/ minus VCO's own files) -- the
    # table _lib/dev-doc-roots.txt decides (Get-VcoRouteDocKind).
    $docKind = Get-VcoRouteDocKind -Path $Path
    if ($null -eq $docKind) {
        if (Get-Command Emit-VcoMissingHookLibNotice -ErrorAction SilentlyContinue) {
            $missing = Emit-VcoMissingHookLibNotice -HooksDir $ScriptDir `
                -ProjectRoot $ProjectRoot -SessionId $SessionId -Lib "dev-doc-roots.txt"
            if ($missing) { Add-VcoRouteNudge $missing }
        }
    } elseif ($docKind) {
        # v0.2.49 Phase 8: gate docs sync on access-matrix write permission
        # against DEVELOPMENT_COLLECTION (the docs target).
        # 2026-06-18: debounced (same coalesce semantics + sync-time gate as
        # the knowledge/ branch above).
        # v0.2.97 (promise sweep B1): this branch used to invoke the
        # retired upload_docs.py — a script nothing ships, so Windows docs
        # auto-sync silently never ran. Mirror
        # the .sh sibling exactly: route docs/*.md through kg-sync
        # (kg-sync.ps1 preferred, bash kg-sync fallback), which targets the
        # development collection the same way the bash branch does.
        $relPath = $Path
        if ($Path.StartsWith($ProjectRoot, [StringComparison]::OrdinalIgnoreCase)) {
            $relPath = $Path.Substring($ProjectRoot.Length).TrimStart('\','/')
        }
        $kgSyncPs1 = Join-Path $ProjectRoot ".claude/scripts/kg-sync.ps1"
        $kgSyncSh = Join-Path $ProjectRoot ".claude/scripts/kg-sync"
        $relEsc = $relPath -replace "'", "''"
        $syncExpr = $null
        if (Test-Path $kgSyncPs1) {
            $ps1Esc = $kgSyncPs1 -replace "'", "''"
            $psEscape = $PsExe -replace "'", "''"
            $syncExpr = "& '$psEscape' -NoProfile -File '$ps1Esc' '$relEsc' *> `$null"
        } elseif ((Test-Path $kgSyncSh) -and ($routeBash = Get-VcoRouteBash)) {
            $shEsc = $kgSyncSh -replace "'", "''"
            $syncExpr = "& '$routeBash' '$shEsc' '$relEsc' *> `$null"
        }
        if ($syncExpr) {
            $docsCmd = Build-GatedSyncCommand -Project $VctProjectId -Collection $Env:DEVELOPMENT_COLLECTION -SyncExpr $syncExpr
            Invoke-KgDebounceSchedule -ProjectRoot $ProjectRoot -FilePath $Path -WorkingDir $ProjectRoot -Command $docsCmd -Channel "docs"
        }
    }

    # 2b. Diagram auto-index: REMOVED in v0.2.102 with the diagrams
    # integrations (owner ruling 2026-10-07) — mirror of the .sh sibling.

    # 3. Code file changes: the end-of-turn "[Code edit reminder]" only.
    # v0.2.107 (CG-3, owner rulings 2026-11-17 / 2026-11-19): the code graph
    # follows the COMMITTED state of the main checkout -- an edit queues
    # nothing for it. The edit reaches the graph when its commit moves the
    # main checkout's HEAD (stop-codegraph-drain -> vco_lib.codegraph_head_catchup);
    # an edit in a linked worktree (a lane) when it is merged there.
    # MUST MATCH the .sh sibling.
    #
    # v0.2.95: the extension test comes from _lib/code-extensions.ps1 (ONE
    # home). A partial install without that helper lists no code file in the
    # reminder -- and SAYS so through this lib's nudge channel, so the calling
    # hook still emits exactly ONE envelope.
    if (-not (Get-Command Test-VcoIsCodeFile -ErrorAction SilentlyContinue)) {
        if (Get-Command Emit-VcoMissingHookLibNotice -ErrorAction SilentlyContinue) {
            $missingCodeExt = Emit-VcoMissingHookLibNotice -HooksDir $ScriptDir `
                -ProjectRoot $ProjectRoot -SessionId $SessionId -Lib "code-extensions.ps1"
            if ($missingCodeExt) { Add-VcoRouteNudge $missingCodeExt }
        }
    }
    elseif (Test-VcoIsCodeFile $Path) {
        # v0.2.72 P6: reminder AGGREGATION -- the Stop hook
        # (stop-codegraph-reminder.ps1) emits ONE reminder naming all edited
        # files. v0.2.104 E-1: only the MAIN agent's edits inside the project
        # (its root, or an enabled extra code folder) are listed. Soft-fail:
        # unkeyable session / write error just skips.
        if ($SessionId) {
            $stateDir = Join-Path (Join-Path $ProjectRoot ".claude") "state"
            try {
                $extraPath = ""
                if (-not $AgentId) {
                    $member = Get-VcoRouteExtraMember -Path $Path
                    if ($member) { $extraPath = [string]$member }
                }
                if (Test-VcoRouteReminderWanted -Path $Path -AgentId $AgentId -ExtraPath $extraPath) {
                    if (-not (Test-Path -LiteralPath $stateDir)) {
                        New-Item -ItemType Directory -Path $stateDir -Force -ErrorAction Stop | Out-Null
                    }
                    $accum = Join-Path $stateDir ("edit_reminder_{0}.txt" -f $SessionId)
                    Add-Content -LiteralPath $accum -Value $Path -ErrorAction Stop
                }
            } catch { }
        }
    }

}
