# shellcheck shell=bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
#
# _lib/command-prefilter.sh -- "does this shell command name anything my
# decision module can act on?", answered WITHOUT starting Python.
#
# v0.2.110 (lane HOOKS). pre-bash-context-inject and wait-guard used to be
# registered as dozens of `if`-filtered handlers (one per command word) so a
# routine command started no hook process; Claude Code starts one process per
# MATCHING handler, so one compound command started up to 50+ processes and
# starved the security hook beside them. Each hook is now registered ONCE and
# calls this function first: a command that names none of the hook's words
# exits at once, before any Python starts.
#
# The rules are the committed table _lib/command-prefilter.txt, rendered from
# the decision modules (python -m vco_lib.hook_prefilter render). The matching
# rule is vco_lib.hook_prefilter.may_match; tests/test_v02110_hook_prefilter.py
# runs this function and the .ps1 sibling against it.
# MUST MATCH _lib/command-prefilter.ps1.
#
# vco_command_prefilter <hook-stem> <tools> <payload-json>
#   <tools>  space-separated tool names the prefilter applies to ("Bash" or
#            "Bash PowerShell"); any other tool -> 0 (the hook decides).
#   returns 0 = run the decision module, 1 = nothing to do (skip it).
# Every case it cannot judge (no table, no rules for the hook, an unreadable
# payload) returns 0: the prefilter never silences a hook it cannot read for.
#
# The payload is read as TEXT: the "command" string is cut out of the JSON with
# a regex (an escaped quote cannot end it) and its JSON escapes become spaces
# (\n \t \r and any other backslash) -- every one of them is a word boundary
# in the matching rule too, so the reading can only widen a match, never
# narrow it. Without a "command" key the whole payload is scanned (wider still).

_VCO_PF_TABLE="${BASH_SOURCE[0]%/*}/command-prefilter.txt"
# Word-start characters (whitespace + these). MUST MATCH
# vco_lib.hook_prefilter.BOUNDARY_CHARS and $VcoPfBoundary in the .ps1.
_VCO_PF_B='[[:space:];&|(){}<>`"'"'"'\]'
# Characters that continue a command name. MUST MATCH WORD_CHARS.
_VCO_PF_W='[^A-Za-z0-9_.-]'

vco_command_prefilter() {
    local hook="$1" tools="$2" payload="$3"
    local tool="" text line h sp core is_prefix words="" prefixes="" re rc
    [ -f "$_VCO_PF_TABLE" ] && [ -r "$_VCO_PF_TABLE" ] || return 0
    if [[ $payload =~ \"tool_name\"[[:space:]]*:[[:space:]]*\"([A-Za-z0-9_]*)\" ]]; then
        tool="${BASH_REMATCH[1]}"
    fi
    case " $tools " in *" $tool "*) ;; *) return 0 ;; esac
    local re_cmd='"command"[[:space:]]*:[[:space:]]*"(([^"\\]|\\.)*)"'
    if [[ $payload =~ $re_cmd ]]; then
        text="${BASH_REMATCH[1]}"
    else
        text="$payload"
    fi
    text="${text//\\n/ }"
    text="${text//\\t/ }"
    text="${text//\\r/ }"
    text="${text//\\/ }"
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line//$'\r'/}"
        case "$line" in ''|'#'*) continue ;; esac
        h="${line%% *}"
        [ "$h" = "$hook" ] || continue
        sp="${line#* }"
        [ -n "$sp" ] && [ "$sp" != "$line" ] || continue
        case "$sp" in
            *'*') core="${sp%\*}"; is_prefix=1 ;;
            *) core="$sp"; is_prefix=0 ;;
        esac
        [ -n "$core" ] || continue
        core="${core//./\\.}"
        core="${core// /[[:space:]]+}"
        if [ "$is_prefix" = 1 ]; then
            prefixes="${prefixes:+$prefixes|}$core"
        else
            words="${words:+$words|}$core"
        fi
    done < "$_VCO_PF_TABLE"
    [ -n "$words$prefixes" ] || return 0
    re=""
    [ -n "$words" ] && re="(^|$_VCO_PF_B)($words)($_VCO_PF_W|\$)"
    [ -n "$prefixes" ] && re="${re:+$re|}(^|$_VCO_PF_B)($prefixes)"
    if [ "$tool" = "PowerShell" ]; then
        local had_nocase=1
        shopt -q nocasematch || had_nocase=0
        shopt -s nocasematch
        [[ $text =~ $re ]]
        rc=$?
        [ "$had_nocase" = 1 ] || shopt -u nocasematch
    else
        [[ $text =~ $re ]]
        rc=$?
    fi
    [ "$rc" = 0 ] && return 0
    [ "$rc" = 1 ] && return 1
    return 0   # 2 = the regex did not compile: never skip on our own error
}
