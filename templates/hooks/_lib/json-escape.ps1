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
#
# ConvertTo-VcoJsonStringArray is the array shape of the same rule (v0.2.111):
# pre-bash-context-inject.ps1 had a private builder that escaped only `\` and
# `"`, so a target path carrying a tab (legal in a Windows file name) reached
# the pairing state and the VCT_PREBASH_* channel as a raw control byte. The
# array is serialised by ConvertTo-Json itself -- `-InputObject` keeps an
# array an array on Windows PowerShell 5.1 and PowerShell 7 alike (`-AsArray`
# is 7+ only) -- with the empty case spelled out, because that same call
# answers `[[]]` for an empty array. MUST MATCH the .sh sibling, where
# Python's json.dumps builds the same array.

function ConvertTo-VcoJsonLine {
    param([Parameter(Mandatory = $true)][System.Collections.IDictionary]$Fields)
    return (ConvertTo-Json -InputObject $Fields -Compress -Depth 2)
}

function ConvertTo-VcoJsonStringArray($items) {
    if ($null -eq $items -or @($items).Count -eq 0) { return "[]" }
    # A NEW string per element, built from its characters: on Windows
    # PowerShell 5.1 a line read by Get-Content carries note properties
    # (PSPath, ReadCount, ...) on the string instance itself, and
    # ConvertTo-Json writes such a string as an object ({"value": ...,
    # "PSPath": ...}). `[string]$it` and `.psobject.BaseObject` both return
    # that same instance; a copy carries no notes.
    $strings = foreach ($it in $items) {
        if ($null -eq $it) { '' } else { [string]::new([char[]]([string]$it)) }
    }
    return (ConvertTo-Json -InputObject @($strings) -Compress)
}
