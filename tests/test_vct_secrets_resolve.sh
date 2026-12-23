#!/usr/bin/env bash
# Tests for templates/scripts/vct_secrets_resolve.sh.
#
# Strategy: spin up a tiny netcat-driven HTTP fake on a random port,
# point the resolver at it via VCT_HUB_PORT, and assert exit codes +
# stdout. We don't rely on the real launcher hub being available — the
# resolver's contract is "talk HTTP to whatever hub.port advertises",
# and that's what we exercise.
#
# Pre-reqs: bash >= 4, curl, jq OR python3 (the resolver picks whichever).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RESOLVER="$REPO_ROOT/templates/scripts/vct_secrets_resolve.sh"
PASS=0
FAIL=0

# ── Mini HTTP fake ──────────────────────────────────────────────────────
#
# Usage: start_fake_hub <route_to_response_dir>. The dir contains files
# named like `GET_projects_<id>_env_key=GITHUB_TOKEN.json` whose content
# is the body to return. Status code comes from a header file with the
# same name + `.status`; default 200.

start_fake_hub() {
    local responses_dir="$1"
    local port_file="$2"
    local pid_file="$3"

    # Find a free port by binding to 0 in Python (always present).
    python3 - <<'PYEOF' >"$port_file"
import socket
s = socket.socket()
s.bind(("127.0.0.1", 0))
print(s.getsockname()[1])
s.close()
PYEOF

    local port
    port=$(cat "$port_file")

    # Tiny fake hub in Python — listens on $port, dispatches based on
    # request line, returns canned responses from $responses_dir.
    #
    # H5 additions:
    #   * Records the Authorization header of every request to
    #     <responses_dir>/last_authorization.txt so tests can assert
    #     "the resolver sent Bearer <token>".
    #   * Honours <responses_dir>/_require_token (one line: the
    #     expected token). If present, requests without a matching
    #     `Authorization: Bearer <token>` get a 401 + JSON envelope.
    #     This emulates the real hub's auth gate.
    python3 - "$responses_dir" "$port" <<'PYEOF' &
import http.server
import json
import os
import sys
import urllib.parse

responses_dir = sys.argv[1]
port = int(sys.argv[2])

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a, **kw):
        pass

    def _check_auth(self):
        """Return None if request passes the auth gate, else a (status,body) 401 tuple.

        The auth gate is only enforced when <responses_dir>/_require_token
        exists. When it does, its first line is the expected token; any
        request without `Authorization: Bearer <token>` gets a 401."""
        require_path = os.path.join(responses_dir, "_require_token")
        if not os.path.exists(require_path):
            return None
        with open(require_path) as f:
            expected = f.read().strip()
        auth = self.headers.get("Authorization", "")
        # Canonical form: "Bearer <token>". The real hub uses
        # case-insensitive scheme match; mirror that here.
        parts = auth.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return (401, json.dumps({
                "error": {"code": "unauthorized", "message": "missing bearer"}
            }))
        if parts[1].strip() != expected:
            return (401, json.dumps({
                "error": {"code": "unauthorized", "message": "wrong token"}
            }))
        return None

    def do_GET(self):
        # Record the Authorization header for assertion in tests.
        # Truncate-and-write so each test gets a clean slate (tests
        # explicitly clear it before exercising the assertion).
        with open(os.path.join(responses_dir, "last_authorization.txt"), "w") as f:
            f.write(self.headers.get("Authorization", ""))

        # Auth gate (only active when _require_token sentinel exists).
        gate = self._check_auth()
        if gate is not None:
            status, body = gate
            body_b = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body_b)))
            self.end_headers()
            self.wfile.write(body_b)
            return

        # Map "GET /api/v1/projects/abc/env?key=FOO" → file basename:
        # "GET_projects_abc_env_key=FOO". Slashes in the query value
        # (e.g. ?path=/tmp/foo) are also collapsed to underscores so
        # the fixture is a single flat filename.
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.removeprefix("/api/v1/").rstrip("/")
        path_key = path.replace("/", "_")
        if parsed.query:
            path_key += "_" + parsed.query.replace("/", "_")
        body_path = os.path.join(responses_dir, f"GET_{path_key}.json")
        status_path = body_path + ".status"
        if not os.path.exists(body_path):
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "error": {"code": "no_fixture", "message": f"no fixture at {body_path}"}
            }).encode())
            return
        status = 200
        if os.path.exists(status_path):
            with open(status_path) as f:
                status = int(f.read().strip())
        with open(body_path) as f:
            body = f.read().encode()
        # v0.2.102 (W6-AB) fixture knobs: `<fixture>.hits` counts requests;
        # `<fixture>.delay` (seconds) delays EVERY answer (a hub busy on a
        # slow keychain); `<fixture>.once_status` + `.once_body` answer the
        # NEXT request only, then vanish (a transient 503 then success).
        hits_path = body_path + ".hits"
        hits = 0
        if os.path.exists(hits_path):
            with open(hits_path) as f:
                hits = int(f.read().strip() or 0)
        with open(hits_path, "w") as f:
            f.write(str(hits + 1))
        once_status = body_path + ".once_status"
        if os.path.exists(once_status):
            with open(once_status) as f:
                status = int(f.read().strip())
            os.remove(once_status)
            once_body = body_path + ".once_body"
            if os.path.exists(once_body):
                with open(once_body) as f:
                    body = f.read().encode()
                os.remove(once_body)
        delay_path = body_path + ".delay"
        if os.path.exists(delay_path):
            import time
            with open(delay_path) as f:
                time.sleep(float(f.read().strip()))
        # v0.2.102 fix-round knob: `<fixture>.retry_after` sends that literal
        # Retry-After header on every answer for the fixture (the value the
        # resolver's ONE retry must honour).
        retry_after_path = body_path + ".retry_after"
        retry_after = None
        if os.path.exists(retry_after_path):
            with open(retry_after_path) as f:
                retry_after = f.read().strip() or None
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if retry_after is not None:
            self.send_header("Retry-After", retry_after)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

# Threading: a request parked on a `.delay` fixture must not block the
# resolver's retry (or the next test) behind it.
server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
server.serve_forever()
PYEOF
    echo $! >"$pid_file"
    # Wait for socket to accept.
    for _ in $(seq 1 30); do
        if curl -s --max-time 0.5 "http://127.0.0.1:${port}/api/v1/__wakeup__" >/dev/null 2>&1; then
            break
        fi
        sleep 0.05
    done
}

stop_fake_hub() {
    local pid_file="$1"
    if [[ -f "$pid_file" ]]; then
        kill "$(cat "$pid_file")" 2>/dev/null || true
        rm -f "$pid_file"
    fi
}

assert_eq() {
    local got="$1" want="$2" desc="$3"
    if [[ "$got" == "$want" ]]; then
        printf '  PASS  %s\n' "$desc"
        PASS=$((PASS + 1))
    else
        printf '  FAIL  %s\n' "$desc" >&2
        printf '         got:  %q\n' "$got" >&2
        printf '         want: %q\n' "$want" >&2
        FAIL=$((FAIL + 1))
    fi
}

scratch="$(mktemp -d)"
trap "stop_fake_hub '$scratch/hub.pid' || true; rm -rf '$scratch'" EXIT
mkdir -p "$scratch/responses"

# ── Auth token (H5, 2026-05-08) ─────────────────────────────────────────
# The resolver now requires `Authorization: Bearer <token>`. We inject
# a canary token via VCT_HUB_TOKEN — the resolver's env override means
# we don't have to scaffold a real ~/.vct/hub.token file.
# An isolated VCT_STATE_DIR ensures any real hub.token on the dev's
# machine doesn't leak into these tests.
export VCT_STATE_DIR="$scratch/state-dir"
mkdir -p "$VCT_STATE_DIR"
HUB_TOKEN_CANARY="canary-bearer-tok-1234567890abcdef1234567890abcdef"
export VCT_HUB_TOKEN="$HUB_TOKEN_CANARY"

# ── File-store isolation (v0.2.73 chain) ────────────────────────────────
# The resolver now falls through hub → file store → project .env. Point
# the file store at an EMPTY scratch dir so (a) the pre-chain exit-code
# tests below keep their tier-1 codes (nothing to fall through to), and
# (b) no test can ever read the developer's real ~/.vct-secrets.
export VCT_SECRETS_DIR="$scratch/secrets-store"
mkdir -p "$VCT_SECRETS_DIR/shared" "$VCT_SECRETS_DIR/projects"

# ── Test 1: hub unreachable → exit 1 ────────────────────────────────────
# Use a port we know nothing is listening on.
no_hub_port=1
# Find one: bind, get port, immediately close — race-y but cheap.
no_hub_port=$(python3 -c '
import socket
s = socket.socket(); s.bind(("127.0.0.1", 0))
print(s.getsockname()[1]); s.close()
')

set +e
out=$(VCT_HUB_PORT="$no_hub_port" "$RESOLVER" some-project-id GITHUB_TOKEN 2>/dev/null)
rc=$?
set -e
assert_eq "$rc" "1" "test_vct_secrets_resolve_exits_1_when_hub_unreachable"

# ── Test 1-fast (v0.2.102 W6-AB): a REFUSED connection falls through at once ──
# The long secret read timeout and the one retry are for a hub that is
# RUNNING but slow; no hub at all must still answer in well under a second
# or two (connect refused, no retry, no wait).
t0=$(date +%s)
set +e
VCT_HUB_PORT="$no_hub_port" "$RESOLVER" some-project-id GITHUB_TOKEN >/dev/null 2>&1
set -e
t1=$(date +%s)
if (( t1 - t0 <= 2 )); then
    assert_eq "0" "0" "test_vct_secrets_resolve_refused_falls_through_fast"
else
    assert_eq "$(( t1 - t0 ))s" "<=2s" "test_vct_secrets_resolve_refused_falls_through_fast"
fi

# ── Test 1b: token file missing AND env override unset → exit 1 ─────────
# Mirrors the "hub.token doesn't exist yet" path (launcher hasn't
# written it / launcher isn't running). We unset VCT_HUB_TOKEN AND
# point VCT_STATE_DIR at a fresh empty dir so neither lookup wins.
set +e
out=$(VCT_STATE_DIR="$scratch/empty-state-dir" \
      env -u VCT_HUB_TOKEN \
      "$RESOLVER" some-project-id GITHUB_TOKEN 2>/dev/null)
rc=$?
set -e
assert_eq "$rc" "1" "test_vct_secrets_resolve_exits_1_when_token_file_missing"

# ── Spin up the fake hub for the rest ───────────────────────────────────
start_fake_hub "$scratch/responses" "$scratch/port" "$scratch/hub.pid"
HUB_PORT=$(cat "$scratch/port")

# ── Test 2: resolver extracts key value from a 200 OK response ──────────
cat >"$scratch/responses/GET_projects_p1_env_key=GITHUB_TOKEN.json" <<'JSON'
{"GITHUB_TOKEN": "ghp_canary123abc"}
JSON

set +e
out=$(VCT_HUB_PORT="$HUB_PORT" "$RESOLVER" p1 GITHUB_TOKEN 2>/dev/null)
rc=$?
set -e
assert_eq "$rc" "0" "test_vct_secrets_resolve_extracts_key_from_hub_response/exit_code"
assert_eq "$out" "ghp_canary123abc" "test_vct_secrets_resolve_extracts_key_from_hub_response/value"

# ── Test 3: 404 project_not_found → exit 2 ──────────────────────────────
cat >"$scratch/responses/GET_projects_ghost_env_key=GITHUB_TOKEN.json.status" <<'STATUS'
404
STATUS
cat >"$scratch/responses/GET_projects_ghost_env_key=GITHUB_TOKEN.json" <<'JSON'
{"error": {"code": "project_not_found", "message": "project ghost not found"}}
JSON

set +e
VCT_HUB_PORT="$HUB_PORT" "$RESOLVER" ghost GITHUB_TOKEN 2>/dev/null
rc=$?
set -e
assert_eq "$rc" "2" "test_vct_secrets_resolve_exits_2_when_project_not_found"

# ── Test 4: 404 key_not_active → exit 3 ─────────────────────────────────
cat >"$scratch/responses/GET_projects_p1_env_key=PAUSED_KEY.json.status" <<'STATUS'
404
STATUS
cat >"$scratch/responses/GET_projects_p1_env_key=PAUSED_KEY.json" <<'JSON'
{"error": {"code": "key_not_active", "message": "key PAUSED_KEY paused"}}
JSON

set +e
VCT_HUB_PORT="$HUB_PORT" "$RESOLVER" p1 PAUSED_KEY 2>/dev/null
rc=$?
set -e
assert_eq "$rc" "3" "test_vct_secrets_resolve_exits_3_when_key_not_active"

# ── Test 4a (v0.2.101 Q7): 404 key_paused → exit 3, honest message ──────
# The hub's exists-but-paused answer keeps the tier-1 exit contract (3)
# and the chain semantics (fall through to store/.env), but the message
# names the PAUSE so a full-chain miss is honest about why.
cat >"$scratch/responses/GET_projects_p1_env_key=REALLY_PAUSED_KEY.json.status" <<'STATUS'
404
STATUS
cat >"$scratch/responses/GET_projects_p1_env_key=REALLY_PAUSED_KEY.json" <<'JSON'
{"error": {"code": "key_paused", "message": "key REALLY_PAUSED_KEY exists but is paused"}}
JSON

set +e
paused_err=$(VCT_HUB_PORT="$HUB_PORT" VCT_SECRETS_DIR="$scratch/empty-store" "$RESOLVER" p1 REALLY_PAUSED_KEY 2>&1 1>/dev/null)
rc=$?
set -e
assert_eq "$rc" "3" "test_vct_secrets_resolve_exits_3_when_key_paused"
case "$paused_err" in
    *"exists but is paused"*) assert_eq "0" "0" "test_vct_secrets_resolve_key_paused_msg_is_honest" ;;
    *) assert_eq "1" "0" "test_vct_secrets_resolve_key_paused_msg_is_honest (got: $paused_err)" ;;
esac

# ── Test 4b (v0.2.77 L3-F3): 403 forbidden → exit 5, honest message ──────
# A scoped-credential boundary refusal must classify distinctly (exit 5)
# instead of the pre-fix "hub unreachable" (exit 1) mislabel. With no file
# store / .env copy, exit 5 surfaces after the fallback chain also misses.
cat >"$scratch/responses/GET_projects_p1_env_key=FORBIDDEN_KEY.json.status" <<'STATUS'
403
STATUS
cat >"$scratch/responses/GET_projects_p1_env_key=FORBIDDEN_KEY.json" <<'JSON'
{"error": {"code": "forbidden", "message": "scoped token required"}}
JSON

set +e
forbidden_err=$(VCT_HUB_PORT="$HUB_PORT" VCT_SECRETS_DIR="$scratch/empty-store" "$RESOLVER" p1 FORBIDDEN_KEY 2>&1 1>/dev/null)
rc=$?
set -e
assert_eq "$rc" "5" "test_vct_secrets_resolve_exits_5_when_forbidden"
case "$forbidden_err" in
    *"403 forbidden"*) assert_eq "0" "0" "test_vct_secrets_resolve_forbidden_msg_is_honest" ;;
    *) assert_eq "1" "0" "test_vct_secrets_resolve_forbidden_msg_is_honest (got: $forbidden_err)" ;;
esac

# ── Test 4c (v0.2.82 WP-4a): 503 keychain_locked → exit 6, honest msg ────
# A LOCKED OS keychain must classify distinctly (exit 6) rather than the
# pre-fix "hub unreachable" (exit 1) catch-all mislabel. With no file store
# / .env copy, exit 6 surfaces after the fallback chain also misses.
cat >"$scratch/responses/GET_projects_p1_env_key=LOCKED_KEY.json.status" <<'STATUS'
503
STATUS
cat >"$scratch/responses/GET_projects_p1_env_key=LOCKED_KEY.json" <<'JSON'
{"error": {"code": "keychain_locked", "message": "OS keychain is locked"}}
JSON

set +e
locked_err=$(VCT_HUB_PORT="$HUB_PORT" VCT_SECRETS_DIR="$scratch/empty-store" "$RESOLVER" p1 LOCKED_KEY 2>&1 1>/dev/null)
rc=$?
set -e
assert_eq "$rc" "6" "test_vct_secrets_resolve_exits_6_when_keychain_locked"
case "$locked_err" in
    *"keychain"*"locked"*) assert_eq "0" "0" "test_vct_secrets_resolve_locked_msg_is_honest" ;;
    *) assert_eq "1" "0" "test_vct_secrets_resolve_locked_msg_is_honest (got: $locked_err)" ;;
esac

# ── Test 4d (v0.2.82 WP-4a): 503 keychain_error → exit 6, per-key msg ────
# A per-key non-lock keychain read failure also classifies as exit 6, but
# the message names the per-key read failure, not "the whole store is
# locked".
cat >"$scratch/responses/GET_projects_p1_env_key=UNREADABLE_KEY.json.status" <<'STATUS'
503
STATUS
cat >"$scratch/responses/GET_projects_p1_env_key=UNREADABLE_KEY.json" <<'JSON'
{"error": {"code": "keychain_error", "message": "per-key read failed"}}
JSON

set +e
unreadable_err=$(VCT_HUB_PORT="$HUB_PORT" VCT_SECRETS_DIR="$scratch/empty-store" "$RESOLVER" p1 UNREADABLE_KEY 2>&1 1>/dev/null)
rc=$?
set -e
assert_eq "$rc" "6" "test_vct_secrets_resolve_exits_6_when_keychain_error"
case "$unreadable_err" in
    *"unreadable"*) assert_eq "0" "0" "test_vct_secrets_resolve_keychain_error_msg_is_honest" ;;
    *) assert_eq "1" "0" "test_vct_secrets_resolve_keychain_error_msg_is_honest (got: $unreadable_err)" ;;
esac

# ── Test 4d2 (v0.2.102): 503 keychain_unavailable → exit 7, "retry" msg ──
# A keychain op timed out on the hub: the retryable "store unavailable"
# code 7 (W6-AB; distinct from exit 6 = locked, unlock it), after exactly
# ONE retry, and the message says the keychain is TEMPORARILY unavailable
# and to retry — nothing to unlock, nothing to add.
cat >"$scratch/responses/GET_projects_p1_env_key=BUSY_KEY.json.status" <<'STATUS'
503
STATUS
cat >"$scratch/responses/GET_projects_p1_env_key=BUSY_KEY.json" <<'JSON'
{"error": {"code": "keychain_unavailable", "message": "timed out"}}
JSON

set +e
busy_err=$(VCT_HUB_PORT="$HUB_PORT" VCT_SECRETS_DIR="$scratch/empty-store" "$RESOLVER" p1 BUSY_KEY 2>&1 1>/dev/null)
rc=$?
set -e
assert_eq "$rc" "7" "test_vct_secrets_resolve_exits_7_when_keychain_unavailable"
case "$busy_err" in
    *"temporarily unavailable"*"retry"*) assert_eq "0" "0" "test_vct_secrets_resolve_keychain_unavailable_msg_says_retry" ;;
    *) assert_eq "1" "0" "test_vct_secrets_resolve_keychain_unavailable_msg_says_retry (got: $busy_err)" ;;
esac
assert_eq "$(cat "$scratch/responses/GET_projects_p1_env_key=BUSY_KEY.json.hits")" "2" \
    "test_vct_secrets_resolve_keychain_unavailable_is_retried_exactly_once"
case "$busy_err" in
    *"vct set"*|*"add the key"*) assert_eq "1" "0" "test_vct_secrets_resolve_unavailable_never_says_add_the_key (got: $busy_err)" ;;
    *) assert_eq "0" "0" "test_vct_secrets_resolve_unavailable_never_says_add_the_key" ;;
esac

# ── Test 4d3 (v0.2.102 W6-AB): a slow keychain completes on the retry ──
# First answer 503 keychain_unavailable, second 200: the ONE retry (after
# the hub's Retry-After) returns the value — exit 0.
cat >"$scratch/responses/GET_projects_p1_env_key=SLOW_KEY.json" <<'JSON'
{"SLOW_KEY": "synthetic-slow-keychain-value"}
JSON
printf '503' >"$scratch/responses/GET_projects_p1_env_key=SLOW_KEY.json.once_status"
printf '%s' '{"error": {"code": "keychain_unavailable", "message": "timed out"}}' \
    >"$scratch/responses/GET_projects_p1_env_key=SLOW_KEY.json.once_body"
set +e
slow_out=$(VCT_HUB_PORT="$HUB_PORT" VCT_SECRETS_DIR="$scratch/empty-store" "$RESOLVER" p1 SLOW_KEY 2>/dev/null)
rc=$?
set -e
assert_eq "$rc" "0" "test_vct_secrets_resolve_slow_keychain_completes_on_retry_rc"
assert_eq "$slow_out" "synthetic-slow-keychain-value" "test_vct_secrets_resolve_slow_keychain_completes_on_retry_value"

# ── Test 4d3b (v0.2.102 fix round): the retry waits the hub's Retry-After ──
# The ONE retry after a 503 keychain_unavailable must honour a NUMERIC
# Retry-After (clamped at 5 s) the way agent_secrets._retry_wait_seconds
# does — not a fixed 2 s wait. Elapsed is asserted in ms so the honoured
# wait (4 s) is distinguishable from the old fixed 2 s.
_now_ms_test() {
    # Same ladder as the resolver's _now_ms: EPOCHREALTIME → GNU date +%s%3N
    # → whole seconds (coarser, still bounds the waits above).
    local t="${EPOCHREALTIME:-}"
    if [[ -n "$t" ]]; then
        t="${t/,/.}"
        local whole="${t%%.*}" frac="${t#*.}000"
        printf '%s' "$(( 10#$whole * 1000 + 10#${frac:0:3} ))"
        return 0
    fi
    t=$(date +%s%3N 2>/dev/null || true)
    if [[ "$t" =~ ^[0-9]+$ ]]; then
        printf '%s' "$t"
        return 0
    fi
    printf '%s' "$(( $(date +%s) * 1000 ))"
}
cat >"$scratch/responses/GET_projects_p1_env_key=RA_KEY.json" <<'JSON'
{"RA_KEY": "synthetic-retry-after-value"}
JSON
printf '503' >"$scratch/responses/GET_projects_p1_env_key=RA_KEY.json.once_status"
printf '%s' '{"error": {"code": "keychain_unavailable", "message": "timed out"}}' \
    >"$scratch/responses/GET_projects_p1_env_key=RA_KEY.json.once_body"
printf '4' >"$scratch/responses/GET_projects_p1_env_key=RA_KEY.json.retry_after"
t0=$(_now_ms_test)
set +e
ra_out=$(VCT_HUB_PORT="$HUB_PORT" VCT_SECRETS_DIR="$scratch/empty-store" "$RESOLVER" p1 RA_KEY 2>/dev/null)
ra_rc=$?
set -e
ra_ms=$(( $(_now_ms_test) - t0 ))
assert_eq "$ra_rc" "0" "test_vct_secrets_resolve_retry_honours_retry_after_rc"
assert_eq "$ra_out" "synthetic-retry-after-value" "test_vct_secrets_resolve_retry_honours_retry_after_value"
if (( ra_ms >= 3500 && ra_ms <= 8000 )); then
    assert_eq "0" "0" "test_vct_secrets_resolve_retry_honours_retry_after_waited_4s (took ${ra_ms}ms)"
else
    assert_eq "${ra_ms}ms" "3500..8000ms" "test_vct_secrets_resolve_retry_honours_retry_after_waited_4s"
fi

# ── Test 4d3c (v0.2.102 fix round): Retry-After above the cap is CLAMPED ──
# Same shape with Retry-After: 9 — the wait is the 5 s cap, so the whole
# resolve finishes well inside the 9 s the hub asked for.
cat >"$scratch/responses/GET_projects_p1_env_key=RA_CAP_KEY.json" <<'JSON'
{"RA_CAP_KEY": "synthetic-capped-value"}
JSON
printf '503' >"$scratch/responses/GET_projects_p1_env_key=RA_CAP_KEY.json.once_status"
printf '%s' '{"error": {"code": "keychain_unavailable", "message": "timed out"}}' \
    >"$scratch/responses/GET_projects_p1_env_key=RA_CAP_KEY.json.once_body"
printf '9' >"$scratch/responses/GET_projects_p1_env_key=RA_CAP_KEY.json.retry_after"
t0=$(_now_ms_test)
set +e
cap_out=$(VCT_HUB_PORT="$HUB_PORT" VCT_SECRETS_DIR="$scratch/empty-store" "$RESOLVER" p1 RA_CAP_KEY 2>/dev/null)
cap_rc=$?
set -e
cap_ms=$(( $(_now_ms_test) - t0 ))
assert_eq "$cap_rc" "0" "test_vct_secrets_resolve_retry_after_is_capped_rc"
assert_eq "$cap_out" "synthetic-capped-value" "test_vct_secrets_resolve_retry_after_is_capped_value"
if (( cap_ms >= 4500 && cap_ms <= 8000 )); then
    assert_eq "0" "0" "test_vct_secrets_resolve_retry_after_cap_is_5s_not_9s (took ${cap_ms}ms)"
else
    assert_eq "${cap_ms}ms" "4500..8000ms" "test_vct_secrets_resolve_retry_after_cap_is_5s_not_9s"
fi

# ── Test 4d3d (v0.2.102 fix round): an unparseable Retry-After → 2 s ──────
# "soon" is not a number of seconds: the wait falls back to the hub default
# (2 s), never an error and never a long sleep on garbage.
cat >"$scratch/responses/GET_projects_p1_env_key=RA_BAD_KEY.json" <<'JSON'
{"RA_BAD_KEY": "synthetic-fallback-value"}
JSON
printf '503' >"$scratch/responses/GET_projects_p1_env_key=RA_BAD_KEY.json.once_status"
printf '%s' '{"error": {"code": "keychain_unavailable", "message": "timed out"}}' \
    >"$scratch/responses/GET_projects_p1_env_key=RA_BAD_KEY.json.once_body"
printf 'soon' >"$scratch/responses/GET_projects_p1_env_key=RA_BAD_KEY.json.retry_after"
t0=$(_now_ms_test)
set +e
bad_out=$(VCT_HUB_PORT="$HUB_PORT" VCT_SECRETS_DIR="$scratch/empty-store" "$RESOLVER" p1 RA_BAD_KEY 2>/dev/null)
bad_rc=$?
set -e
bad_ms=$(( $(_now_ms_test) - t0 ))
assert_eq "$bad_rc" "0" "test_vct_secrets_resolve_unparseable_retry_after_falls_back_rc"
assert_eq "$bad_out" "synthetic-fallback-value" "test_vct_secrets_resolve_unparseable_retry_after_falls_back_value"
if (( bad_ms <= 4500 )); then
    assert_eq "0" "0" "test_vct_secrets_resolve_unparseable_retry_after_waits_the_2s_default (took ${bad_ms}ms)"
else
    assert_eq "${bad_ms}ms" "<=4500ms" "test_vct_secrets_resolve_unparseable_retry_after_waits_the_2s_default"
fi

# ── Test 4d4 (v0.2.102 W6-AB): a hub that does not answer in time → exit 7 ──
# The 2026-10-13 incident shape: the hub accepts the connection but its
# answer does not arrive in time (here: inside a 1 s VCT_RESOLVE_MAX_TIME
# budget). Exit 7 (retryable, "store unavailable") — NOT 3/4 "not found",
# NOT 1 "hub unreachable" — and no add-the-key remedy.
cat >"$scratch/responses/GET_projects_p1_env_key=TIMEOUT_KEY.json" <<'JSON'
{"TIMEOUT_KEY": "never-delivered"}
JSON
printf '3' >"$scratch/responses/GET_projects_p1_env_key=TIMEOUT_KEY.json.delay"
set +e
to_err=$(VCT_RESOLVE_MAX_TIME=1 VCT_HUB_PORT="$HUB_PORT" VCT_SECRETS_DIR="$scratch/empty-store" "$RESOLVER" p1 TIMEOUT_KEY 2>&1 1>/dev/null)
rc=$?
set -e
assert_eq "$rc" "7" "test_vct_secrets_resolve_exits_7_when_hub_does_not_answer_in_time"
case "$to_err" in
    *"did not answer in time"*"retrying is safe"*) assert_eq "0" "0" "test_vct_secrets_resolve_timeout_msg_says_retry" ;;
    *) assert_eq "1" "0" "test_vct_secrets_resolve_timeout_msg_says_retry (got: $to_err)" ;;
esac
case "$to_err" in
    *"vct set"*|*"add the key"*|*"hub unreachable"*) assert_eq "1" "0" "test_vct_secrets_resolve_timeout_is_not_unreachable_or_absent (got: $to_err)" ;;
    *) assert_eq "0" "0" "test_vct_secrets_resolve_timeout_is_not_unreachable_or_absent" ;;
esac

# ── Test 4d5 (v0.2.102 W6-AB): a hub 5xx → exit 7 after one retry ──
cat >"$scratch/responses/GET_projects_p1_env_key=HUB500_KEY.json.status" <<'STATUS'
500
STATUS
printf '%s' '{"error": {"code": "internal", "message": "boom"}}' \
    >"$scratch/responses/GET_projects_p1_env_key=HUB500_KEY.json"
set +e
VCT_HUB_PORT="$HUB_PORT" VCT_SECRETS_DIR="$scratch/empty-store" "$RESOLVER" p1 HUB500_KEY >/dev/null 2>&1
rc=$?
set -e
assert_eq "$rc" "7" "test_vct_secrets_resolve_exits_7_on_hub_5xx"
assert_eq "$(cat "$scratch/responses/GET_projects_p1_env_key=HUB500_KEY.json.hits")" "2" \
    "test_vct_secrets_resolve_hub_5xx_is_retried_exactly_once"

# ── Test 4e (v0.2.82 WP-4a): 503 keychain_locked still falls to store ───
# The keychain is an INDEPENDENT store from ~/.vct-secrets, so a locked
# keychain must NOT strand a file-store copy — tier 2 still answers (exit 0).
echo -n "synthetic-store-copy-while-locked" >"$VCT_SECRETS_DIR/shared/LOCKED_KEY"
set +e
out=$(VCT_HUB_PORT="$HUB_PORT" "$RESOLVER" p1 LOCKED_KEY 2>/dev/null)
rc=$?
set -e
assert_eq "$rc" "0" "test_chain_keychain_locked_falls_to_file_store/exit_code"
assert_eq "$out" "synthetic-store-copy-while-locked" "test_chain_keychain_locked_falls_to_file_store/value"
rm -f "$VCT_SECRETS_DIR/shared/LOCKED_KEY"

# ── Test 4f (v0.2.82 WP-4a; v0.2.102 W6-AB): other 503 → exit 7 ─────────
# Only keychain_locked / keychain_error map to exit 6. Any OTHER 503 was the
# catch-all exit 1 ("hub unreachable") until v0.2.102; the hub answered, so
# it is running — the retryable "store unavailable" exit 7 is the honest
# code (never "not found", never "unreachable").
cat >"$scratch/responses/GET_projects_p1_env_key=MISCONF_KEY.json.status" <<'STATUS'
503
STATUS
cat >"$scratch/responses/GET_projects_p1_env_key=MISCONF_KEY.json" <<'JSON'
{"error": {"code": "service_misconfigured", "message": "no KG binding"}}
JSON

set +e
VCT_HUB_PORT="$HUB_PORT" VCT_SECRETS_DIR="$scratch/empty-store" "$RESOLVER" p1 MISCONF_KEY 2>/dev/null
rc=$?
set -e
assert_eq "$rc" "7" "test_vct_secrets_resolve_other_503_is_retryable_exit_7"

# ── Test 5: by-path resolution, then read ───────────────────────────────
# Encode the test path the way the resolver does.
test_folder="/tmp/test-folder-$$"
# The folder as the hub is asked for it: under Git Bash by its Windows name.
asked_folder() {
    python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe="/"), end="")' \
        "$(cygpath -w -- "$1" 2>/dev/null || printf '%s' "$1")"
}
encoded_folder=$(python3 -c '
import urllib.parse, sys
print(urllib.parse.quote(sys.argv[1], safe=""))
' "$test_folder")
# The resolver uses url_encode() with safe set [a-zA-Z0-9._~/-], so /
# stays unencoded. Match that for the fixture filename. The fake-hub
# fixture key is everything after `/api/v1/` with `/` → `_`, `?` → `_`,
# so the by-path query becomes:
#   GET /api/v1/projects/by-path?path=/tmp/test-folder-$$
#   → key projects_by-path with query path=/tmp/test-folder-$$
# After our handler's path-and-query mash:
#   "projects_by-path_path=/tmp/test-folder-$$"
# But `/` in the QUERY VALUE is preserved (it's a literal slash, fully
# replaced in the substitution after the `?` split). The handler
# replaces the path-side '/' with '_'; the query is appended verbatim.
qkey="projects_by-path_path=$(asked_folder "$test_folder")"
# Substitute literal `/` in the query value to whatever the resolver
# sends — bash's url_encode keeps `/` unescaped.
fixture_name="GET_${qkey//\//\/}.json"
# But filenames can't contain `/`, so the fake hub stores them with `/`
# replaced by `\` only inside the path side, not the query — and the
# fake's key construction already does `.replace("/", "_")` on the
# WHOLE path_key, INCLUDING the query. So:
qkey_filename="$(echo "$qkey" | tr '/' '_')"
fixture_name="GET_${qkey_filename}.json"

cat >"$scratch/responses/${fixture_name}" <<JSON
{"id": "p-resolved-id", "folder_path": "${test_folder}"}
JSON

# Then the env lookup once we have the id:
printf '%s\n' '{"API_KEY": "sk-canary-abc"}' >"$scratch/responses/GET_projects_p-resolved-id_env_key=API_KEY.json"  # vco-secret-scan: test-placeholder

set +e
out=$(VCT_HUB_PORT="$HUB_PORT" "$RESOLVER" "$test_folder" API_KEY 2>/dev/null)
rc=$?
set -e
assert_eq "$rc" "0" "test_vct_secrets_resolve_resolves_path_then_reads_key/exit_code"
assert_eq "$out" "sk-canary-abc" "test_vct_secrets_resolve_resolves_path_then_reads_key/value"

# ── Test 6: resolve-project subcommand ──────────────────────────────────
set +e
out=$(VCT_HUB_PORT="$HUB_PORT" "$RESOLVER" resolve-project "$test_folder" 2>/dev/null)
rc=$?
set -e
assert_eq "$rc" "0" "test_vct_secrets_resolve_subcommand_resolve_project/exit_code"
assert_eq "$out" "p-resolved-id" "test_vct_secrets_resolve_subcommand_resolve_project/value"

# ── Test 7 (H5): resolver sends Authorization: Bearer <token> ───────────
# This is the keystone test for the hub auth-token gate. We assert two
# things:
#   (a) the resolver passes through `Authorization: Bearer $VCT_HUB_TOKEN`
#       on a successful 200 path, and
#   (b) when the fake hub has the `_require_token` sentinel set to the
#       same token, the resolver succeeds — i.e. the gate only lets
#       authenticated requests through.
# The fake hub records every Authorization header to
# `<responses>/last_authorization.txt` so we can read it back.
rm -f "$scratch/responses/last_authorization.txt"
set +e
out=$(VCT_HUB_PORT="$HUB_PORT" "$RESOLVER" p1 GITHUB_TOKEN 2>/dev/null)
rc=$?
set -e
assert_eq "$rc" "0" "test_vct_secrets_resolve_sends_authorization_header/exit_code"
assert_eq "$out" "ghp_canary123abc" "test_vct_secrets_resolve_sends_authorization_header/value"
got_auth=""
if [[ -f "$scratch/responses/last_authorization.txt" ]]; then
    got_auth=$(<"$scratch/responses/last_authorization.txt")
fi
assert_eq "$got_auth" "Bearer $HUB_TOKEN_CANARY" \
    "test_vct_secrets_resolve_sends_authorization_header/header_value"

# ── Test 8 (H5): hub gate enforced — wrong token → 401 → exit 1 ─────────
# Activate the fake hub's auth gate and point the resolver at a token
# that doesn't match. We expect exit 1 (mapped from 401) — see the
# resolver's note on stale-token semantics.
echo -n "$HUB_TOKEN_CANARY" >"$scratch/responses/_require_token"
set +e
VCT_HUB_PORT="$HUB_PORT" VCT_HUB_TOKEN="wrong-token-$$" \
    "$RESOLVER" p1 GITHUB_TOKEN 2>/dev/null
rc=$?
set -e
assert_eq "$rc" "1" "test_vct_secrets_resolve_exits_1_on_401"

# ── Test 9 (H5): hub gate enforced — right token → success ─────────────
# Sanity check: with the gate active and the correct token, the same
# request still succeeds. This pins the contract end-to-end.
set +e
out=$(VCT_HUB_PORT="$HUB_PORT" VCT_HUB_TOKEN="$HUB_TOKEN_CANARY" \
        "$RESOLVER" p1 GITHUB_TOKEN 2>/dev/null)
rc=$?
set -e
assert_eq "$rc" "0" "test_vct_secrets_resolve_passes_gate_with_correct_token/exit_code"
assert_eq "$out" "ghp_canary123abc" "test_vct_secrets_resolve_passes_gate_with_correct_token/value"

# Tidy up the gate sentinel for any future tests appended below.
rm -f "$scratch/responses/_require_token"

# ── Test 10 (H5): token reads from file when env var unset ──────────────
# The resolver's documented order is env → state-dir/hub.token. Pull
# the env override out, write the token to the state-dir, and confirm
# the request still authenticates correctly.
file_token="canary-from-file-$$-abcdef"
echo -n "$file_token" >"$scratch/state-dir/hub.token"
chmod 600 "$scratch/state-dir/hub.token" || true
echo -n "$file_token" >"$scratch/responses/_require_token"
rm -f "$scratch/responses/last_authorization.txt"

set +e
out=$(env -u VCT_HUB_TOKEN VCT_HUB_PORT="$HUB_PORT" VCT_STATE_DIR="$scratch/state-dir" \
        "$RESOLVER" p1 GITHUB_TOKEN 2>/dev/null)
rc=$?
set -e
assert_eq "$rc" "0" "test_vct_secrets_resolve_reads_token_from_file/exit_code"
assert_eq "$out" "ghp_canary123abc" "test_vct_secrets_resolve_reads_token_from_file/value"
got_auth=""
if [[ -f "$scratch/responses/last_authorization.txt" ]]; then
    got_auth=$(<"$scratch/responses/last_authorization.txt")
fi
assert_eq "$got_auth" "Bearer $file_token" \
    "test_vct_secrets_resolve_reads_token_from_file/header_value"

# Tidy up so subsequent tests (none today, but future-proof) get clean
# state.
rm -f "$scratch/responses/_require_token"
rm -f "$scratch/state-dir/hub.token"

# ════════════════════════════════════════════════════════════════════════
# v0.2.73 resolution chain: hub → file store → project .env
# Synthetic fixture shared with the pytest + ps1 siblings
# (tests/test_agent_secrets.py, tests/test_vct_secrets_resolve_ps1.py) —
# same key names, same values, same parse cases.
# ════════════════════════════════════════════════════════════════════════

# ── Test 11: tier 2 — file store resolves when hub unreachable ──────────
echo -n "synthetic-file-store-value" >"$VCT_SECRETS_DIR/shared/EXAMPLE_API_TOKEN"
set +e
out=$(VCT_HUB_PORT="$no_hub_port" "$RESOLVER" some-project-id EXAMPLE_API_TOKEN 2>/dev/null)
rc=$?
set -e
assert_eq "$rc" "0" "test_chain_tier2_file_store_when_hub_unreachable/exit_code"
assert_eq "$out" "synthetic-file-store-value" "test_chain_tier2_file_store_when_hub_unreachable/value"

# ── Test 12: tier 2 — key_not_active (hub up) still falls to store ──────
# Fake hub says PAUSED_KEY is key_not_active; the file store has an
# independent copy (the launcher gate governs keychain slots only).
echo -n "synthetic-paused-but-in-store" >"$VCT_SECRETS_DIR/shared/PAUSED_KEY"
set +e
out=$(VCT_HUB_PORT="$HUB_PORT" "$RESOLVER" p1 PAUSED_KEY 2>/dev/null)
rc=$?
set -e
assert_eq "$rc" "0" "test_chain_key_not_active_falls_to_file_store/exit_code"
assert_eq "$out" "synthetic-paused-but-in-store" "test_chain_key_not_active_falls_to_file_store/value"
rm -f "$VCT_SECRETS_DIR/shared/PAUSED_KEY"

# ── Test 12b (v0.2.101 Q7): tier 2 — key_paused (hub up) also falls to
# the store: a paused keychain slot must not strand an independent
# file-store copy (the pause governs the keychain, not ~/.vct-secrets).
cat >"$scratch/responses/GET_projects_p1_env_key=REALLY_PAUSED_KEY.json.status" <<'STATUS'
404
STATUS
cat >"$scratch/responses/GET_projects_p1_env_key=REALLY_PAUSED_KEY.json" <<'JSON'
{"error": {"code": "key_paused", "message": "key REALLY_PAUSED_KEY exists but is paused"}}
JSON
echo -n "store-copy-while-paused" >"$VCT_SECRETS_DIR/shared/REALLY_PAUSED_KEY"
set +e
out=$(VCT_HUB_PORT="$HUB_PORT" "$RESOLVER" p1 REALLY_PAUSED_KEY 2>/dev/null)
rc=$?
set -e
assert_eq "$rc" "0" "test_chain_key_paused_falls_to_file_store/exit_code"
assert_eq "$out" "store-copy-while-paused" "test_chain_key_paused_falls_to_file_store/value"
rm -f "$VCT_SECRETS_DIR/shared/REALLY_PAUSED_KEY"

# ── Test 13: tier 3 — project .env resolves when tiers 1+2 miss ────────
proj_dir="$scratch/proj-with-dotenv"
mkdir -p "$proj_dir"
cat >"$proj_dir/.env" <<'DOTENV'
# comment line — skipped
export EXPORTED_KEY=plain-exported
QUOTED_KEY="double quoted value"
SINGLE_KEY='single quoted value'
FIRST_MATCH=first-wins
FIRST_MATCH=second-loses
NO_EXPANSION=$HOME/literal
MISMATCHED='half"
DOTENV

for case_kv in \
    "EXPORTED_KEY:plain-exported" \
    "QUOTED_KEY:double quoted value" \
    "SINGLE_KEY:single quoted value" \
    "FIRST_MATCH:first-wins" \
    'NO_EXPANSION:$HOME/literal' \
    "MISMATCHED:'half\""; do
    ckey="${case_kv%%:*}"
    cwant="${case_kv#*:}"
    set +e
    out=$(VCT_HUB_PORT="$no_hub_port" "$RESOLVER" "$proj_dir" "$ckey" 2>/dev/null)
    rc=$?
    set -e
    assert_eq "$rc" "0" "test_chain_tier3_dotenv_parse/${ckey}/exit_code"
    assert_eq "$out" "$cwant" "test_chain_tier3_dotenv_parse/${ckey}/value"
done

# ── Test 14: tier 3 skipped for a bare project id (no folder known) ────
# The tier-1 exit code (1: hub unreachable) is preserved, and the
# diagnostic explains why .env was not consulted.
set +e
stderr_out=$(VCT_HUB_PORT="$no_hub_port" "$RESOLVER" bare-project-id EXPORTED_KEY 2>&1 >/dev/null)
rc=$?
set -e
assert_eq "$rc" "1" "test_chain_tier3_skipped_for_bare_id/exit_code"
case "$stderr_out" in
    *"tier 3 (.env) skipped"*)
        assert_eq "yes" "yes" "test_chain_tier3_skipped_for_bare_id/diagnostic" ;;
    *)
        assert_eq "$stderr_out" "contains 'tier 3 (.env) skipped'" "test_chain_tier3_skipped_for_bare_id/diagnostic" ;;
esac

# ── Test 15: all-miss preserves tier-1 exit code (3 = key_not_active) ───
# PAUSED_KEY was removed from the store above; the .env-less folder arg
# means tier 3 misses too. Exit must be the historical 3 — only now it
# means "missed everywhere".
no_env_dir="$scratch/proj-no-dotenv"
mkdir -p "$no_env_dir"
# Register the folder→project mapping so tier 1 reaches the env call.
qkey_no_env="$(echo "projects_by-path_path=$(asked_folder "$no_env_dir")" | tr '/' '_')"
cat >"$scratch/responses/GET_${qkey_no_env}.json" <<JSON
{"id": "p1", "folder_path": "${no_env_dir}"}
JSON
set +e
VCT_HUB_PORT="$HUB_PORT" "$RESOLVER" "$no_env_dir" PAUSED_KEY 2>/dev/null
rc=$?
set -e
assert_eq "$rc" "3" "test_chain_all_miss_preserves_tier1_exit_code"

# ── Test 16: never-print-value — a miss must not leak OTHER values ─────
# The .env + store contain synthetic values; asking for a MISSING key
# must not echo any of them on stderr (errors name keys + tiers only).
set +e
stderr_out=$(VCT_HUB_PORT="$no_hub_port" "$RESOLVER" "$proj_dir" TOTALLY_MISSING_KEY 2>&1 >/dev/null)
rc=$?
set -e
[[ $rc -ne 0 ]] || assert_eq "$rc" "nonzero" "test_chain_never_prints_values/miss_is_nonzero"
leak="no"
case "$stderr_out" in
    *"synthetic-file-store-value"*|*"plain-exported"*|*"double quoted value"*|*"single quoted value"*) leak="yes" ;;
esac
assert_eq "$leak" "no" "test_chain_never_prints_values/no_value_in_stderr"

# ── Test 17 (v0.2.91 WP-D item 4): stale $VCT_HUB_TOKEN → one-shot retry
# with the on-disk hub.token, one definitive stderr line, exit 0.
#
# RED-PROOF: before the fix the resolver presented the stale env token,
# got 401, mapped it to "hub unreachable" and exited 1 — the misleading
# diagnostic a pre-update shell produced after every launcher restart.
#
# Runs LAST so the hub.token file + _require_token sentinel it installs
# cannot perturb the earlier tests.
stale_state="$scratch/state-stale"
mkdir -p "$stale_state"
FRESH_DISK_TOKEN="fresh-disk-token-v0291-not-a-real-secret"
STALE_ENV_TOKEN="stale-env-token-v0291-not-a-real-secret"
printf '%s' "$FRESH_DISK_TOKEN" > "$stale_state/hub.token"
printf '%s' "$FRESH_DISK_TOKEN" > "$scratch/responses/_require_token"
cat >"$scratch/responses/GET_projects_p1_env_key=STALE_TOKEN_KEY.json" <<'JSON'
{"STALE_TOKEN_KEY": "synthetic-resolved-through-disk-token"}
JSON

set +e
out=$(VCT_STATE_DIR="$stale_state" VCT_HUB_TOKEN="$STALE_ENV_TOKEN" \
      VCT_HUB_PORT="$HUB_PORT" "$RESOLVER" p1 STALE_TOKEN_KEY \
      2>"$scratch/stale.err")
rc=$?
set -e
assert_eq "$rc" "0" "test_stale_env_token_falls_back_to_on_disk/exit_code"
assert_eq "$out" "synthetic-resolved-through-disk-token" \
    "test_stale_env_token_falls_back_to_on_disk/value"
stale_err=$(cat "$scratch/stale.err")
case "$stale_err" in
    *"stale VCT_HUB_TOKEN in env overridden by on-disk hub.token"*)
        assert_eq "yes" "yes" "test_stale_env_token_emits_definitive_line" ;;
    *)
        assert_eq "$stale_err" "contains the definitive stale-token line" \
            "test_stale_env_token_emits_definitive_line" ;;
esac
# The values themselves must NEVER reach a diagnostic.
leak="no"
case "$stale_err" in
    *"$FRESH_DISK_TOKEN"*|*"$STALE_ENV_TOKEN"*) leak="yes" ;;
esac
assert_eq "$leak" "no" "test_stale_env_token_never_prints_a_token_value"

# ── Test 18 (v0.2.91): VCT_HUB_TOKEN_STRICT=1 pins the bad token ───────
# LEAVE-ALONE half: a harness that deliberately pins a wrong token and
# asserts the 401 path must keep observing it (hermeticity guard).
set +e
VCT_STATE_DIR="$stale_state" VCT_HUB_TOKEN="$STALE_ENV_TOKEN" \
    VCT_HUB_TOKEN_STRICT=1 VCT_HUB_PORT="$HUB_PORT" \
    "$RESOLVER" p1 STALE_TOKEN_KEY >/dev/null 2>"$scratch/strict.err"
rc=$?
set -e
assert_eq "$rc" "1" "test_strict_pin_preserves_the_401_path"
strict_err=$(cat "$scratch/strict.err")
override="no"
case "$strict_err" in
    *"stale VCT_HUB_TOKEN in env overridden"*) override="yes" ;;
esac
assert_eq "$override" "no" "test_strict_pin_emits_no_override_line"

# ── Test 19 (v0.2.91): no on-disk token → nothing to fall back to ──────
# LEAVE-ALONE half: the 401 path is byte-identical when the fallback is
# impossible.
rm -f "$stale_state/hub.token"
set +e
VCT_STATE_DIR="$stale_state" VCT_HUB_TOKEN="$STALE_ENV_TOKEN" \
    VCT_HUB_PORT="$HUB_PORT" "$RESOLVER" p1 STALE_TOKEN_KEY >/dev/null 2>&1
rc=$?
set -e
assert_eq "$rc" "1" "test_no_on_disk_token_keeps_the_401_path"
rm -f "$scratch/responses/_require_token"

# ── Test 20 (v0.3.0): the `.no-shared-fallback` per-project opt-out ─────
#
# docs/VCT_SECRETS_PRIMITIVE.md §"Design choices" promises a project can opt
# out of the SHARED file-store tier by placing
# `projects/<NAME>/.no-shared-fallback`, and the launcher's "Disable shared
# secrets for this project" toggle WRITES that marker
# (secrets_cmd.rs::set_shared_secrets_read_disabled). Until v0.3.0 no
# resolver READ it, so the toggle gated tier 1 while tier 2 kept serving the
# very values the user opted out of.
#
# Exercised through the RESOLVER's own CLI entry point (not by sourcing
# `shared_fallback_disabled`): a test that called the predicate directly
# would still pass if `file_store_get` stopped consulting it.
#
# Tier 1 is made to miss by pointing VCT_STATE_DIR at an empty dir with no
# hub token, so the chain falls to tier 2 deterministically.
optout_store="$scratch/optout-store"
mkdir -p "$optout_store/shared" \
         "$optout_store/projects/optdemo" \
         "$optout_store/projects/optother" \
         "$optout_store/projects/shared"
printf 'shared-only-value' >"$optout_store/shared/OPTOUT_KEY"
printf 'own-value'         >"$optout_store/projects/optdemo/OWN_KEY"

run_tier2() {
    # $1 = project arg, $2 = key. Echoes stdout; sets `rc`.
    set +e
    out=$(VCT_STATE_DIR="$scratch/empty-state-dir" \
          VCT_SECRETS_DIR="$optout_store" \
          env -u VCT_HUB_TOKEN -u VCT_HUB_PORT \
          "$RESOLVER" "$1" "$2" 2>/dev/null)
    rc=$?
    set -e
}

# LEAVE-ALONE half: no marker → the shared copy still resolves.
run_tier2 optdemo OPTOUT_KEY
assert_eq "$rc" "0" "test_no_marker_shared_still_resolves/exit_code"
assert_eq "$out" "shared-only-value" "test_no_marker_shared_still_resolves/value"

# ACT half: marker present → the shared copy must NOT resolve.
: >"$optout_store/projects/optdemo/.no-shared-fallback"
run_tier2 optdemo OPTOUT_KEY
assert_eq "$out" "" "test_marker_blocks_the_shared_tier/no_value"
case "$rc" in
    0) assert_eq "1" "0" "test_marker_blocks_the_shared_tier/exit_nonzero (got 0)" ;;
    *) assert_eq "0" "0" "test_marker_blocks_the_shared_tier/exit_nonzero" ;;
esac

# The project's OWN keys are untouched by the opt-out.
run_tier2 optdemo OWN_KEY
assert_eq "$rc" "0" "test_marker_leaves_own_keys_alone/exit_code"
assert_eq "$out" "own-value" "test_marker_leaves_own_keys_alone/value"

# The marker is scoped to the project that placed it.
run_tier2 optother OPTOUT_KEY
assert_eq "$rc" "0" "test_marker_is_scoped_to_its_project/exit_code"
assert_eq "$out" "shared-only-value" "test_marker_is_scoped_to_its_project/value"

# A stray projects/shared/ orphan must not disable every shared read.
: >"$optout_store/projects/shared/.no-shared-fallback"
run_tier2 shared OPTOUT_KEY
assert_eq "$rc" "0" "test_shared_pseudo_name_never_opts_itself_out/exit_code"
assert_eq "$out" "shared-only-value" \
    "test_shared_pseudo_name_never_opts_itself_out/value"

# The refusal must not print the value it refused to serve.
set +e
optout_err=$(VCT_STATE_DIR="$scratch/empty-state-dir" \
             VCT_SECRETS_DIR="$optout_store" \
             env -u VCT_HUB_TOKEN -u VCT_HUB_PORT \
             "$RESOLVER" optdemo OPTOUT_KEY 2>&1)
set -e
case "$optout_err" in
    *shared-only-value*) assert_eq "1" "0" "test_optout_refusal_never_prints_value" ;;
    *) assert_eq "0" "0" "test_optout_refusal_never_prints_value" ;;
esac

# ── Test 21 (v0.2.98): --shared-only — VCO's OWN consumers resolve only
# VCO's slot (owner ruling 2026-09-26). Tier 1 unchanged; tier 2 reads
# shared/<key> ONLY; tier 3 never. Parity sibling:
# tests/test_vct_secrets_resolve_ps1.py (+ the source-parity pin in
# tests/test_secrets_resolver_forbidden_parity.py).
sharedonly_store="$scratch/sharedonly-store"
mkdir -p "$sharedonly_store/shared" \
         "$sharedonly_store/projects/sodemo"
sharedonly_proj="$scratch/sharedonly-proj"
mkdir -p "$sharedonly_proj"
printf 'SHARED_KEY=proj-env-value\n' >"$sharedonly_proj/.env"

run_shared_only() {
    # $1 = project arg, $2 = key. Echoes stdout; sets `rc` + `so_err`.
    set +e
    out=$(VCT_STATE_DIR="$scratch/empty-state-dir" \
          VCT_SECRETS_DIR="$sharedonly_store" \
          env -u VCT_HUB_TOKEN -u VCT_HUB_PORT \
          "$RESOLVER" --shared-only "$1" "$2" 2>"$scratch/so.err")
    rc=$?
    set -e
    so_err=$(cat "$scratch/so.err")
}

# (a) shared/<key> present → returned in shared-only mode.
printf 'shared-slot-value' >"$sharedonly_store/shared/SHARED_KEY"
run_shared_only sodemo SHARED_KEY
assert_eq "$rc" "0" "test_shared_only_shared_copy_resolves/exit_code"
assert_eq "$out" "shared-slot-value" "test_shared_only_shared_copy_resolves/value"
rm -f "$sharedonly_store/shared/SHARED_KEY"

# (b) projects/<NAME>/<key> present and shared absent → NOT returned, and
# the miss diagnostic names the mode (it must not claim tier 3 was
# consulted).
printf 'project-slot-value' >"$sharedonly_store/projects/sodemo/SHARED_KEY"
run_shared_only sodemo SHARED_KEY
case "$rc" in
    0) assert_eq "1" "0" "test_shared_only_never_reads_project_slot/exit_nonzero (got 0)" ;;
    *) assert_eq "0" "0" "test_shared_only_never_reads_project_slot/exit_nonzero" ;;
esac
assert_eq "$out" "" "test_shared_only_never_reads_project_slot/no_value"
case "$so_err" in
    *"--shared-only"*) assert_eq "0" "0" "test_shared_only_miss_diag_names_the_mode" ;;
    *) assert_eq "1" "0" "test_shared_only_miss_diag_names_the_mode (got: $so_err)" ;;
esac
case "$so_err" in
    *"the project .env (tier 3) are not consulted"*)
        assert_eq "0" "0" "test_shared_only_miss_diag_is_honest_about_tier3" ;;
    *) assert_eq "1" "0" "test_shared_only_miss_diag_is_honest_about_tier3" ;;
esac
case "$so_err" in
    *project-slot-value*) assert_eq "1" "0" "test_shared_only_never_prints_the_refused_value" ;;
    *) assert_eq "0" "0" "test_shared_only_never_prints_the_refused_value" ;;
esac

# (c) a project .env holding the key → NOT returned, even when the first
# arg is that folder (tier 3 is not consulted in this mode at all).
run_shared_only "$sharedonly_proj" SHARED_KEY
case "$rc" in
    0) assert_eq "1" "0" "test_shared_only_never_reads_project_dotenv/exit_nonzero (got 0)" ;;
    *) assert_eq "0" "0" "test_shared_only_never_reads_project_dotenv/exit_nonzero" ;;
esac
assert_eq "$out" "" "test_shared_only_never_reads_project_dotenv/no_value"

# Tier 1 UNCHANGED: with the fake hub up and a 200 fixture, --shared-only
# still resolves through the hub (same route, same requester project —
# the pause matrix still applies).
cat >"$scratch/responses/GET_projects_p1_env_key=SHARED_ONLY_HUB_KEY.json" <<'JSON'
{"SHARED_ONLY_HUB_KEY": "hub-tier1-value"}
JSON
set +e
out=$(VCT_HUB_PORT="$HUB_PORT" VCT_HUB_TOKEN="$HUB_TOKEN_CANARY" \
      VCT_SECRETS_DIR="$sharedonly_store" \
      "$RESOLVER" --shared-only p1 SHARED_ONLY_HUB_KEY 2>/dev/null)
rc=$?
set -e
assert_eq "$rc" "0" "test_shared_only_tier1_hub_unchanged/exit_code"
assert_eq "$out" "hub-tier1-value" "test_shared_only_tier1_hub_unchanged/value"

# (d2) "Tier 1 UNCHANGED" also means a hub PAUSE falls through: the fake hub
# answers 404 key_not_active for this key, and --shared-only must then read
# shared/<key> — the same fall-through the full chain performs (Test 12).
# projects/<NAME>/<key> is populated too, so the value returned also proves
# the mode's scope. Python parity case:
# test_shared_only_still_falls_through_a_hub_pause in tests/test_agent_secrets.py.
cat >"$scratch/responses/GET_projects_p1_env_key=PAUSED_SHARED_ONLY.json.status" <<'STATUS'
404
STATUS
cat >"$scratch/responses/GET_projects_p1_env_key=PAUSED_SHARED_ONLY.json" <<'JSON'
{"error": {"code": "key_not_active", "message": "key PAUSED_SHARED_ONLY paused"}}
JSON
printf 'shared-after-pause' >"$sharedonly_store/shared/PAUSED_SHARED_ONLY"
printf 'project-after-pause' >"$sharedonly_store/projects/sodemo/PAUSED_SHARED_ONLY"
set +e
out=$(VCT_HUB_PORT="$HUB_PORT" VCT_HUB_TOKEN="$HUB_TOKEN_CANARY" \
      VCT_SECRETS_DIR="$sharedonly_store" \
      "$RESOLVER" --shared-only p1 PAUSED_SHARED_ONLY 2>/dev/null)
rc=$?
set -e
assert_eq "$rc" "0" "test_shared_only_key_not_active_falls_to_shared_store/exit_code"
assert_eq "$out" "shared-after-pause" "test_shared_only_key_not_active_falls_to_shared_store/value"

# (e) REGRESSION PIN: the legacy positional form still resolves through
# all three tiers — the very values (b)/(c) refused must still serve there.
set +e
out=$(VCT_STATE_DIR="$scratch/empty-state-dir" \
      VCT_SECRETS_DIR="$sharedonly_store" \
      env -u VCT_HUB_TOKEN -u VCT_HUB_PORT \
      "$RESOLVER" sodemo SHARED_KEY 2>/dev/null)
rc=$?
set -e
assert_eq "$rc" "0" "test_legacy_positional_still_reads_project_slot/exit_code"
assert_eq "$out" "project-slot-value" "test_legacy_positional_still_reads_project_slot/value"
set +e
out=$(VCT_STATE_DIR="$scratch/empty-state-dir" \
      VCT_SECRETS_DIR="$sharedonly_store" \
      env -u VCT_HUB_TOKEN -u VCT_HUB_PORT \
      "$RESOLVER" "$sharedonly_proj" SHARED_KEY 2>/dev/null)
rc=$?
set -e
assert_eq "$rc" "0" "test_legacy_positional_still_reads_dotenv/exit_code"
assert_eq "$out" "proj-env-value" "test_legacy_positional_still_reads_dotenv/value"

# ── Summary ─────────────────────────────────────────────────────────────
printf '\n%s\n' "── Summary: $PASS passed, $FAIL failed"
exit $((FAIL > 0 ? 1 : 0))
