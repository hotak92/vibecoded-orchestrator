# shellcheck shell=bash
# _lib/json-escape.sh -- escape a string for a JSON string value.
#
# One home (v0.2.111, review R4-L6) for the hooks that write JSON lines by
# hand: pre-tool-use.sh's security_events.jsonl rows interpolated a refusal
# message and a command preview with no escaping at all, so a reason that
# carried a newline (every rm refusal does) or a command with a `"` or `\`
# split or broke the row for any line-by-line JSON reader. Every value goes
# through vco_json_escape; the PowerShell sibling (_lib/json-escape.ps1)
# builds the whole line with ConvertTo-Json instead.
#
# Escapes `\` and `"`, writes \n \r \t \b \f for those five controls and
# \u00XX for every other C0 control byte (0x01-0x1f), so the result is valid
# inside "..." for every input. Pure bash builtins: no fork per character.
# Truncate BEFORE escaping: cutting an escaped value can split an escape.

# vco_json_escape VALUE -- print VALUE escaped (no surrounding quotes).
vco_json_escape() {
    local s="${1-}" i c esc
    s="${s//\\/\\\\}"
    s="${s//\"/\\\"}"
    s="${s//$'\n'/\\n}"
    s="${s//$'\r'/\\r}"
    s="${s//$'\t'/\\t}"
    s="${s//$'\b'/\\b}"
    s="${s//$'\f'/\\f}"
    for i in 1 2 3 4 5 6 7 11 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30 31; do
        printf -v c '\\x%02x' "$i"
        printf -v c '%b' "$c"
        [[ "$s" == *"$c"* ]] || continue
        printf -v esc '\\u%04x' "$i"
        s="${s//"$c"/$esc}"
    done
    printf '%s' "$s"
}
