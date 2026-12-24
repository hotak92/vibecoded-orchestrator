# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
# Parity: kept in step with vct_retrieval_tuning_set.sh (every behaviour
# must match the .sh sibling).
# v0.2.113: the .sh sibling looks for a real python3 and jq under Git Bash
# (vct_windows_tools.sh); this file parses JSON with PowerShell and needs neither.
#
# vct_retrieval_tuning_set.ps1 — write a single retrieval tuning value
# (or reset the whole block to defaults) into
# <vct_root_dir>/retrieval-tuning.toml.
#
# v0.2.22 Item #13 (2026-05-20). PowerShell 7+ required. Sibling of
# vct_retrieval_tuning_set.sh — same validation invariant, same atomic
# tmp+rename write posture, same exit codes.
#
# Usage:
#   vct_retrieval_tuning_set.ps1 -Field NAME -Value V
#   vct_retrieval_tuning_set.ps1 -Reset
#
# Exit codes:
#   0  success
#   1  disk error
#   2  validation failed (out-of-range / ordering)
#   4  unknown field
#   64 usage error
#
# F-9 (v0.2.75): the exit-code contract above is REAL now. The previous
# revision declared `[ValidateSet]` + `Mandatory` on -Field/-Value, so
# PowerShell's PARAMETER BINDER rejected an unknown field or a missing arg
# as a TERMINATING error → exit 1, NEVER the advertised 4 / 64 that the
# bash sibling emits (vct_retrieval_tuning_set.sh:304 exit 4, six `exit 64`
# sites). We now bind the params loosely and do EXPLICIT checks in Main,
# so the ps1 emits the SAME 4 / 64 as the .sh. (Decision noted in both
# siblings — bash was the reference; ps1 was brought into line rather than
# the header softened.)
#
# The hub does NOT expose a write endpoint for retrieval tuning in
# v0.2.22 — the launcher's Tauri command is the only authenticated
# writer. Headless callers update the file directly; the hub re-reads
# on every /config response (no in-memory cache for these values), so
# the next resolver call observes the change immediately.
#
# v0.2.114: the file holds two sets of the four KG tiers — kg_tier_* for
# the default embedding family and kg_tier_*_arctic for the arctic model —
# each validated on its own. -Reset resets BOTH sets (the launcher panel's
# reset touches only the active profile's set). Search reads the values from
# the projected KG_TIER_* / KG_TIER_*_ARCTIC env, which this script does not
# rewrite: they reach the projects at the next env re-projection (a save in
# the panel, Preferences → "Re-render env for all projects", or an Update
# bundle). The retired code_graph_score_floor field is superseded by the
# code-graph post-rerank floor (Preferences → Code graph search floors); it is
# not written any more and an old file that has it is read without it.

[CmdletBinding(DefaultParameterSetName = 'Field')]
param(
    # F-9: NO [ValidateSet]/[Mandatory] — those convert an unknown field /
    # missing arg into a binder terminating error (exit 1), masking the
    # advertised 4 / 64. Validate explicitly in Main instead.
    [Parameter(ParameterSetName = 'Field')]
    [string]$Field,

    [Parameter(ParameterSetName = 'Field')]
    [string]$Value,

    [Parameter(ParameterSetName = 'Reset')]
    [switch]$Reset
)

$ErrorActionPreference = 'Stop'

# Calibrated defaults — must match the Rust struct, the Svelte panel,
# the bash sibling, and the get.ps1 fallback. DO NOT CHANGE.
$DefaultTuning = [ordered]@{
    kg_tier_min                 = 0.42
    kg_tier_single_chunk        = 0.55
    kg_tier_three_chunks        = 0.65
    kg_tier_full                = 0.75
    kg_tier_min_arctic          = 0.30
    kg_tier_single_chunk_arctic = 0.45
    kg_tier_three_chunks_arctic = 0.56
    kg_tier_full_arctic         = 0.68
}

# The two sets, each in tier order (strictly increasing).
$TierSets = @(
    @('kg_tier_min', 'kg_tier_single_chunk', 'kg_tier_three_chunks', 'kg_tier_full'),
    @('kg_tier_min_arctic', 'kg_tier_single_chunk_arctic', 'kg_tier_three_chunks_arctic', 'kg_tier_full_arctic')
)

function Write-VctWarn([string]$Message) {
    [Console]::Error.WriteLine("[vct-retrieval-tuning] $Message")
}

function Resolve-VctStateDir {
    if ($env:VCT_STATE_DIR) {
        return $env:VCT_STATE_DIR
    }
    if ($IsWindows) {
        return Join-Path $env:USERPROFILE '.vct'
    }
    return Join-Path $env:HOME '.vct'
}

function Resolve-TomlPath {
    return Join-Path (Resolve-VctStateDir) 'retrieval-tuning.toml'
}

function Read-ExistingTuning {
    # Returns an ordered hash with every field populated — missing
    # values come from $DefaultTuning so callers can swap one knob and
    # always have a complete block to validate + write.
    $out = [ordered]@{}
    foreach ($k in $DefaultTuning.Keys) {
        $out[$k] = $DefaultTuning[$k]
    }
    $path = Resolve-TomlPath
    if (Test-Path -LiteralPath $path) {
        try {
            foreach ($line in Get-Content -LiteralPath $path -ErrorAction Stop) {
                $trimmed = $line.Trim()
                if (-not $trimmed -or $trimmed.StartsWith('#')) { continue }
                $eq = $trimmed.IndexOf('=')
                if ($eq -lt 1) { continue }
                $name = $trimmed.Substring(0, $eq).Trim()
                $rawValue = $trimmed.Substring($eq + 1).Trim()
                if ($out.Contains($name)) {
                    [double]$parsed = 0
                    if ([double]::TryParse(
                        $rawValue,
                        [System.Globalization.NumberStyles]::Float,
                        [System.Globalization.CultureInfo]::InvariantCulture,
                        [ref]$parsed)) {
                        $out[$name] = $parsed
                    }
                }
            }
        } catch {
            Write-VctWarn "could not read existing $path ($_); rebuilding from defaults"
        }
    }
    return $out
}

function Test-TuningInvariant {
    param([System.Collections.Specialized.OrderedDictionary]$Tuning)

    foreach ($k in $Tuning.Keys) {
        $v = [double]$Tuning[$k]
        if ([double]::IsNaN($v) -or [double]::IsInfinity($v)) {
            Write-VctWarn "$k is not finite ($v)"
            return $false
        }
        if ($v -lt 0.0 -or $v -gt 1.0) {
            Write-VctWarn "$k = $v not in [0, 1]"
            return $false
        }
    }
    # Strict ordering within each set (the two sets are independent).
    foreach ($set in $TierSets) {
        for ($i = 0; $i -lt $set.Count - 1; $i++) {
            $lo = $set[$i]
            $hi = $set[$i + 1]
            if (-not ([double]$Tuning[$lo] -lt [double]$Tuning[$hi])) {
                Write-VctWarn ("{0} ({1}) must be < {2} ({3})" `
                    -f $lo, $Tuning[$lo], $hi, $Tuning[$hi])
                return $false
            }
        }
    }
    return $true
}

function Write-TuningBlock {
    param([System.Collections.Specialized.OrderedDictionary]$Tuning)

    if (-not (Test-TuningInvariant -Tuning $Tuning)) {
        exit 2
    }

    $target = Resolve-TomlPath
    $parent = Split-Path -Parent $target
    if (-not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
    }

    $culture = [System.Globalization.CultureInfo]::InvariantCulture
    $sb = [System.Text.StringBuilder]::new()
    foreach ($k in $Tuning.Keys) {
        # Use invariant culture so locales with comma decimal separators
        # don't write `0,42` into the TOML (TOML requires `.`).
        [void]$sb.AppendLine(("{0} = {1}" -f $k, ([double]$Tuning[$k]).ToString($culture)))
    }

    $tmp = "$target.tmp"
    try {
        # Write with no BOM. The Rust reader's toml crate handles BOMs
        # but we want byte-identity with the bash sibling for diff-easy.
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText($tmp, $sb.ToString(), $utf8NoBom)
        # Atomic-ish rename. On Windows -Force overwrites; on POSIX it's
        # rename(2).
        Move-Item -LiteralPath $tmp -Destination $target -Force
    } catch {
        if (Test-Path -LiteralPath $tmp) {
            Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
        }
        Write-VctWarn "write failed: $_"
        exit 1
    }
}

# ── Usage helper (mirrors the bash `usage()` — stderr + exit 64) ─────────
function Show-Usage {
    [Console]::Error.WriteLine(@"
Usage:
  vct_retrieval_tuning_set.ps1 -Field NAME -Value V
  vct_retrieval_tuning_set.ps1 -Reset

Fields: kg_tier_min, kg_tier_single_chunk, kg_tier_three_chunks,
        kg_tier_full, and the same four ending in _arctic
        (the set the arctic embedding model uses)

-Reset resets both sets. The projects pick the values up at the next env
re-projection (Preferences > "Re-render env for all projects").

Exit codes:
  0  success
  1  disk error
  2  validation failed (out-of-range / ordering)
  4  unknown field name
  64 usage error
"@)
}

# ── Main ────────────────────────────────────────────────────────────────
if ($Reset) {
    # F-9: --reset is mutually exclusive with -Field / -Value (mirror .sh:285).
    if ($Field -or $Value) {
        Write-VctWarn "-Reset is mutually exclusive with -Field / -Value"
        Show-Usage
        exit 64
    }
    $block = [ordered]@{}
    foreach ($k in $DefaultTuning.Keys) {
        $block[$k] = $DefaultTuning[$k]
    }
    Write-TuningBlock -Tuning $block
    exit 0
}

# F-9: Field/Value mode. Both required (usage → 64), field must be known
# (unknown → 4), value must be numeric (usage → 64) — EXPLICIT checks that
# emit the SAME codes as the bash sibling instead of a binder exit 1.
if (-not $Field -or -not $Value) {
    Write-VctWarn "either -Reset or both -Field NAME -Value V required"
    Show-Usage
    exit 64
}
if (-not $DefaultTuning.Contains($Field)) {
    Write-VctWarn "unknown field: $Field"
    exit 4
}
[double]$parsedValue = 0
if (-not [double]::TryParse(
        $Value,
        [System.Globalization.NumberStyles]::Float,
        [System.Globalization.CultureInfo]::InvariantCulture,
        [ref]$parsedValue)) {
    Write-VctWarn "-Value must be numeric (got: $Value)"
    Show-Usage
    exit 64
}

# Load existing values, swap the named field, validate the whole block, write.
$existing = Read-ExistingTuning
$existing[$Field] = $parsedValue
Write-TuningBlock -Tuning $existing
exit 0
