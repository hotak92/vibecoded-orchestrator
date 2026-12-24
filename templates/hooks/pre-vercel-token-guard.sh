#!/usr/bin/env bash
# Parity: kept in step with pre-vercel-token-guard.ps1 (the .ps1 parses JSON natively
# via ConvertFrom-Json and never invokes Python; every behaviour must
# match the .ps1 sibling).
# Scrub sensitive env vars before any subprocess spawning
# Canonical list: _lib/scrub-env.sh; the inline unset is the fallback for a missing lib.
{ . "${BASH_SOURCE[0]%/*}/_lib/scrub-env.sh" && vct_scrub_secret_env; } 2>/dev/null ||
unset SUPABASE_KEY SUPABASE_URL GITHUB_TOKEN GH_TOKEN OPENAI_API_KEY ANTHROPIC_API_KEY AWS_SECRET_ACCESS_KEY AWS_ACCESS_KEY_ID TELEGRAM_BOT_TOKEN POSTGRES_PASSWORD VERCEL_TOKEN CLAUDE_API_KEY 2>/dev/null
[ -n "${VCT_DISABLE_HOOKS:-}" ] && exit 0
# v0.2.110: name this hook in <metrics dir>/hook_timing.jsonl when it runs
# slow or the harness kills it (_lib/hook-timing.sh; 15 = this hook's
# registered timeout in seconds -- MUST MATCH both settings templates).
{ . "${BASH_SOURCE[0]%/*}/_lib/hook-timing.sh" && vco_hook_timing_begin pre-vercel-token-guard 15; } 2>/dev/null || true
# PreToolUse hook: Prevent vercel CLI invocations that would echo the token
# back to stdout (which leaks `vcp_*` strings into Claude's tool-result view).
#
# Hook capability note (verified against code.claude.com/docs/en/hooks):
#   - Hooks CANNOT modify stdout/stderr of a tool that has already run.
#   - PostToolUse fires AFTER execution and cannot scrub output.
#   - PreToolUse is the only way to prevent the leak — by blocking the
#     specific invocation pattern before it runs.
#
# What this hook blocks:
#   `vercel ... --token=...` and `vercel ... --token ...`
#   The vercel CLI echoes the token back in its `next:` block on success.
#
# What it tells Claude to do instead:
#   `export VERCEL_TOKEN=$(.claude/scripts/vct_secrets_resolve.sh "$PWD" vercel_token) && vercel ... --yes`
#   The CLI reads VERCEL_TOKEN env transparently and never prints it.
#
# Bypass: VCT_DISABLE_HOOKS=1 in the shell, or remove this hook from
# .claude/settings.json.

. "$(dirname "${BASH_SOURCE[0]}")/_lib/stderr-cap.sh"
# Resolve Python portably — bare `python3` is missing on Windows.
# shellcheck source=_lib/find-python.sh disable=SC1091
. "$(dirname "${BASH_SOURCE[0]}")/_lib/find-python.sh"
[ -z "${PY:-}" ] && exit 0  # No Python available — silent no-op (guard offline)

# Hook input arrives as JSON on stdin per Claude Code v2.1.x spec.
# Positional args ($1/$2) are EMPTY because $CLAUDE_TOOL_NAME etc. don't exist
# as env vars — settings.json substitutes them to "". Verified empirically
# 2026-05-08 via stdin-capture diagnostic.
HOOK_STDIN=$(cat 2>/dev/null || echo "")
TOOL_NAME=$(printf '%s' "$HOOK_STDIN" | "$PY" -c "
import json, sys
try:
    d = json.loads(sys.stdin.read())
    print(d.get('tool_name', ''))
except Exception:
    print('')
" 2>/dev/null || echo "")
TOOL_ARGS=$(printf '%s' "$HOOK_STDIN" | "$PY" -c "
import json, sys
try:
    d = json.loads(sys.stdin.read())
    print(json.dumps(d.get('tool_input', {})))
except Exception:
    print('{}')
" 2>/dev/null || echo "{}")

# Only inspect shell invocations: Bash, or the PowerShell tool (v0.2.102
# W5-D — the only shell tool on Windows without Git Bash).
[[ "$TOOL_NAME" != "Bash" && "$TOOL_NAME" != "PowerShell" ]] && exit 0

# Extract the command string from the tool_input JSON
CMD=$(printf '%s' "$TOOL_ARGS" | "$PY" -c "
import json, sys
try:
    d = json.loads(sys.stdin.read())
    print(d.get('command', ''))
except Exception:
    print('')
" 2>/dev/null || echo "")

# Match `vercel` (or its absolute/local-bin paths) followed somewhere by
# --token=... or --token <value>. We accept any preceding pipeline stages.
# `\` joins the boundary class: a PowerShell path (`.\node_modules\.bin\vercel`),
# and `vercel.cmd` / `vercel.exe` are the Windows shims.
if echo "$CMD" | LEAN_CTX_OFF=1 command grep -qiE '(^|[[:space:]/\\])vercel(\.cmd|\.exe)?([[:space:]]|$)'; then
    if echo "$CMD" | LEAN_CTX_OFF=1 command grep -qE -- '--token[= ]'; then
        if [[ "$TOOL_NAME" == "PowerShell" ]]; then
            cat >&2 <<'EOF'
BLOCKED: `vercel --token=...` echoes the token back in stdout (in the
`next:` block on success), which leaks `vcp_*` strings into the tool-result
view. Use the env var instead, which the CLI reads transparently and never
prints:

    $env:VERCEL_TOKEN = (.claude/scripts/vct_secrets_resolve.ps1 $PWD vercel_token); `
      .\node_modules\.bin\vercel deploy --prod --yes

If you really need --token (e.g. machine that has no env access), pipe the
output through `2>&1 | Select-Object -Last 3` or redirect stderr and only
keep stdout (vercel writes the deployment URL on stdout, errors on stderr).
EOF
        else
            cat >&2 <<'EOF'
BLOCKED: `vercel --token=...` echoes the token back in stdout (in the
`next:` block on success), which leaks `vcp_*` strings into the tool-result
view. Use the env var instead, which the CLI reads transparently and never
prints:

    export VERCEL_TOKEN=$(.claude/scripts/vct_secrets_resolve.sh "$PWD" vercel_token) && \
      ./node_modules/.bin/vercel deploy --prod --yes

If you really need --token (e.g. machine that has no env access), pipe the
output through `2>&1 | tail -3` or redirect stderr to /dev/null and only
keep stdout (vercel writes the deployment URL on stdout, errors on stderr).
EOF
        fi
        exit 2
    fi
fi
exit 0
