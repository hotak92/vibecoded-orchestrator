# shellcheck shell=bash
# code-extensions.sh — THE home for "is this path a code file?" (v0.2.95)
#
# Before this file the same extension alternation was written out in
# pre-edit-context-inject.sh, pre-bash-context-inject.sh (indirectly, via
# codegraph-query.sh), post-file-edit.sh, pre-tool-use.sh,
# code-graph-incremental.sh and stop-codegraph-drain.sh (both mirrors retired
# since) — a C-tier mirror
# per consumer, each with a "MUST MATCH the other two" comment that could
# only ever be enforced by a human reading all of them. Lane F10 added a
# further consumer (the Bash-write routing), which is the point at which
# the project's A>B>C rule requires ONE home instead of another copy.
#
# v0.2.101 injection redesign: the injection wrappers (pre-edit/pre-bash/
# pre-write) and pre-tool-use's Read/Grep branches no longer make this
# decision in SHELL at all — the router's Python core does, via
# vco_lib/inject_intent.language_for_path (EXT_TO_LANG, parity-pinned
# against the analyzer's dispatch table). The codegraph-query and
# command-noise-strip mirrors were retired with those code paths.
#
# Consumers that source this file use `$VCO_CODE_EXT_RE` /
# `vco_is_code_file`.
#
# The decision this encodes: which file extensions the code graph analyses.
# The list itself lives in vco_lib/codegraph_source_filter.py
# (CODE_EXT_TO_LANG, plus the config formats); the line below must match it —
# tests/test_v0295_code_extension_one_home.py fails otherwise. It is written
# out here because this runs on every edit, where starting Python costs more
# than the whole hook.

# Extension alternation, as a bash ERE suitable for `[[ $p =~ $RE ]]`.
VCO_CODE_EXT_RE='\.(py|js|mjs|jsx|ts|tsx|go|rs|lua|cpp|cc|cxx|c|h|hpp|java|rb|cs|proto|json|ini|tweakers|svelte|ps1|psm1|sh|bash)$'

# vco_is_code_file <path> — exit 0 when the path names a code file.
#
# Callers that cannot source this helper (a partial bundle install) must
# treat "helper absent" as NOT-code: skipping a code-graph queue append
# costs one stale entry that the next edit re-queues, while defaulting to
# "code" on an empty regex would match EVERY path.
vco_is_code_file() {
    [ -n "${1:-}" ] || return 1
    [[ "$1" =~ $VCO_CODE_EXT_RE ]]
}
