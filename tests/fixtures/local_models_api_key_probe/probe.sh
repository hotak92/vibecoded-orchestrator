#!/bin/bash
# NETX on-machine probe: llama-server b13043 --api-key-file behaviour (see README.md).
set -u
D=$(cd "$(dirname "$0")" && pwd)
IMG=ghcr.io/ggml-org/llama.cpp@sha256:6bbf1bd33f7f5e12bbeb6d6f08c1df30367bb03727521bc222e286ee083eb5e3
P=18991
B=http://127.0.0.1:$P
podman run -d --rm --name netx-probe-1 -p 127.0.0.1:$P:11434 \
 -v "${NETX_PROBE_MODELS_DIR:?set NETX_PROBE_MODELS_DIR to a folder holding Qwen3.5-0.8B-Q4_K_M.gguf}":/models:ro \
 -v "$D/probe.ini:/etc/vco/probe.ini:ro" -v "$D/probe.key:/run/vco/local-models.key:ro" \
 "$IMG" --models-preset /etc/vco/probe.ini --host 0.0.0.0 --port 11434 --models-max 4 --no-webui \
 --api-key-file /run/vco/local-models.key >/dev/null
trap 'podman stop -t 2 netx-probe-1 >/dev/null 2>&1' EXIT
curl -s -o /dev/null --retry 60 --retry-connrefused --retry-all-errors --retry-delay 1 "$B/health"
# The key goes to curl through owner-only header files, never argv.
H=$(mktemp -d); chmod 700 "$H"
printf 'Authorization: Bearer %s\n' "$(tr -d '\n' < "$D/probe.key")" > "$H/auth"
printf 'Authorization: Bearer not-the-key\n' > "$H/wrong"
trap 'podman stop -t 2 netx-probe-1 >/dev/null 2>&1; rm -rf "$H"' EXIT
st() { # label method path [auth] [body]
  local label=$1 m=$2 p=$3 a=${4:-} body=${5:-}
  local args=(-s -o "$H/body" -w '%{http_code}' -X "$m" "$B$p")
  [ "$a" = yes ] && args+=(-H "@$H/auth")
  [ "$a" = wrong ] && args+=(-H "@$H/wrong")
  [ -n "$body" ] && args+=(-H 'Content-Type: application/json' -d "$body")
  local code; code=$(curl "${args[@]}")
  printf '%-44s %s %s\n' "$label" "$code" "$(head -c 160 "$H/body" | tr -d '\n')"
}
EMB='{"model":"probe-embed","input":"hello"}'
LOAD='{"model":"probe-embed"}'
st "GET /health (no key)" GET /health
st "GET /v1/health (no key)" GET /v1/health
st "GET /models (no key)" GET /models
st "GET /v1/models (no key)" GET /v1/models
st "GET /props (no key)" GET /props
st "GET /slots (no key)" GET /slots
st "POST /models/load (no key)" POST /models/load "" "$LOAD"
st "POST /v1/embeddings (no key)" POST /v1/embeddings "" "$EMB"
st "POST /v1/embeddings (wrong key)" POST /v1/embeddings wrong "$EMB"
st "POST /v1/chat/completions (no key)" POST /v1/chat/completions "" '{"model":"probe-embed","messages":[{"role":"user","content":"hi"}]}'
st "POST /models/unload (no key)" POST /models/unload "" "$LOAD"
st "GET /models (key)" GET /models yes
st "POST /models/load (key)" POST /models/load yes "$LOAD"
curl -s -o /dev/null --retry 60 --retry-all-errors --retry-delay 1 -H "@$H/auth" -H 'Content-Type: application/json' -d "$EMB" "$B/v1/embeddings"
st "POST /v1/embeddings (key)" POST /v1/embeddings yes "$EMB"
st "POST /models/unload (key)" POST /models/unload yes "$LOAD"
rm -f "$H/body"
