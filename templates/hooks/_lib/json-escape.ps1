# _lib/json-escape.ps1 -- one JSON line from an ordered set of fields.
#
# Sibling of _lib/json-escape.sh (v0.2.111, review R4-L6): the hooks that
# write JSON lines by hand escaped only `\` and `"`, so a refusal message or
# a command preview carrying a newline, a tab or another control character
# wrote a raw control byte into security_events.jsonl and split the row for
# any line-by-line JSON reader. The PowerShell side does not escape by hand
# at all: ConvertTo-Json -Compress escapes every string value (control
# characters included) on Windows PowerShell 5.1 and PowerShell 7 alike.
# Pass an [ordered] hashtable so the keys keep the order the .sh rows use;
# numbers stay numbers, strings become JSON strings.

function ConvertTo-VcoJsonLine {
    param([Parameter(Mandatory = $true)][System.Collections.IDictionary]$Fields)
    return (ConvertTo-Json -InputObject $Fields -Compress -Depth 2)
}
