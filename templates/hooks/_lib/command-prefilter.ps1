# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
#
# _lib/command-prefilter.ps1 -- "does this shell command name anything my
# decision module can act on?", answered WITHOUT starting Python.
# OS-PARITY: ports _lib/command-prefilter.sh (read it for the full rationale).
#
# v0.2.110 (lane HOOKS). pre-bash-context-inject and wait-guard used to be
# registered as dozens of `if`-filtered handlers; Claude Code started one
# process per MATCHING handler, so one compound command started up to 50+
# processes. Each hook is now registered ONCE and calls this function first.
#
# The rules are the committed table _lib/command-prefilter.txt, rendered from
# the decision modules (python -m vco_lib.hook_prefilter render); the matching
# rule is vco_lib.hook_prefilter.may_match, and
# tests/test_v02110_hook_prefilter.py runs this function against it.
# MUST MATCH _lib/command-prefilter.sh.
#
# Test-VcoCommandPrefilter -Hook <stem> -Tools <names> -Payload <json>
#   -> $true = run the decision module, $false = nothing to do (skip it).
# A tool not in -Tools, a missing table, no rules for the hook, or a payload
# that does not parse -> $true: the prefilter never silences a hook it cannot
# read for. The payload is parsed with ConvertFrom-Json (in-process, no
# Python), so the command text is matched exactly as typed.
#
# Plain ASCII only. Dot-sourced, never executed.

$script:VcoPfTable = Join-Path $PSScriptRoot 'command-prefilter.txt'
# Word-start characters besides whitespace. MUST MATCH
# vco_lib.hook_prefilter.BOUNDARY_CHARS and _VCO_PF_B in the .sh.
$script:VcoPfBoundary = '[\s;&|(){}<>`"''\\]'
# Characters that continue a command name. MUST MATCH WORD_CHARS.
$script:VcoPfWordEnd = '(?:$|[^A-Za-z0-9_.-])'

function Test-VcoCommandPrefilter {
    param([string]$Hook, [string[]]$Tools, [string]$Payload)
    try {
        if (-not [System.IO.File]::Exists($script:VcoPfTable)) { return $true }
        try { $d = $Payload | ConvertFrom-Json } catch { return $true }
        if ($null -eq $d) { return $true }
        $tool = [string]$d.tool_name
        if ($Tools -notcontains $tool) { return $true }
        $text = ''
        if ($null -ne $d.tool_input -and $null -ne $d.tool_input.command) {
            $text = [string]$d.tool_input.command
        }
        if ([string]::IsNullOrEmpty($text)) { $text = $Payload }
        $words = New-Object System.Collections.Generic.List[string]
        $prefixes = New-Object System.Collections.Generic.List[string]
        foreach ($raw in [System.IO.File]::ReadAllLines($script:VcoPfTable)) {
            $line = $raw.Trim()
            if ($line.Length -eq 0 -or $line.StartsWith('#')) { continue }
            $sp = $line.IndexOf(' ')
            if ($sp -lt 1) { continue }
            if ($line.Substring(0, $sp) -cne $Hook) { continue }
            $spelling = $line.Substring($sp + 1).Trim()
            $isPrefix = $spelling.EndsWith('*')
            $core = if ($isPrefix) { $spelling.Substring(0, $spelling.Length - 1) } else { $spelling }
            if ($core.Length -eq 0) { continue }
            $parts = @($core -split '\s+' | Where-Object { $_ } | ForEach-Object { [regex]::Escape($_) })
            $body = $parts -join '\s+'
            if ($isPrefix) { $prefixes.Add($body) } else { $words.Add($body) }
        }
        if ($words.Count -eq 0 -and $prefixes.Count -eq 0) { return $true }
        $start = '(?:^|' + $script:VcoPfBoundary + ')'
        $alts = @()
        if ($words.Count -gt 0) { $alts += $start + '(?:' + ($words -join '|') + ')' + $script:VcoPfWordEnd }
        if ($prefixes.Count -gt 0) { $alts += $start + '(?:' + ($prefixes -join '|') + ')' }
        $opts = [System.Text.RegularExpressions.RegexOptions]::CultureInvariant
        if ($tool -eq 'PowerShell') {
            $opts = $opts -bor [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
        }
        return [regex]::IsMatch($text, ($alts -join '|'), $opts)
    } catch {
        return $true
    }
}
